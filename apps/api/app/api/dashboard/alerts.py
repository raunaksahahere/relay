from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import Field
from sqlalchemy import select, update

from app.api.deps import AlertManager, Configurer, DbDep, TeamAccess, Viewer
from app.core.errors import not_found
from app.models import AlertRule, Notification
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/alerts", tags=["alerts"])


class RulePatch(Strict):
    severity: Literal["info", "warning", "critical"] | None = None
    threshold: Annotated[int, Field(ge=0, le=1_000_000)] | None = None
    window_minutes: Annotated[int, Field(ge=1, le=1440)] | None = None
    min_requests: Annotated[int, Field(ge=1, le=1_000_000)] | None = None
    cooldown_minutes: Annotated[int, Field(ge=0, le=10_080)] | None = None
    enabled: bool | None = None


@router.get("")
async def list_alerts(
    access: Viewer,
    db: DbDep,
    status: Literal["live", "resolved", "all"] = "all",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[dict[str, Any]]:
    query = select(Notification).where(Notification.team_id == access.team_id)
    if status == "live":
        query = query.where(Notification.status != "resolved")
    elif status == "resolved":
        query = query.where(Notification.status == "resolved")
    rows = await db.scalars(query.order_by(Notification.last_seen_at.desc()).limit(limit))
    return [
        {
            c: getattr(n, c)
            for c in (
                "id", "kind", "severity", "title", "description", "source", "status",
                "occurrences", "first_seen_at", "last_seen_at", "acknowledged_at", "resolved_at",
            )
        }
        for n in rows
    ]  # fmt: skip


async def _change(db: DbDep, access: TeamAccess, alert_id: UUID, **values: Any) -> dict[str, bool]:
    done = await db.scalar(
        update(Notification)
        .where(
            Notification.id == alert_id,
            Notification.team_id == access.team_id,
            Notification.status != "resolved",
        )
        .values(**values)
        .returning(Notification.id)
    )
    if done is None:
        raise not_found("Open alert")
    return {"ok": True}


@router.post("/{alert_id}/acknowledge")
async def acknowledge(alert_id: UUID, access: AlertManager, db: DbDep) -> dict[str, bool]:
    return await _change(
        db, access, alert_id, status="acknowledged", acknowledged_by=access.user.id,
        acknowledged_at=datetime.now(UTC),
    )  # fmt: skip


@router.post("/{alert_id}/resolve")
async def resolve(alert_id: UUID, access: AlertManager, db: DbDep) -> dict[str, bool]:
    return await _change(db, access, alert_id, status="resolved", resolved_at=datetime.now(UTC))


@router.get("/rules")
async def list_rules(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(AlertRule).where(AlertRule.team_id == access.team_id).order_by(AlertRule.kind)
    )
    return [
        {
            c: getattr(r, c)
            for c in (
                "id", "kind", "severity", "threshold", "window_minutes", "min_requests",
                "cooldown_minutes", "enabled",
            )
        }
        for r in rows
    ]  # fmt: skip


@router.patch("/rules/{rule_id}")
async def patch_rule(
    rule_id: UUID, body: RulePatch, access: Configurer, db: DbDep
) -> dict[str, bool]:
    row = await db.scalar(
        select(AlertRule).where(AlertRule.id == rule_id, AlertRule.team_id == access.team_id)
    )
    if row is None:
        raise not_found("Alert rule")
    changes = body.model_dump(exclude_none=True)
    for name, value in changes.items():
        setattr(row, name, value)
    await audit(
        db, access.team_id, access.user, "alert_rule.updated", "alert_rule", row.kind, access.ip,
        **changes,
    )  # fmt: skip
    return {"ok": True}
