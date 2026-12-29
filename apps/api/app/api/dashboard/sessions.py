"""Sessions, spending by project and end user, and imported usage."""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from sqlalchemy import delete

from app.api.deps import Configurer, ContainerDep, DbDep, Viewer
from app.core.errors import not_found
from app.models import UsageImport
from app.services.audit import audit
from app.services.sessions import RANGES, Range, groups, imported, session_detail

router = APIRouter(prefix="/api/teams/{team_id}", tags=["sessions"])

Label = Annotated[str, Query(max_length=80)]


@router.get("/sessions")
async def list_sessions(
    access: Viewer,
    db: DbDep,
    range_: Annotated[Range, Query(alias="range")] = "7d",
    project: Label | None = None,
    end_user: Label | None = None,
    before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - RANGES[range_]
    return await groups(
        db, access.team_id, "session_id", since,
        project=project, end_user=end_user, before=before, limit=limit,
    )  # fmt: skip


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str, access: Viewer, db: DbDep, cursor: str | None = None
) -> dict[str, Any]:
    return await session_detail(db, access.team_id, session_id, cursor)


@router.get("/spend/{dimension}")
async def spend(
    dimension: Literal["projects", "end-users"],
    access: Viewer,
    db: DbDep,
    range_: Annotated[Range, Query(alias="range")] = "30d",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - RANGES[range_]
    name: Literal["project", "end_user"] = "project" if dimension == "projects" else "end_user"
    return await groups(db, access.team_id, name, since, limit=limit)


@router.get("/end-user-id")
async def end_user_id(
    access: Viewer, container: ContainerDep, value: Annotated[str, Query(max_length=256)]
) -> dict[str, str]:
    """What an identifier of the team's own is called here, to find its requests."""
    return {"end_user": container.secrets.end_user(access.team_id, value.strip())}


@router.get("/imported-usage")
async def imported_usage(
    access: Viewer, db: DbDep, range_: Annotated[Range, Query(alias="range")] = "30d"
) -> dict[str, Any]:
    return await imported(db, access.team_id, datetime.now(UTC) - RANGES[range_])


@router.delete("/imported-usage/{import_id}", status_code=204)
async def delete_import(import_id: UUID, access: Configurer, db: DbDep) -> None:
    gone = await db.scalar(
        delete(UsageImport)
        .where(UsageImport.id == import_id, UsageImport.team_id == access.team_id)
        .returning(UsageImport.file_name)
    )
    if gone is None:
        raise not_found("Import")
    await audit(
        db, access.team_id, access.user, "usage_import.deleted", "usage_import", import_id,
        access.ip, file_name=gone,
    )  # fmt: skip
