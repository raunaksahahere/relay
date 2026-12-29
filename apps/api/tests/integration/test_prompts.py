"""Prompt templates, labels, splits and experiments."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import DBAPIError

from app.models import Experiment, ExperimentResult, UsageLedger
from app.services import experiments
from tests.conftest import Tenant, only_rust, sign_up

pytestmark = pytest.mark.integration
SMALL, CLAUDE = "openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"
VARIABLES = {"tone": {"type": "choice", "options": ["kind", "short"], "default": "kind"},
             "question": {"type": "string", "max_length": 200}}  # fmt: skip


def content(system: str = "Be {{tone}}.") -> dict[str, Any]:
    lines = [{"role": "system", "content": system}, {"role": "user", "content": "{{ question }}"}]
    return {"messages": lines, "variables": VARIABLES}


async def new_prompt(t: Tenant, name: str = "support", versions: int = 1) -> str:
    made = await t.call("POST", "/prompts", 201, json={"name": name, "draft": content()})
    path = f"/prompts/{made['id']}"
    for n in range(1, versions + 1):
        revision = (await t.call("GET", path))["draft_revision"]
        draft = {"content": content(f"Be {{{{tone}}}}. {'!' * n}"), "revision": revision}
        saved = await t.call("PUT", f"{path}/draft", json=draft)
        done = await t.call("POST", f"{path}/versions", 201, json={"revision": saved["revision"]})
        assert done == {"version": n}
    return path


async def ask(t: Tenant, prompt: dict[str, Any], path: str = "/v1/chat/completions", key="", **kw):
    headers = {"Authorization": f"Bearer {key or t.key}", **kw.pop("headers", {})}
    body = {"model": SMALL, "relay": {"prompt": prompt}, **kw}
    return await t.http.post(path, json=body, headers=headers)


async def test_versions_are_final_and_drafts_do_not_overwrite_each_other(app, tenant: Tenant):
    path = await new_prompt(tenant)
    found = await tenant.call("GET", path)
    assert (found["latest_version"], found["has_draft"], len(found["versions"])) == (1, False, 1)
    first = await tenant.call("GET", f"{path}/versions/1")
    revision = found["draft_revision"]
    same = {"content": first["content"], "revision": revision}
    saved = await tenant.call("PUT", f"{path}/draft", json=same)
    late = await tenant.call("PUT", f"{path}/draft", 409, json=same)
    assert late["error"]["code"] == "draft_changed"
    again = await tenant.call("POST", f"{path}/versions", 409, json=saved)
    assert again["error"]["code"] == "nothing_changed"
    changed = {"content": content("Be brief and {{tone}}."), **saved}
    await tenant.call("PUT", f"{path}/draft", json=changed)
    lines = await tenant.call("GET", f"{path}/diff", params={"from": 1})
    assert {"kind": "added", "text": "Be brief and {{tone}}."} in lines
    assert {"kind": "same", "text": "{{ question }}"} in lines
    cloned = await tenant.call("POST", f"{path}/clone", 201, json={"name": "copy", "version": 1})
    copy = await tenant.call("GET", f"/prompts/{cloned['id']}")
    assert copy["draft"] == first["content"] and copy["latest_version"] == 0

    for bad in (
        {"messages": [{"role": "user", "content": "{{missing}}"}]},
        {"messages": [{"role": "user", "content": "x"}], "variables": VARIABLES},
        {"messages": [{"role": "tool", "content": "x"}]},
        {**content(), "variables": VARIABLES | {"tone": {"type": "choice"}}},
        {**content(), "variables": VARIABLES | {"tone": {"type": "integer", "default": True}}},
    ):
        await tenant.call("POST", "/prompts", 422, json={"name": "bad", "draft": bad})

    # Not even something with access to the table changes what was published.
    with pytest.raises(DBAPIError, match="cannot be changed"):
        async with tenant.container.db.tx() as db:
            await db.execute(text("UPDATE prompt_versions SET content = '{}'::jsonb"))
    other = await sign_up(app)
    await other.call("GET", path, 404)
    log = await tenant.call("GET", "/audit")
    assert "prompt.published" in json.dumps(log)


@only_rust
async def test_a_prompt_runs_on_every_endpoint(tenant: Tenant):
    path = await new_prompt(tenant, versions=2)
    await tenant.call("PUT", f"{path}/labels/production", json={"version": 1})
    wanted = {"name": "support", "variables": {"question": "Why? {{tone}}"}}
    answers = [
        await ask(tenant, wanted, max_tokens=40),
        await ask(tenant, wanted, "/v1/responses", max_output_tokens=40),
        await ask(tenant, wanted, "/v1/messages", max_tokens=40, model=CLAUDE,
                  headers={"anthropic-version": "2023-06-01"}),
        await ask(
            tenant, {**wanted, "version": 2}, max_tokens=40,
            messages=[{"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}],
        ),
    ]  # fmt: skip
    assert [r.status_code for r in answers] == [200] * 4, answers[2].text
    shown = [r.headers["x-relay-prompt"] for r in answers]
    assert shown == ["support@1"] * 3 + ["support@2"]
    assert answers[0].json()["relay"]["prompt"] == {
        "name": "support", "version": 1, "label": "production", "split": False,
    }  # fmt: skip
    record = await tenant.request(answers[3])
    assert record["prompt"] == {"id": path.split("/")[-1], "name": "support", "version": 2,
                                "label": None}  # fmt: skip
    assert record["params"]["message_count"] == 4
    stored = json.dumps([await tenant.request(r) for r in answers])
    assert "Why?" not in stored  # values are content, and content is not logged
    used = await tenant.call("GET", "/requests", params={"prompt_id": path.split("/")[-1]})
    assert len(used["items"]) == 4

    shown = await tenant.call(
        "POST", "/prompts/preview",
        json={"content": content(), "variables": {"question": "{{tone}}"}},
    )  # fmt: skip
    assert [m["content"] for m in shown["messages"]] == ["Be kind.", "{{tone}}"]

    refused = [
        ({"name": "nothing"}, 404, "prompt_not_found"),
        ({"name": "support", "label": "x"}, 404, "prompt_not_found"),
        ({**wanted, "version": 9}, 404, "prompt_not_found"),
        ({**wanted, "version": 1, "label": "production"}, 400, "invalid_request"),
        ({**wanted, "extra": 1}, 400, "invalid_request"),
        ({"name": "support"}, 400, "prompt_variables_invalid"),
        ({"name": "support", "variables": {"question": 5}}, 400, "prompt_variables_invalid"),
    ]
    for prompt, status, code in refused:
        r = await ask(tenant, prompt)
        assert (r.status_code, r.json()["error"]["code"]) == (status, code), prompt
    twice = await ask(tenant, wanted, "/v1/responses", instructions="mine")
    assert twice.json()["error"]["param"] == "instructions"


@only_rust
async def test_labels_move_at_once_and_roll_back(app, tenant: Tenant):
    path = await new_prompt(tenant, versions=2)
    wanted = {"name": "support", "variables": {"question": "q"}}

    async def version() -> str:
        return (await ask(tenant, wanted, max_tokens=20)).headers["x-relay-prompt"]

    label = f"{path}/labels/production"
    await tenant.call("PUT", label, json={"version": 1})
    assert await version() == "support@1"
    await tenant.call("PUT", label, json={"version": 2})
    assert await version() == "support@2"
    back = await tenant.call("POST", f"{label}/rollback")
    assert (back["version"], back["previous_version"]) == (1, 2)
    assert await version() == "support@1"
    await tenant.call("PUT", label, 404, json={"version": 7})

    # Another team's prompt of that name is another prompt, and an archived one is gone.
    other = await sign_up(app)
    other.key = (await other.new_key())["key"]
    assert (await ask(other, wanted)).status_code == 404
    await tenant.call("PATCH", path, 204, json={"archived": True})
    assert (await ask(tenant, wanted)).status_code == 404

    # Reading a template takes a scope of its own.
    await tenant.call("PATCH", path, 204, json={"archived": False})
    reader = (await tenant.new_key(scopes=["prompts"]))["key"]
    for key, status in ((reader, 200), (tenant.key, 403)):
        r = await tenant.http.get(
            "/api/client/prompts/support", headers={"Authorization": f"Bearer {key}"}
        )
        assert r.status_code == status
    assert (await ask(tenant, wanted, key=reader)).status_code == 403


@only_rust
async def test_a_cached_answer_belongs_to_one_version(tenant: Tenant):
    path = await new_prompt(tenant, versions=2)
    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    wanted = {"name": "support", "variables": {"question": "q"}}
    seen = []
    for version in (1, 1, 2):
        r = await ask(tenant, {**wanted, "version": version}, temperature=0, max_tokens=20)
        seen.append(r.headers["x-relay-cache"])
    assert seen == ["miss", "hit", "miss"], path


@only_rust
async def test_a_split_keeps_everybody_on_one_side(tenant: Tenant):
    path = await new_prompt(tenant, versions=2)
    label = f"{path}/labels/production"
    split = {"version": 1, "split": {"candidate_version": 2, "percent": 50}}
    await tenant.call("PUT", label, 400, json={"version": 2, "split": split["split"]})
    await tenant.call("PUT", label, json=split)
    wanted = {"name": "support", "variables": {"question": "q"}}

    async def side(who: str | None) -> tuple[int, dict[str, Any]]:
        headers = {"X-Relay-End-User": who} if who else {}
        r = await ask(tenant, wanted, max_tokens=20, headers=headers)
        return int(r.headers["x-relay-prompt"][-1]), r.json()["relay"]["prompt"]

    people = [f"person-{n}" for n in range(12)]
    first = [(await side(who))[0] for who in people]
    assert set(first) == {1, 2}
    assert [(await side(who))[0] for who in people] == first
    foretold = await tenant.call("POST", f"{label}/split/sides", json={"end_users": people})
    assert [row["version"] for row in foretold] == first
    # Nobody to remember: the ordinary version, and not part of the comparison.
    version, about = await side(None)
    assert version == 1 and about["split"] is False

    found = (await tenant.call("GET", f"{label}/split"))["sides"]
    counts = {name: found[name]["result"]["requests"] for name in found}
    assert counts == {"control": 2 * first.count(1), "candidate": 2 * first.count(2)}
    result = found["control"]["result"]
    assert result["identities"] == first.count(1) and result["enough"] is False
    low, high = result["success_interval"]
    assert low < 1 and high == 1
    assert result["cost_micro"]["mean"] > 0

    more = {"version": 1, "split": {"candidate_version": 2, "percent": 90}}
    await tenant.call("PUT", label, json=more)
    now = [(await side(who))[0] for who in people]
    assert all(after == 2 for before, after in zip(first, now, strict=True) if before == 2)
    await tenant.call("PUT", label, json={"version": 1})
    assert {(await side(who))[0] for who in people} == {1}
    await tenant.call("GET", f"{label}/split", 404)


async def prepare(t: Tenant, prompt: str, expect: int = 201, **changes: Any) -> dict[str, Any]:
    body = {
        "name": "try", "prompt_id": prompt.split("/")[-1], "versions": [1, 2],
        "models": [SMALL, CLAUDE], "cases": [{"question": "one"}, {"question": "SECRET two"}],
        "max_tokens": 30, "budget_usd": "1", **changes,
    }  # fmt: skip
    return await t.call("POST", "/experiments", expect, json=body)


async def finish(t: Tenant, id_: str) -> dict[str, Any]:
    until = time.monotonic() + 30
    while time.monotonic() < until:
        await experiments.run_experiments(t.container, asyncio.Event())
        found = await t.call("GET", f"/experiments/{id_}")
        if found["status"] not in ("queued", "running"):
            return found
    raise AssertionError("the experiment did not end")


@only_rust
async def test_an_experiment_from_estimate_to_rating(tenant: Tenant):
    prompt = await new_prompt(tenant, versions=2)
    e = await prepare(tenant, prompt, keep_outputs=True, json_schema={"type": "object"})
    assert (e["status"], e["calls"], e["done"], e["cost_micro"]) == ("ready", 8, 0, 0)
    assert 0 < e["estimated_micro"] < e["budget_micro"]
    await experiments.run_experiments(tenant.container, asyncio.Event())
    assert (await tenant.call("GET", "/requests"))["items"] == []  # nothing runs by itself

    path = f"/experiments/{e['id']}"
    await tenant.call("POST", f"{path}/start", 204)
    await tenant.call("POST", f"{path}/start", 409)
    done = await finish(tenant, e["id"])
    assert (done["status"], done["done"]) == ("completed", 8)
    assert len(done["groups"]) == 4
    assert all(g["schema_checked"] == 2 and g["schema_valid"] == 0 for g in done["groups"])
    async with tenant.container.db.sessions() as db:
        spent = await db.scalar(
            text("SELECT sum(cost_micro) FROM usage_ledger WHERE team_id = :t"),
            {"t": tenant.team_id},
        )
    assert done["cost_micro"] == spent <= e["estimated_micro"]
    (session,) = await tenant.call("GET", "/sessions")
    assert session["name"] == f"experiment-{e['id']}" and session["requests"] == 8

    rows = await tenant.call("GET", f"{path}/results")
    assert all(r["output"] and r["request_id"] for r in rows)
    asked = {(r["model"], r["version"]) for r in rows}
    assert asked == {(m, v) for m in (SMALL, CLAUDE) for v in (1, 2)}
    await tenant.call("PUT", f"{path}/results/0/rating", 204, json={"rating": 4})
    await tenant.call("PUT", f"{path}/results/0/rating", 422, json={"rating": 6})
    assert (await tenant.call("GET", path))["groups"][0]["rated"] + sum(
        g["rated"] for g in (await tenant.call("GET", path))["groups"][1:]
    ) == 1
    assert "SECRET" in (await tenant.http.get(tenant.path(f"{path}/results.csv"))).text

    again = await tenant.call("POST", f"{path}/repeat", 201)
    assert again["status"] == "ready" and again["estimated_micro"] == e["estimated_micro"]
    async with tenant.container.db.tx() as db:
        past = datetime.now(UTC) - timedelta(minutes=1)
        await db.execute(update(Experiment).values(content_expires_at=past))
    await experiments.forget_content(tenant.container)
    rows = await tenant.call("GET", f"{path}/results")
    assert "SECRET" not in json.dumps(rows) and rows[0]["output"] is None
    assert rows[0]["rating"] == 4 and rows[0]["cost_micro"] > 0
    await tenant.call("POST", f"{path}/repeat", 409)
    await tenant.call("DELETE", path, 204)
    assert await tenant.call("GET", "/spend/projects") == []


@only_rust
async def test_an_experiment_stays_within_its_limits(tenant: Tenant):
    prompt = await new_prompt(tenant, versions=2)
    for changes in (
        {"models": ["relay/auto"]},
        {"models": ["nobody/nothing"]},
        {"cases": [{"question": 5}]},
        {"cases": [{"question": "x"}] * 200, "repetitions": 5},
    ):
        await prepare(tenant, prompt, 400, **changes)
    for schema in ({"pattern": "(a+)+$"}, {"$ref": "https://example.com/x"}, {"type": "nothing"}):
        await prepare(tenant, prompt, 422, json_schema=schema)

    # Room for three calls of eight.
    one = (await prepare(tenant, prompt, models=[SMALL]))["estimated_micro"] / 4
    small = await prepare(tenant, prompt, models=[SMALL], budget_usd=f"{one * 2.5 / 1e6:.6f}")
    await tenant.call("POST", f"/experiments/{small['id']}/start", 204)
    ended = await finish(tenant, small["id"])
    assert ended["cost_micro"] <= ended["budget_micro"]
    assert ended["status"] in ("over_budget", "completed")
    assert ended["status"] == "completed" or 0 < ended["done"] < 4

    # A provider that fails is a result, not a reason to ask another one.
    await tenant.fault("anthropic-sim", "http_503")
    failing = await prepare(tenant, prompt, models=[CLAUDE], versions=[1])
    await tenant.call("POST", f"/experiments/{failing['id']}/start", 204)
    ended = await finish(tenant, failing["id"])
    assert (ended["status"], ended["groups"][0]["successful"]) == ("completed", 0)
    rows = await tenant.call("GET", f"/experiments/{failing['id']}/results")
    assert {r["status"] for r in rows} == {"error"}

    stopped = await prepare(tenant, prompt)
    path = f"/experiments/{stopped['id']}"
    await tenant.call("POST", f"{path}/start", 204)
    await tenant.call("DELETE", path, 409)
    await tenant.call("POST", f"{path}/cancel", 204)
    assert (await finish(tenant, stopped["id"]))["done"] == 0


@only_rust
async def test_a_call_of_a_dead_worker_is_not_repeated(tenant: Tenant):
    prompt = await new_prompt(tenant, versions=1)
    e = await prepare(tenant, prompt, versions=[1], models=[SMALL])
    await tenant.call("POST", f"/experiments/{e['id']}/start", 204)
    row = ExperimentResult
    async with tenant.container.db.tx() as db:
        await db.execute(update(row).where(row.position == 0).values(status="running"))
    done = await finish(tenant, e["id"])
    rows = await tenant.call("GET", f"/experiments/{e['id']}/results")
    assert [r["status"] for r in rows] == ["unknown", "success"]
    assert rows[0]["cost_micro"] > 0  # held against the budget, because it may have been charged
    assert done["status"] == "completed"
    async with tenant.container.db.sessions() as db:
        assert len(list(await db.scalars(UsageLedger.__table__.select()))) >= 1
