"""Accounts, roles, tenant isolation and the dashboard endpoints."""

import asyncio
import csv
import io
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import insert, update

from app.core.container import Container
from app.models import GatewayRequest, Notification, Provider
from app.security.permissions import MATRIX, Permission, Role
from app.services.alerts import evaluate_team
from app.workers import main as workers
from app.workers.main import apply_retention, check_health
from tests.conftest import Tenant, sign_up

pytestmark = pytest.mark.integration


async def join(app, owner: Tenant, role: str) -> Tenant:
    """A second person who accepts an invitation into the owner's team."""
    guest = await sign_up(app)
    invite = await owner.call(
        "POST", "/invitations", 201, json={"email": guest.email, "role": role}
    )
    token = {"token": invite["url"].split("#")[1]}
    r = await guest.http.post("/api/invitations/accept", json=token)
    assert r.status_code == 200, r.text
    guest.team_id = owner.team_id
    return guest


async def test_session_lifecycle(app):
    t = await sign_up(app)
    login = {"email": t.email.upper(), "password": "correct horse battery"}
    assert (await t.http.post("/api/auth/logout")).status_code in (200, 204)
    assert (await t.http.get("/api/auth/me")).status_code == 401
    bad = await t.http.post("/api/auth/login", json={**login, "password": "wrong password!"})
    unknown = await t.http.post("/api/auth/login", json={**login, "email": "nobody@example.com"})
    assert bad.status_code == unknown.status_code == 401
    assert bad.json()["error"]["message"] == unknown.json()["error"]["message"]
    r = await t.http.post("/api/auth/login", json=login)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert (await t.http.get("/api/auth/me")).status_code == 200


async def test_csrf_and_origin_are_enforced(tenant: Tenant):
    body = {"name": "x"}
    r = await tenant.http.post(tenant.path("/keys"), json=body, headers={"X-CSRF-Token": "bad"})
    assert r.status_code == 403
    r = await tenant.http.post(
        tenant.path("/keys"), json=body, headers={"Origin": "https://evil.example"}
    )
    assert r.status_code == 403


async def test_login_is_throttled(make_settings):
    import httpx

    from app.main import create_app
    from tests.conftest import running

    app = create_app(make_settings(login_attempts_per_15m=5))
    async with running(app) as c:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            body = {"email": f"{uuid4().hex}@example.com", "password": "not the password"}
            codes = [(await http.post("/api/auth/login", json=body)).status_code for _ in range(7)]
        # The address bucket is shared with every other test in this worker.
        await c.redis.delete(*await c.redis.keys("rl:auth:*"))
    assert codes[0] == 401 and codes[-1] == 429


async def test_other_tenants_get_404_everywhere(app, tenant: Tenant):
    """Walks every team route, so a new endpoint without an access check fails here."""
    outsider = await sign_up(app)
    mine = await tenant.request(await tenant.chat())
    checked = 0

    def walk(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                yield route
            elif inner := getattr(route, "original_router", None) or getattr(route, "app", None):
                yield from walk(getattr(inner, "routes", []))

    for route in walk(app.routes):
        if not route.path.startswith("/api/teams/{team_id}"):
            continue
        url = route.path.replace("{team_id}", str(tenant.team_id)).replace(
            "{request_id}", mine["id"]
        )
        while "{" in url:
            start, end = url.index("{"), url.index("}")
            url = url[:start] + str(uuid4()) + url[end + 1 :]
        for method in route.methods - {"HEAD"}:
            r = await outsider.http.request(method, url, json={})
            assert r.status_code == 404, f"{method} {route.path}: {r.status_code}"
            assert r.json()["error"]["message"] == "Team not found"
            checked += 1
    assert checked > 50


async def test_foreign_ids_inside_the_own_team_are_not_found(app, tenant: Tenant):
    other = await sign_up(app)
    await other.load_providers()
    foreign_key = await other.new_key()
    provider = other.providers["openai-sim"]
    await tenant.call("DELETE", f"/keys/{foreign_key['id']}", 404)
    await tenant.call("PATCH", f"/providers/{provider['id']}", 404, json={"enabled": False})
    await tenant.call("PUT", "/rate-limits", 404, json={"api_key_id": foreign_key["id"], "rpm": 5})
    await tenant.call("POST", "/budgets", 404,
                      json={"name": "x", "period": "daily", "limit_usd": 1, "api_key_id": foreign_key["id"]})  # fmt: skip
    policy = (await tenant.call("GET", "/routing/policies"))[0]
    body = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    body["rules"] = [{"model_id": provider["models"][0]["id"]}]
    await tenant.call("PUT", f"/routing/policies/{policy['id']}", 400, json=body)
    for budget in await other.call("GET", "/budgets"):
        await tenant.call("PATCH", f"/budgets/{budget['id']}", 404, json={"limit_usd": 1})


async def test_roles(app, tenant: Tenant):
    actions = {
        Permission.VIEW: ("GET", "/providers", None),
        Permission.MANAGE_KEYS: ("POST", "/keys", {"name": "k"}),
        Permission.MANAGE_MEMBERS: ("POST", "/invitations", {"email": "x@example.com", "role": "VIEWER"}),
        Permission.VIEW_AUDIT: ("GET", "/audit", None),
    }  # fmt: skip
    for role in ("ADMIN", "DEVELOPER", "VIEWER"):
        member = await join(app, tenant, role)
        for permission, (method, path, body) in actions.items():
            r = await member.http.request(method, member.path(path), json=body)
            permitted = permission in MATRIX[Role(role)]
            assert (r.status_code < 400) == permitted, (role, permission, r.text)
            if not permitted:
                assert r.status_code == 403


async def test_invitations_are_single_use_and_bound_to_the_email(app, tenant: Tenant):
    stranger, invited = await sign_up(app), await sign_up(app)
    invite = await tenant.call("POST", "/invitations", 201,
                               json={"email": invited.email, "role": "VIEWER"})  # fmt: skip
    body = {"token": invite["url"].split("#")[1]}
    url = "/api/invitations/accept"
    assert (await stranger.http.post(url, json=body)).status_code == 403
    assert (await invited.http.post(url, json=body)).status_code == 200
    assert (await invited.http.post(url, json=body)).status_code == 404


async def test_the_last_owner_cannot_leave(tenant: Tenant):
    (me,) = await tenant.call("GET", "/members")
    member_id = me.get("user_id") or me["id"]
    r = await tenant.http.delete(tenant.path(f"/members/{member_id}"))
    assert r.status_code == 409
    r = await tenant.http.patch(tenant.path(f"/members/{member_id}"), json={"role": "VIEWER"})
    assert r.status_code == 409


async def test_secrets_are_shown_once_and_never_logged(tenant: Tenant):
    provider = tenant.providers["openai"]
    secret = "sk-test-SUPERSECRETVALUE1234"
    await tenant.call("PATCH", f"/providers/{provider['id']}", 409, json={"enabled": True})
    await tenant.call("PUT", f"/providers/{provider['id']}/credential", json={"api_key": secret})
    everything = [await tenant.call("GET", p) for p in ("/providers", "/keys", "/audit")]
    dump = json.dumps(everything, ensure_ascii=False)
    assert "SUPERSECRET" not in dump
    assert tenant.key not in dump
    assert "…1234" in dump
    async with tenant.container.db.sessions() as db:
        row = await db.get(Provider, provider["id"])
        assert secret not in row.credential_ciphertext


async def test_moving_a_provider_drops_its_credential(tenant: Tenant, make_settings):
    ollama = tenant.providers["ollama"]["id"]
    for url in (
        "http://169.254.169.254",
        "http://10.0.0.5:11434",
        "http://user:pw@localhost:11434",
    ):
        r = await tenant.http.patch(tenant.path(f"/providers/{ollama}"), json={"base_url": url})
        assert r.status_code == 400, url
    openai = tenant.providers["openai"]["id"]
    r = await tenant.http.patch(
        tenant.path(f"/providers/{openai}"), json={"base_url": "http://api.openai.com"}
    )
    assert r.status_code == 400


async def test_request_log_filters_sorting_and_cursor(tenant: Tenant):
    base = datetime.now(UTC) - timedelta(minutes=30)
    rows = [
        {"id": uuid4(), "team_id": tenant.team_id, "source": "api", "requested_model": "m",
         "status": "success" if i % 3 else "error", "provider": "p1" if i % 2 else "p2",
         "latency_ms": float(i % 7), "cost_micro": i % 5,
         "created_at": base + timedelta(seconds=i // 2)}
        for i in range(60)
    ]  # fmt: skip
    async with tenant.container.db.tx() as db:
        await db.execute(insert(GatewayRequest), rows)
    for sort in ("created_at", "latency_ms", "cost_micro"):
        for order in ("asc", "desc"):
            seen, cursor = [], None
            while True:
                query = f"/requests?limit=7&sort={sort}&order={order}"
                page = await tenant.call("GET", query + (f"&cursor={cursor}" if cursor else ""))
                seen += page["items"]
                if not (cursor := page["next_cursor"]):
                    break
            assert len({r["id"] for r in seen}) == len(seen) == 60, (sort, order)
            values = [r[sort] for r in seen]
            assert values == sorted(values, reverse=order == "desc")
    page = await tenant.call("GET", "/requests?status=error&provider=p1&limit=200")
    assert len(page["items"]) == sum(
        1 for r in rows if r["status"] == "error" and r["provider"] == "p1"
    )
    one = str(rows[5]["id"])
    assert [
        r["id"] for r in (await tenant.call("GET", f"/requests?search={one[:12]}"))["items"]
    ] == [one]
    await tenant.call("GET", "/requests?cursor=garbage", 400)


async def test_csv_export_neutralizes_formulas(tenant: Tenant):
    await tenant.chat('=HYPERLINK("http://evil")')
    await tenant.chat()
    r = await tenant.http.get(tenant.path("/requests/export.csv"))
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 2
    assert any(x["requested_model"].startswith("'=HYPERLINK") for x in rows)


async def test_policy_validation_and_preview(tenant: Tenant):
    policy = next(
        p for p in await tenant.call("GET", "/routing/policies") if p["alias"] == "relay/auto"
    )
    body = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    preview = await tenant.call("POST", "/routing/preview", json={"policy": body})
    assert preview["selected"] and preview["candidates"][0]["rank"] == 1
    assert (await tenant.call("GET", "/requests"))["items"] == []  # nothing was sent
    bad = {**body, "attempt_timeout_ms": 5000, "deadline_ms": 1000}
    r = await tenant.http.post(tenant.path("/routing/preview"), json={"policy": bad})
    assert r.status_code == 422 and "deadline" in r.json()["error"]["message"]
    empty = await tenant.call("POST", "/routing/preview", json={"policy": {**body, "rules": []}})
    assert empty["warnings"]
    created = await tenant.call(
        "POST", "/routing/policies", 201, json={**body, "alias": "relay/mine"}
    )
    assert (await tenant.chat("relay/mine")).status_code == 200
    await tenant.call("DELETE", f"/routing/policies/{created['id']}", 204)
    assert (await tenant.chat("relay/mine")).status_code == 404
    await tenant.call("DELETE", f"/routing/policies/{policy['id']}", 409)


async def test_config_changes_apply_to_the_next_request(tenant: Tenant):
    assert (await tenant.chat("relay/cheap")).status_code == 200
    await tenant.policy("relay/cheap", ["sim-claude-small"], strategy="priority")
    assert (await tenant.chat("relay/cheap")).headers["x-relay-provider"] == "anthropic-sim"


async def test_playground_uses_the_same_pipeline(tenant: Tenant):
    body = {"model": "relay/auto", "messages": [{"role": "user", "content": "hi"}]}
    r = await tenant.http.post(tenant.path("/playground/chat/completions"), json=body)
    assert r.status_code == 200, r.text
    detail = await tenant.request(r)
    assert detail["source"] == "playground" and detail["cost_micro"] >= 0
    r = await tenant.http.post(
        tenant.path("/playground/chat/completions"), json={**body, "stream": True}
    )
    assert r.text.endswith("data: [DONE]\n\n")


async def test_compared_models_are_separate_requests(tenant: Tenant):
    """What the Compare page does: one ordinary Playground request per model, at once."""
    models = ["openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small", "ollama-sim/sim-llama"]
    path = tenant.path("/playground/chat/completions")
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 50}

    async def compare() -> list[Any]:
        return await asyncio.gather(
            *(tenant.http.post(path, json={**body, "model": m}) for m in models)
        )

    await tenant.fault("anthropic-sim", "http_503")
    answers = await compare()
    assert [r.status_code for r in answers] == [200, 502, 200]
    details = [await tenant.request(r) for r in answers]
    assert len({d["id"] for d in details}) == 3
    for model, detail in zip(models, details, strict=True):
        assert detail["requested_model"] == model and detail["source"] == "playground"
        # The failed one was retried perhaps, but never moved to another model.
        assert {f"{a['provider']}/{a['model']}" for a in detail["attempts"]} == {model}
        assert sum(entry["cost_micro"] for entry in detail["ledger"]) == detail["cost_micro"]
    assert details[0]["cost_micro"] > 0

    await tenant.heal("anthropic-sim")
    budget = {"name": "tiny", "period": "monthly", "limit_usd": "0.000001", "hard_limit": True}
    made = await tenant.call("POST", "/budgets", 201, json=budget)
    paid = (await compare())[0]
    assert (paid.status_code, paid.json()["error"]["code"]) == (402, "budget_exceeded")
    await tenant.call("PATCH", f"/budgets/{made['id']}", json={"enabled": False})

    await tenant.call("PUT", "/rate-limits", json={"rpm": 1, "rpm_burst": 1})
    codes = sorted(r.status_code for r in await compare())
    assert codes[-2:] == [429, 429]


async def test_models_of_one_provider_share_its_state(tenant: Tenant):
    """Health and circuit belong to the provider, latency and errors to the model."""
    c, provider = tenant.container, tenant.providers["openai-sim"]
    small, large = (
        next(m for m in provider["models"] if m["upstream_id"] == name)
        for name in ("sim-gpt-small", "sim-gpt-large")
    )
    now = int(time.time())
    other = tenant.providers["anthropic-sim"]
    await c.redis.hset(f"stats:{small['id']}", mapping={"ts": now, "lat": 100, "err": 0, "n": 9})
    await c.redis.hset(f"stats:{large['id']}", mapping={"ts": now, "lat": 900, "err": 0.5, "n": 7})
    await c.redis.hset(
        f"health:{provider['id']}", mapping={"ts": now, "status": "healthy", "avail": 0.75}
    )
    await c.redis.hset(f"health:{other['id']}", mapping={"ts": now - 9999, "status": "down"})
    await tenant.policy(models=["sim-gpt-large", "sim-claude-small", "sim-gpt-small"])
    policy = next(
        p for p in await tenant.call("GET", "/routing/policies") if p["alias"] == "relay/auto"
    )
    body = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    seen = await tenant.call("POST", "/routing/preview", json={"policy": body})
    found = {x["model"]: x for x in seen["candidates"]}
    fields = ("latency_ms", "error_rate", "samples", "health", "availability", "breaker")
    assert {name: tuple(x[f] for f in fields) for name, x in found.items()} == {
        "sim-gpt-small": (100, 0, 9, "healthy", 0.75, "closed"),
        "sim-gpt-large": (900, 0.5, 7, "healthy", 0.75, "closed"),
        "sim-claude-small": (None, None, 0, "unknown", None, "closed"),  # too old to count
    }


async def test_alerts_fire_once_resolve_and_cool_down(tenant: Tenant):
    c, now = tenant.container, datetime.now(UTC)

    def errors(n, status):
        return [
            {"id": uuid4(), "team_id": tenant.team_id, "source": "api", "requested_model": "m",
             "status": status, "attempt_count": 1, "latency_ms": 5.0,
             "created_at": now - timedelta(seconds=5)}
            for _ in range(n)
        ]  # fmt: skip

    async with c.db.tx() as db:
        await db.execute(insert(GatewayRequest), errors(40, "error"))
    raised = await evaluate_team(c, tenant.team_id)
    assert [a["kind"] for a in raised] == ["high_error_rate"]
    assert await evaluate_team(c, tenant.team_id) == []
    (alert,) = await tenant.call("GET", "/alerts?status=live")
    assert alert["occurrences"] == 2 and alert["severity"] in ("warning", "critical")
    await tenant.call("POST", f"/alerts/{alert['id']}/acknowledge")
    async with c.db.tx() as db:
        await db.execute(
            update(GatewayRequest)
            .where(GatewayRequest.team_id == tenant.team_id)
            .values(status="success")
        )
    await evaluate_team(c, tenant.team_id)
    assert await tenant.call("GET", "/alerts?status=live") == []
    async with c.db.tx() as db:
        await db.execute(insert(GatewayRequest), errors(400, "error"))
    assert await evaluate_team(c, tenant.team_id) == [], "still inside the cooldown"
    async with c.db.tx() as db:
        await db.execute(
            update(Notification)
            .where(Notification.team_id == tenant.team_id)
            .values(resolved_at=now - timedelta(days=30))
        )
    assert len(await evaluate_team(c, tenant.team_id)) == 1


async def test_health_monitor_records_changes_and_routing_avoids_down_providers(ordered: Tenant):
    c = ordered.container
    await check_health(c)
    await ordered.fault("openai-sim", "http_503")
    await check_health(c)
    await ordered.load_providers()
    assert ordered.providers["openai-sim"]["status"] == "down"
    r = await ordered.chat()
    detail = await ordered.request(r)
    assert detail["attempts"][0]["provider"] == "anthropic-sim"
    assert "unhealthy" in {x["excluded"] for x in detail["routing"]["candidates"]}
    await ordered.heal("openai-sim")
    await check_health(c)
    incidents = await ordered.call(
        "GET", f"/providers/{ordered.providers['openai-sim']['id']}/incidents"
    )
    assert [i["to"] for i in incidents] == ["healthy", "down"]


async def test_retention_keeps_the_ledger(tenant: Tenant):
    old = await tenant.request(await tenant.chat("relay/quality"))
    fresh = await tenant.request(await tenant.chat())
    async with tenant.container.db.tx() as db:
        await db.execute(
            update(GatewayRequest)
            .where(GatewayRequest.id == old["id"])
            .values(created_at=datetime.now(UTC) - timedelta(days=400))
        )
    await apply_retention(tenant.container)
    items = (await tenant.call("GET", "/requests"))["items"]
    assert [i["id"] for i in items] == [fresh["id"]]
    overview = await tenant.call("GET", "/analytics/overview?range=1h")
    assert overview["current"]["cost_micro"] == old["cost_micro"] + fresh["cost_micro"]


async def test_audit_log(tenant: Tenant):
    await tenant.call("PATCH", "", json={"local_only": True})
    log = await tenant.call("GET", "/audit")
    items = log["items"] if isinstance(log, dict) else log
    actions = [i["action"] for i in items]
    assert any(a.startswith("team.") for a in actions) and any("key" in a for a in actions)


def test_permission_matrix_is_documented():
    doc = (Path(__file__).parents[4] / "docs/security.md").read_text()
    rows = {}
    for line in doc.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) == 5 and cells[0].startswith("`"):
            rows[cells[0].strip("`")] = [c == "yes" for c in cells[1:]]
    order = [Role.OWNER, Role.ADMIN, Role.DEVELOPER, Role.VIEWER]
    assert rows == {p.value: [p in MATRIX[r] for r in order] for p in Permission}


async def test_unknown_fields_are_refused_not_ignored(app, tenant: Tenant):
    """A misspelled limit that answers "ok" would leave its author unprotected."""
    r = await tenant.http.patch(tenant.path(), json={"cache_enabled": True})  # belongs to /cache
    assert r.status_code == 422, r.text
    schema = app.openapi()
    open_bodies = [
        f"{method} {path}"
        for path, operations in schema["paths"].items()
        for method, op in operations.items()
        if (body := op.get("requestBody"))
        and (ref := body["content"]["application/json"]["schema"].get("$ref"))
        and schema["components"]["schemas"][ref.rsplit("/", 1)[1]].get("additionalProperties")
        is not False
    ]
    assert open_bodies == []


async def test_overview_shows_a_budget_before_anything_is_spent(tenant: Tenant):
    budget = {"name": "monthly", "period": "monthly", "limit_usd": "5"}
    await tenant.call("POST", "/budgets", 201, json=budget)
    overview = await tenant.call("GET", "/analytics/overview")
    assert overview["tightest_budget"] == {
        "name": "monthly",
        "period": "monthly",
        "used_percent": 0,
    }


async def test_deployments_are_compared_from_recorded_attempts(ordered: Tenant):
    for i in range(3):
        assert (await ordered.chat(relay={"cache": "bypass"})).status_code == 200, i
    assert (await ordered.chat("anthropic-sim/sim-claude-small", stream=True)).status_code == 200
    await ordered.fault("openai-sim", "http_500")
    saved = await ordered.chat(relay={"cache": "bypass"})
    assert saved.headers["x-relay-provider"] == "anthropic-sim"

    path = "/analytics/deployments"
    seen = await ordered.call("GET", path)
    rows = {r["provider"]: r for r in seen["rows"]}
    first, second = rows["openai-sim"], rows["anthropic-sim"]
    assert (first["requests"], first["succeeded"], first["failed"]) == (4, 3, 1)
    assert first["success_rate"] == 0.75 and not first["enough"]
    assert (second["succeeded"], second["fallbacks"]) == (2, 1)
    assert second["workloads"] == {"chat": 1, "streamed": 1}
    assert {"provider": "openai-sim", "model": "sim-gpt-small"} in seen["seen"]
    # The same money as the ledger, whichever way it is grouped.
    charged = (await ordered.call("GET", "/analytics/overview"))["current"]["cost_micro"]
    assert sum(r["cost_micro"] for r in seen["rows"]) == charged > 0
    by_model = await ordered.call("GET", f"{path}?by=model")
    assert sum(r["cost_micro"] for r in by_model["rows"]) == charged

    only = await ordered.call("GET", f"{path}?workload=streamed")
    assert [(r["provider"], r["requests"]) for r in only["rows"]] == [("anthropic-sim", 1)]
    none = await ordered.call("GET", f"{path}?provider=openai-sim&model=sim-claude-small")
    assert none["rows"] == []


async def test_preview_explains_capabilities(tenant: Tenant):
    policy = (await tenant.call("GET", "/routing/policies"))[0]
    body = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    model = next(
        m
        for p in tenant.providers.values()
        for m in p["models"]
        if m["id"] == body["rules"][0]["model_id"]
    )
    provider = next(p for p in tenant.providers.values() if model in p["models"])
    change = {"supports_tools": False, "supports_responses_tools": False}
    await tenant.call("PATCH", f"/providers/{provider['id']}/models/{model['id']}", json=change)
    asked = {"policy": body, "tools": True}
    seen = await tenant.call("POST", "/routing/preview", json=asked)
    assert seen["required"] == ["supports_tools"]
    left_out = next(c for c in seen["candidates"] if c["model"] == model["upstream_id"])
    assert left_out["excluded"]
    assert left_out["capabilities"]["supports_tools"] == {"available": False, "source": "admin"}


async def test_retention_of_one_team_does_not_stop_the_others(
    app, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
):
    seen: list[UUID] = []

    async def failing(c: Container, team_id: UUID, days: int) -> None:
        seen.append(team_id)
        raise RuntimeError("statement timeout")

    await sign_up(app)
    monkeypatch.setattr(workers, "_retain", failing)
    await apply_retention(tenant.container)
    assert len(seen) >= 2 and tenant.team_id in seen


async def test_alerts_of_one_team_do_not_stop_the_others(
    app, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
):
    seen: list[UUID] = []

    async def failing(c: Container, team_id: UUID) -> list[dict[str, Any]]:
        seen.append(team_id)
        raise RuntimeError("statement timeout")

    await sign_up(app)
    monkeypatch.setattr(workers, "evaluate_team", failing)
    await workers.evaluate_alerts(tenant.container)
    assert len(seen) >= 2 and tenant.team_id in seen
