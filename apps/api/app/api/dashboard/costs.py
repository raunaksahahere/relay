"""Cost intelligence: totals, what they consist of, why they changed and where they are going."""

import csv
import io
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.dashboard.analytics import Window, WindowDep
from app.api.dashboard.requests import _cell
from app.api.deps import ContainerDep, DbDep, Report, Viewer
from app.core.errors import bad_request
from app.core.money import micro_to_usd
from app.services import costs
from app.services.costs import Dimension, Part, Scope, Workload

router = APIRouter(prefix="/api/teams/{team_id}/costs", tags=["costs"], dependencies=[Report])

EXPORT_LIMIT = 50_000
Text = Annotated[str, Field(max_length=200)] | None


class Filters(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: Text = None
    model: Text = None
    api_key: Text = None
    project: Text = None
    end_user: Text = None
    status: Text = None
    endpoint: Text = None
    workload: Workload | None = None
    session: Text = None
    prompt: Text = None
    source: Text = None
    # Charges for which this was not given.
    without: Dimension | None = None
    # Charges whose request is no longer in the log.
    gone: bool = False
    part: Part | None = None


FilterDep = Annotated[Filters, Depends()]


def scope_of(team_id: Any, w: Window, f: Filters) -> Scope:
    given = f.model_dump(exclude={"without", "gone", "part"}, exclude_none=True)
    if any("\x00" in value for value in given.values()):
        raise bad_request("A filter contains a character that no value has")
    where: list[tuple[Dimension, str | None]] = [*given.items()]  # type: ignore[list-item]
    if f.without:
        where.append((f.without, None))
    return Scope(team_id, w.start, w.end, tuple(where), f.gone, f.part)


def _window(w: Window) -> dict[str, Any]:
    before = w.previous()
    return {"start": w.start, "end": w.end, "previous_start": before.start, "timezone": "UTC"}


@router.get("")
async def summary(access: Viewer, db: DbDep, w: WindowDep, f: FilterDep) -> dict[str, Any]:
    scope = scope_of(access.team_id, w, f)
    return {
        "window": _window(w),
        "current": await costs.totals(db, scope),
        "previous": await costs.totals(db, scope.before()),
        # Neither belongs to the period's charges: one is not spent yet, the other not by Relay.
        "held_micro": await costs.held(db, access.team_id),
        "imported": await costs.imported(db, scope),
    }


@router.get("/breakdown")
async def breakdown(
    access: Viewer,
    db: DbDep,
    w: WindowDep,
    f: FilterDep,
    by: Dimension = "model",
    limit: Annotated[int, Query(ge=1, le=200)] = 25,
) -> dict[str, Any]:
    return await costs.breakdown(db, scope_of(access.team_id, w, f), by, limit)


@router.get("/change")
async def change(access: Viewer, db: DbDep, w: WindowDep, f: FilterDep) -> dict[str, Any]:
    return {"window": _window(w), **await costs.change(db, scope_of(access.team_id, w, f))}


@router.get("/entries")
async def entries(
    access: Viewer,
    db: DbDep,
    w: WindowDep,
    f: FilterDep,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """The charges a number consists of, newest first."""
    return await costs.entries(db, scope_of(access.team_id, w, f), cursor, limit)


@router.get("/forecast")
async def forecast(access: Viewer, db: DbDep) -> dict[str, Any]:
    return await costs.outlook(db, access.team_id, datetime.now(UTC))


@router.get("/recommendations")
async def recommendations(
    access: Viewer, container: ContainerDep, db: DbDep, w: WindowDep, f: FilterDep
) -> dict[str, Any]:
    config = await container.configs.get(access.team_id, access.config_version)
    return await costs.recommendations(db, scope_of(access.team_id, w, f), config)


_COLUMNS = (
    "created_at", "request_id", "attempt_no", "provider", "model", "api_key_name", "project",
    "end_user", "requested_model", "request_status", "attempt_status", "error_class",
    "input_tokens", "cached_input_tokens", "output_tokens", "cost_usd", "cost_status",
    "price_version",
)  # fmt: skip


@router.get("/entries.csv")
async def export(
    access: Viewer, container: ContainerDep, w: WindowDep, f: FilterDep
) -> StreamingResponse:
    query, read = costs.export(scope_of(access.team_id, w, f), EXPORT_LIMIT)

    async def rows() -> AsyncGenerator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_COLUMNS)
        async with container.db.sessions() as db:
            async for row in await db.stream(query, execution_options={"yield_per": 500}):
                item = read(row)
                item["cost_usd"] = micro_to_usd(item["cost_micro"])
                writer.writerow([_cell(item[c]) for c in _COLUMNS])
                if buffer.tell() > 32_768:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
        yield buffer.getvalue()

    name = f"relay-costs-{datetime.now(UTC):%Y%m%d-%H%M%S}.csv"
    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
