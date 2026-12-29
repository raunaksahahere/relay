"""The provider contract: what every preset has to do, checked against its documented format.

One table describes how the providers differ; the tests are the same for all of them, so a new
preset is covered by adding a row. The upstreams are local fixtures. They show that Relay sends
and understands the documented format, not that a live service behaves this way.
"""

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.providers.presets import presets
from tests.conftest import ENGINE, Tenant
from tests.contract.test_upstreams import ARGUMENTS, HISTORY, SCHEMA, TOOL, text_of
from tests.contract.upstream import Answer, Upstream, sse, upstream
from tests.integration.test_gateway import sse as parse

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(ENGINE != "rust", reason="these providers need the Rust gateway"),
]

KEY = "disposable-fixture-key-0001"
TEXT = "Héllo 🌍 wörld"
FORMAT = {"type": "json_schema", "json_schema": {"name": "place", "schema": SCHEMA}}
MODEL = "fixture-1"


@dataclass
class Case:
    path: str  # of the chat endpoint, after the fixture's address
    base: str = "/v1"
    limit: str = "max_tokens"
    extra: dict[str, Any] = field(default_factory=dict)  # always sent
    streams: dict[str, Any] = field(default_factory=dict)  # sent with every stream
    header: tuple[str, str] = ("authorization", f"Bearer {KEY}")
    forced: str = "required"
    schema_with_stream: bool = True
    schema_with_tools: bool = True
    parallel: bool = False


USAGE = {"stream_options": {"include_usage": True}}
ROUTER = {"allow_fallbacks": False, "require_parameters": True,
          "max_price": {"prompt": 3.0, "completion": 9.0}}  # fmt: skip
CASES = {
    "groq": Case(
        "/openai/v1/chat/completions", "/openai/v1", "max_completion_tokens", streams=USAGE,
        schema_with_stream=False, schema_with_tools=False, parallel=True,
    ),
    "mistral": Case("/v1/chat/completions", forced="any", parallel=True),
    "deepseek": Case(
        "/chat/completions", "", extra={"thinking": {"type": "disabled"}}, streams=USAGE
    ),
    "together": Case("/v1/chat/completions"),
    "openrouter": Case(
        "/api/v1/chat/completions", "/api/v1",
        extra={"reasoning": {"exclude": True}, "provider": ROUTER},
    ),
    "azure-openai": Case(
        "/openai/v1/chat/completions", "/openai/v1", "max_completion_tokens", streams=USAGE,
        header=("api-key", KEY), parallel=True,
    ),
    "bedrock": Case(
        "/openai/v1/chat/completions", "/openai/v1", "max_completion_tokens", streams=USAGE,
    ),
    "vllm": Case("/v1/chat/completions", streams=USAGE, parallel=True),
    "lm-studio": Case("/v1/chat/completions"),
    "openai-compatible": Case("/v1/chat/completions", ""),
    "gemini": Case(
        f"/v1beta/models/{MODEL}:generateContent", "", "maxOutputTokens",
        header=("x-goog-api-key", KEY), schema_with_tools=False,
    ),
}  # fmt: skip
ALL = pytest.mark.parametrize("name", CASES)
COMPATIBLE = [n for n in CASES if n != "gemini"]


def test_every_preset_is_covered():
    elsewhere = {"openai", "anthropic", "ollama"}  # test_upstreams.py
    assert set(CASES) | elsewhere == set(presets())


async def connect(
    t: Tenant, name: str, fake: Upstream, fallback: bool = False, **changes: Any
) -> str:
    price = {"input_usd_per_mtok": "3", "output_usd_per_mtok": "9",
             "cached_input_usd_per_mtok": "1"}  # fmt: skip
    able = dict.fromkeys(
        ("supports_tools", "supports_tool_choice", "supports_streaming_tools",
         "supports_parallel_tools", "supports_json_mode", "supports_json_schema",
         "supports_strict", "supports_temperature"), True,
    )  # fmt: skip
    model = {"upstream_id": MODEL, "context_window": 100_000, "max_output_tokens": 4096,
             "price": price, **able, **changes}  # fmt: skip
    body = {"preset": name, "name": name, "slug": f"x-{name}", "auth": presets()[name].auth[-1],
            "base_url": fake.url + CASES[name].base, "api_key": KEY, "models": [model]}  # fmt: skip
    if name == "openai-compatible":
        body["auth"] = "bearer"
    await t.call("POST", "/providers", 201, json=body)
    await t.load_providers()
    if fallback:
        await t.policy(models=[MODEL, "sim-claude-small"], strategy="priority", max_retries=1,
                       attempt_timeout_ms=700, deadline_ms=5000)  # fmt: skip
        return "relay/auto"
    return f"x-{name}/{MODEL}"


def answer(name: str, text: str | None = TEXT, call: bool = False, **extra: Any) -> dict[str, Any]:
    if name == "gemini":
        parts: list[Any] = [{"text": "private", "thought": True}]
        if text:
            parts.append({"text": text})
        if call:
            parts.append({"functionCall": {"id": "abc", "name": "get_weather", "args": ARGUMENTS},
                          "thoughtSignature": "sig-1"})  # fmt: skip
        return {
            "candidates": [{"content": {"parts": parts}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 3,
                              "thoughtsTokenCount": 2, "cachedContentTokenCount": 4},
        }  # fmt: skip
    message: dict[str, Any] = {"role": "assistant", "content": text, "reasoning": "private",
                               "reasoning_content": "private"}  # fmt: skip
    if name == "mistral" and text:
        message["content"] = [{"type": "thinking", "thinking": [{"type": "text", "text": "x"}]},
                              {"type": "text", "text": text}]  # fmt: skip
    if call:
        message["tool_calls"] = [{"id": "abcDEF123", "type": "function", "function": {
            "name": "get_weather", "arguments": json.dumps(ARGUMENTS)}}]  # fmt: skip
    usage: dict[str, Any] = {"prompt_tokens": 9, "completion_tokens": 5}
    if name == "deepseek":
        usage |= {"prompt_cache_hit_tokens": 4, "prompt_cache_miss_tokens": 5}
    else:
        usage["prompt_tokens_details"] = {"cached_tokens": 4}
    out = {"choices": [{"index": 0, "message": message,
                        "finish_reason": "tool_calls" if call else "stop"}], "usage": usage}  # fmt: skip
    if name == "openrouter":
        out["provider"] = "Example Host"
        usage["cost"] = 0.000123
    return {**out, **extra}


def streamed(name: str, *, call: bool = False, finish: bool = True) -> bytes:
    whole = answer(name, None if call else TEXT, call)
    pieces = [TEXT[:3], TEXT[3:8], TEXT[8:]]
    if name == "gemini":
        if call:
            return sse(whole)
        chunks = [{"candidates": [{"content": {"parts": [{"text": p}]}}]} for p in pieces]
        end = {"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}],
               "usageMetadata": whole["usageMetadata"]}  # fmt: skip
        return sse(*chunks, *([end] if finish else []))
    top = {"provider": "Example Host"} if name == "openrouter" else {}
    message = whole["choices"][0]["message"]
    if call:
        deltas = [{"tool_calls": [{"index": 0, **c}]} for c in message["tool_calls"]]
    else:
        deltas = [{"reasoning_content": "private"}, *({"content": p} for p in pieces)]
    events: list[Any] = [{**top, "choices": [{"index": 0, "delta": d}]} for d in deltas]
    if finish:
        reason = whole["choices"][0]["finish_reason"]
        last = {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}
        events += [{**last, "usage": whole["usage"]}, "[DONE]"]
    return sse(*events)


@ALL
async def test_request_and_answer(tenant: Tenant, name: str):
    case = CASES[name]
    async with upstream(Answer(body=answer(name), split=11)) as fake:
        model = await connect(tenant, name, fake)
        messages = [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hi"}]
        r = await tenant.chat(model, messages=messages, max_tokens=64, stop=["END"])
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == TEXT and "private" not in r.text
    assert r.json()["usage"]["total_tokens"] == 14
    (sent,) = fake.requests
    assert sent["path"] == case.path, "no version is lost or doubled"
    assert sent["headers"][case.header[0]] == case.header[1]
    if name == "gemini":
        assert sent["body"] == {
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}],
            "systemInstruction": {"parts": [{"text": "Be brief"}]},
            "generationConfig": {"maxOutputTokens": 64, "stopSequences": ["END"]},
        }
    else:
        assert sent["body"] == {"model": MODEL, "messages": messages, case.limit: 64,
                                "stop": ["END"], **case.extra}  # fmt: skip
    detail = await tenant.request(r)
    assert KEY not in json.dumps(detail)
    # 5 full and 4 cached input tokens at $3 and $1, 5 output at $9 - unless a cost is reported.
    assert detail["ledger"][0]["cost_micro"] == (123 if name == "openrouter" else 64)
    if name == "openrouter":
        assert detail["attempts"][0]["upstream_provider"] == "Example Host"


@ALL
@pytest.mark.parametrize("size", [1, 4096])
async def test_stream(tenant: Tenant, name: str, size: int):
    async with upstream(Answer(body=streamed(name), split=size)) as fake:
        model = await connect(tenant, name, fake)
        r = await tenant.chat(model, stream=True, stream_options={"include_usage": True})
    events = parse(r.text)
    assert text_of(events) == TEXT and events[-1] == "[DONE]" and "private" not in r.text
    assert events[-2]["usage"]["total_tokens"] == 14
    if name == "gemini":
        assert fake.requests[0]["path"].endswith(":streamGenerateContent?alt=sse")
    else:
        body = fake.requests[0]["body"]
        assert body["stream"] is True
        assert {k: v for k, v in body.items() if k == "stream_options"} == CASES[name].streams


@ALL
async def test_interrupted_stream_is_reported_and_charged(tenant: Tenant, name: str):
    async with upstream(Answer(body=streamed(name, finish=False), then="cut")) as fake:
        model = await connect(tenant, name, fake, fallback=True)
        r = await tenant.chat(model, stream=True)
        assert len(fake.requests) == 1
    assert parse(r.text)[-1]["error"]["code"] == "stream_interrupted"
    assert (await tenant.request(r))["cost_status"] == "estimated"


@ALL
@pytest.mark.parametrize("stream", [False, True])
async def test_tool_call_and_its_result(tenant: Tenant, name: str, stream: bool):
    body = streamed(name, call=True) if stream else answer(name, None, True)
    second = Answer(body=answer(name))
    async with upstream(Answer(body=body), second) as fake:
        model = await connect(tenant, name, fake)
        ask = {"messages": HISTORY[:1], "tools": [TOOL]}
        r = await tenant.chat(model, stream=stream, **ask)
        assert r.status_code == 200, r.text
        if stream:
            deltas = [
                c for e in parse(r.text) if e != "[DONE]" and e.get("choices")
                for c in e["choices"][0]["delta"].get("tool_calls", [])
            ]  # fmt: skip
            call = {"id": deltas[0]["id"], "type": "function", "function": {
                "name": "get_weather",
                "arguments": "".join(d["function"].get("arguments", "") for d in deltas)}}  # fmt: skip
            if extra := deltas[0].get("extra_content"):
                call["extra_content"] = extra
        else:
            (call,) = r.json()["choices"][0]["message"]["tool_calls"]
        assert json.loads(call["function"]["arguments"]) == ARGUMENTS
        history = [*HISTORY[:1], {"role": "assistant", "content": None, "tool_calls": [call]},
                   {"role": "tool", "tool_call_id": call["id"], "content": "31C"}]  # fmt: skip
        r = await tenant.chat(model, messages=history, tools=[TOOL])
        assert r.status_code == 200, r.text
    sent = fake.requests[1]["body"]
    if name == "gemini":
        made, result = sent["contents"][1], sent["contents"][2]
        assert made == {"role": "model", "parts": [
            {"functionCall": {"id": "abc", "name": "get_weather", "args": ARGUMENTS},
             "thoughtSignature": "sig-1"}]}  # fmt: skip
        assert result == {"role": "user", "parts": [{"functionResponse": {
            "id": "abc", "name": "get_weather", "response": {"result": "31C"}}}]}  # fmt: skip
        assert sent["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == SCHEMA
        return
    result = sent["messages"][2]
    assert result["tool_call_id"] == sent["messages"][1]["tool_calls"][0]["id"] == "abcDEF123"
    assert (result.get("name") == "get_weather") == (name == "mistral")
    assert "extra_content" not in json.dumps(sent)


@ALL
async def test_forced_tool(tenant: Tenant, name: str):
    async with upstream(Answer(body=answer(name, None, True))) as fake:
        model = await connect(tenant, name, fake)
        r = await tenant.chat(model, tools=[TOOL], tool_choice="required")
        assert r.status_code == 200, r.text
    sent = fake.requests[0]["body"]
    if name == "gemini":
        assert sent["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
    else:
        assert sent["tool_choice"] == CASES[name].forced


@ALL
async def test_combinations_are_refused_not_dropped(tenant: Tenant, name: str):
    """What a provider does not document is an error for the caller, before anything is sent."""
    case = CASES[name]
    async with upstream(Answer(body=answer(name, '{"city":"Pune"}'))) as fake:
        model = await connect(tenant, name, fake)
        r = await tenant.chat(model, response_format=FORMAT)
        assert r.status_code == 200, r.text
        sent = fake.requests[0]["body"]
        if name == "gemini":
            assert sent["generationConfig"]["responseJsonSchema"] == SCHEMA
        else:
            assert sent["response_format"]["json_schema"]["schema"] == SCHEMA
        r = await tenant.chat(model, response_format={"type": "json_object"})
        assert r.status_code == 200, r.text
        sent = fake.requests[1]["body"]
        if name == "gemini":
            assert sent["generationConfig"]["responseMimeType"] == "application/json"
        else:
            assert sent["response_format"] == {"type": "json_object"}
        for allowed, ask in (
            (case.schema_with_stream, {"response_format": FORMAT, "stream": True}),
            (case.schema_with_tools, {"response_format": FORMAT, "tools": [TOOL]}),
            (case.parallel, {"tools": [TOOL], "parallel_tool_calls": False}),
        ):
            before = len(fake.requests)
            r = await tenant.chat(model, **ask)
            sent_any = len(fake.requests) > before
            assert sent_any == allowed, ask
            if not allowed:
                assert r.status_code == 400
                assert r.json()["error"]["code"] == "no_compatible_model"


def failure(name: str, status: int, message: str) -> Any:
    match name:
        case "gemini":
            reason = {401: "API_KEY_INVALID"}.get(status, "OTHER")
            return [{"error": {"code": status, "message": message,
                               "details": [{"reason": reason}]}}]  # fmt: skip
        case "mistral":
            return {"object": "error", "message": message, "type": "x", "code": "1"}
        case "vllm":
            return {"object": "error", "message": message, "type": "x", "code": status}
        case _:
            return {"error": {"message": message, "type": "x"}}


@ALL
@pytest.mark.parametrize(
    ("status", "expected", "calls", "answered"),
    [
        (401, "invalid_credentials", 1, 200),
        (404, "unsupported_capability", 1, 200),
        (429, "rate_limited", 2, 200),
        (400, "invalid_request", 1, 400),
        (500, "internal", 2, 200),
        (503, "unavailable", 2, 200),
    ],
)
async def test_errors(tenant: Tenant, name: str, status, expected, calls, answered):
    message = f"no good: {KEY}"
    async with upstream(Answer(status, failure(name, status, message))) as fake:
        model = await connect(tenant, name, fake, fallback=True)
        r = await tenant.chat(model)
        assert (len(fake.requests), r.status_code) == (calls, answered), r.text
    first = (await tenant.request(r))["attempts"][0]
    assert first["error_class"] == expected
    assert "no good" in first["error_message"] and KEY not in first["error_message"]


@pytest.mark.parametrize("name", ["mistral", "openrouter", "vllm", "lm-studio",
                                  "openai-compatible", "gemini"])  # fmt: skip
async def test_embeddings(tenant: Tenant, name: str):
    rows = [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]
    body: Any = {"data": rows, "usage": {"prompt_tokens": 7}}
    if name == "gemini":
        body = {"embeddings": [{"values": [1.0, 0.0]}, {"values": [0.0, 1.0]}],
                "usageMetadata": {"promptTokenCount": 7}}  # fmt: skip
    async with upstream(Answer(body=body)) as fake:
        changes = {"kind": "embedding", "supports_dimensions": True}
        model = await connect(tenant, name, fake, **changes)
        r = await tenant.http.post(
            "/v1/embeddings", headers={"Authorization": f"Bearer {tenant.key}"},
            json={"model": model, "input": ["a", "b"], "dimensions": 2},
        )  # fmt: skip
    assert r.status_code == 200, r.text
    assert [d["embedding"] for d in r.json()["data"]] == [[1.0, 0.0], [0.0, 1.0]]
    sent = fake.requests[0]
    if name == "gemini":
        assert sent["path"] == f"/v1beta/models/{MODEL}:batchEmbedContents"
        assert [q["outputDimensionality"] for q in sent["body"]["requests"]] == [2, 2]
        return
    assert sent["path"] == CASES[name].path.replace("/chat/completions", "/embeddings")
    field_name = "output_dimension" if name == "mistral" else "dimensions"
    assert sent["body"] == {"model": MODEL, "input": ["a", "b"], "encoding_format": "float",
                            field_name: 2}  # fmt: skip


async def test_mistral_gets_ids_it_accepts(tenant: Tenant):
    """A conversation that began elsewhere continues: IDs are rewritten the same way each time."""
    async with upstream(Answer(body=answer("mistral"))) as fake:
        model = await connect(tenant, "mistral", fake)
        assert (await tenant.chat(model, messages=HISTORY, tools=[TOOL])).status_code == 200
    _, asked, result = fake.requests[0]["body"]["messages"]
    sent = asked["tool_calls"][0]["id"]
    assert sent == result["tool_call_id"] and len(sent) == 9 and sent.isalnum()


async def test_gemini_does_not_continue_calls_it_did_not_make(tenant: Tenant):
    async with upstream(Answer(body=answer("gemini"))) as fake:
        model = await connect(tenant, "gemini", fake)
        r = await tenant.chat(model, messages=HISTORY, tools=[TOOL])
        assert r.status_code == 400 and "tool calls" in r.text and fake.requests == []
        # Once the user has spoken again, the old calls no longer need a signature.
        later = [*HISTORY, {"role": "assistant", "content": "31C"},
                 {"role": "user", "content": "Thanks"}]  # fmt: skip
        assert (await tenant.chat(model, messages=later, tools=[TOOL])).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"promptFeedback": {"blockReason": "SAFETY"}},
        {"candidates": [{"finishReason": "MALFORMED_FUNCTION_CALL"}]},
        {"candidates": []},
    ],
)
async def test_gemini_answers_without_content(tenant: Tenant, body: Any):
    async with upstream(Answer(body=body)) as fake:
        model = await connect(tenant, "gemini", fake)
        r = await tenant.chat(model)
    assert r.status_code in (400, 502), r.text


@pytest.mark.parametrize("name", COMPATIBLE)
async def test_errors_sent_with_status_200(tenant: Tenant, name: str):
    body = {"error": {"message": "upstream fell over", "code": 502}}
    async with upstream(Answer(body=body)) as fake:
        model = await connect(tenant, name, fake, fallback=True)
        r = await tenant.chat(model)
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    assert (await tenant.request(r))["attempts"][0]["error_class"] == "unavailable"


@pytest.mark.parametrize(
    ("auth", "header", "value"),
    [("api-key", "api-key", KEY), ("x-api-key", "x-api-key", KEY), ("none", None, None)],
)
async def test_custom_endpoint_sign_in(tenant: Tenant, auth: str, header, value):
    async with upstream(Answer(body=answer("openai-compatible"))) as fake:
        key = {} if auth == "none" else {"api_key": KEY}
        body = {"preset": "openai-compatible", "name": "c", "slug": "c", "auth": auth,
                "base_url": f"{fake.url}/custom/v2", **key,
                "models": [{"upstream_id": "house", "provider_model": "org/real@1",
                            "price": {"input_usd_per_mtok": "1", "output_usd_per_mtok": "1"}}],
                "options": {"token_limit": "max_completion_tokens"}}  # fmt: skip
        await tenant.call("POST", "/providers", 201, json=body)
        r = await tenant.chat("c/house")
        assert r.status_code == 200, r.text
    sent = fake.requests[0]
    assert sent["path"] == "/custom/v2/chat/completions"
    assert sent["body"]["model"] == "org/real@1" and "max_completion_tokens" in sent["body"]
    assert "authorization" not in sent["headers"]
    if header:
        assert sent["headers"][header] == value


async def test_azure_puts_filter_results_around_the_answer(tenant: Tenant):
    """The first chunk of a stream has no choice, and a blocked prompt is a 400 of its own kind."""
    first = {"choices": [], "prompt_filter_results": [{"prompt_index": 0,
             "content_filter_results": {"hate": {"filtered": False, "severity": "safe"}}}]}  # fmt: skip
    async with upstream(Answer(body=sse(first) + streamed("azure-openai"))) as fake:
        model = await connect(tenant, "azure-openai", fake)
        r = await tenant.chat(model, stream=True)
        assert text_of(parse(r.text)) == TEXT and "filter_results" not in r.text
    blocked = {"error": {"message": "The response was filtered", "code": "content_filter",
                         "param": "prompt", "status": 400}}  # fmt: skip
    async with upstream(Answer(400, blocked)) as fake:
        await tenant.call("PATCH", f"/providers/{await provider_id(tenant, 'x-azure-openai')}",
                          json={"base_url": fake.url + "/openai/v1"})  # fmt: skip
        await tenant.call("PUT", f"/providers/{await provider_id(tenant, 'x-azure-openai')}"
                          "/credential", json={"api_key": KEY})  # fmt: skip
        r = await tenant.chat(model)
    assert r.status_code == 400
    assert (await tenant.request(r))["attempts"][0]["error_class"] == "content_policy"


async def provider_id(tenant: Tenant, slug: str) -> str:
    return next(p["id"] for p in await tenant.call("GET", "/providers") if p["slug"] == slug)


@pytest.mark.parametrize(
    ("name", "url", "allowed"),
    [
        ("azure-openai", "https://contoso.openai.azure.com/openai/v1/", True),
        ("azure-openai", "https://contoso.services.ai.azure.com/openai/v1", True),
        ("azure-openai", "https://contoso.openai.azure.com", False),
        ("azure-openai", "https://api.openai.com/openai/v1", False),
        ("azure-openai", "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1", False),
        ("bedrock", "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1", True),
        ("bedrock", "https://s3.us-east-1.amazonaws.com/openai/v1", False),
    ],
)
async def test_a_cloud_key_goes_only_to_its_cloud(tenant: Tenant, name: str, url: str, allowed):
    body = {"preset": name, "name": name, "base_url": url, "api_key": KEY, "models": []}
    await tenant.call("POST", "/providers", 201 if allowed else 400, json=body)
