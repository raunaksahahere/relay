from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypedDict

Strategy = Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
CacheMode = Literal["default", "use", "bypass"]
Effort = Literal["none", "low", "medium", "high", "xhigh", "max"]
Detail = Literal["auto", "low", "high", "original"]


class _Message(TypedDict):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[dict[str, Any]] | None
    """Text, or for user messages a list of `text_part` and `image_part`."""


class Message(_Message, total=False):
    tool_calls: list[dict[str, Any]]
    """Assistant messages only: send back `ChatResponse.message` as it is."""
    tool_call_id: str
    """Tool messages only: which call this is the result of."""


class _Prompt(TypedDict):
    name: str


class Prompt(_Prompt, total=False):
    """A template of the team: a `version`, or what a `label` points to (`production` if neither
    is given)."""

    version: int
    label: str
    variables: dict[str, Any]


def data_url(image: bytes) -> str:
    """The image inside a URL. Relay takes PNG and JPEG, and never fetches a link."""
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        kind = "png"
    elif image.startswith(b"\xff\xd8\xff"):
        kind = "jpeg"
    else:
        raise ValueError("Relay takes PNG and JPEG images only")
    return f"data:image/{kind};base64,{base64.b64encode(image).decode()}"


def text_part(text: str) -> dict[str, Any]:
    """Text beside an image, for `chat` and `stream`."""
    return {"type": "text", "text": text}


def image_part(image: bytes, detail: Detail | None = None) -> dict[str, Any]:
    """An image for `chat` and `stream`."""
    extra = {"detail": detail} if detail else {}
    return {"type": "image_url", "image_url": {"url": data_url(image), **extra}}


def input_text(text: str) -> dict[str, Any]:
    """Text beside an image, for `respond` and `stream_response`."""
    return {"type": "input_text", "text": text}


def input_image(image: bytes, detail: Detail | None = None) -> dict[str, Any]:
    """An image for `respond` and `stream_response`."""
    return {
        "type": "input_image",
        "image_url": data_url(image),
        **({"detail": detail} if detail else {}),
    }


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
    reasoning_tokens: int = 0
    """Part of `completion_tokens`. Known for answers of the Responses API only."""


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


@dataclass(frozen=True)
class Response:
    """An answer of the Responses API.

    It has no cost: that API's answers have no place for it. The request's record in the dashboard
    has it, under `request_id`.
    """

    text: str
    output: list[dict[str, Any]]
    """Everything the model produced. Append it to your next `input` to go on."""
    status: str
    """completed, or incomplete when a limit cut the answer short."""
    incomplete_reason: str | None
    usage: Usage
    tool_calls: tuple[ToolCall, ...]
    request_id: str
    provider: str | None
    model: str | None
    upstream_api: str | None
    """The provider's API that answered: "responses", or "chat" when Relay translated."""
    fallback_count: int
    raw: dict[str, Any]


@dataclass(frozen=True)
class ResponseEvent:
    """One event of a streamed Response. The last one carries the full `response`."""

    type: str
    data: dict[str, Any]
    text: str = ""
    """The new piece of text, for text events."""
    response: Response | None = None


def parse_responses(body: dict[str, Any], headers: Mapping[str, str]) -> Response:
    parts = [p for i in body["output"] if i["type"] == "message" for p in i["content"]]
    calls = [i for i in body["output"] if i["type"] == "function_call"]
    usage = body.get("usage") or {}
    details = usage.get("output_tokens_details") or {}
    return Response(
        text="".join(p.get("text") or p.get("refusal") or "" for p in parts),
        output=body["output"],
        status=body["status"],
        incomplete_reason=(body.get("incomplete_details") or {}).get("reason"),
        usage=Usage(
            usage.get("input_tokens", 0),
            usage.get("output_tokens", 0),
            usage.get("total_tokens", 0),
            details.get("reasoning_tokens", 0),
        ),
        tool_calls=tuple(ToolCall(c["call_id"], c["name"], c["arguments"]) for c in calls),
        request_id=headers.get("X-Relay-Request-Id", ""),
        provider=headers.get("X-Relay-Provider"),
        model=headers.get("X-Relay-Model"),
        upstream_api=headers.get("X-Relay-Upstream-Api"),
        fallback_count=int(headers.get("X-Relay-Fallback-Count", 0)),
        raw=body,
    )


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
