"""The request pipeline end to end, over real PostgreSQL and Redis."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI, BadRequestError
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, literal, select

from app.api.dashboard.analytics import Window
from app.models import UsageLedger
from tests.conftest import GatewayProcess, Tenant, only_python

pytestmark = pytest.mark.integration


def sse(text: str) -> list[dict | str]:
    lines = [x[6:] for x in text.splitlines() if x.startswith("data: ")]
    return [x if x == "[DONE]" else json.loads(x) for x in lines]


async def test_completion_shape_headers_and_record(tenant: Tenant):
    r = await tenant.chat()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["choices"][0]["finish_reason"] == "stop"
    usage = body["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert r.headers["x-relay-provider"] == body["relay"]["provider"]
    assert r.headers["x-relay-fallback-count"] == "0"
    assert r.headers["x-relay-cache"] == "off"
    assert int(r.headers["x-ratelimit-remaining"]) < int(r.headers["x-ratelimit-limit"])
    detail = await tenant.request(r)
    assert detail["status"] == "success" and detail["simulated"] is True
    assert detail["cost_micro"] == sum(e["cost_micro"] for e in detail["ledger"])
    stages = [e["stage"] for e in detail["timeline"]]
    for stage in ("received", "auth", "rate_limit", "routing", "attempt", "response", "settled"):
        assert stage in stages
    assert detail["routing"]["selected"] == f"{body['relay']['provider']}/{body['model']}"
    # Prompts and completions are not stored unless a team turns that on.
    assert detail["content_logged"] is False
    assert "Hello there" not in json.dumps(detail)


async def test_streaming_shape(tenant: Tenant):
    r = await tenant.chat(stream=True, stream_options={"include_usage": True})
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "x-relay-latency-ms" not in r.headers  # unknowable when headers are sent
    events = sse(r.text)
    assert events[-1] == "[DONE]"
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    usage = events[-2]
    assert usage["choices"] == [] and usage["usage"]["total_tokens"] > 0
    finish = events[-3]
    assert finish["choices"][0]["finish_reason"] == "stop"
    assert finish["relay"]["cost_status"] == "metered"
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events[:-3])
    assert "Hello there" in text
    assert (await tenant.request(r))["ttft_ms"] > 0


async def test_official_openai_sdk(tenant: Tenant, gateway: str):
    async with AsyncOpenAI(base_url=f"{gateway}/v1", api_key=tenant.key, max_retries=0) as client:
        messages = [{"role": "user", "content": "Hi"}]
        done = await client.chat.completions.create(model="relay/auto", messages=messages)
        assert done.choices[0].message.content
        assert done.usage.total_tokens > 0
        parts = []
        stream = await client.chat.completions.create(
            model="relay/cheap",
            messages=messages,
            stream=True,
            stream_options={"include_usage": True},
        )
        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta.content:
                parts.append(chunk.choices[0].delta.content)
        assert "".join(parts)
        models = [m.id async for m in client.models.list()]
        assert "relay/auto" in models and "openai-sim/sim-gpt-small" in models
        with pytest.raises(BadRequestError) as err:
            await client.chat.completions.create(model="relay/auto", messages=messages, seed=1)
        assert err.value.code == "unsupported_parameter"


async def test_official_openai_sdk_tools_formats_and_embeddings(tenant: Tenant, gateway: str):
    tool: Any = {"type": "function", "function": {"name": "get_weather"}}
    ask: Any = [{"role": "user", "content": "Call get_weather"}]
    async with AsyncOpenAI(base_url=f"{gateway}/v1", api_key=tenant.key, max_retries=0) as client:
        done = await client.chat.completions.create(model="relay/auto", messages=ask, tools=[tool])
        (call,) = done.choices[0].message.tool_calls or []
        assert call.type == "function" and call.function.name == "get_weather"
        result: Any = {"role": "tool", "tool_call_id": call.id, "content": "31C"}
        history = [*ask, done.choices[0].message.model_dump(exclude_none=True), result]
        final = await client.chat.completions.create(model="relay/auto", messages=history)
        assert "31C" in (final.choices[0].message.content or "")

        # The SDK's own accumulator must rebuild the call from the streamed pieces.
        async with client.chat.completions.stream(
            model="relay/auto", messages=ask, tools=[tool]
        ) as stream:
            async for _ in stream:
                pass
            streamed = await stream.get_final_completion()
        (rebuilt,) = streamed.choices[0].message.tool_calls or []
        assert rebuilt.function.arguments == call.function.arguments
        assert streamed.choices[0].finish_reason == "tool_calls"

        schema: Any = {"type": "object", "properties": {"city": {"type": "string"}}}
        form: Any = {"type": "json_schema", "json_schema": {"name": "a", "schema": schema}}
        shaped = await client.chat.completions.create(
            model="relay/auto", messages=ask, response_format=form
        )
        assert "city" in json.loads(shaped.choices[0].message.content or "")

        # The SDK asks for base64 by default and decodes it.
        vectors = await client.embeddings.create(model="openai-sim/sim-embed", input=["a", "b"])
        assert [len(d.embedding) for d in vectors.data] == [16, 16]
        assert vectors.usage.total_tokens > 0


@pytest.mark.parametrize(
    ("body", "code", "param"),
    [
        ({"logprobs": True}, "unsupported_parameter", "logprobs"),
        ({"top_p": 0.5}, "unsupported_parameter", "top_p"),
        ({"n": 2}, "invalid_request", "n"),
        ({"temperature": 3}, "invalid_request", "temperature"),
        ({"messages": []}, "invalid_request", "messages"),
        ({"max_tokens": 0}, "invalid_request", "max_tokens"),
        ({"max_tokens": 999_999}, "invalid_request", "max_tokens"),
        ({"stream_options": {"include_usage": True}}, "invalid_request", None),
    ],
)
async def test_validation_errors_are_explicit(tenant: Tenant, body, code, param):
    r = await tenant.chat(**body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == code
    assert r.json()["error"]["param"] == param


async def test_direct_model_and_unknown_model(tenant: Tenant):
    r = await tenant.chat("anthropic-sim/sim-claude-small")
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    assert (await tenant.request(r))["strategy"] == "direct"
    assert (await tenant.chat("sim-llama")).headers["x-relay-provider"] == "ollama-sim"
    r = await tenant.chat("no/such")
    assert r.status_code == 404 and r.json()["error"]["code"] == "model_not_found"


async def test_api_key_scope_model_allowlist_and_revocation(tenant: Tenant):
    limited = await tenant.new_key(allowed_models=["relay/cheap"], scopes=["chat"])
    assert (await tenant.chat("relay/cheap", key=limited["key"])).status_code == 200
    r = await tenant.chat("relay/auto", key=limited["key"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "model_not_allowed"
    r = await tenant.http.get("/v1/models", headers={"Authorization": f"Bearer {limited['key']}"})
    assert r.status_code == 403
    await tenant.call("DELETE", f"/keys/{limited['id']}", 204)
    assert (await tenant.chat("relay/cheap", key=limited["key"])).status_code == 401


async def test_key_rotation_grace(tenant: Tenant):
    old = await tenant.new_key(name="svc")
    new = await tenant.call("POST", f"/keys/{old['id']}/rotate", 201, json={"grace_minutes": 5})
    assert (await tenant.chat(key=old["key"])).status_code == 200
    assert (await tenant.chat(key=new["key"])).status_code == 200
    newer = await tenant.call("POST", f"/keys/{new['id']}/rotate", 201, json={})
    assert (await tenant.chat(key=new["key"])).status_code == 401
    assert (await tenant.chat(key=newer["key"])).status_code == 200


async def test_bad_keys_are_rejected(tenant: Tenant):
    for key in ("nope", "relay_sk_", tenant.key[:-1] + "x", "relay_sk_000000000000_abc"):
        r = await tenant.chat(key=key)
        assert r.status_code == 401, key


async def test_cache_hit_costs_nothing_and_is_tenant_scoped(tenant: Tenant, app):
    from tests.conftest import sign_up

    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    ask = {"messages": [{"role": "user", "content": "cache me"}], "temperature": 0}
    first, second = await tenant.chat(**ask), await tenant.chat(**ask)
    assert first.headers["x-relay-cache"] == "miss"
    assert second.headers["x-relay-cache"] == "hit"
    assert second.json()["choices"] == first.json()["choices"]
    assert second.json()["relay"]["cost_usd"] == "0.000000"
    detail = await tenant.request(second)
    assert (
        detail["ledger"] == []
        and detail["saved_micro"] == (await tenant.request(first))["cost_micro"]
    )
    streamed = await tenant.chat(**ask, stream=True)
    assert streamed.headers["x-relay-cache"] == "hit" and streamed.text.endswith("data: [DONE]\n\n")

    # Sampled requests are not cached by default; bypass always reaches a provider.
    assert (await tenant.chat(**{**ask, "temperature": 0.9})).headers["x-relay-cache"] == "off"
    bypass = await tenant.chat(**ask, relay={"cache": "bypass"})
    assert bypass.headers["x-relay-cache"] == "bypass"

    other = await sign_up(app)
    other.key = (await other.new_key())["key"]
    await other.call("PATCH", "/cache", json={"cache_enabled": True})
    assert (await other.chat(**ask)).headers["x-relay-cache"] == "miss"

    assert (await tenant.call("DELETE", "/cache"))["removed"] >= 1
    assert (await tenant.chat(**ask)).headers["x-relay-cache"] == "miss"


async def test_errors_are_not_cached(ordered: Tenant):
    await ordered.call("PATCH", "/cache", json={"cache_enabled": True})
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await ordered.fault(slug, "http_500")
    ask = {"messages": [{"role": "user", "content": "x"}], "temperature": 0}
    assert (await ordered.chat(**ask)).status_code == 502
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await ordered.heal(slug)
    r = await ordered.chat(**ask)
    assert r.status_code == 200 and r.headers["x-relay-cache"] == "miss"


async def test_content_logging_is_opt_in(tenant: Tenant):
    await tenant.call("PATCH", "", json={"log_content": True})
    detail = await tenant.request(await tenant.chat())
    assert detail["content"]["messages"][0]["content"] == "Hello there"


async def test_body_limit(tenant: Tenant):
    r = await tenant.chat(messages=[{"role": "user", "content": "x" * 1_100_000}])
    assert r.status_code == 413 and r.json()["error"]["code"] == "request_too_large"


async def test_context_window_filter_explains_itself(tenant: Tenant):
    r = await tenant.chat("relay/local", messages=[{"role": "user", "content": "x" * 70_000}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_compatible_model"
    assert r.json()["error"]["details"]["excluded"][0]["reason"] == "context_window"


async def test_the_last_moment_of_a_bucket_stays_in_it(container):
    end = datetime(2026, 1, 1, 12, 1, tzinfo=UTC)
    window = Window(end - timedelta(hours=1), end)
    async with container.db.sessions() as db:
        slot = await db.scalar(select(window.bin(literal(end - timedelta(milliseconds=400)))))
    assert slot == int(end.timestamp()) - 60


async def test_cost_analytics_match_the_ledger(tenant: Tenant, container):
    for model in ("relay/auto", "relay/quality", "relay/cheap"):
        assert (await tenant.chat(model)).status_code == 200
    async with container.db.sessions() as db:
        ledger = await db.scalar(
            select(func.sum(UsageLedger.cost_micro)).where(UsageLedger.team_id == tenant.team_id)
        )
    overview = await tenant.call("GET", "/analytics/overview?range=1h")
    series = await tenant.call("GET", "/analytics/timeseries?range=1h")
    parts = await tenant.call("GET", "/analytics/breakdown?range=1h")
    log = await tenant.call("GET", "/requests")
    assert ledger > 0
    assert overview["current"]["cost_micro"] == ledger
    assert sum(p["cost_micro"] for p in series) == ledger
    assert sum(p["cost_micro"] for p in parts["cost_by_model"]) == ledger
    assert sum(p["cost_micro"] for p in parts["cost_by_key"]) == ledger
    assert sum(i["cost_micro"] for i in log["items"]) == ledger
    assert overview["current"]["requests"] == sum(p["requests"] for p in series) == 3


async def test_health_and_metrics(tenant: Tenant, server: str, rust: GatewayProcess | None):
    await tenant.chat()
    assert (await tenant.http.get("/health/live")).status_code == 200
    ready = await tenant.http.get("/health/ready")
    assert ready.json() == {"status": "ok", "checks": {"postgres": "ok", "redis": "ok"}}
    async with httpx.AsyncClient() as http:
        text = (await http.get(f"{rust.internal_url if rust else server}/metrics")).text
    for name in (
        "relay_requests_total",
        "relay_tokens_total",
        "relay_cost_usd_total",
        "relay_provider_latency_seconds_bucket",
        "relay_active_requests 0",
    ):
        assert name in text, name
    assert str(tenant.team_id) not in text and tenant.key not in text


async def test_invalid_json(tenant: Tenant):
    r = await tenant.http.post(
        "/v1/chat/completions", content=b"{", headers={"Authorization": f"Bearer {tenant.key}"}
    )
    assert isinstance(r, httpx.Response) and r.json()["error"]["code"] == "invalid_json"


@only_python  # the Rust gateway has the same test in test_rust_gateway.py
async def test_traces_cover_gateway_requests_only_and_hold_no_prompt(tenant: Tenant):
    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    await tenant.http.get("/health/ready")
    secret = "a-very-private-question"
    r = await tenant.chat(messages=[{"role": "user", "content": secret}])
    assert r.status_code == 200
    spans = exporter.get_finished_spans()
    assert {s.instrumentation_scope.name for s in spans} == {"relay.gateway"}
    assert {"routing.decide", "budget.reserve", "provider.attempt", "usage.settle"} <= {
        s.name for s in spans
    }
    assert len([s for s in spans if s.parent is None]) == 1
    assert secret not in "".join(s.to_json() for s in spans)
