"""A team's policy as a file: out, in, compared, and back again."""

import copy

import pytest

from app.api.dashboard.policy_file import KEPT
from tests.conftest import Tenant, sign_up

pytestmark = pytest.mark.integration


async def preview(t: Tenant, document: dict) -> dict:
    return await t.call("POST", "/policy/preview", json={"document": document})


async def apply(t: Tenant, document: dict, expect: int = 200, **body) -> dict:
    base = (await preview(t, document))["base_version"]
    asked = {"document": document, "base_version": base, **body}
    return await t.call("POST", "/policy/apply", expect, json=asked)


async def furnish(t: Tenant) -> None:
    """One of everything a file can hold."""
    await t.policy(models=["sim-gpt-small", "sim-claude-small"], local_only=False)
    rule = {"name": "pii", "kind": "patterns", "action": "redact", "stage": "input"}
    rule |= {"settings": {"patterns": ["email"]}}
    await t.call("POST", "/guardrails", 201, json=rule)
    await t.call("PUT", "/rate-limits", json={"rpm": 500})
    for body in ({"project": "web"}, {"per_end_user": True}, {"api_key_id": t.key_id}):
        asked = {"name": "b", "period": "daily", "limit_usd": "2.50", **body}
        await t.call("POST", "/budgets", 201, json=asked)


async def test_a_file_describes_the_team_and_changes_nothing_when_applied(tenant: Tenant):
    await furnish(tenant)
    file = await tenant.call("GET", "/policy")
    assert file["relay"] == "relay.policy/v1" and "local_only" in file["requires"]
    auto = next(a for a in file["aliases"] if a["alias"] == "relay/auto")
    assert [r["model"] for r in auto["rules"]] == [
        "openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small",
    ]  # fmt: skip
    # The budget of a single key is the key's own.
    assert [(b.get("project"), b["limit_usd"]) for b in file["budgets"]] == [
        (None, "2.5"), ("web", "2.5"),
    ]  # fmt: skip
    assert file["limits"] == {"rpm": 500}
    shown = await preview(tenant, file)
    assert shown["changes"] == [] and shown["problems"] == []
    assert await apply(tenant, file) == {"revision": None, "changes": 0}
    assert await tenant.call("GET", "/policy/revisions") == []


async def test_a_file_moves_a_policy_to_another_team(tenant: Tenant, app):
    await furnish(tenant)
    file = await tenant.call("GET", "/policy")
    other = await sign_up(app)
    before = await other.call("GET", "/policy")
    done = await apply(other, file, note="from the first team")
    assert done["revision"] == 2 and done["changes"] > 3
    assert await other.call("GET", "/policy") == file
    revisions = await other.call("GET", "/policy/revisions")
    assert [(r["number"], r["note"]) for r in revisions] == [
        (2, "from the first team"), (1, "Before the next import"),
    ]  # fmt: skip
    # Back to where it was, and the first team saw nothing of it.
    first = await other.call("GET", "/policy/revisions/1")
    assert first == before
    await apply(other, first)
    assert await other.call("GET", "/policy") == before
    assert await tenant.call("GET", "/policy") == file


async def test_the_preview_names_every_change_and_what_it_loosens(tenant: Tenant):
    await furnish(tenant)
    (rule,) = (await tenant.call("GET", "/guardrails"))["rules"]
    enforced = {k: rule[k] for k in ("name", "kind", "action", "stage", "settings")}
    await tenant.call(
        "PUT", f"/guardrails/{rule['id']}", json={**enforced, "mode": "enforce"}
    )  # fmt: skip
    file = await tenant.call("GET", "/policy")
    file["guardrails"][0]["mode"] = "preview"
    file["budgets"][0]["limit_usd"] = "1"
    file["budgets"].pop(1)
    file["limits"] = {}
    file["aliases"].append({"alias": "relay/new", "strategy": "priority", "rules": []})
    shown = await preview(tenant, file)
    assert {(c["section"], c["change"]): c["loosens"] for c in shown["changes"]} == {
        ("aliases", "add"): False, ("guardrails", "update"): True, ("budgets", "update"): False,
        ("budgets", "remove"): True, ("limits", "update"): True,
    }  # fmt: skip
    lowered = next(
        c for c in shown["changes"] if (c["section"], c["change"]) == ("budgets", "update")
    )
    assert lowered["fields"] == {"limit_usd": {"from": "2.5", "to": "1"}}
    assert any("single keys" in w for w in shown["warnings"])
    # Nothing has happened yet.
    assert (await tenant.call("GET", "/policy"))["limits"] == {"rpm": 500}


async def test_a_section_that_is_missing_stays_and_a_budget_keeps_its_id(tenant: Tenant):
    await furnish(tenant)
    before = {b["id"] for b in await tenant.call("GET", "/budgets")}
    file = await tenant.call("GET", "/policy")
    only = {"relay": file["relay"], "budgets": copy.deepcopy(file["budgets"])}
    only["budgets"][0]["limit_usd"] = "9"
    await apply(tenant, only)
    after = await tenant.call("GET", "/policy")
    assert after["budgets"][0]["limit_usd"] == "9"
    assert {k: after[k] for k in ("aliases", "guardrails", "limits")} == {
        k: file[k] for k in ("aliases", "guardrails", "limits")
    }
    assert {b["id"] for b in await tenant.call("GET", "/budgets")} == before


async def test_what_does_not_fit_is_refused_and_nothing_is_written(tenant: Tenant):
    file = await tenant.call("GET", "/policy")
    auto = file["aliases"][0]["alias"] == "relay/auto" and file["aliases"][0]
    assert auto

    def change(edit) -> dict:
        new = copy.deepcopy(file)
        new["limits"] = {"rpm": 7}
        edit(new)
        return new

    def first(f: dict) -> dict:
        return f["aliases"][0]["rules"][0]

    ref = first(file)["model"]
    for edit, words in (
        (lambda f: first(f).update(model="nowhere/model"), "not configured here"),
        (lambda f: f["requires"].update(local_only=True), "local models only"),
        (lambda f: f.update(aliases=[]), "relay/auto is the default"),
        (
            lambda f: f["requires"].update(
                models=[{"model": ref, "kind": "embedding", "dimensions": 8}]
            ),
            "embedding with 8 dimensions",
        ),
    ):
        document = change(edit)
        shown = await preview(tenant, document)
        assert any(words in p for p in shown["problems"]), shown
        refused = await apply(tenant, document, 422)
        assert refused["error"]["code"] == "policy_not_applicable"
    # A later version, an unknown field, a secret and a rule that means nothing.
    for edit in (
        lambda f: f.update(relay="relay.policy/v2"),
        lambda f: f.update(providers=[]),
        lambda f: f["requires"].update(
            credentials=[{"provider": "openai", "credential": "sk-123"}]
        ),
        lambda f: first(f).update(weight=-1),
        lambda f: f["aliases"].append(f["aliases"][0]),
    ):
        await tenant.call("POST", "/policy/preview", 422, json={"document": change(edit)})
    assert await tenant.call("GET", "/policy") == file


async def test_a_change_after_the_preview_stops_the_import(tenant: Tenant):
    file = await tenant.call("GET", "/policy")
    file["limits"] = {"rpm": 9}
    base = (await preview(tenant, file))["base_version"]
    await tenant.call("PUT", "/rate-limits", json={"rpm": 100})
    body = {"document": file, "base_version": base}
    refused = await tenant.call("POST", "/policy/apply", 409, json=body)
    assert refused["error"]["code"] == "configuration_changed"
    assert (await tenant.call("GET", "/policy"))["limits"] == {"rpm": 100}


async def test_an_applied_limit_holds_for_the_next_request(tenant: Tenant):
    file = await tenant.call("GET", "/policy")
    file["limits"] = {"rpm": 1, "rpm_burst": 1}
    await apply(tenant, file)
    assert [(await tenant.chat()).status_code for _ in range(2)] == [200, 429]


async def test_a_credential_is_named_and_never_written(tenant: Tenant):
    secret = "sk-test-0123456789abcdef"
    provider = {"preset": "openai", "name": "Mine", "slug": "mine", "api_key": secret}
    provider |= {"models": [{"upstream_id": "gpt-x", "display_name": "x", "kind": "chat",
                             "context_window": 1000, "max_output_tokens": 100}]}  # fmt: skip
    r = await tenant.http.post(tenant.path("/providers"), json=provider)
    assert r.status_code == 201, r.text
    file = await tenant.call("GET", "/policy")
    file["aliases"][0]["rules"].append({"model": "mine/gpt-x"})
    shown = await preview(tenant, file)
    assert shown["problems"] == [] and any(
        "mine/gpt-x has no price" in w for w in shown["warnings"]
    )
    await apply(tenant, file)
    text = (await tenant.http.get(tenant.path("/policy"))).text
    assert "secret://providers/mine" in text and secret not in text and "0123456789" not in text


async def test_only_so_many_revisions_are_kept(tenant: Tenant, monkeypatch):
    assert KEPT == 100
    monkeypatch.setattr("app.api.dashboard.policy_file.KEPT", 3)
    file = await tenant.call("GET", "/policy")
    for rpm in range(1, 6):
        await apply(tenant, {"relay": file["relay"], "limits": {"rpm": rpm}})
    assert [r["number"] for r in await tenant.call("GET", "/policy/revisions")] == [6, 5, 4]
    await tenant.call("GET", "/policy/revisions/1", 404)
