"""Budgets and rate limits."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field, field_validator, model_validator
from sqlalchemy import func, insert, select

from app.api.dashboard.auth import Name
from app.api.deps import Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.billing.budgets import charges_of, ensure_period, period_bounds
from app.core.errors import bad_request, conflict, not_found
from app.core.money import usd_to_micro
from app.models import (
    ApiKey,
    Budget,
    BudgetPeriod,
    GatewayRequest,
    RateLimitPolicy,
    UsageLedger,
)
from app.rate_limiting.limiter import Bucket
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}", tags=["quotas"])

Percent = Annotated[int, Field(ge=1, le=100)]
Limit = Annotated[int, Field(gt=0, le=1_000_000_000)]
LimitUsd = Annotated[Decimal, Field(gt=0, le=10_000_000, decimal_places=6)]
# As the X-Relay-Project header takes it (labels.rs).
Project = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,59}$")]


class BudgetIn(Strict):
    name: Name
    period: Literal["daily", "monthly"]
    limit_usd: LimitUsd
    api_key_id: UUID | None = None
    # Only keys bound to a project may spend in its name once it has a budget.
    project: Project | None = None
    # The limit holds for each end user. Requests with an API key must then name one.
    per_end_user: bool = False
    warn_percents: Annotated[list[Percent], Field(max_length=5)] = [80]
    hard_limit: bool = True

    @model_validator(mode="after")
    def _one_scope(self) -> "BudgetIn":
        if self.api_key_id and self.project:
            raise ValueError("A budget is for a key or for a project, not both")
        return self

    @field_validator("warn_percents")
    @classmethod
    def _sorted(cls, value: list[int]) -> list[int]:
        return sorted(set(value))


class BudgetPatch(Strict):
    name: Name | None = None
    limit_usd: LimitUsd | None = None
    warn_percents: Annotated[list[Percent], Field(max_length=5)] | None = None
    hard_limit: bool | None = None
    enabled: bool | None = None


class LimitIn(Strict):
    api_key_id: UUID | None = None
    rpm: Limit | None = None
    tpm: Limit | None = None
    rpm_burst: Limit | None = None
    tpm_burst: Limit | None = None


async def _check_key(db: DbDep, access: TeamAccess, key_id: UUID | None) -> None:
    if key_id is not None and not await db.scalar(
        select(ApiKey.id).where(ApiKey.id == key_id, ApiKey.team_id == access.team_id)
    ):
        raise not_found("API key")


# --- budgets -----------------------------------------------------------------


@router.get("/budgets")
async def list_budgets(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(Budget, ApiKey.name)
            .outerjoin(ApiKey, ApiKey.id == Budget.api_key_id)
            .where(Budget.team_id == access.team_id)
            .order_by(
                Budget.api_key_id.is_not(None),
                Budget.project.is_not(None),
                Budget.period,
                Budget.name,
            )
        )
    ).all()
    now = datetime.now(UTC)
    out = []
    for budget, key_name in rows:
        start, end = period_bounds(budget.period, now)
        users = 0
        if budget.per_end_user:
            # The end user who is closest to the limit stands for all.
            mine = (BudgetPeriod.budget_id == budget.id, BudgetPeriod.period_start == start)
            used = BudgetPeriod.spent_micro + BudgetPeriod.reserved_micro
            current = await db.scalar(
                select(BudgetPeriod).where(*mine).order_by(used.desc()).limit(1)
            )
            users = await db.scalar(select(func.count()).where(*mine)) or 0
        else:
            period_id = await ensure_period(db, budget, access.team_id, now)
            current = await db.get(BudgetPeriod, period_id) if period_id else None
        # Charges whose exact cost the provider never confirmed.
        unconfirmed = select(func.coalesce(func.sum(UsageLedger.cost_micro), 0)).where(
            *charges_of(budget, access.team_id, current.subject if current else ""),
            UsageLedger.created_at >= start,
            UsageLedger.cost_status != "metered",
        )
        spent = current.spent_micro if current else 0
        reserved = current.reserved_micro if current else 0
        out.append(
            {
                "id": budget.id,
                "name": budget.name,
                "period": budget.period,
                "api_key_id": budget.api_key_id,
                "api_key_name": key_name,
                "project": budget.project,
                "per_end_user": budget.per_end_user,
                "end_users": users,
                "end_user": current.subject or None if current else None,
                "limit_micro": budget.limit_micro,
                "spent_micro": spent,
                "reserved_micro": reserved,
                "remaining_micro": max(0, budget.limit_micro - spent - reserved),
                "unconfirmed_micro": int(await db.scalar(unconfirmed) or 0),
                "used_percent": round(100 * (spent + reserved) / budget.limit_micro, 2),
                "warn_percents": budget.warn_percents,
                "hard_limit": budget.hard_limit,
                "enabled": budget.enabled,
                "period_start": start,
                "period_end": end,
            }
        )
    return out


@router.post("/budgets", status_code=201)
async def create_budget(body: BudgetIn, access: Configurer, db: DbDep) -> dict[str, UUID]:
    await _check_key(db, access, body.api_key_id)
    if await db.scalar(
        select(Budget.id).where(
            Budget.team_id == access.team_id,
            Budget.period == body.period,
            Budget.api_key_id.is_not_distinct_from(body.api_key_id),
            Budget.project.is_not_distinct_from(body.project),
            Budget.per_end_user == body.per_end_user,
        )
    ):
        raise conflict(f"A {body.period} budget already exists for this scope", "budget_exists")
    budget_id, limit = uuid4(), usd_to_micro(body.limit_usd)
    fields = body.model_dump(exclude={"limit_usd"})
    await db.execute(
        insert(Budget).values(id=budget_id, team_id=access.team_id, limit_micro=limit, **fields)
    )
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "budget.created", "budget", budget_id, access.ip,
        name=body.name, period=body.period, limit_micro=limit, project=body.project,
        per_end_user=body.per_end_user,
    )  # fmt: skip
    return {"id": budget_id}


async def _budget(db: DbDep, access: TeamAccess, budget_id: UUID) -> Budget:
    row = await db.scalar(
        select(Budget).where(Budget.id == budget_id, Budget.team_id == access.team_id)
    )
    if row is None:
        raise not_found("Budget")
    return row


@router.patch("/budgets/{budget_id}")
async def patch_budget(
    budget_id: UUID, body: BudgetPatch, access: Configurer, db: DbDep
) -> dict[str, bool]:
    row = await _budget(db, access, budget_id)
    changes = body.model_dump(exclude_none=True)
    if "limit_usd" in changes:
        changes["limit_micro"] = usd_to_micro(changes.pop("limit_usd"))
    if "warn_percents" in changes:
        changes["warn_percents"] = sorted(set(changes["warn_percents"]))
    for name, value in changes.items():
        setattr(row, name, value)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "budget.updated", "budget", budget_id, access.ip, **changes
    )
    return {"ok": True}


@router.delete("/budgets/{budget_id}", status_code=204)
async def delete_budget(budget_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _budget(db, access, budget_id)
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "budget.deleted", "budget", budget_id, access.ip,
        name=row.name,
    )  # fmt: skip


@router.get("/budgets/{budget_id}/history")
async def budget_history(budget_id: UUID, access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    """Spending per window, summed from the ledger, so it also covers time before the
    budget existed."""
    row = await _budget(db, access, budget_id)
    unit = "day" if row.period == "daily" else "month"
    span = timedelta(days=30) if row.period == "daily" else timedelta(days=366)
    bucket = func.date_trunc(unit, UsageLedger.created_at, "UTC")
    query = (
        select(bucket.label("start"), func.sum(UsageLedger.cost_micro).label("spent"))
        .where(*charges_of(row, access.team_id), UsageLedger.created_at >= datetime.now(UTC) - span)
        .group_by(bucket)
        .order_by(bucket)
    )
    return [
        {"period_start": r.start, "spent_micro": int(r.spent), "limit_micro": row.limit_micro}
        for r in await db.execute(query)
    ]


async def _rejections(db: DbDep, access: TeamAccess, status: str) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(GatewayRequest)
        .where(GatewayRequest.team_id == access.team_id, GatewayRequest.status == status)
        .order_by(GatewayRequest.created_at.desc())
        .limit(50)
    )
    return [
        {
            "id": r.id,
            "created_at": r.created_at,
            "requested_model": r.requested_model,
            "error_code": r.error_code,
            "message": r.error_message,
            "source": r.source,
        }
        for r in rows
    ]


@router.get("/budgets/rejections")
async def budget_rejections(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    return await _rejections(db, access, "budget_rejected")


@router.get("/budgets/unconfirmed")
async def unconfirmed_charges(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    """Estimated and unknown charges: what Relay assumed because no usage was reported."""
    rows = await db.scalars(
        select(UsageLedger)
        .where(UsageLedger.team_id == access.team_id, UsageLedger.cost_status != "metered")
        .order_by(UsageLedger.created_at.desc())
        .limit(50)
    )
    return [
        {
            "id": r.id,
            "request_id": r.request_id,
            "provider": r.provider,
            "model": r.model,
            "cost_micro": r.cost_micro,
            "cost_status": r.cost_status,
            "created_at": r.created_at,
        }
        for r in rows
    ]


# --- rate limits -------------------------------------------------------------


@router.get("/rate-limits")
async def list_limits(access: Viewer, container: ContainerDep, db: DbDep) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            select(RateLimitPolicy, ApiKey.name)
            .outerjoin(ApiKey, ApiKey.id == RateLimitPolicy.api_key_id)
            .where(RateLimitPolicy.team_id == access.team_id)
            .order_by(RateLimitPolicy.api_key_id.is_not(None), ApiKey.name)
        )
    ).all()

    async def usage(policy: RateLimitPolicy, metric: str) -> dict[str, int] | None:
        rate = policy.rpm if metric == "requests" else policy.tpm
        if rate is None:
            return None
        burst = (policy.rpm_burst if metric == "requests" else policy.tpm_burst) or rate
        scope = "api_key" if policy.api_key_id else "team"
        subject = str(policy.api_key_id or access.team_id)
        available = await container.limiter.peek(Bucket(scope, metric, subject, rate, burst))
        return {"per_minute": rate, "burst": burst, "available": available}

    return [
        {
            "id": p.id,
            "api_key_id": p.api_key_id,
            "api_key_name": name,
            "rpm": p.rpm,
            "tpm": p.tpm,
            "rpm_burst": p.rpm_burst,
            "tpm_burst": p.tpm_burst,
            "requests": await usage(p, "requests"),
            "tokens": await usage(p, "tokens"),
        }
        for p, name in rows
    ]


@router.put("/rate-limits")
async def put_limit(body: LimitIn, access: Configurer, db: DbDep) -> dict[str, UUID]:
    """Creates or replaces the policy for one scope."""
    await _check_key(db, access, body.api_key_id)
    if body.rpm is None and body.tpm is None:
        raise bad_request("Set requests per minute, tokens per minute, or both")
    if (body.rpm_burst and not body.rpm) or (body.tpm_burst and not body.tpm):
        raise bad_request("A burst needs a matching per-minute limit")
    row = await db.scalar(
        select(RateLimitPolicy)
        .where(
            RateLimitPolicy.team_id == access.team_id,
            RateLimitPolicy.api_key_id.is_not_distinct_from(body.api_key_id),
        )
        .with_for_update()
    )
    if row is None:
        row = RateLimitPolicy(id=uuid4(), team_id=access.team_id)
        db.add(row)
    for name, value in body.model_dump().items():
        setattr(row, name, value)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "rate_limit.updated", "rate_limit",
        body.api_key_id or "team", access.ip, **body.model_dump(exclude={"api_key_id"}),
    )  # fmt: skip
    return {"id": row.id}


@router.delete("/rate-limits/{limit_id}", status_code=204)
async def delete_limit(limit_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await db.scalar(
        select(RateLimitPolicy).where(
            RateLimitPolicy.id == limit_id, RateLimitPolicy.team_id == access.team_id
        )
    )
    if row is None:
        raise not_found("Rate limit")
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "rate_limit.deleted", "rate_limit",
        row.api_key_id or "team", access.ip,
    )  # fmt: skip


@router.get("/rate-limits/rejections")
async def limit_rejections(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    return await _rejections(db, access, "rate_limited")
