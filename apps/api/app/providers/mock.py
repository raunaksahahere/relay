"""Deterministic simulated providers for development, demos, tests and benchmarks.

They run in process and never touch the network, but fail in the same ways real
providers do, so the gateway around them is exercised for real. Faults are read from
Redis on every call: all API workers see the same simulated outage.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

import httpx
from redis.asyncio import Redis

from app.providers.base import (
    CallContext,
    Completion,
    ErrorClass,
    HealthResult,
    ProviderAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    Usage,
)

FAULT_MODES = (
    "timeout", "http_500", "http_503", "rate_limit", "connection", "high_latency",
    "mid_stream", "invalid_credentials", "content_policy",
)  # fmt: skip

# Typical response times per simulated provider, in ms.
_BASE_LATENCY = {"openai-sim": 180, "anthropic-sim": 240, "ollama-sim": 90}


@dataclass(frozen=True, slots=True)
class Fault:
    mode: str | None = None
    latency_ms: int | None = None  # overrides the simulated response time
    remaining: int | None = None  # fail this many calls, then recover


class FaultStore:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    @staticmethod
    def _key(provider_id: UUID) -> str:
        return f"mock:fault:{provider_id}"

    async def set(self, provider_id: UUID, fault: Fault, ttl_s: int = 3600) -> None:
        await self.redis.set(self._key(provider_id), json.dumps(asdict(fault)), ex=ttl_s)

    async def clear(self, provider_id: UUID) -> None:
        await self.redis.delete(self._key(provider_id), self._key(provider_id) + ":n")

    async def peek(self, provider_id: UUID) -> Fault:
        raw = await self.redis.get(self._key(provider_id))
        return Fault(**json.loads(raw)) if raw else Fault()

    async def take(self, provider_id: UUID) -> Fault:
        fault = await self.peek(provider_id)
        if fault.mode and fault.remaining is not None:
            used = await self.redis.incr(self._key(provider_id) + ":n")
            if used > fault.remaining:
                await self.clear(provider_id)
                return Fault(latency_ms=fault.latency_ms)
        return fault


_OPENERS = (
    "Here is a short, direct answer.",
    "In plain terms, it works like this.",
    "The key idea is simple.",
)
_BODY = (
    "A distributed system is a group of independent computers that cooperate over a network "
    "and appear to their users as one system.",
    "Because any machine or link can fail, the design has to assume partial failure and keep "
    "working around it.",
    "Coordination has a cost: the more strictly nodes must agree, the more latency each "
    "operation pays.",
    "Good systems make that trade-off explicit, retry only what is safe to repeat, and expose "
    "enough signals to explain what happened.",
)


def _answer(req: ProviderRequest, slug: str) -> tuple[list[str], Usage, str]:
    prompt = "\n".join(m.content for m in req.messages)
    seed = hashlib.sha256(f"{slug}:{req.model}:{prompt}".encode()).digest()
    last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
    quoted = " ".join(last_user.split())[:80]
    text = (
        f'[Simulated response from {slug}] {_OPENERS[seed[0] % 3]} You asked: "{quoted}". '
        + " ".join(_BODY[: 2 + seed[1] % 3])
    )
    words = [w + " " for w in text.split(" ")]
    finish = "stop"
    if len(words) > req.max_tokens:
        words, finish = words[: req.max_tokens], "length"
    words[-1] = words[-1].rstrip()
    return words, Usage(max(1, len(prompt) // 4), len(words)), finish


class MockAdapter(ProviderAdapter):
    kind = "mock"

    def __init__(self, faults: FaultStore) -> None:
        self.faults = faults

    @staticmethod
    def _latency(req: ProviderRequest, ctx: CallContext, fault: Fault) -> float:
        if fault.latency_ms is not None:
            return fault.latency_ms / 1000
        prompt = "".join(m.content for m in req.messages)
        spread = hashlib.sha256(prompt.encode()).digest()[2] / 255  # deterministic jitter
        return _BASE_LATENCY.get(ctx.slug, 150) * (0.8 + 0.4 * spread) / 1000

    @staticmethod
    async def _fail_before_response(fault: Fault) -> None:
        match fault.mode:
            case "timeout":
                await asyncio.sleep(3600)  # cancelled by the attempt timeout
            case "http_500":
                raise ProviderError(ErrorClass.INTERNAL, "Simulated HTTP 500", status=500)
            case "http_503":
                raise ProviderError(ErrorClass.UNAVAILABLE, "Simulated HTTP 503", status=503)
            case "rate_limit":
                raise ProviderError(
                    ErrorClass.RATE_LIMITED, "Simulated HTTP 429", status=429, retry_after=20
                )
            case "connection":
                raise ProviderError(ErrorClass.CONNECTION, "Simulated connection refused")
            case "invalid_credentials":
                raise ProviderError(
                    ErrorClass.INVALID_CREDENTIALS, "Simulated HTTP 401", status=401
                )
            case "content_policy":
                raise ProviderError(
                    ErrorClass.CONTENT_POLICY, "Simulated policy refusal", status=400
                )

    async def chat(self, req: ProviderRequest, ctx: CallContext) -> Completion:
        fault = await self.faults.take(ctx.provider_id)
        await self._fail_before_response(fault)
        latency = self._latency(req, ctx, fault)
        if fault.mode == "mid_stream":
            await asyncio.sleep(latency / 2)
            raise ProviderError(
                ErrorClass.CONNECTION, "Simulated connection loss", may_have_executed=True
            )
        await asyncio.sleep(latency)
        words, usage, finish = _answer(req, ctx.slug)
        return Completion("".join(words), finish, usage)

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        fault = await self.faults.take(ctx.provider_id)
        await self._fail_before_response(fault)
        latency = self._latency(req, ctx, fault)
        words, usage, finish = _answer(req, ctx.slug)
        await asyncio.sleep(latency * 0.6)
        # Timers round up to a millisecond. Due times keep that from adding up over the words.
        clock = asyncio.get_running_loop().time
        due = clock()
        for index, word in enumerate(words):
            if fault.mode == "mid_stream" and index == 12:
                raise ProviderError(
                    ErrorClass.CONNECTION, "Simulated mid-stream disconnect", may_have_executed=True
                )
            yield StreamEvent(text=word)
            due += min(0.02, latency / len(words))
            await asyncio.sleep(max(0.0, due - clock()))
        yield StreamEvent(finish_reason=finish, usage=usage)

    async def health(self, ctx: CallContext) -> HealthResult:
        fault = await self.faults.peek(ctx.provider_id)
        if fault.mode in (None, "high_latency", "mid_stream", "content_policy"):
            return HealthResult(True, "Simulated provider")
        return HealthResult(False, f"Simulated fault: {fault.mode}")

    async def list_models(self, ctx: CallContext) -> list[str]:
        return []

    def normalize_usage(self, raw: dict[str, Any]) -> Usage | None:
        return Usage(int(raw.get("input", 0)), int(raw.get("output", 0)))

    def normalize_error(self, status: int, body: Any, headers: httpx.Headers) -> ProviderError:
        return ProviderError(ErrorClass.INTERNAL, f"Simulated HTTP {status}", status=status)
