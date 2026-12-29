"""Immutable snapshot of a team's configuration, as used by the gateway."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.money import Price
from app.providers.presets import PYTHON_ENGINE_PRESETS, Profile, auth_of, preset_of
from app.resilience.breaker import BreakerConfig


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    id: UUID
    slug: str
    name: str
    kind: str
    base_url: str | None
    credential_ciphertext: str | None
    enabled: bool
    is_local: bool
    priority: int
    weight: int
    timeout_ms: int
    max_concurrency: int
    breaker: BreakerConfig
    preset: str | None = None
    auth: str | None = None
    options: dict[str, Any] = field(default_factory=dict)
    connect_timeout_ms: int = 5000
    max_retries: int | None = None
    rpm: int | None = None
    tpm: int | None = None

    @property
    def configured(self) -> bool:
        no_key = auth_of(self.kind, self.preset, self.auth) == "none"
        return no_key or self.credential_ciphertext is not None

    @property
    def profile(self) -> Profile:
        found = preset_of(self.kind, self.preset)
        if found is None:  # simulated
            return Profile(parallel_tool_calls=True, strict_tools=True)
        return found.profile.model_copy(update=self.options)

    @property
    def python_engine(self) -> bool:
        """Whether the rollback engine can call it. Newer providers need the Rust gateway."""
        return (
            (self.preset or self.kind) in PYTHON_ENGINE_PRESETS
            and not self.options
            and self.auth in (None, auth_of(self.kind, self.preset, None))
        )


@dataclass(frozen=True, slots=True)
class ModelSpec:
    id: UUID
    provider: ProviderSpec
    upstream_id: str
    display_name: str
    context_window: int
    max_output_tokens: int
    supports_streaming: bool
    supports_temperature: bool
    supports_stop: bool
    quality_tier: int
    enabled: bool
    price: Price | None
    kind: str = "chat"
    supports_tools: bool = False
    supports_tool_choice: bool = False
    supports_json_mode: bool = False
    supports_json_schema: bool = False
    supports_streaming_tools: bool = True
    supports_parallel_tools: bool = True
    supports_strict: bool = True
    supports_dimensions: bool = True
    embedding_dimensions: int | None = None
    provider_model: str | None = None
    capability_sources: dict[str, Any] = field(default_factory=dict)

    @property
    def wire_id(self) -> str:
        """The name the provider knows the model by."""
        return self.provider_model or self.upstream_id

    @property
    def ref(self) -> str:
        return f"{self.provider.slug}/{self.upstream_id}"


@dataclass(frozen=True, slots=True)
class RuleSpec:
    model: ModelSpec
    position: int
    weight: int
    conditions: dict[str, Any] = field(default_factory=dict)


DEFAULT_WEIGHTS = {"cost": 0.3, "latency": 0.3, "errors": 0.2, "availability": 0.2}


@dataclass(frozen=True, slots=True)
class PolicySpec:
    alias: str
    strategy: str
    rules: tuple[RuleSpec, ...]
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    max_retries: int = 1
    max_fallbacks: int = 2
    deadline_ms: int = 60_000
    attempt_timeout_ms: int = 30_000
    fallback_on_timeout: bool = True
    local_only: bool = False


@dataclass(frozen=True, slots=True)
class LimitSpec:
    api_key_id: UUID | None
    rpm: int | None
    tpm: int | None
    rpm_burst: int | None
    tpm_burst: int | None


@dataclass(frozen=True, slots=True)
class BudgetSpec:
    id: UUID
    api_key_id: UUID | None
    name: str
    period: str
    limit_micro: int
    hard_limit: bool
    project: str | None = None
    per_end_user: bool = False


@dataclass(frozen=True, slots=True)
class TeamConfig:
    team_id: UUID
    slug: str
    kind: str
    version: int
    cache_enabled: bool
    cache_ttl_seconds: int
    log_content: bool
    local_only: bool
    models: tuple[ModelSpec, ...]
    policies: dict[str, PolicySpec]
    limits: tuple[LimitSpec, ...]
    budgets: tuple[BudgetSpec, ...]
    # When a price that was entered in advance starts. The snapshot is out of date then.
    next_price_at: datetime | None = None
    # Whether a guardrail is enforced.
    guarded: bool = False

    @property
    def needs_rust(self) -> bool:
        """Whether the team uses a control that the Python engine does not enforce."""
        return (
            self.guarded
            or any(b.project or b.per_end_user for b in self.budgets)
            or any(r.conditions for p in self.policies.values() for r in p.rules)
            or any(m.provider.rpm or m.provider.tpm for m in self.models)
        )


@dataclass(frozen=True, slots=True)
class RequestTraits:
    """What routing needs to know about a request; never its content."""

    input_tokens: int
    max_tokens: int
    stream: bool
    custom_temperature: bool
    has_stop: bool
    embedding: bool = False
    tools: bool = False
    forced_tool: bool = False
    single_tool_call: bool = False
    parallel_tools: bool = False
    # A tool, or the output schema, has to be followed exactly.
    strict_tools: bool = False
    strict_schema: bool = False
    json_format: str | None = None  # json_object | json_schema
    # Embeddings are limited per input, not by their total.
    largest_input: int | None = None
    dimensions: int | None = None

    def required(self) -> list[str]:
        """The model capabilities this request depends on, by column name."""
        needed = [
            (self.stream, "supports_streaming"),
            (self.custom_temperature, "supports_temperature"),
            (self.has_stop, "supports_stop"),
            (self.tools, "supports_tools"),
            (self.tools and self.stream, "supports_streaming_tools"),
            (self.forced_tool, "supports_tool_choice"),
            (self.parallel_tools, "supports_parallel_tools"),
            (self.json_format == "json_object", "supports_json_mode"),
            (self.json_format == "json_schema", "supports_json_schema"),
            (self.strict_schema, "supports_strict"),
            (self.dimensions is not None, "supports_dimensions"),
        ]
        return [name for wanted, name in needed if wanted]


@dataclass(frozen=True, slots=True)
class Signal:
    """Live health of one candidate, read from Redis just before the decision."""

    breaker: str = "closed"
    breaker_retry_in_ms: int = 0
    health: str = "unknown"  # healthy | down | unknown (never checked, or stale)
    availability: float | None = None
    latency_ms: float | None = None
    error_rate: float | None = None
    samples: int = 0


@dataclass(slots=True)
class CandidateReport:
    model: ModelSpec
    rule: RuleSpec
    signal: Signal
    estimated_micro: int = 0
    excluded: str | None = None
    detail: str = ""
    score: float | None = None
    parts: dict[str, float] = field(default_factory=dict)
    rank: int | None = None

    def as_json(self, required: list[str]) -> dict[str, Any]:
        s, provider = self.signal, self.model.provider
        sources = self.model.capability_sources
        return {
            "provider": self.model.provider.slug,
            "model": self.model.upstream_id,
            "rank": self.rank,
            "excluded": self.excluded,
            "detail": self.detail,
            "estimated_micro": self.estimated_micro,
            "score": None if self.score is None else round(self.score, 4),
            "parts": {k: round(v, 4) for k, v in self.parts.items()},
            "breaker": s.breaker,
            "health": s.health,
            "latency_ms": None if s.latency_ms is None else round(s.latency_ms, 1),
            "error_rate": None if s.error_rate is None else round(s.error_rate, 4),
            "availability": None if s.availability is None else round(s.availability, 4),
            "samples": s.samples,
            "deployment": provider.name,
            "protocol": provider.kind,
            "preset": provider.preset or provider.kind,
            "capabilities": {
                name: {
                    "available": getattr(self.model, name),
                    "source": (sources.get(name) or {}).get("source", "unknown"),
                }
                for name in required
            },
        }


@dataclass(slots=True)
class Decision:
    alias: str
    strategy: str
    policy: PolicySpec
    ranked: list[CandidateReport]
    excluded: list[CandidateReport]
    notes: list[str] = field(default_factory=list)
    required: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "strategy": self.strategy,
            "weights": self.policy.weights if self.strategy == "balanced" else None,
            "candidates": [c.as_json(self.required) for c in [*self.ranked, *self.excluded]],
            "selected": self.ranked[0].model.ref if self.ranked else None,
            "notes": self.notes,
            "required": self.required,
        }
