"""Candidate filtering and ranking. Pure functions: same inputs, same explained decision.

This is a transparent heuristic, not a learned model. For the balanced strategy every
component is scaled to 0..1 (higher is better) and combined as a weighted mean:

    cost         = cheapest_estimate / estimate
    latency      = fastest / latency
    errors       = 1 - error_rate
    availability = share of recent health checks that passed
    score        = sum(weight_i * component_i) / sum(weight_i)

Cold starts: with fewer than MIN_SAMPLES observations, latency is blended with the median
of the other candidates and the error rate with zero. A new provider therefore gets
traffic, but one lucky sample does not make it a favourite.
"""

from statistics import median

from app.routing.types import (
    CandidateReport,
    Decision,
    PolicySpec,
    RequestTraits,
    RuleSpec,
    Signal,
)

MIN_SAMPLES = 5
_FALLBACK_LATENCY_MS = 1000.0


def exclusion(
    rule: RuleSpec,
    policy: PolicySpec,
    traits: RequestTraits,
    signal: Signal,
    team_local_only: bool,
) -> tuple[str, str] | None:
    """The first reason a candidate cannot serve this request, or None."""
    model, provider = rule.model, rule.model.provider
    profile = provider.profile
    if not provider.enabled:
        return "provider_disabled", "Provider is disabled"
    if not model.enabled:
        return "model_disabled", "Model is disabled"
    if not provider.configured:
        return "not_configured", "No credential is stored for this provider"
    if not provider.python_engine:
        return "engine_unsupported", "This provider needs the Rust gateway"
    if (policy.local_only or team_local_only) and not provider.is_local:
        return "local_only", "Policy allows local providers only"
    if traits.embedding != (model.kind == "embedding"):
        wanted = "embeddings" if traits.embedding else "chat completions"
        return "wrong_kind", f"Model does not serve {wanted}"
    if traits.embedding:
        # Vectors from different models cannot be compared, so falling back must not
        # change model. The first embedding model of the policy decides which one. The ID that
        # is sent identifies a model; the name a team gave it could be anything.
        ordered = sorted(policy.rules, key=lambda r: r.position)
        anchor = next(r.model for r in ordered if r.model.kind == "embedding")
        sizes = {anchor.embedding_dimensions, model.embedding_dimensions} - {None}
        if model.wire_id != anchor.wire_id or len(sizes) > 1:
            return (
                "other_vector_space",
                f"Vectors would not be comparable with {anchor.upstream_id}'s",
            )
        if traits.dimensions is not None and not model.supports_dimensions:
            return "unsupported_parameter", "Model does not accept dimensions"
    if model.price is None:
        return "no_pricing", "No price is configured, so its cost cannot be limited"
    if traits.stream and not model.supports_streaming:
        return "no_streaming", "Model does not support streaming"
    if traits.custom_temperature and not model.supports_temperature:
        return "unsupported_parameter", "Model does not accept a custom temperature"
    if traits.has_stop and not model.supports_stop:
        return "unsupported_parameter", "Model does not accept stop sequences"
    if traits.tools and not model.supports_tools:
        return "no_tools", "Model does not support tool calling"
    if traits.forced_tool and not model.supports_tool_choice:
        return "no_tool_choice", "Model cannot be made to call a tool"
    if traits.tools and traits.stream and not model.supports_streaming_tools:
        return "no_streaming_tools", "Model does not support streamed tool calls"
    if traits.single_tool_call and not profile.parallel_tool_calls:
        return "unsupported_parameter", "Model does not accept parallel_tool_calls=false"
    if traits.parallel_tools and not model.supports_parallel_tools:
        return "no_parallel_tools", "Model does not support parallel tool calls"
    if traits.strict_tools and not profile.strict_tools:
        return "unsupported_parameter", "Provider does not accept strict tools"
    if traits.json_format == "json_object" and not model.supports_json_mode:
        return "no_json_mode", "Model does not support JSON mode"
    if traits.json_format == "json_schema" and not model.supports_json_schema:
        return "no_json_schema", "Model does not support structured outputs"
    if traits.strict_schema and not model.supports_strict:
        return "no_strict_schema", "Model does not guarantee strict schemas"
    if traits.json_format == "json_schema":
        if traits.stream and not profile.schema_with_stream:
            return "incompatible_features", "Provider cannot stream structured outputs"
        if traits.tools and not profile.schema_with_tools:
            return "incompatible_features", "Provider cannot combine tools and structured outputs"
    if traits.max_tokens > model.max_output_tokens:
        return "output_limit", f"max_tokens exceeds the model limit of {model.max_output_tokens}"
    largest = traits.input_tokens if traits.largest_input is None else traits.largest_input
    if largest + traits.max_tokens > model.context_window:
        return "context_window", f"Request may not fit in {model.context_window} tokens"
    if signal.breaker == "open":
        return (
            "circuit_open",
            f"Circuit open; next probe in {signal.breaker_retry_in_ms / 1000:.1f}s",
        )
    if signal.health == "down":
        return "unhealthy", "Last health check failed"
    return None


def _smoothed(reports: list[CandidateReport]) -> dict[int, tuple[float, float]]:
    """(latency_ms, error_rate) per candidate after cold-start smoothing."""
    known = [r.signal.latency_ms for r in reports if r.signal.latency_ms and r.signal.samples]
    prior = median(known) if known else _FALLBACK_LATENCY_MS
    out: dict[int, tuple[float, float]] = {}
    for r in reports:
        n = min(r.signal.samples, MIN_SAMPLES)
        latency = r.signal.latency_ms if r.signal.latency_ms else prior
        errors = r.signal.error_rate or 0.0
        out[id(r)] = (
            max(1.0, (n * latency + (MIN_SAMPLES - n) * prior) / MIN_SAMPLES),
            n * errors / MIN_SAMPLES,
        )
    return out


def _tiebreak(r: CandidateReport) -> tuple[int, int, str]:
    return (r.rule.position, r.model.provider.priority, r.model.ref)


def rank(policy: PolicySpec, reports: list[CandidateReport], first: str | None = None) -> None:
    """Sorts reports in place and records scores. `first` is the round-robin pick."""
    smooth = _smoothed(reports)
    match policy.strategy:
        case "lowest_cost":
            for r in reports:
                r.score = r.estimated_micro
            reports.sort(key=lambda r: (r.estimated_micro, *_tiebreak(r)))
        case "lowest_latency":
            for r in reports:
                r.score = smooth[id(r)][0]
            reports.sort(key=lambda r: (smooth[id(r)][0], *_tiebreak(r)))
        case "balanced" if reports:
            cheapest = min(r.estimated_micro for r in reports)
            fastest = min(v[0] for v in smooth.values())
            total = sum(policy.weights.values()) or 1.0
            for r in reports:
                latency, errors = smooth[id(r)]
                availability = r.signal.availability
                r.parts = {
                    # +1 keeps the ratio defined for free local models.
                    "cost": (cheapest + 1) / (r.estimated_micro + 1),
                    "latency": fastest / latency,
                    "errors": 1 - errors,
                    "availability": 1.0 if availability is None else availability,
                }
                if r.signal.breaker == "half_open":
                    r.parts["availability"] *= 0.5
                r.score = sum(policy.weights.get(k, 0) * v for k, v in r.parts.items()) / total
            reports.sort(key=lambda r: (-(r.score or 0), *_tiebreak(r)))
        case "weighted_round_robin":
            for r in reports:
                r.score = r.rule.weight
            reports.sort(key=lambda r: (r.model.ref != first, -r.rule.weight, *_tiebreak(r)))
        case _:  # priority and direct
            reports.sort(key=_tiebreak)
    for i, r in enumerate(reports, 1):
        r.rank = i


def evaluate(
    policy: PolicySpec,
    traits: RequestTraits,
    signals: dict[str, Signal],
    *,
    team_local_only: bool = False,
) -> Decision:
    """Filters candidates. Call rank() afterwards, once any round-robin pick is known."""
    decision = Decision(policy.alias, policy.strategy, policy, [], [], required=traits.required())
    for rule in policy.rules:
        signal = signals.get(rule.model.ref, Signal())
        report = CandidateReport(rule.model, rule, signal)
        if rule.model.price:
            report.estimated_micro = rule.model.price.cost(traits.input_tokens, traits.max_tokens)
        if reason := exclusion(rule, policy, traits, signal, team_local_only):
            report.excluded, report.detail = reason
            decision.excluded.append(report)
        else:
            decision.ranked.append(report)
    if decision.ranked and all(r.signal.samples == 0 for r in decision.ranked):
        decision.notes.append("No recent measurements: latency and error scores use priors")
    return decision
