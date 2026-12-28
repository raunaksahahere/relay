"""Alert evaluation with deduplication, cooldown and automatic resolution."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.models import (
    AlertRule,
    Budget,
    BudgetPeriod,
    GatewayRequest,
    Notification,
)


@dataclass(frozen=True, slots=True)
class Finding:
    key: str
    title: str
    description: str
    source: str


async def _budget_findings(db: AsyncSession, rule: AlertRule, now: datetime) -> list[Finding]:
    rows = await db.execute(
        select(Budget, func.max(BudgetPeriod.spent_micro + BudgetPeriod.reserved_micro))
        .join(BudgetPeriod, BudgetPeriod.budget_id == Budget.id)
        .where(
            Budget.team_id == rule.team_id,
            Budget.enabled.is_(True),
            BudgetPeriod.period_start <= now,
            BudgetPeriod.period_end > now,
        )
        # With a limit per end user, the one who used most of it.
        .group_by(Budget.id)
    )
    out = []
    for budget, committed in rows:
        used = 100 * committed / budget.limit_micro
        rejected = await db.scalar(
            select(func.count()).where(
                GatewayRequest.team_id == rule.team_id,
                GatewayRequest.status == "budget_rejected",
                GatewayRequest.created_at >= now - timedelta(minutes=rule.window_minutes),
            )
        )
        exhausted = used >= 100 or ((rejected or 0) > 0 and used >= 95)
        name = f"{budget.name} ({budget.period})"
        if rule.kind == "budget_exhausted" and exhausted:
            out.append(
                Finding(
                    f"budget_exhausted:{budget.id}",
                    f"Budget exhausted: {name}",
                    f"{used:.1f}% of the limit is spent or reserved",
                    "budgets",
                )
            )
        crossed = [p for p in budget.warn_percents if used >= p]
        if rule.kind == "budget_warning" and crossed and not exhausted:
            # The threshold is part of the key, so crossing the next one alerts again.
            out.append(
                Finding(
                    f"budget_warning:{budget.id}:{max(crossed)}",
                    f"Budget above {max(crossed)}%: {name}",
                    f"{used:.1f}% of the limit is spent or reserved",
                    "budgets",
                )
            )
    return out


async def _traffic_findings(db: AsyncSession, rule: AlertRule, now: datetime) -> list[Finding]:
    r = GatewayRequest
    row = (
        await db.execute(
            select(
                func.count().filter(r.status == "success").label("ok"),
                func.count().filter(r.status.in_(("error", "interrupted"))).label("failed"),
                func.count().filter(r.fallback_count > 0).label("fallbacks"),
                func.count().filter(r.attempt_count > 0).label("attempted"),
                func.percentile_cont(0.95)
                .within_group(r.latency_ms.asc())
                .filter(r.status == "success")
                .label("p95"),
            ).where(
                r.team_id == rule.team_id,
                r.created_at >= now - timedelta(minutes=rule.window_minutes),
            )
        )
    ).one()
    span = f"over the last {rule.window_minutes} minutes"
    total = row.ok + row.failed
    if rule.kind == "high_error_rate" and total >= rule.min_requests:
        rate = 100 * row.failed / total
        if rate >= rule.threshold:
            return [
                Finding(
                    "high_error_rate",
                    f"Error rate at {rate:.1f}%",
                    f"{row.failed} of {total} requests failed {span}",
                    "gateway",
                )
            ]
    if rule.kind == "high_fallback_rate" and row.attempted >= rule.min_requests:
        rate = 100 * row.fallbacks / row.attempted
        if rate >= rule.threshold:
            return [
                Finding(
                    "high_fallback_rate",
                    f"Fallback rate at {rate:.1f}%",
                    f"{row.fallbacks} of {row.attempted} requests needed a fallback {span}",
                    "routing",
                )
            ]
    if rule.kind == "high_latency" and row.ok >= rule.min_requests and row.p95 >= rule.threshold:
        return [
            Finding(
                "high_latency",
                f"P95 latency at {row.p95:.0f}ms",
                f"Above the {rule.threshold}ms threshold {span}",
                "gateway",
            )
        ]
    return []


async def _provider_findings(c: Container, db: AsyncSession, rule: AlertRule) -> list[Finding]:
    config = await c.configs.get(rule.team_id)
    models = {m.provider.id: m for m in config.models if m.provider.enabled}
    signals = await c.signals.snapshot(models.values())
    out = []
    for m in models.values():
        s, slug = signals[m.ref], m.provider.slug
        if rule.kind == "provider_unavailable" and s.health == "down":
            out.append(
                Finding(
                    f"provider_unavailable:{slug}",
                    f"{m.provider.name} is unavailable",
                    "The latest health check failed",
                    slug,
                )
            )
        if rule.kind == "circuit_open" and s.breaker != "closed":
            out.append(
                Finding(
                    f"circuit_open:{slug}",
                    f"{m.provider.name} circuit opened",
                    "Repeated failures; traffic is routed elsewhere",
                    slug,
                )
            )
    return out


async def evaluate_team(c: Container, team_id: UUID) -> list[dict[str, Any]]:
    """Raises, refreshes and resolves alerts. Returns those raised just now."""
    now = datetime.now(UTC)
    raised: list[dict[str, Any]] = []
    async with c.db.tx() as db:
        rules = list(await db.scalars(select(AlertRule).where(AlertRule.team_id == team_id)))
        for rule in rules:
            findings: list[Finding] = []
            if rule.enabled:
                if rule.kind.startswith("budget_"):
                    findings = await _budget_findings(db, rule, now)
                elif rule.kind in ("provider_unavailable", "circuit_open"):
                    findings = await _provider_findings(c, db, rule)
                else:
                    findings = await _traffic_findings(db, rule, now)
            for f in findings:
                if await _raise(db, rule, f, now):
                    raised.append({"kind": rule.kind, "severity": rule.severity, "title": f.title})
            await db.execute(
                update(Notification)
                .where(
                    Notification.team_id == team_id,
                    Notification.kind == rule.kind,
                    Notification.status != "resolved",
                    Notification.dedupe_key.not_in([f.key for f in findings]),
                )
                .values(status="resolved", resolved_at=now)
            )
    return raised


async def _raise(db: AsyncSession, rule: AlertRule, f: Finding, now: datetime) -> bool:
    live = await db.scalar(
        update(Notification)
        .where(
            Notification.team_id == rule.team_id,
            Notification.dedupe_key == f.key,
            Notification.status != "resolved",
        )
        .values(
            last_seen_at=now, occurrences=Notification.occurrences + 1, description=f.description
        )
        .returning(Notification.id)
    )
    if live:
        return False
    # After resolving, the same condition stays quiet for the cooldown, so a flapping
    # provider does not produce a stream of new alerts.
    if await db.scalar(
        select(Notification.id)
        .where(
            Notification.team_id == rule.team_id,
            Notification.dedupe_key == f.key,
            Notification.resolved_at > now - timedelta(minutes=rule.cooldown_minutes),
        )
        .limit(1)
    ):
        return False
    created = await db.scalar(
        insert(Notification)
        .values(
            id=uuid4(),
            team_id=rule.team_id,
            kind=rule.kind,
            severity=rule.severity,
            title=f.title,
            description=f.description,
            source=f.source,
            dedupe_key=f.key,
            first_seen_at=now,
            last_seen_at=now,
        )
        .on_conflict_do_nothing()
        .returning(Notification.id)
    )
    return created is not None
