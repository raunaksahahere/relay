"""State carried by one gateway request from arrival to settlement."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from opentelemetry.trace import Span

from app.providers.base import ErrorClass, ProviderError, ToolCall, ToolDelta, Usage
from app.rate_limiting.limiter import Bucket, LimitResult
from app.resilience.breaker import Permit
from app.routing.types import CandidateReport, Decision, TeamConfig
from app.schemas.chat import ChatCompletionRequest
from app.schemas.embeddings import EmbeddingRequest


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling. Produced by API-key auth or by a dashboard session."""

    team_id: UUID
    config_version: int
    source: str  # api | playground | lab
    api_key_id: UUID | None = None
    user_id: UUID | None = None
    allowed_models: tuple[str, ...] = ()
    # The keys whose budgets and limits apply: this one, and the one it stands in for.
    quota_keys: tuple[UUID, ...] = ()


@dataclass(slots=True)
class Attempt:
    no: int
    candidate: CandidateReport
    permit: Permit
    slot: str
    span: Span
    started_at: datetime
    started_ms: float
    reserved_micro: int
    is_fallback: bool
    backoff_ms: float = 0
    latency_ms: float = 0
    ttft_ms: float | None = None
    status: str = "running"
    error: ProviderError | None = None
    usage: Usage | None = None
    text: list[str] = field(default_factory=list)
    # Streamed tool calls by index: [id, name, argument pieces].
    calls: dict[int, list[Any]] = field(default_factory=dict)
    cost_micro: int = 0
    cost_status: str = "none"
    closed: bool = False

    def add(self, delta: ToolDelta) -> None:
        call = self.calls.setdefault(delta.index, ["", "", []])
        call[0] = delta.id or call[0]
        call[1] = delta.name or call[1]
        call[2].append(delta.arguments)

    def tool_calls(self) -> tuple[ToolCall, ...]:
        return tuple(ToolCall(c[0], c[1], "".join(c[2])) for _, c in sorted(self.calls.items()))

    @property
    def received(self) -> str:
        """Everything generated that reached us: what an estimate has to count."""
        return "".join(self.text) + "".join(c.name + c.arguments for c in self.tool_calls())

    @property
    def error_class(self) -> ErrorClass | None:
        return self.error.kind if self.error else None


@dataclass(slots=True)
class Run:
    principal: Principal
    body: ChatCompletionRequest | EmbeddingRequest
    span: Span
    trace_id: str | None
    t0: float
    config: TeamConfig
    emit: Callable[[dict[str, Any]], None] | None
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    input_estimate: int = 0
    max_tokens: int = 0
    timeline: list[dict[str, Any]] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    decision: Decision | None = None
    buckets: list[Bucket] = field(default_factory=list)
    limit: LimitResult | None = None
    cache_digest: str | None = None
    cache_status: str = "off"
    saved_micro: int = 0
    status: str = "in_progress"
    http_status: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    finish_reason: str | None = None
    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    vectors: list[list[float]] = field(default_factory=list)
    provider: str | None = None
    model: str | None = None
    simulated: bool = False
    ttft_ms: float | None = None
    latency_ms: float | None = None
    provider_wait_ms: float = 0
    persisted: bool = False
    finished: bool = False

    def now_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000

    def event(self, stage: str, message: str, status: str = "ok", **data: Any) -> None:
        """Adds a measured step to the request timeline and, for the lab, publishes it."""
        entry = {
            "t": round(self.now_ms(), 2),
            "stage": stage,
            "status": status,
            "message": message,
            **{k: v for k, v in data.items() if v is not None},
        }
        self.timeline.append(entry)
        if self.emit:
            self.emit({"type": "step", "request_id": str(self.id), **entry})

    @property
    def cost_micro(self) -> int:
        return sum(a.cost_micro for a in self.attempts)

    @property
    def cost_status(self) -> str:
        """The least certain status among the attempts that were charged."""
        seen = {a.cost_status for a in self.attempts}
        return next((s for s in ("unknown", "estimated", "metered") if s in seen), "none")

    @property
    def tokens(self) -> Usage:
        used = [a.usage for a in self.attempts if a.usage and a.cost_status != "none"]
        return Usage(sum(u.input_tokens for u in used), sum(u.output_tokens for u in used))

    @property
    def fallback_count(self) -> int:
        """Provider switches made after a failed attempt."""
        return sum(
            1
            for a, b in zip(self.attempts, self.attempts[1:], strict=False)
            if a.candidate is not b.candidate
        )
