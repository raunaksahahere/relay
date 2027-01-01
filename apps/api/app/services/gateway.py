"""The gateway pipeline.

validate -> rate limit -> cache -> route -> [circuit -> slot -> reserve -> attempt]* -> settle

Order matters. The rate limit comes first because it is the cheapest check and protects
everything behind it. The cache comes before routing and budgets because a hit costs
nothing. Budget is reserved per attempt, immediately before the billable call.
"""

import asyncio
import base64
import contextlib
import json
import logging
import struct
import time
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Never
from uuid import UUID, uuid4

from opentelemetry.trace import Span
from sqlalchemy import bindparam, insert, update

from app.billing import budgets as billing
from app.caching.response_cache import CachedResponse, ResponseCache, cache_digest
from app.core.config import Settings
from app.core.db import DB_DOWN, Database, table
from app.core.errors import RelayError, bad_request, needs_rust, unavailable
from app.core.money import micro_to_usd
from app.core.redis import REDIS_DOWN
from app.core.tasks import TaskRegistry
from app.core.tokens import estimate_messages, estimate_text
from app.models import CircuitBreakerEvent, GatewayRequest, ProviderAttempt
from app.observability import metrics, tracing
from app.observability.events import EventBus
from app.observability.logging import request_id_var, trace_id_var
from app.providers.base import (
    CallContext,
    ChatMessage,
    Completion,
    EmbeddingCall,
    Embeddings,
    ErrorClass,
    ProviderAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    ToolCall,
    Usage,
    compact_json,
)
from app.providers.registry import ProviderRegistry
from app.rate_limiting.limiter import RateLimiter, buckets_for
from app.repositories.config import ConfigStore
from app.resilience.breaker import BreakerState, CircuitBreaker, Permit, Transition
from app.resilience.concurrency import ConcurrencyLimiter
from app.resilience.retry import (
    Backoff,
    RetryBudget,
    breaker_outcome,
    can_fall_back,
    can_retry_same,
)
from app.routing.engine import evaluate, rank
from app.routing.signals import SignalStore
from app.routing.types import (
    CandidateReport,
    Decision,
    ModelSpec,
    PolicySpec,
    RequestTraits,
    RuleSpec,
    TeamConfig,
)
from app.schemas.chat import ChatCompletionRequest, Message
from app.schemas.embeddings import EmbeddingRequest
from app.security.crypto import Secrets
from app.services.run import Attempt, Principal, Run

log = logging.getLogger("relay.gateway")

REJECTION_LOGS_PER_SECOND = 20

# Run by every request, so built once and on the tables (see app/billing/budgets.py).
_requests = table(GatewayRequest)
_ADD_REQUEST = insert(_requests)
_UPDATE_REQUEST = update(_requests).where(_requests.c.id == bindparam("request"))
_ADD_ATTEMPTS = insert(table(ProviderAttempt))
_BREAKER_VALUE = {"closed": 0, "half_open": 1, "open": 2}
# Reasons that describe the request, not provider availability.
_REQUEST_REASONS = {
    "no_streaming",
    "unsupported_parameter",
    "output_limit",
    "context_window",
    "wrong_kind",
    "no_tools",
    "no_tool_choice",
    "no_json_mode",
    "no_json_schema",
    "no_streaming_tools",
    "no_parallel_tools",
    "no_strict_schema",
    "incompatible_features",
}


@dataclass(slots=True)
class OpenStream:
    """A provider stream that has produced its first event, so it can be committed to."""

    first: StreamEvent
    rest: AsyncIterator[StreamEvent]


@dataclass(slots=True)
class GatewayResponse:
    headers: dict[str, str]
    json: dict[str, Any] | None = None
    stream: AsyncGenerator[bytes] | None = None


class Gateway:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        configs: ConfigStore,
        registry: ProviderRegistry,
        secrets: Secrets,
        limiter: RateLimiter,
        breaker: CircuitBreaker,
        concurrency: ConcurrencyLimiter,
        signals: SignalStore,
        retry_budget: RetryBudget,
        cache: ResponseCache,
        events: EventBus,
        tasks: TaskRegistry,
    ) -> None:
        self.settings = settings
        self.db = database
        self.configs = configs
        self.registry = registry
        self.secrets = secrets
        self.limiter = limiter
        self.breaker = breaker
        self.concurrency = concurrency
        self.signals = signals
        self.retry_budget = retry_budget
        self.cache = cache
        self.events = events
        self.tasks = tasks
        self._rejections: tuple[int, dict[UUID, int]] = (0, {})
        self.backoff = Backoff(
            settings.retry_base_ms, settings.retry_cap_ms, settings.retry_after_max_ms
        )

    # --- entry point ---------------------------------------------------------

    async def handle(
        self,
        principal: Principal,
        body: ChatCompletionRequest | EmbeddingRequest,
        span: Span,
        t0: float,
        auth_ms: float,
    ) -> GatewayResponse:
        config = await self.configs.get(principal.team_id, principal.config_version)
        if config.needs_rust:
            raise needs_rust("A control that this team uses")
        emit = None
        if config.kind == "lab":

            def emit(event: dict[str, Any]) -> None:
                self.events.publish(config.team_id, event)

        run = Run(principal, body, span, tracing.trace_id_of(span), t0, config, emit)
        request_id_var.set(str(run.id))
        trace_id_var.set(run.trace_id)
        span.set_attribute("relay.request_id", str(run.id))
        metrics.ACTIVE.inc()
        try:
            run.event("received", "Request received", model=body.model, stream=body.stream)
            who = "API key validated" if principal.api_key_id else "Session validated"
            run.event("auth", who, took_ms=round(auth_ms, 2))
            policy = self._resolve(run)
            self._size(run)
            await self._rate_limit(run)
            if hit := await self._cache_lookup(run):
                return await self._serve_cached(run, hit)
            decision = await self._route(run, policy)
            if isinstance(body, EmbeddingRequest):
                attempt, embedded = await self._attempts(run, decision, self._embed)
                return await self._complete_embeddings(run, attempt, embedded)
            if body.stream:
                opened: OpenStream
                attempt, opened = await self._attempts(run, decision, self._open_stream)
                return GatewayResponse(
                    self._headers(run), stream=self._stream_body(run, attempt, opened)
                )
            completion: Completion
            attempt, completion = await self._attempts(run, decision, self._chat)
            return await self._complete(run, attempt, completion)
        except RelayError as exc:
            await self._reject(run, exc)
            exc.headers = {**self._headers(run), **exc.headers}
            raise
        except asyncio.CancelledError:
            run.status, run.error_code = "cancelled", "client_disconnected"
            run.event("cancelled", "Client disconnected", "error")
            self.tasks.spawn(self._finish(run), "finish-cancelled")
            raise
        except Exception:
            run.status, run.error_code, run.http_status = "error", "internal_error", 500
            await self._finish(run)
            raise

    # --- validation and limits -----------------------------------------------

    def _resolve(self, run: Run) -> PolicySpec:
        """Maps the requested model to an alias policy or to a direct selection."""
        wanted, config = run.body.model, run.config
        allowed = run.principal.allowed_models
        policy = config.policies.get(wanted)
        if policy is None:
            exact = [m for m in config.models if m.ref == wanted]
            matches = exact or [m for m in config.models if m.upstream_id == wanted]
            if not matches:
                raise RelayError(
                    404,
                    "model_not_found",
                    f"Model '{wanted}' does not exist or is not available to this team",
                    param="model",
                )
            if run.body.relay.strategy:
                raise bad_request(
                    "relay.strategy applies only to model aliases such as relay/auto",
                    param="relay.strategy",
                )
            permitted = not allowed or wanted in allowed
            if not permitted:
                # A bare model name reaches every deployment of it, but the key may not.
                matches = [m for m in matches if m.ref in allowed]
                permitted = bool(matches)
            matches.sort(key=lambda m: (m.provider.priority, m.ref))
            policy = PolicySpec(
                alias=wanted,
                strategy="direct",
                rules=tuple(RuleSpec(m, i, 1) for i, m in enumerate(matches)),
                max_fallbacks=len(matches) - 1,
            )
        else:
            permitted = not allowed or wanted in allowed
            if run.body.relay.strategy:
                policy = replace(policy, strategy=run.body.relay.strategy)
        if not permitted:
            raise RelayError(
                403,
                "model_not_allowed",
                f"This API key may not use model '{wanted}'",
                type_="permission_error",
                param="model",
            )
        return policy

    def _size(self, run: Run) -> None:
        body = run.body
        if isinstance(body, EmbeddingRequest):
            run.input_estimate = sum(estimate_text(t) for t in body.inputs)
            return
        run.input_estimate = estimate_messages(_counted(m) for m in body.messages)
        # Definitions and schemas are part of the prompt the provider builds.
        run.input_estimate += sum(
            estimate_text(compact_json(v))
            for v in (body.tool_definitions(), body.output_format())
            if v
        )
        limit = self.settings.max_output_tokens
        run.max_tokens = body.output_limit or min(self.settings.default_max_output_tokens, limit)
        if run.max_tokens > limit:
            raise bad_request(
                f"max_tokens may not exceed {limit} on this gateway", param="max_tokens"
            )

    async def _rate_limit(self, run: Run) -> None:
        run.buckets = buckets_for(self.settings, run.config, run.principal.quota_keys)
        needed = run.input_estimate + run.max_tokens
        with tracing.child(run.span, "rate_limit", buckets=len(run.buckets)):
            try:
                run.limit = await self.limiter.acquire(run.buckets, needed)
            except REDIS_DOWN as exc:
                if self.settings.rate_limit_fail_mode == "closed":
                    raise unavailable(
                        "rate_limiter_unavailable",
                        "Quota state is unavailable, so the request was refused",
                    ) from exc
                log.warning("rate limiter unavailable: failing open")
                run.event("rate_limit", "Rate limiter unavailable; allowed by policy", "warn")
                return
        if run.limit.allowed:
            run.event("rate_limit", "Rate limit accepted", estimated_tokens=needed)
            return
        bucket = run.limit.denied_by
        assert bucket is not None
        metrics.RATE_LIMITED.labels(bucket.scope).inc()
        details = {
            "scope": bucket.scope,
            "metric": bucket.metric,
            "limit_per_minute": bucket.per_minute,
            "burst": bucket.burst,
            "requested": needed if bucket.metric == "tokens" else 1,
        }
        if run.limit.retry_after_ms < 0:
            raise RelayError(
                429,
                "request_exceeds_token_limit",
                f"This request may use {needed} tokens but the {bucket.scope} limit allows at "
                f"most {bucket.burst} at once. Lower max_tokens or shorten the prompt.",
                type_="rate_limit_error",
                details=details,
            )
        wait_s = max(1, -(-run.limit.retry_after_ms // 1000))
        raise RelayError(
            429,
            "rate_limit_exceeded",
            f"Rate limit reached: {bucket.per_minute} {bucket.metric} per minute "
            f"({bucket.scope}). Retry in {wait_s}s.",
            type_="rate_limit_error",
            headers={"Retry-After": str(wait_s)},
            details={**details, "retry_after_ms": run.limit.retry_after_ms},
        )

    # --- cache ---------------------------------------------------------------

    async def _cache_lookup(self, run: Run) -> CachedResponse | None:
        body = run.body
        if isinstance(body, EmbeddingRequest) or not run.config.cache_enabled:
            return None
        mode = body.relay.cache
        if mode == "bypass":
            run.cache_status = "bypass"
            run.event("cache", "Cache bypassed by request")
            return None
        if mode != "use" and body.temperature != 0:
            return None  # sampled output is not cached unless asked for
        run.cache_digest = cache_digest(
            run.config.version,
            {
                "model": body.model,
                "messages": [_cache_message(m) for m in body.messages],
                "temperature": body.temperature,
                "max_tokens": run.max_tokens,
                "stop": body.stop_list,
                "strategy": body.relay.strategy,
                **body.extras(),
            },
        )
        with tracing.child(run.span, "cache.lookup") as span:
            try:
                hit = await self.cache.get(run.config.team_id, run.cache_digest)
            except REDIS_DOWN:
                hit = None
            span.set_attribute("relay.cache.hit", hit is not None)
        run.cache_status = "hit" if hit else "miss"
        (metrics.CACHE_HITS if hit else metrics.CACHE_MISSES).inc()
        run.event("cache", "Cache hit" if hit else "Cache miss")
        return hit

    async def _serve_cached(self, run: Run, hit: CachedResponse) -> GatewayResponse:
        run.provider, run.model = hit.provider, hit.model
        run.saved_micro = hit.cost_micro
        run.status, run.http_status = "success", 200
        run.finish_reason, run.text = hit.finish_reason, hit.text
        run.tool_calls = tuple(ToolCall(**c) for c in hit.tool_calls)
        run.simulated = hit.provider.endswith("-sim")
        run.event("completed", "Served from cache; no provider was called")
        run.latency_ms = run.now_ms()
        await asyncio.shield(self.tasks.spawn(self._finish(run), "finish-cached"))
        usage = Usage(hit.input_tokens, hit.output_tokens)
        if run.body.stream:
            return GatewayResponse(self._headers(run), stream=self._cached_stream(run, usage))
        return GatewayResponse(self._headers(run), json=self._completion_json(run, usage))

    async def _cached_stream(self, run: Run, usage: Usage) -> AsyncGenerator[bytes]:
        delta: dict[str, Any] = {"role": "assistant", "content": run.text}
        if run.tool_calls:
            delta["tool_calls"] = [
                {"index": i, **c.as_openai()} for i, c in enumerate(run.tool_calls)
            ]
        yield self._chunk(run, delta)
        for part in self._closing_chunks(run, usage):
            yield part

    # --- routing -------------------------------------------------------------

    async def _route(self, run: Run, policy: PolicySpec) -> Decision:
        traits = _traits(run)
        with tracing.child(run.span, "routing.decide", strategy=policy.strategy) as span:
            decision = await self.decide(
                run.config,
                policy,
                traits,
                count_key=self.retry_budget.request_key(run.config.team_id),
            )
            if decision.ranked:
                span.set_attribute("relay.routing.selected", decision.ranked[0].model.ref)
            span.set_attribute("relay.routing.excluded", len(decision.excluded))
        run.decision = decision
        for c in decision.excluded:
            run.event(
                "excluded",
                f"{c.model.ref} excluded: {c.detail}",
                "warn",
                provider=c.model.provider.slug,
                reason=c.excluded,
            )
        if not decision.ranked:
            self._no_candidates(decision)
        top = decision.ranked[0]
        run.event(
            "routing",
            f"{top.model.ref} selected ({decision.strategy})",
            provider=top.model.provider.slug,
            model=top.model.upstream_id,
            strategy=decision.strategy,
        )
        return decision

    async def decide(
        self,
        config: TeamConfig,
        policy: PolicySpec,
        traits: RequestTraits,
        *,
        count_key: str | None = None,
        advance: bool = True,
    ) -> Decision:
        """Also used by the dashboard preview, with advance=False to leave state alone."""
        try:
            signals = await self.signals.snapshot([r.model for r in policy.rules], count_key)
            decision = evaluate(policy, traits, signals, team_local_only=config.local_only)
            pick = None
            if policy.strategy == "weighted_round_robin" and decision.ranked and advance:
                scope = f"{config.team_id}:{policy.alias}"
                pick = await self.signals.round_robin(scope, [c.rule for c in decision.ranked])
        except REDIS_DOWN:
            decision = evaluate(policy, traits, {}, team_local_only=config.local_only)
            decision.notes.append("Live signals unavailable; decided from configuration only")
            pick = None
        rank(policy, decision.ranked, pick)
        return decision

    @staticmethod
    def _no_candidates(decision: Decision) -> Never:
        reasons = {c.excluded for c in decision.excluded}
        details = {
            "excluded": [
                {"model": c.model.ref, "reason": c.excluded, "detail": c.detail}
                for c in decision.excluded
            ]
        }
        if reasons and reasons <= _REQUEST_REASONS:
            raise RelayError(
                400,
                "no_compatible_model",
                f"No model behind '{decision.alias}' supports this request: "
                + "; ".join(sorted({c.detail for c in decision.excluded})),
                details=details,
            )
        if reasons == {"engine_unsupported"}:
            # Trying again cannot help, so no Retry-After.
            raise RelayError(
                503,
                "no_eligible_provider",
                f"Every model behind '{decision.alias}' needs the Rust gateway, but this server "
                "runs the Python engine. Set RELAY_GATEWAY_ENGINE=rust, or use a model of an "
                "OpenAI, Anthropic, Ollama or simulated provider.",
                type_="service_unavailable",
                details=details,
            )
        raise RelayError(
            503,
            "no_eligible_provider",
            f"No provider is currently available for '{decision.alias}'",
            type_="service_unavailable",
            headers={"Retry-After": "5"},
            details=details,
        )

    # --- attempts, retries and fallback --------------------------------------

    async def _attempts(self, run: Run, decision: Decision, call: Any) -> tuple[Attempt, Any]:
        policy = decision.policy
        budget_ms = min(policy.deadline_ms, self.settings.max_deadline_ms)
        last: ProviderError | None = None
        budget_error: billing.BudgetExceeded | None = None
        used_candidates = 0

        for candidate in decision.ranked:
            if used_candidates > policy.max_fallbacks:
                run.event("fallback", "Fallback limit reached", "error")
                break
            retries = 0
            backoff_ms = 0.0
            while True:
                remaining_ms = budget_ms - run.now_ms()
                if remaining_ms <= 0:
                    raise self._deadline(run, policy)
                try:
                    attempt = await self._begin(
                        run, candidate, policy, remaining_ms, backoff_ms, last
                    )
                except billing.BudgetExceeded as exc:
                    budget_error = exc
                    self._budget_blocked(run, candidate, exc)
                    break
                if attempt is None:
                    break  # circuit open or provider saturated: try the next candidate
                if retries == 0:
                    used_candidates += 1
                try:
                    result = await self._call(run, attempt, policy, remaining_ms, call)
                    return attempt, result
                except ProviderError as exc:
                    last = exc
                    await self._attempt_failed(run, attempt, exc)
                except asyncio.CancelledError:
                    self._attempt_cancelled(run, attempt)
                    raise

                limit = candidate.model.provider.max_retries
                allowed = policy.max_retries if limit is None else min(limit, policy.max_retries)
                if not can_retry_same(last) or retries >= allowed:
                    break
                delay = self.backoff.delay_ms(retries, last)
                if delay is None:
                    run.event(
                        "retry",
                        "Provider asked for a longer wait than allowed",
                        "warn",
                        retry_after_s=last.retry_after,
                    )
                    break
                if delay >= budget_ms - run.now_ms():
                    break
                if not await self._retry_allowed(run):
                    run.event("retry", "Retry budget exhausted; not retrying", "warn")
                    break
                metrics.RETRIES.labels(candidate.model.provider.slug, last.kind).inc()
                run.event(
                    "retry",
                    f"Retrying {candidate.model.ref} in {delay:.0f}ms",
                    "warn",
                    provider=candidate.model.provider.slug,
                    delay_ms=round(delay),
                )
                with tracing.child(run.span, "retry.backoff", delay_ms=delay):
                    await asyncio.sleep(delay / 1000)
                backoff_ms = delay
                retries += 1

            if last and not can_fall_back(last, policy.fallback_on_timeout):
                break

        raise self._exhausted(run, last, budget_error)

    async def _retry_allowed(self, run: Run) -> bool:
        try:
            return await self.retry_budget.try_spend(run.config.team_id)
        except REDIS_DOWN:
            return False

    async def _begin(
        self,
        run: Run,
        candidate: CandidateReport,
        policy: PolicySpec,
        remaining_ms: float,
        backoff_ms: float,
        previous: ProviderError | None,
    ) -> Attempt | None:
        """Circuit check, concurrency slot and budget hold, in order of cost."""
        model, provider = candidate.model, candidate.model.provider
        lease_ms = int(remaining_ms) + self.settings.max_deadline_ms
        probe_lease_ms = (
            min(int(remaining_ms), policy.attempt_timeout_ms, provider.timeout_ms) + 5000
        )
        try:
            permit = await self.breaker.acquire(provider.id, provider.breaker, probe_lease_ms)
            if permit.transition:
                self._breaker_moved(run, model, permit.transition, "Open period elapsed")
            if not permit.allowed:
                run.event(
                    "circuit",
                    f"{provider.slug} skipped: circuit {permit.state}",
                    "warn",
                    provider=provider.slug,
                    state=permit.state,
                )
                return None
            slot = await self.concurrency.acquire(provider.id, provider.max_concurrency, lease_ms)
        except REDIS_DOWN:
            # Reached only when quotas fail open; without shared state every call is allowed.
            permit, slot = Permit(True, BreakerState.CLOSED), "local"
        if slot is None:
            await self._record_breaker(run, model, permit, "neutral", "")
            run.event(
                "concurrency",
                f"{provider.slug} skipped: at its concurrency limit",
                "warn",
                provider=provider.slug,
            )
            return None

        number = len(run.attempts) + 1
        started_at = datetime.now(UTC)
        try:
            with tracing.child(run.span, "budget.reserve", amount_micro=candidate.estimated_micro):
                await self._reserve(run, candidate, number, started_at, remaining_ms)
        except BaseException:
            await self._free(run, model, permit, slot)
            raise

        before = run.attempts[-1].candidate if run.attempts else None
        is_fallback = before is not None and before is not candidate
        if is_fallback and before is not None:
            metrics.FALLBACKS.labels(before.model.provider.slug, provider.slug).inc()
            run.event(
                "fallback",
                f"Falling back to {model.ref}",
                "warn",
                provider=provider.slug,
                model=model.upstream_id,
                reason=previous.kind if previous else None,
            )
        attempt = Attempt(
            no=number,
            candidate=candidate,
            permit=permit,
            slot=slot,
            span=tracing.start_child(
                run.span,
                "provider.attempt",
                **{
                    "relay.provider": provider.slug,
                    "relay.model": model.upstream_id,
                    "relay.attempt": number,
                    "relay.fallback": is_fallback,
                    "relay.probe": permit.is_probe,
                },
            ),
            started_at=started_at,
            started_ms=run.now_ms(),
            reserved_micro=candidate.estimated_micro,
            is_fallback=is_fallback,
            backoff_ms=backoff_ms,
        )
        run.attempts.append(attempt)
        run.simulated = run.simulated or provider.kind == "mock"
        label = "Probing" if permit.is_probe else "Calling"
        run.event(
            "attempt",
            f"{label} {model.ref} (attempt {number})",
            provider=provider.slug,
            model=model.upstream_id,
            attempt=number,
            probe=permit.is_probe or None,
        )
        return attempt

    async def _reserve(
        self,
        run: Run,
        candidate: CandidateReport,
        number: int,
        now: datetime,
        remaining_ms: float,
    ) -> None:
        grace = timedelta(
            milliseconds=remaining_ms + self.settings.max_deadline_ms,
            seconds=self.settings.reservation_grace_seconds,
        )
        chosen = billing.applicable(run.config.budgets, run.principal.quota_keys)
        if run.persisted and not chosen:
            return
        try:
            async with self.db.tx() as db:
                if not run.persisted:
                    # Written first, so a crash leaves a visible record for reconciliation.
                    await db.execute(_ADD_REQUEST, self._row(run))
                await billing.reserve(
                    db,
                    chosen,
                    team_id=run.config.team_id,
                    request_id=run.id,
                    attempt_no=number,
                    amount_micro=candidate.estimated_micro,
                    now=now,
                    expires_at=now + grace,
                )
        except billing.BudgetExceeded:
            raise
        except DB_DOWN as exc:
            raise unavailable("accounting_unavailable", "Accounting store is unavailable") from exc
        run.persisted = True
        if chosen:
            run.event(
                "budget",
                f"Budget reserved: ${micro_to_usd(candidate.estimated_micro)}",
                amount_micro=candidate.estimated_micro,
            )

    def _budget_blocked(
        self, run: Run, candidate: CandidateReport, exc: billing.BudgetExceeded
    ) -> None:
        candidate.excluded = "budget"
        candidate.detail = (
            f"Needs up to ${micro_to_usd(exc.needed_micro)}; '{exc.budget.name}' has "
            f"${micro_to_usd(max(0, exc.budget.limit_micro - exc.committed_micro))} left"
        )
        metrics.BUDGET_REJECTIONS.labels(exc.budget.period).inc()
        run.event(
            "budget",
            f"{candidate.model.ref} skipped: {candidate.detail}",
            "error",
            provider=candidate.model.provider.slug,
        )

    async def _call(
        self, run: Run, attempt: Attempt, policy: PolicySpec, remaining_ms: float, call: Any
    ) -> Any:
        model, provider = attempt.candidate.model, attempt.candidate.model.provider
        limit_ms = min(provider.timeout_ms, policy.attempt_timeout_ms, remaining_ms)
        idle_ms = self.settings.stream_idle_timeout_ms if run.body.stream else 0
        request = _provider_request(run, model)
        key = provider.credential_ciphertext
        try:
            api_key = self.secrets.decrypt(key) if key else None
        except RuntimeError as exc:
            raise ProviderError(ErrorClass.INVALID_CREDENTIALS, str(exc)) from exc
        ctx = CallContext(
            provider_id=provider.id,
            slug=provider.slug,
            base_url=provider.base_url,
            api_key=api_key,
            timeout_s=max(limit_ms, idle_ms) / 1000,
            connect_timeout_s=provider.connect_timeout_ms / 1000,
        )
        try:
            async with asyncio.timeout(limit_ms / 1000):
                return await call(self.registry.get(provider.kind), request, ctx)
        except TimeoutError as exc:
            raise ProviderError(
                ErrorClass.TIMEOUT, f"No response within {limit_ms:.0f}ms", may_have_executed=True
            ) from exc

    @staticmethod
    async def _chat(
        adapter: ProviderAdapter, request: ProviderRequest, ctx: CallContext
    ) -> Completion:
        return await adapter.chat(request, ctx)

    @staticmethod
    async def _embed(
        adapter: ProviderAdapter, request: EmbeddingCall, ctx: CallContext
    ) -> Embeddings:
        return await adapter.embed(request, ctx)

    @staticmethod
    async def _open_stream(
        adapter: ProviderAdapter, request: ProviderRequest, ctx: CallContext
    ) -> OpenStream:
        """Waits for the first real event. Until then a fallback is invisible to the client."""
        events = adapter.stream(request, ctx)
        try:
            async for event in events:
                if event.text or event.finish_reason or event.tool:
                    return OpenStream(event, events)
        except BaseException:
            await _close(events)
            raise
        raise ProviderError(
            ErrorClass.INTERNAL, "Provider sent an empty stream", may_have_executed=True
        )

    # --- attempt outcomes ----------------------------------------------------

    def _price_failure(self, run: Run, attempt: Attempt) -> None:
        """Charges a failed attempt only if the provider may have billed it."""
        error, model = attempt.error, attempt.candidate.model
        assert model.price is not None
        if error is not None and not error.may_have_executed:
            return
        if received := attempt.received:
            # Interrupted mid-answer: we know what arrived, not what was generated.
            attempt.usage = Usage(run.input_estimate, estimate_text(received))
            attempt.cost_status = "estimated"
            attempt.cost_micro = model.price.cost(
                attempt.usage.input_tokens, attempt.usage.output_tokens
            )
        else:
            # Nothing arrived. Assume the most the attempt could have cost.
            attempt.usage = Usage(run.input_estimate, 0)
            attempt.cost_status = "unknown"
            attempt.cost_micro = attempt.reserved_micro

    async def _attempt_failed(self, run: Run, attempt: Attempt, error: ProviderError) -> None:
        attempt.error = error
        attempt.status = "failed"
        attempt.latency_ms = run.now_ms() - attempt.started_ms
        self._price_failure(run, attempt)
        provider = attempt.candidate.model.provider
        run.event(
            "attempt_failed",
            f"{provider.slug} failed: {error.message}",
            "error",
            provider=provider.slug,
            attempt=attempt.no,
            error_class=error.kind,
            took_ms=round(attempt.latency_ms, 1),
            charged_micro=attempt.cost_micro or None,
        )
        tracing.fail(attempt.span, error.kind)
        attempt.span.set_attribute("relay.error_class", error.kind)
        await asyncio.shield(self.tasks.spawn(self._close_attempt(run, attempt), "close-attempt"))

    def _attempt_cancelled(self, run: Run, attempt: Attempt) -> None:
        attempt.status = "cancelled"
        attempt.latency_ms = run.now_ms() - attempt.started_ms
        self._price_failure(run, attempt)
        tracing.fail(attempt.span, "cancelled")

    async def _close_attempt(self, run: Run, attempt: Attempt) -> None:
        """Settles money first, then frees shared state. Safe to call twice."""
        if attempt.closed:
            return
        attempt.closed = True
        with tracing.child(run.span, "usage.settle", cost_micro=attempt.cost_micro):
            await self._settle(run, attempt)
        model = attempt.candidate.model
        provider = model.provider
        if attempt.status == "success":
            outcome, reason = "success", "Probes succeeded"
        elif attempt.error:
            outcome = breaker_outcome(attempt.error)
            reason = f"{attempt.error.kind}: {attempt.error.message}"
        else:
            outcome, reason = "neutral", ""
        await self._free(run, model, attempt.permit, attempt.slot, outcome, reason)
        if outcome != "neutral":
            timed = attempt.ttft_ms if run.body.stream else attempt.latency_ms
            with contextlib.suppress(*REDIS_DOWN):
                await self.signals.observe(
                    model, timed if outcome == "success" else None, outcome == "failure"
                )
        slug, name = provider.slug, model.upstream_id
        metrics.PROVIDER_REQUESTS.labels(slug, name, attempt.status).inc()
        metrics.PROVIDER_LATENCY.labels(slug).observe(attempt.latency_ms / 1000)
        if attempt.error:
            metrics.PROVIDER_ERRORS.labels(slug, attempt.error.kind).inc()
        if attempt.usage and attempt.cost_status != "none":
            metrics.TOKENS.labels(slug, name, "input").inc(attempt.usage.input_tokens)
            metrics.TOKENS.labels(slug, name, "output").inc(attempt.usage.output_tokens)
            metrics.COST.labels(slug, name, attempt.cost_status).inc(attempt.cost_micro / 1e6)
        attempt.span.end()

    async def _settle(self, run: Run, attempt: Attempt) -> None:
        for wait in (0.05, 0.25, 1.0, None):
            try:
                async with self.db.tx() as db:
                    if attempt.cost_status == "none":
                        await billing.release(db, run.id, attempt.no)
                    else:
                        await billing.settle(db, self._charge(run, attempt))
                return
            except Exception:
                if wait is None:
                    # The hold stays active and the reconciler charges it once it expires.
                    log.exception("settlement failed", extra={"attempt": attempt.no})
                    return
                await asyncio.sleep(wait)

    @staticmethod
    def _charge(run: Run, attempt: Attempt) -> billing.Charge:
        model = attempt.candidate.model
        usage = attempt.usage or Usage(0, 0)
        assert model.price is not None
        return billing.Charge(
            team_id=run.config.team_id,
            api_key_id=run.principal.api_key_id,
            request_id=run.id,
            attempt_no=attempt.no,
            provider=model.provider.slug,
            model=model.upstream_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            estimated_micro=attempt.reserved_micro,
            cost_micro=attempt.cost_micro,
            cost_status=attempt.cost_status,
            price_version=model.price.version,
            started_at=attempt.started_at,
            cached_tokens=usage.cached_tokens,
        )

    async def _free(
        self,
        run: Run,
        model: ModelSpec,
        permit: Permit,
        slot: str,
        outcome: str = "neutral",
        reason: str = "",
    ) -> None:
        with contextlib.suppress(*REDIS_DOWN):
            await self.concurrency.release(model.provider.id, slot)
        await self._record_breaker(run, model, permit, outcome, reason)

    async def _record_breaker(
        self, run: Run, model: ModelSpec, permit: Permit, outcome: str, reason: str
    ) -> None:
        provider = model.provider
        try:
            moved = await self.breaker.record(provider.id, provider.breaker, permit, outcome)
        except REDIS_DOWN:
            return
        if moved:
            self._breaker_moved(run, model, moved, reason)

    def _breaker_moved(self, run: Run, model: ModelSpec, moved: Transition, reason: str) -> None:
        provider = model.provider
        metrics.BREAKER_TRANSITIONS.labels(provider.slug, moved.to_state).inc()
        metrics.BREAKER_STATE.labels(run.config.slug, provider.slug).set(
            _BREAKER_VALUE[moved.to_state]
        )
        run.event(
            "breaker",
            f"{provider.slug} circuit {moved.from_state} → {moved.to_state}",
            "ok" if moved.to_state == "closed" else "warn",
            provider=provider.slug,
            state=moved.to_state,
        )
        log.warning(
            "circuit breaker transition",
            extra={"provider": provider.slug, "to": moved.to_state, "reason": reason},
        )

        async def store() -> None:
            async with self.db.tx() as db:
                await db.execute(
                    insert(CircuitBreakerEvent).values(
                        id=uuid4(),
                        team_id=run.config.team_id,
                        provider_id=provider.id,
                        from_state=moved.from_state,
                        to_state=moved.to_state,
                        reason=reason[:200],
                    )
                )

        self.tasks.spawn(store(), "breaker-event")

    # --- completion ----------------------------------------------------------

    def _succeed(
        self,
        run: Run,
        attempt: Attempt,
        text: str,
        finish: str,
        usage: Usage | None,
        calls: tuple[ToolCall, ...] = (),
    ) -> None:
        model = attempt.candidate.model
        assert model.price is not None
        attempt.status = "success"
        attempt.latency_ms = run.now_ms() - attempt.started_ms
        if usage:
            # A charge is exact when both the tokens and the price are.
            attempt.cost_status = "estimated" if model.price.is_maximum else "metered"
        else:
            generated = text + "".join(c.name + c.arguments for c in calls)
            usage = Usage(run.input_estimate, estimate_text(generated))
            attempt.cost_status = "estimated"
        attempt.usage = usage
        attempt.cost_micro = model.price.charge(
            usage.input_tokens, usage.output_tokens, usage.cached_tokens, usage.cache_write_tokens
        )
        run.provider, run.model = model.provider.slug, model.upstream_id
        run.text, run.finish_reason, run.tool_calls = text, finish, calls
        run.status, run.http_status = "success", 200

    async def _complete(
        self, run: Run, attempt: Attempt, completion: Completion
    ) -> GatewayResponse:
        self._succeed(
            run,
            attempt,
            completion.text,
            completion.finish_reason,
            completion.usage,
            completion.tool_calls,
        )
        run.event(
            "response",
            f"Response received from {run.provider}",
            provider=run.provider,
            attempt=attempt.no,
            took_ms=round(attempt.latency_ms, 1),
            upstream=None,
        )
        await asyncio.shield(self.tasks.spawn(self._finish(run), "finish"))
        return GatewayResponse(self._headers(run), json=self._completion_json(run, run.tokens))

    async def _complete_embeddings(
        self, run: Run, attempt: Attempt, result: Embeddings
    ) -> GatewayResponse:
        body = run.body
        assert isinstance(body, EmbeddingRequest)
        self._succeed(run, attempt, "", "stop", result.usage)
        run.finish_reason, run.vectors = None, result.vectors
        run.event(
            "response",
            f"Embeddings received from {run.provider}",
            provider=run.provider,
            attempt=attempt.no,
            took_ms=round(attempt.latency_ms, 1),
        )
        await asyncio.shield(self.tasks.spawn(self._finish(run), "finish"))
        used = run.tokens.input_tokens
        data = [
            {"object": "embedding", "index": i, "embedding": _encoded(v, body.encoding_format)}
            for i, v in enumerate(result.vectors)
        ]
        return GatewayResponse(
            self._headers(run),
            json={
                "object": "list",
                "data": data,
                "model": run.model,
                "usage": {"prompt_tokens": used, "total_tokens": used},
                "relay": self._meta(run),
            },
        )

    async def _stream_body(
        self, run: Run, attempt: Attempt, opened: OpenStream
    ) -> AsyncGenerator[bytes]:
        """Forwards a committed stream. From here on the provider can no longer change."""
        model = attempt.candidate.model
        run.provider, run.model = model.provider.slug, model.upstream_id
        attempt.ttft_ms = run.now_ms() - attempt.started_ms
        run.ttft_ms = run.now_ms()
        metrics.TTFT.labels(model.provider.slug).observe(run.ttft_ms / 1000)
        run.event("first_token", f"First token from {run.provider}", provider=run.provider)
        span = tracing.start_child(run.span, "response.stream")
        finish: str | None = None
        usage: Usage | None = None
        event = opened.first
        try:
            yield self._chunk(run, {"role": "assistant", "content": ""})
            while True:
                if event.text:
                    attempt.text.append(event.text)
                    yield self._chunk(run, {"content": event.text})
                if delta := event.tool:
                    attempt.add(delta)
                    piece: dict[str, Any] = {"arguments": delta.arguments}
                    call: dict[str, Any] = {"index": delta.index, "function": piece}
                    if delta.id:
                        call |= {"id": delta.id, "type": "function"}
                        piece["name"] = delta.name
                    yield self._chunk(run, {"tool_calls": [call]})
                finish = event.finish_reason or finish
                usage = event.usage or usage
                try:
                    event = await self._next_event(run, opened.rest)
                except StopAsyncIteration:
                    break
            self._succeed(
                run,
                attempt,
                "".join(attempt.text),
                finish or "stop",
                usage,
                attempt.tool_calls(),
            )
            run.event(
                "response",
                "Stream completed",
                provider=run.provider,
                took_ms=round(attempt.latency_ms, 1),
            )
            await asyncio.shield(self.tasks.spawn(self._finish(run), "finish-stream"))
            for part in self._closing_chunks(run, run.tokens):
                yield part
        except ProviderError as exc:
            run.status, run.http_status = "interrupted", 200
            run.error_code, run.error_message = "stream_interrupted", exc.message
            run.text, run.tool_calls = "".join(attempt.text), attempt.tool_calls()
            await self._attempt_failed(run, attempt, exc)
            run.event(
                "interrupted",
                "Stream interrupted after content was sent; not switching provider",
                "error",
                provider=run.provider,
            )
            await asyncio.shield(self.tasks.spawn(self._finish(run), "finish-interrupted"))
            error = RelayError(
                502,
                "stream_interrupted",
                f"The provider stream was interrupted after partial output: {exc.message}",
                type_="provider_error",
                details={"relay": self._meta(run)},
            )
            yield b"data: " + json.dumps(error.body(str(run.id))).encode() + b"\n\n"
        finally:
            await _close(opened.rest)
            if not run.finished:
                # The client went away: stop upstream and charge for what was produced.
                run.status, run.error_code = "cancelled", "client_disconnected"
                run.text, run.tool_calls = "".join(attempt.text), attempt.tool_calls()
                run.event("cancelled", "Client disconnected; upstream closed", "error")
                self._attempt_cancelled(run, attempt)
                await asyncio.shield(self.tasks.spawn(self._finish(run), "finish-disconnect"))
            span.end()

    async def _next_event(self, run: Run, events: AsyncIterator[StreamEvent]) -> StreamEvent:
        # The policy deadline governs time to first token; after that, a stalled stream is
        # bounded by the idle timeout and a long one by the gateway-wide maximum.
        left = min(
            self.settings.stream_idle_timeout_ms, self.settings.max_deadline_ms - run.now_ms()
        )
        try:
            async with asyncio.timeout(max(left, 0) / 1000):
                return await anext(events)
        except TimeoutError as exc:
            raise ProviderError(
                ErrorClass.TIMEOUT, "Provider stream stalled", may_have_executed=True
            ) from exc

    async def _reject(self, run: Run, exc: RelayError) -> None:
        run.http_status, run.error_code = exc.status, exc.code
        run.error_message = exc.message[:500]
        run.status = {
            "rate_limit_exceeded": "rate_limited",
            "request_exceeds_token_limit": "rate_limited",
            "budget_exceeded": "budget_rejected",
        }.get(exc.code, "error" if exc.status >= 500 or run.attempts else "rejected")
        run.event("rejected", exc.message, "error", code=exc.code)
        await asyncio.shield(self.tasks.spawn(self._finish(run), "finish-rejected"))

    async def _finish(self, run: Run) -> None:
        """Closes attempts and writes the final record. Runs exactly once per request."""
        if run.finished:
            return
        run.finished = True
        for attempt in run.attempts:
            await self._close_attempt(run, attempt)
        if run.attempts:
            run.event(
                "settled",
                f"Usage recorded: ${micro_to_usd(run.cost_micro)}",
                cost_micro=run.cost_micro,
                cost_status=run.cost_status,
            )
        if run.latency_ms is None:
            run.latency_ms = run.now_ms()
        run.provider_wait_ms = sum(a.latency_ms + a.backoff_ms for a in run.attempts)
        used = run.tokens
        with contextlib.suppress(*REDIS_DOWN):
            if run.limit and run.limit.allowed:
                await self.limiter.reconcile(
                    run.buckets,
                    run.input_estimate + run.max_tokens,
                    used.input_tokens + used.output_tokens,
                )
            # An answer cut short of the requested format is not worth repeating.
            broken = getattr(run.body, "response_format", None) is not None and (
                run.finish_reason not in ("stop", "tool_calls")
            )
            if (
                run.status == "success"
                and run.cache_digest
                and run.cache_status == "miss"
                and not broken
            ):
                await self.cache.put(
                    run.config.team_id,
                    run.cache_digest,
                    CachedResponse(
                        run.text,
                        run.finish_reason or "stop",
                        run.provider or "",
                        run.model or "",
                        used.input_tokens,
                        used.output_tokens,
                        run.attempts[-1].cost_micro,
                        [asdict(c) for c in run.tool_calls],
                    ),
                    run.config.cache_ttl_seconds,
                )
        try:
            # What reached a provider or is stored already is always written. The rest is capped.
            if (
                run.attempts
                or run.persisted
                or run.status == "success"
                or self._may_log_rejection(run.config.team_id)
            ):
                await self._persist(run)
        except Exception:
            log.exception("request record could not be written")
        self._observe(run)

    def _may_log_rejection(self, team_id: UUID) -> bool:
        """Rejections are cheap to send, so storing each one would let a flood reach
        PostgreSQL. Beyond this per-worker cap they are only counted in metrics."""
        second = int(time.time())
        if self._rejections[0] != second:
            self._rejections = (second, {})
        counts = self._rejections[1]
        counts[team_id] = counts.get(team_id, 0) + 1
        return counts[team_id] <= REJECTION_LOGS_PER_SECOND

    async def _persist(self, run: Run) -> None:
        async with self.db.tx() as db:
            row = _storable(self._row(run))
            if run.persisted:
                row["request"] = row.pop("id")
                await db.execute(_UPDATE_REQUEST, row)
            else:
                await db.execute(_ADD_REQUEST, row)
            if run.attempts:
                attempts = [_storable(self._attempt_row(run, a)) for a in run.attempts]
                await db.execute(_ADD_ATTEMPTS, attempts)

    def _row(self, run: Run) -> dict[str, Any]:
        body, used = run.body, run.tokens
        done = run.status != "in_progress"
        overhead = None
        if done and run.latency_ms is not None:
            overhead = max(0.0, run.latency_ms - run.provider_wait_ms)
        return {
            "id": run.id,
            "team_id": run.config.team_id,
            "api_key_id": run.principal.api_key_id,
            "user_id": run.principal.user_id,
            "source": run.principal.source,
            "simulated": run.simulated or run.config.kind == "lab",
            "requested_model": body.model,
            "strategy": run.decision.strategy if run.decision else None,
            "provider": run.provider,
            "model": run.model,
            "status": run.status,
            "http_status": run.http_status,
            "error_code": run.error_code,
            "error_message": run.error_message,
            "stream": body.stream,
            "input_tokens": used.input_tokens,
            "output_tokens": used.output_tokens,
            "cost_micro": run.cost_micro,
            "cost_status": run.cost_status,
            "saved_micro": run.saved_micro,
            "latency_ms": run.latency_ms,
            "ttft_ms": run.ttft_ms,
            "overhead_ms": overhead,
            "attempt_count": len(run.attempts),
            "fallback_count": run.fallback_count,
            "cache_status": run.cache_status,
            "finish_reason": run.finish_reason,
            "routing": run.decision.as_json() if run.decision else {},
            "timeline": run.timeline,
            "params": _params(run),
            "content": _content(run) if run.config.log_content and done else None,
            "trace_id": run.trace_id,
            "created_at": run.created_at,
            "completed_at": datetime.now(UTC) if done else None,
        }

    @staticmethod
    def _attempt_row(run: Run, a: Attempt) -> dict[str, Any]:
        model, usage = a.candidate.model, a.usage or Usage(0, 0)
        return {
            "id": uuid4(),
            "request_id": run.id,
            "team_id": run.config.team_id,
            "provider_id": model.provider.id,
            "attempt_no": a.no,
            "provider": model.provider.slug,
            "model": model.upstream_id,
            "status": a.status,
            "error_class": a.error_class,
            "error_message": a.error.message if a.error else None,
            "http_status": a.error.status if a.error else None,
            "is_fallback": a.is_fallback,
            "is_probe": a.permit.is_probe,
            "started_ms": round(a.started_ms, 2),
            "latency_ms": round(a.latency_ms, 2),
            "ttft_ms": a.ttft_ms,
            "backoff_ms": a.backoff_ms,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_input_tokens": usage.cached_tokens,
            "cost_micro": a.cost_micro,
            "cost_status": a.cost_status,
            "created_at": a.started_at,
        }

    def _observe(self, run: Run) -> None:
        latency = (run.latency_ms or 0) / 1000
        metrics.ACTIVE.dec()
        metrics.REQUESTS.labels(
            run.status, run.principal.source, str(run.body.stream).lower()
        ).inc()
        metrics.DURATION.labels(run.status).observe(latency)
        if run.status == "success":
            metrics.OVERHEAD.observe(max(0.0, latency - run.provider_wait_ms / 1000))
        run.span.set_attribute("relay.status", run.status)
        run.span.set_attribute("relay.cost_micro", run.cost_micro)
        if run.status not in ("success", "cancelled"):
            tracing.fail(run.span, run.error_code or run.status)
        run.span.end()
        used = run.tokens
        self.events.publish(
            run.config.team_id,
            {
                "type": "request",
                "request_id": str(run.id),
                "created_at": run.created_at.isoformat(),
                "requested_model": run.body.model,
                "provider": run.provider,
                "model": run.model,
                "status": run.status,
                "error_code": run.error_code,
                "latency_ms": round(run.latency_ms or 0, 1),
                "cost_micro": run.cost_micro,
                "tokens": used.input_tokens + used.output_tokens,
                "attempts": len(run.attempts),
                "fallback_count": run.fallback_count,
                "cache_status": run.cache_status,
                "simulated": run.simulated or run.config.kind == "lab",
                "source": run.principal.source,
            },
        )
        log.info(
            "request completed",
            extra={
                "status": run.status,
                "http_status": run.http_status,
                "error_code": run.error_code,
                "team_id": str(run.config.team_id),
                "provider": run.provider,
                "model": run.model,
                "latency_ms": round(run.latency_ms or 0, 1),
                "attempts": len(run.attempts),
                "fallbacks": run.fallback_count,
                "cost_micro": run.cost_micro,
                "cache": run.cache_status,
            },
        )

    # --- errors --------------------------------------------------------------

    @staticmethod
    def _deadline(run: Run, policy: PolicySpec) -> RelayError:
        return RelayError(
            504,
            "deadline_exceeded",
            f"The request did not finish within its {policy.deadline_ms}ms deadline",
            type_="timeout_error",
            details={"attempts": _attempt_summary(run)},
        )

    @staticmethod
    def _exhausted(
        run: Run, last: ProviderError | None, budget: billing.BudgetExceeded | None
    ) -> RelayError:
        details: dict[str, Any] = {"attempts": _attempt_summary(run)}
        if budget is not None and last is None:
            b = budget.budget
            return RelayError(
                402,
                "budget_exceeded",
                f"The {b.period} budget '{b.name}' cannot cover this request, which may cost up "
                f"to ${micro_to_usd(budget.needed_micro)}",
                type_="budget_error",
                details={
                    "budget": b.name,
                    "period": b.period,
                    "limit_usd": micro_to_usd(b.limit_micro),
                    "committed_usd": micro_to_usd(budget.committed_micro),
                    "requested_usd": micro_to_usd(budget.needed_micro),
                },
            )
        if last is None:
            return RelayError(
                503,
                "no_eligible_provider",
                "Every eligible provider is unavailable right now",
                type_="service_unavailable",
                headers={"Retry-After": "5"},
                details=details,
            )
        if last.kind is ErrorClass.CONTENT_POLICY:
            return RelayError(400, "content_policy_violation", last.message, details=details)
        if last.kind is ErrorClass.INVALID_REQUEST:
            return RelayError(400, "provider_rejected_request", last.message, details=details)
        if last.kind is ErrorClass.TIMEOUT:
            return RelayError(
                504,
                "provider_timeout",
                "The provider did not respond in time",
                type_="timeout_error",
                details=details,
            )
        if last.kind is ErrorClass.RATE_LIMITED:
            wait = max(1, round(last.retry_after or 1))
            return RelayError(
                503,
                "provider_rate_limited",
                "The provider is rate limiting",
                type_="provider_error",
                headers={"Retry-After": str(wait)},
                details=details,
            )
        return RelayError(
            502,
            "provider_error",
            f"All provider attempts failed: {last.message}",
            type_="provider_error",
            details=details,
        )

    # --- response shapes -----------------------------------------------------

    def _headers(self, run: Run) -> dict[str, str]:
        """Only facts known now: a streamed response has no final latency or cost yet."""
        headers = {"X-Relay-Request-Id": str(run.id), "X-Relay-Cache": run.cache_status}
        if run.provider or run.attempts:
            last = run.attempts[-1].candidate.model if run.attempts else None
            headers["X-Relay-Provider"] = run.provider or (last.provider.slug if last else "")
            headers["X-Relay-Model"] = run.model or (last.upstream_id if last else "")
            headers["X-Relay-Fallback-Count"] = str(run.fallback_count)
        if run.latency_ms is not None:
            headers["X-Relay-Latency-Ms"] = f"{run.latency_ms:.0f}"
        if run.limit:
            requests = [b for b in run.buckets if b.metric == "requests"]
            if requests:
                tightest = min(requests, key=lambda b: run.limit.remaining[b.key])  # type: ignore[union-attr]
                headers["X-RateLimit-Limit"] = str(tightest.per_minute)
                headers["X-RateLimit-Remaining"] = str(run.limit.remaining[tightest.key])
        return headers

    def _meta(self, run: Run) -> dict[str, Any]:
        return {
            "request_id": str(run.id),
            "provider": run.provider,
            "model": run.model,
            "strategy": run.decision.strategy if run.decision else None,
            "attempts": len(run.attempts),
            "fallback_count": run.fallback_count,
            "cache": run.cache_status,
            "cost_usd": micro_to_usd(run.cost_micro),
            "cost_status": run.cost_status,
            "latency_ms": round(run.latency_ms or 0, 1),
            "ttft_ms": None if run.ttft_ms is None else round(run.ttft_ms, 1),
            "trace_id": run.trace_id,
            "simulated": run.simulated,
        }

    @staticmethod
    def _usage_json(usage: Usage) -> dict[str, int]:
        return {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.input_tokens + usage.output_tokens,
        }

    def _completion_json(self, run: Run, usage: Usage) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": run.text}
        if run.tool_calls:
            message["content"] = run.text or None
            message["tool_calls"] = [c.as_openai() for c in run.tool_calls]
        return {
            "id": f"chatcmpl-{run.id.hex}",
            "object": "chat.completion",
            "created": int(run.created_at.timestamp()),
            "model": run.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": run.finish_reason,
                    "logprobs": None,
                }
            ],
            "usage": self._usage_json(usage),
            "relay": self._meta(run),
        }

    @staticmethod
    def _chunk(run: Run, delta: dict[str, Any], finish: str | None = None, **extra: Any) -> bytes:
        body = {
            "id": f"chatcmpl-{run.id.hex}",
            "object": "chat.completion.chunk",
            "created": int(run.created_at.timestamp()),
            "model": run.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}],
            **extra,
        }
        return b"data: " + json.dumps(body, ensure_ascii=False).encode() + b"\n\n"

    def _closing_chunks(self, run: Run, usage: Usage) -> list[bytes]:
        """The finish chunk also carries Relay metadata, which is final only now."""
        parts = [self._chunk(run, {}, run.finish_reason, relay=self._meta(run))]
        body = run.body
        assert isinstance(body, ChatCompletionRequest)  # embeddings do not stream
        if body.stream_options and body.stream_options.include_usage:
            parts.append(self._chunk(run, {}, choices=[], usage=self._usage_json(usage)))
        return [*parts, b"data: [DONE]\n\n"]


def _counted(message: Message) -> str:
    calls = message.tool_calls or []
    return message.text + "".join(c.function.name + c.function.arguments for c in calls)


def _cache_message(m: Message) -> list[Any]:
    entry: list[Any] = [m.role, m.text]
    if m.tool_calls:
        entry.append(
            {"tool_calls": [c.model_dump(mode="json", exclude_none=True) for c in m.tool_calls]}
        )
    if m.tool_call_id:
        entry.append({"tool_call_id": m.tool_call_id})
    return entry


def _traits(run: Run) -> RequestTraits:
    body = run.body
    if isinstance(body, EmbeddingRequest):
        return RequestTraits(
            input_tokens=run.input_estimate,
            max_tokens=0,
            stream=False,
            custom_temperature=False,
            has_stop=False,
            embedding=True,
            largest_input=max(estimate_text(t) for t in body.inputs),
            dimensions=body.dimensions,
        )
    return RequestTraits(
        input_tokens=run.input_estimate,
        max_tokens=run.max_tokens,
        stream=body.stream,
        custom_temperature=body.temperature is not None and body.temperature != 1,
        has_stop=bool(body.stop_list),
        tools=body.offers_tools,
        forced_tool=body.forces_tool,
        single_tool_call=body.parallel_tool_calls is False,
        parallel_tools=body.parallel_tool_calls is True and body.offers_tools,
        strict_tools=any(
            (t.get("function") or {}).get("strict") is True for t in body.tool_definitions()
        ),
        strict_schema=((body.output_format() or {}).get("json_schema") or {}).get("strict") is True,
        json_format=body.json_format,
    )


def _provider_request(run: Run, model: ModelSpec) -> ProviderRequest | EmbeddingCall:
    body = run.body
    if isinstance(body, EmbeddingRequest):
        return EmbeddingCall(model.wire_id, tuple(body.inputs), body.dimensions)
    temperature = body.temperature
    if not model.supports_temperature:
        temperature = None  # routing only lets the default (1) get this far
    return ProviderRequest(
        model=model.wire_id,
        messages=tuple(
            ChatMessage(
                "system" if m.role == "developer" else m.role,
                m.text,
                tuple(
                    ToolCall(c.id, c.function.name, c.function.arguments)
                    for c in m.tool_calls or []
                ),
                m.tool_call_id,
            )
            for m in body.messages
        ),
        max_tokens=run.max_tokens,
        temperature=temperature,
        stop=tuple(body.stop_list),
        tools=tuple(body.tool_definitions()),
        tool_choice=body.tool_choice,
        parallel_tool_calls=body.parallel_tool_calls,
        response_format=body.output_format(),
    )


def _params(run: Run) -> dict[str, Any]:
    """What was asked, in numbers and names: never the content."""
    body = run.body
    if isinstance(body, EmbeddingRequest):
        return {
            "endpoint": "embeddings",
            "input_count": len(body.inputs),
            "input_characters": sum(len(t) for t in body.inputs),
            "estimated_input_tokens": run.input_estimate,
            "dimensions": body.dimensions,
        }
    chosen = body.tool_choice
    return {
        "temperature": body.temperature,
        "max_tokens": run.max_tokens,
        "stop_sequences": len(body.stop_list),
        "message_count": len(body.messages),
        "input_characters": sum(len(m.text) for m in body.messages),
        "estimated_input_tokens": run.input_estimate,
        "cache_mode": body.relay.cache,
        "tool_count": len(body.tools or []),
        "tool_choice": chosen["function"]["name"] if isinstance(chosen, dict) else chosen,
        "tool_calls": len(run.tool_calls),
        "response_format": body.json_format,
    }


def _content(run: Run) -> dict[str, Any]:
    """Stored only when the team turned content logging on."""
    body = run.body
    if isinstance(body, EmbeddingRequest):
        return {"input": body.inputs}
    messages = []
    for m in body.messages:
        entry: dict[str, Any] = {"role": m.role, "content": m.text}
        if m.tool_calls:
            entry["tool_calls"] = [
                c.model_dump(mode="json", exclude_none=True) for c in m.tool_calls
            ]
        if m.tool_call_id:
            entry["tool_call_id"] = m.tool_call_id
        messages.append(entry)
    content: dict[str, Any] = {"messages": messages, "completion": run.text}
    if run.tool_calls:
        content["tool_calls"] = [c.as_openai() for c in run.tool_calls]
    return content


def _storable(value: Any) -> Any:
    """PostgreSQL holds no NUL, and one in a prompt must not lose the request's record."""
    if isinstance(value, str):
        return value.replace("\0", "\ufffd")
    if isinstance(value, dict):
        return {k: _storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_storable(v) for v in value]
    return value


def _encoded(vector: list[float], form: str) -> list[float] | str:
    if form == "float":
        return vector
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()


def _attempt_summary(run: Run) -> list[dict[str, Any]]:
    return [
        {
            "provider": a.candidate.model.provider.slug,
            "model": a.candidate.model.upstream_id,
            "error": a.error_class,
            "latency_ms": round(a.latency_ms, 1),
        }
        for a in run.attempts
    ]


async def _close(events: AsyncIterator[StreamEvent]) -> None:
    """Closes the provider generator, which closes its HTTP connection."""
    aclose = getattr(events, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            await aclose()
