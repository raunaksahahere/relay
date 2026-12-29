"""Free checks of a deployment: can it be reached, is the key accepted, what does it offer.

Only model lists and key-information endpoints are read. Nothing here generates text, so
nothing here is billed as usage; the requests do count toward a provider's request limits.
"""

import asyncio
import json
import time
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import httpx

from app.providers.anthropic import API_VERSION
from app.providers.base import parse_retry_after
from app.providers.presets import Preset
from app.security.outbound import Outbound
from app.security.redaction import redact_text

MAX_BYTES = 16 * 1024 * 1024
MAX_PAGES = 20
MAX_MODELS = 5000
TIMEOUT_S = 10.0

# status -> (may traffic be sent there, what to do about it)
STATUSES: dict[str, tuple[bool, str]] = {
    "healthy": (True, ""),
    "degraded": (True, "Check the recent errors and the circuit breaker."),
    "unreachable": (
        False,
        "Check the endpoint address, and that the server is running and reachable from Relay.",
    ),
    "invalid_credentials": (
        False,
        "Check that the API key is active and belongs to this provider, then replace it.",
    ),
    "insufficient_permissions": (
        False,
        "Give the key permission to list and use models, or check the account's status.",
    ),
    "rate_limited": (True, "Review the provider's quota. Relay will check again later."),
    "invalid_response": (
        False,
        "Check that the base URL is the API and not a web page or another service.",
    ),
    "unsupported_protocol": (
        True,
        "This endpoint does not list its models. Add them by hand and send a test request.",
    ),
    "unlisted": (True, "Add the models by hand, under the names they have at the provider."),
    "model_unavailable": (True, "Refresh the available models and check the model's name."),
    "disabled": (False, "Turn the deployment on to use it."),
    "unknown": (True, "Run a connection check."),
}


@dataclass(frozen=True, slots=True)
class Target:
    preset: Preset
    base_url: str
    auth: str
    api_key: str | None
    path_prefix: str
    connect_timeout_s: float = 5.0


@dataclass(slots=True)
class Offer:
    """One model as the provider describes it. Only stated facts are filled in."""

    id: str
    name: str = ""
    kind: str | None = None  # chat, embedding, other
    capabilities: dict[str, Any] = field(default_factory=dict)
    prices: dict[str, str] = field(default_factory=dict)  # USD per million tokens
    lifecycle: str = "active"
    note: str = ""
    aliases: list[str] = field(default_factory=list)

    def details(self) -> dict[str, Any]:
        return {
            "name": self.name or self.id, "kind": self.kind, "capabilities": self.capabilities,
            "prices": self.prices, "lifecycle": self.lifecycle, "note": self.note,
            "aliases": self.aliases,
        }  # fmt: skip


class CheckFailed(Exception):
    def __init__(self, status: str, message: str, retry_after: float | None = None) -> None:
        self.status, self.retry_after = status, retry_after
        self.message = redact_text(message)[:300]
        super().__init__(self.message)


@dataclass(slots=True)
class Check:
    status: str
    message: str
    latency_ms: float
    offers: list[Offer] | None = None

    @property
    def up(self) -> bool:
        return STATUSES[self.status][0]

    @property
    def remedy(self) -> str:
        return STATUSES[self.status][1]

    def steps(self) -> list[dict[str, str]]:
        """The same outcome as a list of questions, for the setup wizard."""
        s = self.status
        # How far the check got before it stopped.
        stopped = {
            "unreachable": 0, "invalid_credentials": 1, "insufficient_permissions": 1,
            "rate_limited": 2, "unsupported_protocol": 2, "invalid_response": 3, "unlisted": 4,
        }  # fmt: skip
        reached = stopped.get(s, 5)
        names = ("Endpoint reachable", "Credentials accepted", "Protocol supported",
                 "Response understood", "Models listed")  # fmt: skip
        out = []
        for i, name in enumerate(names):
            state = "passed" if i < reached else ("failed" if i == reached else "skipped")
            out.append(
                {"name": name, "state": state, "detail": self.message if i == reached else ""}
            )
        if self.offers is not None:
            out[4]["detail"] = f"{len(self.offers)} models"
        return out


def _message(body: Any, status: int) -> str:
    """The words of an error, wherever the provider puts them."""
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        error = body.get("error")
        nested = error.get("message") if isinstance(error, dict) else error
        for text in (nested, body.get("message"), body.get("detail")):
            if isinstance(text, str) and text:
                return text
    return f"The server answered HTTP {status}"


class Reader:
    """GET requests to one deployment, with its credential and within the outbound policy."""

    def __init__(self, client: httpx.AsyncClient, outbound: Outbound, target: Target) -> None:
        self.client, self.outbound, self.target = client, outbound, target
        t = target
        key = t.api_key or ""
        self.headers = {"accept": "application/json"}
        if t.auth == "bearer":
            self.headers["authorization"] = f"Bearer {key}"
        elif t.auth != "none":
            self.headers[t.auth] = key
        if t.preset.protocol == "anthropic":
            self.headers["anthropic-version"] = API_VERSION

    def url(self, path: str) -> str:
        t = self.target
        base = t.base_url.rstrip("/")
        if t.preset.protocol == "openai":
            last = base.split("://", 1)[-1].split("/")
            versioned = len(last) > 1 and last[-1][:1] == "v" and last[-1][1:2].isdigit()
            path = path if versioned else f"{t.path_prefix}{path}"
        return base + path

    async def get(self, path: str, *, root: bool = False, body: Any = None) -> Any:
        t = self.target
        if root:  # beside the versioned API, not below it
            origin = httpx.URL(t.base_url).copy_with(raw_path=path.encode())
            url = str(origin)
        else:
            url = self.url(path)
        if refused := self.outbound.refusal(url.split("?", 1)[0]):
            raise CheckFailed("unreachable", refused[1])
        try:
            async with self.client.stream(
                "GET" if body is None else "POST",
                url,
                json=body,
                headers=self.headers,
                timeout=httpx.Timeout(TIMEOUT_S, connect=t.connect_timeout_s),
                follow_redirects=False,
            ) as response:
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw += chunk
                    if len(raw) > MAX_BYTES:
                        raise CheckFailed("invalid_response", "The answer was too large")
        except httpx.TimeoutException:
            raise CheckFailed("unreachable", "The server did not answer in time") from None
        except httpx.HTTPError:
            raise CheckFailed("unreachable", "Could not connect to the server") from None
        try:
            parsed: Any = json.loads(bytes(raw))
        except ValueError:
            parsed = None
        status = response.status_code
        if status < 300:
            if not isinstance(parsed, dict | list):
                raise CheckFailed("invalid_response", "The answer is not JSON")
            return parsed
        message = _message(parsed, status)
        if t.api_key and len(t.api_key) >= 8:
            message = message.replace(t.api_key, "[redacted]")
        if status < 400:
            raise CheckFailed(
                "invalid_response", "The server redirects elsewhere, which Relay does not follow"
            )
        # Google reports a bad key as a 400.
        details = json.dumps(parsed) if parsed is not None else ""
        if status == 401 or "API_KEY_INVALID" in details:
            raise CheckFailed("invalid_credentials", message)
        if status in (402, 403):
            raise CheckFailed("insufficient_permissions", message)
        if status == 429:
            raise CheckFailed("rate_limited", message, parse_retry_after(response.headers))
        if status in (404, 405, 501):
            raise CheckFailed("unsupported_protocol", "The endpoint does not list its models")
        if status >= 500:
            raise CheckFailed("unreachable", message)
        raise CheckFailed("invalid_response", message)


def _rows(body: Any, key: str = "data") -> list[dict[str, Any]]:
    rows = body if isinstance(body, list) else body.get(key)
    if not isinstance(rows, list):
        raise CheckFailed("invalid_response", "The answer does not contain a list of models")
    return [r for r in rows if isinstance(r, dict)]


def _count(row: dict[str, Any], *names: str) -> int | None:
    for name in names:
        value = row.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return None


def _limits(
    row: dict[str, Any], context: tuple[str, ...], output: tuple[str, ...]
) -> dict[str, Any]:
    found = {"context_window": _count(row, *context), "max_output_tokens": _count(row, *output)}
    return {k: v for k, v in found.items() if v is not None}


async def _openai(r: Reader) -> list[Offer]:
    out = []
    for row in _rows(await r.get(r.target.preset.discovery.path)):
        if not isinstance(row.get("id"), str):
            continue
        # vLLM says max_model_len, Groq context_window, others context_length.
        limits = _limits(
            row,
            ("context_window", "context_length", "max_model_len", "max_context_length"),
            ("max_completion_tokens", "max_output_tokens"),
        )
        kind = row.get("type") if row.get("type") in ("chat", "embedding") else None
        inactive = row.get("active") is False
        out.append(
            Offer(
                row["id"],
                str(row.get("name") or row.get("display_name") or ""),
                kind,
                limits,
                lifecycle="unavailable" if inactive else "active",
            )
        )
    return out


async def _anthropic(r: Reader) -> list[Offer]:
    out: list[Offer] = []
    after = ""
    for _ in range(MAX_PAGES):
        path = "/v1/models?limit=1000" + (f"&after_id={quote(after)}" if after else "")
        body = await r.get(path)
        for row in _rows(body):
            facts = _limits(row, ("max_input_tokens",), ("max_tokens",))
            schema = ((row.get("capabilities") or {}).get("structured_outputs") or {}).get(
                "supported"
            )
            if isinstance(schema, bool):
                facts |= {"supports_json_schema": schema, "supports_strict": schema}
            old = row.get("lifecycle") == "deprecated"
            retires = str(row.get("retires_at") or "")[:10]
            out.append(
                Offer(
                    str(row.get("id")),
                    str(row.get("display_name") or ""),
                    "chat",
                    facts,
                    lifecycle="deprecated" if old else "active",
                    note=f"Retires on {retires}" if old and retires else "",
                )
            )
        after = str(body.get("last_id") or "") if isinstance(body, dict) else ""
        if not after or not body.get("has_more"):
            break
    return out


async def _gemini(r: Reader) -> list[Offer]:
    out: list[Offer] = []
    token = ""
    for _ in range(MAX_PAGES):
        body = await r.get(
            "/v1beta/models?pageSize=1000" + (f"&pageToken={quote(token)}" if token else "")
        )
        for row in _rows(body, "models"):
            methods = row.get("supportedGenerationMethods") or []
            chat, embedding = "generateContent" in methods, "embedContent" in methods
            out.append(
                Offer(
                    str(row.get("name", "")).removeprefix("models/"),
                    str(row.get("displayName") or ""),
                    "chat" if chat else "embedding" if embedding else "other",
                    _limits(row, ("inputTokenLimit",), ("outputTokenLimit",)),
                )
            )
        token = str(body.get("nextPageToken") or "")
        if not token:
            break
    return out


async def _mistral(r: Reader) -> list[Offer]:
    out = []
    for row in _rows(await r.get("/models")):
        can = row.get("capabilities") or {}
        facts = _limits(row, ("max_context_length",), ())
        if isinstance(tools := can.get("function_calling"), bool):
            facts["supports_tools"] = tools
        kind = "chat" if can.get("completion_chat") else "other"
        if can.get("embedding") or "embed" in str(row.get("id")):
            kind = "embedding"
        old, successor = row.get("deprecation"), row.get("deprecation_replacement_model")
        note = f"Deprecated {str(old)[:10]}" if old else ""
        out.append(
            Offer(
                str(row.get("id")),
                str(row.get("name") or ""),
                kind,
                facts,
                lifecycle="deprecated" if old else "active",
                note=note + (f", replaced by {successor}" if old and successor else ""),
                aliases=[str(a) for a in row.get("aliases") or []],
            )
        )
    return out


def _per_million(value: Any) -> str | None:
    """OpenRouter's USD per token, as a string. Negative means that it varies."""
    try:
        usd = Decimal(str(value)) * 1_000_000
    except InvalidOperation:
        return None
    if not usd.is_finite() or usd < 0:
        return None
    return f"{usd.quantize(Decimal('0.000001'), ROUND_UP).normalize():f}"


async def _openrouter(r: Reader) -> list[Offer]:
    if check := r.target.preset.discovery.check_path:
        await r.get(check)  # the model list is public, so it says nothing about the key
    out: list[Offer] = []
    for path, kind in (("/models", "chat"), ("/embeddings/models", "embedding")):
        try:
            rows = _rows(await r.get(path))
        except CheckFailed:
            if kind == "chat":
                raise
            continue
        for row in rows:
            facts = _limits(row, ("context_length",), ())
            top = row.get("top_provider") or {}
            facts |= _limits(top, (), ("max_completion_tokens",))
            if isinstance(names := row.get("supported_parameters"), list) and kind == "chat":
                facts |= {
                    "supports_tools": "tools" in names,
                    "supports_streaming_tools": "tools" in names,
                    "supports_tool_choice": "tool_choice" in names,
                    "supports_parallel_tools": "parallel_tool_calls" in names,
                    "supports_json_mode": "response_format" in names,
                    "supports_json_schema": "structured_outputs" in names,
                    "supports_strict": "structured_outputs" in names,
                    "supports_temperature": "temperature" in names,
                    "supports_stop": "stop" in names,
                }
            raw = row.get("pricing") or {}
            prices = {
                "input": _per_million(raw.get("prompt")),
                "output": _per_million(raw.get("completion")),
                "cached_input": _per_million(raw["input_cache_read"])
                if "input_cache_read" in raw
                else None,
            }
            ends = row.get("expiration_date")
            out.append(
                Offer(
                    str(row.get("id")),
                    str(row.get("name") or ""),
                    kind,
                    facts,
                    {k: v for k, v in prices.items() if v is not None},
                    lifecycle="deprecated" if ends else "active",
                    note=f"Ends on {str(ends)[:10]}" if ends else "",
                )
            )
    return out


async def _ollama(r: Reader) -> list[Offer]:
    rows = _rows(await r.get("/api/tags"), "models")
    gate = asyncio.Semaphore(4)

    async def describe(name: str) -> Offer:
        """/api/show says what a model can do. Older servers do not, which is fine."""
        async with gate:
            try:
                shown = await r.get("/api/show", body={"model": name})
            except CheckFailed:
                return Offer(name)
        can = shown.get("capabilities")
        info = shown.get("model_info") or {}
        facts: dict[str, Any] = {}
        for key, value in info.items():
            if key.endswith(".context_length") and isinstance(value, int):
                facts["context_window"] = value
            elif key.endswith(".embedding_length") and "embedding" in (can or []):
                facts["embedding_dimensions"] = value
        if not isinstance(can, list):
            return Offer(name, capabilities=facts)
        if "embedding" not in can:
            facts |= {
                "supports_tools": "tools" in can,
                "supports_streaming_tools": "tools" in can,
                "supports_vision": "vision" in can,
            }
        return Offer(name, kind="embedding" if "embedding" in can else "chat", capabilities=facts)

    names = [str(row["name"]) for row in rows if row.get("name")]
    return list(await asyncio.gather(*(describe(n) for n in names[:200])))


async def _lm_studio(r: Reader) -> list[Offer]:
    listed = await _openai(r)
    try:
        native = _rows(await r.get("/api/v0/models", root=True))
    except CheckFailed:
        return listed  # only the plain list is guaranteed
    more = {row.get("id"): row for row in native}
    for offer in listed:
        row = more.get(offer.id, {})
        if kind := {"llm": "chat", "vlm": "chat", "embeddings": "embedding"}.get(
            row.get("type", "")
        ):
            offer.kind = kind
        offer.capabilities |= _limits(row, ("max_context_length",), ())
    return listed


async def _unlisted(r: Reader) -> list[Offer]:
    await r.get(r.target.preset.discovery.path)
    raise CheckFailed(
        "unlisted", f"The key works. {r.target.preset.name} does not list what you have deployed"
    )


_FORMATS = {
    "openai": _openai, "anthropic": _anthropic, "gemini": _gemini, "mistral": _mistral,
    "openrouter": _openrouter, "ollama": _ollama, "lm_studio": _lm_studio,
    "unlisted": _unlisted,
}  # fmt: skip


async def check(client: httpx.AsyncClient, outbound: Outbound, target: Target) -> Check:
    """Asks for the model list, which answers every free question at once."""
    started = time.perf_counter()

    def took() -> float:
        return (time.perf_counter() - started) * 1000

    reader = Reader(client, outbound, target)
    try:
        offers = await _FORMATS[target.preset.discovery.format](reader)
    except CheckFailed as failed:
        return Check(failed.status, failed.message, took())
    except (AttributeError, TypeError, KeyError):
        return Check("invalid_response", "The list of models has an unexpected shape", took())
    unique = {o.id: o for o in offers if o.id and len(o.id) <= 200}
    return Check("healthy", "", took(), list(unique.values())[:MAX_MODELS])


async def ping(client: httpx.AsyncClient, outbound: Outbound, target: Target) -> Check:
    """The recurring health check: one small request."""
    d = target.preset.discovery
    started = time.perf_counter()
    path = d.check_path or d.path
    if d.format == "anthropic":
        path += "?limit=1"
    elif d.format == "gemini":
        path += "?pageSize=1"
    try:
        await Reader(client, outbound, target).get(path)
    except CheckFailed as failed:
        return Check(failed.status, failed.message, (time.perf_counter() - started) * 1000)
    return Check("healthy", "", (time.perf_counter() - started) * 1000)
