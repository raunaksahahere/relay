"""Ollama's native /api/chat (https://docs.ollama.com/api/chat).

The error body, {"error": "<message>"}, is undocumented; it was confirmed against a local
0.33.2 server.
"""

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx

from app.providers.base import (
    CallContext,
    ChatMessage,
    Completion,
    EmbeddingCall,
    Embeddings,
    ErrorClass,
    HealthResult,
    HttpAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    ToolCall,
    ToolDelta,
    Usage,
    checked_vectors,
    compact_json,
    parse_retry_after,
    truncated_stream,
)


def _message(m: ChatMessage, names: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["tool_calls"] = []
        for call in m.tool_calls:
            try:
                arguments = json.loads(call.arguments or "{}")
            except ValueError:
                raise ProviderError(
                    ErrorClass.INVALID_REQUEST,
                    f"The arguments of tool call '{call.id}' are not JSON",
                ) from None
            out["tool_calls"].append({"function": {"name": call.name, "arguments": arguments}})
    if m.tool_call_id:
        out["tool_name"] = names.get(m.tool_call_id, "")
    return out


def _finish(body: dict[str, Any], called: bool) -> str:
    if body.get("done_reason") == "length":
        return "length"
    return "tool_calls" if called else "stop"


def _calls(message: dict[str, Any]) -> list[ToolCall]:
    """Ollama sends whole calls with object arguments, and older servers send no id."""
    return [
        ToolCall(
            c.get("id") or f"call_{uuid4().hex[:24]}",
            (c.get("function") or {}).get("name") or "",
            compact_json((c.get("function") or {}).get("arguments") or {}),
        )
        for c in message.get("tool_calls") or []
    ]


class OllamaAdapter(HttpAdapter):
    kind = "ollama"

    def headers(self, ctx: CallContext) -> dict[str, str]:
        return {}

    def _payload(self, req: ProviderRequest, stream: bool) -> dict[str, Any]:
        options: dict[str, Any] = {"num_predict": req.max_tokens}
        if req.temperature is not None:
            options["temperature"] = req.temperature
        if req.stop:
            options["stop"] = list(req.stop)
        names = req.tool_names()
        payload: dict[str, Any] = {
            "model": req.model,
            "messages": [_message(m, names) for m in req.messages],
            "options": options,
            # Hidden reasoning would otherwise use up num_predict before any answer text.
            "think": False,
            "stream": stream,
        }
        # Ollama has no tool_choice. "none" is honoured by not offering the tools.
        if req.tools and req.tool_choice != "none":
            payload["tools"] = list(req.tools)
        if found := req.response_format:
            payload["format"] = (
                "json" if found["type"] == "json_object" else found["json_schema"]["schema"]
            )
        return payload

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send("POST", "/api/chat", ctx, self._payload(req, False))
        message = body.get("message") or {}
        calls = _calls(message)
        return Completion(
            message.get("content") or "",
            _finish(body, bool(calls)),
            self.normalize_usage(body),
            tuple(calls),
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        count = 0
        async for line in self._lines("/api/chat", ctx, self._payload(req, True)):
            body = json.loads(line)
            if "error" in body:
                raise self.normalize_error(500, body, httpx.Headers())
            message = body.get("message") or {}
            if text := message.get("content"):
                yield StreamEvent(text=text)
            for call in _calls(message):
                yield StreamEvent(tool=ToolDelta(count, call.arguments, call.id, call.name))
                count += 1
            if body.get("done"):
                yield StreamEvent(
                    finish_reason=_finish(body, count > 0),
                    usage=self.normalize_usage(body),
                )
                return
        raise truncated_stream()

    async def embed(self, req: EmbeddingCall, ctx: CallContext) -> Embeddings:
        payload: dict[str, Any] = {"model": req.model, "input": list(req.inputs)}
        if req.dimensions:
            payload["dimensions"] = req.dimensions
        body = await self._send("POST", "/api/embed", ctx, payload)
        count = body.get("prompt_eval_count")
        return Embeddings(
            checked_vectors(body.get("embeddings"), len(req.inputs)),
            None if count is None else Usage(int(count), 0),
        )

    async def health(self, ctx: CallContext) -> HealthResult:
        body = await self._send("GET", "/api/version", ctx)
        return HealthResult(True, f"Ollama {body.get('version', 'unknown')}")

    async def list_models(self, ctx: CallContext) -> list[str]:
        body = await self._send("GET", "/api/tags", ctx)
        return sorted(m["name"] for m in body.get("models", []) if "name" in m)

    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None:
        if "eval_count" not in raw:
            return None
        # prompt_eval_count is omitted when the whole prompt was served from Ollama's cache.
        return Usage(int(raw.get("prompt_eval_count") or 0), int(raw["eval_count"]))

    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError:
        message = body.get("error") if isinstance(body, dict) else None
        kinds = {404: ErrorClass.UNSUPPORTED, 429: ErrorClass.RATE_LIMITED}
        if status in kinds:
            kind = kinds[status]
        elif status in (502, 503, 504):
            kind = ErrorClass.UNAVAILABLE
        else:
            kind = ErrorClass.INTERNAL if status >= 500 else ErrorClass.INVALID_REQUEST
        return ProviderError(
            kind,
            str(message or f"Ollama returned HTTP {status}"),
            status=status,
            retry_after=parse_retry_after(headers),
        )
