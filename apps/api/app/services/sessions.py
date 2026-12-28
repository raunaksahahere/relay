"""Requests grouped by what callers said about them, and usage imported from elsewhere.

Spending comes from the ledger only. A label groups requests of the team that is asking and
reaches no other: every query starts from the team.
"""

from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.paging import decode_cursor, encode_cursor
from app.core.errors import bad_request, not_found
from app.models import (
    ApiKey,
    GatewayRequest,
    ImportedUsage,
    ProviderAttempt,
    UsageImport,
    UsageLedger,
)

Dimension = Literal["session_id", "project", "end_user"]
RANGES = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
Range = Literal["1h", "24h", "7d", "30d"]
TIMELINE = 100

_r, _l = GatewayRequest, UsageLedger
_FAILED = _r.status.not_in(("success", "cancelled"))


def _micro(value: Any) -> int:
    return int(value or 0)


async def groups(
    db: AsyncSession,
    team_id: UUID,
    dimension: Dimension,
    since: datetime,
    *,
    project: str | None = None,
    end_user: str | None = None,
    before: datetime | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """The latest active values of one label, with what each used and spent."""
    label = getattr(_r, dimension)
    mine = [_r.team_id == team_id, _r.created_at >= since, _r.status != "in_progress",
            label.is_not(None)]  # fmt: skip
    if project is not None:
        mine.append(_r.project == project)
    if end_user is not None:
        mine.append(_r.end_user == end_user)
    last = func.max(_r.created_at)
    counted = (
        select(
            label.label("name"),
            func.min(_r.created_at).label("first_at"),
            last.label("last_at"),
            func.count().label("requests"),
            func.count().filter(_FAILED).label("failed"),
            func.count().filter(_r.fallback_count > 0).label("with_fallback"),
            func.count(func.distinct(_r.provider + "/" + _r.model)).label("models"),
            func.min(_r.project).label("project"),
            func.count(func.distinct(_r.session_id)).label("sessions"),
        )
        .where(*mine)
        .group_by(label)
        .order_by(last.desc(), label)
        .limit(limit)
    )
    if before is not None:
        counted = counted.having(last < before)
    rows = [dict(r) for r in (await db.execute(counted)).mappings()]
    spent = await db.execute(
        select(
            label.label("name"),
            func.sum(_l.cost_micro).label("cost"),
            func.sum(_l.input_tokens).label("input"),
            func.sum(_l.output_tokens).label("output"),
        )
        .join(_l, (_l.request_id == _r.id) & (_l.team_id == _r.team_id))
        .where(*mine, label.in_([r["name"] for r in rows]))
        .group_by(label)
    )
    by_name = {s.name: s for s in spent}
    for row in rows:
        s = by_name.get(row["name"])
        row["cost_micro"] = _micro(s.cost) if s else 0
        row["input_tokens"] = _micro(s.input) if s else 0
        row["output_tokens"] = _micro(s.output) if s else 0
    return rows


async def session_detail(
    db: AsyncSession, team_id: UUID, session_id: str, cursor: str | None = None
) -> dict[str, Any]:
    """One session in the order it happened: who answered, what changed, and what it cost."""
    mine = (_r.team_id == team_id, _r.session_id == session_id, _r.status != "in_progress")
    total = (
        await db.execute(
            select(
                func.count().label("requests"),
                func.count().filter(_FAILED).label("failed"),
                func.count().filter(_r.fallback_count > 0).label("with_fallback"),
                func.min(_r.created_at).label("first_at"),
                func.max(_r.created_at).label("last_at"),
                func.array_agg(func.distinct(_r.project)).label("projects"),
                func.array_agg(func.distinct(_r.end_user)).label("end_users"),
            ).where(*mine)
        )
    ).one()
    if not total.requests:
        raise not_found("Session")
    spent = (
        await db.execute(
            select(
                _l.provider,
                _l.model,
                func.sum(_l.cost_micro).label("cost"),
                func.sum(_l.cost_micro).filter(_l.cost_status != "metered").label("unconfirmed"),
                func.sum(_l.input_tokens).label("input"),
                func.sum(_l.output_tokens).label("output"),
                func.sum(_l.cached_input_tokens).label("cached"),
            )
            .join(_r, (_l.request_id == _r.id) & (_l.team_id == _r.team_id))
            .where(*mine)
            .group_by(_l.provider, _l.model)
            .order_by(func.sum(_l.cost_micro).desc(), _l.provider, _l.model)
        )
    ).all()
    page = (
        select(_r, ApiKey.name)
        .outerjoin(ApiKey, ApiKey.id == _r.api_key_id)
        .where(*mine)
        .order_by(_r.created_at, _r.id)
        .limit(TIMELINE + 1)
    )
    previous = None
    if cursor:
        at, row_id = decode_cursor(cursor)
        try:
            start = datetime.fromisoformat(at)
        except (ValueError, TypeError):
            raise bad_request("Invalid cursor", param="cursor") from None
        page = page.where(or_(_r.created_at > start, (_r.created_at == start) & (_r.id > row_id)))
        before = or_(_r.created_at < start, (_r.created_at == start) & (_r.id <= row_id))
        served = select(_r.provider, _r.model).where(*mine, before, _r.provider.is_not(None))
        found = await db.execute(served.order_by(_r.created_at.desc(), _r.id.desc()).limit(1))
        previous = next((f"{p}/{m}" for p, m in found), None)
    rows = (await db.execute(page)).all()
    more, rows = len(rows) > TIMELINE, rows[:TIMELINE]
    ids = [r.id for r, _ in rows]
    costs = {
        request: _micro(cost)
        for request, cost in await db.execute(
            select(_l.request_id, func.sum(_l.cost_micro))
            .where(_l.team_id == team_id, _l.request_id.in_(ids))
            .group_by(_l.request_id)
        )
    }
    attempts: dict[UUID, list[dict[str, Any]]] = {}
    for a in await db.scalars(
        select(ProviderAttempt)
        .where(ProviderAttempt.team_id == team_id, ProviderAttempt.request_id.in_(ids))
        .order_by(ProviderAttempt.request_id, ProviderAttempt.attempt_no)
    ):
        attempts.setdefault(a.request_id, []).append(
            {
                "provider": a.provider, "model": a.model, "status": a.status,
                "error_class": a.error_class, "latency_ms": a.latency_ms,
                "is_fallback": a.is_fallback,
            }
        )  # fmt: skip
    items = []
    for r, key_name in rows:
        served_by = f"{r.provider}/{r.model}" if r.provider else None
        changed = previous if served_by and previous and served_by != previous else None
        previous = served_by or previous
        items.append(
            {
                "id": r.id, "created_at": r.created_at, "status": r.status,
                "error_code": r.error_code, "api_key_name": key_name, "source": r.source,
                "requested_model": r.requested_model, "served_by": served_by,
                "changed_from": changed, "attempts": attempts.get(r.id, []),
                "latency_ms": r.latency_ms, "ttft_ms": r.ttft_ms, "stream": r.stream,
                "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
                "tools_offered": r.params.get("tool_count", 0),
                "tools_called": r.params.get("tool_calls", 0),
                "cost_micro": costs.get(r.id, 0), "cost_status": r.cost_status,
                "cache_status": r.cache_status, "simulated": r.simulated,
            }
        )  # fmt: skip
    return {
        "session_id": session_id,
        "first_at": total.first_at,
        "last_at": total.last_at,
        "requests": total.requests,
        "failed": total.failed,
        "with_fallback": total.with_fallback,
        "projects": [p for p in total.projects if p],
        "end_users": [u for u in total.end_users if u],
        "cost_micro": sum(_micro(s.cost) for s in spent),
        "unconfirmed_micro": sum(_micro(s.unconfirmed) for s in spent),
        "input_tokens": sum(_micro(s.input) for s in spent),
        "output_tokens": sum(_micro(s.output) for s in spent),
        "cached_input_tokens": sum(_micro(s.cached) for s in spent),
        "models": [
            {"provider": s.provider, "model": s.model, "cost_micro": _micro(s.cost),
             "input_tokens": _micro(s.input), "output_tokens": _micro(s.output)}
            for s in spent
        ],
        "items": items,
        "next_cursor": encode_cursor(rows[-1][0].created_at.isoformat(), ids[-1]) if more else None,
    }  # fmt: skip


async def imported(db: AsyncSession, team_id: UUID, since: datetime) -> dict[str, Any]:
    """Usage from elsewhere. Kept apart from everything that Relay itself measured."""
    u = ImportedUsage
    rows = await db.execute(
        select(
            u.source,
            u.provider,
            u.model,
            func.count().label("records"),
            func.sum(u.input_tokens).label("input"),
            func.sum(u.output_tokens).label("output"),
            func.sum(u.cost_micro).label("cost"),
            func.count().filter(u.cost_micro.is_(None)).label("without_cost"),
        )
        .where(u.team_id == team_id, u.occurred_at >= since)
        .group_by(u.source, u.provider, u.model)
        .order_by(func.sum(u.cost_micro).desc().nulls_last(), u.source, u.provider, u.model)
        .limit(200)
    )
    files = await db.scalars(
        select(UsageImport)
        .where(UsageImport.team_id == team_id)
        .order_by(UsageImport.created_at.desc())
        .limit(100)
    )
    models = [
        {
            "source": r.source, "provider": r.provider, "model": r.model, "records": r.records,
            "input_tokens": _micro(r.input), "output_tokens": _micro(r.output),
            "cost_micro": _micro(r.cost), "records_without_cost": r.without_cost,
        }
        for r in rows
    ]  # fmt: skip
    return {
        "cost_micro": sum(m["cost_micro"] for m in models),
        "records": sum(m["records"] for m in models),
        "models": models,
        "files": [
            {
                "id": f.id, "source": f.source, "file_name": f.file_name,
                "file_sha256": f.file_sha256, "records": f.records, "duplicates": f.duplicates,
                "created_at": f.created_at,
            }
            for f in files
        ],
    }  # fmt: skip
