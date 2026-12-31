import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.container import Container
from app.main import create_app
from app.services.demo import seed
from app.services.simulations import run_simulations
from tests.conftest import Tenant, running

pytestmark = pytest.mark.integration


async def test_demo_seed_is_idempotent_and_consistent(make_settings, tenant: Tenant):
    settings = make_settings(demo_mode=True)
    app = create_app(settings)
    async with running(app) as c:
        assert await seed(settings, c.db, scale=0.2) is True
        assert await seed(settings, c.db, scale=0.2) is False
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            r = await http.post("/api/demo/session")
            http.headers["X-CSRF-Token"] = r.json()["csrf_token"]
            teams = (await http.get("/api/auth/me")).json()["teams"]
            assert [t["name"] for t in teams] == ["Acme Platform", "Acme Research"]
            base = f"/api/teams/{teams[0]['id']}"
            overview = (await http.get(f"{base}/analytics/overview?range=30d")).json()
            series = (await http.get(f"{base}/analytics/timeseries?range=30d")).json()
            parts = (await http.get(f"{base}/analytics/breakdown?range=30d")).json()
            now = overview["current"]
            assert now["requests"] > 1000 and 0.95 < now["success_rate"] < 1
            assert overview["generated_requests"] == overview["simulated_requests"]
            assert now["cost_micro"] == sum(x["cost_micro"] for x in parts["cost_by_provider"])
            assert abs(now["cost_micro"] - sum(p["cost_micro"] for p in series)) < 50_000
            for b in (await http.get(f"{base}/budgets")).json():
                assert 0 <= b["used_percent"] < 100, b["name"]
            unusual = (await http.get(f"{base}/costs/forecast")).json()["anomalies"]["days"]
            assert len(unusual) >= 1  # the batch job of three days ago
            semantic = (await http.get(f"{base}/semantic-caches")).json()["items"][0]
            found = semantic["statistics"]
            assert semantic["mode"] == "observe" and semantic["evidence"]["matches"] > 0
            assert found["results"]["abstain"] > 0 and found["net_micro"] < 0
            assert found["lookups"] == sum(n for r, n in found["results"].items() if r != "bypass")
            if settings.gateway_engine == "rust":
                await simulate_an_incompatible_policy(http, base, c)
            other = await http.get(tenant.path("/requests"))
            assert other.status_code == 404
            # The shared account cannot lock others out.
            r = await http.post("/api/auth/password",
                                json={"current_password": "x", "new_password": "long enough pw"})  # fmt: skip
            assert r.status_code == 403
        assert await seed(settings, c.db, reset=True, scale=0.05) is True
    assert (await tenant.http.get("/api/auth/me")).status_code == 200
    assert (await tenant.chat()).status_code == 200


async def simulate_an_incompatible_policy(http: AsyncClient, base: str, c: Container) -> None:
    """The one of the walkthrough: the local model alone is free, and too small for some."""
    saved = (await http.get(f"{base}/routing/policies")).json()
    policy = next(p for p in saved if p["alias"] == "relay/quality")
    local = next(p for p in saved if p["alias"] == "relay/local")
    candidate = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    candidate["rules"] = local["rules"]
    made = await http.post(f"{base}/simulations", json={"candidate": candidate, "days": 7})
    assert made.status_code == 201, made.text
    await run_simulations(c, asyncio.Event())
    report = (await http.get(f"{base}/simulations/{made.json()['id']}")).json()["report"]
    assert report["lost"]["requests"] > 0 and report["cost"]["delta_micro"] < 0
    assert {r["code"] for r in report["lost"]["reasons"]} == {"context_window"}
    # Nobody recorded how fast the local model was when these requests did not consider it.
    assert [u["fact"] for u in report["unknown"]] == ["signals of ollama-sim/sim-llama"]
    assert report["agreement"]["share"] > 0.5


async def test_demo_login_is_off_by_default(tenant: Tenant):
    assert (await tenant.http.post("/api/demo/session")).status_code == 404
