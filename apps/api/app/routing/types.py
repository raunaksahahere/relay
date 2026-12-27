"""Immutable snapshot of a team's configuration, as used by the gateway."""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.core.money import Price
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

    @property
    def configured(self) -> bool:
        return self.kind in ("mock", "ollama") or self.credential_ciphertext is not None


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

    @property
    def ref(self) -> str:
        return f"{self.provider.slug}/{self.upstream_id}"


@dataclass(frozen=True, slots=True)
class RuleSpec:
    model: ModelSpec
    position: int
    weight: int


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
    json_format: str | None = None  # json_object | json_schema
    # Embeddings are limited per input, not by their total.
    largest_input: int | None = None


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

    def as_json(self) -> dict[str, Any]:
        s = self.signal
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
        }


@dataclass(slots=True)
class Decision:
    alias: str
    strategy: str
    policy: PolicySpec
    ranked: list[CandidateReport]
    excluded: list[CandidateReport]
    notes: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "strategy": self.strategy,
            "weights": self.policy.weights if self.strategy == "balanced" else None,
            "candidates": [c.as_json() for c in [*self.ranked, *self.excluded]],
            "selected": self.ranked[0].model.ref if self.ranked else None,
            "notes": self.notes,
        }
