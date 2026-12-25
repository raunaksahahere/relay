"""Ollama's native /api/chat (https://docs.ollama.com/api/chat).

The error body, {"error": "<message>"}, is undocumented; it was confirmed against a local
0.33.2 server.
"""

import json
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
        return {
            "model": req.model,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages],
            "options": options,
            # Hidden reasoning would otherwise use up num_predict before any answer text.
            "think": False,
            "stream": stream,
        }

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        body = await self._send("POST", "/api/chat", ctx, self._payload(req, False))
        return Completion(
            (body.get("message") or {}).get("content") or "",
            "length" if body.get("done_reason") == "length" else "stop",
            self.normalize_usage(body),
        )

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        async for line in self._lines("/api/chat", ctx, self._payload(req, True)):
            body = json.loads(line)
            if "error" in body:
                raise self.normalize_error(500, body, httpx.Headers())
            if text := (body.get("message") or {}).get("content"):
                yield StreamEvent(text=text)
            if body.get("done"):
                yield StreamEvent(
                    finish_reason="length" if body.get("done_reason") == "length" else "stop",
                    usage=self.normalize_usage(body),
                )
                return
        raise truncated_stream()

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
