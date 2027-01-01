"""Provider adapters over real sockets, whichever engine is under test.

The upstreams are local fixtures that speak each vendor's documented wire format. They show
that the gateway handles that format, not that a vendor's live service behaves this way.
"""

import asyncio
import contextlib
import json
from typing import Any

import httpx
import pytest

from tests.conftest import Tenant, eventually, only_rust
from tests.contract.upstream import Answer, Upstream, ndjson, sse, upstream
from tests.integration.test_gateway import sse as parse
from tests.integration.test_responses import data_url, png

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
             "max_output_tokens": 4096, "price": price, "supports_tools": True,
             "supports_tool_choice": True, "supports_json_mode": True,
             "supports_json_schema": True}  # fmt: skip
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


async def test_openai_cache_writes_cost_more(tenant: Tenant):
    """OpenAI caches prompts of 1,024 tokens and more unasked, and bills the writing at 125%."""
    details = {"cached_tokens": 1000, "cache_write_tokens": 2000}
    usage = {"prompt_tokens": 4000, "completion_tokens": 100, "prompt_tokens_details": details}
    answer = Answer(body={**WHOLE["openai"], "usage": usage})
    async with upstream(answer) as fake:
        await connect(tenant, "openai", fake)
        long = await tenant.chat(messages=[{"role": "user", "content": "x" * 9000}], max_tokens=100)
        short = await tenant.chat(messages=[{"role": "user", "content": "x" * 900}], max_tokens=100)
    (entry,) = (await tenant.request(long))["ledger"]
    # 2,000 tokens at $3 (no cached price is set), 2,000 at $3.75, 100 at $9.
    assert entry["cost_micro"] == 6000 + 7500 + 900
    # Reserved as if everything were written: 4,500 for the text and 16 around it.
    assert entry["estimated_micro"] == 4516 * 3.75 + 900
    (entry,) = (await tenant.request(short))["ledger"]
    assert entry["estimated_micro"] == 466 * 3 + 900  # too short to be cached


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


@only_rust
@pytest.mark.parametrize("answered", [True, False])
async def test_cancelled_reasoning_is_charged(tenant: Tenant, gateway: str, answered: bool):
    """Ollama can reason although told not to. None of it is passed on, and it was still made."""
    said = [{"role": "assistant", "content": "", "thinking": "x" * 600}]
    if answered:
        said.append({"role": "assistant", "content": "Well."})
    body = "".join(json.dumps({"message": m, "done": False}) + "\n" for m in said).encode()
    async with upstream(Answer(body=body, then="hang")) as fake:
        await connect(tenant, "ollama", fake, attempt_timeout_ms=3000)
        payload = {"model": "relay/auto", "stream": True, "max_tokens": 400,
                   "messages": [{"role": "user", "content": "x"}]}  # fmt: skip
        url, auth = f"{gateway}/v1/chat/completions", {"Authorization": f"Bearer {tenant.key}"}
        with contextlib.suppress(httpx.ReadTimeout):
            async with (
                httpx.AsyncClient(timeout=1) as http,
                http.stream("POST", url, json=payload, headers=auth) as r,
            ):
                async for line in r.aiter_lines():
                    if "Well" in line:
                        break
        await asyncio.wait_for(fake.hung_up.wait(), 2)

    async def last() -> dict[str, Any]:
        items = (await tenant.call("GET", "/requests"))["items"]  # only those that have ended
        return await tenant.call("GET", f"/requests/{items[0]['id']}") if items else None

    done = await eventually(last, lambda d: d is not None)
    # With nothing answered, all that was held for the attempt is charged.
    expected = ("cancelled", "estimated" if answered else "unknown")
    assert (done["status"], done["cost_status"]) == expected
    if answered:
        assert done["ledger"][0]["output_tokens"] == 303  # two bytes to a token
    assert "xxx" not in json.dumps(done)


SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
FUNCTION = {"name": "get_weather", "description": "Weather", "parameters": SCHEMA}
TOOL = {"type": "function", "function": FUNCTION}
ARGUMENTS = {"city": "Pune"}
HISTORY = [
    {"role": "user", "content": "Weather?"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function",
         "function": {"name": "get_weather", "arguments": '{"city":"Delhi"}'}}]},
    {"role": "tool", "tool_call_id": "call_1", "content": "31C"},
]  # fmt: skip

CALLING: dict[str, Any] = {
    "openai": {
        "choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "call_9", "type": "function",
             "function": {"name": "get_weather", "arguments": '{"city":"Pune"}'}}]}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 5},
    },
    "anthropic": {
        "content": [{"type": "tool_use", "id": "call_9", "name": "get_weather",
                     "input": ARGUMENTS}],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 9, "output_tokens": 5},
    },
    "ollama": {
        "message": {"content": "", "tool_calls": [
            {"id": "call_9", "function": {"name": "get_weather", "arguments": ARGUMENTS}}]},
        "done": True, "done_reason": "stop", "prompt_eval_count": 9, "eval_count": 5,
    },
}  # fmt: skip


def streamed_call(kind: str) -> bytes:
    pieces = ['{"city":', '"Pune"}']
    if kind == "openai":
        first = {"index": 0, "id": "call_9", "type": "function",
                 "function": {"name": "get_weather", "arguments": ""}}  # fmt: skip
        calls = [first, *({"index": 0, "function": {"arguments": p}} for p in pieces)]
        events: list[Any] = [{"choices": [{"delta": {"tool_calls": [c]}}]} for c in calls]
        events.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
        events.append({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 5}})
        return sse(*events, "[DONE]")
    if kind == "anthropic":
        block = {"type": "tool_use", "id": "call_9", "name": "get_weather", "input": {}}
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
            {"type": "content_block_start", "index": 1, "content_block": block},
        ]
        events += [
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta", "partial_json": p}}
            for p in pieces
        ]  # fmt: skip
        events.append({"type": "content_block_stop", "index": 1})
        delta = {"stop_reason": "tool_use"}
        events.append({"type": "message_delta", "delta": delta, "usage": {"output_tokens": 5}})
        return sse(*events, {"type": "message_stop"})
    return ndjson(
        {"message": CALLING["ollama"]["message"], "done": False},
        {"message": {"content": ""}, "done": True, "done_reason": "stop",
         "prompt_eval_count": 9, "eval_count": 5},
    )  # fmt: skip


@KINDS
async def test_tool_calling(tenant: Tenant, kind: str):
    async with upstream(Answer(body=CALLING[kind])) as fake:
        await connect(tenant, kind, fake)
        choice = "required" if kind != "ollama" else "auto"
        r = await tenant.chat(messages=HISTORY, tools=[TOOL], tool_choice=choice, max_tokens=64)
        assert r.status_code == 200, r.text
    answer = r.json()["choices"][0]
    assert answer["finish_reason"] == "tool_calls" and answer["message"]["content"] is None
    (call,) = answer["message"]["tool_calls"]
    assert (call["id"], call["function"]["name"]) == ("call_9", "get_weather")
    assert json.loads(call["function"]["arguments"]) == ARGUMENTS
    sent = fake.requests[0]["body"]
    if kind == "openai":
        assert sent["tools"] == [TOOL] and sent["tool_choice"] == "required"
        assert sent["reasoning_effort"] == "none"
        assert sent["messages"] == HISTORY
    elif kind == "anthropic":
        assert sent["tools"] == [
            {"name": "get_weather", "description": "Weather", "input_schema": SCHEMA}
        ]
        assert sent["tool_choice"] == {"type": "any"}
        use = {"type": "tool_use", "id": "call_1", "name": "get_weather",
               "input": {"city": "Delhi"}}  # fmt: skip
        result = {"type": "tool_result", "tool_use_id": "call_1", "content": "31C"}
        assert sent["messages"][1:] == [
            {"role": "assistant", "content": [use]},
            {"role": "user", "content": [result]},
        ]
    else:
        assert sent["tools"] == [TOOL] and "tool_choice" not in sent
        function = {"name": "get_weather", "arguments": {"city": "Delhi"}}
        assert sent["messages"][1]["tool_calls"] == [{"function": function}]
        assert sent["messages"][2] == {"role": "tool", "content": "31C", "tool_name": "get_weather"}


@pytest.mark.parametrize("stream", [False, True])
async def test_a_schema_failure_is_not_a_finished_answer(tenant: Tenant, stream: bool):
    cut = '{"city":'
    if stream:
        events: list[Any] = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 9}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": cut}},
            {"type": "message_delta", "delta": {"stop_reason": "schema_enforcement_failed"},
             "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]  # fmt: skip
        answer = Answer(body=sse(*events))
    else:
        answer = Answer(body={"content": [{"type": "text", "text": cut}],
                              "stop_reason": "schema_enforcement_failed",
                              "usage": {"input_tokens": 9, "output_tokens": 5}})  # fmt: skip
    wanted = {"type": "json_schema", "json_schema": {"name": "place", "schema": SCHEMA}}
    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    async with upstream(answer) as fake:
        await connect(tenant, "anthropic", fake)
        for _ in range(2):  # resending can succeed, so the broken answer is not cached
            r = await tenant.chat(response_format=wanted, stream=stream, temperature=0)
            assert r.status_code == 200, r.text
            if stream:
                choices = [c for e in parse(r.text)[:-1] for c in e["choices"]]
                assert choices[-1]["finish_reason"] == "length"
            else:
                assert r.json()["choices"][0]["finish_reason"] == "length"
    assert len(fake.requests) == 2


@KINDS
async def test_streamed_tool_call(tenant: Tenant, kind: str):
    async with upstream(Answer(body=streamed_call(kind), split=7)) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat(stream=True, tools=[TOOL])
    events = parse(r.text)
    assert events[-1] == "[DONE]", r.text
    choices = [c for e in events[:-1] for c in e["choices"]]
    pieces = [p for c in choices for p in c["delta"].get("tool_calls", [])]
    assert (pieces[0]["id"], pieces[0]["function"]["name"]) == ("call_9", "get_weather")
    assert {p["index"] for p in pieces} == {0}
    assert json.loads("".join(p["function"]["arguments"] for p in pieces)) == ARGUMENTS
    assert choices[-1]["finish_reason"] == "tool_calls"
    detail = await tenant.request(r)
    assert (detail["status"], detail["cost_status"]) == ("success", "metered")


@pytest.mark.parametrize(
    ("kind", "wanted"),
    [
        ("openai", "json_object"),
        ("openai", "json_schema"),
        ("anthropic", "json_schema"),
        ("ollama", "json_object"),
        ("ollama", "json_schema"),
    ],
)
async def test_response_format(tenant: Tenant, kind: str, wanted: str):
    form: dict[str, Any] = {"type": wanted}
    if wanted == "json_schema":
        form["json_schema"] = {"name": "city", "schema": SCHEMA, "strict": True}
    async with upstream(Answer(body=WHOLE[kind])) as fake:
        await connect(tenant, kind, fake)
        r = await tenant.chat(response_format=form)
        assert r.status_code == 200, r.text
    sent = fake.requests[0]["body"]
    if kind == "openai":
        assert sent["response_format"] == form
    elif kind == "anthropic":
        assert sent["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    else:
        assert sent["format"] == ("json" if wanted == "json_object" else SCHEMA)


VECTORS = [[0.5, -0.25], [1.0, 0.0]]
EMBEDDED: dict[str, Any] = {
    # Out of order on purpose: the index says which input each vector answers.
    "openai": {
        "data": [{"index": i, "embedding": VECTORS[i]} for i in (1, 0)],
        "usage": {"prompt_tokens": 8, "total_tokens": 8},
    },
    "ollama": {"embeddings": VECTORS, "prompt_eval_count": 8},
}


@pytest.mark.parametrize("kind", ["openai", "ollama"])
async def test_embeddings(tenant: Tenant, kind: str):
    async with upstream(Answer(body=EMBEDDED[kind])) as fake:
        await connect(tenant, kind, fake)
        provider = f"/providers/{tenant.providers[kind]['id']}"
        price = {"input_usd_per_mtok": "0" if kind == "ollama" else "3", "output_usd_per_mtok": "0"}
        model = {"upstream_id": "fixture-embed", "display_name": "Fixture embed",
                 "kind": "embedding", "context_window": 8000, "max_output_tokens": 1,
                 "price": price}  # fmt: skip
        await tenant.call("POST", f"{provider}/models", 201, json=model)
        r = await tenant.http.post(
            "/v1/embeddings",
            headers={"Authorization": f"Bearer {tenant.key}"},
            json={"model": f"{kind}/fixture-embed", "input": ["a", "b"], "dimensions": 2},
        )
        assert r.status_code == 200, r.text
    assert [d["embedding"] for d in r.json()["data"]] == VECTORS
    assert r.json()["usage"] == {"prompt_tokens": 8, "total_tokens": 8}
    sent = fake.requests[0]
    expected = {"model": "fixture-embed", "input": ["a", "b"], "dimensions": 2}
    if kind == "openai":
        assert sent["path"] == "/v1/embeddings"
        expected["encoding_format"] = "float"
    else:
        assert sent["path"] == "/api/embed"
    assert sent["body"] == expected
    detail = await tenant.request(r)
    assert detail["ledger"][0]["cost_micro"] == (0 if kind == "ollama" else 24)


async def test_cancelled_tool_stream_is_charged(tenant: Tenant, gateway: str):
    begun = streamed_call("openai").split(b"\n\n")[:2]  # the call and part of its arguments
    async with upstream(Answer(body=b"\n\n".join(begun) + b"\n\n", then="hang")) as fake:
        await connect(tenant, "openai", fake)
        payload = {"model": "relay/auto", "stream": True, "max_tokens": 50, "tools": [TOOL],
                   "messages": [{"role": "user", "content": "x"}]}  # fmt: skip
        async with (
            httpx.AsyncClient() as http,
            http.stream("POST", f"{gateway}/v1/chat/completions", json=payload,
                        headers={"Authorization": f"Bearer {tenant.key}"}) as r,
        ):  # fmt: skip
            request_id = r.headers["x-relay-request-id"]
            async for line in r.aiter_lines():
                if "city" in line:
                    break
        await asyncio.wait_for(fake.hung_up.wait(), 0.8)

    async def detail() -> dict[str, Any]:
        return await tenant.call("GET", f"/requests/{request_id}")

    done = await eventually(detail, lambda d: d["status"] != "in_progress")
    assert (done["status"], done["cost_status"]) == ("cancelled", "estimated")
    assert done["ledger"][0]["output_tokens"] > 0


@only_rust
@pytest.mark.parametrize("split", [1, 5, 4096])
@pytest.mark.parametrize("image", [False, True])
async def test_text_between_tool_calls_keeps_its_place(tenant: Tenant, split: int, image: bool):
    """Text takes a shorter way to the client than everything else. Nothing may overtake."""
    said = ["Hé", "", 'llo "🌍"\n', "\\ </s>", "👩‍👩‍👧"]
    deltas: list[dict[str, Any]] = [{"role": "assistant", "content": ""}]
    deltas += [{"content": x} for x in said[:3]]
    for n in (0, 1):
        call = {"name": "get_weather", "arguments": ""}
        deltas.append({"tool_calls": [{"index": n, "id": f"call_{n}", "type": "function",
                                       "function": call}]})  # fmt: skip
        deltas.append({"content": said[3 + n]})
        deltas.append({"tool_calls": [{"index": n, "function": {"arguments": f'{{"n":{n}}}'}}]})
    found: list[dict[str, Any]] = [{"choices": [{"delta": d}]} for d in deltas]
    found.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
    found.append({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 5}})
    async with upstream(Answer(body=sse(*found, "[DONE]"), split=split)) as fake:
        await connect(tenant, "openai", fake)
        extra: dict[str, Any] = {}
        if image:
            provider = tenant.providers["openai"]
            model = next(m for m in provider["models"] if m["upstream_id"] == "fixture-1")
            rule = {"method": "patches", "size": 32, "max": 100, "details": ["low", "high"]}
            await tenant.call("PATCH", f"/providers/{provider['id']}/models/{model['id']}",
                              json={"supports_vision": True, "image_rule": rule})  # fmt: skip
            part = {"type": "image_url", "image_url": {"url": data_url(png())}}
            extra["messages"] = [{"role": "user", "content": [{"type": "text", "text": "?"}, part]}]
        r = await tenant.chat(stream=True, tools=[TOOL], stream_options={"include_usage": True},
                              **extra)  # fmt: skip
    events = parse(r.text)
    assert events[-1] == "[DONE]", r.text
    choices = [c for e in events[:-1] for c in e["choices"]]
    order: list[Any] = []
    for delta in (c["delta"] for c in choices):
        if delta.get("content"):
            order.append(delta["content"])
        for piece in delta.get("tool_calls", []):
            order.append((piece["index"], piece["function"]["arguments"]))
    assert order == [said[0], said[2], (0, ""), said[3], (0, '{"n":0}'),
                     (1, ""), said[4], (1, '{"n":1}')]  # fmt: skip
    assert choices[-1]["finish_reason"] == "tool_calls"
    assert next(e for e in events[:-1] if e.get("usage"))["usage"]["completion_tokens"] == 5
