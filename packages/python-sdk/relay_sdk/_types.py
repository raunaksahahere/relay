from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypedDict

Strategy = Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
CacheMode = Literal["default", "use", "bypass"]


class Message(TypedDict):
    role: Literal["system", "developer", "user", "assistant"]
    content: str


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class Model:
    id: str
    owned_by: str


@dataclass(frozen=True)
class ChatResponse:
    content: str
    provider: str | None
    model: str | None
    usage: Usage
    cost: Decimal
    """US dollars, exact."""
    cost_status: str
    """metered, estimated, unknown, or none for a cached answer."""
    finish_reason: str | None
    request_id: str
    latency_ms: float
    ttft_ms: float | None
    attempts: int
    fallback_count: int
    cache: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class StreamChunk:
    """A piece of the answer. The last one has no text but carries the full `response`."""

    content: str
    response: ChatResponse | None = None


def build_response(body: dict[str, Any], content: str, finish: str | None) -> ChatResponse:
    meta, usage = body["relay"], body["usage"]
    return ChatResponse(
        content=content,
        provider=meta["provider"],
        model=meta["model"],
        usage=Usage(usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]),
        cost=Decimal(meta["cost_usd"]),
        cost_status=meta["cost_status"],
        finish_reason=finish,
        request_id=meta["request_id"],
        latency_ms=meta["latency_ms"],
        ttft_ms=meta["ttft_ms"],
        attempts=meta["attempts"],
        fallback_count=meta["fallback_count"],
        cache=meta["cache"],
        raw=body,
    )


def parse_response(body: dict[str, Any]) -> ChatResponse:
    choice = body["choices"][0]
    return build_response(body, choice["message"]["content"], choice["finish_reason"])
