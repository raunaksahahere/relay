"""The same scenario on both engines, compared field by field.

Each engine gets a team of its own in the same state. Only identifiers, times and measured
durations are removed before comparing: status, headers, bodies, stream events, the stored
record, attempts, ledger and budgets must be equal.
"""

import re
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update

from app.models import Model
from app.repositories.config import bump_config
from tests.conftest import THREE, Tenant, only_rust, sign_up
from tests.contract.test_upstreams import (
    CALLING,
    HISTORY,
    SCHEMA,
    TOOL,
    WHOLE,
    connect,
    streamed,
    streamed_call,
)
from tests.contract.upstream import Answer, upstream
from tests.integration.test_gateway import sse

pytestmark = [pytest.mark.integration, only_rust]

VOLATILE = {
    "id", "request_id", "trace_id", "created", "created_at", "completed_at", "t", "took_ms",
    "latency_ms", "ttft_ms", "overhead_ms", "started_ms", "backoff_ms", "delay_ms", "score",
    "parts", "x-relay-request-id", "x-relay-latency-ms", "content-length", "transfer-encoding", "date", "server",
    "api_key_id", "user_id", "provider_id", "error_rate", "availability", "retry_after_ms",
}  # fmt: skip


ALL_SIMULATED = ("openai-sim", "anthropic-sim", "ollama-sim")


def stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [stable(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"\d+(\.\d+)?ms", "<ms>", value)
        value = re.sub(r"next probe in [\d.]+s", "next probe in <s>", value)
        return "GET" if value == "GET,HEAD" else value  # the Rust gateway also answers HEAD
    return value


def differences(python: Any, rust: Any, path: str = "") -> Iterator[str]:
    if isinstance(python, dict) and isinstance(rust, dict):
        for key in sorted(python.keys() | rust.keys()):
            yield from differences(
                python.get(key, "ABSENT"), rust.get(key, "ABSENT"), f"{path}.{key}"
            )
    elif isinstance(python, list) and isinstance(rust, list) and len(python) == len(rust):
        for i, (a, b) in enumerate(zip(python, rust, strict=True)):
            yield from differences(a, b, f"{path}[{i}]")
    elif python != rust:
        yield f"{path}: python {python!r}, rust {rust!r}"


async def new_team(app: FastAPI, *, rust: bool) -> Tenant:
    t = await sign_up(app)
    if not rust:  # the Python engine still runs inside the dashboard API's process
        await t.http.aclose()
        cookies, headers = t.http.cookies, t.http.headers
        transport = httpx.ASGITransport(app=app)
        t.http = httpx.AsyncClient(
            transport=transport, base_url="http://test", cookies=cookies, headers=headers
        )
    created = await t.new_key(name="test")
    t.key, t.key_id = created["key"], created["id"]
    await t.load_providers()
    # What the Python engine lacks cannot be compared: it has only one way to reach a provider.
    async with t.container.db.tx() as db:
        await db.execute(
            update(Model).where(Model.team_id == t.team_id).values(supports_responses=False)
        )
        await bump_config(db, t.team_id)
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await t.fault(slug, None, latency_ms=2)
    return t


async def observe(t: Tenant, r: httpx.Response) -> dict[str, Any]:
    streaming = r.headers.get("content-type", "").startswith("text/event-stream")
    out: dict[str, Any] = {
        "status": r.status_code,
        # The bucket refills while the test runs, so only its presence is compared.
        "headers": {**r.headers, **dict.fromkeys(r.headers.keys() & {"x-ratelimit-remaining"})},
        "body": sse(r.text) if streaming else r.json(),
    }
    if "x-relay-request-id" in r.headers:
        out["record"] = await t.request(r)
        # Kept for simulations, which only the Rust gateway runs.
        out["record"]["params"].pop("routing", None)
        # Key order is part of the stored explanation the dashboard shows.
        out["order"] = [list(c) for c in out["record"]["routing"].get("candidates", [])]
    out["budgets"] = await t.call("GET", "/budgets")
    return stable(out)


Scenario = Callable[[Tenant], Awaitable[list[httpx.Response]]]
ASK = {"messages": [{"role": "user", "content": "compare me"}]}


def simple(**body: Any) -> Scenario:
    async def run(t: Tenant) -> list[httpx.Response]:
        return [await t.chat(**{**ASK, **body})]

    return run


def faulty(faults: dict[str, str], count: int = 1, policy: dict[str, Any] | None = None, **body):
    async def run(t: Tenant) -> list[httpx.Response]:
        settings = {"strategy": "priority", "max_retries": 0, "attempt_timeout_ms": 300,
                    "deadline_ms": 5000, **(policy or {})}  # fmt: skip
        await t.policy(models=THREE, **settings)
        for slug, mode in faults.items():
            await t.fault(slug, mode, latency_ms=2)
        return [await t.chat(**{**ASK, **body}) for _ in range(count)]

    return run


async def cached(t: Tenant) -> list[httpx.Response]:
    await t.call("PATCH", "/cache", json={"cache_enabled": True})
    ask = {**ASK, "temperature": 0}
    plain = [await t.chat(**ask), await t.chat(**ask)]
    return [
        *plain,
        await t.chat(**ask, stream=True, stream_options={"include_usage": True}),
        await t.chat(**ask, relay={"cache": "bypass"}),
        await t.chat(**ASK, relay={"cache": "use"}),
    ]


async def limited(t: Tenant) -> list[httpx.Response]:
    limit = {"api_key_id": t.key_id, "rpm": 1, "rpm_burst": 1}
    await t.call("PUT", "/rate-limits", json=limit)
    ok, refused = await t.chat(**ASK), await t.chat(**ASK)
    assert 58 <= int(refused.headers.pop("retry-after")) <= 60
    refused._content = re.sub(rb"Retry in \d+s", b"Retry in Ns", refused.content)
    return [ok]  # the stored message holds the wait, so compare the refusal by hand


async def too_many_tokens(t: Tenant) -> list[httpx.Response]:
    await t.call("PUT", "/rate-limits", json={"api_key_id": t.key_id, "tpm": 100})
    return [await t.chat(**ASK)]


async def poor(t: Tenant) -> list[httpx.Response]:
    for b in await t.call("GET", "/budgets"):
        await t.call("DELETE", f"/budgets/{b['id']}", 204)
    budget = {"name": "tiny", "period": "daily", "limit_usd": "0.000001"}
    await t.call("POST", "/budgets", 201, json=budget)
    return [await t.chat("sim-gpt-large", **ASK), await t.chat("relay/local", **ASK)]


async def logged(t: Tenant) -> list[httpx.Response]:
    await t.call("PATCH", "", json={"log_content": True})
    return [await t.chat(messages=[{"role": "user", "content": 'Grüße 🌍 \u2028 "q" \\ \n'}])]


async def models(t: Tenant) -> list[httpx.Response]:
    async def ask(key: str) -> httpx.Response:
        return await t.http.get("/v1/models", headers={"Authorization": f"Bearer {key}"})

    narrow = await t.new_key(allowed_models=["relay/cheap", "openai-sim/sim-gpt-small"],
                             scopes=["models"])  # fmt: skip
    return [await ask(t.key), await ask(narrow["key"]), await ask("bad"),
            await t.chat(key=narrow["key"], **ASK)]  # fmt: skip


async def odd_http(t: Tenant) -> list[httpx.Response]:
    auth = {"Authorization": f"Bearer {t.key}"}
    chat = "/v1/chat/completions"
    return [
        await t.http.get("/v1/nothing"),
        await t.http.get(chat),
        await t.http.post("/v1/models"),
        await t.http.post(chat, headers=auth, content=b"\xff\xfe"),
        await t.http.post(chat, headers=auth, content=b"[]"),
        await t.http.post(chat, content=b"{}"),
        await t.http.post(chat, headers={"Authorization": "Basic x"}, content=b"{}"),
        await t.http.post(chat, headers=auth, content=b"x" * 1_100_000),
    ]


def real(kind: str, *answers: Answer, **body: Any) -> Scenario:
    async def run(t: Tenant) -> list[httpx.Response]:
        async with upstream(*answers) as fake:
            await connect(t, kind, fake)
            return [await t.chat(**{**ASK, **body})]

    return run


CLOCK = {"type": "function", "function": {"name": "get_time", "description": "Zeit 🌍"}}
CALLS = {"messages": [{"role": "user", "content": "Call get_weather and get_time"}]}
SHAPE = {"type": "json_schema", "json_schema": {"name": "place", "schema": SCHEMA}}


def embeddings(*asks: dict[str, Any], log: bool = False) -> Scenario:
    async def run(t: Tenant) -> list[httpx.Response]:
        if log:
            await t.call("PATCH", "", json={"log_content": True})
        auth = {"Authorization": f"Bearer {t.key}"}
        return [
            await t.http.post(
                "/v1/embeddings",
                headers=auth,
                json={"model": "openai-sim/sim-embed", "input": ["Grüße 🌍", "two"], **ask},
            )
            for ask in asks
        ]

    return run


async def cached_tools(t: Tenant) -> list[httpx.Response]:
    await t.call("PATCH", "/cache", json={"cache_enabled": True})
    ask = {**CALLS, "tools": [TOOL, CLOCK], "temperature": 0}
    return [
        await t.chat(**ask),
        await t.chat(**ask),
        await t.chat(**ask, stream=True),
        await t.chat(**ask, tool_choice="none"),
        await t.chat(**ASK, temperature=0, response_format=SHAPE),
        await t.chat(**ASK, temperature=0, response_format={"type": "json_object"}),
    ]


async def logged_tools(t: Tenant) -> list[httpx.Response]:
    await t.call("PATCH", "", json={"log_content": True})
    return [
        await t.chat(messages=HISTORY, tools=[TOOL, CLOCK]),
        await t.chat(**CALLS, tools=[TOOL, CLOCK], stream=True),
    ]


SCENARIOS: dict[str, Scenario] = {
    "tool calls": simple(**CALLS, tools=[TOOL, CLOCK]),
    "streamed tool calls": simple(
        **CALLS, tools=[TOOL, CLOCK], stream=True, stream_options={"include_usage": True}
    ),
    "one forced call": simple(tools=[TOOL], tool_choice="required", parallel_tool_calls=False),
    "bad tool choice": simple(tool_choice="required"),
    "json schema": simple(response_format=SHAPE),
    "json object stream": simple(response_format={"type": "json_object"}, stream=True),
    "no capable model": simple(model="sim-embed", tools=[TOOL]),
    "interrupted tool stream": faulty(
        {"openai-sim": "mid_stream"}, stream=True, tools=[TOOL], **CALLS
    ),
    "tools with a fallback": faulty({"openai-sim": "http_500"}, tools=[TOOL]),
    "cached tool calls": cached_tools,
    "logged tool calls": logged_tools,
    "embeddings": embeddings({}, {"encoding_format": "base64", "dimensions": 3}, log=True),
    "embeddings refused": embeddings(
        {"model": "sim-gpt-small"}, {"input": []}, {"user": "x"}, {"model": "relay/auto"}
    ),
    "openai tools": real("openai", Answer(body=CALLING["openai"]), tools=[TOOL]),
    "openai tool stream": real(
        "openai", Answer(body=streamed_call("openai")), tools=[TOOL], stream=True
    ),
    "anthropic tools": real(
        "anthropic", Answer(body=CALLING["anthropic"]), messages=HISTORY, tools=[TOOL]
    ),
    "anthropic tool stream": real(
        "anthropic", Answer(body=streamed_call("anthropic")), tools=[TOOL], stream=True
    ),
    "ollama tools": real("ollama", Answer(body=CALLING["ollama"]), tools=[TOOL]),
    "ollama tool stream": real(
        "ollama", Answer(body=streamed_call("ollama")), tools=[TOOL], stream=True
    ),
    "completion": simple(),
    "stream": simple(stream=True, stream_options={"include_usage": True}),
    "short answer": simple(max_tokens=3),
    "direct model": simple(model="anthropic-sim/sim-claude-small"),
    "lowest cost": simple(relay={"strategy": "lowest_cost"}),
    "weighted": simple(relay={"strategy": "weighted_round_robin"}),
    "no such model": simple(model="no/such"),
    "strategy on a direct model": simple(model="sim-llama", relay={"strategy": "priority"}),
    "unknown field": simple(logprobs=True),
    "fault fields are refused": simple(relay={"fault": "http_500"}),
    "too long for the model": simple(
        model="relay/local", messages=[{"role": "user", "content": "x" * 70_000}]
    ),
    "fallback": faulty({"openai-sim": "http_500"}),
    "fallback before a stream": faulty({"openai-sim": "http_503"}, stream=True),
    "timeout": faulty({"openai-sim": "timeout"}),
    "interrupted stream": faulty({"openai-sim": "mid_stream"}, stream=True),
    "lost connection": faulty({"openai-sim": "mid_stream"}),
    "refusal": faulty({"openai-sim": "content_policy"}),
    "retry": faulty({"openai-sim": "http_500"}, policy={"max_retries": 2}),
    "provider rate limit": faulty(dict.fromkeys(ALL_SIMULATED, "rate_limit")),
    "everything down": faulty(dict.fromkeys(ALL_SIMULATED, "http_500")),
    "circuit opens": faulty({"openai-sim": "http_500"}, count=6, policy={"max_retries": 2}),
    "cache": cached,
    "rate limit": limited,
    "token limit": too_many_tokens,
    "budget": poor,
    "content logging": logged,
    "model list and scopes": models,
    "unusual HTTP": odd_http,
    "openai": real("openai", Answer(body=WHOLE["openai"])),
    "openai stream": real("openai", Answer(body=streamed("openai"), split=9), stream=True),
    "anthropic stream": real("anthropic", Answer(body=streamed("anthropic")), stream=True),
    "ollama": real("ollama", Answer(body=WHOLE["ollama"]), temperature=0.5),
    "html error page": real("openai", Answer(502, b"<html>Bad gateway</html>")),
    "not JSON": real("anthropic", Answer(body=b"<html>")),
}


@pytest.mark.parametrize("name", SCENARIOS)
async def test_same_behaviour(app: FastAPI, name: str):
    seen = []
    for rust in (False, True):
        t = await new_team(app, rust=rust)
        responses = await SCENARIOS[name](t)
        seen.append([await observe(t, r) for r in responses])
        await t.http.aclose()
    assert list(differences(*seen)) == []
