"""OpenAI Chat Completions.

Contract: https://developers.openai.com/api/reference/resources/chat (read 2026-12-25).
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
_FINISH = {"stop": "stop", "length": "length", "content_filter": "content_filter"}


class OpenAIAdapter(HttpAdapter):
    kind = "openai"

    def headers(self, ctx: CallContext) -> dict[str, str]:
        return {"Authorization": f"Bearer {ctx.api_key}"}

    def _payload(self, req: ProviderRequest, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": req.model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            # max_tokens is deprecated upstream; this limit also covers reasoning tokens.
            "max_completion_tokens": req.max_tokens,
        }
        if req.temperature is not None:
            # A custom temperature is only accepted with reasoning off. Models that cannot
            # turn it off are marked supports_temperature=false in the catalog.
            payload |= {"temperature": req.temperature, "reasoning_effort": "none"}
        if req.stop:
            payload["stop"] = list(req.stop)
        if stream:
            payload |= {"stream": True, "stream_options": {"include_usage": True}}
        return payload

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send("POST", "/v1/chat/completions", ctx, self._payload(req, False))
        try:
            choice = body["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(
                ErrorClass.INTERNAL, "Unexpected OpenAI response shape", may_have_executed=True
            ) from exc
        text = message.get("content") or message.get("refusal") or ""
        finish = "content_filter" if message.get("refusal") else choice.get("finish_reason")
        return Completion(
            text,
            _FINISH.get(finish or "stop", "stop"),
            self.normalize_usage(body.get("usage") or {}),
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        finished = False
        async for chunk in self._sse("/v1/chat/completions", ctx, self._payload(req, True)):
            if "error" in chunk:
                raise self.normalize_error(500, chunk, httpx.Headers())
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if text := delta.get("content") or delta.get("refusal"):
                    yield StreamEvent(text=text)
                if reason := choice.get("finish_reason"):
                    finished = True
                    yield StreamEvent(finish_reason=_FINISH.get(reason, "stop"))
            if chunk.get("usage"):
                yield StreamEvent(usage=self.normalize_usage(chunk["usage"]))
        if not finished:
            raise truncated_stream()

    async def health(self, ctx: CallContext) -> HealthResult:
        await self.list_models(ctx)
        return HealthResult(True)

    async def list_models(self, ctx: CallContext) -> list[str]:
        body = await self._send("GET", "/v1/models", ctx)
        return sorted(m["id"] for m in body.get("data", []) if "id" in m)

    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None:
        if "prompt_tokens" not in raw:
            return None
        # completion_tokens already includes reasoning tokens.
        return Usage(int(raw["prompt_tokens"]), int(raw.get("completion_tokens") or 0))

    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError:
        err = body.get("error") if isinstance(body, dict) else None
        err = err if isinstance(err, dict) else {}
        code, type_ = err.get("code") or "", err.get("type") or ""
        message = str(err.get("message") or f"OpenAI returned HTTP {status}")
        retry_after = parse_retry_after(headers)
        if code in _POLICY_CODES:
            kind = ErrorClass.CONTENT_POLICY
        elif code in _BILLING_CODES or type_ == "insufficient_quota":
            kind, message = ErrorClass.INVALID_CREDENTIALS, "OpenAI account is out of quota"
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
