"""OpenAI Chat Completions.

Contract: https://developers.openai.com/api/reference/resources/chat (read 2026-12-25).
"""

import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.providers.base import (
    CallContext,
    ChatMessage,
    Completion,
    EmbeddingCall,
    Embeddings,
    ErrorClass,
    HttpAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    ToolCall,
    ToolDelta,
    Usage,
    checked_vectors,
    parse_retry_after,
    truncated_stream,
)

# 429 codes that mean the account is out of money or quota: waiting will not help.
_BILLING_CODES = {
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
    "insufficient_quota",
}
_POLICY_CODES = {"misalignment_policy_violation", "content_policy_violation", "content_filter"}
_FINISH = {
    "stop": "stop",
    "length": "length",
    "content_filter": "content_filter",
    "tool_calls": "tool_calls",
}


def _message(m: ChatMessage) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m.role, "content": m.content}
    if m.tool_calls:
        out["content"] = m.content or None
        out["tool_calls"] = [c.as_openai() for c in m.tool_calls]
    if m.tool_call_id:
        out["tool_call_id"] = m.tool_call_id
    return out


def _position(row: Any) -> int:
    index = row.get("index") if isinstance(row, dict) else None
    return index if isinstance(index, int) else 0


def _path(ctx: CallContext, path: str) -> str:
    """Adds the API version unless the base URL already ends in one."""
    last = (ctx.base_url or "").split("://", 1)[-1].split("/")
    return path if len(last) > 1 and re.match(r"v\d", last[-1]) else f"/v1{path}"


class OpenAIAdapter(HttpAdapter):
    kind = "openai"

    def headers(self, ctx: CallContext) -> dict[str, str]:
        return {"Authorization": f"Bearer {ctx.api_key}"}

    def _payload(self, req: ProviderRequest, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": req.model,
            "messages": [_message(m) for m in req.messages],
            # max_tokens is deprecated upstream; this limit also covers reasoning tokens.
            "max_completion_tokens": req.max_tokens,
        }
        if req.temperature is not None:
            # A custom temperature is only accepted with reasoning off. Models that cannot
            # turn it off are marked supports_temperature=false in the catalog.
            payload |= {"temperature": req.temperature, "reasoning_effort": "none"}
        if req.stop:
            payload["stop"] = list(req.stop)
        if req.tools:
            # Chat Completions accepts function tools from the GPT-6 family only with
            # reasoning off. Models that refuse even then are marked supports_tools=false.
            payload |= {"tools": list(req.tools), "reasoning_effort": "none"}
        if req.tool_choice is not None:
            payload["tool_choice"] = req.tool_choice
        if req.parallel_tool_calls is not None:
            payload["parallel_tool_calls"] = req.parallel_tool_calls
        if req.response_format:
            payload["response_format"] = req.response_format
        if stream:
            payload |= {"stream": True, "stream_options": {"include_usage": True}}
        return payload

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send(
            "POST", _path(ctx, "/chat/completions"), ctx, self._payload(req, False)
        )
        try:
            choice = body["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                ErrorClass.INTERNAL, "Unexpected response shape", may_have_executed=True
            ) from exc
        text = message.get("content") or message.get("refusal") or ""
        finish = "content_filter" if message.get("refusal") else choice.get("finish_reason")
        try:
            calls = tuple(
                ToolCall(c["id"], c["function"]["name"], c["function"]["arguments"])
                for c in message.get("tool_calls") or []
            )
        except (KeyError, TypeError) as exc:
            raise ProviderError(
                ErrorClass.INTERNAL, "Unexpected response shape", may_have_executed=True
            ) from exc
        return Completion(
            text,
            _FINISH.get(finish or "stop", "stop"),
            self.normalize_usage(body.get("usage") or {}),
            calls,
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        finished = False
        async for chunk in self._sse(
            _path(ctx, "/chat/completions"), ctx, self._payload(req, True)
        ):
            if "error" in chunk:
                raise self.normalize_error(500, chunk, httpx.Headers())
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if text := delta.get("content") or delta.get("refusal"):
                    yield StreamEvent(text=text)
                for call in delta.get("tool_calls") or []:
                    function = call.get("function") or {}
                    yield StreamEvent(
                        tool=ToolDelta(
                            int(call.get("index") or 0),
                            function.get("arguments") or "",
                            call.get("id"),
                            function.get("name"),
                        )
                    )
                if reason := choice.get("finish_reason"):
                    finished = True
                    yield StreamEvent(finish_reason=_FINISH.get(reason, "stop"))
            if chunk.get("usage"):
                yield StreamEvent(usage=self.normalize_usage(chunk["usage"]))
        if not finished:
            raise truncated_stream()

    async def embed(self, req: EmbeddingCall, ctx: CallContext) -> Embeddings:
        payload: dict[str, Any] = {
            "model": req.model,
            "input": list(req.inputs),
            "encoding_format": "float",
        }
        if req.dimensions:
            payload["dimensions"] = req.dimensions
        body = await self._send("POST", _path(ctx, "/embeddings"), ctx, payload)
        rows = body.get("data")
        if isinstance(rows, list):
            rows = [
                r.get("embedding") if isinstance(r, dict) else None
                for r in sorted(rows, key=_position)
            ]
        return Embeddings(
            checked_vectors(rows, len(req.inputs)),
            self.normalize_usage(body.get("usage") or {}),
        )

    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None:
        if "prompt_tokens" not in raw:
            return None
        # completion_tokens already includes reasoning tokens.
        details = raw.get("prompt_tokens_details") or {}
        return Usage(
            int(raw["prompt_tokens"]),
            int(raw.get("completion_tokens") or 0),
            int(details.get("cached_tokens") or 0),
            int(details.get("cache_write_tokens") or 0),
        )

    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError:
        err = body.get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code, type_ = err.get("code") or "", err.get("type") or ""
        message = str(err.get("message") or f"The provider returned HTTP {status}")
        retry_after = parse_retry_after(headers)
        if code in _POLICY_CODES:
            kind = ErrorClass.CONTENT_POLICY
        elif code in _BILLING_CODES or type_ == "insufficient_quota":
            kind, message = (
                ErrorClass.INVALID_CREDENTIALS,
                "The provider account is out of credit or quota",
            )
        elif status in (401, 403):
            kind = ErrorClass.INVALID_CREDENTIALS
        elif status == 429 or type_ == "rate_limit_error":
            kind = ErrorClass.RATE_LIMITED
        elif status in (502, 503, 504) or type_ == "service_unavailable_error":
            kind = ErrorClass.UNAVAILABLE
        elif status >= 500:
            kind = ErrorClass.INTERNAL
        elif status == 408:
            kind = ErrorClass.TIMEOUT
        elif code == "unsupported_parameter" or status == 404:
            kind = ErrorClass.UNSUPPORTED
        else:
            kind = ErrorClass.INVALID_REQUEST
        return ProviderError(kind, message, status=status, retry_after=retry_after)
