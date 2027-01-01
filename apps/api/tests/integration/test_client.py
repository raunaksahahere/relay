"""Browser-approved sign-in for the command line, and the read API it uses."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select, update

from app.models import ApiKey, AuditLog, Team, TeamMember
from tests.conftest import Tenant, eventually, sign_up


async def begin(tenant: Tenant, client: str = "test laptop") -> dict:
    r = await tenant.http.post("/api/client/login", json={"client": client})
    assert r.status_code == 201, r.text
    return r.json()


async def collect(tenant: Tenant, login: dict):
    return await tenant.http.post(
        "/api/client/login/token", json={"device_code": login["device_code"]}
    )


async def signed_in(tenant: Tenant, **grant) -> dict:
    login = await begin(tenant)
    await tenant.call("POST", f"/cli-logins/{login['user_code']}/approve", json=grant)
    r = await collect(tenant, login)
    assert r.status_code == 200, r.text
    return r.json()


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


async def test_login_gives_one_expiring_key_once(tenant: Tenant, container):
    login = await begin(tenant)
    assert login["device_code"] not in login["verification_uri_complete"]
    assert (await collect(tenant, login)).json()["error"]["code"] == "login_pending"
    shown = await tenant.call("GET", f"/cli-logins/{login['user_code'].lower()}")
    assert shown["client"] == "test laptop"
    await tenant.call(
        "POST", f"/cli-logins/{login['user_code']}/approve",
        json={"scopes": ["chat", "read"], "expires_in_days": 3, "limit_usd": "1.50"},
    )  # fmt: skip
    # The approval cannot be repeated or changed.
    await tenant.call("POST", f"/cli-logins/{login['user_code']}/approve", 404, json={})
    # No key exists before it is collected, in the database or in Redis.
    async with container.db.sessions() as db:
        named = (ApiKey.name == "test laptop", ApiKey.team_id == tenant.team_id)
        assert not await db.scalar(select(ApiKey.id).where(*named))
    # Two clients race for one approval.
    answers = await asyncio.gather(*(collect(tenant, login) for _ in range(5)))
    assert sorted(a.status_code for a in answers) == [200, 400, 400, 400, 400]
    got = next(a.json() for a in answers if a.status_code == 200)
    expires = datetime.fromisoformat(got["expires_at"])
    assert timedelta(days=2) < expires - datetime.now(UTC) <= timedelta(days=3)
    me = (await tenant.http.get("/api/client/me", headers=bearer(got["key"]))).json()
    assert me["key"]["scopes"] == ["chat", "read"]
    assert [b["limit_micro"] for b in me["budgets"]] == [1_500_000]
    assert (await tenant.chat(key=got["key"])).status_code == 200


async def test_login_can_be_declined(tenant: Tenant):
    login = await begin(tenant)
    await tenant.call("POST", f"/cli-logins/{login['user_code']}/deny")
    assert (await collect(tenant, login)).json()["error"]["code"] == "login_denied"
    assert (await collect(tenant, login)).json()["error"]["code"] == "login_expired"


async def test_login_expires(tenant: Tenant, container):
    login = await begin(tenant)
    for key in await container.redis.keys("cli:*"):
        assert 0 < await container.redis.ttl(key) <= 600
        assert login["device_code"] not in key
        await container.redis.delete(key)
    await tenant.call("GET", f"/cli-logins/{login['user_code']}", 404)
    assert (await collect(tenant, login)).json()["error"]["code"] == "login_expired"


async def test_a_permission_lost_after_approving_gives_no_key(app, tenant: Tenant, container):
    login = await begin(tenant)
    await tenant.call("POST", f"/cli-logins/{login['user_code']}/approve", json={})
    async with container.db.tx() as db:
        await db.execute(
            update(TeamMember).where(TeamMember.team_id == tenant.team_id).values(role="VIEWER")
        )
    # A viewer cannot approve either.
    other = await begin(tenant)
    await tenant.call("POST", f"/cli-logins/{other['user_code']}/approve", 403, json={})
    r = await collect(tenant, login)
    assert (r.status_code, r.json()["error"]["code"]) == (403, "login_denied")


async def test_login_input_is_checked(tenant: Tenant):
    for name in ("<b>x</b>", "a\nb", "x" * 61, ""):
        r = await tenant.http.post("/api/client/login", json={"client": name})
        assert r.status_code == 422, name
    login = await begin(tenant)
    path = f"/cli-logins/{login['user_code']}/approve"
    await tenant.call("POST", path, 422, json={"expires_in_days": 365})
    await tenant.call("POST", path, 422, json={"scopes": []})
    await tenant.call("POST", path, 400, json={"allowed_models": ["no/such"]})
    await tenant.call("POST", path, json={})  # refusals did not use the code up


async def test_reading_needs_the_scope(tenant: Tenant):
    plain = await tenant.new_key()
    for path in ("providers", "models", "usage", "costs", "forecast", f"requests/{uuid4()}"):
        r = await tenant.http.get(f"/api/client/{path}", headers=bearer(plain["key"]))
        assert (r.status_code, r.json()["error"]["code"]) == (403, "scope_missing"), path
        assert (await tenant.http.get(f"/api/client/{path}")).status_code == 401
    # Knowing what the key itself is needs none.
    r = await tenant.http.get("/api/client/me", headers=bearer(plain["key"]))
    assert "read" not in r.json()["key"]["scopes"]
    # And reading gives no access to inference.
    reader = await tenant.new_key(scopes=["read"])
    assert (await tenant.chat(key=reader["key"])).status_code == 403


async def test_reads_show_the_team_and_only_it(app, tenant: Tenant):
    got = await signed_in(tenant, allowed_models=["relay/auto"])
    auth = bearer(got["key"])
    done = await tenant.chat(key=got["key"])
    request_id = done.headers["x-relay-request-id"]

    async def settled():
        return await tenant.http.get(f"/api/client/requests/{request_id}", headers=auth)

    seen = (await eventually(settled, lambda r: r.status_code == 200)).json()
    assert seen["status"] == "success"
    assert not {"content", "params", "routing", "error_message"} & set(seen)

    models = (await tenant.http.get("/api/client/models", headers=auth)).json()
    assert [m["id"] for m in models if m["callable"]] == ["relay/auto"]
    # What the alias can reach is still told apart from what has no credential.
    state = {m["id"].split("/")[0]: m["available"] for m in models if m["kind"] != "alias"}
    assert state["openai-sim"] and not state["openai"]
    providers = (await tenant.http.get("/api/client/providers", headers=auth)).json()
    assert providers and not any("credential" in name for p in providers for name in p)

    team = (await tenant.http.get("/api/client/usage", headers=auth)).json()
    mine = (await tenant.http.get("/api/client/usage?mine=true", headers=auth)).json()
    assert mine["requests"] == 1 <= team["requests"]
    assert mine["cost_micro"] == seen["cost_micro"] == sum(m["cost_micro"] for m in mine["models"])

    costs = (await tenant.http.get("/api/client/costs", headers=auth)).json()
    assert costs["current"]["cost_micro"] == costs["breakdown"]["total_micro"] == team["cost_micro"]
    r = await tenant.http.get("/api/client/costs?by=api_key", headers=auth)
    assert r.status_code == 400
    # A budget of another key would name it.
    for name, key_id in (("whole team", None), ("someone else", tenant.key_id)):
        await tenant.call("POST", "/budgets", 201, json={
            "name": name, "period": "monthly", "limit_usd": 5, "api_key_id": key_id})  # fmt: skip
    ahead = (await tenant.http.get("/api/client/forecast", headers=auth)).json()
    names = [b["name"] for b in ahead["budgets"]]
    assert "whole team" in names and "someone else" not in names

    outsider = await signed_in(await sign_up(app))
    r = await tenant.http.get(f"/api/client/requests/{request_id}", headers=bearer(outsider["key"]))
    assert r.status_code == 404


async def test_signing_out_revokes_only_the_own_key(tenant: Tenant, container):
    got = await signed_in(tenant)
    version = select(Team.config_version).where(Team.id == tenant.team_id)
    async with container.db.sessions() as db:
        before = await db.scalar(version)
    r = await tenant.http.delete("/api/client/me", headers=bearer(got["key"]))
    assert r.status_code == 204
    async with container.db.sessions() as db:
        assert await db.scalar(version) > before  # no cache answers with what the key brought in
    assert (await tenant.http.get("/api/client/me", headers=bearer(got["key"]))).status_code == 401
    assert (await tenant.chat(key=got["key"])).status_code == 401
    assert (await tenant.chat()).status_code == 200
    async with container.db.sessions() as db:
        actions = list(
            await db.scalars(select(AuditLog.action).where(AuditLog.target_id == got["id"]))
        )
    assert sorted(actions) == ["api_key.created", "api_key.revoked"]


async def test_reads_are_limited(tenant: Tenant):
    key = bearer((await tenant.new_key(scopes=["read"]))["key"])
    codes = []
    # 120 at once, and two more for every second this takes.
    while len(codes) < 250 and 429 not in codes:
        codes.append((await tenant.http.get("/api/client/me", headers=key)).status_code)
    assert codes[-1] == 429 and set(codes[:120]) == {200}


async def test_setup_recognises_a_real_request_and_explains_a_failed_one(app):
    tenant = await sign_up(app)
    tenant.key = (await tenant.new_key())["key"]
    start = await tenant.call("GET", "/setup")
    assert start["completed_request"] is None and start["failed_request"] is None
    assert start["sources"]["simulated"]["models"]
    # Known, but without a credential.
    assert {"slug": "openai", "name": "OpenAI", "ready": False} in (
        start["sources"]["hosted"]["providers"]
    )
    assert start["sources"]["hosted"]["models"] == []

    assert (await tenant.chat(model="no/such")).status_code == 404
    seen = await eventually(
        lambda: tenant.call("GET", "/setup"), lambda s: s["failed_request"] is not None
    )
    assert seen["failed_request"]["error_code"] and seen["completed_request"] is None

    done = await tenant.chat(model=start["sources"]["simulated"]["models"][0])
    seen = await eventually(
        lambda: tenant.call("GET", "/setup"), lambda s: s["completed_request"] is not None
    )
    assert seen["completed_request"]["id"] == done.headers["x-relay-request-id"]
    assert seen["completed_request"]["simulated"] and seen["failed_request"] is None
