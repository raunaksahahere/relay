"""Anthropic Messages API, version 2026-10-21.

Contract: https://platform.claude.com/docs/en/api/errors and .../build-with-claude/streaming
(read 2026-12-25). This API version rejects temperature, top_p and top_k, so the catalog
marks these models supports_temperature=false and routing filters on it.
"""

from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import (
    CallContext,
    Completion,
    ErrorClass,
    HealthResult,
    HttpAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    Usage,
    parse_retry_after,
    truncated_stream,
)

API_VERSION = "2026-10-21"

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}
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


class AnthropicAdapter(HttpAdapter):
    kind = "anthropic"

    def headers(self, ctx: CallContext) -> dict[str, str]:
        return {"x-api-key": ctx.api_key or "", "anthropic-version": API_VERSION}

    def _payload(self, req: ProviderRequest, stream: bool) -> dict[str, Any]:
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        payload: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "messages": [
                {"role": m.role, "content": m.content} for m in req.messages if m.role != "system"
            ],
        }
        if system:
            payload["system"] = system
        if req.stop:
            payload["stop_sequences"] = list(req.stop)
        if stream:
            payload["stream"] = True
        return payload

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send("POST", "/v1/messages", ctx, self._payload(req, False))
        text = "".join(
            b.get("text", "") for b in body.get("content") or [] if b.get("type") == "text"
        )
        return Completion(
            text,
            _FINISH.get(body.get("stop_reason") or "", "stop"),
            self.normalize_usage(body.get("usage") or {}),
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        usage: dict[str, Any] = {}
        async for event in self._sse("/v1/messages", ctx, self._payload(req, True)):
            kind = event.get("type")
            if kind == "message_start":
                usage |= (event.get("message") or {}).get("usage") or {}
            elif kind == "content_block_delta":
                delta = event.get("delta") or {}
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
