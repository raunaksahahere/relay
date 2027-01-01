"""Request explorer: search, keyset pagination, detail and CSV export."""

import csv
import io
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import String, cast, func, or_, select, tuple_
from sqlalchemy.orm import defer

from app.api.dashboard.paging import decode_cursor, encode_cursor
from app.api.deps import ContainerDep, DbDep, Viewer
from app.core.errors import bad_request, not_found
from app.core.money import micro_to_usd
from app.models import ApiKey, GatewayRequest, Prompt, ProviderAttempt, UsageLedger
from app.security.permissions import Permission

router = APIRouter(prefix="/api/teams/{team_id}/requests", tags=["requests"])

EXPORT_LIMIT = 50_000


class Filters(BaseModel):
    start: datetime | None = None
    end: datetime | None = None
    status: Annotated[str, Field(max_length=20)] | None = None
    provider: Annotated[str, Field(max_length=40)] | None = None
    model: Annotated[str, Field(max_length=120)] | None = None
    api_key_id: UUID | None = None
    source: Annotated[str, Field(max_length=16)] | None = None
    cache: Annotated[str, Field(max_length=8)] | None = None
    fallback: bool | None = None
    session_id: Annotated[str, Field(max_length=80)] | None = None
    project: Annotated[str, Field(max_length=60)] | None = None
    end_user: Annotated[str, Field(max_length=40)] | None = None
    prompt_id: UUID | None = None
    prompt_version: int | None = None
    search: Annotated[str, Field(max_length=100)] = ""


FilterDep = Annotated[Filters, Depends()]


def _apply(query: Any, team_id: UUID, f: Filters) -> Any:
    r = GatewayRequest
    # In-flight rows are bookkeeping, not results.
    query = query.where(r.team_id == team_id, r.status != "in_progress")
    if f.start:
        query = query.where(r.created_at >= f.start)
    if f.end:
        query = query.where(r.created_at < f.end)
    for column, value in (
        (r.status, f.status),
        (r.provider, f.provider),
        (r.model, f.model),
        (r.api_key_id, f.api_key_id),
        (r.source, f.source),
        (r.cache_status, f.cache),
        (r.session_id, f.session_id),
        (r.project, f.project),
        (r.end_user, f.end_user),
        (r.prompt_id, f.prompt_id),
        (r.prompt_version, f.prompt_version),
    ):
        if value is not None:
            query = query.where(column == value)
    if f.fallback is not None:
        query = query.where((r.fallback_count > 0) == f.fallback)
    if term := f.search.strip():
        query = query.where(
            or_(
                cast(r.id, String).istartswith(term, autoescape=True),
                r.requested_model.icontains(term, autoescape=True),
                r.model.icontains(term, autoescape=True),
                r.error_code.icontains(term, autoescape=True),
                r.trace_id == term,
            )
        )
    return query


# Kilobytes per row that lists and exports never return, and the stored prompts among them.
_UNLISTED = [
    defer(column, raiseload=True)
    for column in (
        GatewayRequest.routing,
        GatewayRequest.timeline,
        GatewayRequest.params,
        GatewayRequest.content,
    )
]


def _row(r: GatewayRequest, key_name: str | None) -> dict[str, Any]:
    return {
        "id": r.id,
        "created_at": r.created_at,
        "source": r.source,
        "simulated": r.simulated,
        "api_key_name": key_name,
        "requested_model": r.requested_model,
        "provider": r.provider,
        "model": r.model,
        "status": r.status,
        "http_status": r.http_status,
        "error_code": r.error_code,
        "stream": r.stream,
        "latency_ms": r.latency_ms,
        "ttft_ms": r.ttft_ms,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "cost_micro": r.cost_micro,
        "cost_status": r.cost_status,
        "attempt_count": r.attempt_count,
        "fallback_count": r.fallback_count,
        "cache_status": r.cache_status,
        "session_id": r.session_id,
        "project": r.project,
        "end_user": r.end_user,
        "prompt_id": r.prompt_id,
        "prompt_version": r.prompt_version,
    }


@router.get("")
async def list_requests(
    access: Viewer,
    db: DbDep,
    filters: FilterDep,
    sort: Literal["created_at", "latency_ms", "cost_micro"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    r = GatewayRequest
    column: Any = {
        "created_at": r.created_at,
        "latency_ms": func.coalesce(r.latency_ms, 0),
        "cost_micro": r.cost_micro,
    }[sort]
    query = _apply(
        select(r, ApiKey.name).outerjoin(ApiKey, ApiKey.id == r.api_key_id), access.team_id, filters
    )
    query = query.options(*_UNLISTED)
    if cursor:
        value, row_id = decode_cursor(cursor)
        try:
            bound: Any = datetime.fromisoformat(value) if sort == "created_at" else float(value)
            if sort == "cost_micro":
                bound = int(bound)
        except (ValueError, TypeError):
            raise bad_request("Invalid cursor", param="cursor") from None
        position = tuple_(column, r.id)
        query = query.where(
            position < (bound, row_id) if order == "desc" else position > (bound, row_id)
        )
    direction = (column.desc(), r.id.desc()) if order == "desc" else (column.asc(), r.id.asc())
    rows = (await db.execute(query.order_by(*direction).limit(limit + 1))).all()
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        last: GatewayRequest = page[-1][0]
        value = {
            "created_at": last.created_at.isoformat(),
            "latency_ms": last.latency_ms or 0,
            "cost_micro": last.cost_micro,
        }[sort]
        next_cursor = encode_cursor(value, last.id)
    return {"items": [_row(*row) for row in page], "next_cursor": next_cursor}


@router.get("/facets")
async def facets(access: Viewer, db: DbDep) -> dict[str, list[str]]:
    """Values that actually occur, for the filter menus."""
    since = datetime.now(UTC) - timedelta(days=30)

    async def distinct(column: Any) -> list[str]:
        rows = await db.scalars(
            select(column)
            .where(
                GatewayRequest.team_id == access.team_id,
                GatewayRequest.created_at >= since,
                column.is_not(None),
            )
            .distinct()
            .order_by(column)
            .limit(100)
        )
        return list(rows)

    return {
        "providers": await distinct(GatewayRequest.provider),
        "models": await distinct(GatewayRequest.model),
    }


_COLUMNS = (
    "id", "created_at", "source", "simulated", "api_key_name", "requested_model", "provider",
    "model", "status", "http_status", "error_code", "latency_ms", "input_tokens", "output_tokens",
    "cost_usd", "cost_status", "attempt_count", "fallback_count", "cache_status",
)  # fmt: skip


def _cell(value: Any) -> str:
    text = "" if value is None else str(value)
    # Spreadsheets run cells that start like a formula, and model names are caller input.
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/export.csv")
async def export(access: Viewer, container: ContainerDep, filters: FilterDep) -> StreamingResponse:
    async def rows() -> AsyncGenerator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_COLUMNS)
        query = _apply(
            select(GatewayRequest, ApiKey.name).outerjoin(
                ApiKey, ApiKey.id == GatewayRequest.api_key_id
            ),
            access.team_id,
            filters,
        )
        query = query.order_by(GatewayRequest.created_at.desc(), GatewayRequest.id.desc()).options(
            *_UNLISTED
        )
        async with container.db.sessions() as db:
            result = await db.stream(
                query.limit(EXPORT_LIMIT), execution_options={"yield_per": 500}
            )
            async for request, key_name in result:
                data = _row(request, key_name)
                data["cost_usd"] = micro_to_usd(request.cost_micro)
                writer.writerow([_cell(data[c]) for c in _COLUMNS])
                if buffer.tell() > 32_768:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
        yield buffer.getvalue()

    name = f"relay-requests-{datetime.now(UTC):%Y%m%d-%H%M%S}.csv"
    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


async def request_detail(
    db: DbDep, team_id: UUID, request_id: UUID, *, show_content: bool
) -> dict[str, Any]:
    row = (
        await db.execute(
            select(GatewayRequest, ApiKey.name, Prompt.name)
            .outerjoin(ApiKey, ApiKey.id == GatewayRequest.api_key_id)
            .outerjoin(Prompt, Prompt.id == GatewayRequest.prompt_id)
            .where(GatewayRequest.id == request_id, GatewayRequest.team_id == team_id)
        )
    ).one_or_none()
    if row is None:
        raise not_found("Request")
    r, key_name, prompt_name = row
    attempts = await db.scalars(
        select(ProviderAttempt)
        .where(ProviderAttempt.request_id == request_id)
        .order_by(ProviderAttempt.attempt_no)
    )
    ledger = await db.scalars(
        select(UsageLedger)
        .where(UsageLedger.request_id == request_id, UsageLedger.team_id == team_id)
        .order_by(UsageLedger.attempt_no)
    )
    return {
        **_row(r, key_name),
        "prompt": None
        if r.prompt_id is None
        else {
            "id": r.prompt_id,
            "name": prompt_name or "deleted",
            "version": r.prompt_version,
            "label": r.prompt_label,
        },
        "error_message": r.error_message,
        "strategy": r.strategy,
        "saved_micro": r.saved_micro,
        "semantic_cache": r.semantic_status and {
            "result": r.semantic_status,
            "reason": r.semantic_reason,
            "similarity": r.semantic_similarity,
            "saved_micro": r.semantic_saved_micro,
            "same_words": r.semantic_agreed,
        },
        "overhead_ms": r.overhead_ms,
        "finish_reason": r.finish_reason,
        "routing": r.routing,
        "timeline": r.timeline,
        "params": r.params,
        "trace_id": r.trace_id,
        "completed_at": r.completed_at,
        "guardrails": r.guardrails or [],
        "content_logged": r.content is not None,
        "content": r.content if show_content else None,
        "attempts": [
            {
                c: getattr(a, c)
                for c in (
                    "attempt_no", "provider", "model", "status", "error_class", "error_message",
                    "http_status", "is_fallback", "is_probe", "started_ms", "latency_ms",
                    "ttft_ms", "backoff_ms", "input_tokens", "output_tokens", "cost_micro",
                    "cost_status", "cached_input_tokens", "upstream_provider",
                )
            }
            for a in attempts
        ],
        "ledger": [
            {
                "attempt_no": e.attempt_no,
                "provider": e.provider,
                "model": e.model,
                "estimated_micro": e.estimated_micro,
                "cost_micro": e.cost_micro,
                "cost_status": e.cost_status,
                "price_version": e.price_version,
                "input_tokens": e.input_tokens,
                "output_tokens": e.output_tokens,
                "cached_input_tokens": e.cached_input_tokens,
                "reported_micro": e.reported_micro,
            }
            for e in ledger
        ],
    }  # fmt: skip


@router.get("/{request_id}")
async def get_request(request_id: UUID, access: Viewer, db: DbDep) -> dict[str, Any]:
    return await request_detail(
        db, access.team_id, request_id, show_content=access.can(Permission.VIEW_CONTENT)
    )
