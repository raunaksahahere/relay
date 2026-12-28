"""Aggregates, computed from the same rows the request log shows.

Traffic and latency come from gateway_requests; money and tokens come from usage_ledger.
Nothing is pre-computed, so a card, a chart and the log cannot disagree.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Depends, Query
from sqlalchemy import ColumnElement, Float, Integer, and_, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ContainerDep, DbDep, UserDep, Viewer
from app.core.errors import bad_request
from app.models import (
    ApiKey,
    Budget,
    BudgetPeriod,
    CircuitBreakerEvent,
    GatewayRequest,
    Model,
    Notification,
    Provider,
    ProviderAttempt,
    Team,
    TeamMember,
    UsageLedger,
)
from app.security.permissions import Role

router = APIRouter(prefix="/api/teams/{team_id}/analytics", tags=["analytics"])
teams_router = APIRouter(prefix="/api/analytics", tags=["analytics"])

_PRESETS = {
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
# Round bucket sizes, smallest first; the first giving at most 60 points is used.
_BUCKETS = [15, 60, 120, 300, 900, 1800, 3600, 7200, 14400, 43200, 86400, 604800]

R = GatewayRequest
L = UsageLedger
# Failures of the service. Policy outcomes (limits, budgets, bad input) and client
# disconnects are not reliability failures, so they stay out of the success rate.
_FAILED = R.status.in_(("error", "interrupted"))
_SERVED = R.status == "success"


class Window:
    def __init__(self, start: datetime, end: datetime) -> None:
        self.start, self.end = start, end
        seconds = (end - start).total_seconds()
        self.bucket = next((b for b in _BUCKETS if seconds / b <= 60), _BUCKETS[-1])

    def of(self, column: Any) -> ColumnElement[bool]:
        return and_(column >= self.start, column < self.end)

    def previous(self) -> "Window":
        return Window(self.start - (self.end - self.start), self.start)

    def bin(self, column: Any) -> ColumnElement[int]:
        # A cast alone rounds, which moves the end of a bucket into the next one.
        epoch = cast(func.floor(func.extract("epoch", column)), Integer)
        return epoch - epoch % self.bucket

    def points(self) -> list[int]:
        first = int(self.start.timestamp()) // self.bucket * self.bucket
        return list(range(first, int(self.end.timestamp()) + 1, self.bucket))


def window(
    range_: Annotated[Literal["15m", "1h", "24h", "7d", "30d", "custom"], Query(alias="range")] = (
        "24h"
    ),
    start: datetime | None = None,
    end: datetime | None = None,
) -> Window:
    if range_ != "custom":
        now = datetime.now(UTC)
        return Window(now - _PRESETS[range_], now)
    if start is None or end is None or start.tzinfo is None or end.tzinfo is None:
        raise bad_request("A custom range needs start and end with time zones")
    if not timedelta(0) < end - start <= timedelta(days=366):
        raise bad_request("A custom range must be between zero and 366 days long")
    return Window(start.astimezone(UTC), end.astimezone(UTC))


WindowDep = Annotated[Window, Depends(window)]


def _pct(q: float, column: Any = R.latency_ms) -> Any:
    return func.percentile_cont(q).within_group(column.asc()).filter(_SERVED)


async def _totals(db: AsyncSession, team_id: Any, w: Window) -> dict[str, Any]:
    q = (
        await db.execute(
            select(
                func.count().label("requests"),
                func.count().filter(_SERVED).label("ok"),
                func.count().filter(_FAILED).label("failed"),
                _pct(0.5).label("p50"),
                _pct(0.95).label("p95"),
                func.count().filter(R.cache_status == "hit").label("hits"),
                func.count().filter(R.cache_status == "miss").label("misses"),
                func.count().filter(R.fallback_count > 0).label("fell_back"),
                func.count().filter(R.attempt_count > 0).label("attempted"),
                func.coalesce(func.sum(R.saved_micro), 0).label("saved"),
            ).where(R.team_id == team_id, R.status != "in_progress", w.of(R.created_at))
        )
    ).one()
    money = (
        await db.execute(
            select(
                func.coalesce(func.sum(L.cost_micro), 0).label("cost"),
                func.coalesce(func.sum(L.input_tokens), 0).label("tokens_in"),
                func.coalesce(func.sum(L.output_tokens), 0).label("tokens_out"),
            ).where(L.team_id == team_id, w.of(L.created_at))
        )
    ).one()

    def ratio(a: int, b: int) -> float | None:
        return a / b if b else None

    return {
        "requests": q.requests,
        "success_rate": ratio(q.ok, q.ok + q.failed),
        "p50_ms": q.p50,
        "p95_ms": q.p95,
        "cost_micro": int(money.cost),
        "input_tokens": int(money.tokens_in),
        "output_tokens": int(money.tokens_out),
        "cache_hit_rate": ratio(q.hits, q.hits + q.misses),
        "fallback_rate": ratio(q.fell_back, q.attempted),
        "estimated_saved_micro": int(q.saved),
    }


@router.get("/overview")
async def overview(access: Viewer, db: DbDep, w: WindowDep) -> dict[str, Any]:
    team = access.team_id
    current = await _totals(db, team, w)
    previous = await _totals(db, team, w.previous())
    active = await db.scalar(
        select(func.count(func.distinct(ProviderAttempt.provider))).where(
            ProviderAttempt.team_id == team,
            ProviderAttempt.status == "success",
            w.of(ProviderAttempt.created_at),
        )
    )
    enabled = await db.scalar(
        select(func.count()).where(Provider.team_id == team, Provider.enabled.is_(True))
    )
    now = datetime.now(UTC)
    # A period has a row only once something was spent in it. A budget without one is at 0%.
    used = (
        cast(func.coalesce(BudgetPeriod.spent_micro + BudgetPeriod.reserved_micro, 0), Float)
        / Budget.limit_micro
    )
    budget = (
        await db.execute(
            select(Budget.name, Budget.period, used.label("used"))
            .outerjoin(
                BudgetPeriod,
                and_(
                    BudgetPeriod.budget_id == Budget.id,
                    BudgetPeriod.period_start <= now,
                    BudgetPeriod.period_end > now,
                ),
            )
            .where(Budget.team_id == team, Budget.enabled.is_(True))
            .order_by(used.desc())
            .limit(1)
        )
    ).one_or_none()
    # Seeded history is real rows but not real traffic, so the UI can say so.
    seeded = await db.scalar(
        select(func.count()).where(R.team_id == team, R.source == "seed", w.of(R.created_at))
    )
    simulated = await db.scalar(
        select(func.count()).where(
            R.team_id == team, R.simulated.is_(True), w.of(R.created_at), R.status != "in_progress"
        )
    )
    alerts = await db.scalar(
        select(func.count()).where(Notification.team_id == team, Notification.status == "open")
    )
    return {
        "current": current,
        "previous": previous,
        "active_providers": active or 0,
        "enabled_providers": enabled or 0,
        "tightest_budget": {
            "name": budget.name,
            "period": budget.period,
            "used_percent": round(budget.used * 100, 2),
        }
        if budget
        else None,
        "open_alerts": alerts or 0,
        "generated_requests": seeded or 0,
        "simulated_requests": simulated or 0,
        "window": {"start": w.start, "end": w.end, "bucket_seconds": w.bucket},
    }


@router.get("/timeseries")
async def timeseries(access: Viewer, db: DbDep, w: WindowDep) -> list[dict[str, Any]]:
    """Volume, latency, spending, errors and fallbacks in even buckets, gaps filled."""
    bucket = w.bin(R.created_at).label("slot")
    traffic = {
        r.slot: r
        for r in await db.execute(
            select(
                bucket,
                func.count().label("requests"),
                func.count().filter(_SERVED).label("ok"),
                func.count().filter(_FAILED).label("failed"),
                func.count().filter(~_SERVED & ~_FAILED).label("refused"),
                func.count().filter(R.fallback_count > 0).label("fallbacks"),
                _pct(0.5).label("p50"),
                _pct(0.95).label("p95"),
                _pct(0.99).label("p99"),
            )
            .where(R.team_id == access.team_id, R.status != "in_progress", w.of(R.created_at))
            .group_by(bucket)
        )
    }
    money_bucket = w.bin(L.created_at).label("slot")
    money = {
        r.slot: r
        for r in await db.execute(
            select(
                money_bucket,
                func.sum(L.cost_micro).label("cost"),
                func.sum(L.input_tokens).label("tokens_in"),
                func.sum(L.output_tokens).label("tokens_out"),
            )
            .where(L.team_id == access.team_id, w.of(L.created_at))
            .group_by(money_bucket)
        )
    }
    out = []
    for t in w.points():
        a, b = traffic.get(t), money.get(t)
        out.append(
            {
                "t": t,
                "requests": a.requests if a else 0,
                "success": a.ok if a else 0,
                "failed": a.failed if a else 0,
                "refused": a.refused if a else 0,
                "fallbacks": a.fallbacks if a else 0,
                # Null, not zero: no traffic means no latency.
                "p50_ms": a.p50 if a else None,
                "p95_ms": a.p95 if a else None,
                "p99_ms": a.p99 if a else None,
                "cost_micro": int(b.cost) if b else 0,
                "input_tokens": int(b.tokens_in) if b else 0,
                "output_tokens": int(b.tokens_out) if b else 0,
            }
        )
    return out


@router.get("/breakdown")
async def breakdown(access: Viewer, db: DbDep, w: WindowDep) -> dict[str, Any]:
    team = access.team_id

    async def spend(*columns: Any) -> list[dict[str, Any]]:
        rows = await db.execute(
            select(
                *columns,
                func.sum(L.cost_micro).label("cost_micro"),
                func.sum(L.input_tokens).label("input_tokens"),
                func.sum(L.output_tokens).label("output_tokens"),
                func.count().label("charges"),
            )
            .where(L.team_id == team, w.of(L.created_at))
            .group_by(*columns)
            .order_by(func.sum(L.cost_micro).desc(), *columns)
        )
        return [
            {
                **r,
                "cost_micro": int(r["cost_micro"]),
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
            }
            for r in rows.mappings()
        ]

    a = ProviderAttempt
    providers = await db.execute(
        select(
            a.provider,
            func.count().label("attempts"),
            func.count().filter(a.status == "failed").label("failed"),
            func.percentile_cont(0.5)
            .within_group(a.latency_ms.asc())
            .filter(a.status == "success")
            .label("p50_ms"),
            func.percentile_cont(0.95)
            .within_group(a.latency_ms.asc())
            .filter(a.status == "success")
            .label("p95_ms"),
        )
        .where(a.team_id == team, w.of(a.created_at))
        .group_by(a.provider)
        .order_by(func.count().desc())
    )
    requests = await db.execute(
        select(R.provider, func.count().label("requests"))
        .where(R.team_id == team, w.of(R.created_at), R.provider.is_not(None), _SERVED)
        .group_by(R.provider)
        .order_by(func.count().desc())
    )
    endpoint = func.coalesce(R.params["endpoint"].astext, "chat")
    upstream = R.params["upstream_api"].astext
    endpoints = await db.execute(
        select(
            endpoint.label("endpoint"),
            upstream.label("upstream_api"),
            func.count().label("requests"),
            func.count().filter(R.params["image_count"].is_not(None)).label("with_images"),
            # A part of the output tokens, shown apart and never added to them.
            func.coalesce(func.sum(cast(R.params["reasoning_tokens"].astext, Integer)), 0).label(
                "reasoning_tokens"
            ),
        )
        .where(R.team_id == team, w.of(R.created_at))
        .group_by(endpoint, upstream)
        .order_by(func.count().desc())
    )
    errors = await db.execute(
        select(R.error_code, func.count().label("count"))
        .where(R.team_id == team, w.of(R.created_at), R.error_code.is_not(None))
        .group_by(R.error_code)
        .order_by(func.count().desc())
        .limit(12)
    )
    attempt_errors = await db.execute(
        select(a.provider, a.error_class, func.count().label("count"))
        .where(a.team_id == team, w.of(a.created_at), a.error_class.is_not(None))
        .group_by(a.provider, a.error_class)
        .order_by(func.count().desc())
    )
    fallback = (
        await db.execute(
            select(
                func.count().label("total"),
                func.sum(case((_SERVED, 1), else_=0)).label("saved"),
            ).where(R.team_id == team, w.of(R.created_at), R.fallback_count > 0)
        )
    ).one()
    key_costs = await db.execute(
        select(
            ApiKey.name,
            func.sum(L.cost_micro).label("cost"),
            func.sum(L.input_tokens + L.output_tokens).label("tokens"),
        )
        .select_from(L)
        .outerjoin(ApiKey, ApiKey.id == L.api_key_id)
        .where(L.team_id == team, w.of(L.created_at))
        .group_by(ApiKey.id, ApiKey.name)
        .order_by(func.sum(L.cost_micro).desc())
    )
    return {
        "cost_by_provider": await spend(L.provider),
        "cost_by_model": await spend(L.provider, L.model),
        "cost_by_key": [
            # Without a key, the call came from the dashboard playground.
            {"name": r.name or "Playground", "cost_micro": int(r.cost), "tokens": int(r.tokens)}
            for r in key_costs
        ],
        "cost_by_status": await spend(L.cost_status),
        "providers": [dict(r) for r in providers.mappings()],
        "requests_by_provider": [dict(r) for r in requests.mappings()],
        "requests_by_endpoint": [
            {**r, "reasoning_tokens": int(r["reasoning_tokens"])} for r in endpoints.mappings()
        ],
        "errors": [dict(r) for r in errors.mappings()],
        "attempt_errors": [dict(r) for r in attempt_errors.mappings()],
        "fallback": {
            "total": fallback.total,
            "succeeded": int(fallback.saved or 0),
            "success_rate": int(fallback.saved or 0) / fallback.total if fallback.total else None,
        },
    }


Workload = Literal["chat", "streamed", "tools", "structured", "embeddings"]
# Fewer answers than this say little about a deployment, so its rates are marked.
_ENOUGH = 30


def _workload(kind: Workload) -> ColumnElement[bool]:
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


@router.get("/deployments")
async def deployments(
    access: Viewer,
    db: DbDep,
    w: WindowDep,
    provider: Annotated[str | None, Query(max_length=40)] = None,
    model: Annotated[str | None, Query(max_length=120)] = None,
    workload: Workload | None = None,
    by: Literal["deployment", "model"] = "deployment",
) -> dict[str, Any]:
    """Deployments side by side, from recorded attempts and the charges made for them."""
    a = ProviderAttempt
    team = access.team_id
    ok = a.status == "success"
    keys = [a.provider] if by == "deployment" else [a.provider, a.model]
    writing = a.latency_ms - a.ttft_ms
    # Only answers long enough for the rate to mean something.
    timed = and_(ok, R.stream, a.ttft_ms.is_not(None), writing > 0, a.output_tokens >= 10)
    where = [a.team_id == team, w.of(a.created_at)]
    if provider:
        where.append(a.provider == provider)
    if model:
        where.append(a.model == model)
    if workload:
        where.append(_workload(workload))
    kinds = [func.count().filter(_workload(k)).label(k) for k in get_args(Workload)]
    rows = await db.execute(
        select(
            *keys,
            func.count(a.request_id.distinct()).label("requests"),
            func.count().label("attempts"),
            func.count().filter(ok).label("succeeded"),
            func.count().filter(a.status == "failed").label("failed"),
            func.count().filter(a.error_class == "rate_limited").label("rate_limited"),
            func.count().filter(a.is_fallback).label("fallbacks"),
            func.percentile_cont(0.5).within_group(a.latency_ms).filter(ok).label("p50_ms"),
            func.percentile_cont(0.95).within_group(a.latency_ms).filter(ok).label("p95_ms"),
            func.percentile_cont(0.5).within_group(a.ttft_ms).filter(ok).label("ttft_ms"),
            func.percentile_cont(0.5)
            .within_group(a.output_tokens * 1000.0 / func.nullif(writing, 0))
            .filter(timed)
            .label("tokens_per_second"),
            func.count().filter(timed).label("speed_samples"),
            func.coalesce(func.sum(L.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(L.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(L.cost_micro), 0).label("cost_micro"),
            *kinds,
        )
        .join(R, R.id == a.request_id)
        .outerjoin(L, and_(L.request_id == a.request_id, L.attempt_no == a.attempt_no))
        .where(*where)
        .group_by(*keys)
        .order_by(func.count().desc(), *keys)
        .limit(200)
    )
    opened = {
        slug: count
        for slug, count in await db.execute(
            select(Provider.slug, func.count())
            .join(CircuitBreakerEvent, CircuitBreakerEvent.provider_id == Provider.id)
            .where(
                Provider.team_id == team,
                CircuitBreakerEvent.to_state == "open",
                w.of(CircuitBreakerEvent.created_at),
            )
            .group_by(Provider.slug)
        )
    }
    configured = {
        slug: {"name": name, "enabled_models": on, "unavailable_models": gone}
        for slug, name, on, gone in await db.execute(
            select(
                Provider.slug,
                Provider.name,
                func.count(Model.id).filter(Model.enabled),
                func.count(Model.id).filter(Model.enabled, Model.lifecycle == "unavailable"),
            )
            .outerjoin(Model, Model.provider_id == Provider.id)
            .where(Provider.team_id == team)
            .group_by(Provider.slug, Provider.name)
        )
    }
    seen = await db.execute(
        select(a.provider, a.model)
        .where(a.team_id == team, w.of(a.created_at))
        .distinct()
        .order_by(a.provider, a.model)
        .limit(500)
    )
    out = []
    for r in rows.mappings():
        about = configured.get(r["provider"], {})
        found = {k: v for k, v in r.items() if k not in get_args(Workload)}
        cost = int(r["cost_micro"])
        out.append(
            {
                **found,
                "name": about.get("name", r["provider"]),
                "input_tokens": int(r["input_tokens"]),
                "output_tokens": int(r["output_tokens"]),
                "cost_micro": cost,
                "average_cost_micro": round(cost / r["succeeded"]) if r["succeeded"] else None,
                "success_rate": r["succeeded"] / total
                if (total := r["succeeded"] + r["failed"])
                else None,
                "enough": r["succeeded"] >= _ENOUGH,
                "workloads": {k: r[k] for k in get_args(Workload) if r[k]},
                "circuit_opened": opened.get(r["provider"], 0),
                "enabled_models": about.get("enabled_models"),
                "unavailable_models": about.get("unavailable_models"),
            }
        )
    return {
        "enough": _ENOUGH,
        "rows": out,
        "seen": [{"provider": p, "model": m} for p, m in seen],
    }


@router.get("/live")
async def live(access: Viewer, container: ContainerDep) -> dict[str, Any]:
    """Current candidates and signals, for the provider status panel."""
    config = await container.configs.get(access.team_id, access.config_version)
    models = [m for m in config.models if m.provider.enabled and m.provider.configured]
    signals = await container.signals.snapshot(models)
    seen: dict[str, dict[str, Any]] = {}
    for m in models:
        s = signals[m.ref]
        entry = seen.setdefault(
            m.provider.slug,
            {
                "slug": m.provider.slug, "name": m.provider.name, "health": s.health,
                "breaker": s.breaker, "availability": s.availability, "latency_ms": None,
            },
        )  # fmt: skip
        if s.latency_ms is not None:
            known = entry["latency_ms"]
            entry["latency_ms"] = s.latency_ms if known is None else min(known, s.latency_ms)
    gateway = None  # the Python engine serves inference itself, so there is nothing else to ask
    if container.inference:
        gateway = "healthy" if await container.inference.ready() else "unavailable"
    return {"providers": list(seen.values()), "gateway": gateway}


@teams_router.get("/teams")
async def by_team(user: UserDep, db: DbDep, w: WindowDep) -> list[dict[str, Any]]:
    """Spending per team, limited to teams the caller administers."""
    rows = await db.execute(
        select(
            Team.id,
            Team.name,
            func.coalesce(func.sum(L.cost_micro), 0).label("cost"),
            func.coalesce(func.sum(L.input_tokens + L.output_tokens), 0).label("tokens"),
        )
        .join(TeamMember, TeamMember.team_id == Team.id)
        .outerjoin(L, and_(L.team_id == Team.id, w.of(L.created_at)))
        .where(
            TeamMember.user_id == user.id,
            TeamMember.role.in_((Role.OWNER, Role.ADMIN)),
            Team.kind == "standard",
        )
        .group_by(Team.id, Team.name)
        .order_by(func.coalesce(func.sum(L.cost_micro), 0).desc(), Team.name)
    )
    return [
        {"id": r.id, "name": r.name, "cost_micro": int(r.cost), "tokens": int(r.tokens)}
        for r in rows
    ]
