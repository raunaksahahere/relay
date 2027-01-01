"""What was spent, on what, and why it changed.

Money and tokens are read from the ledger and nowhere else. A charge belongs to one request and one
attempt, so the request log and the attempts are joined one to one and cannot repeat a charge.
The log is deleted by the team's retention and the ledger is not: what only the log knew is then
"unavailable", which is neither zero nor "none given".
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Integer,
    String,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.paging import decode_cursor, encode_cursor
from app.api.dashboard.semantic_cache import ENOUGH
from app.billing import forecast
from app.billing.budgets import charges_of, period_bounds
from app.billing.explain import Rates, Usage, explain
from app.core.errors import bad_request
from app.core.money import MICRO
from app.models import (
    ApiKey,
    Budget,
    BudgetPeriod,
    BudgetReservation,
    GatewayRequest,
    ImportedUsage,
    Model,
    ModelPricing,
    Prompt,
    Provider,
    ProviderAttempt,
    SemanticCache,
    UsageLedger,
)
from app.routing.types import ModelSpec, TeamConfig

Dimension = Literal[
    "provider", "model", "api_key", "project", "end_user", "status",
    "endpoint", "workload", "session", "prompt", "source",
]  # fmt: skip
Workload = Literal["chat", "streamed", "tools", "structured", "embeddings"]
Part = Literal["repeated", "failed"]

L, R, A = UsageLedger, GatewayRequest, ProviderAttempt
SEPARATOR = "/"
HISTORY = 120
_SAME_REQUEST = and_(R.id == L.request_id, R.team_id == L.team_id)
_SAME_ATTEMPT = and_(A.request_id == L.request_id, A.attempt_no == L.attempt_no)
_GONE = R.id.is_(None)
REPEATED = L.attempt_no > 1
FAILED = A.status == "failed"


def workload(kind: Workload) -> ColumnElement[bool]:
    """What was asked, from the numbers kept about each request. Never from its content."""
    embeddings = func.coalesce(R.params["endpoint"].astext, "") == "embeddings"
    tools = func.coalesce(R.params["tool_count"].astext, "0") != "0"
    structured = func.coalesce(R.params["response_format"].astext, "").like("json%")
    return {
        "embeddings": embeddings,
        "tools": tools,
        "structured": structured & ~tools,
        "streamed": R.stream & ~tools & ~structured,
        "chat": ~R.stream & ~tools & ~structured & ~embeddings,
    }[kind]


_endpoint = func.coalesce(R.params["endpoint"].astext, "chat")
# The value a charge is grouped by, as text. What only the request log knows comes second.
_COLUMNS: dict[str, Any] = {
    "provider": L.provider,
    "model": L.provider + SEPARATOR + L.model,
    "api_key": cast(L.api_key_id, String),
    "project": L.project,
    "end_user": L.end_user,
    "status": L.cost_status,
}
_LOGGED: dict[str, Any] = {
    "endpoint": case((_GONE, None), else_=_endpoint),
    "workload": case((_GONE, None), *((workload(k), literal(k)) for k in get_args(Workload))),
    "session": R.session_id,
    "prompt": cast(R.prompt_id, String) + SEPARATOR + cast(R.prompt_version, String),
    "source": R.source,
}
DIMENSIONS = {**_COLUMNS, **_LOGGED}


@dataclass(frozen=True, slots=True)
class Scope:
    """Which charges of one team. Every query starts from the team."""

    team_id: UUID
    start: datetime
    end: datetime
    # Dimension to value. None: those without a value.
    where: tuple[tuple[Dimension, str | None], ...] = ()
    # Only charges whose request has left the log.
    gone: bool = False
    part: Part | None = None

    def before(self) -> "Scope":
        return replace(self, start=self.start - (self.end - self.start), end=self.start)

    @property
    def needs_log(self) -> bool:
        return self.gone or any(name in _LOGGED for name, _ in self.where)

    def conditions(self) -> list[ColumnElement[bool]]:
        found = [L.team_id == self.team_id, L.created_at >= self.start, L.created_at < self.end]
        for name, value in self.where:
            if name == "model" and value is not None:
                provider, _, model = value.partition(SEPARATOR)
                found += [L.provider == provider, L.model == model]
            elif name == "api_key" and value is not None:
                try:
                    found.append(L.api_key_id == UUID(value))
                except ValueError:
                    raise bad_request("api_key is not an ID", param="api_key") from None
            elif value is not None:
                found.append(DIMENSIONS[name] == value)
            else:
                found.append(DIMENSIONS[name].is_(None))
                if name in _LOGGED:
                    found.append(~_GONE)
        if self.gone:
            found.append(_GONE)
        if self.part == "repeated":
            found.append(REPEATED)
        elif self.part == "failed":
            found.append(FAILED)
        return found

    def traffic(self) -> list[ColumnElement[bool]] | None:
        """The same scope over the request log. None: the log cannot tell, because a request can
        have charges from several deployments or none at all."""
        own: dict[str, Any] = {
            "api_key": cast(R.api_key_id, String), "project": R.project, "end_user": R.end_user,
            **_LOGGED,
        }  # fmt: skip
        if self.gone or self.part or any(name not in own for name, _ in self.where):
            return None
        found = [
            R.team_id == self.team_id, R.created_at >= self.start, R.created_at < self.end,
            R.status != "in_progress",
        ]  # fmt: skip
        return found + [
            own[name].is_(None) if value is None else own[name] == value
            for name, value in self.where
        ]


def _joined(query: Any, scope: Scope, *, log: bool = False, attempts: bool = False) -> Any:
    query = query.select_from(L)
    if log or scope.needs_log:
        query = query.outerjoin(R, _SAME_REQUEST)
    if attempts or scope.part == "failed":
        query = query.outerjoin(A, _SAME_ATTEMPT)
    return query.where(*scope.conditions())


def _sum(column: Any, *where: ColumnElement[bool]) -> Any:
    found = func.sum(column)
    return func.coalesce(found.filter(*where) if where else found, 0)


async def totals(db: AsyncSession, scope: Scope) -> dict[str, Any]:
    """`repeated` and `failed` are parts of the cost and can overlap, so neither is added to it."""
    row = (
        await db.execute(
            _joined(
                select(
                    func.count().label("charges"),
                    func.count(L.request_id.distinct()).label("charged_requests"),
                    _sum(L.cost_micro).label("cost_micro"),
                    _sum(L.cost_micro, L.cost_status == "metered").label("metered_micro"),
                    _sum(L.cost_micro, L.cost_status == "estimated").label("estimated_micro"),
                    _sum(L.cost_micro, L.cost_status == "unknown").label("unknown_micro"),
                    func.count().filter(L.cost_status == "unknown").label("unknown_charges"),
                    _sum(L.input_tokens).label("input_tokens"),
                    _sum(L.cached_input_tokens).label("cached_input_tokens"),
                    _sum(L.output_tokens).label("output_tokens"),
                    _sum(L.cost_micro, REPEATED).label("repeated_micro"),
                    func.count().filter(REPEATED).label("repeated_charges"),
                    _sum(L.cost_micro, FAILED).label("failed_micro"),
                    func.count().filter(FAILED).label("failed_charges"),
                    # Of these it is no longer known whether they failed.
                    _sum(L.cost_micro, A.id.is_(None)).label("unattributable_micro"),
                ),
                scope,
                attempts=True,
            )
        )
    ).one()
    found: dict[str, Any] = {k: int(v) for k, v in row._mapping.items()}
    found |= {"requests": None, "saved_by_exact_cache_micro": None, "cache_hits": None}
    if (traffic := scope.traffic()) is not None:
        seen = (
            await db.execute(
                select(
                    func.count().label("requests"),
                    _sum(R.saved_micro).label("saved_by_exact_cache_micro"),
                    func.count().filter(R.cache_status == "hit").label("cache_hits"),
                ).where(*traffic)
            )
        ).one()
        found |= {k: int(v) for k, v in seen._mapping.items()}
    return found


async def held(db: AsyncSession, team_id: UUID) -> int | None:
    """What budgets hold right now for calls under way. One call may hold in several budgets, so
    each counts once. None: without a budget nothing is held, and nothing is known."""
    if not await db.scalar(
        select(Budget.id).where(Budget.team_id == team_id, Budget.enabled.is_(True)).limit(1)
    ):
        return None
    h = BudgetReservation
    each = (
        select(func.max(h.amount_micro).label("amount"))
        .join(R, R.id == h.request_id)
        .where(h.status == "active", R.team_id == team_id)
        .group_by(h.request_id, h.attempt_no)
        .subquery()
    )
    return int(await db.scalar(select(func.coalesce(func.sum(each.c.amount), 0))) or 0)


async def imported(db: AsyncSession, scope: Scope) -> dict[str, int]:
    u = ImportedUsage
    row = (
        await db.execute(
            select(
                func.count().label("records"),
                _sum(u.cost_micro).label("cost_micro"),
                func.count().filter(u.cost_micro.is_(None)).label("without_cost"),
            ).where(
                u.team_id == scope.team_id, u.occurred_at >= scope.start, u.occurred_at < scope.end
            )
        )
    ).one()
    return {k: int(v) for k, v in row._mapping.items()}


async def _names(db: AsyncSession, team_id: UUID, by: Dimension, values: Iterable[str]) -> Any:
    """Labels for IDs, also of keys that were revoked. Never more than a name."""
    wanted = [v for v in values if v]
    if by == "api_key":
        rows = await db.execute(
            select(cast(ApiKey.id, String), ApiKey.name, ApiKey.revoked_at).where(
                ApiKey.team_id == team_id, ApiKey.id.in_([UUID(v) for v in wanted])
            )
        )
        return {i: name + (" (revoked)" if revoked else "") for i, name, revoked in rows}
    if by == "prompt":
        ids = {UUID(v.partition(SEPARATOR)[0]) for v in wanted}
        named = {
            str(i): name
            for i, name in await db.execute(
                select(Prompt.id, Prompt.name).where(Prompt.team_id == team_id, Prompt.id.in_(ids))
            )
        }
        out = {}
        for v in wanted:
            prompt, _, version = v.partition(SEPARATOR)
            out[v] = f"{named.get(prompt, 'Deleted prompt')} v{version}"
        return out
    return {}


async def breakdown(db: AsyncSession, scope: Scope, by: Dimension, limit: int) -> dict[str, Any]:
    """The rows and `rest` add up to the total, in both periods."""
    value = DIMENSIONS[by]
    logged = by in _LOGGED
    known: Any = ~_GONE if logged else literal(True)

    async def read(s: Scope) -> dict[tuple[str | None, bool], Any]:
        rows = await db.execute(
            _joined(
                select(
                    value.label("value"),
                    known.label("known"),
                    _sum(L.cost_micro).label("cost_micro"),
                    _sum(L.input_tokens).label("input_tokens"),
                    _sum(L.output_tokens).label("output_tokens"),
                    func.count().label("charges"),
                    func.count(L.request_id.distinct()).label("requests"),
                    _sum(L.cost_micro, L.cost_status != "metered").label("unconfirmed_micro"),
                ),
                s,
                log=logged,
            ).group_by("value", "known")
        )
        return {(r.value, r.known): r for r in rows}

    now, before = await read(scope), await read(scope.before())
    order = sorted(
        now.keys() | before.keys(),
        key=lambda k: (
            -(now[k].cost_micro if k in now else 0),
            -(before[k].cost_micro if k in before else 0),
            str(k),
        ),
    )
    shown = order[:limit]
    names = await _names(db, scope.team_id, by, [v for v, _ in shown if v])
    total = sum(int(r.cost_micro) for r in now.values())
    rows = []
    for key in shown:
        text, is_known = key
        r, p = now.get(key), before.get(key)
        cost = int(r.cost_micro) if r else 0
        rows.append(
            {
                "value": text,
                "state": "value" if text is not None else "none" if is_known else "unavailable",
                "label": names.get(text, text) if by != "api_key" or text is None
                else names.get(text, "Removed key"),
                "cost_micro": cost,
                "previous_micro": int(p.cost_micro) if p else 0,
                "share": cost / total if total else None,
                "requests": r.requests if r else 0,
                "charges": r.charges if r else 0,
                "input_tokens": int(r.input_tokens) if r else 0,
                "output_tokens": int(r.output_tokens) if r else 0,
                "unconfirmed_micro": int(r.unconfirmed_micro) if r else 0,
            }
        )  # fmt: skip
    earlier = sum(int(r.cost_micro) for r in before.values())
    return {
        "by": by,
        "rows": rows,
        "total_micro": total,
        "previous_total_micro": earlier,
        "rest": {
            "values": len(order) - len(shown),
            "cost_micro": total - sum(r["cost_micro"] for r in rows),
            "previous_micro": earlier - sum(r["previous_micro"] for r in rows),
        },
    }


def _entries(scope: Scope) -> Any:
    query: Any = select(L, R.id, R.status, R.requested_model, A.status, A.error_class, ApiKey.name)
    query = query.select_from(L).outerjoin(R, _SAME_REQUEST).outerjoin(A, _SAME_ATTEMPT)
    return (
        query.outerjoin(ApiKey, ApiKey.id == L.api_key_id)
        .where(*scope.conditions())
        .order_by(L.created_at.desc(), L.id.desc())
    )


def _entry(row: Any) -> dict[str, Any]:
    charge, request, status, requested, attempt, error, key = row
    return {
        "id": charge.id,
        "created_at": charge.created_at,
        "request_id": charge.request_id,
        # Whether the request can still be opened.
        "in_log": request is not None,
        "request_status": status,
        "requested_model": requested,
        "attempt_no": charge.attempt_no,
        "attempt_status": attempt,
        "error_class": error,
        "provider": charge.provider,
        "model": charge.model,
        "api_key_name": key,
        "project": charge.project,
        "end_user": charge.end_user,
        "input_tokens": charge.input_tokens,
        "cached_input_tokens": charge.cached_input_tokens,
        "output_tokens": charge.output_tokens,
        "cost_micro": charge.cost_micro,
        "cost_status": charge.cost_status,
        "price_version": charge.price_version,
    }


async def entries(db: AsyncSession, scope: Scope, cursor: str | None, limit: int) -> dict[str, Any]:
    query = _entries(scope)
    if cursor:
        at, row_id = decode_cursor(cursor)
        try:
            start = datetime.fromisoformat(at)
        except (ValueError, TypeError):
            raise bad_request("Invalid cursor", param="cursor") from None
        query = query.where(tuple_(L.created_at, L.id) < tuple_(literal(start), literal(row_id)))
    rows = [_entry(r) for r in await db.execute(query.limit(limit + 1))]
    more, rows = len(rows) > limit, rows[:limit]
    last = rows[-1] if more else None
    return {
        "items": rows,
        "next_cursor": encode_cursor(last["created_at"].isoformat(), last["id"]) if last else None,
    }


def export(scope: Scope, limit: int) -> Any:
    """The statement of an export and the function that reads its rows."""
    return _entries(scope).limit(limit), _entry


# --- why it changed ---------------------------------------------------------------------------


async def _prices(db: AsyncSession, team_id: UUID) -> dict[tuple[str, str, int], ModelPricing]:
    rows = await db.execute(
        select(Provider.slug, Model.upstream_id, ModelPricing)
        .join(Model, Model.id == ModelPricing.model_id)
        .join(Provider, Provider.id == Model.provider_id)
        .where(Model.team_id == team_id)
    )
    return {(slug, name, price.version): price for slug, name, price in rows}


def _usage(rows: Sequence[Any], prices: dict[tuple[str, str, int], ModelPricing]) -> Usage:
    """One model in one period. Its rows differ by the version of the price."""
    kinds = [0, 0, 0]
    paid = [Fraction(), Fraction(), Fraction()]
    known = True
    for r in rows:
        tokens = (int(r.input - r.cached), int(r.cached), int(r.output))
        p = prices.get((r.provider, r.model, r.price_version))
        if p is None:
            known = False
            continue
        cached = p.cached_input_micro_per_mtok
        rates = (
            p.input_micro_per_mtok,
            p.input_micro_per_mtok if cached is None else cached,
            p.output_micro_per_mtok,
        )
        for i in range(3):
            kinds[i] += tokens[i]
            paid[i] += Fraction(tokens[i] * rates[i], MICRO)
    average: Rates = (
        paid[0] / kinds[0] if kinds[0] else Fraction(),
        paid[1] / kinds[1] if kinds[1] else Fraction(),
        paid[2] / kinds[2] if kinds[2] else Fraction(),
    )
    return Usage(
        sum(r.requests for r in rows), sum(int(r.cost) for r in rows),
        (kinds[0], kinds[1], kinds[2]), average if known else None,
    )  # fmt: skip


async def change(db: AsyncSession, scope: Scope) -> dict[str, Any]:
    """Why this period cost more or less than the one before it."""
    prices = await _prices(db, scope.team_id)
    found: list[dict[str, Usage]] = []
    repeats = []
    for s in (scope.before(), scope):
        rows = await db.execute(
            _joined(
                select(
                    L.provider,
                    L.model,
                    L.price_version,
                    REPEATED.label("repeated"),
                    func.count().label("requests"),
                    _sum(L.cost_micro).label("cost"),
                    _sum(L.input_tokens).label("input"),
                    _sum(L.cached_input_tokens).label("cached"),
                    _sum(L.output_tokens).label("output"),
                ),
                s,
            ).group_by(L.provider, L.model, L.price_version, REPEATED)
        )
        groups: dict[str, list[Any]] = {}
        again = 0
        for r in rows:
            if r.repeated:
                again += int(r.cost)
            else:
                groups.setdefault(f"{r.provider}{SEPARATOR}{r.model}", []).append(r)
        found.append({name: _usage(g, prices) for name, g in groups.items()})
        repeats.append(again)
    before, after = found
    earlier = sum(u.cost for u in before.values()) + repeats[0]
    current = sum(u.cost for u in after.values()) + repeats[1]
    return {
        "previous_micro": earlier,
        "current_micro": current,
        "change_micro": current - earlier,
        # None: nothing was charged before, so everything is new.
        "parts": explain(before, after, repeats[0], repeats[1]),
        "requests": {
            "previous": sum(u.requests for u in before.values()),
            "current": sum(u.requests for u in after.values()),
        },
        "models_without_price": sorted(
            {name for group in found for name, u in group.items() if u.rates is None}
        ),
    }


# --- where it is going ------------------------------------------------------------------------


# Shown wherever there is no forecast, with the reason and what was spent so far.
NO_FORECAST = "Insufficient spending history for a reliable forecast."


@dataclass(frozen=True, slots=True)
class Spent:
    """Per day in UTC, the current one included."""

    days: dict[date, int]
    # Of the last four weeks: charges that are the most an attempt could have cost, because
    # nobody knows what it did, and those that are estimates of what arrived.
    unknown: int
    estimated: int


async def _by_day(db: AsyncSession, where: Sequence[ColumnElement[bool]], now: datetime) -> Spent:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = func.date_trunc("day", L.created_at, "UTC")
    rows = await db.execute(
        select(
            day.label("day"),
            func.sum(L.cost_micro).label("cost"),
            _sum(L.cost_micro, L.cost_status == "unknown").label("unknown"),
            _sum(L.cost_micro, L.cost_status == "estimated").label("estimated"),
        )
        .where(*where, L.created_at >= today - timedelta(days=HISTORY), L.created_at <= now)
        .group_by(day)
    )
    found = [(r.day.astimezone(UTC).date(), r) for r in rows]
    recent = [r for d, r in found
              if today.date() - timedelta(days=forecast.WEEKDAYS) <= d < today.date()]  # fmt: skip
    return Spent(
        {d: int(r.cost) for d, r in found},
        sum(int(r.unknown) for r in recent), sum(int(r.estimated) for r in recent),
    )  # fmt: skip


Ahead = forecast.Outlook | forecast.Reason


def _look_ahead(
    spent: Spent, now: datetime, end: datetime
) -> tuple[date | None, list[int], int, Ahead]:
    today = now.date()
    first, history = forecast.series(spent.days, today)
    days = (end.date() - today).days
    used = spent.days.get(today, 0)
    recent = sum(history[-forecast.WEEKDAYS :])
    unknown = spent.unknown / recent if recent else 0
    return first, history, used, forecast.outlook(history, used, days, unknown)


def _history(first: date | None, history: list[int], spent: Spent) -> dict[str, Any]:
    """What the last four weeks were. Nothing in it is an estimate of what comes."""
    recent = history[-forecast.WEEKDAYS :]
    return {
        "first_day": first,
        "days": len(recent),
        "active_days": sum(v > 0 for v in recent),
        "total_micro": sum(recent),
        "largest_day_micro": max(recent, default=0),
        "unknown_micro": spent.unknown,
        "estimated_micro": spent.estimated,
    }


def _month(history: list[int], ahead: Ahead, spent: int, days: int) -> dict[str, Any]:
    base = {"spent_micro": spent, "days_left": days, "complete_days": len(history),
            "least_days": forecast.LEAST_DAYS}  # fmt: skip
    if isinstance(ahead, str):
        return {**base, "state": "insufficient_history", "reason": ahead, "message": NO_FORECAST}
    rest = sum(ahead.days)
    return {
        **base,
        "state": "estimate",
        "expected_micro": spent + rest,
        "low_micro": spent + round(rest * ahead.low),
        "high_micro": spent + round(rest * ahead.high),
        "range_basis": ahead.basis,
        "method": ahead.used.method,
        "backtest": {
            "trials": ahead.used.trials,
            "days_ahead": ahead.used.days,
            "error": ahead.used.error,
            "bias": ahead.used.bias,
            "total_error": ahead.used.total_error,
            "miss_micro": ahead.used.miss_micro,
        },
    }


async def outlook(db: AsyncSession, team_id: UUID, now: datetime) -> dict[str, Any]:
    start, end = period_bounds("monthly", now)
    team = [L.team_id == team_id]
    by_day = await _by_day(db, team, now)
    first, history, today, ahead = _look_ahead(by_day, now, end)
    spent = sum(v for d, v in by_day.days.items() if d >= start.date())
    week = history[-forecast.WEEK :]
    days: list[dict[str, Any]] = []
    if first:
        days = [
            {"day": first + timedelta(days=i), "cost_micro": v, "complete": True}
            for i, v in enumerate(history)
        ][-60:]
        days.append({"day": now.date(), "cost_micro": today, "complete": False})
    return {
        "timezone": "UTC",
        "as_of": now,
        "days": days,
        "daily_micro": round(sum(week) / len(week)) if len(week) == forecast.WEEK else None,
        "history": _history(first, history, by_day),
        "ahead": None if isinstance(ahead, str) else ahead.days,
        "month": {"start": start, "end": end,
                  **_month(history, ahead, spent, (end.date() - now.date()).days)},
        "budgets": await _budgets(db, team_id, now),
        "anomalies": {
            "state": "ok" if len(history) >= forecast.LEAST_BASELINE else "insufficient_history",
            "least_days": forecast.LEAST_BASELINE,
            "days": forecast.anomalies(first, history, today) if first else [],
        },
    }  # fmt: skip


async def _budgets(db: AsyncSession, team_id: UUID, now: datetime) -> list[dict[str, Any]]:
    out = []
    rows = await db.scalars(
        select(Budget)
        .where(Budget.team_id == team_id, Budget.enabled.is_(True))
        .order_by(Budget.api_key_id.is_not(None), Budget.project.is_not(None), Budget.period,
                  Budget.name)
        .limit(100)
    )  # fmt: skip
    for b in rows.all():
        start, end = period_bounds(b.period, now)
        used = BudgetPeriod.spent_micro + BudgetPeriod.reserved_micro
        window = await db.scalar(
            select(BudgetPeriod)
            .where(BudgetPeriod.budget_id == b.id, BudgetPeriod.period_start == start)
            .order_by(used.desc())
            .limit(1)
        )
        # A budget per end user is shown by the one who is closest to the limit.
        subject = window.subject if window else ""
        covered = charges_of(b, team_id, subject)
        known = b.per_end_user is False or bool(subject)
        spent = 0
        if known:
            within = (L.created_at >= start, L.created_at < end)
            spent = int(await db.scalar(select(_sum(L.cost_micro)).where(*covered, *within)) or 0)
        reserved = window.reserved_micro if window else 0
        by_day = await _by_day(db, covered, now) if known else Spent({}, 0, 0)
        _, history, _, ahead = _look_ahead(by_day, now, end)
        marks = []
        for percent in sorted({*b.warn_percents, 100}):
            target = b.limit_micro * percent // 100
            at = None
            if spent + reserved >= target:
                state = "reached"
            elif isinstance(ahead, str):
                state = "insufficient_history"
            else:
                at = forecast.reached_at(target - spent - reserved, ahead.days, now, end)
                state = "expected" if at else "not_in_this_period"
            marks.append({"percent": percent, "micro": target, "state": state, "at": at})
        out.append(
            {
                "id": b.id, "name": b.name, "period": b.period, "api_key_id": b.api_key_id,
                "project": b.project, "per_end_user": b.per_end_user, "end_user": subject or None,
                "hard_limit": b.hard_limit, "limit_micro": b.limit_micro, "spent_micro": spent,
                "reserved_micro": reserved, "period_start": start, "period_end": end,
                # What the budget itself counted. It differs only while a charge is being posted.
                "counted_micro": window.spent_micro if window else None,
                "thresholds": marks,
                "end": _month(history, ahead, spent, (end.date() - now.date()).days),
            }
        )  # fmt: skip
    return out


# --- what could be done about it --------------------------------------------------------------

# Below these a recommendation would be about noise.
LEAST_BENEFIT = 1000
LEAST_REQUESTS = 30


def _priced(m: ModelSpec, tokens_in: int, cached: int, tokens_out: int) -> int:
    """At today's price. Sums of many requests, so the rate for a long prompt does not apply."""
    assert m.price is not None
    flat = replace(m.price, long_context_threshold=None)
    return flat.charge(tokens_in, tokens_out, cached, 0)


async def recommendations(db: AsyncSession, scope: Scope, config: TeamConfig) -> dict[str, Any]:
    """Ideas, best first. Their benefits are never added up: they can concern the same charges."""
    found: list[dict[str, Any]] = []
    wasted = await db.execute(
        _joined(
            select(
                L.provider,
                L.model,
                _sum(L.cost_micro).label("cost"),
                func.count().label("charges"),
                func.count(L.request_id.distinct()).label("requests"),
            ),
            replace(scope, part="failed"),
        ).group_by(L.provider, L.model)
    )
    for r in wasted:
        if int(r.cost) < LEAST_BENEFIT:
            continue
        found.append(
            {
                "kind": "failed_attempts",
                "scope": {"provider": r.provider, "model": f"{r.provider}/{r.model}"},
                "alternative": None,
                "requests": r.requests,
                "benefit_micro": int(r.cost),
                "basis": "observed",
                "enough": r.requests >= LEAST_REQUESTS,
                "evidence": {"model": f"{r.provider}/{r.model}", "part": "failed"},
                "simulate": None,
                "notes": ["most_it_can_save"],
            }
        )
    policies = {a: p for a, p in config.policies.items() if len(p.rules) > 1}
    routed = await db.execute(
        _joined(
            select(
                R.requested_model,
                L.provider,
                L.model,
                _sum(L.cost_micro).label("cost"),
                _sum(L.input_tokens).label("input"),
                _sum(L.cached_input_tokens).label("cached"),
                _sum(L.output_tokens).label("output"),
                func.count().label("requests"),
            ),
            scope,
            log=True,
            attempts=True,
        )
        .where(R.requested_model.in_(list(policies)) if policies else false(),
               A.status == "success", L.cost_status == "metered")
        .group_by(R.requested_model, L.provider, L.model)
    )  # fmt: skip
    for r in routed:
        ref = f"{r.provider}/{r.model}"
        tokens = int(r.input), int(r.cached), int(r.output)
        options = [
            (_priced(rule.model, tokens[0], 0, tokens[2]), rule.model.ref)
            for rule in policies[r.requested_model].rules
            if rule.model.enabled and rule.model.provider.enabled and rule.model.price
            and rule.model.kind == "chat" and rule.model.ref != ref
        ]  # fmt: skip
        if not options:
            continue
        price, cheapest = min(options)
        if (benefit := int(r.cost) - price) < LEAST_BENEFIT:
            continue
        found.append(
            {
                "kind": "cheaper_model",
                "scope": {"alias": r.requested_model, "provider": r.provider, "model": ref},
                "alternative": cheapest,
                "requests": r.requests,
                "benefit_micro": benefit,
                "basis": "modeled",
                "enough": r.requests >= LEAST_REQUESTS,
                "evidence": {"model": ref},
                "simulate": {"alias": r.requested_model, "strategy": "lowest_cost"},
                "notes": ["same_tokens_assumed", "quality_not_compared", "eligibility_unchecked"],
            }
        )
    if not config.cache_enabled:
        repeatable = (
            await db.execute(
                _joined(
                    select(_sum(L.cost_micro).label("cost"), func.count().label("requests")),
                    scope,
                    log=True,
                ).where(
                    cast(R.params["temperature"].astext, String).in_(["0", "0.0"]),
                    _endpoint == "chat",
                    func.coalesce(cast(R.params["image_count"].astext, Integer), 0) == 0,
                )
            )
        ).one()
        if int(repeatable.cost) >= LEAST_BENEFIT and repeatable.requests >= LEAST_REQUESTS:
            found.append(
                {
                    "kind": "exact_cache",
                    "scope": {},
                    "alternative": None,
                    "requests": repeatable.requests,
                    # Relay keeps no prompts, so it cannot know how many were the same.
                    "benefit_micro": None,
                    "basis": "unknown",
                    "enough": True,
                    "evidence": {"endpoint": "chat"},
                    "simulate": None,
                    "notes": ["repeats_unknown"],
                }
            )
    found.extend(await _semantic(db, scope))
    found.sort(
        key=lambda f: (
            f["benefit_micro"] is None, not f["enough"], -(f["benefit_micro"] or 0),
            f["kind"], str(f["scope"]),
        )
    )  # fmt: skip
    found = found[:20]
    for i, one in enumerate(found):
        one["rank"] = i + 1
        one["overlaps_with"] = [
            j + 1 for j, other in enumerate(found) if j != i and _overlap(one, other)
        ]
    return {"items": found, "least_requests": LEAST_REQUESTS}


async def _semantic(db: AsyncSession, scope: Scope) -> list[dict[str, Any]]:
    """Whether looking for similar questions pays. Every lookup is paid for, found or not, so
    what matches were worth is never named without what all lookups cost."""
    S = SemanticCache
    within = (
        S.team_id == scope.team_id, S.mode != "off", R.created_at >= S.evidence_since,
        R.created_at >= scope.start, R.created_at < scope.end,
    )  # fmt: skip
    of_cache = and_(R.semantic_cache_id == S.id, R.team_id == S.team_id)
    matches = R.semantic_status.in_(("hit", "would_hit"))
    worth = await db.execute(
        select(
            S.id, S.alias, S.mode, S.same_subject, func.count().filter(matches).label("matches"),
            _sum(R.semantic_saved_micro, matches).label("worth"),
            _sum(R.semantic_saved_micro, R.semantic_status == "hit").label("saved"),
        ).join(R, of_cache).where(*within).group_by(S.id, S.alias, S.mode, S.same_subject)
    )  # fmt: skip
    charges = await db.execute(
        select(S.id, func.count().label("lookups"), _sum(L.cost_micro).label("cost"))
        .join(R, of_cache)
        .join(L, and_(_SAME_REQUEST, L.attempt_no == 0))
        .where(*within)
        .group_by(S.id)
    )
    paid = {r.id: (r.lookups, int(r.cost)) for r in charges}
    out = []
    for r in worth:
        lookups, cost = paid.get(r.id, (0, 0))
        net = int(r.worth) - cost
        one: dict[str, Any] = {
            "scope": {"alias": r.alias}, "alternative": None, "basis": "modeled",
            "evidence": {"endpoint": "chat"}, "simulate": None,
        }  # fmt: skip
        # Serving can give wrong answers, so money alone is no reason to advise it: only settings
        # that may serve, and only after as many matches as the settings page asks for.
        observed = r.mode == "observe" and r.same_subject and r.matches >= ENOUGH
        if observed and net >= LEAST_BENEFIT:
            out.append(one | {
                "kind": "semantic_cache", "requests": r.matches, "benefit_micro": net,
                "enough": True,
                "notes": ["experimental", "observe_mode", "lookups_subtracted"],
            })  # fmt: skip
        elif net < 0 and cost - int(r.saved) >= LEAST_BENEFIT:
            out.append(one | {
                "kind": "semantic_cache_off", "requests": lookups,
                "benefit_micro": cost - int(r.saved), "enough": lookups >= LEAST_REQUESTS,
                "notes": ["lookups_cost_more"],
            })  # fmt: skip
    return out


def _overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether some charge can be part of both. A scope that names less covers more."""
    return all(a["scope"][k] == b["scope"][k] for k in a["scope"].keys() & b["scope"].keys())
