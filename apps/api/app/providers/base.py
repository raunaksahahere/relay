"""The provider contract. Everything vendor-specific stays behind this interface."""

import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

import httpx

from app.core.money import Price
from app.security.redaction import redact_text


class ErrorClass(StrEnum):
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    CONNECTION = "connection"
    TIMEOUT = "timeout"
    INVALID_CREDENTIALS = "invalid_credentials"
    INVALID_REQUEST = "invalid_request"
    UNSUPPORTED = "unsupported_capability"
    CONTENT_POLICY = "content_policy"
    INTERNAL = "internal"


class ProviderError(Exception):
    """A normalized upstream failure.

    may_have_executed is True when the provider could have run (and billed) the request
    even though no usable answer arrived. Such attempts are never repeated blindly and
    are charged conservatively.
    """

    def __init__(
        self,
        kind: ErrorClass,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        may_have_executed: bool = False,
    ) -> None:
        self.kind = kind
        self.message = redact_text(message)[:300]
        self.status = status
        self.retry_after = retry_after
        self.may_have_executed = may_have_executed
        super().__init__(self.message)


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text

    def as_openai(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass(frozen=True, slots=True)
class ToolDelta:
    """A piece of a streamed tool call. id and name arrive once, on the first piece."""

    index: int
    arguments: str = ""
    id: str | None = None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    model: str
    messages: tuple[ChatMessage, ...]
    max_tokens: int
    temperature: float | None = None
    stop: tuple[str, ...] = ()
    # OpenAI-shaped, as the client sent them; each adapter translates.
    tools: tuple[dict[str, Any], ...] = ()
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
    response_format: dict[str, Any] | None = None  # None means ordinary text

    def tool_names(self) -> dict[str, str]:
        """Call id to function name, for providers that answer calls by name."""
        return {c.id: c.name for m in self.messages for c in m.tool_calls}


def compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class CallContext:
    provider_id: UUID
    slug: str
    base_url: str | None
    api_key: str | None
    timeout_s: float


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class Completion:
    text: str
    finish_reason: str
    usage: Usage | None
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One normalized stream step; only the fields that apply are set."""

    text: str = ""
    finish_reason: str | None = None
    usage: Usage | None = None
    tool: ToolDelta | None = None


@dataclass(frozen=True, slots=True)
class EmbeddingCall:
    model: str
    inputs: tuple[str, ...]
    dimensions: int | None = None


@dataclass(frozen=True, slots=True)
class Embeddings:
    vectors: list[list[float]]
    usage: Usage | None


@dataclass(frozen=True, slots=True)
class HealthResult:
    healthy: bool
    message: str = ""


@dataclass(frozen=True, slots=True)
class Capabilities:
    streaming: bool = True
    temperature: bool = True
    stop: bool = True
    context_window: int = 0
    max_output_tokens: int = 0
    unsupported: tuple[str, ...] = field(default=())


class ProviderAdapter(ABC):
    kind: str

    @abstractmethod
    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion: ...

    @abstractmethod
    def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]: ...

    async def embed(self, req: EmbeddingCall, ctx: CallContext) -> Embeddings:
        raise ProviderError(ErrorClass.UNSUPPORTED, "This provider has no embeddings endpoint")

    @abstractmethod
    async def health(self, ctx: CallContext) -> HealthResult:
        """A free check: it must never trigger billable generation."""

    @abstractmethod
    async def list_models(self, ctx: CallContext) -> list[str]: ...

    @abstractmethod
    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None: ...

    @abstractmethod
    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError: ...

    def capabilities(self, model: Any) -> Capabilities:
        """Capabilities come from the configured catalog, so new models need no code."""
        return Capabilities(
            streaming=model.supports_streaming,
            temperature=model.supports_temperature,
            stop=model.supports_stop,
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
        )

    def estimate_cost(self, price: Price, input_tokens: int, max_output_tokens: int) -> int:
        return price.cost(input_tokens, max_output_tokens)


def parse_retry_after(headers: httpx.Headers) -> float | None:
    if (ms := headers.get("retry-after-ms")) is not None:
        try:
            return max(0.0, float(ms) / 1000)
        except ValueError:
            pass
    try:
        return max(0.0, float(headers["retry-after"]))
    except (KeyError, ValueError):
        return None  # absent, or an HTTP date, which these vendors do not send


class HttpAdapter(ProviderAdapter):
    """Shared transport handling for adapters that talk HTTP."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    @abstractmethod
    def headers(self, ctx: CallContext) -> dict[str, str]: ...

    def _timeout(self, ctx: CallContext) -> httpx.Timeout:
        return httpx.Timeout(ctx.timeout_s, connect=min(5.0, ctx.timeout_s))

    @staticmethod
    def _transport_error(exc: httpx.HTTPError) -> ProviderError:
        # Nothing was sent if the connection was never made, so a repeat is safe.
        if isinstance(exc, httpx.ConnectTimeout | httpx.PoolTimeout | httpx.ConnectError):
            return ProviderError(ErrorClass.CONNECTION, "Could not connect to the provider")
        if isinstance(exc, httpx.TimeoutException):
            return ProviderError(
                ErrorClass.TIMEOUT, "Provider did not respond in time", may_have_executed=True
            )
        return ProviderError(
            ErrorClass.CONNECTION, "Connection to the provider was lost", may_have_executed=True
        )

    async def _send(
        self, method: str, path: str, ctx: CallContext, payload: dict[str, Any] | None = None
    ) -> Any:
        try:
            response = await self.client.request(
                method,
                f"{ctx.base_url}{path}",
                json=payload,
                headers=self.headers(ctx),
                timeout=self._timeout(ctx),
            )
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from exc
        if response.status_code >= 400:
            raise self.normalize_error(
                response.status_code, _json(response.content), response.headers
            )
        body = _json(response.content)
        if not isinstance(body, dict):
            raise ProviderError(
                ErrorClass.INTERNAL, "Provider returned an unreadable body", may_have_executed=True
            )
        return body

    async def _lines(
        self, path: str, ctx: CallContext, payload: dict[str, Any]
    ) -> AsyncIterator[str]:
        try:
            async with self.client.stream(
                "POST",
                f"{ctx.base_url}{path}",
                json=payload,
                headers=self.headers(ctx),
                timeout=self._timeout(ctx),
            ) as response:
                if response.status_code >= 400:
                    raise self.normalize_error(
                        response.status_code, _json(await response.aread()), response.headers
                    )
                async for line in response.aiter_lines():
                    if line:
                        yield line
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from exc

    async def _sse(
        self, path: str, ctx: CallContext, payload: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        """Yields the JSON of each data line. Both vendors repeat the event type inside it."""
        async for line in self._lines(path, ctx, payload):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            parsed = _json(data)
            if isinstance(parsed, dict):
                yield parsed


def _json(raw: str | bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def checked_vectors(rows: Any, expected: int) -> list[list[float]]:
    """One numeric vector per input, or the call failed after it may have been billed."""
    if (
        isinstance(rows, list)
        and len(rows) == expected
        and all(
            isinstance(v, list) and v and all(isinstance(x, int | float) for x in v) for v in rows
        )
    ):
        return rows
    raise ProviderError(
        ErrorClass.INTERNAL, "Provider returned unusable embeddings", may_have_executed=True
    )


def truncated_stream() -> ProviderError:
    return ProviderError(
        ErrorClass.CONNECTION, "Provider stream ended before completion", may_have_executed=True
    )
