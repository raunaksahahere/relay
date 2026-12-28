"""Keys that stand for a project, an end user or another key, and the ceilings on those."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.models import ApiKey, BudgetPeriod, Model, ModelPricing, Provider, UsageLedger
from app.repositories.config import bump_config
from app.workers.main import apply_retention
from tests.conftest import Tenant
from tests.integration.test_client import bearer, signed_in

pytestmark = pytest.mark.integration


def code(response) -> str:
    return response.json()["error"]["code"]


async def ask(t: Tenant, key: str, model: str = "relay/auto", **headers: str):
    """`project` and `end_user` become the headers."""
    names = {"project": "X-Relay-Project", "end_user": "X-Relay-End-User"}
    return await t.http.post(
        "/v1/chat/completions",
        headers={**bearer(key), **{names[k]: v for k, v in headers.items()}},
        json={"model": model, "max_tokens": 50, "messages": [{"role": "user", "content": "Hi"}]},
    )


async def budget(t: Tenant, usd: str = "1", **extra) -> str:
    body = {"name": "b", "period": "daily", "limit_usd": usd, **extra}
    return (await t.call("POST", "/budgets", 201, json=body))["id"]


async def spent(t: Tenant, budget_id: str) -> dict[str, int]:
    async with t.container.db.sessions() as db:
        rows = await db.scalars(select(BudgetPeriod).where(BudgetPeriod.budget_id == budget_id))
        return {r.subject: r.spent_micro for r in rows}


async def child(t: Tenant, key: str, expect: int = 201, **body) -> dict:
    r = await t.http.post("/api/client/keys", headers=bearer(key), json={"name": "task", **body})
    assert r.status_code == expect, r.text
    return r.json()


async def test_a_key_speaks_only_for_its_project_and_end_user(tenant: Tenant, rust):
    own = await tenant.new_key(project="web", end_user="ann@example.com")
    if rust is None:  # refused, not ignored
        assert code(await ask(tenant, own["key"])) == "engine_unsupported"
        return
    assert code(await ask(tenant, own["key"], project="other")) == "project_not_allowed"
    assert code(await ask(tenant, own["key"], end_user="bob")) == "end_user_not_allowed"
    for named in ({}, {"project": "web"}, {"end_user": "ann@example.com"}):
        r = await ask(tenant, own["key"], "relay/quality", **named)
        assert r.status_code == 200, r.text
        seen = await tenant.request(r)
        assert seen["project"] == "web" and seen["end_user"].startswith("eu_")
    listed = next(k for k in await tenant.call("GET", "/keys") if k["id"] == own["id"])
    assert listed["project"] == "web" and "ann" not in str(listed)
    # The charge carries both, because it outlives the request.
    async with tenant.container.db.sessions() as db:
        rows = (
            await db.execute(
                select(UsageLedger.project, UsageLedger.end_user).where(
                    UsageLedger.team_id == tenant.team_id
                )
            )
        ).all()
    assert set(rows) == {("web", listed["end_user"])}


async def test_a_project_budget_cannot_be_left_or_borrowed(tenant: Tenant, rust):
    web = (await tenant.new_key(project="web"))["key"]
    if rust is not None:
        assert (await ask(tenant, web, "relay/quality")).status_code == 200
    made = await budget(tenant, project="web")
    if rust is None:
        assert code(await ask(tenant, tenant.key)) == "engine_unsupported"
        return
    # What was spent before the budget existed counts.
    (shown,) = [b for b in await tenant.call("GET", "/budgets") if b["id"] == made]
    before = shown["spent_micro"]
    assert before > 0 and shown["project"] == "web"
    # A key that was not made for the project cannot spend its money, and does not touch it.
    assert code(await ask(tenant, tenant.key, project="web")) == "project_not_allowed"
    assert (await ask(tenant, tenant.key, project="other")).status_code == 200
    assert (await spent(tenant, made)) == {"": before}
    await tenant.call("PATCH", f"/budgets/{made}", json={"limit_usd": f"{before / 1e6:.6f}"})
    for headers in ({}, {"project": "web"}):
        assert code(await ask(tenant, web, "relay/quality", **headers)) == "budget_exceeded"
    assert (await ask(tenant, tenant.key, "relay/quality")).status_code == 200


async def test_each_end_user_has_a_ceiling_of_their_own(tenant: Tenant, rust):
    if rust is None:
        pytest.skip("needs the Rust gateway")
    first = await tenant.request(await ask(tenant, tenant.key, "relay/quality", end_user="ann"))
    cost = first["cost_micro"]
    top = max(c["estimated_micro"] or 0 for c in first["routing"]["candidates"])
    made = await budget(tenant, f"{(cost + top) / 1e6:.6f}", per_end_user=True)
    r = await ask(tenant, tenant.key, "relay/quality")
    assert r.status_code == 400 and code(r) == "end_user_required"
    # Ann's earlier request counts. At most one more of any size is sure to fit.
    answers = await asyncio.gather(
        *(ask(tenant, tenant.key, "relay/quality", end_user="ann") for _ in range(12))
    )
    codes = [code(a) for a in answers if a.status_code != 200]
    assert codes and set(codes) == {"budget_exceeded"}
    assert (await ask(tenant, tenant.key, "relay/quality", end_user="bob")).status_code == 200
    seen = await spent(tenant, made)
    assert len(seen) == 2 and all(s.startswith("eu_") for s in seen)
    (shown,) = [b for b in await tenant.call("GET", "/budgets") if b["id"] == made]
    assert shown["end_users"] == 2 and shown["spent_micro"] == max(seen.values())
    assert shown["spent_micro"] <= shown["limit_micro"]


async def test_a_short_key_can_do_no_more_than_its_parent(tenant: Tenant):
    parent = await signed_in(
        tenant, scopes=["chat", "read", "keys"], allowed_models=["relay/auto", "relay/quality"]
    )
    key = parent["key"]
    assert (await child(tenant, key, 403, scopes=["import"]))["error"]["code"] == "scope_missing"
    assert (await child(tenant, key, 403, scopes=["keys"]))["error"]["code"] == "scope_missing"
    refused = await child(tenant, key, 403, allowed_models=["relay/fast"])
    assert refused["error"]["code"] == "model_not_allowed"
    await child(tenant, key, 422, expires_in_minutes=2000)
    made = await child(tenant, key, allowed_models=["relay/auto"], project="job")
    assert made["scopes"] == ["chat", "read"]
    me = (await tenant.http.get("/api/client/me", headers=bearer(made["key"]))).json()
    assert me["key"]["temporary"] and me["key"]["project"] == "job"
    assert me["key"]["allowed_models"] == ["relay/auto"]
    assert (await child(tenant, made["key"], 403))["error"]["code"] == "scope_missing"
    # Without a list of its own it has the parent's, not none.
    same = await child(tenant, key)
    me = (await tenant.http.get("/api/client/me", headers=bearer(same["key"]))).json()
    assert me["key"]["allowed_models"] == ["relay/auto", "relay/quality"]
    # Nor can it take the name of a project that has a budget.
    await budget(tenant, project="paid")
    assert (await child(tenant, key, 403, project="paid"))["error"]["code"] == "project_not_allowed"
    await tenant.call("POST", f"/keys/{made['id']}/rotate", 409, json={})
    # It ends with its parent.
    await tenant.call("DELETE", f"/keys/{parent['id']}", 204)
    r = await tenant.http.get("/api/client/me", headers=bearer(same["key"]))
    assert r.status_code == 401
    assert (await ask(tenant, same["key"])).status_code == 401


async def test_a_key_makes_only_so_many_keys(tenant: Tenant):
    key = (await tenant.new_key(scopes=["chat", "keys"]))["key"]
    answers = await asyncio.gather(
        *(
            tenant.http.post("/api/client/keys", headers=bearer(key), json={"name": f"t{i}"})
            for i in range(24)
        )
    )
    assert sorted(a.status_code for a in answers) == [201] * 20 + [409] * 4
    one = next(a.json()["key"] for a in answers if a.status_code == 201)
    assert (await tenant.http.delete("/api/client/me", headers=bearer(one))).status_code == 204
    await child(tenant, key)


async def test_short_keys_and_replaced_keys_spend_from_the_same_budget(tenant: Tenant, rust):
    if rust is None:
        pytest.skip("needs the Rust gateway")
    parent = await tenant.new_key(scopes=["chat", "keys"])
    made = await budget(tenant, api_key_id=parent["id"])
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": parent["id"], "rpm": 3})
    task = (await child(tenant, parent["key"]))["key"]
    first = await tenant.request(await ask(tenant, task, "relay/quality"))
    assert first["cost_micro"] > 0
    assert await spent(tenant, made) == {"": first["cost_micro"]}
    new = await tenant.call("POST", f"/keys/{parent['id']}/rotate", 201, json={"grace_minutes": 60})
    total = first["cost_micro"]
    for key in (new["key"], parent["key"], task):
        r = await tenant.request(await ask(tenant, key, "relay/quality"))
        total += r["cost_micro"]
        assert await spent(tenant, made) == {"": total}
    for key in (new["key"], parent["key"], task):
        assert (await ask(tenant, key)).status_code == 429
    # The same from the ledger alone, when the window is opened anew.
    await tenant.call("DELETE", f"/budgets/{made}", 204)
    again = await budget(tenant, api_key_id=new["id"])
    (shown,) = [b for b in await tenant.call("GET", "/budgets") if b["id"] == again]
    assert shown["spent_micro"] == total


async def test_a_bare_model_name_stays_within_the_keys_models(tenant: Tenant):
    key = (await tenant.new_key(allowed_models=["openai-sim/sim-gpt-small"]))["key"]
    assert (await ask(tenant, key, "sim-gpt-small")).status_code == 200
    assert code(await ask(tenant, key, "sim-claude-small")) == "model_not_allowed"
    # The same model at a second provider, which is preferred.
    first = tenant.providers["openai-sim"]
    async with tenant.container.db.tx() as db:
        provider = Provider(
            id=uuid4(), team_id=tenant.team_id, slug="twin-sim", name="Twin", kind="mock",
            priority=0,
        )  # fmt: skip
        db.add(provider)
        await db.flush()
        model = Model(
            id=uuid4(), team_id=tenant.team_id, provider_id=provider.id,
            upstream_id="sim-gpt-small", display_name="Twin", context_window=100_000,
            max_output_tokens=4096,
        )  # fmt: skip
        db.add(model)
        await db.flush()
        db.add(
            ModelPricing(
                id=uuid4(),
                model_id=model.id,
                version=1,
                input_micro_per_mtok=1,
                output_micro_per_mtok=1,
            )
        )
        await bump_config(db, tenant.team_id)
    seen = await tenant.request(await ask(tenant, tenant.key, "sim-gpt-small"))
    assert (seen["provider"], first["slug"]) == ("twin-sim", "openai-sim")
    seen = await tenant.request(await ask(tenant, key, "sim-gpt-small"))
    assert seen["provider"] == "openai-sim"
    assert {c["provider"] for c in seen["routing"]["candidates"]} == {"openai-sim"}


async def test_the_dashboard_says_which_keys_reach_a_model_directly(tenant: Tenant):
    async def reach() -> dict:
        (p,) = [p for p in await tenant.call("GET", "/providers") if p["slug"] == "openai-sim"]
        (m,) = [m for m in p["models"] if m["upstream_id"] == "sim-gpt-small"]
        return {k: m[k] for k in ("unrestricted_keys", "named_keys")}

    before = await reach()
    await tenant.new_key(scopes=["read"])  # may not call anything
    await tenant.new_key(allowed_models=["relay/auto"])
    assert await reach() == before
    await tenant.new_key(allowed_models=["openai-sim/sim-gpt-small"])
    free = await tenant.new_key()
    assert await reach() == {
        "unrestricted_keys": before["unrestricted_keys"] + 1,
        "named_keys": before["named_keys"] + 1,
    }
    await tenant.call("DELETE", f"/keys/{free['id']}", 204)
    assert (await reach())["unrestricted_keys"] == before["unrestricted_keys"]


async def test_a_charge_forgets_the_end_user_with_the_request(tenant: Tenant, rust):
    if rust is None:
        pytest.skip("needs the Rust gateway")
    r = await ask(tenant, tenant.key, "relay/quality", end_user="ann")
    assert r.status_code == 200
    mine = UsageLedger.team_id == tenant.team_id
    async with tenant.container.db.tx() as db:
        await db.execute(
            update(UsageLedger).where(mine).values(created_at=datetime.now(UTC) - timedelta(400))
        )
    await apply_retention(tenant.container)
    async with tenant.container.db.sessions() as db:
        (left,) = (await db.scalars(select(UsageLedger).where(mine))).all()
    assert left.end_user is None and left.cost_micro > 0


async def test_a_budget_is_for_a_key_or_a_project(tenant: Tenant):
    key = (await tenant.new_key())["id"]
    both = {"name": "b", "period": "daily", "limit_usd": "1", "api_key_id": key, "project": "x"}
    await tenant.call("POST", "/budgets", 422, json=both)
    await budget(tenant, project="x")
    await budget(tenant, project="x", per_end_user=True)
    await tenant.call(
        "POST", "/budgets", 409,
        json={"name": "b", "period": "daily", "limit_usd": "1", "project": "x"},
    )  # fmt: skip
    async with tenant.container.db.sessions() as db:
        assert await db.scalar(select(ApiKey.id).where(ApiKey.id == key))


async def conditioned(t: Tenant, **by_model: dict) -> None:
    """relay/auto over three models in this order, each with its conditions."""
    names = {"small": "sim-gpt-small", "claude": "sim-claude-small", "llama": "sim-llama"}
    ids = {m["upstream_id"]: m["id"] for p in t.providers.values() for m in p["models"]}
    rules = [{"model_id": ids[names[k]], "conditions": v} for k, v in by_model.items()]
    await t.policy(rules=rules, strategy="priority")


async def test_rules_apply_under_their_conditions(tenant: Tenant, rust):
    await conditioned(
        tenant, small={"max_input_tokens": 100, "tools": False}, claude={"projects": ["web"]},
        llama={"min_input_tokens": 101, "stream": False},
    )  # fmt: skip
    if rust is None:
        assert code(await ask(tenant, tenant.key)) == "engine_unsupported"
        return
    (saved,) = [
        p for p in await tenant.call("GET", "/routing/policies") if p["alias"] == "relay/auto"
    ]
    assert [r["conditions"] for r in saved["rules"]] == [
        {"max_input_tokens": 100, "tools": False}, {"projects": ["web"]},
        {"min_input_tokens": 101, "stream": False},
    ]  # fmt: skip
    long = [{"role": "user", "content": "word " * 400}]
    assert (await tenant.chat()).headers["x-relay-provider"] == "openai-sim"
    r = await tenant.chat(messages=long)
    assert r.headers["x-relay-provider"] == "ollama-sim"
    excluded = {
        c["provider"]: c["excluded"] for c in (await tenant.request(r))["routing"]["candidates"]
    }
    assert excluded == {"openai-sim": "condition", "anthropic-sim": "condition", "ollama-sim": None}
    # None of them applies: refused, not sent somewhere else.
    r = await tenant.chat(messages=long, stream=True)
    assert r.status_code == 400 and code(r) == "no_compatible_model"
    # A fallback keeps to the conditions too.
    await tenant.fault("openai-sim", "http_500")
    assert (await tenant.chat()).status_code == 502
    r = await ask(tenant, tenant.key, project="web")
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    # The preview of an unsaved policy decides the same.
    draft = {k: v for k, v in saved.items() if k not in ("id", "updated_at")}
    shown = await tenant.call(
        "POST", "/routing/preview", json={"policy": draft, "input_tokens": 5000, "project": "web"}
    )
    assert [c["excluded"] for c in shown["candidates"]] == [None, None, "condition"]
    assert any("Every model has a condition" in w for w in shown["warnings"])


async def test_impossible_conditions_are_refused(tenant: Tenant):
    ids = [m["id"] for p in tenant.providers.values() for m in p["models"]]
    body = {"alias": "relay/x", "strategy": "priority"}
    for bad in ({"min_input_tokens": 9, "max_input_tokens": 1}, {"weekday": 1}, {"projects": [""]}):
        rules = [{"model_id": ids[0], "conditions": bad}]
        await tenant.call("POST", "/routing/policies", 422, json={**body, "rules": rules})


async def test_a_used_up_quota_spills_over(ordered: Tenant, rust):
    first, second = (ordered.providers[s]["id"] for s in ("openai-sim", "anthropic-sim"))
    await ordered.call("PATCH", f"/providers/{first}", json={"rpm": 2})
    if rust is None:
        assert code(await ordered.chat()) == "engine_unsupported"
        return
    answers = await asyncio.gather(*(ordered.chat() for _ in range(6)))
    used = [r.headers["x-relay-provider"] for r in answers]
    assert used.count("openai-sim") == 2 and used.count("anthropic-sim") == 4
    spilled = await ordered.request(
        next(r for r in answers if r.headers["x-relay-provider"] == "anthropic-sim")
    )
    assert [e["stage"] for e in spilled["timeline"]].count("quota") == 1
    # Nothing was attempted there, so nothing was charged and no circuit opened.
    assert [a["provider"] for a in spilled["attempts"]] == ["anthropic-sim"]
    # Only one deployment left, and its tokens do not suffice for any request.
    await ordered.policy(models=["sim-gpt-small", "sim-claude-small"])
    await ordered.call("PATCH", f"/providers/{second}", json={"tpm": 10})
    r = await ordered.chat()
    assert r.status_code == 429 and code(r) == "deployment_quota_exceeded"
    assert 1 <= int(r.headers["retry-after"]) <= 30
    # A key's own direct request is held to it too.
    assert code(await ordered.chat("openai-sim/sim-gpt-small")) == "deployment_quota_exceeded"
    await ordered.call("PATCH", f"/providers/{first}", json={"rpm": None})
    assert (await ordered.chat()).headers["x-relay-provider"] == "openai-sim"


async def test_unused_tokens_go_back_to_the_quota(ordered: Tenant, rust):
    if rust is None:
        pytest.skip("needs the Rust gateway")
    first = ordered.providers["openai-sim"]["id"]
    await ordered.call("PATCH", f"/providers/{first}", json={"tpm": 700})
    # Each may use over 300 tokens and uses far fewer. Without returning them the third would spill.
    for _ in range(4):
        assert (await ordered.chat()).headers["x-relay-provider"] == "openai-sim"
