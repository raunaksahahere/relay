"""Against a real local Ollama server, which is free. Skipped unless a model is named:

RELAY_LIVE_OLLAMA_MODEL=qwen3:4b uv run pytest tests/live -q -s
"""

import json
import os

import pytest

MODEL = os.environ.get("RELAY_LIVE_OLLAMA_MODEL", "")
URL = os.environ.get("RELAY_LIVE_OLLAMA_URL", "http://127.0.0.1:11434")
pytestmark = pytest.mark.skipif(not MODEL, reason="RELAY_LIVE_OLLAMA_MODEL is not set")
ASK = [{"role": "user", "content": "Reply with one short sentence about bridges."}]


async def test_real_ollama_through_the_whole_gateway(tenant):
    provider = tenant.providers["ollama"]
    path = f"/providers/{provider['id']}"
    await tenant.call("PATCH", path, json={"base_url": URL, "enabled": True, "timeout_ms": 120_000})
    assert (await tenant.call("POST", f"{path}/test"))["ok"]
    listed = await tenant.call("GET", f"{path}/available-models?search={MODEL}")
    assert MODEL in {m["id"] for m in listed["models"]}
    if MODEL not in {m["upstream_id"] for m in provider["models"]}:
        body = {
            "upstream_id": MODEL,
            "display_name": MODEL,
            "context_window": 8192,
            "max_output_tokens": 1024,
            "price": {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"},
        }
        await tenant.call("POST", f"{path}/models", 201, json=body)
    await tenant.load_providers()

    # Twice direct, plain and streamed.
    answer = await tenant.chat(f"ollama/{MODEL}", messages=ASK, max_tokens=60)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["choices"][0]["message"]["content"].strip()
    assert body["usage"]["completion_tokens"] > 0
    assert (body["relay"]["simulated"], body["relay"]["cost_status"]) == (False, "metered")
    print("\nanswer:", body["choices"][0]["message"]["content"][:200], body["usage"])

    streamed = await tenant.chat(f"ollama/{MODEL}", messages=ASK, max_tokens=60, stream=True)
    assert streamed.status_code == 200, streamed.text
    events = [e[6:] for e in streamed.text.split("\n\n") if e.startswith("data: ")]
    assert events[-1] == "[DONE]"
    text = "".join(
        c["delta"].get("content") or "" for e in events[:-1] for c in json.loads(e)["choices"]
    )
    assert text.strip()

    # And as the fallback of a provider that is down.
    await tenant.policy(models=["sim-gpt-small", MODEL], strategy="priority", deadline_ms=180_000)
    await tenant.fault("openai-sim", "http_503")
    saved = await tenant.chat(messages=ASK, max_tokens=60)
    assert saved.status_code == 200, saved.text
    assert saved.headers["x-relay-provider"] == "ollama"
    assert saved.headers["x-relay-fallback-count"] == "1"


WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}
CITY = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "country": {"type": "string"}},
    "required": ["city", "country"],
    "additionalProperties": False,
}


async def test_real_ollama_tools_and_structured_output(tenant):
    """The model has to support tools; which calls it makes is up to the model."""
    provider = tenant.providers["ollama"]
    path = f"/providers/{provider['id']}"
    await tenant.call("PATCH", path, json={"base_url": URL, "enabled": True, "timeout_ms": 120_000})
    if MODEL not in {m["upstream_id"] for m in provider["models"]}:
        body = {
            "upstream_id": MODEL,
            "display_name": MODEL,
            "context_window": 8192,
            "max_output_tokens": 1024,
            "price": {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"},
        }
        await tenant.call("POST", f"{path}/models", 201, json=body)
    await tenant.load_providers()
    (model,) = [m for m in tenant.providers["ollama"]["models"] if m["upstream_id"] == MODEL]
    flags = {"supports_tools": True, "supports_json_schema": True}
    await tenant.call("PATCH", f"{path}/models/{model['id']}", json=flags)
    name = f"ollama/{MODEL}"

    ask = [{"role": "user", "content": "What is the weather in Pune right now? Use the tool."}]
    first = await tenant.chat(name, messages=ask, tools=[WEATHER], max_tokens=400)
    assert first.status_code == 200, first.text
    choice = first.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls", choice
    (call, *_) = choice["message"]["tool_calls"]
    print("\ncall:", call)
    assert call["function"]["name"] == "get_weather"
    assert "pune" in json.loads(call["function"]["arguments"])["city"].lower()

    results = [
        {"role": "tool", "tool_call_id": c["id"], "content": "31 degrees and sunny"}
        for c in choice["message"]["tool_calls"]
    ]
    history = [*ask, choice["message"], *results]
    second = await tenant.chat(name, messages=history, tools=[WEATHER], max_tokens=400)
    assert second.status_code == 200, second.text
    answer = second.json()["choices"][0]["message"].get("content") or ""
    print("after the result:", answer[:200])
    assert "31" in answer

    streamed = await tenant.chat(name, messages=ask, tools=[WEATHER], max_tokens=400, stream=True)
    assert streamed.status_code == 200, streamed.text
    events = [e[6:] for e in streamed.text.split("\n\n") if e.startswith("data: ")]
    assert events[-1] == "[DONE]", streamed.text
    choices = [c for e in events[:-1] for c in json.loads(e)["choices"]]
    pieces = [p for c in choices for p in c["delta"].get("tool_calls") or []]
    assert pieces[0]["function"]["name"] == "get_weather"
    assert choices[-1]["finish_reason"] == "tool_calls"

    form = {"type": "json_schema", "json_schema": {"name": "place", "schema": CITY}}
    place = [{"role": "user", "content": "Where is the Eiffel Tower?"}]
    shaped = await tenant.chat(name, messages=place, response_format=form, max_tokens=100)
    assert shaped.status_code == 200, shaped.text
    value = json.loads(shaped.json()["choices"][0]["message"]["content"])
    print("structured:", value)
    assert set(value) == {"city", "country"}


async def test_real_ollama_through_the_responses_api(tenant):
    """Translated: Relay builds the items and events, the model writes what is in them."""
    provider = tenant.providers["ollama"]
    path = f"/providers/{provider['id']}"
    await tenant.call("PATCH", path, json={"base_url": URL, "enabled": True, "timeout_ms": 120_000})
    body = {
        "upstream_id": MODEL,
        "display_name": MODEL,
        "context_window": 8192,
        "max_output_tokens": 1024,
        "supports_tools": True,
        "supports_streaming_tools": True,
        "supports_json_schema": True,
        "price": {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"},
    }
    if MODEL not in {m["upstream_id"] for m in provider["models"]}:
        await tenant.call("POST", f"{path}/models", 201, json=body)
    common = {"model": f"ollama/{MODEL}", "max_output_tokens": 400}
    headers = {"Authorization": f"Bearer {tenant.key}"}

    async def respond(**extra):
        r = await tenant.http.post("/v1/responses", json={**common, **extra}, headers=headers)
        assert r.status_code == 200, r.text
        assert r.headers["x-relay-upstream-api"] == "chat"
        return r

    plain = (await respond(input=ASK)).json()
    assert plain["status"] == "completed"
    assert plain["output"][0]["content"][0]["text"].strip()
    assert plain["usage"]["output_tokens"] > 0

    tools = [{"type": "function", **WEATHER["function"]}]
    ask = [{"role": "user", "content": "What is the weather in Pune right now? Use the tool."}]
    streamed = await respond(input=ask, tools=tools, stream=True)
    events = [json.loads(x[6:]) for x in streamed.text.splitlines() if x.startswith("data: {")]
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert events[-1]["type"] == "response.completed", events[-1]
    output = events[-1]["response"]["output"]
    calls = [i for i in output if i["type"] == "function_call"]
    assert calls[0]["name"] == "get_weather"
    assert "pune" in json.loads(calls[0]["arguments"])["city"].lower()

    results = [
        {"type": "function_call_output", "call_id": c["call_id"], "output": "31 degrees and sunny"}
        for c in calls
    ]
    after = (await respond(input=[*ask, *output, *results], tools=tools)).json()
    text = "".join(p["text"] for i in after["output"] for p in i.get("content", []))
    print("\nafter the result:", text[:200])
    assert "31" in text

    form = {"format": {"type": "json_schema", "name": "place", "schema": CITY}}
    shaped = (await respond(input="Where is the Eiffel Tower?", text=form)).json()
    assert set(json.loads(shaped["output"][0]["content"][0]["text"])) == {"city", "country"}
