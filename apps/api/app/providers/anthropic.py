"""Anthropic Messages API, version 2026-10-21.

Contract: https://platform.claude.com/docs/en/api/errors and .../build-with-claude/streaming
(read 2026-12-25). This API version rejects temperature, top_p and top_k, so the catalog
marks these models supports_temperature=false and routing filters on it.
"""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import (
    CallContext,
    ChatMessage,
    Completion,
    ErrorClass,
    HealthResult,
    HttpAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    ToolCall,
    ToolDelta,
    Usage,
    compact_json,
    parse_retry_after,
    truncated_stream,
)

API_VERSION = "2026-10-21"

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    # The answer does not match the schema, so it must not read as a complete one.
    "schema_enforcement_failed": "length",
    "refusal": "content_filter",
    "tool_use": "tool_calls",
}
_CHOICE = {"auto": "auto", "required": "any", "none": "none"}
_ERROR_TYPES = {
    "authentication_error": ErrorClass.INVALID_CREDENTIALS,
    "permission_error": ErrorClass.INVALID_CREDENTIALS,
    "billing_error": ErrorClass.INVALID_CREDENTIALS,
    "rate_limit_error": ErrorClass.RATE_LIMITED,
    "overloaded_error": ErrorClass.UNAVAILABLE,
    "api_error": ErrorClass.INTERNAL,
    "timeout_error": ErrorClass.TIMEOUT,
    "not_found_error": ErrorClass.UNSUPPORTED,
    "invalid_request_error": ErrorClass.INVALID_REQUEST,
    "request_too_large": ErrorClass.INVALID_REQUEST,
}


def _input(call: ToolCall) -> dict[str, Any]:
    try:
        value = json.loads(call.arguments or "{}")
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ProviderError(
            ErrorClass.INVALID_REQUEST,
            f"The arguments of tool call '{call.id}' are not a JSON object",
        )
    return value


def _messages(messages: tuple[ChatMessage, ...]) -> list[dict[str, Any]]:
    """Calls become tool_use blocks; consecutive results share one user message."""
    out: list[dict[str, Any]] = []
    results: list[dict[str, Any]] | None = None
    for m in messages:
        if m.role == "system":
            continue
        if m.role == "tool":
            if results is None:
                results = []
                out.append({"role": "user", "content": results})
            results.append(
                {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
            )
            continue
        results = None
        content: Any = m.content
        if m.tool_calls:
            content = [{"type": "text", "text": m.content}] if m.content else []
            content += [
                {"type": "tool_use", "id": c.id, "name": c.name, "input": _input(c)}
                for c in m.tool_calls
            ]
        out.append({"role": m.role, "content": content})
    return out


def _tool(function: dict[str, Any]) -> dict[str, Any]:
    tool = {
        "name": function["name"],
        "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
    }
    for key in ("description", "strict"):
        if key in function:
            tool[key] = function[key]
    return tool


def _tool_choice(req: ProviderRequest) -> dict[str, Any] | None:
    chosen = req.tool_choice
    if chosen is None and req.parallel_tool_calls is not False:
        return None
    if isinstance(chosen, dict):
        choice = {"type": "tool", "name": chosen["function"]["name"]}
    else:
        choice = {"type": _CHOICE[chosen or "auto"]}
    if req.parallel_tool_calls is False and choice["type"] != "none":
        choice["disable_parallel_tool_use"] = True
    return choice


class AnthropicAdapter(HttpAdapter):
    kind = "anthropic"

    def headers(self, ctx: CallContext) -> dict[str, str]:
        return {"x-api-key": ctx.api_key or "", "anthropic-version": API_VERSION}

    def _payload(self, req: ProviderRequest, stream: bool) -> dict[str, Any]:
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        payload: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "messages": _messages(req.messages),
        }
        if system:
            payload["system"] = system
        if req.stop:
            payload["stop_sequences"] = list(req.stop)
        if req.tools:
            payload["tools"] = [_tool(t["function"]) for t in req.tools]
        if choice := _tool_choice(req):
            payload["tool_choice"] = choice
        # json_object has no equivalent here, so those models are marked without it.
        if req.response_format and req.response_format["type"] == "json_schema":
            schema = req.response_format["json_schema"]["schema"]
            payload["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        if stream:
            payload["stream"] = True
        return payload

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send("POST", "/v1/messages", ctx, self._payload(req, False))
        text = "".join(
            b.get("text", "") for b in body.get("content") or [] if b.get("type") == "text"
        )
        calls = tuple(
            ToolCall(b.get("id", ""), b.get("name", ""), compact_json(b.get("input") or {}))
            for b in body.get("content") or []
            if b.get("type") == "tool_use"
        )
        return Completion(
            text,
            _FINISH.get(body.get("stop_reason") or "", "stop"),
            self.normalize_usage(body.get("usage") or {}),
            calls,
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        usage: dict[str, Any] = {}
        # Content block index to [tool call index, whether any argument text arrived].
        calls: dict[int, list[int]] = {}
        async for event in self._sse("/v1/messages", ctx, self._payload(req, True)):
            kind = event.get("type")
            if kind == "message_start":
                usage |= (event.get("message") or {}).get("usage") or {}
            elif kind == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "tool_use":
                    calls[event.get("index", 0)] = [len(calls), 0]
                    yield StreamEvent(
                        tool=ToolDelta(len(calls) - 1, "", block.get("id"), block.get("name"))
                    )
            elif kind == "content_block_stop":
                # A call without arguments streams no JSON at all; clients expect an object.
                if (call := calls.get(event.get("index", 0))) and not call[1]:
                    yield StreamEvent(tool=ToolDelta(call[0], "{}"))
            elif kind == "content_block_delta":
                delta = event.get("delta") or {}
                partial = delta.get("partial_json")
                call = calls.get(event.get("index", 0))
                if delta.get("type") == "input_json_delta" and partial and call:
                    call[1] = 1
                    yield StreamEvent(tool=ToolDelta(call[0], partial))
                # Thinking and signature deltas are not part of the OpenAI-compatible answer.
                if delta.get("type") == "text_delta" and delta.get("text"):
                    yield StreamEvent(text=delta["text"])
            elif kind == "message_delta":
                # Counts here are cumulative, so later values replace earlier ones.
                usage |= {k: v for k, v in (event.get("usage") or {}).items() if v is not None}
                if reason := (event.get("delta") or {}).get("stop_reason"):
                    yield StreamEvent(finish_reason=_FINISH.get(reason, "stop"))
            elif kind == "message_stop":
                yield StreamEvent(usage=self.normalize_usage(usage))
                return
            elif kind == "error":
                raise self.normalize_error(500, event, httpx.Headers())
        raise truncated_stream()

    async def health(self, ctx: CallContext) -> HealthResult:
        await self.list_models(ctx)
        return HealthResult(True)

    async def list_models(self, ctx: CallContext) -> list[str]:
        body = await self._send("GET", "/v1/models?limit=100", ctx)
        return sorted(m["id"] for m in body.get("data", []) if "id" in m)

    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None:
        if "input_tokens" not in raw:
            return None
        # Relay never enables prompt caching; if cached counts appear they are billed at the
        # full input rate, which over-states rather than under-states the charge.
        total_in = sum(
            int(raw.get(k) or 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        return Usage(total_in, int(raw.get("output_tokens") or 0))

    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError:
        err = body.get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        details = err.get("details") if isinstance(err.get("details"), dict) else {}
        message = str(err.get("message") or f"Anthropic returned HTTP {status}")
        kind = _ERROR_TYPES.get(err.get("type") or "")
        if details and details.get("error_code") == "enforced_spend_limit_reached":
            kind, message = ErrorClass.INVALID_CREDENTIALS, "Anthropic spend limit reached"
        if kind is None:
            if status in (401, 402, 403):
                kind = ErrorClass.INVALID_CREDENTIALS
            elif status == 429:
                kind = ErrorClass.RATE_LIMITED
            elif status in (503, 529):
                kind = ErrorClass.UNAVAILABLE
            elif status == 504:
                kind = ErrorClass.TIMEOUT
            else:
                kind = ErrorClass.INTERNAL if status >= 500 else ErrorClass.INVALID_REQUEST
        return ProviderError(
            kind,
            message,
            status=status,
            retry_after=parse_retry_after(headers),
            may_have_executed=kind is ErrorClass.TIMEOUT,
        )
