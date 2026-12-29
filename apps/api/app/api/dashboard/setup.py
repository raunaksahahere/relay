"""How far a team has come towards its first request. Computed, so it can be left and resumed."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from sqlalchemy import func, or_, select

from app.api.deps import ContainerDep, DbDep, Viewer
from app.models import ApiKey, GatewayRequest

router = APIRouter(prefix="/api/teams/{team_id}/setup", tags=["setup"])


def _kind(simulated: bool, local: bool) -> str:
    return "simulated" if simulated else "local" if local else "hosted"


@router.get("")
async def setup(access: Viewer, container: ContainerDep, db: DbDep) -> dict[str, Any]:
    config = await container.configs.get(access.team_id, access.config_version)
    sources: dict[str, dict[str, Any]] = {
        name: {"providers": [], "models": []} for name in ("simulated", "local", "hosted")
    }
    for m in sorted(config.models, key=lambda m: m.ref):
        p = m.provider
        source = sources[_kind(p.kind == "mock", p.is_local)]
        ready = p.enabled and p.configured
        if not any(known["slug"] == p.slug for known in source["providers"]):
            source["providers"].append({"slug": p.slug, "name": p.name, "ready": ready})
        if ready and m.enabled and m.kind == "chat":
            source["models"].append(m.ref)
    now = datetime.now(UTC)
    keys = await db.scalar(
        select(func.count()).where(
            ApiKey.team_id == access.team_id,
            or_(ApiKey.revoked_at.is_(None), ApiKey.revoked_at > now),
            or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
        )
    )
    r = GatewayRequest

    async def latest(*where: Any) -> dict[str, Any] | None:
        # From an application with a key: not the playground, the lab or generated history.
        row = (
            await db.execute(
                select(r.id, r.created_at, r.requested_model, r.provider, r.model, r.simulated,
                       r.status, r.error_code, r.error_message)
                .where(r.team_id == access.team_id, r.source == "api", *where)
                .order_by(r.created_at.desc(), r.id.desc())
                .limit(1)
            )
        ).one_or_none()  # fmt: skip
        return dict(row._mapping) if row else None

    done = await latest(r.status == "success")
    newest = await latest(r.status != "in_progress")
    return {
        "sources": sources,
        "active_keys": keys or 0,
        "completed_request": done,
        # Only while it is the last word: a success after it settles the matter.
        "failed_request": newest if newest and newest["status"] != "success" else None,
    }
