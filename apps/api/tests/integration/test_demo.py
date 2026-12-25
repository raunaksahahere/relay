import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from app.services.demo import seed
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
            other = await http.get(tenant.path("/requests"))
            assert other.status_code == 404
            # The shared account cannot lock others out.
            r = await http.post("/api/auth/password",
                                json={"current_password": "x", "new_password": "long enough pw"})  # fmt: skip
            assert r.status_code == 403
        assert await seed(settings, c.db, reset=True, scale=0.05) is True
    assert (await tenant.http.get("/api/auth/me")).status_code == 200
    assert (await tenant.chat()).status_code == 200


async def test_demo_login_is_off_by_default(tenant: Tenant):
    assert (await tenant.http.post("/api/demo/session")).status_code == 404
