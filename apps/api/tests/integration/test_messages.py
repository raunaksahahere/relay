"""POST /v1/messages from outside: Anthropic's official SDK against simulated models."""

import base64
import json
from typing import Any

import httpx
import pytest
from anthropic import AsyncAnthropic, BadRequestError

from tests.conftest import Tenant, only_rust
from tests.integration.test_responses import png

pytestmark = [pytest.mark.integration, only_rust]

HEADERS = {"anthropic-version": "2023-06-01"}
CLOCK = {"name": "get_time", "description": "The time in a city",
         "input_schema": {"type": "object", "properties": {"city": {"type": "string"}},
                          "required": ["city"]}}  # fmt: skip
IMAGE = {
    "type": "image",
    "source": {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.b64encode(png()).decode(),
    },
}


def client(gateway: str, key: str) -> AsyncAnthropic:
    return AsyncAnthropic(base_url=gateway, api_key=key, max_retries=0)


async def ask(t: Tenant, path: str = "", key: str | None = None, **body: Any) -> httpx.Response:
    asked = {"model": "relay/auto", "messages": [{"role": "user", "content": "Hello"}], **body}
    if not path:
        asked.setdefault("max_tokens", 300)
    return await t.http.post(
        f"/v1/messages{path}", json=asked, headers={**HEADERS, "x-api-key": key or t.key}
    )


def events(text: str) -> list[dict[str, Any]]:
    """Named events. The name and the type inside must agree."""
    found = []
    for block in text.strip().split("\n\n"):
        name, data = block.split("\n")
        event = json.loads(data.removeprefix("data: "))
        assert name == f"event: {event['type']}"
        found.append(event)
    return found


@pytest.mark.parametrize("model", ["anthropic-sim/sim-claude-small", "openai-sim/sim-gpt-small"])
async def test_official_sdk(tenant: Tenant, gateway: str, model: str):
    async with client(gateway, tenant.key) as sdk:
        raw = await sdk.messages.with_raw_response.create(
            model=model, max_tokens=200, system="Be brief",
            messages=[{"role": "user", "content": "Explain distributed systems."}],
        )  # fmt: skip
        message = await raw.parse()
        assert message.stop_reason == "end_turn" and message.content[0].type == "text"
        assert message.usage.output_tokens > 0 and message.id.startswith("msg_")
        native = model.startswith("anthropic")
        assert raw.headers["x-relay-upstream-api"] == ("messages" if native else "chat")
        assert raw.headers["request-id"] == raw.headers["x-relay-request-id"]
        async with sdk.messages.stream(
            model=model, max_tokens=200, system="Be brief",
            messages=[{"role": "user", "content": "Explain distributed systems."}],
        ) as stream:  # fmt: skip
            text = "".join([t async for t in stream.text_stream])
            final = await stream.get_final_message()
    assert text == message.content[0].text
    assert final.usage.input_tokens == message.usage.input_tokens
    assert final.usage.output_tokens == message.usage.output_tokens
    detail = await tenant.call("GET", f"/requests/{raw.headers['request-id']}")
    assert detail["params"]["endpoint"] == "messages" and detail["status"] == "success"
    assert detail["cost_micro"] == sum(e["cost_micro"] for e in detail["ledger"]) > 0
    assert "distributed systems" not in json.dumps(detail)


@pytest.mark.parametrize("model", ["anthropic-sim/sim-claude-small", "openai-sim/sim-gpt-small"])
async def test_a_tool_conversation(tenant: Tenant, gateway: str, model: str):
    question: Any = {"role": "user", "content": "What time is it?"}
    async with client(gateway, tenant.key) as sdk:
        common: Any = {"model": model, "max_tokens": 200, "tools": [CLOCK]}
        first = await sdk.messages.create(**common, messages=[question])
        assert first.stop_reason == "tool_use"
        call = first.content[-1]
        assert call.type == "tool_use" and call.name == "get_time" and "city" in call.input
        async with sdk.messages.stream(**common, messages=[question]) as stream:
            assert (await stream.get_final_message()).content[-1].input == call.input
        result: Any = {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": call.id, "content": "noon"}],
        }
        answer: Any = {"role": "assistant", "content": first.content}
        second = await sdk.messages.create(**common, messages=[question, answer, result])
        assert second.stop_reason == "end_turn" and "noon" in second.content[0].text


async def test_event_order(tenant: Tenant):
    r = await ask(tenant, model="openai-sim/sim-gpt-small", stream=True, tools=[CLOCK])
    kinds = [e["type"] for e in events(r.text)]
    assert kinds[:2] == ["message_start", "content_block_start"]
    assert set(kinds[2:-3]) == {"content_block_delta"}
    assert kinds[-3:] == ["content_block_stop", "message_delta", "message_stop"]


async def test_images_and_structured_output(tenant: Tenant):
    words = {"type": "text", "text": "What is this?"}
    message = {"role": "user", "content": [words, IMAGE]}
    for model in ("anthropic-sim/sim-claude-small", "openai-sim/sim-gpt-small"):
        r = await ask(tenant, model=model, messages=[message])
        assert r.status_code == 200 and "1 image(s)" in r.json()["content"][0]["text"], r.text
        detail = await tenant.request(r)
        assert detail["params"]["image_count"] == 1
        assert IMAGE["source"]["data"] not in json.dumps(detail)  # type: ignore[index]
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
              "additionalProperties": False}  # fmt: skip
    r = await ask(tenant, output_config={"format": {"type": "json_schema", "schema": schema}})
    assert json.loads(r.json()["content"][0]["text"]) == {"n": 1}


async def test_what_no_translation_can_carry(tenant: Tenant):
    thinking = {"thinking": {"type": "adaptive"}}
    r = await ask(tenant, **thinking)
    assert r.status_code == 200 and r.headers["x-relay-provider"] == "anthropic-sim"
    r = await ask(tenant, model="openai-sim/sim-gpt-small", **thinking)
    error = r.json()
    assert r.status_code == 400 and error["type"] == "error"
    assert error["error"]["type"] == "invalid_request_error"
    assert error["relay"]["code"] == "no_compatible_model" and "Thinking" in r.text


async def test_errors_in_anthropics_shape(tenant: Tenant, gateway: str):
    async with client(gateway, tenant.key) as sdk:
        with pytest.raises(BadRequestError, match="speed: Extra inputs are not permitted"):
            await sdk.messages.create(
                model="relay/auto", max_tokens=5, messages=[{"role": "user", "content": "x"}],
                extra_body={"speed": "fast"},
            )  # fmt: skip
    r = await ask(tenant, key="rk_wrong")
    assert (r.status_code, r.json()["error"]["type"]) == (401, "authentication_error")
    narrow = await tenant.new_key(scopes=["embeddings"])
    r = await ask(tenant, key=narrow["key"])
    assert (r.status_code, r.json()["error"]["type"]) == (403, "permission_error")
    r = await ask(tenant, model="nobody/nothing")
    assert (r.status_code, r.json()["error"]["type"]) == (404, "not_found_error")
    r = await tenant.http.post("/v1/messages", json={}, headers={"x-api-key": tenant.key})
    assert "anthropic-version" in r.text or "Field required" in r.text


async def test_limits_and_budgets_hold(tenant: Tenant):
    key = await tenant.new_key(name="slow")
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": key["id"], "rpm": 1})
    assert (await ask(tenant, key=key["key"])).status_code == 200
    for path in ("", "/count_tokens"):
        r = await ask(tenant, path, key=key["key"])
        assert (r.status_code, r.json()["error"]["type"]) == (429, "rate_limit_error")
        assert int(r.headers["retry-after"]) >= 1
    picky = await tenant.new_key(allowed_models=["relay/cheap"])
    for path in ("", "/count_tokens"):
        assert (await ask(tenant, path, key=picky["key"])).status_code == 403


async def test_an_interrupted_stream_ends_with_an_error(tenant: Tenant):
    await tenant.fault("anthropic-sim", "mid_stream")
    r = await ask(tenant, model="anthropic-sim/sim-claude-small", stream=True)
    last = events(r.text)[-1]
    assert last["type"] == "error" and last["error"]["type"] == "api_error"
    detail = await tenant.request(r)
    assert detail["status"] == "interrupted" and detail["cost_micro"] > 0
    assert len(detail["attempts"]) == 1


async def test_a_charged_failure_asks_not_to_be_repeated(tenant: Tenant):
    await tenant.fault("anthropic-sim", "mid_stream")
    r = await ask(tenant, model="anthropic-sim/sim-claude-small")
    assert r.status_code == 502 and r.headers["x-should-retry"] == "false"
    await tenant.fault("anthropic-sim", "http_503")
    r = await ask(tenant, model="anthropic-sim/sim-claude-small")
    assert r.status_code == 502 and "x-should-retry" not in r.headers


async def test_counting_is_an_estimate_that_says_so(tenant: Tenant, gateway: str):
    async with client(gateway, tenant.key) as sdk:
        found = await sdk.messages.count_tokens(
            model="relay/auto", messages=[{"role": "user", "content": "Hello there"}]
        )
    assert found.input_tokens > 0 and found.model_extra == {"relay": {"estimated": True}}
    r = await ask(tenant, "/count_tokens")
    assert r.headers["x-relay-token-count"] == "estimate"
    spent = await tenant.call("GET", "/requests")
    assert not spent["items"]


async def test_model_list_in_both_shapes(tenant: Tenant, gateway: str):
    async with client(gateway, tenant.key) as sdk:
        page = await sdk.models.list()
    ids = {m.id for m in page.data}
    assert "relay/auto" in ids and all(m.display_name for m in page.data)
    r = await tenant.http.get("/v1/models", headers={"Authorization": f"Bearer {tenant.key}"})
    assert r.json()["object"] == "list" and {m["id"] for m in r.json()["data"]} == ids
