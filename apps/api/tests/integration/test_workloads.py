"""Tool calling, structured outputs, embeddings and capability routing, on either engine."""

import base64
import json
import struct
from typing import Any

from tests.conftest import THREE, Tenant

WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}, "days": {"type": "integer"}},
            "required": ["city", "days"],
        },
    },
}
CLOCK = {"type": "function", "function": {"name": "get_time"}}
ASK = [{"role": "user", "content": "Call get_weather and get_time for Pune"}]


def events(text: str) -> list[dict[str, Any]]:
    lines = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
    return [json.loads(line) for line in lines if line != "[DONE]"]


def reassemble(chunks: list[dict[str, Any]]) -> list[dict[str, str]]:
    calls: dict[int, dict[str, str]] = {}
    for chunk in chunks:
        for choice in chunk["choices"]:
            for piece in choice["delta"].get("tool_calls", []):
                call = calls.setdefault(piece["index"], {"arguments": ""})
                call["id"] = piece.get("id", call.get("id"))
                call["name"] = piece["function"].get("name", call.get("name"))
                call["arguments"] += piece["function"]["arguments"]
    return [calls[i] for i in sorted(calls)]


async def test_tool_calls_and_their_results(tenant: Tenant):
    first = await tenant.chat(messages=ASK, tools=[WEATHER, CLOCK])
    assert first.status_code == 200, first.text
    choice = first.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    calls = choice["message"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["get_weather", "get_time"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"city": "example", "days": 1}
    assert first.json()["usage"]["completion_tokens"] > 0

    results = [{"role": "tool", "tool_call_id": c["id"], "content": "31C"} for c in calls]
    second = await tenant.chat(messages=[*ASK, choice["message"], *results], tools=[WEATHER, CLOCK])
    assert second.status_code == 200, second.text
    answer = second.json()["choices"][0]
    assert answer["finish_reason"] == "stop"
    assert 'The tool returned: "31C"' in answer["message"]["content"]


async def test_tool_choice(tenant: Tenant):
    named = await tenant.chat(
        messages=ASK,
        tools=[WEATHER, CLOCK],
        tool_choice={"type": "function", "function": {"name": "get_time"}},
    )
    calls = named.json()["choices"][0]["message"]["tool_calls"]
    assert [c["function"]["name"] for c in calls] == ["get_time"]
    single = await tenant.chat(messages=ASK, tools=[WEATHER, CLOCK], parallel_tool_calls=False)
    assert len(single.json()["choices"][0]["message"]["tool_calls"]) == 1
    none = await tenant.chat(messages=ASK, tools=[WEATHER], tool_choice="none")
    assert "tool_calls" not in none.json()["choices"][0]["message"]


async def test_streamed_tool_calls(tenant: Tenant):
    response = await tenant.chat(
        messages=ASK,
        tools=[WEATHER, CLOCK],
        stream=True,
        stream_options={"include_usage": True},
    )
    assert response.status_code == 200, response.text
    chunks = events(response.text)
    calls = reassemble(chunks)
    assert [c["name"] for c in calls] == ["get_weather", "get_time"]
    assert json.loads(calls[0]["arguments"]) == {"city": "example", "days": 1}
    assert chunks[-1]["usage"]["completion_tokens"] > 0
    assert [c["finish_reason"] for x in chunks for c in x["choices"]][-1] == "tool_calls"


async def test_interrupted_tool_stream_is_charged(tenant: Tenant):
    await tenant.load_providers()
    await tenant.policy(models=["sim-gpt-small"])
    await tenant.fault("openai-sim", "mid_stream")
    response = await tenant.chat(messages=ASK, tools=[WEATHER], stream=True)
    await tenant.heal("openai-sim")
    assert events(response.text)[-1]["error"]["code"] == "stream_interrupted"
    detail = await tenant.request(response)
    assert detail["status"] == "interrupted"
    assert detail["cost_status"] == "estimated" and detail["cost_micro"] > 0


async def test_a_tool_conversation_must_be_well_formed(tenant: Tenant):
    call = {"id": "c1", "type": "function", "function": {"name": "get_time", "arguments": "{}"}}
    asked = {"role": "assistant", "tool_calls": [call]}
    for messages, extra in (
        ([*ASK, {"role": "tool", "tool_call_id": "c1", "content": "x"}], {}),
        ([*ASK, asked, {"role": "user", "content": "and?"}], {"tools": [CLOCK]}),
        ([*ASK, asked], {"tools": [CLOCK]}),
        (ASK, {"tool_choice": "auto"}),
        (ASK, {"tools": [CLOCK, CLOCK]}),
        (ASK, {"tools": [CLOCK], "tool_choice": {"type": "function", "function": {"name": "x"}}}),
    ):
        response = await tenant.chat(messages=messages, **extra)
        assert response.status_code == 400, (messages, extra, response.text)


async def test_structured_outputs(tenant: Tenant):
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}, "rain": {"type": "boolean"}},
        "required": ["city", "rain"],
        "additionalProperties": False,
    }
    wanted = {"type": "json_schema", "json_schema": {"name": "report", "schema": schema}}
    for stream in (False, True):
        response = await tenant.chat(response_format=wanted, stream=stream)
        assert response.status_code == 200, response.text
        if stream:
            content = "".join(
                c["delta"].get("content", "") for x in events(response.text) for c in x["choices"]
            )
        else:
            content = response.json()["choices"][0]["message"]["content"]
        assert json.loads(content) == {"city": "example", "rain": True}
    plain = await tenant.chat(response_format={"type": "json_object"})
    assert json.loads(plain.json()["choices"][0]["message"]["content"])["simulated"] is True


async def test_the_cache_tells_formats_and_tools_apart(tenant: Tenant):
    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    base = {"temperature": 0}
    await tenant.chat(**base)
    other = await tenant.chat(response_format={"type": "json_object"}, **base)
    assert other.headers["x-relay-cache"] == "miss"
    first = await tenant.chat(messages=ASK, tools=[CLOCK], **base)
    again = await tenant.chat(messages=ASK, tools=[CLOCK], **base)
    assert again.headers["x-relay-cache"] == "hit"
    assert again.json()["choices"][0]["message"] == first.json()["choices"][0]["message"]


async def test_routing_skips_models_without_the_capability(tenant: Tenant):
    await tenant.load_providers()
    await tenant.policy(models=THREE, strategy="priority")
    provider = tenant.providers["openai-sim"]
    small = next(m for m in provider["models"] if m["upstream_id"] == "sim-gpt-small")
    path = f"/providers/{provider['id']}/models/{small['id']}"
    off = {"supports_tools": False, "supports_responses_tools": False}
    await tenant.call("PATCH", path, json=off)
    response = await tenant.chat(messages=ASK, tools=[CLOCK])
    assert response.headers["x-relay-model"] == "sim-claude-small"

    direct = await tenant.chat("openai-sim/sim-gpt-small", messages=ASK, tools=[CLOCK])
    assert direct.status_code == 400
    assert direct.json()["error"]["code"] == "no_compatible_model"
    wrong = await tenant.chat("openai-sim/sim-embed")
    assert wrong.json()["error"]["code"] == "no_compatible_model"


async def embed(tenant: Tenant, model: str = "openai-sim/sim-embed", **body: Any) -> Any:
    return await tenant.http.post(
        "/v1/embeddings",
        headers={"Authorization": f"Bearer {tenant.key}"},
        json={"model": model, "input": ["alpha", "beta"], **body},
    )


async def test_embeddings(tenant: Tenant):
    response = await embed(tenant)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [d["index"] for d in body["data"]] == [0, 1]
    assert len(body["data"][0]["embedding"]) == 16
    assert body["usage"] == {"prompt_tokens": 2, "total_tokens": 2}
    detail = await tenant.request(response)
    assert detail["status"] == "success" and detail["cost_status"] == "metered"
    assert detail["output_tokens"] == 0 and detail["cost_micro"] == 1  # ceil(2 * $0.02/M)
    assert detail["params"]["endpoint"] == "embeddings"

    packed = await embed(tenant, encoding_format="base64", dimensions=3, input="alpha")
    raw = base64.b64decode(packed.json()["data"][0]["embedding"])
    short = (await embed(tenant, dimensions=3, input="alpha")).json()["data"][0]["embedding"]
    assert list(struct.unpack("<3f", raw)) == short

    refused = await embed(tenant, user="someone")
    assert refused.json()["error"]["code"] == "unsupported_parameter"
    chat_model = await embed(tenant, "openai-sim/sim-gpt-small")
    assert chat_model.json()["error"]["code"] == "no_compatible_model"


async def test_embeddings_need_their_scope(tenant: Tenant):
    created = await tenant.new_key(name="chat only", scopes=["chat"])
    tenant.key = created["key"]
    response = await embed(tenant)
    assert response.status_code == 403 and response.json()["error"]["code"] == "scope_missing"


async def test_an_embeddings_alias_never_changes_model(tenant: Tenant):
    await tenant.load_providers()
    await tenant.policy(models=["sim-embed", "sim-embed-local"], strategy="priority")
    assert (await embed(tenant, "relay/auto")).headers["x-relay-model"] == "sim-embed"
    await tenant.fault("openai-sim", "http_503")
    failed = await embed(tenant, "relay/auto")
    await tenant.heal("openai-sim")
    assert failed.status_code == 502, failed.text
    attempts = failed.json()["error"]["details"]["attempts"]
    assert {a["model"] for a in attempts} == {"sim-embed"}


async def test_tool_definitions_and_schemas_count_as_input(tenant: Tenant):
    async def estimate(**body: Any) -> int:
        response = await tenant.chat(messages=ASK, **body)
        return (await tenant.request(response))["params"]["estimated_input_tokens"]

    plain = await estimate()
    schema = {"type": "json_schema", "json_schema": {"name": "n", "schema": {"type": "object"}}}
    assert await estimate(tools=[WEATHER]) > plain + 20
    assert await estimate(response_format=schema) > plain


async def test_embeddings_obey_budgets(tenant: Tenant):
    for budget in await tenant.call("GET", "/budgets"):
        await tenant.call("DELETE", f"/budgets/{budget['id']}", 204)
    budget = {"name": "tiny", "period": "daily", "limit_usd": "0.000001"}
    await tenant.call("POST", "/budgets", 201, json=budget)
    response = await embed(tenant, input="word " * 500)
    assert response.status_code == 402, response.text
    detail = await tenant.request(response)
    assert detail["status"] == "budget_rejected" and detail["attempts"] == []


async def test_embeddings_obey_rate_limits(tenant: Tenant):
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": tenant.key_id, "rpm": 1})
    assert (await embed(tenant)).status_code == 200
    limited = await embed(tenant)
    assert limited.status_code == 429, limited.text
    assert limited.json()["error"]["code"] == "rate_limit_exceeded"
