"""Budgets and accounting under concurrency."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from app.billing import budgets as billing
from app.models import BudgetPeriod, BudgetReservation, GatewayRequest, UsageLedger
from app.routing.types import BudgetSpec
from app.workers.main import reconcile
from tests.conftest import Tenant

pytestmark = pytest.mark.integration


async def make_budget(t: Tenant, usd: str, **extra) -> BudgetSpec:
    for b in await t.call("GET", "/budgets"):
        await t.call("DELETE", f"/budgets/{b['id']}", 204)
    body = {"name": "b", "period": "daily", "limit_usd": usd, **extra}
    await t.call("POST", "/budgets", 201, json=body)
    return (await t.container.configs.get(t.team_id)).budgets[0]


async def period(t: Tenant, budget: BudgetSpec) -> BudgetPeriod:
    async with t.container.db.sessions() as db:
        query = select(BudgetPeriod).where(BudgetPeriod.budget_id == budget.id)
        return (await db.scalars(query)).one()


async def hold(t: Tenant, budgets, amount: int, request_id=None, attempt=1, ttl=60) -> bool:
    now = datetime.now(UTC)
    try:
        async with t.container.db.tx() as db:
            request_id = request_id or uuid4()
            if attempt == 1:
                db.add(GatewayRequest(id=request_id, team_id=t.team_id, source="api",
                                      requested_model="m", status="in_progress"))  # fmt: skip
                await db.flush()
            await billing.reserve(
                db, budgets, team_id=t.team_id, request_id=request_id, attempt_no=attempt,
                amount_micro=amount, now=now, expires_at=now + timedelta(seconds=ttl),
            )  # fmt: skip
        return True
    except billing.BudgetExceeded:
        return False


def charge(t: Tenant, request_id, cost: int, attempt=1, **kw) -> billing.Charge:
    values = {
        "team_id": t.team_id, "api_key_id": None, "request_id": request_id, "attempt_no": attempt,
        "provider": "p", "model": "m", "input_tokens": 1, "output_tokens": 1,
        "estimated_micro": cost, "cost_micro": cost, "cost_status": "metered",
        "price_version": 1, "started_at": datetime.now(UTC),
    }  # fmt: skip
    return billing.Charge(**{**values, **kw})


async def test_concurrent_reservations_cannot_overspend(tenant: Tenant):
    budget = await make_budget(tenant, "0.001")  # 1000 microdollars
    results = await asyncio.gather(*(hold(tenant, [budget], 70) for _ in range(60)))
    assert sum(results) == 14  # 14 * 70 = 980; a fifteenth would reach 1050
    row = await period(tenant, budget)
    assert (row.reserved_micro, row.spent_micro) == (980, 0)


async def test_settlement_happens_once(tenant: Tenant):
    budget = await make_budget(tenant, "1")
    rid = uuid4()
    assert await hold(tenant, [budget], 500, rid)

    async def settle() -> bool:
        async with tenant.container.db.tx() as db:
            return await billing.settle(db, charge(tenant, rid, 120, estimated_micro=500))

    assert sorted(await asyncio.gather(*(settle() for _ in range(8)))) == [False] * 7 + [True]
    row = await period(tenant, budget)
    assert (row.reserved_micro, row.spent_micro) == (0, 120)


async def test_release_returns_the_hold(tenant: Tenant):
    budget = await make_budget(tenant, "1")
    rid = uuid4()
    await hold(tenant, [budget], 500, rid)
    async with tenant.container.db.tx() as db:
        await billing.release(db, rid, 1)
        await billing.release(db, rid, 1)
    row = await period(tenant, budget)
    assert (row.reserved_micro, row.spent_micro) == (0, 0)


async def test_failure_on_one_budget_rolls_back_the_other(tenant: Tenant):
    big = await make_budget(tenant, "1")
    await tenant.call("POST", "/budgets", 201,
                      json={"name": "tiny", "period": "monthly", "limit_usd": "0.0001"})  # fmt: skip
    specs = billing.applicable((await tenant.container.configs.get(tenant.team_id)).budgets, None)
    assert not await hold(tenant, specs, 500)
    async with tenant.container.db.sessions() as db:
        total = await db.scalar(
            select(func.coalesce(func.sum(BudgetPeriod.reserved_micro), 0)).where(
                BudgetPeriod.budget_id.in_([s.id for s in specs])
            )
        )
    assert total == 0 and big.id in [s.id for s in specs]


async def test_exhausted_budget_is_rejected_with_402(tenant: Tenant):
    await make_budget(tenant, "0.000001")
    r = await tenant.chat("relay/quality")
    assert r.status_code == 402 and r.json()["error"]["code"] == "budget_exceeded"
    detail = await tenant.request(r)
    assert detail["status"] == "budget_rejected" and detail["attempts"] == []
    (shown,) = await tenant.call("GET", "/budgets")
    assert (shown["reserved_micro"], shown["spent_micro"]) == (0, 0)
    assert len(await tenant.call("GET", "/budgets/rejections")) == 1


async def test_a_budget_block_during_fallback_is_recorded(tenant: Tenant):
    """The decision is saved before the first call, and changes when a later model is skipped."""
    await tenant.policy(
        models=["sim-gpt-small", "sim-gpt-large"], strategy="priority", max_retries=0
    )
    first = await tenant.request(await tenant.chat())
    cheap, dear = (c["estimated_micro"] for c in first["routing"]["candidates"])
    assert cheap < dear and [c["excluded"] for c in first["routing"]["candidates"]] == [None, None]
    room = first["cost_micro"] + (cheap + dear) // 2
    await make_budget(tenant, f"{room / 1e6:.6f}")
    await tenant.fault("openai-sim", "http_503")
    await tenant.policy(models=["sim-gpt-small", "sim-claude-large"])
    r = await tenant.chat()
    detail = await tenant.request(r)
    assert r.status_code >= 400 and len(detail["attempts"]) == 1
    assert [c["excluded"] for c in detail["routing"]["candidates"]] == [None, "budget"]


async def test_soft_budget_only_warns(tenant: Tenant):
    await make_budget(tenant, "0.000001", hard_limit=False)
    assert (await tenant.chat("relay/quality")).status_code == 200


async def test_key_budget_only_binds_its_key(tenant: Tenant):
    limited = await tenant.new_key()
    await make_budget(tenant, "0.000001", api_key_id=limited["id"])
    assert (await tenant.chat("relay/quality", key=limited["key"])).status_code == 402
    assert (await tenant.chat("relay/quality")).status_code == 200


async def test_concurrent_api_traffic_matches_ledger_and_budget(tenant: Tenant):
    """Every number a user sees must agree after a burst of parallel requests."""
    budget = await make_budget(tenant, "0.02")
    calls = (tenant.chat("sim-gpt-large", max_tokens=300) for _ in range(40))
    codes = [r.status_code for r in await asyncio.gather(*calls)]
    assert set(codes) <= {200, 402} and codes.count(200) > 0
    row = await period(tenant, budget)
    async with tenant.container.db.sessions() as db:
        ledger = await db.scalar(
            select(func.sum(UsageLedger.cost_micro)).where(UsageLedger.team_id == tenant.team_id)
        )
        requests = await db.scalar(
            select(func.sum(GatewayRequest.cost_micro)).where(
                GatewayRequest.team_id == tenant.team_id
            )
        )
        active = await db.scalar(
            select(func.count())
            .select_from(BudgetReservation)
            .where(
                BudgetReservation.budget_period_id == row.id, BudgetReservation.status == "active"
            )
        )
    assert row.reserved_micro == 0 and active == 0
    assert row.spent_micro == ledger == requests <= budget.limit_micro


async def test_budget_created_later_counts_earlier_spending(tenant: Tenant):
    for b in await tenant.call("GET", "/budgets"):
        await tenant.call("DELETE", f"/budgets/{b['id']}", 204)
    detail = await tenant.request(await tenant.chat("relay/quality"))
    await make_budget(tenant, "5", period="monthly")
    (b,) = await tenant.call("GET", "/budgets")
    assert b["spent_micro"] == detail["cost_micro"] > 0


async def test_price_changes_do_not_rewrite_history(tenant: Tenant):
    first = await tenant.request(await tenant.chat("sim-gpt-small"))
    provider = tenant.providers["openai-sim"]
    model = next(m for m in provider["models"] if m["upstream_id"] == "sim-gpt-small")
    await tenant.call("POST", f"/providers/{provider['id']}/models/{model['id']}/prices", 201,
                      json={"input_usd_per_mtok": "50", "output_usd_per_mtok": "100"})  # fmt: skip
    second = await tenant.request(await tenant.chat("sim-gpt-small"))
    again = await tenant.call("GET", f"/requests/{first['id']}")
    assert again["cost_micro"] == first["cost_micro"] < second["cost_micro"]
    assert second["ledger"][0]["price_version"] == first["ledger"][0]["price_version"] + 1


async def test_reconciler_settles_a_crashed_request(tenant: Tenant):
    budget = await make_budget(tenant, "1")
    dead, alive = uuid4(), uuid4()
    await hold(tenant, [budget], 700, dead, ttl=-1)
    await hold(tenant, [budget], 300, alive, ttl=600)
    async with tenant.container.db.tx() as db:
        await db.execute(
            update(GatewayRequest)
            .where(GatewayRequest.id == dead)
            .values(created_at=datetime.now(UTC) - timedelta(days=1))
        )
    assert await reconcile(tenant.container) >= 1
    assert await reconcile(tenant.container) == 0
    row = await period(tenant, budget)
    assert (row.reserved_micro, row.spent_micro) == (300, 700)
    detail = await tenant.call("GET", f"/requests/{dead}")
    assert detail["error_code"] == "orphaned" and detail["ledger"][0]["cost_status"] == "unknown"
    async with tenant.container.db.tx() as db:  # the original worker was only slow
        assert not await billing.settle(db, charge(tenant, dead, 5))
    assert (await period(tenant, budget)).spent_micro == 700


def test_period_bounds():
    at = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    assert billing.period_bounds("daily", at)[1] == datetime(2027, 1, 1, tzinfo=UTC)
    start, end = billing.period_bounds("monthly", at)
    assert (start, end) == (datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
