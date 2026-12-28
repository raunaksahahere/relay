"""POST /v1/responses from outside: over HTTP, with the official SDK, against simulated models."""

import base64
import json
import struct
import zlib
from typing import Any

import pytest
from openai import AsyncOpenAI, BadRequestError

from tests.conftest import THREE, Tenant, only_python, only_rust

pytestmark = pytest.mark.integration

CLOCK = {"type": "function", "name": "get_time", "description": "The time in a city",
         "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                        "required": ["city"]}}  # fmt: skip
SCHEMA = {"type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
          "required": ["name", "age"], "additionalProperties": False}  # fmt: skip
FORMAT = {"format": {"type": "json_schema", "name": "person", "schema": SCHEMA, "strict": True}}


def png(width: int = 64, height: int = 64, *, compress: bool = True) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        check = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", check)

    rows = (b"\0" + b"\xc8" * width) * height
    head = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    body = (
        chunk(b"IHDR", head)
        + chunk(b"IDAT", zlib.compress(rows, 9 if compress else 0))
        + chunk(b"IEND", b"")
    )
    return b"\x89PNG\r\n\x1a\n" + body


def data_url(raw: bytes, kind: str = "image/png") -> str:
    return f"data:{kind};base64,{base64.b64encode(raw).decode()}"


def picture(**extra: Any) -> dict[str, Any]:
    return {"type": "input_image", "image_url": data_url(png()), **extra}


async def ask(t: Tenant, model: str = "relay/auto", key: str | None = None, **body: Any):
    return await t.http.post(
        "/v1/responses",
        headers={"Authorization": f"Bearer {key or t.key}"},
        json={"model": model, "input": "Hello there", "max_output_tokens": 300, **body},
    )


def events(text: str) -> list[dict[str, Any]]:
    """Named events. The name and the type inside must agree, and numbers must not skip."""
    found = []
    for block in text.strip().split("\n\n"):
        name, data = block.split("\n")
        event = json.loads(data.removeprefix("data: "))
        assert name == f"event: {event['type']}"
        found.append(event)
    assert [e["sequence_number"] for e in found] == list(range(len(found)))
    return found


@only_rust
async def test_official_sdk_and_the_record(tenant: Tenant, gateway: str):
    async with AsyncOpenAI(base_url=f"{gateway}/v1", api_key=tenant.key, max_retries=0) as client:
        raw = await client.responses.with_raw_response.create(
            model="relay/auto", input="Explain distributed systems.", instructions="Be brief",
            store=False, max_output_tokens=128,
        )  # fmt: skip
    result = raw.parse()
    assert result.status == "completed" and result.output_text
    assert result.object == "response" and result.store is False
    assert result.instructions == "Be brief" and result.max_output_tokens == 128
    assert result.usage.total_tokens == result.usage.input_tokens + result.usage.output_tokens
    assert "relay" not in result.model_extra
    assert raw.headers["x-relay-upstream-api"] in ("chat", "responses")
    detail = await tenant.call("GET", f"/requests/{raw.headers['x-relay-request-id']}")
    assert detail["status"] == "success" and detail["params"]["endpoint"] == "responses"
    assert detail["params"]["upstream_api"] == raw.headers["x-relay-upstream-api"]
    assert detail["cost_micro"] == sum(e["cost_micro"] for e in detail["ledger"])
    assert len(detail["ledger"]) == 1
    assert "distributed systems" not in json.dumps(detail)


@only_rust
async def test_who_may_call(tenant: Tenant):
    r = await ask(tenant, key="rk_wrong")
    assert (r.status_code, r.json()["error"]["code"]) == (401, "invalid_api_key")
    narrow = await tenant.new_key(scopes=["embeddings"])
    r = await ask(tenant, key=narrow["key"])
    assert (r.status_code, r.json()["error"]["code"]) == (403, "scope_missing")
    picky = await tenant.new_key(allowed_models=["relay/cheap"])
    r = await ask(tenant, key=picky["key"])
    chat = await tenant.chat(key=picky["key"])
    assert r.status_code == chat.status_code >= 400
    assert r.json()["error"]["code"] == chat.json()["error"]["code"]
    assert (await ask(tenant, "relay/cheap", key=picky["key"])).status_code == 200
    r = await ask(tenant, "nobody/nothing")
    assert (r.status_code, r.json()["error"]["code"]) == (404, "model_not_found")
    assert (await ask(tenant, "openai-sim/sim-embed")).json()["error"]["code"] == (
        "no_compatible_model"
    )


@only_rust
async def test_quotas_and_budgets_hold(tenant: Tenant):
    key = await tenant.new_key(name="slow")
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": key["id"], "rpm": 1})
    assert (await ask(tenant, key=key["key"])).status_code == 200
    r = await ask(tenant, key=key["key"])
    assert (r.status_code, r.json()["error"]["code"]) == (429, "rate_limit_exceeded")


@only_rust
async def test_state_is_refused_with_advice(tenant: Tenant, gateway: str):
    async with AsyncOpenAI(base_url=f"{gateway}/v1", api_key=tenant.key, max_retries=0) as client:
        for extra in (
            {"store": True}, {"previous_response_id": "resp_1"}, {"conversation": "conv_1"},
            {"background": True}, {"tools": [{"type": "web_search"}]}, {"metadata": {"a": "b"}},
        ):  # fmt: skip
            with pytest.raises(BadRequestError) as refused:
                await client.responses.create(model="relay/auto", input="Hi", **extra)
            assert refused.value.code == "unsupported_parameter", extra
    r = await ask(tenant, previous_response_id="resp_1")
    assert "again in 'input'" in r.json()["error"]["message"]


@only_rust
@pytest.mark.parametrize("model", ["openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"])
async def test_stream_matches_the_final_object(tenant: Tenant, model: str):
    r = await ask(tenant, model, stream=True)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-relay-upstream-api"] == ("responses" if "gpt" in model else "chat")
    found = events(r.text)
    kinds = [e["type"] for e in found]
    assert kinds[:4] == ["response.created", "response.in_progress", "response.output_item.added",
                         "response.content_part.added"]  # fmt: skip
    assert kinds[-4:] == ["response.output_text.done", "response.content_part.done",
                          "response.output_item.done", "response.completed"]  # fmt: skip
    text = "".join(e["delta"] for e in found if e["type"] == "response.output_text.delta")
    final = found[-1]["response"]
    (item,) = final["output"]
    assert item["content"][0]["text"] == text and item == found[-2]["item"]
    assert {e["item_id"] for e in found if "item_id" in e} == {item["id"]}
    assert found[0]["response"]["id"] == final["id"] and found[0]["response"]["output"] == []
    assert "[DONE]" not in r.text
    detail = await tenant.request(r)
    assert detail["status"] == "success" and detail["ttft_ms"] > 0 and len(detail["ledger"]) == 1


@only_rust
async def test_sdk_tool_loop_with_reasoning(tenant: Tenant, gateway: str):
    """Reasoning, two parallel calls, their results by call ID, and the answer."""
    tools = [CLOCK, {**CLOCK, "name": "get_weather"}]
    asked: list[Any] = [{"role": "user", "content": "Use get_time and get_weather for Oslo"}]
    options: dict[str, Any] = {
        "model": "openai-sim/sim-gpt-small", "tools": tools, "store": False,
        "reasoning": {"effort": "low"}, "max_output_tokens": 400,
    }  # fmt: skip
    async with AsyncOpenAI(base_url=f"{gateway}/v1", api_key=tenant.key, max_retries=0) as client:
        async with client.responses.stream(input=asked, **options) as stream:
            async for _ in stream:
                pass
            first = await stream.get_final_response()
        reasoning, *calls = first.output
        assert reasoning.type == "reasoning" and reasoning.encrypted_content
        assert reasoning.summary == []
        assert [c.name for c in calls] == ["get_time", "get_weather"]
        assert len({c.call_id for c in calls} | {c.id for c in calls}) == 4
        assert [json.loads(c.arguments) for c in calls] == [{"city": "example"}] * 2
        assert first.usage.output_tokens_details.reasoning_tokens == 8
        assert first.usage.output_tokens > 8
        asked += [i.model_dump(exclude_none=True) for i in first.output]
        asked += [{"type": "function_call_output", "call_id": c.call_id, "output": "noon"}
                  for c in reversed(calls)]  # fmt: skip
        done = await client.responses.create(input=asked, **options)
    assert "noon" in done.output_text
    # Nobody else can read that reasoning, so nobody else is asked.
    r = await ask(tenant, "anthropic-sim/sim-claude-small", input=asked, tools=tools)
    assert r.status_code == 400 and r.json()["error"]["code"] == "no_compatible_model"
    r = await ask(tenant, "openai-sim/sim-gpt-large", input=asked, tools=tools)
    assert "wrote it" in r.json()["error"]["message"]


@only_rust
async def test_structured_output_and_truncation(tenant: Tenant):
    for model in ("openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"):
        body = (await ask(tenant, model, text=FORMAT)).json()
        assert json.loads(body["output"][0]["content"][0]["text"]) == {"name": "example", "age": 1}
        assert body["text"]["format"]["schema"] == SCHEMA
    cut = (await ask(tenant, max_output_tokens=16)).json()
    assert cut["status"] == "incomplete"
    assert cut["incomplete_details"] == {"reason": "max_output_tokens"}
    assert cut["output"][0]["status"] == "incomplete"
    found = events((await ask(tenant, max_output_tokens=16, stream=True)).text)
    assert found[-1]["type"] == "response.incomplete"


@only_rust
async def test_effort_needs_a_model_that_has_it(ordered: Tenant):
    r = await ask(ordered, reasoning={"effort": "high"})
    assert r.headers["x-relay-provider"] == "openai-sim"
    assert r.json()["reasoning"]["effort"] == "high"
    detail = await ordered.request(r)
    assert detail["params"]["reasoning_effort"] == "high"
    assert detail["params"]["reasoning_tokens"] == 32
    await ordered.policy(models=THREE[1:], strategy="priority")
    r = await ask(ordered, reasoning={"effort": "high"})
    assert (r.status_code, r.json()["error"]["code"]) == (400, "no_compatible_model")
    reasons = {e["reason"] for e in r.json()["error"]["details"]["excluded"]}
    assert reasons == {"no_responses"}


@only_rust
async def test_failover_before_and_after_the_first_event(ordered: Tenant):
    await ordered.fault("openai-sim", "http_503")
    found = await ask(ordered, stream=True)
    assert events(found.text)[-1]["type"] == "response.completed"
    assert found.headers["x-relay-provider"] == "anthropic-sim"
    assert found.headers["x-relay-fallback-count"] == "1"
    await ordered.fault("openai-sim", "mid_stream", latency_ms=2)
    broken = await ask(ordered, stream=True)
    last = events(broken.text)[-1]
    assert last["type"] == "response.failed"
    assert last["response"]["error"]["code"] == "server_error"
    assert last["response"]["output"][0]["status"] == "incomplete"
    detail = await ordered.request(broken)
    # The client has seen the beginning, so nobody else finishes the answer.
    assert detail["status"] != "success" and len(detail["attempts"]) == 1
    assert len(detail["ledger"]) == 1


@only_rust
async def test_chat_uses_the_responses_api_only_when_it_must(ordered: Tenant):
    provider = ordered.providers["openai-sim"]
    small = next(m for m in provider["models"] if m["upstream_id"] == "sim-gpt-small")
    path = f"/providers/{provider['id']}/models/{small['id']}"
    tool = {"type": "function", "function": {k: v for k, v in CLOCK.items() if k != "type"}}
    asked = [{"role": "user", "content": "What time is it?"}]
    plain = await ordered.chat(messages=asked, tools=[tool])
    assert "x-relay-upstream-api" not in plain.headers
    await ordered.call("PATCH", path, json={"supports_tools": False})
    r = await ordered.chat(messages=asked, tools=[tool])
    assert r.headers["x-relay-provider"] == "openai-sim"
    assert r.headers["x-relay-upstream-api"] == "responses"
    assert r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "get_time"
    # The Responses API has no stop sequences, so this one has to go elsewhere.
    r = await ordered.chat(messages=asked, tools=[tool], stop=["END"])
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    assert "x-relay-upstream-api" not in (await ordered.chat(messages=asked)).headers


# --- images ------------------------------------------------------------------


@only_rust
async def test_images_on_both_endpoints(ordered: Tenant):
    parts = [{"type": "input_text", "text": "What is this?"}, picture(detail="high"), picture()]
    r = await ask(ordered, input=[{"role": "user", "content": parts}])
    assert r.status_code == 200, r.text
    assert "2 image(s) that a simulation cannot see" in r.json()["output"][0]["content"][0]["text"]
    chat_parts = [{"type": "text", "text": "What is this?"},
                  {"type": "image_url", "image_url": {"url": data_url(png())}}]  # fmt: skip
    c = await ordered.chat(messages=[{"role": "user", "content": chat_parts}], temperature=0)
    assert c.status_code == 200, c.text
    assert c.headers["x-relay-cache"] == "off"
    detail = await ordered.request(r)
    params = detail["params"]
    assert (params["image_count"], params["image_types"]) == (2, ["image/png"])
    assert params["image_bytes"] == 2 * len(png())
    assert detail["routing"]["candidates"][0]["image_tokens"] == 8  # 2 x 2 patches, twice
    left_out = next(c for c in detail["routing"]["candidates"] if c["provider"] == "ollama-sim")
    assert left_out["excluded"] == "no_vision"
    assert "base64" not in json.dumps(detail)


@only_rust
async def test_images_nobody_can_take(ordered: Tenant):
    message = [{"role": "user", "content": [picture(detail="high")]}]
    await ordered.policy(models=["sim-llama"], strategy="priority")
    r = await ask(ordered, input=message)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "no_compatible_model")
    await ordered.policy(models=["sim-claude-small"], strategy="priority")
    r = await ask(ordered, input=message)
    assert "detail 'high'" in r.json()["error"]["message"]
    assert not (await ordered.request(r))["attempts"]


@only_rust
@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("https://example.com/cat.png", "invalid_image"),
        ("http://169.254.169.254/latest/meta-data", "invalid_image"),
        ("file:///etc/passwd", "invalid_image"),
        (data_url(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml"),
         "unsupported_image_type"),
        (data_url(b"GIF89a" + bytes(20), "image/gif"), "unsupported_image_type"),
        (data_url(png()[:60]), "invalid_image"),
        ("data:image/png;base64,SECRETSECRET!!", "invalid_image"),
        (data_url(png(9000, 1)), "image_too_large"),
    ],
)  # fmt: skip
async def test_images_that_are_refused(tenant: Tenant, url: str, code: str):
    content = [{"type": "input_image", "image_url": url}]
    r = await ask(tenant, input=[{"role": "user", "content": content}])
    assert (r.status_code, r.json()["error"]["code"]) == (400, code), r.text
    assert "SECRET" not in r.text and "169.254" not in r.text


@only_rust
async def test_large_bodies_are_for_images_and_for_keys(tenant: Tenant):
    big = "x" * 1_200_000
    r = await ask(tenant, input=big)
    assert (r.status_code, r.json()["error"]["code"]) == (413, "request_too_large")
    r = await ask(tenant, input=big, key="rk_wrong")
    assert r.status_code == 401
    raw = png(1200, 1000, compress=False)
    content = [{"type": "input_image", "image_url": data_url(raw)}]
    r = await ask(tenant, "openai-sim/sim-gpt-small", input=[{"role": "user", "content": content}])
    assert r.status_code == 200, r.text
    assert (await tenant.request(r))["params"]["image_bytes"] == len(raw) > 1_000_000


@only_rust
async def test_playground_and_preview(tenant: Tenant):
    message = [{"role": "user", "content": [{"type": "input_text", "text": "Hi"}, picture()]}]
    body = {"model": "relay/auto", "input": message, "stream": True}
    r = await tenant.http.post(tenant.path("/playground/responses"), json=body)
    assert events(r.text)[-1]["type"] == "response.completed"
    assert (await tenant.request(r))["source"] == "playground"
    policy = next(
        p for p in await tenant.call("GET", "/routing/policies") if p["alias"] == "relay/auto"
    )
    policy = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    asked = {"policy": policy, "responses": True, "images": [{"width": 640, "height": 320}]}
    seen = await tenant.call("POST", "/routing/preview", json=asked)
    by_provider = {c["provider"]: c for c in seen["candidates"]}
    assert by_provider["openai-sim"]["image_tokens"] == 200
    assert by_provider["openai-sim"]["upstream_api"] == "responses"
    assert by_provider["ollama-sim"]["excluded"] == "no_vision"


@only_python
async def test_python_engine_says_what_it_lacks(tenant: Tenant):
    r = await ask(tenant)
    assert (r.status_code, r.json()["error"]["code"]) == (501, "engine_unsupported")
    assert "RELAY_GATEWAY_ENGINE=rust" in r.json()["error"]["message"]
    assert (await ask(tenant, key="rk_wrong")).status_code == 401
    content = [{"type": "image_url", "image_url": {"url": data_url(png())}}]
    r = await tenant.chat(messages=[{"role": "user", "content": content}])
    assert (r.status_code, r.json()["error"]["code"]) == (501, "engine_unsupported")
    r = await tenant.http.post(tenant.path("/playground/responses"), json={})
    assert r.status_code == 501
