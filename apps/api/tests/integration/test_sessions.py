"""Sessions, projects, end users, imported usage and the MCP server."""

import json
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import Tenant, only_rust, sign_up

pytestmark = pytest.mark.integration
WHO = "someone@example.com"


async def labelled(t: Tenant, model: str = "openai-sim/sim-gpt-small", **headers: str):
    return await t.http.post(
        "/v1/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "a secret question"}]},
        headers={"Authorization": f"Bearer {t.key}",
                 **{k.replace("_", "-"): v for k, v in headers.items()}},
    )  # fmt: skip


@only_rust
async def test_a_session_from_beginning_to_end(app, tenant: Tenant):
    label = {"x_relay_session_id": "s-1", "x_relay_project": "web", "x_relay_end_user": WHO}
    answers = [
        await labelled(tenant, **label),
        await labelled(tenant, "anthropic-sim/sim-claude-small", **label),
    ]
    await tenant.fault("anthropic-sim", "http_503")
    answers.append(await labelled(tenant, "anthropic-sim/sim-claude-small", **label))
    records = [await tenant.request(r) for r in answers]
    await labelled(tenant)  # belongs to no session

    (row,) = await tenant.call("GET", "/sessions")
    spent = sum(e["cost_micro"] for r in records for e in r["ledger"])
    assert (row["name"], row["requests"], row["failed"], row["models"]) == ("s-1", 3, 1, 2)
    assert row["cost_micro"] == spent > 0 and row["project"] == "web"
    found = await tenant.call("GET", "/sessions/s-1")
    assert [i["id"] for i in found["items"]] == [r["id"] for r in records]
    assert [i["changed_from"] for i in found["items"]][:2] == [None, "openai-sim/sim-gpt-small"]
    assert sum(i["cost_micro"] for i in found["items"]) == found["cost_micro"] == spent
    assert found["items"][2]["attempts"][0]["error_class"]
    assert found["next_cursor"] is None

    # The end user is a name that only the team can connect with somebody.
    (user,) = found["end_users"]
    assert WHO not in json.dumps([found, records])
    named = await tenant.call("GET", "/end-user-id", params={"value": WHO})
    assert named == {"end_user": user}
    (by_user,) = await tenant.call("GET", "/spend/end-users")
    (by_project,) = await tenant.call("GET", "/spend/projects")
    assert by_user["cost_micro"] == by_project["cost_micro"] == spent
    listed = await tenant.call("GET", "/requests", params={"end_user": user})
    assert len(listed["items"]) == 3

    # The same names in another team are another session and another person.
    other = await sign_up(app)
    other.key = (await other.new_key())["key"]
    await labelled(other, **label)
    theirs = await other.call("GET", "/sessions/s-1")
    assert theirs["requests"] == 1 and theirs["end_users"] != found["end_users"]
    assert (await tenant.call("GET", "/sessions/s-1"))["requests"] == 3


@only_rust
async def test_a_long_session_is_read_in_pages(tenant: Tenant, monkeypatch):
    monkeypatch.setattr("app.services.sessions.TIMELINE", 2)
    models = ["openai-sim/sim-gpt-small"] * 2 + ["anthropic-sim/sim-claude-small"] * 2
    for model in models:
        await tenant.request(await labelled(tenant, model, x_relay_session_id="long"))
    first = await tenant.call("GET", "/sessions/long")
    second = await tenant.call("GET", "/sessions/long", params={"cursor": first["next_cursor"]})
    ids = [i["id"] for page in (first, second) for i in page["items"]]
    assert len(set(ids)) == 4 and second["next_cursor"] is None
    # A change between two pages is still seen.
    assert second["items"][0]["changed_from"] == "openai-sim/sim-gpt-small"
    assert first["requests"] == second["requests"] == 4


@only_rust
async def test_labels_that_do_not_fit(tenant: Tenant):
    r = await labelled(tenant, x_relay_session_id="<script>")
    assert r.status_code == 400 and r.json()["error"]["param"] == "x-relay-session-id"
    # Claude Code sends this on its own, so it never fails a request.
    r = await labelled(tenant, x_claude_code_session_id="cc-1")
    assert (await tenant.request(r))["session_id"] == "cc-1"
    r = await labelled(tenant, x_claude_code_session_id="<script>")
    assert (await tenant.request(r))["session_id"] is None


@only_rust
async def test_playground_requests_can_have_a_session(tenant: Tenant):
    r = await tenant.http.post(
        f"/api/teams/{tenant.team_id}/playground/chat/completions",
        json={"model": "openai-sim/sim-gpt-small", "messages": [{"role": "user", "content": "x"}]},
        headers={"x-relay-session-id": "play-1"},
    )
    assert r.status_code == 200, r.text
    found = await tenant.request(r)
    assert found["session_id"] == "play-1"
    (item,) = (await tenant.call("GET", "/sessions/play-1"))["items"]
    assert item["source"] == "playground"


# --- imported usage ---


def usage_file(*ids: str, **changes):
    now = datetime.now(UTC) - timedelta(hours=1)
    records = [
        {"id": i, "time": now.isoformat(), "provider": "anthropic", "model": "m",
         "input_tokens": 10, "output_tokens": 5, "cost_usd": "0.0000015"}
        for i in ids
    ]  # fmt: skip
    return {"source": "other", "file_name": "usage.csv", "file_sha256": "0" * 64,
            "records": records, **changes}  # fmt: skip


async def test_imported_usage_stays_apart(app, tenant: Tenant):
    key = await tenant.new_key(scopes=["import"])

    async def send(body, status=200, secret=key["key"]):
        r = await tenant.http.post("/api/client/imported-usage", json=body,
                                   headers={"Authorization": f"Bearer {secret}"})  # fmt: skip
        assert r.status_code == status, r.text
        return r.json()

    before = await tenant.call("GET", "/analytics/overview")
    assert (await send(usage_file("a", "b", dry_run=True)))["added"] == 2
    assert not (await tenant.call("GET", "/imported-usage"))["files"]
    assert (await send(usage_file("a", "b")))["added"] == 2
    assert (await send(usage_file("a", "b", dry_run=True)))["duplicates"] == 2
    again = await send(usage_file("a", "b", "c", "c"))
    assert (again["added"], again["duplicates"]) == (1, 3)
    found = await tenant.call("GET", "/imported-usage")
    assert found["records"] == 3 and found["cost_micro"] == 6  # each rounded up, as everywhere
    (file,) = found["files"]
    assert (file["records"], file["duplicates"], file["source"]) == (3, 3, "other")
    # Nothing that Relay charges, limits or reports by itself has changed.
    after = await tenant.call("GET", "/analytics/overview")
    assert {**after, "window": None} == {**before, "window": None}

    for wrong in (
        usage_file("a", prompt="x"),
        usage_file("a", file_name="../x"),
        usage_file(),
        {**usage_file(), "records": [{**usage_file("a")["records"][0], "content": "x"}]},
        {**usage_file(), "records": [{**usage_file("a")["records"][0], "input_tokens": -1}]},
    ):
        await send(wrong, 422)
    ahead = {**usage_file("z")["records"][0], "time": "2999-01-01T00:00:00Z"}
    await send({**usage_file(), "records": [ahead]}, 400)
    reader = await tenant.new_key(scopes=["read", "chat"])
    assert (await send(usage_file("q"), 403, reader["key"]))["error"]["code"] == "scope_missing"

    other = await sign_up(app)
    await other.call("DELETE", f"/imported-usage/{file['id']}", 404)
    await tenant.call("DELETE", f"/imported-usage/{file['id']}", 204)
    assert (await tenant.call("GET", "/imported-usage"))["records"] == 0


# --- MCP ---


async def turn_on(tenant: Tenant) -> str:
    await tenant.call("PATCH", "", json={"mcp_enabled": True})
    return (await tenant.new_key(scopes=["read"]))["key"]


@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_mcp_with_the_official_client(app, tenant: Tenant, mode: str):
    asked = await tenant.request(await tenant.chat(model="openai-sim/sim-gpt-small"))
    key = await turn_on(tenant)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(
        transport=transport, headers={"Authorization": f"Bearer {key}"}
    ) as http:
        target = streamable_http_client("http://test/mcp", http_client=http)
        async with Client(target, mode=mode) as mcp:
            tools = (await mcp.list_tools()).tools
            assert {t.name for t in tools} >= {"get_spend", "get_budgets", "get_request"}
            assert all(t.annotations and t.annotations.read_only_hint for t in tools)
            spend = await mcp.call_tool("get_spend", {"range": "1h"})
            assert spend.structured_content["cost_micro"] == asked["cost_micro"] > 0
            one = await mcp.call_tool("get_request", {"request_id": asked["id"]})
            assert one.structured_content["attempts"] and not one.is_error
            assert "error_message" not in one.structured_content
            wrong = await mcp.call_tool("get_spend", {"range": "forever"})
            assert wrong.is_error and "range" in wrong.content[0].text
            for name in ("list_models", "get_budgets", "list_requests"):
                assert not (await mcp.call_tool(name, {})).is_error


async def test_mcp_needs_permission(app, tenant: Tenant):
    async def ask(key: str, headers=None, **message):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", **message}
        return await tenant.http.post(
            "/mcp", json=body, headers={"Authorization": f"Bearer {key}", **(headers or {})}
        )

    key = (await tenant.new_key(scopes=["read"]))["key"]
    assert (await ask(key)).json()["error"]["code"] == "mcp_disabled"
    key = await turn_on(tenant)
    assert len((await ask(key)).json()["result"]["tools"]) == 6
    assert (await ask(tenant.key)).json()["error"]["code"] == "scope_missing"
    assert (await ask("wrong")).status_code == 401
    assert (await ask(key, {"Origin": "https://evil.example"})).status_code == 403
    assert (await tenant.http.get("/mcp")).status_code == 405

    other = await sign_up(app)
    other_key = await turn_on(other)
    mine = await tenant.request(await tenant.chat())
    call = {"method": "tools/call",
            "params": {"name": "get_request", "arguments": {"request_id": mine["id"]}}}  # fmt: skip
    assert (await ask(other_key, **call)).json()["result"]["isError"]

    meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    now = {"MCP-Protocol-Version": "2026-07-28"}
    r = await ask(key, now, params=meta)
    assert (r.status_code, r.json()["error"]["code"]) == (400, -32020)
    r = await ask(key, {**now, "Mcp-Method": "nope"}, method="nope", params=meta)
    assert (r.status_code, r.json()["error"]["code"]) == (404, -32601)
    future = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2030-01-01"}}
    r = await ask(key, {"MCP-Protocol-Version": "2030-01-01"}, params=future)
    assert (r.status_code, r.json()["error"]["code"]) == (400, -32022)
