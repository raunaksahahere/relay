from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypedDict

Strategy = Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
CacheMode = Literal["default", "use", "bypass"]


class _Message(TypedDict):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | None


class Message(_Message, total=False):
    tool_calls: list[dict[str, Any]]
    """Assistant messages only: send back `ChatResponse.message` as it is."""
    tool_call_id: str
    """Tool messages only: which call this is the result of."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str
    """JSON text written by the model. Parse and check it before acting on it."""
    extra_content: dict[str, Any] | None = field(default=None, compare=False)
    """What the provider wants back with the call, such as Gemini's thought signature."""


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
    tool_calls: tuple[ToolCall, ...] = ()

    @property
    def message(self) -> Message:
        """The answer as a message, ready to append to the conversation."""
        message: Message = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["content"] = self.content or None
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                    **({"extra_content": c.extra_content} if c.extra_content else {}),
                }
                for c in self.tool_calls
            ]
        return message


@dataclass(frozen=True)
class EmbeddingResponse:
    embeddings: list[list[float]]
    """One vector per input, in order. Compare only vectors from the same model."""
    provider: str | None
    model: str | None
    usage: Usage
    cost: Decimal
    cost_status: str
    request_id: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class StreamChunk:
    """A piece of the answer. The last one has no text but carries the full `response`."""

    content: str
    response: ChatResponse | None = None


def build_response(
    body: dict[str, Any], content: str, finish: str | None, calls: tuple[ToolCall, ...] = ()
) -> ChatResponse:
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
        tool_calls=calls,
    )


def parse_response(body: dict[str, Any]) -> ChatResponse:
    choice = body["choices"][0]
    message = choice["message"]
    calls = tuple(
        ToolCall(c["id"], c["function"]["name"], c["function"]["arguments"], c.get("extra_content"))
        for c in message.get("tool_calls") or []
    )
    return build_response(body, message["content"] or "", choice["finish_reason"], calls)


def parse_embeddings(body: dict[str, Any]) -> EmbeddingResponse:
    meta, usage = body["relay"], body["usage"]
    return EmbeddingResponse(
        embeddings=[d["embedding"] for d in body["data"]],
        provider=meta["provider"],
        model=meta["model"],
        usage=Usage(usage["prompt_tokens"], 0, usage["total_tokens"]),
        cost=Decimal(meta["cost_usd"]),
        cost_status=meta["cost_status"],
        request_id=meta["request_id"],
        raw=body,
    )
