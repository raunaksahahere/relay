from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator, Sequence
from types import TracebackType
from typing import Any

import httpx

from relay_sdk._errors import APIConnectionError, RelayError, error_from
from relay_sdk._stream import StreamParser
from relay_sdk._types import (
    CacheMode,
    ChatResponse,
    EmbeddingResponse,
    Message,
    Model,
    Strategy,
    StreamChunk,
    parse_embeddings,
    parse_response,
)

DEFAULT_BASE_URL = "http://localhost:8000"
DEFAULT_TIMEOUT = 120.0
_CHAT = "/v1/chat/completions"
_EMBEDDINGS = "/v1/embeddings"


def _options(api_key: str | None, base_url: str | None, timeout: float) -> dict[str, Any]:
    key = api_key or os.environ.get("RELAY_API_KEY")
    if not key:
        raise RelayError("Pass api_key or set RELAY_API_KEY")
    url = base_url or os.environ.get("RELAY_BASE_URL") or DEFAULT_BASE_URL
    return {
        "base_url": url.rstrip("/").removesuffix("/v1"),
        "headers": {"Authorization": f"Bearer {key}", "User-Agent": "relay-gateway-sdk/0.3.0"},
        "timeout": timeout,
    }


def _payload(
    model: str,
    messages: Sequence[Message],
    *,
    stream: bool,
    temperature: float | None,
    max_tokens: int | None,
    stop: str | list[str] | None,
    strategy: Strategy | None,
    cache: CacheMode | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: str | dict[str, Any] | None,
    parallel_tool_calls: bool | None,
    response_format: dict[str, Any] | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"model": model, "messages": list(messages)}
    optional = {
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stop": stop,
        "tools": tools,
        "tool_choice": tool_choice,
        "parallel_tool_calls": parallel_tool_calls,
        "response_format": response_format,
    }
    body |= {k: v for k, v in optional.items() if v is not None}
    relay = {k: v for k, v in {"strategy": strategy, "cache": cache}.items() if v is not None}
    if relay:
        body["relay"] = relay
    if stream:
        body |= {"stream": True, "stream_options": {"include_usage": True}}
    return body


def _embedding_payload(
    model: str, input: str | list[str], dimensions: int | None, strategy: Strategy | None
) -> dict[str, Any]:
    body: dict[str, Any] = {"model": model, "input": input}
    if dimensions is not None:
        body["dimensions"] = dimensions
    if strategy is not None:
        body["relay"] = {"strategy": strategy}
    return body


def _models(body: dict[str, Any]) -> list[Model]:
    return [Model(m["id"], m["owned_by"]) for m in body["data"]]


def _unreachable(exc: httpx.TransportError) -> APIConnectionError:
    return APIConnectionError(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)


class Relay:
    """Synchronous client. Safe to share between threads; close it or use `with`.

    It never retries by itself: Relay already retries where a repeat is safe, and a
    repeated request that timed out here could be charged twice.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(transport=transport, **_options(api_key, base_url, timeout))

    def chat(
        self,
        model: str,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        strategy: Strategy | None = None,
        cache: CacheMode | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ChatResponse:
        body = _payload(
            model,
            messages,
            stream=False,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            strategy=strategy,
            cache=cache,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
        )
        return parse_response(self._json("POST", _CHAT, body))

    def stream(
        self,
        model: str,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        strategy: Strategy | None = None,
        cache: CacheMode | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> Iterator[StreamChunk]:
        """Yields text as it arrives, then a final chunk whose `response` has usage and cost.

        Raises StreamInterruptedError if the answer breaks off.
        """
        body = _payload(
            model,
            messages,
            stream=True,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            strategy=strategy,
            cache=cache,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
        )
        try:
            with self._http.stream("POST", _CHAT, json=body) as response:
                if response.is_error:
                    response.read()
                    raise error_from(response)
                parser = StreamParser(response.headers.get("X-Relay-Request-Id"))
                for line in response.iter_lines():
                    if chunk := parser.feed(line):
                        yield chunk
                    if parser.done:
                        return
                parser.finish()
        except httpx.TransportError as exc:
            raise _unreachable(exc) from exc

    def embed(
        self,
        model: str,
        input: str | list[str],
        *,
        dimensions: int | None = None,
        strategy: Strategy | None = None,
    ) -> EmbeddingResponse:
        """Turns text into vectors. The key needs the `embeddings` scope."""
        body = _embedding_payload(model, input, dimensions, strategy)
        return parse_embeddings(self._json("POST", _EMBEDDINGS, body))

    def models(self) -> list[Model]:
        """Aliases and models this key may use."""
        return _models(self._json("GET", "/v1/models"))

    def _json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self._http.request(method, path, json=body)
        except httpx.TransportError as exc:
            raise _unreachable(exc) from exc
        if response.is_error:
            raise error_from(response)
        result: dict[str, Any] = response.json()
        return result

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Relay:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


class AsyncRelay:
    """Asynchronous client with the same methods as Relay."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(transport=transport, **_options(api_key, base_url, timeout))

    async def chat(
        self,
        model: str,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        strategy: Strategy | None = None,
        cache: CacheMode | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ChatResponse:
        body = _payload(
            model,
            messages,
            stream=False,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            strategy=strategy,
            cache=cache,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
        )
        return parse_response(await self._json("POST", _CHAT, body))

    async def stream(
        self,
        model: str,
        messages: Sequence[Message],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        stop: str | list[str] | None = None,
        strategy: Strategy | None = None,
        cache: CacheMode | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        parallel_tool_calls: bool | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """See Relay.stream."""
        body = _payload(
            model,
            messages,
            stream=True,
            temperature=temperature,
            max_tokens=max_tokens,
            stop=stop,
            strategy=strategy,
            cache=cache,
            tools=tools,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            response_format=response_format,
        )
        try:
            async with self._http.stream("POST", _CHAT, json=body) as response:
                if response.is_error:
                    await response.aread()
                    raise error_from(response)
                parser = StreamParser(response.headers.get("X-Relay-Request-Id"))
                async for line in response.aiter_lines():
                    if chunk := parser.feed(line):
                        yield chunk
                    if parser.done:
                        return
                parser.finish()
        except httpx.TransportError as exc:
            raise _unreachable(exc) from exc

    async def embed(
        self,
        model: str,
        input: str | list[str],
        *,
        dimensions: int | None = None,
        strategy: Strategy | None = None,
    ) -> EmbeddingResponse:
        """Turns text into vectors. The key needs the `embeddings` scope."""
        body = _embedding_payload(model, input, dimensions, strategy)
        return parse_embeddings(await self._json("POST", _EMBEDDINGS, body))

    async def models(self) -> list[Model]:
        return _models(await self._json("GET", "/v1/models"))

    async def _json(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            response = await self._http.request(method, path, json=body)
        except httpx.TransportError as exc:
            raise _unreachable(exc) from exc
        if response.is_error:
            raise error_from(response)
        result: dict[str, Any] = response.json()
        return result

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AsyncRelay:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()
