"""Provider adapters over real sockets, whichever engine is under test.

The upstreams are local fixtures that speak each vendor's documented wire format. They show
that the gateway handles that format, not that a vendor's live service behaves this way.
"""

import asyncio
import json
from typing import Any

import httpx
import pytest

from tests.conftest import Tenant, eventually
from tests.contract.upstream import Answer, Upstream, ndjson, sse, upstream
from tests.integration.test_gateway import sse as parse

pytestmark = pytest.mark.integration

KEY = "sk-disposable-fixture-0001"
KINDS = pytest.mark.parametrize("kind", ["openai", "anthropic", "ollama"])
TEXT = "Héllo 🌍 wörld"

WHOLE: dict[str, Any] = {
    "openai": {
        "choices": [{"message": {"content": TEXT, "refusal": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 5},
    },
    "anthropic": {
        "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": TEXT}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 6, "cache_read_input_tokens": 3, "output_tokens": 5},
    },
    "ollama": {
        "message": {"content": TEXT}, "done": True, "done_reason": "stop",
        "prompt_eval_count": 9, "eval_count": 5,
    },
}  # fmt: skip


def streamed(kind: str, *, usage: bool = True, finish: bool = True) -> bytes:
    parts = [TEXT[:3], TEXT[3:8], TEXT[8:]]
    if kind == "openai":
        events: list[Any] = [{"choices": [{"delta": {"role": "assistant", "content": ""}}]}]
        events += [{"choices": [{"delta": {"content": p}}]} for p in parts]
        if finish:
            events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        if usage:
            counts = {"prompt_tokens": 9, "completion_tokens": 5}
            events.append({"choices": [], "usage": counts})
        return sse(*events, *(["[DONE]"] if finish else []))
    if kind == "anthropic":
        start = {"usage": {"input_tokens": 9, "output_tokens": 1}} if usage else {}
        events = [{"type": "message_start", "message": start}, {"type": "ping"}]
        events += [
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": p}}
            for p in parts
        ]
        if finish:
            counts = {"usage": {"output_tokens": 5}} if usage else {}
            events.append({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, **counts})
            events.append({"type": "message_stop"})
        return sse(*events)
    events = [{"message": {"content": p}, "done": False} for p in parts]
    if finish:
        counts = {"prompt_eval_count": 9, "eval_count": 5} if usage else {}
        events.append({"message": {"content": ""}, "done": True, "done_reason": "stop", **counts})
    return ndjson(*events)


async def connect(t: Tenant, kind: str, fake: Upstream, **policy: Any) -> str:
    """Points the team's real provider at the fixture, with a simulated one to fall back to."""
    provider = t.providers[kind]
    path = f"/providers/{provider['id']}"
    await t.call("PATCH", path, json={"base_url": fake.url})
    if kind != "ollama":
        await t.call("PUT", f"{path}/credential", json={"api_key": KEY})
    await t.call("PATCH", path, json={"enabled": True})
    price = {"input_usd_per_mtok": "0" if kind == "ollama" else "3", "output_usd_per_mtok": "9"}
    model = {"upstream_id": "fixture-1", "display_name": "Fixture", "context_window": 100_000,
             "max_output_tokens": 4096, "price": price}  # fmt: skip
    if all(m["upstream_id"] != "fixture-1" for m in provider["models"]):
        await t.call("POST", f"{path}/models", 201, json=model)
        await t.load_providers()
    settings = {"strategy": "priority", "max_retries": 1, "attempt_timeout_ms": 700,
                "deadline_ms": 5000, **policy}  # fmt: skip
    await t.policy(models=["fixture-1", "sim-claude-small"], **settings)
    return "fixture-1"


def text_of(events: list[Any]) -> str:
    chunks = [e for e in events if e != "[DONE]" and e.get("choices")]
    return "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)


@KINDS
async def test_completion(tenant: Tenant, kind: str):
    async with upstream(Answer(body=WHOLE[kind], split=11)) as fake:
        model = await connect(tenant, kind, fake)
        messages = [{"role": "developer", "content": "Be brief"}, {"role": "user", "content": "Hi"}]
        r = await tenant.chat(messages=messages, stop=["END"], max_tokens=64)
        assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["message"]["content"] == TEXT
    assert body["usage"] == {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14}
    assert body["model"] == model and body["relay"]["simulated"] is False
    (sent,) = fake.requests
    system, user = {"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hi"}
    if kind == "openai":
        assert sent["path"] == "/v1/chat/completions"
        assert sent["headers"]["authorization"] == f"Bearer {KEY}"
        assert sent["body"] == {"model": model, "messages": [system, user],
                                "max_completion_tokens": 64, "stop": ["END"]}  # fmt: skip
    elif kind == "anthropic":
        assert sent["path"] == "/v1/messages"
        assert sent["headers"]["x-api-key"] == KEY
        assert sent["headers"]["anthropic-version"] == "2026-10-21"
        assert sent["body"] == {"model": model, "max_tokens": 64, "messages": [user],
                                "system": "Be brief", "stop_sequences": ["END"]}  # fmt: skip
    else:
        assert sent["path"] == "/api/chat" and "authorization" not in sent["headers"]
        assert sent["body"] == {"model": model, "messages": [system, user], "think": False,
                                "options": {"num_predict": 64, "stop": ["END"]}, "stream": False}  # fmt: skip
    detail = await tenant.request(r)
    assert KEY not in json.dumps(detail)
    # 9 input tokens at $3 and 5 output tokens at $9 per million, rounded up.
    assert detail["ledger"][0]["cost_micro"] == (45 if kind == "ollama" else 72)


@KINDS
@pytest.mark.parametrize("size", [1, 7, 4096])
async def test_stream_in_fragments(tenant: Tenant, kind: str, size: int):
    """Events and multi-byte characters may be split anywhere by the network."""
    async with upstream(Answer(body=streamed(kind), split=size)) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat(stream=True, stream_options={"include_usage": True})
    events = parse(r.text)
    assert text_of(events) == TEXT and events[-1] == "[DONE]"
    assert events[-2]["usage"]["total_tokens"] == 14
    assert events[-3]["relay"]["cost_status"] == "metered"


@KINDS
async def test_stream_without_usage_is_estimated(tenant: Tenant, kind: str):
    async with upstream(Answer(body=streamed(kind, usage=False))) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat(stream=True)
    assert parse(r.text)[-2]["relay"]["cost_status"] == "estimated"


@KINDS
@pytest.mark.parametrize("then", ["end", "cut", "hang"])
async def test_stream_that_breaks_after_content(tenant: Tenant, kind: str, then: str):
    """However it breaks, the client gets an explicit error and no second provider."""
    async with upstream(Answer(body=streamed(kind, finish=False), then=then)) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat(stream=True)
        assert len(fake.requests) == 1
    events = parse(r.text)
    assert text_of(events[:-1]) == TEXT
    assert events[-1]["error"]["code"] == "stream_interrupted" and "[DONE]" not in events
    detail = await tenant.request(r)
    assert (detail["status"], detail["cost_status"]) == ("interrupted", "estimated")
    assert detail["ledger"][0]["output_tokens"] > 0


@KINDS
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("before", ["hang", "cut"])
async def test_ambiguous_failure_is_never_repeated(
    tenant: Tenant, kind: str, before: str, stream: bool
):
    async with upstream(Answer(before=before)) as fake:
        await connect(tenant, kind, fake, max_retries=3)
        r = await tenant.chat(stream=stream)
        assert len(fake.requests) == 1
    assert r.status_code == 200 and r.headers["x-relay-provider"] == "anthropic-sim"
    first = (await tenant.request(r))["attempts"][0]
    assert first["error_class"] == ("timeout" if before == "hang" else "connection")
    assert first["cost_status"] == "unknown"


@pytest.mark.parametrize(
    ("kind", "status", "error", "expected", "calls", "answer"),
    [
        ("openai", 401, {"code": "invalid_api_key"}, "invalid_credentials", 1, 200),
        ("openai", 429, {"code": "rate_limit_exceeded"}, "rate_limited", 2, 200),
        ("openai", 429, {"code": "insufficient_quota"}, "invalid_credentials", 1, 200),
        ("openai", 400, {"code": "context_length_exceeded"}, "invalid_request", 1, 400),
        ("openai", 400, {"code": "content_policy_violation"}, "content_policy", 1, 400),
        ("openai", 404, {"code": "model_not_found"}, "unsupported_capability", 1, 200),
        ("openai", 500, {}, "internal", 2, 200),
        ("openai", 503, {}, "unavailable", 2, 200),
        ("anthropic", 401, {"type": "authentication_error"}, "invalid_credentials", 1, 200),
        ("anthropic", 400, {"type": "invalid_request_error"}, "invalid_request", 1, 400),
        ("anthropic", 429, {"type": "rate_limit_error"}, "rate_limited", 2, 200),
        ("anthropic", 504, {"type": "timeout_error"}, "timeout", 1, 200),
        ("anthropic", 529, {"type": "overloaded_error"}, "unavailable", 2, 200),
        ("ollama", 404, "model 'x' not found", "unsupported_capability", 1, 200),
        ("ollama", 500, "crashed", "internal", 2, 200),
    ],
)
async def test_http_errors(tenant: Tenant, kind, status, error, expected, calls, answer):
    """What each vendor error means for retries, fallback and the client."""
    text = f"bad key {KEY}"
    body = {"error": error if kind == "ollama" else {"message": text, **error}}
    async with upstream(Answer(status, body)) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat()
        assert (len(fake.requests), r.status_code) == (calls, answer)
    detail = await tenant.request(r)
    assert detail["attempts"][0]["error_class"] == expected
    assert KEY not in json.dumps(detail) + r.text


async def test_retry_after_is_honoured_or_skipped(tenant: Tenant):
    limited = {"error": {"code": "rate_limit_exceeded", "message": "slow down"}}
    ok = Answer(body=WHOLE["openai"])
    async with upstream(Answer(429, limited, {"retry-after-ms": "150"}), ok) as fake:
        await connect(tenant, "openai", fake)
        detail = await tenant.request(await tenant.chat())
        assert [a["status"] for a in detail["attempts"]] == ["failed", "success"]
        assert detail["attempts"][1]["backoff_ms"] >= 150 and len(fake.requests) == 2
    async with upstream(Answer(429, limited, {"retry-after": "30"})) as fake:
        await connect(tenant, "openai", fake)
        r = await tenant.chat()
        assert len(fake.requests) == 1 and r.headers["x-relay-provider"] == "anthropic-sim"


async def test_redirects_are_not_followed(tenant: Tenant):
    """A credential must not travel to wherever a provider's answer points."""
    async with upstream(Answer(body=WHOLE["openai"])) as elsewhere:
        away = Answer(307, b"", {"location": f"{elsewhere.url}/v1/chat/completions"})
        async with upstream(away) as fake:
            await connect(tenant, "openai", fake)
            assert (await tenant.chat()).headers["x-relay-provider"] == "anthropic-sim"
        assert elsewhere.requests == []


@KINDS
async def test_client_disconnect_closes_the_upstream(tenant: Tenant, gateway: str, kind: str):
    async with upstream(Answer(body=streamed(kind, finish=False), then="hang")) as fake:
        await connect(tenant, kind, fake)
        payload = {"model": "relay/auto", "stream": True, "max_tokens": 50,
                   "messages": [{"role": "user", "content": "x"}]}  # fmt: skip
        async with (
            httpx.AsyncClient() as http,
            http.stream("POST", f"{gateway}/v1/chat/completions", json=payload,
                        headers={"Authorization": f"Bearer {tenant.key}"}) as r,
        ):  # fmt: skip
            request_id = r.headers["x-relay-request-id"]
            async for line in r.aiter_lines():
                if '"lo ' in line:  # the second piece of TEXT
                    break
        await asyncio.wait_for(fake.hung_up.wait(), 0.8)  # well before the idle timeout

    async def detail() -> dict[str, Any]:
        return await tenant.call("GET", f"/requests/{request_id}")

    done = await eventually(detail, lambda d: d["status"] != "in_progress")
    assert (done["status"], done["cost_status"]) == ("cancelled", "estimated")
