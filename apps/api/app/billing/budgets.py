"""Reservation-based budget enforcement and exactly-once cost settlement.

All functions run inside the caller's transaction. Budget rows are always locked in
budget-id order, which rules out deadlocks between concurrent requests.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, bindparam, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import table
from app.models import ApiKey, Budget, BudgetPeriod, BudgetReservation, UsageLedger
from app.routing.types import BudgetSpec

# Statements every request runs. Built once on the tables, with bound parameters: building
# them per call through the ORM was the largest avoidable cost in a profile under load.
_period = table(BudgetPeriod).c
_hold = table(BudgetReservation).c
_ledger = table(UsageLedger).c

_FIND_PERIOD = select(_period.id).where(
    _period.budget_id == bindparam("budget"),
    _period.period_start == bindparam("start"),
    _period.subject == bindparam("subject"),
)
_RESERVE = (
    update(table(BudgetPeriod))
    .where(_period.id == bindparam("period"))
    .values(reserved_micro=_period.reserved_micro + bindparam("amount"))
    .returning(_period.id)
)
_RESERVE_WITHIN_LIMIT = _RESERVE.where(
    _period.spent_micro + _period.reserved_micro + bindparam("amount") <= bindparam("limit")
)
_ADD_HOLD = insert(table(BudgetReservation))
_ACTIVE_HOLDS = (
    select(_hold.id, _hold.budget_period_id, _hold.amount_micro)
    .join(table(BudgetPeriod), _period.id == _hold.budget_period_id)
    .where(
        _hold.request_id == bindparam("request"),
        _hold.attempt_no == bindparam("attempt"),
        _hold.status == "active",
    )
    .order_by(_period.budget_id)
    .with_for_update(of=table(BudgetReservation))
)
_MOVE_TO_SPENT = (
    update(table(BudgetPeriod))
    .where(_period.id == bindparam("period"))
    .values(
        reserved_micro=_period.reserved_micro - bindparam("amount"),
        spent_micro=_period.spent_micro + bindparam("cost"),
    )
)
_CLOSE_HOLD = (
    update(table(BudgetReservation))
    .where(_hold.id == bindparam("hold"))
    .values(status=bindparam("outcome"), settled_at=func.now())
)
_POST_CHARGE = (
    insert(table(UsageLedger))
    .on_conflict_do_nothing(index_elements=["request_id", "attempt_no"])
    .returning(_ledger.id)
)


class BudgetExceeded(Exception):
    def __init__(self, budget: BudgetSpec, committed_micro: int, needed_micro: int) -> None:
        super().__init__(budget.name)
        self.budget = budget
        self.committed_micro = committed_micro
        self.needed_micro = needed_micro


@dataclass(frozen=True, slots=True)
class Charge:
    """The outcome of one provider attempt, ready to be posted."""

    team_id: UUID
    api_key_id: UUID | None
    request_id: UUID
    attempt_no: int
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_micro: int
    cost_micro: int
    cost_status: str  # metered | estimated | unknown
    price_version: int
    started_at: datetime
    cached_tokens: int = 0
    project: str | None = None
    end_user: str | None = None


def period_bounds(period: str, at: datetime) -> tuple[datetime, datetime]:
    day = at.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return day, day + timedelta(days=1)
    first = day.replace(day=1)
    return first, (first + timedelta(days=32)).replace(day=1)


class Scope(Protocol):
    """What a budget covers. Both the row and the snapshot of it have these."""

    @property
    def id(self) -> UUID: ...
    @property
    def api_key_id(self) -> UUID | None: ...
    @property
    def project(self) -> str | None: ...
    @property
    def period(self) -> str: ...


def charges_of(scope: Scope, team_id: UUID, end_user: str = "") -> list[ColumnElement[bool]]:
    """The ledger entries that a budget covers. A key's include those of the keys it made and of
    the ones it replaced."""
    found: list[ColumnElement[bool]] = [UsageLedger.team_id == team_id]
    if (key := scope.api_key_id) is not None:
        others = select(ApiKey.id).where(ApiKey.quota_key_id == key)
        found.append(or_(UsageLedger.api_key_id == key, UsageLedger.api_key_id.in_(others)))
    if scope.project is not None:
        found.append(UsageLedger.project == scope.project)
    if end_user:
        found.append(UsageLedger.end_user == end_user)
    return found


def applicable(
    budgets: Iterable[BudgetSpec], api_key_ids: Collection[UUID | None]
) -> list[BudgetSpec]:
    chosen = [b for b in budgets if b.api_key_id is None or b.api_key_id in api_key_ids]
    return sorted(chosen, key=lambda b: b.id)


async def ensure_period(
    db: AsyncSession, budget: Scope, team_id: UUID, at: datetime, subject: str = ""
) -> UUID | None:
    """Finds or opens the budget window. A new window starts from what the ledger already
    shows, so a budget created mid-month counts spending that came before it."""
    start, end = period_bounds(budget.period, at)
    window = {"budget": budget.id, "start": start, "subject": subject}
    existing: UUID | None = await db.scalar(_FIND_PERIOD, window)
    if existing:
        return existing
    if not await db.scalar(select(Budget.id).where(Budget.id == budget.id).with_for_update()):
        return None  # deleted since the configuration snapshot was taken
    spent = select(func.coalesce(func.sum(UsageLedger.cost_micro), 0)).where(
        *charges_of(budget, team_id, subject),
        UsageLedger.created_at >= start,
        UsageLedger.created_at < end,
    )
    await db.execute(
        insert(BudgetPeriod)
        .values(
            id=uuid4(),
            budget_id=budget.id,
            subject=subject,
            period_start=start,
            period_end=end,
            spent_micro=await db.scalar(spent) or 0,
        )
        .on_conflict_do_nothing()
    )
    opened: UUID | None = await db.scalar(_FIND_PERIOD, window)
    return opened


async def reserve(
    db: AsyncSession,
    budgets: list[BudgetSpec],
    *,
    team_id: UUID,
    request_id: UUID,
    attempt_no: int,
    amount_micro: int,
    now: datetime,
    expires_at: datetime,
) -> None:
    """Holds the attempt's maximum cost against every budget, or raises BudgetExceeded.

    The limit check and the increment are one conditional UPDATE, so concurrent requests
    cannot both take the last of a budget.
    """
    if amount_micro <= 0:
        return
    for budget in budgets:
        period_id = await ensure_period(db, budget, team_id, now)
        if period_id is None:
            continue
        params: dict[str, Any] = {"period": period_id, "amount": amount_micro}
        stmt = _RESERVE
        if budget.hard_limit:
            stmt, params["limit"] = _RESERVE_WITHIN_LIMIT, budget.limit_micro
        if await db.scalar(stmt, params) is None:
            committed = await db.scalar(
                select(BudgetPeriod.spent_micro + BudgetPeriod.reserved_micro).where(
                    BudgetPeriod.id == period_id
                )
            )
            raise BudgetExceeded(budget, committed or 0, amount_micro)
        await db.execute(
            _ADD_HOLD,
            {
                "id": uuid4(),
                "request_id": request_id,
                "attempt_no": attempt_no,
                "budget_period_id": period_id,
                "amount_micro": amount_micro,
                "expires_at": expires_at,
            },
        )


async def _close(
    db: AsyncSession, request_id: UUID, attempt_no: int, status: str, cost_micro: int
) -> None:
    rows = (await db.execute(_ACTIVE_HOLDS, {"request": request_id, "attempt": attempt_no})).all()
    for reservation_id, period_id, amount in rows:
        await db.execute(
            _MOVE_TO_SPENT, {"period": period_id, "amount": amount, "cost": cost_micro}
        )
        await db.execute(_CLOSE_HOLD, {"hold": reservation_id, "outcome": status})


async def release(db: AsyncSession, request_id: UUID, attempt_no: int) -> None:
    """Returns a hold in full: the attempt is known not to have been billed."""
    await _close(db, request_id, attempt_no, "released", 0)


async def settle(db: AsyncSession, charge: Charge) -> bool:
    """Posts a charge and converts its reservation. Returns False if already posted."""
    posted = await db.scalar(
        _POST_CHARGE,
        {
            "id": uuid4(),
            "team_id": charge.team_id,
            "api_key_id": charge.api_key_id,
            "request_id": charge.request_id,
            "attempt_no": charge.attempt_no,
            "provider": charge.provider,
            "model": charge.model,
            "input_tokens": charge.input_tokens,
            "output_tokens": charge.output_tokens,
            "cached_input_tokens": charge.cached_tokens,
            "estimated_micro": charge.estimated_micro,
            "cost_micro": charge.cost_micro,
            "cost_status": charge.cost_status,
            "price_version": charge.price_version,
            "project": charge.project,
            "end_user": charge.end_user,
            # Dated by the attempt's start, so it falls in the window that was reserved.
            "created_at": charge.started_at,
        },
    )
    if posted is None:
        return False
    await _close(db, charge.request_id, charge.attempt_no, "settled", charge.cost_micro)
    return True
