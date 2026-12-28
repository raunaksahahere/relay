"""Native Messages requests against a fixture that speaks Anthropic's documented format."""

import json
from typing import Any

import pytest
from anthropic import AsyncAnthropic

from tests.conftest import Tenant, only_rust
from tests.contract.test_upstreams import connect
from tests.contract.upstream import Answer, upstream
from tests.integration.test_messages import events

pytestmark = [pytest.mark.integration, only_rust]

USAGE = {
    "input_tokens": 100, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 1000,
    "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000},
    "output_tokens": 1,
}  # fmt: skip
# At $3 in and $9 out per million, without a price for cached input:
# 100 + 1000 read, 1000 written at 125%, 2000 at 200%, and 40 out.
COST = 300 + 3000 + 3750 + 12_000 + 360
BLOCKS: list[Any] = [
    {"type": "thinking", "thinking": "Hm", "signature": "c2ln"},
    {"type": "text", "text": "Done"},
    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"z": 1, "a": 2}},
]
STREAM: list[dict[str, Any]] = [
    {"type": "message_start", "message": {
        "id": "msg_up", "type": "message", "role": "assistant", "content": [], "model": "fixture-1",
        "stop_reason": None, "stop_sequence": None, "usage": USAGE}},
    {"type": "content_block_start", "index": 0,
     "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
    {"type": "ping"},
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "thinking_delta", "thinking": "Hm"}},
    {"type": "content_block_delta", "index": 0,
     "delta": {"type": "signature_delta", "signature": "c2ln"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Done"}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2,
     "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}},
    {"type": "content_block_delta", "index": 2,
     "delta": {"type": "input_json_delta", "partial_json": '{"z": 1, "a": 2}'}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
     "usage": {"output_tokens": 40}},
    {"type": "message_stop"},
]  # fmt: skip
ASKED: dict[str, Any] = {
    "max_tokens": 64,
    "system": [{"type": "text", "text": "x-billing: first"},
               {"type": "text", "text": "Rules", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
    "thinking": {"type": "adaptive"},
    "context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]},
    "output_config": {"effort": "high"},
    "metadata": {"user_id": "opaque"},
    "tools": [{"name": "Bash", "input_schema": {"type": "object", "properties": {"z": {}, "a": {}}},
               "defer_loading": False}],
    "messages": [
        {"role": "user", "content": "Go"},
        {"role": "assistant", "content": BLOCKS},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": "no"},
            {"type": "text", "text": "Again", "cache_control": {"type": "ephemeral"}}]},
    ],
}  # fmt: skip
HEADERS = {"anthropic-version": "2023-06-01", "anthropic-beta": "context-management-2025-06-27"}


def sse(items: list[dict[str, Any]]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in items).encode()


async def post(t: Tenant, path: str = "?beta=true", **body: Any):
    return await t.http.post(
        f"/v1/messages{path}",
        json={"model": "relay/auto", **ASKED, **body},
        headers={**HEADERS, "Authorization": f"Bearer {t.key}"},
    )


async def test_the_request_and_the_answer_pass_unchanged(tenant: Tenant):
    body = {"id": "msg_up", "type": "message", "role": "assistant", "model": "fixture-1",
            "content": BLOCKS, "stop_reason": "tool_use", "stop_sequence": None,
            "usage": {**USAGE, "output_tokens": 40}, "something_new": {"kept": True}}  # fmt: skip
    async with upstream(Answer(body=body)) as fake:
        await connect(tenant, "anthropic", fake)
        r = await post(tenant)
    assert r.status_code == 200 and r.json() == body, r.text
    (sent,) = fake.requests
    assert sent["body"] == {"model": "fixture-1", **ASKED, "stream": False}
    # The order of a tool's arguments is part of what thinking signatures and caches cover.
    assert list(sent["body"]["messages"][1]["content"][2]["input"]) == ["z", "a"]
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert sent["headers"]["anthropic-beta"] == HEADERS["anthropic-beta"]
    detail = await tenant.request(r)
    assert detail["ledger"][0]["cost_micro"] == detail["cost_micro"] == COST
    assert detail["input_tokens"] == 4100 and detail["params"]["cache_write_tokens"] == 3000
    assert "Hm" not in json.dumps(detail) and "opaque" not in json.dumps(detail)


async def test_events_pass_unchanged(tenant: Tenant, gateway: str):
    async with upstream(Answer(body=sse(STREAM), split=17)) as fake:
        await connect(tenant, "anthropic", fake)
        r = await post(tenant, stream=True)
        assert events(r.text) == STREAM
        async with AsyncAnthropic(base_url=gateway, api_key=tenant.key, max_retries=0) as sdk:
            async with sdk.messages.stream(
                model="relay/auto", max_tokens=64, thinking={"type": "adaptive"},
                messages=[{"role": "user", "content": "Go"}],
            ) as stream:  # fmt: skip
                final = await stream.get_final_message()
    assert [b.type for b in final.content] == ["thinking", "text", "tool_use"]
    assert final.content[0].signature == "c2ln"  # type: ignore[union-attr]
    detail = await tenant.request(r)
    assert detail["cost_micro"] == COST and detail["cost_status"] == "metered"


async def test_a_broken_stream_is_charged_for_what_is_known(tenant: Tenant):
    """The input was reported, thinking included, before the connection was lost."""
    async with upstream(Answer(body=sse(STREAM[:5]), then="cut")) as fake:
        await connect(tenant, "anthropic", fake)
        r = await post(tenant, stream=True)
        assert len(fake.requests) == 1
    assert [e["type"] for e in events(r.text)][-1] == "error"
    detail = await tenant.request(r)
    assert detail["status"] == "interrupted" and detail["cost_status"] == "estimated"
    assert detail["cost_micro"] == COST - 360 + 9  # "Hm": one estimated output token


async def test_the_providers_wording_survives(tenant: Tenant):
    words = "context_management: Extra inputs are not permitted"
    error = {"type": "error", "error": {"type": "invalid_request_error", "message": words}}
    async with upstream(Answer(status=400, body=error)) as fake:
        await connect(tenant, "anthropic", fake)
        r = await post(tenant)
        assert len(fake.requests) == 1
    assert r.status_code == 400 and r.json()["error"] == error["error"]


async def test_translated_for_openai(tenant: Tenant):
    answer = {
        "choices": [{"message": {"content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "Bash", "arguments": '{"a": 1}'}}]},
            "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 7,
                  "prompt_tokens_details": {"cached_tokens": 20}},
    }  # fmt: skip
    plain = {
        "system": ASKED["system"],
        "tools": [{**ASKED["tools"][0], "description": "Runs"}],
        "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": "Go"},
            {"role": "assistant", "content": BLOCKS[1:]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
                {"type": "text", "text": "Again"}]},
        ],
    }  # fmt: skip
    async with upstream(Answer(body=answer)) as fake:
        await connect(tenant, "openai", fake)
        r = await tenant.http.post(
            "/v1/messages",
            json={"model": "relay/auto", "max_tokens": 64, **plain},
            headers={**HEADERS, "Authorization": f"Bearer {tenant.key}"},
        )
    assert r.status_code == 200, r.text
    (sent,) = fake.requests
    assert [m["role"] for m in sent["body"]["messages"]] == [
        "system", "user", "assistant", "tool", "user",
    ]  # fmt: skip
    assert sent["body"]["tool_choice"] == "required"
    assert sent["body"]["parallel_tool_calls"] is False
    assert "anthropic-beta" not in sent["headers"]
    body = r.json()
    assert body["stop_reason"] == "tool_use" and body["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"a": 1}}
    ]
    assert body["usage"] == {
        "input_tokens": 30, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 20,
        "output_tokens": 7,
    }  # fmt: skip


async def test_the_providers_own_count(tenant: Tenant):
    async with upstream(Answer(body={"input_tokens": 1234})) as fake:
        await connect(tenant, "anthropic", fake)
        body = {k: v for k, v in ASKED.items() if k not in ("max_tokens", "metadata")}
        r = await tenant.http.post(
            "/v1/messages/count_tokens",
            json={"model": "relay/auto", **body},
            headers={**HEADERS, "Authorization": f"Bearer {tenant.key}"},
        )
    assert r.json() == {"input_tokens": 1234} and r.headers["x-relay-token-count"] == "provider"
    (sent,) = fake.requests
    assert sent["path"] == "/v1/messages/count_tokens"
    assert sent["body"] == {"model": "fixture-1", **body}
