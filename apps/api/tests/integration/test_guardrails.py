"""A team's rules on what goes to a model and what comes back, from outside."""

import json

import pytest
from httpx import Response
from sqlalchemy import select

from app.models import GatewayRequest, Guardrail
from app.repositories.config import bump_config
from tests.conftest import Tenant

pytestmark = pytest.mark.integration

MAIL = "ann@example.com"
ASK = [{"role": "user", "content": f"Write to {MAIL} now"}]


@pytest.fixture(autouse=True)
def _rust_only(rust, request):
    if rust is None and "both_engines" not in request.keywords:
        pytest.skip("needs the Rust gateway")


async def rule(t: Tenant, kind: str = "patterns", expect: int = 201, **body) -> str:
    settings = body.pop("settings", {"patterns": ["email"]})
    asked = {
        "name": "r", "kind": kind, "action": "block", "mode": "enforce", "settings": settings,
        **body,
    }  # fmt: skip
    r = await t.call("POST", "/guardrails", expect, json=asked)
    return r["id"] if expect == 201 else r


def code(r: Response) -> str:
    return r.json()["error"]["code"]


def said(r: Response) -> str:
    if not r.headers["content-type"].startswith("text/event-stream"):
        return r.json()["choices"][0]["message"]["content"]
    events = [line[6:] for line in r.text.splitlines() if line.startswith("data: {")]
    parts = [json.loads(e).get("choices") or [{}] for e in events]
    return "".join(p[0].get("delta", {}).get("content") or "" for p in parts)


def outcomes(detail: dict) -> list[tuple[str, str]]:
    return [(g["stage"], g["outcome"]) for g in detail["guardrails"]]


@pytest.mark.both_engines
async def test_an_engine_that_cannot_enforce_a_rule_refuses(tenant: Tenant, rust):
    own = await rule(tenant, mode="preview")
    assert (await tenant.chat(messages=ASK)).status_code == 200
    body = {"name": "r", "kind": "patterns", "action": "block", "settings": {"patterns": ["email"]}}
    await tenant.call("PUT", f"/guardrails/{own}", json={**body, "mode": "enforce"})
    r = await tenant.chat(messages=ASK)
    if rust is None:
        assert r.status_code == 501 and code(r) == "engine_unsupported"
    else:
        assert r.status_code == 400 and code(r) == "guardrail_blocked"
    await tenant.call("DELETE", f"/guardrails/{own}", 204)
    assert (await tenant.chat(messages=ASK)).status_code == 200


@pytest.mark.both_engines
async def test_rules_that_make_no_sense_are_refused(tenant: Tenant):
    for kind, extra in (
        ("patterns", {"settings": {"patterns": []}}),
        ("patterns", {"settings": {"patterns": ["colour"]}}),
        ("patterns", {"settings": {"patterns": ["email"], "words": ["x"]}}),
        ("words", {"settings": {"words": ["  "]}}),
        ("tools", {"settings": {"allowed": ["x"]}, "action": "redact"}),
        ("content", {"settings": {}}),
        ("content", {"settings": {"links": True}}),
        ("regex", {"settings": {"expression": "(a+)+"}}),
    ):
        await rule(tenant, kind, 422, **extra)
    await rule(tenant)
    await rule(tenant, expect=409)


async def test_a_team_has_a_bounded_number_of_rules(tenant: Tenant):
    for i in range(20):
        await rule(tenant, name=f"rule {i}")
    refused = await rule(tenant, name="one more", expect=409)
    assert refused["error"]["code"] == "too_many_rules"
    assert len((await tenant.call("GET", "/guardrails"))["rules"]) == 20


async def test_a_blocked_request_reaches_no_provider_and_leaves_no_text(tenant: Tenant):
    await tenant.call("PATCH", "", json={"log_content": True})
    await rule(tenant, stage="input")
    r = await tenant.chat(messages=ASK)
    assert r.status_code == 400 and code(r) == "guardrail_blocked"
    assert r.json()["error"]["details"]["found"] == {"email": 1}
    seen = await tenant.request(r)
    assert outcomes(seen) == [("input", "blocked")]
    assert seen["attempts"] == [] and seen["cost_micro"] == 0 and seen["status"] == "rejected"
    async with tenant.container.db.sessions() as db:
        row = await db.scalar(select(GatewayRequest).where(GatewayRequest.id == seen["id"]))
        assert row is not None
        assert MAIL not in str({c.key: getattr(row, c.key) for c in row.__table__.columns})
    listed = await tenant.call("GET", "/guardrails")
    assert listed["rules"][0]["seen"] == {"blocked": 1}


async def test_redaction_happens_before_the_provider(tenant: Tenant):
    await tenant.call("PATCH", "", json={"log_content": True})
    await rule(tenant, stage="input", action="redact")
    for stream in (False, True):
        r = await tenant.chat(messages=ASK, stream=stream)
        assert "Write to [EMAIL] now" in said(r) and MAIL not in r.text
        seen = await tenant.request(r)
        assert outcomes(seen) == [("input", "redacted")] and MAIL not in json.dumps(seen)
    # On every other endpoint too, whichever API the provider speaks.
    headers = {"x-api-key": tenant.key, "anthropic-version": "2023-06-01"}
    for model in ("openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"):
        body = {"model": model, "max_tokens": 200, "messages": ASK, "system": f"I am {MAIL}"}
        r = await tenant.http.post("/v1/messages", json=body, headers=headers)
        assert r.status_code == 200 and "[EMAIL]" in r.text and MAIL not in r.text
        assert (await tenant.request(r))["guardrails"][0]["found"] == {"email": 2}
    r = await tenant.http.post(
        "/v1/responses", headers={"Authorization": f"Bearer {tenant.key}"},
        json={"model": "relay/auto", "input": f"Write to {MAIL}"},
    )  # fmt: skip
    assert r.status_code == 200 and "[EMAIL]" in r.text


async def test_embeddings_are_checked(tenant: Tenant):
    await rule(tenant)
    models = [m for p in tenant.providers.values() for m in p["models"] if m["kind"] == "embedding"]
    ref = next(
        f"{p['slug']}/{m['upstream_id']}"
        for p in tenant.providers.values() for m in p["models"] if m == models[0]
    )  # fmt: skip
    r = await tenant.http.post(
        "/v1/embeddings", headers={"Authorization": f"Bearer {tenant.key}"},
        json={"model": ref, "input": ["fine", MAIL]},
    )  # fmt: skip
    assert r.status_code == 400 and code(r) == "guardrail_blocked"


async def test_an_answer_is_held_until_it_was_checked(tenant: Tenant):
    own = await rule(tenant, stage="output", action="redact")
    for stream in (False, True):
        r = await tenant.chat(messages=ASK, stream=stream)
        assert "Write to [EMAIL] now" in said(r) and MAIL not in r.text
        seen = await tenant.request(r)
        assert outcomes(seen) == [("output", "redacted")] and seen["status"] == "success"
    body = {"name": "r", "kind": "patterns", "mode": "enforce", "stage": "output"}
    body |= {"settings": {"patterns": ["email"]}, "action": "block"}
    await tenant.call("PUT", f"/guardrails/{own}", json=body)
    model = "openai-sim/sim-gpt-small"  # which has a price
    plain = await tenant.chat(model, messages=ASK)
    assert plain.status_code == 400 and code(plain) == "guardrail_blocked"
    streamed = await tenant.chat(model, messages=ASK, stream=True)
    assert streamed.status_code == 200 and "guardrail_blocked" in streamed.text
    assert "Write to" not in streamed.text  # nothing of it had been sent
    for r in (plain, streamed):
        seen = await tenant.request(r)
        # The provider did the work, so it is charged.
        assert seen["status"] == "error" and seen["cost_micro"] > 0
        assert outcomes(seen) == [("output", "blocked")] and seen["content"] is None


@pytest.mark.parametrize("model", ["openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"])
async def test_a_messages_stream_is_held_too(tenant: Tenant, model: str):
    await rule(tenant, stage="output", action="redact")
    headers = {"x-api-key": tenant.key, "anthropic-version": "2023-06-01"}
    body = {"model": model, "max_tokens": 200, "messages": ASK, "stream": True}
    r = await tenant.http.post("/v1/messages", json=body, headers=headers)
    kinds = [line[7:] for line in r.text.splitlines() if line.startswith("event: ")]
    assert kinds[0] == "message_start" and kinds[-1] == "message_stop"
    assert "[EMAIL]" in r.text and MAIL not in r.text


async def test_preview_and_flag_change_nothing(tenant: Tenant):
    await rule(tenant, mode="preview")
    await rule(tenant, name="words", kind="words", action="flag", settings={"words": ["write"]})
    await rule(tenant, name="off", mode="off")
    for stream in (False, True):
        r = await tenant.chat(messages=ASK, stream=stream)
        assert MAIL in said(r)
        assert sorted(outcomes(await tenant.request(r))) == [
            ("input", "flagged"), ("input", "would_block"),
            ("output", "flagged"), ("output", "would_block"),
        ]  # fmt: skip
    seen = {g["name"]: g["seen"] for g in (await tenant.call("GET", "/guardrails"))["rules"]}
    assert seen == {"r": {"would_block": 2}, "words": {"flagged": 2}, "off": {}}


async def test_only_listed_tools_can_be_offered(tenant: Tenant):
    await rule(tenant, "tools", settings={"allowed": ["look_up"]})

    def tools(*names: str) -> list[dict]:
        return [{"type": "function", "function": {"name": n, "parameters": {}}} for n in names]

    assert (await tenant.chat(tools=tools("look_up"))).status_code == 200
    r = await tenant.chat(tools=tools("look_up", "delete_all"))
    assert code(r) == "guardrail_blocked"
    assert r.json()["error"]["details"]["found"] == {"tools_not_allowed": 1}
    # A tool of Anthropic's own goes only to its API and is a tool all the same.
    r = await tenant.http.post(
        "/v1/messages", headers={"x-api-key": tenant.key, "anthropic-version": "2023-06-01"},
        json={"model": "anthropic-sim/sim-claude-small", "max_tokens": 9, "messages": ASK,
              "tools": [{"type": "bash_20250124", "name": "bash"}]},
    )  # fmt: skip
    assert r.status_code == 400 and "does not allow the request" in r.text


async def test_cached_answers_are_the_checked_ones(tenant: Tenant):
    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    own = await rule(tenant, stage="output", action="redact")
    first, second = [await tenant.chat(messages=ASK, temperature=0) for _ in range(2)]
    assert second.headers["x-relay-cache"] == "hit"
    assert said(first) == said(second) and "[EMAIL]" in said(second)
    # Without the rule the answer is a new one.
    await tenant.call("DELETE", f"/guardrails/{own}", 204)
    r = await tenant.chat(messages=ASK, temperature=0)
    assert r.headers["x-relay-cache"] == "miss" and MAIL in said(r)


async def test_a_rule_that_cannot_be_read_blocks(tenant: Tenant):
    own = await rule(tenant)
    async with tenant.container.db.tx() as db:
        row = await db.get(Guardrail, own)
        assert row is not None
        row.settings = {"patterns": ["from a later version"]}
        await bump_config(db, tenant.team_id)
    assert code(await tenant.chat()) == "guardrail_blocked"


async def test_trying_a_rule_stores_nothing(tenant: Tenant):
    body = {"kind": "patterns", "action": "redact", "settings": {"patterns": ["email", "card"]}}
    body |= {"sample": f"{MAIL}, 4111 1111 1111 1111, 4111 1111 1111 1112"}
    assert await tenant.call("POST", "/guardrails/try", json=body) == {
        "found": {"email": 1, "card": 1}, "outcome": "redacted",
        "text": "[EMAIL], [CARD], 4111 1111 1111 1112",
    }  # fmt: skip
    body |= {"sample": "nothing"}
    shown = await tenant.call("POST", "/guardrails/try", json=body)
    assert shown == {"found": {}, "outcome": None, "text": "nothing"}
    assert (await tenant.call("GET", "/guardrails"))["rules"] == []
