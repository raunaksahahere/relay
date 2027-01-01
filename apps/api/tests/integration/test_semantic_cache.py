"""The semantic cache through the real gateway: what it reuses, for whom, and what it charges."""

import asyncio
import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from app.models import (
    BudgetPeriod,
    BudgetReservation,
    GatewayRequest,
    SemanticCache,
    UsageLedger,
)
from app.repositories.config import bump_config
from tests.conftest import GatewayProcess, Tenant, eventually, only_rust, sign_up

pytestmark = [pytest.mark.integration, only_rust]
ASK = "How do I reset the password of a shop account?"
AGAIN = "What is the process for resetting the password of a shop account?"
WORDS = "sim-embed-words"
HEADER = "x-relay-semantic-cache"


def embedding(t: Tenant, name: str = WORDS) -> str:
    return next(
        m["id"] for p in t.providers.values() for m in p["models"] if m["upstream_id"] == name
    )


async def allow(t: Tenant, mode: str = "serve", **more: Any) -> str:
    body = {"alias": "relay/auto", "embedding_model_id": embedding(t), "mode": mode,
            "confirm": mode == "serve", "deadline_ms": 5000, **more}  # fmt: skip
    return (await t.call("POST", "/semantic-caches", 201, json=body))["id"]


async def ask(t: Tenant, text: str = ASK, relay: Any = None, **more: Any) -> httpx.Response:
    headers = more.pop("headers", {})
    key = more.pop("key", t.key)
    system = more.pop("system", None)
    messages = [{"role": "system", "content": system}] if system else []
    body = {
        "model": "relay/auto", "messages": [*messages, {"role": "user", "content": text}],
        "temperature": 0, "max_tokens": 200, "relay": {"semantic_cache": True} | (relay or {}),
        **more,
    }  # fmt: skip
    return await t.http.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **headers}, json=body
    )


async def result(t: Tenant, *a: Any, **kw: Any) -> str | None:
    response = await ask(t, *a, **kw)
    assert response.status_code == 200, response.text
    return response.headers.get(HEADER)


async def charges(t: Tenant, response: httpx.Response) -> list[UsageLedger]:
    async with t.container.db.sessions() as db:
        request_id = UUID(response.headers["x-relay-request-id"])
        query = select(UsageLedger).where(UsageLedger.request_id == request_id)
        return list(await db.scalars(query.order_by(UsageLedger.attempt_no)))


async def row(t: Tenant, response: httpx.Response) -> GatewayRequest:
    async with t.container.db.sessions() as db:
        found = await db.get(GatewayRequest, UUID(response.headers["x-relay-request-id"]))
        assert found
        return found


async def shown(t: Tenant) -> dict[str, Any]:
    return (await t.call("GET", "/semantic-caches"))["items"][0]


async def test_it_is_off_until_a_team_and_a_request_both_ask_for_it(ordered: Tenant) -> None:
    assert (await t_list(ordered))["items"] == []
    response = await ask(ordered)
    assert response.headers[HEADER] == "bypass"
    assert (await row(ordered, response)).semantic_reason == "not_enabled_for_model"
    assert [c.attempt_no for c in await charges(ordered, response)] == [1]
    await allow(ordered)
    await result(ordered)
    # Neither saying nothing nor asking for the exact cache is consent.
    await ordered.call("PATCH", "/cache", json={"cache_enabled": True})
    for relay in ({"semantic_cache": False}, {"semantic_cache": False, "cache": "use"}):
        response = await ask(ordered, AGAIN, relay)
        assert HEADER not in response.headers
        assert [c.attempt_no for c in await charges(ordered, response)] in ([1], [])


async def t_list(t: Tenant) -> dict[str, Any]:
    return await t.call("GET", "/semantic-caches")


async def test_a_paraphrase_is_answered_and_only_the_lookup_is_charged(ordered: Tenant) -> None:
    await allow(ordered)
    first = await ask(ordered)
    assert first.headers[HEADER] == "miss"
    lookup, answer = await charges(ordered, first)
    assert (lookup.attempt_no, lookup.model, lookup.cost_status) == (0, WORDS, "metered")
    assert answer.attempt_no == 1 and lookup.cost_micro >= 1
    stored = await row(ordered, first)
    assert stored.cost_micro == lookup.cost_micro + answer.cost_micro
    assert stored.attempt_count == 1 and stored.routing["candidates"] and stored.strategy

    second = await ask(ordered, AGAIN)
    assert second.headers[HEADER] == "hit"
    assert second.headers["x-relay-request-id"] != first.headers["x-relay-request-id"]
    assert second.json()["id"] != first.json()["id"]
    assert second.json()["choices"] == first.json()["choices"]
    only = await charges(ordered, second)
    assert [c.attempt_no for c in only] == [0]
    stored = await row(ordered, second)
    assert stored.status == "success" and stored.cost_micro == only[0].cost_micro
    # Not mixed with what the exact cache saves.
    assert (stored.saved_micro, stored.semantic_saved_micro) == (0, answer.cost_micro)
    assert (await ordered.request(second))["status"] == "success"
    found = (await shown(ordered))["statistics"]
    spent = lookup.cost_micro + only[0].cost_micro
    assert found["results"] == {"miss": 1, "hit": 1} and found["lookups"] == 2
    assert found["lookup_micro"] == spent
    assert found["net_micro"] == answer.cost_micro - spent


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("How do I get a refund?", "Can I not get a refund?"),
        ("How do I enable 2FA?", "How do I disable 2FA?"),
        ("Is 10 GB of storage included?", "Is 100 GB of storage included?"),
        ("Is the shop open on 24 December?", "Is the shop open on 31 December?"),
        ("Can I take ibuprofen with food?", "Can I take aspirin with food?"),
        ("How is shipping to Austria?", "How is shipping to Australia?"),
        ("How do I move from MySQL to Postgres?", "How do I move from Postgres to MySQL?"),
    ],
)
async def test_near_matches_that_ask_something_else_are_not_answered(
    ordered: Tenant, a: str, b: str
) -> None:
    # Everything that the smallest threshold lets through still has to pass the words.
    await allow(ordered, threshold=0.8)
    assert await result(ordered, a) == "miss"
    assert await result(ordered, b) in ("abstain", "miss")
    assert await result(ordered, a) == "hit"


async def test_observing_never_changes_an_answer(ordered: Tenant) -> None:
    await allow(ordered, "observe")
    await result(ordered)
    response = await ask(ordered, AGAIN)
    assert response.headers[HEADER] == "would_hit"
    assert [c.attempt_no for c in await charges(ordered, response)] == [0, 1]
    found = await shown(ordered)
    assert found["statistics"]["saved_micro"] == 0
    assert found["statistics"]["would_have_saved_micro"] > 0
    assert found["statistics"]["net_micro"] < 0  # looking was paid for and nothing was saved
    found_costs = await ordered.call("GET", "/costs/recommendations")
    kinds = [i["kind"] for i in found_costs["items"]]
    assert "semantic_cache" not in kinds  # one match is worth too little to advise anything
    evidence = found["evidence"]
    assert (evidence["lookups"], evidence["matches"], evidence["enough"]) == (2, 1, False)
    assert evidence["same_words"] + evidence["different_words"] == 1


async def test_what_is_not_a_plain_public_question_is_not_looked_up(ordered: Tenant) -> None:
    await allow(ordered)
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    turns = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    for reason, more in (
        ("bypassed_by_request", {"relay": {"cache": "bypass"}}),
        ("streaming", {"stream": True}),
        ("not_deterministic", {"temperature": 0.3}),
        ("not_deterministic", {"temperature": None}),
        ("tools_or_format", {"tools": [tool]}),
        ("tools_or_format", {"response_format": {"type": "json_object"}}),
        ("not_single_turn", {"messages": [*turns, {"role": "user", "content": ASK}]}),
        ("session", {"headers": {"X-Relay-Session-Id": "s1"}}),
        ("personal", {"text": "Where is my parcel?"}),
        ("time_dependent", {"text": "Is the shop open today?"}),
        ("language", {"text": "Où est le magasin à Paris ?"}),
    ):
        response = await ask(ordered, **more)
        assert response.status_code == 200, response.text
        stored = await row(ordered, response)
        assert (stored.semantic_status, stored.semantic_reason) == ("bypass", reason)
        assert 0 not in [c.attempt_no for c in await charges(ordered, response)]
    assert (await shown(ordered))["entries"] == 0


async def test_answers_stay_with_the_key_the_user_and_the_instructions(ordered: Tenant) -> None:
    await allow(ordered)
    other = (await ordered.new_key())["key"]
    eu = {"X-Relay-End-User": "ann"}
    assert await result(ordered, headers=eu) == "miss"
    assert await result(ordered, AGAIN, headers=eu) == "hit"
    for change in (
        {}, {"headers": {"X-Relay-End-User": "bob"}}, {"headers": eu, "key": other},
        {"headers": {**eu, "X-Relay-Project": "p"}}, {"headers": eu, "system": "Be brief."},
        {"headers": eu, "max_tokens": 201}, {"headers": eu, "stop": ["x"]},
        {"headers": eu, "relay": {"strategy": "lowest_cost"}},
    ):  # fmt: skip
        assert await result(ordered, AGAIN, **change) == "miss", change


async def test_a_wider_scope_still_separates_rights_and_teams(
    ordered: Tenant, app: FastAPI
) -> None:
    await allow(ordered, scope="team")
    same = (await ordered.new_key())["key"]
    less = (await ordered.new_key(allowed_models=["relay/auto"]))["key"]
    # An answer that a key with fewer rights brought in is not given to one with more.
    assert await result(ordered, key=less) == "miss"
    assert await result(ordered, AGAIN) == "miss"
    assert await result(ordered, AGAIN, key=same) == "hit"
    stranger = await sign_up(app)
    stranger.key = (await stranger.new_key())["key"]
    await stranger.load_providers()
    await allow(stranger, scope="team")
    assert await result(stranger, AGAIN) == "miss"
    await stranger.http.aclose()


async def test_a_project_is_the_one_of_the_key_not_of_a_header(ordered: Tenant) -> None:
    await allow(ordered, scope="project")
    response = await ask(ordered, headers={"X-Relay-Project": "shop"})
    assert (await row(ordered, response)).semantic_reason == "key_without_project"


async def test_changes_and_revocation_leave_nothing_to_find(ordered: Tenant) -> None:
    cache = await allow(ordered, scope="team")
    seeder = await ordered.new_key()
    assert await result(ordered, key=seeder["key"]) == "miss"
    assert await result(ordered, AGAIN) == "hit"
    await ordered.call("DELETE", f"/keys/{seeder['id']}", 204)
    assert await result(ordered, AGAIN) == "miss"
    assert await result(ordered) == "hit"
    await ordered.policy(models=["sim-claude-small"])
    response = await ask(ordered)
    assert response.headers[HEADER] == "miss"
    assert response.headers["x-relay-provider"] == "anthropic-sim"
    removed = await ordered.call("POST", f"/semantic-caches/{cache}/purge", json={})
    assert removed["removed"] >= 1
    assert await result(ordered) == "miss"


async def test_a_model_that_may_not_be_used_now_does_not_speak_from_the_cache(
    ordered: Tenant,
) -> None:
    await allow(ordered)
    await ordered.policy(models=["sim-claude-small", "sim-llama"])
    assert await result(ordered) == "miss"
    assert await result(ordered, AGAIN) == "hit"
    await ordered.fault("anthropic-sim", "http_500")
    for _ in range(12):  # opens its circuit
        await ordered.chat("anthropic-sim/sim-claude-small")
    response = await ask(ordered, AGAIN)
    stored = await row(ordered, response)
    assert (stored.semantic_status, stored.semantic_reason) == (
        "abstain", "model_not_eligible_now",
    )  # fmt: skip
    assert stored.provider == "ollama-sim"


async def test_a_failing_or_slow_lookup_costs_time_and_money_but_no_answer(
    ordered: Tenant,
) -> None:
    await allow(ordered, deadline_ms=60)
    # Answers come from another provider than embeddings, which alone is slow.
    await ordered.policy(models=["sim-claude-small"])
    await ordered.fault("openai-sim", None, latency_ms=2000)
    slow = await ask(ordered)
    assert slow.status_code == 200
    assert (await row(ordered, slow)).semantic_reason == "embedding_too_slow"
    lookup, answer = await charges(ordered, slow)
    # It may have been billed, so all that was held is charged and marked as unknown.
    assert (lookup.cost_status, lookup.cost_micro) == ("unknown", lookup.estimated_micro)
    assert answer.cost_status == "metered"
    await ordered.fault("openai-sim", "invalid_credentials")
    failed = await ask(ordered)
    assert failed.status_code == 200
    assert (await row(ordered, failed)).semantic_reason == "embedding_failed"
    assert [c.attempt_no for c in await charges(ordered, failed)] == [1]


async def test_budgets_hold_and_reconcile_with_lookups(ordered: Tenant) -> None:
    await allow(ordered)
    await ordered.call("POST", "/budgets", 201, json={
        "name": "all", "period": "monthly", "limit_usd": "10", "hard_limit": True})  # fmt: skip
    answers = await asyncio.gather(*(ask(ordered, f"{ASK} Size {i}") for i in range(6)))
    answers += [await ask(ordered, f"{ASK} Size {i}") for i in range(3)]
    assert [a.headers[HEADER] for a in answers[6:]] == ["hit"] * 3
    async with ordered.container.db.sessions() as db:
        ledger = list(
            await db.scalars(select(UsageLedger).where(UsageLedger.team_id == ordered.team_id))
        )
        periods = list(await db.scalars(select(BudgetPeriod)))
        mine = [p for p in periods if p.spent_micro == sum(e.cost_micro for e in ledger)]
        assert mine and mine[0].reserved_micro == 0
        requests = await db.scalars(
            select(GatewayRequest).where(GatewayRequest.team_id == ordered.team_id)
        )
        assert sum(r.cost_micro for r in requests) == sum(e.cost_micro for e in ledger)
        holds = select(BudgetReservation).where(BudgetReservation.budget_period_id == mine[0].id)
        assert {h.status for h in await db.scalars(holds)} == {"settled"}
    assert len(ledger) == 6 * 2 + 3 and len({(e.request_id, e.attempt_no) for e in ledger}) == 15


async def test_guardrails_come_first_and_their_findings_are_not_kept(ordered: Tenant) -> None:
    await allow(ordered)
    await ordered.call("POST", "/guardrails", 201, json={
        "name": "no shop", "kind": "words", "stage": "input", "action": "block",
        "mode": "enforce", "settings": {"words": ["shop"]}})  # fmt: skip
    refused = await ask(ordered)
    assert refused.status_code == 400
    assert await charges(ordered, refused) == []
    assert (await shown(ordered))["entries"] == 0


async def test_only_numbers_and_the_answer_are_stored(ordered: Tenant) -> None:
    cache = await allow(ordered, max_entries=2)
    question = "How do I get a refund for zebrafinch slippers?"
    response = await ask(ordered, question)
    redis = ordered.container.redis
    member = (await redis.zrange(f"sem:r:{cache}", 0, -1))[0]
    partition = member.split("|")[4]
    assert "zebrafinch" not in member
    kept = json.loads(next(iter((await redis.hgetall(f"sem:a:{partition}")).values())))
    # The question is not kept. An answer may repeat it, as the simulated one does.
    assert set(kept) == {"text", "provider", "model", "model_id", "input_tokens",
                         "output_tokens", "cost_micro"}  # fmt: skip
    assert kept["text"] == response.json()["choices"][0]["message"]["content"]
    assert 0 < await redis.pttl(f"sem:v:{partition}") <= 3_600_000
    stored = await row(ordered, response)
    said = json.dumps([stored.timeline, stored.params, stored.routing])
    assert "zebrafinch" not in said and stored.content is None
    for i in range(3):
        await ask(ordered, f"{ASK} Size {i}")
    assert (await shown(ordered))["entries"] == 2  # the oldest made room


async def test_serving_has_to_be_confirmed_and_again_when_it_gets_riskier(
    tenant: Tenant,
) -> None:
    body = {"alias": "relay/auto", "embedding_model_id": embedding(tenant)}
    await tenant.call("POST", "/semantic-caches", 400, json={**body, "mode": "serve"})
    chat = next(m["id"] for m in tenant.providers["openai-sim"]["models"] if m["kind"] == "chat")
    await tenant.call("POST", "/semantic-caches", 400, json={**body, "embedding_model_id": chat})
    cache = (await tenant.call("POST", "/semantic-caches", 201, json=body))["id"]
    assert (await shown(tenant))["mode"] == "off"

    async def change(**more: Any) -> str:
        return (await tenant.call("PATCH", f"/semantic-caches/{cache}", json=more))["mode"]

    assert await change(mode="serve", confirm=True) == "serve"
    assert await change(threshold=0.97, ttl_seconds=600) == "serve"
    for riskier in (
        {"threshold": 0.9}, {"margin": 0.0}, {"scope": "team"},
        {"embedding_model_id": embedding(tenant, "sim-embed")},
    ):  # fmt: skip
        assert await change(**riskier) == "observe", riskier
        assert await change(mode="serve", confirm=True) == "serve"
    await tenant.call("PATCH", f"/semantic-caches/{cache}", 422, json={"threshold": 0.5})
    assert await change(protected_terms=["Basic", "Pro"]) == "serve"
    assert await change(protected_terms=["Pro"]) == "observe"
    # Most matches without the subject words were wrong, so they can be looked at, not served.
    assert await change(mode="serve", confirm=True) == "serve"
    assert await change(same_subject=False) == "observe"
    for more in ({}, {"same_subject": False}):
        asked = {"mode": "serve", "confirm": True, **more}
        refused = await tenant.call("PATCH", f"/semantic-caches/{cache}", 400, json=asked)
        assert refused["error"]["param"] == "same_subject"
    assert await change(mode="serve", confirm=True, same_subject=True) == "serve"


async def test_the_gateway_compares_subjects_whenever_it_serves(ordered: Tenant) -> None:
    """Also if a row says otherwise, which the API refuses to write."""
    cache = await allow(ordered, threshold=0.8)
    async with ordered.container.db.tx() as db:
        await db.execute(
            update(SemanticCache).where(SemanticCache.id == UUID(cache)).values(same_subject=False)
        )
        await bump_config(db, ordered.team_id)
    assert await result(ordered, "Can I take ibuprofen with food?") == "miss"
    assert await result(ordered, "Can I take aspirin with food?") in ("abstain", "miss")


async def test_stopping_is_immediate_and_empties_the_store(ordered: Tenant) -> None:
    cache = await allow(ordered)
    await result(ordered)
    assert await result(ordered, AGAIN) == "hit"
    assert (await ordered.call("POST", "/semantic-caches/stop"))["removed"] == 1
    assert await result(ordered, AGAIN) == "bypass"
    assert not await ordered.container.redis.exists(f"sem:r:{cache}")


async def test_one_end_users_answers_can_be_removed(ordered: Tenant) -> None:
    cache = await allow(ordered)
    ann, bob = ({"headers": {"X-Relay-End-User": u}} for u in ("ann", "bob"))
    for who in (ann, bob):
        assert await result(ordered, **who) == "miss"
    removed = await ordered.call(
        "POST", f"/semantic-caches/{cache}/purge", json={"end_user": "ann"}
    )
    assert removed == {"removed": 1}
    assert await result(ordered, AGAIN, **ann) == "miss"
    assert await result(ordered, AGAIN, **bob) == "hit"


async def test_worthwhile_matches_become_a_recommendation(
    ordered: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await allow(ordered, "observe")
    await result(ordered)
    response = await ask(ordered, AGAIN)
    async with ordered.container.db.tx() as db:
        found = await db.get(GatewayRequest, UUID(response.headers["x-relay-request-id"]))
        assert found
        found.semantic_saved_micro = 50_000_000
    items = (await ordered.call("GET", "/costs/recommendations"))["items"]
    # Whatever it is worth: one match says nothing about wrong answers.
    assert "semantic_cache" not in {i["kind"] for i in items}
    monkeypatch.setattr("app.services.costs.ENOUGH", 1)
    items = (await ordered.call("GET", "/costs/recommendations"))["items"]
    one = next(i for i in items if i["kind"] == "semantic_cache")
    lookups = (await shown(ordered))["statistics"]["lookup_micro"]
    assert one["scope"] == {"alias": "relay/auto"} and lookups > 0
    assert one["benefit_micro"] == 50_000_000 - lookups  # the lookups are paid for too
    assert {"experimental", "observe_mode"} <= set(one["notes"])


async def test_looking_that_costs_more_than_it_finds_is_advised_against(ordered: Tenant) -> None:
    await allow(ordered, "observe")
    first, second = await ask(ordered), await ask(ordered, AGAIN)
    assert second.headers[HEADER] == "would_hit"
    async with ordered.container.db.tx() as db:
        for response in (first, second):
            request_id = UUID(response.headers["x-relay-request-id"])
            lookup = (UsageLedger.request_id == request_id, UsageLedger.attempt_no == 0)
            await db.execute(update(UsageLedger).where(*lookup).values(cost_micro=40_000))
            await db.execute(update(GatewayRequest).where(GatewayRequest.id == request_id)
                .values(semantic_saved_micro=60_000 if response is second else 0))  # fmt: skip
    items = (await ordered.call("GET", "/costs/recommendations"))["items"]
    kinds = {i["kind"]: i for i in items}
    assert "semantic_cache" not in kinds
    # Nothing was served, so all that looking cost would be saved.
    assert kinds["semantic_cache_off"]["benefit_micro"] == 80_000
    s = (await shown(ordered))["statistics"]
    assert (s["net_if_served_micro"], s["match_rate"]) == (-20_000, 0.5)
    assert s["break_even_rate"] == pytest.approx(2 / 3)


async def test_replicas_share_answers_changes_and_the_stop(
    ordered: Tenant, rust: GatewayProcess, database_url: str, redis_url: str
) -> None:
    cache = await allow(ordered)
    other = await GatewayProcess(database_url, redis_url).ready()
    headers = {"Authorization": f"Bearer {ordered.key}"}

    async def at(gateway: GatewayProcess, text: str) -> httpx.Response:
        body = {"model": "relay/auto", "messages": [{"role": "user", "content": text}],
                "temperature": 0, "max_tokens": 200, "relay": {"semantic_cache": True}}  # fmt: skip
        response = await http.post(f"{gateway.url}/v1/chat/completions", headers=headers, json=body)
        assert response.status_code == 200, response.text
        return response

    try:
        async with httpx.AsyncClient(timeout=30) as http:
            assert (await at(rust, ASK)).headers[HEADER] == "miss"
            assert (await at(other, AGAIN)).headers[HEADER] == "hit"
            # Many at once, on both: every one is answered and every lookup is charged once.
            many = await asyncio.gather(*(at((rust, other)[i % 2], AGAIN) for i in range(20)))
            assert {r.headers[HEADER] for r in many} == {"hit"}
            for response in many:
                assert [c.attempt_no for c in await charges(ordered, response)] == [0]
            await ordered.call("POST", f"/semantic-caches/{cache}/purge", json={})
            assert (await at(other, AGAIN)).headers[HEADER] == "miss"
            await ordered.call("POST", "/semantic-caches/stop")
            for gateway in (rust, other):
                assert (await at(gateway, AGAIN)).headers[HEADER] == "bypass"
    finally:
        assert await asyncio.to_thread(other.stop) == 0, other.output()


async def test_a_client_that_leaves_during_the_lookup_settles_it(
    ordered: Tenant, gateway: str
) -> None:
    await allow(ordered)
    await ordered.call("POST", "/budgets", 201,
                       json={"name": "d", "period": "daily", "limit_usd": "1"})  # fmt: skip
    await ordered.fault("openai-sim", None, latency_ms=1500)
    body = {"model": "relay/auto", "messages": [{"role": "user", "content": ASK}],
            "temperature": 0, "relay": {"semantic_cache": True}}  # fmt: skip
    async with httpx.AsyncClient(timeout=0.4) as http:
        with pytest.raises(httpx.ReadTimeout):
            await http.post(f"{gateway}/v1/chat/completions", json=body,
                            headers={"Authorization": f"Bearer {ordered.key}"})  # fmt: skip

    async def latest() -> GatewayRequest | None:
        async with ordered.container.db.sessions() as db:
            query = select(GatewayRequest).where(GatewayRequest.team_id == ordered.team_id)
            return await db.scalar(query.order_by(GatewayRequest.created_at.desc()).limit(1))

    found = await eventually(latest, lambda r: r is not None and r.status != "in_progress")
    assert found and found.status == "cancelled"
    async with ordered.container.db.sessions() as db:
        [charge] = await db.scalars(select(UsageLedger).where(UsageLedger.request_id == found.id))
        open_holds = list(await db.scalars(
            select(BudgetReservation).where(BudgetReservation.request_id == found.id)
        ))  # fmt: skip
    # The provider may have done the work, so it counts at the most it can have cost.
    assert (charge.attempt_no, charge.cost_status) == (0, "unknown")
    assert open_holds and all(h.status == "settled" for h in open_holds)
    assert found.cost_micro == charge.cost_micro


async def test_what_it_answers_does_not_reach_those_who_did_not_ask(ordered: Tenant) -> None:
    """The exact cache serves everybody at temperature 0, so nothing found here may get into it."""
    await ordered.call("PATCH", "/cache", json={"cache_enabled": True})
    await allow(ordered)
    first = await ask(ordered)
    second = await ask(ordered, AGAIN)
    assert second.headers[HEADER] == "hit"
    plain = await ask(ordered, AGAIN, {"semantic_cache": False})
    assert plain.headers["x-relay-cache"] == "miss" and HEADER not in plain.headers
    assert [c.attempt_no for c in await charges(ordered, plain)] == [1]
    # An answer that was generated for the question itself is a different matter.
    again = await ask(ordered, ASK, {"semantic_cache": False})
    assert again.headers["x-relay-cache"] == "hit"
    assert again.json()["choices"] == first.json()["choices"]


async def test_a_bypass_reads_and_fills_neither_cache(ordered: Tenant) -> None:
    await ordered.call("PATCH", "/cache", json={"cache_enabled": True})
    await allow(ordered)
    past = {"cache": "bypass"}
    first = await ask(ordered, ASK, past)
    assert (first.headers[HEADER], first.headers["x-relay-cache"]) == ("bypass", "bypass")
    assert (await shown(ordered))["entries"] == 0
    assert await result(ordered) == "miss"  # so the one before was kept nowhere
    for text in (ASK, AGAIN):
        around = await ask(ordered, text, past)
        assert (await row(ordered, around)).semantic_reason == "bypassed_by_request"
        assert around.headers["x-relay-cache"] == "bypass"
        assert [c.attempt_no for c in await charges(ordered, around)] == [1]


async def test_another_embedding_model_starts_from_nothing(ordered: Tenant) -> None:
    cache = await allow(ordered)
    assert await result(ordered) == "miss"
    assert await result(ordered, AGAIN) == "hit"
    for name, expected in (("sim-embed-local", "miss"), (WORDS, "miss")):
        change = {"embedding_model_id": embedding(ordered, name), "confirm": True}
        await ordered.call("PATCH", f"/semantic-caches/{cache}", json=change)
        assert await result(ordered, AGAIN) == expected
    assert await result(ordered) == "hit"


async def test_a_new_version_of_a_prompt_starts_from_nothing(ordered: Tenant) -> None:
    await allow(ordered)
    system = {"role": "system", "content": "Be brief."}
    lines = [system, {"role": "user", "content": "{{ question }}"}]
    draft = {"messages": lines, "variables": {"question": {"type": "string", "max_length": 200}}}
    made = await ordered.call("POST", "/prompts", 201, json={"name": "faq", "draft": draft})
    path = f"/prompts/{made['id']}"

    async def publish() -> None:
        revision = (await ordered.call("GET", path))["draft_revision"]
        await ordered.call("POST", f"{path}/versions", 201, json={"revision": revision})

    async def look(text: str, version: int) -> str | None:
        prompt = {"name": "faq", "version": version, "variables": {"question": text}}
        body = {"model": "relay/auto", "temperature": 0, "max_tokens": 200,
                "relay": {"semantic_cache": True, "prompt": prompt}}  # fmt: skip
        response = await ordered.http.post(
            "/v1/chat/completions", headers={"Authorization": f"Bearer {ordered.key}"}, json=body
        )
        assert response.status_code == 200, response.text
        return response.headers.get(HEADER)

    await publish()
    assert [await look(t, 1) for t in (ASK, AGAIN)] == ["miss", "hit"]
    revision = (await ordered.call("GET", path))["draft_revision"]
    content = {**draft, "messages": [{**system, "content": "Be thorough."}, lines[1]]}
    await ordered.call("PUT", f"{path}/draft", json={"content": content, "revision": revision})
    await publish()
    assert [await look(t, 2) for t in (AGAIN, ASK)] == ["miss", "hit"]


async def test_what_has_expired_is_not_used(ordered: Tenant) -> None:
    cache = await allow(ordered, ttl_seconds=60)
    assert await result(ordered) == "miss"
    redis = ordered.container.redis
    partition = (await redis.zrange(f"sem:r:{cache}", 0, -1))[0].split("|")[4]
    assert 0 < await redis.pttl(f"sem:a:{partition}") <= 60_000
    # Vectors that outlive their answer, as when memory runs short, are a miss and no error.
    await redis.delete(f"sem:a:{partition}")
    gone = await ask(ordered, AGAIN)
    assert gone.status_code == 200 and gone.headers[HEADER] in ("miss", "abstain")
    assert [c.attempt_no for c in await charges(ordered, gone)] == [0, 1]
    for key in ("a", "v", "p"):
        await redis.delete(f"sem:{key}:{partition}")
    assert await result(ordered, AGAIN) == "miss"


async def test_an_answer_begun_before_a_change_is_not_found_after_it(ordered: Tenant) -> None:
    await allow(ordered)
    await ordered.policy(models=["sim-claude-small"], attempt_timeout_ms=5000)
    await ordered.fault("anthropic-sim", None, latency_ms=700)
    slow = asyncio.create_task(ask(ordered))
    await asyncio.sleep(0.3)
    await ordered.policy(models=["sim-claude-small"], attempt_timeout_ms=4000)
    assert (await slow).status_code == 200
    await ordered.heal("anthropic-sim")
    assert await result(ordered, AGAIN) == "miss"


async def test_the_same_question_many_times_at_once_is_settled_once_each(ordered: Tenant) -> None:
    await allow(ordered)
    await ordered.call("POST", "/budgets", 201,
                       json={"name": "d", "period": "daily", "limit_usd": "1"})  # fmt: skip
    answers = await asyncio.gather(*(ask(ordered, (ASK, AGAIN)[i % 2]) for i in range(16)))
    total = 0
    for response in answers:
        assert response.status_code == 200
        entries = await charges(ordered, response)
        hit = response.headers[HEADER] == "hit"
        assert [c.attempt_no for c in entries] == ([0] if hit else [0, 1])
        assert (await row(ordered, response)).cost_micro == sum(c.cost_micro for c in entries)
        total += sum(c.cost_micro for c in entries)
    [budget] = await ordered.call("GET", "/budgets")
    assert (budget["spent_micro"], budget["reserved_micro"]) == (total, 0)


async def test_both_caches_together_keep_their_own_answers(ordered: Tenant) -> None:
    await ordered.call("PATCH", "/cache", json={"cache_enabled": True})
    await allow(ordered)
    use = {"cache": "use"}
    first = await ask(ordered, relay=use)
    assert (first.headers[HEADER], first.headers["x-relay-cache"]) == ("miss", "miss")
    # The same again costs nothing at all: the exact cache is asked before anything is embedded.
    same = await ask(ordered, relay=use)
    assert same.headers["x-relay-cache"] == "hit" and HEADER not in same.headers
    assert await charges(ordered, same) == []
    similar = await ask(ordered, AGAIN, relay=use)
    assert (similar.headers[HEADER], similar.headers["x-relay-cache"]) == ("hit", "miss")
    assert [c.attempt_no for c in await charges(ordered, similar)] == [0]
    # Word for word what was answered from a similar one, but without consent to that.
    alone = await ask(ordered, AGAIN, relay={**use, "semantic_cache": False})
    assert alone.headers["x-relay-cache"] == "miss" and HEADER not in alone.headers
    assert [c.attempt_no for c in await charges(ordered, alone)] == [1]


async def test_what_failed_or_was_cut_off_is_not_kept(ordered: Tenant) -> None:
    await allow(ordered)
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await ordered.fault(slug, "http_500")
    assert (await ask(ordered)).status_code >= 500
    assert (await shown(ordered))["entries"] == 0
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await ordered.heal(slug)
    await ordered.policy(models=["sim-claude-small"])
    cut = await ask(ordered, max_tokens=2)
    assert cut.json()["choices"][0]["finish_reason"] == "length"
    assert (await shown(ordered))["entries"] == 0


async def test_a_match_passes_every_control_that_an_answer_passes(ordered: Tenant) -> None:
    """It is found only after the key, its rights, the limits and the budgets let it through."""
    await allow(ordered, scope="team")
    key = await ordered.new_key()
    assert await result(ordered, key=key["key"]) == "miss"
    assert await result(ordered, AGAIN, key=key["key"]) == "hit"
    await ordered.call(
        "PUT", "/rate-limits", json={"api_key_id": key["id"], "rpm": 1, "rpm_burst": 1}
    )
    codes = [(await ask(ordered, t, key=key["key"])).status_code for t in (ASK, AGAIN, AGAIN)]
    assert 429 in codes[1:]
    other = await ordered.new_key(allowed_models=["openai-sim/sim-gpt-small"])
    assert (await ask(ordered, AGAIN, key=other["key"])).status_code in (403, 404)
    await ordered.call("DELETE", f"/keys/{key['id']}", 204)
    assert (await ask(ordered, AGAIN, key=key["key"])).status_code == 401
    assert await result(ordered) == "miss"
    tiny = {"name": "tiny", "period": "monthly", "limit_usd": "0.000001"}
    await ordered.call("POST", "/budgets", 201, json=tiny)
    # No money for looking, so a free model answers, and with only paid ones nobody does.
    spent = await ask(ordered, AGAIN)
    assert (await row(ordered, spent)).semantic_reason == "budget_exceeded"
    assert [c.cost_micro for c in await charges(ordered, spent)] == [0]
    await ordered.policy(models=["sim-claude-small"])
    assert (await ask(ordered, AGAIN)).status_code == 402


async def test_a_changed_guardrail_starts_from_nothing(ordered: Tenant) -> None:
    await allow(ordered)
    assert await result(ordered) == "miss"
    assert await result(ordered, AGAIN) == "hit"
    rule = {"name": "r", "kind": "words", "stage": "input", "action": "block", "mode": "enforce",
            "settings": {"words": ["zebrafinch"]}}  # fmt: skip
    made = (await ordered.call("POST", "/guardrails", 201, json=rule))["id"]
    # An answer from before the rule is not one that the rule has let through.
    assert await result(ordered, AGAIN) == "miss"
    assert await result(ordered) == "hit"
    rule["settings"] = {"words": ["shop"]}
    await ordered.call("PUT", f"/guardrails/{made}", json=rule)
    assert (await ask(ordered)).status_code == 400
