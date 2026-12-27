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
    EmbeddingCall,
    Embeddings,
    ErrorClass,
    HealthResult,
    ProviderAdapter,
    ProviderError,
    ProviderRequest,
    StreamEvent,
    ToolCall,
    ToolDelta,
    Usage,
    compact_json,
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


def _sample(schema: Any, depth: int = 0) -> Any:
    """The smallest value of a JSON schema's declared type, the same in both engines."""
    if not isinstance(schema, dict) or depth > 8:
        return "example"
    if "const" in schema:
        return schema["const"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), None)
    properties = schema.get("properties")
    if kind == "object" or isinstance(properties, dict):
        properties = properties if isinstance(properties, dict) else {}
        wanted = schema.get("required")
        keys = [k for k in properties if not isinstance(wanted, list) or k in wanted]
        return {k: _sample(properties[k], depth + 1) for k in keys}
    if kind == "array":
        return [_sample(schema["items"], depth + 1)] if "items" in schema else []
    return {"integer": 1, "number": 1, "boolean": True, "null": None}.get(kind or "", "example")


def _tool_calls(req: ProviderRequest, seed: bytes) -> list[ToolCall]:
    """Which tools the simulated model calls: forced ones, else whenever a user just spoke.

    Every tool named in the message is called, so parallel calls can be tried by asking."""
    last = req.messages[-1]
    if not req.tools or req.tool_choice == "none":
        return []
    functions = [t["function"] for t in req.tools]
    if isinstance(req.tool_choice, dict):
        chosen = [f for f in functions if f["name"] == req.tool_choice["function"]["name"]]
    elif req.tool_choice == "required" or last.role == "user":
        chosen = [f for f in functions if f["name"] in last.content] or functions[:1]
    else:
        return []
    if req.parallel_tool_calls is False:
        chosen = chosen[:1]
    return [
        ToolCall(
            f"call_{seed.hex()[:20]}{i}",
            f["name"],
            compact_json(_sample(f.get("parameters") or {"type": "object"})),
        )
        for i, f in enumerate(chosen)
    ]


def _extras_length(req: ProviderRequest) -> int:
    parts = [compact_json(list(req.tools))] if req.tools else []
    parts += [c.arguments for m in req.messages for c in m.tool_calls]
    if req.response_format:
        parts.append(compact_json(req.response_format))
    return sum(len(p) for p in parts)


def _pieces(text: str, size: int = 8) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)]


def _answer(req: ProviderRequest, slug: str) -> tuple[list[str], Usage, str, list[ToolCall]]:
    prompt = "\n".join(m.content for m in req.messages)
    seed = hashlib.sha256(f"{slug}:{req.model}:{prompt}".encode()).digest()
    last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
    quoted = " ".join(last_user.split())[:80]
    input_tokens = max(1, (len(prompt) + _extras_length(req)) // 4)
    if calls := _tool_calls(req, seed):
        pieces = sum(len(_pieces(c.arguments)) for c in calls)
        if pieces <= req.max_tokens:
            return [], Usage(input_tokens, pieces), "tool_calls", calls
    if found := req.response_format:
        value: Any = {"simulated": True, "answer": quoted}
        if found["type"] == "json_schema":
            value = _sample(found["json_schema"]["schema"])
        words = _pieces(compact_json(value))
    else:
        result = req.messages[-1]
        said = (
            f'The tool returned: "{" ".join(result.content.split())[:80]}".'
            if result.role == "tool"
            else f'You asked: "{quoted}".'
        )
        text = f"[Simulated response from {slug}] {_OPENERS[seed[0] % 3]} {said} " + " ".join(
            _BODY[: 2 + seed[1] % 3]
        )
        words = [w + " " for w in text.split(" ")]
    finish = "stop"
    if len(words) > req.max_tokens:
        words, finish = words[: req.max_tokens], "length"
    if not req.response_format:
        words[-1] = words[-1].rstrip()
    return words, Usage(input_tokens, len(words)), finish, []


def _vector(model: str, text: str, size: int) -> list[float]:
    """Deterministic and meaningless: equal inputs match, and nothing else is promised."""
    seed = hashlib.sha256(f"{model}:{text}".encode()).digest()
    raw = b"".join(hashlib.sha256(seed + bytes([i % 256, i >> 8 & 255])).digest()
                   for i in range(-(-size // 32)))  # fmt: skip
    return [(b - 128) / 128 for b in raw[:size]]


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
        words, usage, finish, calls = _answer(req, ctx.slug)
        return Completion("".join(words), finish, usage, tuple(calls))

    async def stream(self, req: ProviderRequest, ctx: CallContext) -> AsyncIterator[StreamEvent]:
        fault = await self.faults.take(ctx.provider_id)
        await self._fail_before_response(fault)
        latency = self._latency(req, ctx, fault)
        words, usage, finish, calls = _answer(req, ctx.slug)
        await asyncio.sleep(latency * 0.6)
        events = [StreamEvent(text=word) for word in words]
        for index, call in enumerate(calls):
            events.append(StreamEvent(tool=ToolDelta(index, "", call.id, call.name)))
            events += [StreamEvent(tool=ToolDelta(index, p)) for p in _pieces(call.arguments)]
        # A simulated disconnect lands mid-answer even when the answer is a short call.
        break_at = min(12, len(events) - 1) if calls or req.response_format else 12
        # Timers round up to a millisecond. Due times keep that from adding up over the words.
        clock = asyncio.get_running_loop().time
        due = clock()
        for index, event in enumerate(events):
            if fault.mode == "mid_stream" and index == break_at:
                raise ProviderError(
                    ErrorClass.CONNECTION, "Simulated mid-stream disconnect", may_have_executed=True
                )
            yield event
            due += min(0.02, latency / len(events))
            await asyncio.sleep(max(0.0, due - clock()))
        yield StreamEvent(finish_reason=finish, usage=usage)

    async def embed(self, req: EmbeddingCall, ctx: CallContext) -> Embeddings:
        fault = await self.faults.take(ctx.provider_id)
        await self._fail_before_response(fault)
        if fault.mode == "mid_stream":
            raise ProviderError(
                ErrorClass.CONNECTION, "Simulated connection loss", may_have_executed=True
            )
        latency = fault.latency_ms if fault.latency_ms is not None else 30
        await asyncio.sleep(latency / 1000)
        size = req.dimensions or 16
        return Embeddings(
            [_vector(req.model, text, size) for text in req.inputs],
            Usage(sum(max(1, len(text) // 4) for text in req.inputs), 0),
        )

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
