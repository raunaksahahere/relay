"""Background worker: health checks, reconciliation, alerts, retention, gauges.

Any number can run. Each job takes a PostgreSQL advisory lock, so one instance does the
work and another takes over if it dies.
"""

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from prometheus_client import start_http_server
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import budgets as billing
from app.core.config import get_settings
from app.core.container import Container
from app.models import (
    BudgetPeriod,
    BudgetReservation,
    GatewayRequest,
    Notification,
    Provider,
    ProviderHealthEvent,
    Session,
    Team,
    ToolCall,
    UsageLedger,
)
from app.observability import metrics
from app.observability.logging import configure_logging
from app.observability.tracing import configure_tracing
from app.repositories.config import provider_spec
from app.services import deployments, experiments, simulations
from app.services.alerts import evaluate_team

log = logging.getLogger("relay.worker")

_STATE = {"closed": 0, "half_open": 1, "open": 2}


async def check_health(c: Container) -> None:
    """Probes enabled providers of real teams. Lab circuits must recover through traffic,
    so sandboxes are not probed."""
    async with c.db.sessions() as db:
        rows = (
            await db.execute(
                select(Provider, Team.slug)
                .join(Team, Team.id == Provider.team_id)
                .where(Provider.enabled.is_(True), Team.kind == "standard")
            )
        ).all()
    gate = asyncio.Semaphore(20)

    async def due(row: Provider) -> bool:
        """Slower intervals, and a pause after a rate limit, so that checks do no harm."""
        last, diagnosis = await c.redis.hmget(f"health:{row.id}", "ts", "diag")
        wait = row.health_interval_seconds or 0
        if diagnosis == "rate_limited":
            wait = max(wait, deployments.RATE_LIMITED_PAUSE_S)
        return time.time() - float(last or 0) >= wait - 1

    async def check(row: Provider, team_id: UUID, team: str) -> None:
        spec = provider_spec(row)
        if not spec.configured or not await due(row):
            return
        async with gate:
            result = await deployments.probe(c, row)
        ok, latency, message = result.up, result.latency_ms, result.message
        status = "healthy" if ok else "down"
        previous = await deployments.record(c, row, result)
        metrics.PROVIDER_UP.labels(team, spec.slug).set(1 if ok else 0)
        state = await c.redis.hget(f"cb:{{{spec.id}}}", "state")
        metrics.BREAKER_STATE.labels(team, spec.slug).set(_STATE.get(str(state or "closed"), 0))
        if previous == status or (previous == "unknown" and ok):
            return
        log.warning("provider health changed", extra={"provider": spec.slug, "status": status})
        async with c.db.tx() as db:
            await db.execute(
                insert(ProviderHealthEvent).values(
                    id=uuid4(),
                    team_id=team_id,
                    provider_id=spec.id,
                    previous_status=previous,
                    status=status,
                    message=message[:300],
                    latency_ms=latency,
                )
            )

    results = await asyncio.gather(
        *(check(p, p.team_id, slug) for p, slug in rows), return_exceptions=True
    )
    for error in results:
        if isinstance(error, Exception):
            log.error("health check failed", exc_info=error)


async def refresh_models(c: Container) -> None:
    """Lists the models of deployments that asked for it. Nothing in use is changed."""
    async with c.db.sessions() as db:
        rows = await db.scalars(
            select(Provider)
            .join(Team, Team.id == Provider.team_id)
            .where(
                Provider.enabled.is_(True),
                Provider.discovery_interval_minutes.is_not(None),
                Team.kind == "standard",
            )
        )
        now = datetime.now(UTC)
        due = [
            p.id for p in rows
            if provider_spec(p).configured and deployments.due_for_discovery(p, now)
        ]  # fmt: skip
    for provider_id in due:
        try:
            async with c.db.tx() as db:
                row = await db.get(Provider, provider_id)
                if row is None:
                    continue
                result = await deployments.discover(c, db, row)
        except Exception:  # one deployment must not keep the others from being refreshed
            log.exception("model discovery failed", extra={"provider_id": str(provider_id)})
            continue
        if result.offers is None:
            log.warning(
                "model discovery failed", extra={"provider": row.slug, "status": result.status}
            )


async def reconcile(c: Container, now: datetime | None = None) -> int:
    """Settles requests whose worker died before settling them.

    Whether the provider billed such an attempt is unknowable, so the whole reservation is
    charged and marked unknown. A late settlement by the original worker changes nothing:
    the ledger accepts one entry per attempt.
    """
    now = now or datetime.now(UTC)
    settled = 0
    async with c.db.sessions() as db:
        stale = (
            await db.execute(
                select(
                    BudgetReservation.request_id,
                    BudgetReservation.attempt_no,
                    BudgetReservation.amount_micro,
                    BudgetReservation.created_at,
                    GatewayRequest,
                )
                .join(GatewayRequest, GatewayRequest.id == BudgetReservation.request_id)
                .where(BudgetReservation.status == "active", BudgetReservation.expires_at < now)
                .ext(distinct_on(BudgetReservation.request_id, BudgetReservation.attempt_no))
                .limit(500)
            )
        ).all()
    for request_id, attempt_no, amount, started_at, request in stale:
        async with c.db.tx() as db:
            posted = await db.scalar(
                select(UsageLedger.id).where(
                    UsageLedger.request_id == request_id, UsageLedger.attempt_no == attempt_no
                )
            )
            if posted:
                await billing.release(db, request_id, attempt_no)
                continue
            charged = await billing.settle(
                db,
                billing.Charge(
                    team_id=request.team_id,
                    api_key_id=request.api_key_id,
                    request_id=request_id,
                    attempt_no=attempt_no,
                    provider=request.provider or "unknown",
                    model=request.model or "unknown",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_micro=amount,
                    cost_micro=amount,
                    cost_status="unknown",
                    price_version=0,
                    started_at=started_at,
                    project=request.project,
                    end_user=request.end_user,
                ),
            )
            if not charged:  # the request's own settlement got there first
                continue
            await db.execute(
                update(GatewayRequest)
                .where(GatewayRequest.id == request_id, GatewayRequest.status == "in_progress")
                .values(cost_micro=GatewayRequest.cost_micro + amount, cost_status="unknown")
            )
            settled += 1
    grace = timedelta(
        milliseconds=2 * c.settings.max_deadline_ms, seconds=c.settings.reservation_grace_seconds
    )
    async with c.db.tx() as db:
        await db.execute(
            update(GatewayRequest)
            .where(GatewayRequest.status == "in_progress", GatewayRequest.created_at < now - grace)
            .values(
                status="error",
                error_code="orphaned",
                error_message="The worker handling this request stopped before it finished",
                completed_at=now,
            )
        )
    if settled:
        log.warning("reconciled stale reservations", extra={"count": settled})
    return settled


async def evaluate_alerts(c: Container) -> None:
    async with c.db.sessions() as db:
        teams = list(await db.scalars(select(Team.id).where(Team.kind == "standard")))
    for team_id in teams:
        try:
            for alert in await evaluate_team(c, team_id):
                c.events.publish(team_id, {"type": "alert", **alert})
        except Exception:  # the other teams still get theirs
            log.exception("alerts could not be evaluated", extra={"team_id": str(team_id)})


async def _retain(c: Container, team_id: UUID, days: int) -> None:
    now = datetime.now(UTC)
    while True:
        batch = (
            select(GatewayRequest.id)
            .where(
                GatewayRequest.team_id == team_id,
                GatewayRequest.created_at < now - timedelta(days=days),
                GatewayRequest.status != "in_progress",
            )
            .limit(5000)
        )
        async with c.db.tx() as db:
            deleted = (
                await db.scalars(
                    delete(GatewayRequest)
                    .where(GatewayRequest.id.in_(batch))
                    .returning(GatewayRequest.id)
                )
            ).all()
        if len(deleted) < 5000:
            break
    async with c.db.tx() as db:
        await db.execute(
            delete(ToolCall).where(
                ToolCall.team_id == team_id, ToolCall.created_at < now - timedelta(days=days)
            )
        )
    # The charge stays, without whom it was for.
    async with c.db.tx() as db:
        await db.execute(
            update(UsageLedger)
            .where(
                UsageLedger.team_id == team_id,
                UsageLedger.created_at < now - timedelta(days=max(days, 32)),
                UsageLedger.end_user.is_not(None),
            )
            .values(end_user=None)
        )


async def apply_retention(c: Container) -> None:
    """Deletes request logs past each team's retention. The usage ledger is kept."""
    async with c.db.sessions() as db:
        teams = (await db.execute(select(Team.id, Team.log_retention_days))).all()
    for team_id, days in teams:
        try:
            await _retain(c, team_id, days)
        except Exception:  # the other teams' logs are still removed on time
            log.exception("retention failed", extra={"team_id": str(team_id)})
    await experiments.forget_content(c)
    await simulations.forget(c)
    now = datetime.now(UTC)
    async with c.db.tx() as db:
        await db.execute(
            delete(BudgetPeriod).where(
                BudgetPeriod.subject != "", BudgetPeriod.period_end < now - timedelta(days=2)
            )
        )
        await db.execute(delete(Session).where(Session.expires_at < now))
        await db.execute(
            delete(Notification).where(Notification.resolved_at < now - timedelta(days=90))
        )


@contextlib.asynccontextmanager
async def leadership(c: Container, job: str) -> AsyncIterator[bool]:
    """A transaction-scoped advisory lock: released even if the process is killed."""
    async with c.db.sessions() as db, db.begin():
        yield await _try_lock(db, job)


async def _try_lock(db: AsyncSession, job: str) -> bool:
    query = text("SELECT pg_try_advisory_xact_lock(hashtext(:job))")
    return bool(await db.scalar(query, {"job": f"relay:{job}"}))


Job = Callable[[Container], Awaitable[object]]


async def run_job(c: Container, name: str, job: Job, interval: float, stop: asyncio.Event) -> None:
    while not stop.is_set():
        started = time.monotonic()
        try:
            async with leadership(c, name) as leader:
                if leader:
                    await job(c)
        except Exception:
            # One failed run must not end the schedule; dependencies may be restarting.
            log.exception("job failed", extra={"job": name})
        delay = max(1.0, interval - (time.monotonic() - started))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), delay)


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level, "relay-worker")
    tracing = configure_tracing(settings, "relay-worker")
    start_http_server(9100)
    c = Container(settings)
    c.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    log.info("worker started")
    await asyncio.gather(
        run_job(c, "health", check_health, settings.health_interval_seconds, stop),
        run_job(c, "discovery", refresh_models, 60, stop),
        run_job(c, "reconcile", reconcile, 30, stop),
        run_job(c, "alerts", evaluate_alerts, settings.alert_interval_seconds, stop),
        run_job(c, "retention", apply_retention, 3600, stop),
        run_job(c, "experiments", lambda c: experiments.run_experiments(c, stop), 2, stop),
        run_job(c, "simulations", lambda c: simulations.run_simulations(c, stop), 2, stop),
    )
    await c.close()
    tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
