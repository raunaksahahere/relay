"""Cost intelligence against the ledger that real requests wrote, and against made-up history."""

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select, text, update

from app.models import (
    GatewayRequest,
    ImportedUsage,
    Team,
    UsageImport,
    UsageLedger,
)
from app.workers.main import apply_retention
from tests.conftest import Tenant, only_rust, sign_up

pytestmark = pytest.mark.integration
GPT, CLAUDE = "openai-sim/sim-gpt-small", "anthropic-sim/sim-claude-small"
DIMENSIONS = ("provider", "model", "api_key", "project", "end_user", "status",
              "endpoint", "workload", "session", "prompt", "source")  # fmt: skip


async def ledger_total(t: Tenant, *where: Any) -> int:
    async with t.container.db.sessions() as db:
        return int(
            await db.scalar(
                select(func.coalesce(func.sum(UsageLedger.cost_micro), 0)).where(
                    UsageLedger.team_id == t.team_id, *where
                )
            )
            or 0
        )


async def charges(t: Tenant, rows: list[dict[str, Any]]) -> None:
    """Ledger entries whose requests were never logged, as after the retention period."""
    base = {
        "team_id": t.team_id, "api_key_id": None, "attempt_no": 1, "provider": "openai-sim",
        "model": "sim-gpt-small", "input_tokens": 1000, "output_tokens": 100,
        "estimated_micro": 0, "cost_micro": 0, "cost_status": "metered", "price_version": 1,
    }  # fmt: skip
    async with t.container.db.tx() as db:
        await db.execute(
            insert(UsageLedger),
            [{**base, "id": uuid4(), "request_id": uuid4(), **row} for row in rows],
        )


async def mixed_traffic(t: Tenant) -> None:
    """Two deployments, a stream, a tool, a structured answer and one attempt that failed after
    the provider may have done the work."""
    await t.policy(models=["sim-gpt-small", "sim-claude-small"], strategy="priority", max_retries=0)
    head = {"X-Relay-Session-Id": "s", "X-Relay-Project": "web"}
    t.http.headers.update(head)
    await t.chat(GPT)
    await t.chat(CLAUDE, stream=True)
    for name in head:
        t.http.headers.pop(name)
    tool = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}
    await t.chat(GPT, tools=[tool])
    await t.chat(GPT, response_format={"type": "json_object"})
    await t.fault("openai-sim", "mid_stream", latency_ms=2)
    await t.chat("relay/auto")
    await t.heal("openai-sim")


async def test_every_breakdown_adds_up_to_the_ledger(tenant: Tenant):
    await mixed_traffic(tenant)
    total = await ledger_total(tenant)
    now = (await tenant.call("GET", "/costs"))["current"]
    assert now["cost_micro"] == total > 0
    assert now["metered_micro"] + now["estimated_micro"] + now["unknown_micro"] == total
    assert now["requests"] == now["charged_requests"] == 5 and now["charges"] == 6
    # The attempt that broke off is charged as unknown, and is the only one that failed.
    assert now["unknown_micro"] == now["failed_micro"] > 0 == now["unattributable_micro"]
    assert now["repeated_charges"] == 1

    for by in DIMENSIONS:
        found = await tenant.call("GET", "/costs/breakdown", params={"by": by})
        assert sum(r["cost_micro"] for r in found["rows"]) == found["total_micro"] == total, by
        assert found["rest"] == {"values": 0, "cost_micro": 0, "previous_micro": 0}
        for row in found["rows"]:
            # Each number opens the charges behind it, and they add up to it.
            assert row["state"] in ("value", "none")
            only = {by: row["value"]} if row["value"] is not None else {"without": by}
            listed = await tenant.call("GET", "/costs/entries", params=only)
            assert sum(i["cost_micro"] for i in listed["items"]) == row["cost_micro"], (by, row)
            assert len(listed["items"]) == row["charges"]
            alone = await tenant.call("GET", "/costs", params=only)
            assert alone["current"]["cost_micro"] == row["cost_micro"]

    kinds = await tenant.call("GET", "/costs/breakdown", params={"by": "workload"})
    assert {r["value"] for r in kinds["rows"]} == {"chat", "streamed", "tools", "structured"}
    cut = await tenant.call("GET", "/costs/breakdown", params={"by": "workload", "limit": 1})
    assert cut["rest"]["values"] == 3
    assert cut["rows"][0]["cost_micro"] + cut["rest"]["cost_micro"] == total
    failed = await tenant.call("GET", "/costs/entries", params={"part": "failed"})
    assert [(i["attempt_status"], i["cost_status"]) for i in failed["items"]] == [
        ("failed", "unknown")
    ]


async def test_entries_come_in_pages_and_as_csv(tenant: Tenant):
    at = datetime.now(UTC) - timedelta(hours=1)
    # The same moment for all: only the ID keeps them apart.
    await charges(tenant, [{"cost_micro": i, "created_at": at, "model": "=1+1"} for i in range(7)])
    seen, cursor = [], None
    while True:
        params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
        page = await tenant.call("GET", "/costs/entries", params=params)
        seen += [i["cost_micro"] for i in page["items"]]
        if (cursor := page["next_cursor"]) is None:
            break
    assert sorted(seen) == list(range(7))
    await tenant.call("GET", "/costs/entries", 400, params={"cursor": "nonsense"})
    r = await tenant.http.get(tenant.path("/costs/entries.csv"))
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert len(rows) == 7 and rows[0]["model"] == "'=1+1"


async def test_what_only_the_deleted_log_knew_is_unavailable(tenant: Tenant, container):
    await tenant.chat(GPT)
    old = datetime.now(UTC) - timedelta(days=100)
    async with container.db.tx() as db:
        await db.execute(
            update(Team).where(Team.id == tenant.team_id).values(log_retention_days=30)
        )
        await db.execute(update(GatewayRequest).where(GatewayRequest.team_id == tenant.team_id)
                         .values(created_at=old))  # fmt: skip
    await apply_retention(container)
    total = await ledger_total(tenant)
    now = (await tenant.call("GET", "/costs"))["current"]
    assert now["cost_micro"] == now["unattributable_micro"] == total > 0
    (row,) = (await tenant.call("GET", "/costs/breakdown", params={"by": "workload"}))["rows"]
    assert (row["state"], row["value"], row["cost_micro"]) == ("unavailable", None, total)
    (row,) = (await tenant.call("GET", "/costs/breakdown", params={"by": "model"}))["rows"]
    assert (row["state"], row["value"]) == ("value", GPT)
    found = await tenant.call("GET", "/costs/entries", params={"gone": True})
    assert [i["in_log"] for i in found["items"]] == [False]
    # "Not given" is about requests that can still be seen.
    assert not (await tenant.call("GET", "/costs/entries", params={"without": "session"}))["items"]


async def test_a_revoked_key_keeps_its_name(tenant: Tenant):
    extra = await tenant.new_key(name="Old job")
    await tenant.chat(GPT, key=extra["key"])
    await tenant.call("DELETE", f"/keys/{extra['id']}", 204)
    (row,) = (await tenant.call("GET", "/costs/breakdown", params={"by": "api_key"}))["rows"]
    assert row["label"] == "Old job (revoked)" and row["value"] == extra["id"]
    assert extra["key"] not in str(row)


async def test_periods_compare_and_the_change_is_explained(tenant: Tenant):
    now = datetime.now(UTC)
    then, today = now - timedelta(days=10), now - timedelta(days=2)
    price = tenant.providers["openai-sim"]["models"]
    m = next(m for m in price if m["upstream_id"] == "sim-gpt-small")["price"]
    rate = (m["input_micro_per_mtok"], m["output_micro_per_mtok"])

    def cost(i: int, o: int) -> int:
        return (i * rate[0] + o * rate[1]) // 1_000_000

    await charges(tenant, [
        *[{"created_at": then, "input_tokens": 10_000, "output_tokens": 1000,
           "cost_micro": cost(10_000, 1000)}] * 10,
        *[{"created_at": today, "input_tokens": 10_000, "output_tokens": 3000,
           "cost_micro": cost(10_000, 3000)}] * 20,
        {"created_at": today, "attempt_no": 2, "cost_micro": 77},
    ])  # fmt: skip
    found = await tenant.call("GET", "/costs/change", params={"range": "7d"})
    parts = found["parts"]
    assert found["previous_micro"] == 10 * cost(10_000, 1000)
    assert (
        sum(parts.values())
        == found["change_micro"]
        == await ledger_total(tenant, UsageLedger.created_at == today) - found["previous_micro"]
    )
    assert parts["volume"] == 10 * cost(10_000, 1000) and parts["repeats"] == 77
    assert parts["output"] == 20 * cost(0, 2000)
    assert parts["models"] == parts["prices"] == parts["input"] == parts["other"] == 0

    summary = await tenant.call("GET", "/costs", params={"range": "7d"})
    assert summary["previous"]["cost_micro"] == found["previous_micro"]
    # A model without a price can still be added up, and is named.
    await charges(tenant, [{"created_at": today, "model": "gone", "cost_micro": 5}])
    found = await tenant.call("GET", "/costs/change", params={"range": "7d"})
    assert found["models_without_price"] == ["openai-sim/gone"]
    assert sum(found["parts"].values()) == found["change_micro"]


async def test_nothing_spent_is_zero_and_nothing_known_is_null(tenant: Tenant):
    found = await tenant.call("GET", "/costs")
    assert found["current"]["cost_micro"] == 0 and found["held_micro"] is None
    assert (await tenant.call("GET", "/costs/change"))["parts"] is None
    ahead = await tenant.call("GET", "/costs/forecast")
    assert ahead["month"]["state"] == "insufficient_history" and ahead["daily_micro"] is None
    assert ahead["anomalies"]["state"] == "insufficient_history" and ahead["days"] == []
    # The log knows requests, but not which deployment a request without a charge belongs to.
    assert found["current"]["requests"] == 0
    one = await tenant.call("GET", "/costs", params={"provider": "openai-sim"})
    assert one["current"]["requests"] is None


async def test_a_forecast_and_an_anomaly(tenant: Tenant):
    await tenant.call("POST", "/budgets", 201,
                      json={"name": "Day", "period": "daily", "limit_usd": 1000})  # fmt: skip
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    # The last moment of a day still belongs to it.
    rows = [{"created_at": midnight - timedelta(days=d) - timedelta(microseconds=1),
             "cost_micro": 1_000_000 if d != 8 else 9_000_000} for d in range(60)]  # fmt: skip
    await charges(tenant, rows)
    found = await tenant.call("GET", "/costs/forecast")
    assert [d["cost_micro"] for d in found["days"]][-10:] == [9 * 10**6, *[10**6] * 8, 0]
    assert found["days"][-1]["complete"] is False
    assert found["daily_micro"] == 1_000_000
    (odd,) = found["anomalies"]["days"]
    assert odd["day"] == (midnight - timedelta(days=9)).date().isoformat()
    month = found["month"]
    assert month["state"] == "estimate" and month["complete_days"] == 60
    assert month["low_micro"] <= month["expected_micro"] <= month["high_micro"]
    budget = next(b for b in found["budgets"] if b["name"] == "Day")
    assert [t["state"] for t in budget["thresholds"]] == ["not_in_this_period"] * 2
    assert found["history"] == {
        "first_day": (midnight - timedelta(days=60)).date().isoformat(), "days": 28,
        "active_days": 28, "total_micro": 36_000_000, "largest_day_micro": 9_000_000,
        "unknown_micro": 0, "estimated_micro": 0,
    }  # fmt: skip


async def test_no_forecast_where_the_past_supports_none(tenant: Tenant):
    """The reason and what was spent, and no number that looks like a forecast."""
    await tenant.call("POST", "/budgets", 201,
                      json={"name": "M", "period": "monthly", "limit_usd": 1000})  # fmt: skip
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    await charges(tenant, [{"created_at": midnight - timedelta(days=d, hours=-1),
                            "cost_micro": 5_000_000} for d in range(3, 60, 10)])  # fmt: skip

    async def look(reason: str) -> dict[str, Any]:
        found = await tenant.call("GET", "/costs/forecast")
        month = found["month"]
        assert month["state"] == "insufficient_history" and month["reason"] == reason
        assert month["message"] == "Insufficient spending history for a reliable forecast."
        assert found["ahead"] is None and not {"expected_micro", "low_micro"} & month.keys()
        budget = next(b for b in found["budgets"] if b["name"] == "M")
        assert {t["state"] for t in budget["thresholds"]} == {"insufficient_history"}
        assert budget["end"]["message"] == month["message"]
        return found["history"]

    history = await look("few_active_days")
    assert (history["active_days"], history["total_micro"]) == (3, 15_000_000)
    # Every day now, but nobody knows what most of it was for.
    await charges(tenant, [{"created_at": midnight - timedelta(days=d, hours=-2),
                            "cost_micro": 1_000_000, "cost_status": "unknown"}
                           for d in range(1, 54)])  # fmt: skip
    history = await look("unknown_charges")
    assert (history["active_days"], history["unknown_micro"]) == (28, 28_000_000)


async def test_budgets_agree_with_the_ledger_and_name_the_time(tenant: Tenant):
    now = datetime.now(UTC)
    first = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # One microsecond before the month belongs to the month before.
    month = first.replace(day=1)
    await charges(tenant, [
        {"created_at": month - timedelta(microseconds=1), "cost_micro": 5_000_000},
        {"created_at": month, "cost_micro": 3_000_000},
        *[{"created_at": first - timedelta(days=d, hours=-1), "cost_micro": 2_000_000}
          for d in range(1, 15)],
    ])  # fmt: skip
    await tenant.call("POST", "/budgets", 201,
                      json={"name": "M", "period": "monthly", "limit_usd": 1, "warn_percents": [50]})  # fmt: skip
    listed = next(b for b in await tenant.call("GET", "/budgets") if b["name"] == "M")
    found = next(
        b for b in (await tenant.call("GET", "/costs/forecast"))["budgets"] if b["name"] == "M"
    )
    expect = await ledger_total(tenant, UsageLedger.created_at >= month)
    assert found["spent_micro"] == found["counted_micro"] == listed["spent_micro"] == expect
    assert [t["state"] for t in found["thresholds"]] == ["reached", "reached"]
    await tenant.call("PATCH", f"/budgets/{listed['id']}",
                      json={"limit_usd": str((expect + 500_000) / 1e6)})  # fmt: skip
    found = next(
        b for b in (await tenant.call("GET", "/costs/forecast"))["budgets"] if b["name"] == "M"
    )
    whole = found["thresholds"][-1]
    # Two dollars a day, so half a dollar takes at most a quarter of a day, if today has one left.
    if whole["state"] == "expected":
        assert now <= datetime.fromisoformat(whole["at"]) <= now + timedelta(hours=30)
    else:
        assert found["period_end"] <= (now + timedelta(hours=6)).isoformat()


async def test_imported_and_held_money_stay_apart(tenant: Tenant, container):
    import_id = uuid4()
    async with container.db.tx() as db:
        await db.execute(insert(UsageImport).values(
            id=import_id, team_id=tenant.team_id, source="x", file_name="f", file_sha256="0" * 64,
            records=2, duplicates=0))  # fmt: skip
        await db.execute(insert(ImportedUsage), [
            {"id": uuid4(), "team_id": tenant.team_id, "import_id": import_id, "source": "x",
             "external_id": str(i), "occurred_at": datetime.now(UTC) - timedelta(minutes=5),
             "provider": "p", "model": "m", "input_tokens": 1, "output_tokens": 1,
             "cost_micro": cost} for i, cost in enumerate((700, None))
        ])  # fmt: skip
    for period in ("daily", "monthly"):
        await tenant.call("POST", "/budgets", 201,
                          json={"name": period, "period": period, "limit_usd": 100})  # fmt: skip
    await tenant.chat(GPT)
    found = await tenant.call("GET", "/costs")
    assert found["imported"] == {"records": 2, "cost_micro": 700, "without_cost": 1}
    assert found["current"]["cost_micro"] == await ledger_total(tenant)
    assert found["held_micro"] == 0
    # One call that holds in both budgets is one exposure.
    async with container.db.tx() as db:
        await db.execute(text(
            "UPDATE budget_reservations r SET status = 'active' FROM budget_periods p, budgets b"
            " WHERE p.id = r.budget_period_id AND b.id = p.budget_id AND b.team_id = :t"),
            {"t": tenant.team_id})  # fmt: skip
        held = set(await db.scalars(text(
            "SELECT r.amount_micro FROM budget_reservations r JOIN budget_periods p"
            " ON p.id = r.budget_period_id JOIN budgets b ON b.id = p.budget_id"
            " WHERE b.team_id = :t"), {"t": tenant.team_id}))  # fmt: skip
        assert len(held) == 1
    assert {(await tenant.call("GET", "/costs"))["held_micro"]} == held
    async with container.db.tx() as db:
        await db.execute(text(
            "UPDATE budget_reservations r SET status = 'settled' FROM budget_periods p, budgets b"
            " WHERE p.id = r.budget_period_id AND b.id = p.budget_id AND b.team_id = :t"),
            {"t": tenant.team_id})  # fmt: skip


async def test_recommendations_show_evidence_and_overlap(tenant: Tenant, container):
    await tenant.policy(models=["sim-gpt-large", "sim-gpt-small"], strategy="priority",
                        max_retries=0)  # fmt: skip
    for _ in range(3):
        assert (await tenant.chat("relay/auto")).status_code == 200
    async with container.db.tx() as db:
        await db.execute(update(UsageLedger).where(UsageLedger.team_id == tenant.team_id).values(
            input_tokens=100_000, output_tokens=10_000, cost_micro=900_000))  # fmt: skip
    found = await tenant.call("GET", "/costs/recommendations")
    (one,) = [r for r in found["items"] if r["kind"] == "cheaper_model"]
    assert one["alternative"] == GPT and one["scope"]["model"] == "openai-sim/sim-gpt-large"
    assert 0 < one["benefit_micro"] < 2_700_000 and one["basis"] == "modeled"
    assert one["enough"] is False and "quality_not_compared" in one["notes"]
    assert one["simulate"] == {"alias": "relay/auto", "strategy": "lowest_cost"}
    evidence = await tenant.call("GET", "/costs/entries", params=one["evidence"])
    assert len(evidence["items"]) == one["requests"] == 3
    # The same charges again, this time as attempts that failed.
    async with container.db.tx() as db:
        ids = select(GatewayRequest.id).where(GatewayRequest.team_id == tenant.team_id).limit(1)
        await db.execute(text("UPDATE provider_attempts SET status = 'failed' WHERE request_id ="
                              " :r"), {"r": await db.scalar(ids)})  # fmt: skip
    items = (await tenant.call("GET", "/costs/recommendations"))["items"]
    assert {r["kind"] for r in items} == {"cheaper_model", "failed_attempts"}
    assert [r["overlaps_with"] for r in items] == [[2], [1]]
    assert "total" not in str(items)


async def test_teams_see_only_their_own_costs(app, tenant: Tenant):
    await tenant.chat(GPT)
    other = await sign_up(app)
    for path in ("/costs", "/costs/breakdown", "/costs/entries", "/costs/change"):
        assert GPT.split("/")[1] not in str(await other.call("GET", path))
    # Not even by asking for the other team's key.
    found = await other.call("GET", "/costs", params={"api_key": tenant.key_id})
    assert found["current"]["cost_micro"] == 0
    await other.call("GET", "/costs/breakdown", 422, params={"by": "team_id"})
    await other.call("GET", "/costs", 400, params={"api_key": "x"})
    await other.call("GET", "/costs", 400, params={"model": "a\x00"})


@only_rust
async def test_the_same_charge_twice_counts_once(tenant: Tenant, container):
    r = await tenant.chat(GPT)
    record = await tenant.request(r)
    (entry,) = record["ledger"]
    async with container.db.tx() as db:
        again = text(
            "INSERT INTO usage_ledger (id, team_id, request_id, attempt_no, provider, model,"
            " input_tokens, output_tokens, estimated_micro, cost_micro, cost_status, price_version)"
            " VALUES (:i, :t, :r, 1, 'p', 'm', 1, 1, 1, 1, 'metered', 1)"
            " ON CONFLICT (request_id, attempt_no) DO NOTHING"
        )
        await db.execute(again, {"i": uuid4(), "t": tenant.team_id, "r": UUID(record["id"])})
    found = await tenant.call("GET", "/costs")
    assert found["current"]["cost_micro"] == entry["cost_micro"]


async def test_awkward_charges_still_add_up(tenant: Tenant):
    """A price that changed, a local model that costs nothing, a revoked key, an attempt that
    failed for certain, one that was cancelled and may be billed, and the edge of a day."""
    key = await tenant.new_key(name="gone")
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    local = {"provider": "ollama-sim", "model": "sim-llama", "cost_micro": 0}
    await charges(tenant, [
        {"cost_micro": 700, "price_version": 1, "created_at": today - timedelta(microseconds=1)},
        {"cost_micro": 1400, "price_version": 2, "created_at": today},
        {**local, "created_at": today},
        {"cost_micro": 90, "cost_status": "unknown", "created_at": today},
        {"cost_micro": 0, "output_tokens": 0, "created_at": today},
        {"cost_micro": 30, "api_key_id": UUID(key["id"]), "created_at": today},
    ])  # fmt: skip
    await tenant.call("DELETE", f"/keys/{key['id']}", 204)

    async def of(start: datetime, end: datetime) -> dict[str, Any]:
        span = {"range": "custom", "start": start.isoformat(), "end": end.isoformat()}
        return (await tenant.call("GET", "/costs", params=span))["current"]

    # The last microsecond of a day belongs to it, and midnight to the next one.
    before, after = await of(yesterday, today), await of(today, today + timedelta(days=1))
    assert (before["cost_micro"], before["charges"]) == (700, 1)
    assert (after["cost_micro"], after["charges"], after["unknown_micro"]) == (1520, 5, 90)
    models = await tenant.call("GET", "/costs/breakdown", params={"by": "model"})
    assert {r["value"]: r["cost_micro"] for r in models["rows"]}["ollama-sim/sim-llama"] == 0
    keys = await tenant.call("GET", "/costs/breakdown", params={"by": "api_key"})
    assert 30 in [r["cost_micro"] for r in keys["rows"]]
    assert models["total_micro"] == keys["total_micro"] == await ledger_total(tenant)


async def test_a_report_that_takes_too_long_is_stopped(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(db: Any, *_: Any) -> None:
        await db.execute(text("SELECT pg_sleep(5)"))

    with monkeypatch.context() as patched:
        patched.setattr("app.api.deps.REPORT_SECONDS", 0.1)
        patched.setattr("app.services.costs.change", slow)
        error = (await tenant.call("GET", "/costs/change", 504))["error"]
    assert error["code"] == "report_timeout" and "shorter period" in error["message"]
    await tenant.call("GET", "/costs/change")  # the limit ended with its transaction
