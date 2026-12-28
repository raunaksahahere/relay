"""The Responses API as an upstream, and images in every provider's format.

The upstreams are local fixtures written from the vendors' documentation, see
docs/releases/v0.4.0.md. They show that Relay speaks the format, not that a live service agrees.
"""

import asyncio
import base64
import json
from typing import Any

import httpx
import pytest

from tests.conftest import Tenant, eventually, only_rust
from tests.contract.test_presets import CASES
from tests.contract.test_presets import KEY as PRESET_KEY
from tests.contract.upstream import Answer, Upstream, upstream
from tests.integration.test_gateway import sse as parse
from tests.integration.test_responses import FORMAT, ask, data_url, events, png

pytestmark = [pytest.mark.integration, only_rust]

TEXT = "Héllo 🌍 wörld"
PARAMETERS = {"type": "object", "properties": {"city": {"type": "string"}}}
TOOL = {"type": "function", "name": "get_weather", "parameters": PARAMETERS}
CHAT_TOOL = {"type": "function", "function": {"name": "get_weather", "parameters": PARAMETERS}}
USAGE = {"input_tokens": 90, "output_tokens": 50,
         "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 30},
         "output_tokens_details": {"reasoning_tokens": 30}, "total_tokens": 140}  # fmt: skip
THOUGHT = {"type": "reasoning", "id": "rs_up", "summary": [], "encrypted_content": "gAAA.x-y_z=="}
SAID = {"type": "message", "id": "msg_up", "role": "assistant", "status": "completed",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": TEXT, "annotations": []}]}  # fmt: skip


def called(n: int, city: str) -> dict[str, Any]:
    return {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "status": "completed",
            "name": "get_weather", "arguments": json.dumps({"city": city})}  # fmt: skip


def whole(*output: Any, status: str = "completed", **extra: Any) -> dict[str, Any]:
    return {"id": "resp_up", "object": "response", "created_at": 1, "status": status,
            "model": "fixture-1", "output": list(output), "error": None,
            "incomplete_details": None, "usage": USAGE, **extra}  # fmt: skip


def wire(*found: dict[str, Any], newline: str = "\n") -> bytes:
    """Events as the API sends them: named, numbered, and without [DONE]."""
    out = ""
    for n, event in enumerate(found):
        data = json.dumps({**event, "sequence_number": n}, ensure_ascii=False)
        out += f"event: {event['type']}{newline}data: {data}{newline}{newline}"
    return out.encode()


def started(*items: tuple[int, dict[str, Any]]) -> list[dict[str, Any]]:
    head = [{"type": f"response.{k}", "response": whole(status="in_progress", usage=None)}
            for k in ("created", "in_progress")]  # fmt: skip
    return head + [
        {"type": "response.output_item.added", "output_index": i, "item": x} for i, x in items
    ]


def ended(kind: str = "completed", **extra: Any) -> dict[str, Any]:
    return {"type": f"response.{kind}", "response": whole(status=kind, **extra)}


def text_events(index: int, pieces: list[str]) -> list[dict[str, Any]]:
    at = {"output_index": index, "content_index": 0, "item_id": "msg_up"}
    return [
        {"type": "response.content_part.added", **at, "part": {"type": "output_text", "text": ""}},
        *({"type": "response.output_text.delta", **at, "delta": p} for p in pieces),
        {"type": "response.output_text.done", **at, "text": "".join(pieces)},
        {"type": "response.output_item.done", "output_index": index, "item": SAID},
    ]


async def connect(t: Tenant, fake: Upstream, *, fallback: bool = False, **changes: Any) -> str:
    provider = t.providers["openai"]
    path = f"/providers/{provider['id']}"
    await t.call("PATCH", path, json={"base_url": fake.url})
    await t.call("PUT", f"{path}/credential", json={"api_key": "sk-disposable-fixture-0002"})
    await t.call("PATCH", path, json={"enabled": True})
    model = {
        "upstream_id": "fixture-1", "context_window": 1_000_000, "max_output_tokens": 4096,
        "price": {"input_usd_per_mtok": "3", "output_usd_per_mtok": "9"},
        "supports_responses": True, "supports_responses_tools": True, "supports_vision": True,
        "supports_json_mode": True, "supports_json_schema": True, "supports_strict": True,
        "supports_temperature": True, "supports_tools": False,
        "reasoning_efforts": ["none", "low", "high"],
        "image_rule": {"method": "patches", "size": 32, "max": 100, "details": ["low", "high"]},
        **changes,
    }  # fmt: skip
    await t.call("POST", f"{path}/models", 201, json=model)
    await t.load_providers()
    if fallback:
        await t.policy(models=["fixture-1", "sim-claude-small"], strategy="priority",
                       max_retries=1, attempt_timeout_ms=700, deadline_ms=5000)  # fmt: skip
        return "relay/auto"
    return "openai/fixture-1"


async def test_request_and_answer(tenant: Tenant):
    answer = Answer(body=whole(THOUGHT, SAID, called(1, "Pune"), called(2, "Oslo")), split=9)
    async with upstream(answer) as fake:
        model = await connect(tenant, fake)
        image = data_url(png())
        first = await ask(
            tenant, model, instructions="Be brief", reasoning={"effort": "high"},
            tools=[TOOL], tool_choice={"type": "function", "name": "get_weather"},
            parallel_tool_calls=True, text=FORMAT,
            input=[{"role": "developer", "content": "Rules"},
                   {"role": "user", "content": [
                       {"type": "input_text", "text": "a"},
                       {"type": "input_image", "image_url": image, "detail": "low"},
                       {"type": "input_text", "text": "b"}]}],
        )  # fmt: skip
        assert first.status_code == 200, first.text
        (sent,) = fake.requests
        assert sent["path"] == "/v1/responses"
        assert sent["body"] == {
            "model": "fixture-1", "store": False, "max_output_tokens": 300,
            "instructions": "Be brief", "reasoning": {"effort": "high"},
            "tools": [TOOL], "tool_choice": {"type": "function", "name": "get_weather"},
            "parallel_tool_calls": True, "text": FORMAT,
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "Rules"}]},
                {"type": "message", "role": "user", "content": [
                    {"type": "input_text", "text": "a"},
                    {"type": "input_image", "image_url": image, "detail": "low"},
                    {"type": "input_text", "text": "b"}]},
            ],
        }  # fmt: skip
        body = first.json()
        kinds = [i["type"] for i in body["output"]]
        assert kinds == ["reasoning", "message", "function_call", "function_call"]
        assert body["output"][1]["phase"] == "final_answer"
        assert body["output"][0]["encrypted_content"] != THOUGHT["encrypted_content"]
        assert body["usage"] == USAGE
        detail = await tenant.request(first)
        assert detail["output_tokens"] == 50 and detail["params"]["reasoning_tokens"] == 30
        assert detail["ledger"][0]["output_tokens"] == 50  # reasoning is not added again
        # 60 tokens at $3, the 30 written to the cache at $3.75, 50 at $9: 742.5
        assert detail["ledger"][0]["cost_micro"] == 743
        # Everything goes back, and the provider gets its own reasoning as it wrote it.
        again = [{"role": "user", "content": "go"}, *body["output"],
                 {"type": "function_call_output", "call_id": "call_2", "output": "rain"},
                 {"type": "function_call_output", "call_id": "call_1", "output": "sun"}]  # fmt: skip
        assert (await ask(tenant, model, input=again, tools=[TOOL])).status_code == 200
    back = fake.requests[1]["body"]["input"]
    assert [i["type"] for i in back] == [
        "message", "reasoning", "message", "function_call", "function_call",
        "function_call_output", "function_call_output"]  # fmt: skip
    assert back[1] == THOUGHT and back[2]["phase"] == "final_answer"
    assert back[3] == {k: v for k, v in called(1, "Pune").items() if k not in ("id", "status")}
    assert back[5] == {"type": "function_call_output", "call_id": "call_2", "output": "rain"}


@pytest.mark.parametrize("split", [1, 7, 4096])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
async def test_stream_in_any_pieces(tenant: Tenant, split: int, newline: str):
    """Two calls whose arguments arrive interleaved, characters cut in half, either line end."""
    calls = [{**called(n, ""), "arguments": "", "status": "in_progress"} for n in (1, 2)]
    parts = [(2, '{"ci'), (3, '{"city": "Ø'), (2, 'ty": "P'), (3, 'slo"}'), (2, 'une"}')]
    body = wire(
        *started((0, {**THOUGHT, "encrypted_content": ""})),
        {"type": "response.output_item.done", "output_index": 0, "item": THOUGHT},
        {"type": "response.output_item.added", "output_index": 1, "item": {**SAID, "content": []}},
        *text_events(1, [TEXT[:3], TEXT[3:8], TEXT[8:]]),
        *({"type": "response.output_item.added", "output_index": n + 2, "item": c}
          for n, c in enumerate(calls)),
        *({"type": "response.function_call_arguments.delta", "output_index": i, "delta": d}
          for i, d in parts),
        {"type": "response.output_item.done", "output_index": 2, "item": called(1, "Pune")},
        {"type": "response.output_item.done", "output_index": 3,
         "item": {**called(2, ""), "arguments": '{"city": "Øslo"}'}},
        ended(),
        newline=newline,
    )  # fmt: skip
    async with upstream(Answer(body=body, split=split)) as fake:
        r = await ask(tenant, await connect(tenant, fake), stream=True, tools=[TOOL])
        assert fake.requests[0]["body"]["stream"] is True
    found = events(r.text)
    final = found[-1]["response"]
    assert found[-1]["type"] == "response.completed", r.text
    assert final["output"][1]["content"][0]["text"] == TEXT
    assert [json.loads(i["arguments"]) for i in final["output"][2:]] == [
        {"city": "Pune"}, {"city": "Øslo"}]  # fmt: skip
    for index, item in enumerate(final["output"]):
        mine = [e for e in found if e.get("output_index") == index]
        assert mine[0]["type"] == "response.output_item.added"
        assert mine[-1]["type"] == "response.output_item.done" and mine[-1]["item"] == item
        assert {e.get("item_id", item["id"]) for e in mine} == {item["id"]}
        if item["type"] == "function_call":
            assert "".join(e.get("delta", "") for e in mine) == item["arguments"]
    detail = await tenant.request(r)
    assert (detail["status"], detail["cost_status"]) == ("success", "metered")
    assert len(detail["ledger"]) == 1


@pytest.mark.parametrize(
    ("stream", "refusal"), [(False, False), (False, True), (True, False), (True, True)]
)
async def test_refusals_and_unfinished_answers(tenant: Tenant, stream: bool, refusal: bool):
    part = {"type": "refusal", "refusal": "I can't"}
    if refusal:
        item = {**SAID, "content": [part]}
        delta = {"type": "response.refusal.delta", "output_index": 0, "delta": "I can't"}
        last, body = ended(), whole(item)
    else:
        cut = {"incomplete_details": {"reason": "max_output_tokens"}}
        item = {**SAID, "status": "incomplete"}
        delta = {"type": "response.output_text.delta", "output_index": 0, "delta": TEXT}
        last, body = ended("incomplete", **cut), whole(item, status="incomplete", **cut)
    answer = wire(*started((0, {**SAID, "content": []})), delta, last) if stream else body
    async with upstream(Answer(body=answer)) as fake:
        model = await connect(tenant, fake)
        r = await ask(tenant, model, stream=stream, text=FORMAT)
        c = await tenant.chat(model, tools=[CHAT_TOOL], stream=stream)
    assert r.status_code == 200, r.text
    done = events(r.text)[-1]["response"] if stream else r.json()
    assert done["status"] == ("completed" if refusal else "incomplete")
    assert done["output"][0]["content"][0]["type"] == ("refusal" if refusal else "output_text")
    if stream:
        choices = [x for e in parse(c.text)[:-1] for x in e["choices"]]
        assert choices[-1]["finish_reason"] == ("content_filter" if refusal else "length")
    else:
        assert c.json()["choices"][0]["finish_reason"] == (
            "content_filter" if refusal else "length"
        )


@pytest.mark.parametrize("stream", [False, True])
async def test_broken_json_is_not_passed_off_as_valid(tenant: Tenant, stream: bool):
    item = {**SAID, "content": [{"type": "output_text", "text": '{"name": '}]}
    body: Any = whole(item)
    if stream:
        body = wire(*started((0, {**SAID, "content": []})), *text_events(0, ['{"name": ']), ended())
    async with upstream(Answer(body=body)) as fake:
        r = await ask(tenant, await connect(tenant, fake), stream=stream, text=FORMAT)
        assert len(fake.requests) == 1
    if stream:
        assert events(r.text)[-1]["type"] == "response.failed"
    else:
        assert (r.status_code, r.json()["error"]["code"]) == (502, "invalid_structured_output")
    detail = await tenant.request(r)
    assert detail["status"] == "error" and detail["error_code"] == "invalid_structured_output"
    assert detail["ledger"][0]["output_tokens"] == 50  # the provider did answer, and charges


FAILED = {"code": "server_error", "message": "boom"}
BEFORE = {
    "nothing": Answer(body=b""),
    "http 500": Answer(500, {"error": FAILED}),
    "created only": Answer(body=wire(*started())),
    "failed": Answer(body=wire(*started(), ended("failed", error=FAILED, usage=None))),
    "error event": Answer(body=wire({"type": "error", **FAILED, "param": None})),
    "cut": Answer(body=wire(*started()), then="cut"),
}


@pytest.mark.parametrize("name", BEFORE)
async def test_another_provider_takes_over_before_the_first_item(tenant: Tenant, name: str):
    async with upstream(BEFORE[name]) as fake:
        r = await ask(tenant, await connect(tenant, fake, fallback=True), stream=True)
    assert r.headers["x-relay-provider"] == "anthropic-sim", r.text
    found = events(r.text)
    assert [e["type"] for e in found].count("response.created") == 1
    assert found[-1]["type"] == "response.completed"
    ledger = (await tenant.request(r))["ledger"]
    assert len([e for e in ledger if e["output_tokens"]]) == 1


HALF = {**called(1, ""), "arguments": "", "status": "in_progress"}
AFTER = {
    "after an item": started((0, {**SAID, "content": []})),
    "after text": [*started((0, {**SAID, "content": []})), *text_events(0, [TEXT])[:2]],
    "inside arguments": [
        *started((0, HALF)),
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"ci'},
    ],
}


@pytest.mark.parametrize("name", AFTER)
@pytest.mark.parametrize("how", ["end", "cut", "hang", "failed"])
async def test_one_coherent_stream_after_the_first_item(tenant: Tenant, name: str, how: str):
    last = [ended("failed", error=FAILED, usage=None)] if how == "failed" else []
    then = "end" if how == "failed" else how
    async with upstream(Answer(body=wire(*AFTER[name], *last), then=then)) as fake:
        model = await connect(tenant, fake, fallback=True)
        r = await ask(tenant, model, stream=True, tools=[TOOL])
        assert len(fake.requests) == 1
    found = events(r.text)
    kinds = [e["type"] for e in found]
    assert kinds.count("response.created") == 1 and kinds[-1] == "response.failed"
    final = found[-1]["response"]
    assert (final["status"], final["error"]["code"]) == ("failed", "server_error")
    (item,) = final["output"]
    assert item["status"] == "incomplete" and item == found[-2]["item"]
    detail = await tenant.request(r)
    assert detail["status"] == "interrupted"
    assert len(detail["attempts"]) == 1 and len(detail["ledger"]) == 1


async def test_client_that_leaves_stops_the_provider(tenant: Tenant, gateway: str):
    body = wire(*AFTER["after text"])
    async with upstream(Answer(body=body, then="hang")) as fake:
        model = await connect(tenant, fake)
        async with (
            httpx.AsyncClient() as http,
            http.stream("POST", f"{gateway}/v1/responses", headers={
                "Authorization": f"Bearer {tenant.key}"},
                json={"model": model, "input": "x", "stream": True}) as r,
        ):  # fmt: skip
            request_id = r.headers["x-relay-request-id"]
            async for line in r.aiter_lines():
                if "output_text.delta" in line:
                    break
        await asyncio.wait_for(fake.hung_up.wait(), 0.8)

    async def detail() -> dict[str, Any]:
        return await tenant.call("GET", f"/requests/{request_id}")

    done = await eventually(detail, lambda d: d["status"] != "in_progress")
    assert done["status"] == "cancelled" and len(done["ledger"]) == 1


async def test_chat_over_the_responses_api_loses_nothing(tenant: Tenant):
    """A model whose tools work only there, used by an ordinary Chat Completions client."""
    asked: list[Any] = [{"role": "system", "content": "Rules"}, {"role": "user", "content": "go"}]
    answers = (Answer(body=whole(THOUGHT, called(1, "Pune"))), Answer(body=whole(SAID)))
    async with upstream(*answers) as fake:
        model = await connect(tenant, fake)
        first = await tenant.chat(model, messages=asked, tools=[CHAT_TOOL], temperature=0.5)
        message = first.json()["choices"][0]["message"]
        call = message["tool_calls"][0]
        assert call["id"] == "call_1" and "relay" in call["extra_content"]
        asked += [message, {"role": "tool", "tool_call_id": "call_1", "content": "sun"}]
        second = await tenant.chat(model, messages=asked, tools=[CHAT_TOOL])
        assert second.json()["choices"][0]["message"]["content"] == TEXT
        await tenant.chat(model, messages=[{"role": "user", "content": "go"}])
        assert fake.requests[2]["path"] == "/v1/chat/completions"  # without tools, as before
    one, two = fake.requests[0], fake.requests[1]
    assert one["path"] == two["path"] == "/v1/responses"
    assert one["body"]["tools"] == [{**TOOL, "strict": False}]
    # A temperature is only accepted with reasoning off.
    assert one["body"]["reasoning"] == {"effort": "none"} and one["body"]["temperature"] == 0.5
    assert two["body"]["input"][2:] == [
        THOUGHT,
        {"type": "function_call", "call_id": "call_1", "name": "get_weather",
         "arguments": '{"city": "Pune"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "sun"},
    ]  # fmt: skip


async def test_unreadable_reasoning_and_other_error_codes(tenant: Tenant):
    error = {"code": "invalid_encrypted_content", "message": "cannot decrypt"}
    async with upstream(Answer(400, {"error": error})) as fake:
        r = await ask(tenant, await connect(tenant, fake, fallback=True))
        assert len(fake.requests) == 1
    assert r.status_code == 400


async def test_a_deployment_without_the_api_is_translated(tenant: Tenant):
    ok = {"choices": [{"message": {"content": TEXT}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 9, "completion_tokens": 5}}  # fmt: skip
    async with upstream(Answer(body=ok)) as fake:
        model = await connect(tenant, fake, supports_responses=False)
        r = await ask(tenant, model, instructions="Rules")
        assert r.headers["x-relay-upstream-api"] == "chat"
        assert r.json()["output"][0]["content"][0]["text"] == TEXT
        refused = await ask(tenant, model, reasoning={"effort": "high"})
        assert refused.status_code == 400
    (sent,) = fake.requests
    assert sent["path"] == "/v1/chat/completions"
    assert [m["role"] for m in sent["body"]["messages"]] == ["system", "user"]


# --- images ------------------------------------------------------------------

RAW = png(40, 30)
B64 = base64.b64encode(RAW).decode()
RULE = {"method": "fixed", "tokens": 1000}


def ordered_parts() -> list[dict[str, Any]]:
    image = {"type": "input_image", "image_url": data_url(RAW)}
    return [{"type": "input_text", "text": "first"}, image,
            {"type": "input_text", "text": "second"}, image]  # fmt: skip


@pytest.mark.parametrize("endpoint", ["chat", "responses"])
@pytest.mark.parametrize("kind", ["openai", "anthropic", "gemini", "ollama"])
async def test_images_in_each_format(tenant: Tenant, kind: str, endpoint: str):
    from tests.contract.test_presets import answer as preset_answer
    from tests.contract.test_upstreams import WHOLE

    body = preset_answer("gemini") if kind == "gemini" else WHOLE[kind]
    async with upstream(Answer(body=body)) as fake:
        model = {"upstream_id": "fixture-1", "context_window": 100_000, "max_output_tokens": 4096,
                 "price": {"input_usd_per_mtok": "3", "output_usd_per_mtok": "9"},
                 "supports_vision": True, "image_rule": RULE}  # fmt: skip
        base = fake.url + (CASES["gemini"].base if kind == "gemini" else "")
        connection: dict[str, Any] = {"preset": kind, "name": kind, "slug": f"eyes-{kind}",
                                      "base_url": base, "models": [model]}  # fmt: skip
        if kind != "ollama":
            connection["api_key"] = PRESET_KEY
        await tenant.call("POST", "/providers", 201, json=connection)
        parts = ordered_parts()[:2] if kind == "ollama" else ordered_parts()
        name = f"eyes-{kind}/fixture-1"
        if endpoint == "responses":
            r = await ask(tenant, name, input=[{"role": "user", "content": parts}])
        else:
            chat = [{"type": "text", "text": p["text"]} if "text" in p else
                    {"type": "image_url", "image_url": {"url": p["image_url"]}}
                    for p in parts]  # fmt: skip
            r = await tenant.chat(name, messages=[{"role": "user", "content": chat}])
        assert r.status_code == 200, r.text
        if kind == "ollama":
            mixed = await ask(tenant, name, input=[{"role": "user", "content": ordered_parts()}])
            assert "order of text" in mixed.json()["error"]["message"]
    (sent,) = fake.requests
    if kind == "openai":
        image: Any = {"type": "image_url",
                      "image_url": {"url": data_url(RAW), "detail": "auto"}}  # fmt: skip
        want: Any = [{"type": "text", "text": "first"}, image,
                     {"type": "text", "text": "second"}, image]  # fmt: skip
        assert sent["body"]["messages"][0]["content"] == want
    elif kind == "anthropic":
        image = {"type": "image",
                 "source": {"type": "base64", "media_type": "image/png", "data": B64}}  # fmt: skip
        want = [{"type": "text", "text": "first"}, image, {"type": "text", "text": "second"}, image]
        assert sent["body"]["messages"][0]["content"] == want
    elif kind == "gemini":
        image = {"inlineData": {"mimeType": "image/png", "data": B64}}
        want = [{"text": "first"}, image, {"text": "second"}, image]
        assert sent["body"]["contents"][0]["parts"] == want
    else:
        assert sent["body"]["messages"][0] == {"role": "user", "content": "first", "images": [B64]}
    params = (await tenant.request(r))["params"]
    assert params["image_count"] == (1 if kind == "ollama" else 2)
    assert params["estimated_image_tokens"] == 1000 * params["image_count"]


async def test_what_a_provider_repeats_is_not_kept(tenant: Tenant, rust: Any):
    """An error message that quotes the request, on the way to the client, the record, the log."""
    secret = base64.b64encode(b"very private pixels " * 20).decode()
    error = {"code": "invalid_image_url", "message": f"bad data:image/png;base64,{B64} or {secret}"}
    for status in (400, 500):
        async with upstream(Answer(status, {"error": error})) as fake:
            if status == 400:
                model = await connect(tenant, fake)
            else:
                path = f"/providers/{tenant.providers['openai']['id']}"
                await tenant.call("PATCH", path, json={"base_url": fake.url})
            content = [{"type": "input_image", "image_url": data_url(RAW)}]
            r = await ask(tenant, model, input=[{"role": "user", "content": content}])
        assert r.status_code >= 400
        seen = r.text + json.dumps(await tenant.request(r)) + rust.output()
        assert B64[:60] not in seen and secret[:60] not in seen


async def test_logged_content_names_the_image_only(tenant: Tenant):
    await tenant.call("PATCH", "", json={"log_content": True})
    parts = ordered_parts()
    r = await ask(tenant, "openai-sim/sim-gpt-small", input=[{"role": "user", "content": parts}])
    detail = await tenant.request(r)
    assert detail["content_logged"] is True
    text = json.dumps(detail)
    assert "[image/png 40x30]" in text and "first" in text
    assert B64[:40] not in text and "base64" not in text


async def test_budgets_count_images_before_they_are_sent(tenant: Tenant):
    async with upstream(Answer(body=whole(SAID))) as fake:
        model = await connect(tenant, fake, image_rule={"method": "fixed", "tokens": 100_000})
        budget = {"name": "small", "period": "daily", "limit_usd": "0.1"}
        await tenant.call("POST", "/budgets", 201, json=budget)
        assert (await ask(tenant, model)).status_code == 200
        content = [{"type": "input_image", "image_url": data_url(RAW)}]
        r = await ask(tenant, model, input=[{"role": "user", "content": content}])
        assert r.status_code == 402, r.text
        assert len(fake.requests) == 1


async def test_a_priced_model_without_a_rule_takes_no_images(tenant: Tenant):
    async with upstream(Answer(body=whole(SAID))) as fake:
        model = await connect(tenant, fake, image_rule=None)
        content = [{"type": "input_image", "image_url": data_url(RAW)}]
        r = await ask(tenant, model, input=[{"role": "user", "content": content}])
        assert r.status_code == 400 and "what an image may cost" in r.text
        assert not fake.requests
