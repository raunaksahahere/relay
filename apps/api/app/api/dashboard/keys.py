"""Gateway API keys. The full secret appears once, in the response that creates it."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import func, or_, select, update

from app.api.dashboard.auth import Name
from app.api.dashboard.quotas import Project
from app.api.deps import ContainerDep, DbDep, KeyManager, TeamAccess, Viewer
from app.core.container import Container
from app.core.errors import bad_request, conflict, not_found
from app.models import ApiKey, Budget, GatewayRequest, RateLimitPolicy, UsageLedger
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/keys", tags=["api keys"])

# read: the team's configuration and usage, without content, for the CLI and MCP. Never implied.
# tools: call the tools granted to the team.
# keys: make short-lived keys that can do no more than this one.
Scope = Literal[
    "chat", "embeddings", "models", "read", "import", "prompts", "keys", "tools", "simulate"
]


class KeyCreate(Strict):
    name: Name
    scopes: Annotated[list[Scope], Field(min_length=1)] = ["chat", "embeddings", "models"]
    allowed_models: Annotated[list[str], Field(max_length=50)] = []
    expires_in_days: Annotated[int, Field(ge=1, le=3650)] | None = None
    # Whatever the key is used for counts for these, whatever a request says.
    project: Project | None = None
    end_user: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class KeyRotate(Strict):
    # The old key keeps working this long, so clients can switch without downtime.
    grace_minutes: Annotated[int, Field(ge=0, le=10_080)] = 0


def issue(
    container: Container, team_id: UUID, user_id: UUID | None, **fields: Any
) -> tuple[ApiKey, str]:
    full, prefix, digest = container.secrets.new_api_key()
    key = ApiKey(
        id=uuid4(),
        team_id=team_id,
        prefix=prefix,
        last_four=full[-4:],
        secret_hash=digest,
        created_by=user_id,
        **fields,
    )
    return key, full


async def check_models(container: Container, access: TeamAccess, names: list[str]) -> None:
    if not names:
        return
    config = await container.configs.get(access.team_id, access.config_version)
    known = set(config.policies) | {m.ref for m in config.models}
    if unknown := sorted(set(names) - known):
        raise bad_request(f"Unknown models: {', '.join(unknown)}", param="allowed_models")


@router.get("")
async def list_keys(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - timedelta(days=30)
    requests = (
        select(GatewayRequest.api_key_id, func.count().label("n"))
        .where(GatewayRequest.team_id == access.team_id, GatewayRequest.created_at >= since)
        .group_by(GatewayRequest.api_key_id)
        .subquery()
    )
    costs = (
        select(
            UsageLedger.api_key_id,
            func.sum(UsageLedger.cost_micro).label("cost"),
            func.sum(UsageLedger.input_tokens + UsageLedger.output_tokens).label("tokens"),
        )
        .where(UsageLedger.team_id == access.team_id, UsageLedger.created_at >= since)
        .group_by(UsageLedger.api_key_id)
        .subquery()
    )
    rows = await db.execute(
        select(ApiKey, requests.c.n, costs.c.cost, costs.c.tokens)
        .outerjoin(requests, requests.c.api_key_id == ApiKey.id)
        .outerjoin(costs, costs.c.api_key_id == ApiKey.id)
        .where(ApiKey.team_id == access.team_id)
        .order_by(ApiKey.created_at.desc())
    )
    now = datetime.now(UTC)
    out = []
    for key, count, cost, tokens in rows:
        if key.revoked_at and key.revoked_at <= now:
            status = "revoked"
        elif key.expires_at and key.expires_at <= now:
            status = "expired"
        else:
            status = "retiring" if key.revoked_at else "active"
        out.append(
            {
                "id": key.id,
                "name": key.name,
                "masked": f"relay_sk_{key.prefix}_…{key.last_four}",
                "status": status,
                "scopes": key.scopes,
                "allowed_models": key.allowed_models,
                "project": key.project,
                "end_user": key.end_user,
                "parent_id": key.parent_id,
                "created_at": key.created_at,
                "last_used_at": key.last_used_at,
                "expires_at": key.expires_at,
                "revoked_at": key.revoked_at,
                "requests_30d": count or 0,
                "cost_micro_30d": int(cost or 0),
                "tokens_30d": int(tokens or 0),
            }
        )
    return out


@router.post("", status_code=201)
async def create_key(
    body: KeyCreate, access: KeyManager, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    await check_models(container, access, body.allowed_models)
    expires = (
        datetime.now(UTC) + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    )
    who = body.end_user and container.secrets.end_user(access.team_id, body.end_user.strip())
    key, full = issue(
        container, access.team_id, access.user.id, name=body.name, scopes=sorted(set(body.scopes)),
        allowed_models=body.allowed_models, expires_at=expires, project=body.project,
        end_user=who,
    )  # fmt: skip
    db.add(key)
    await audit(
        db, access.team_id, access.user, "api_key.created", "api_key", key.id, access.ip,
        name=body.name, scopes=body.scopes, project=body.project, end_user=who,
    )  # fmt: skip
    return {"id": key.id, "key": full}


async def _active(db: DbDep, access: TeamAccess, key_id: UUID) -> ApiKey:
    key = await db.scalar(
        select(ApiKey)
        .where(ApiKey.id == key_id, ApiKey.team_id == access.team_id)
        .with_for_update()
    )
    if key is None:
        raise not_found("API key")
    if key.revoked_at and key.revoked_at <= datetime.now(UTC):
        raise conflict("This key is already revoked", "key_revoked")
    return key


@router.post("/{key_id}/rotate", status_code=201)
async def rotate_key(
    key_id: UUID, body: KeyRotate, access: KeyManager, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    old = await _active(db, access, key_id)
    if old.parent_id:
        raise conflict("A key made by another key is not rotated. Make a new one", "key_derived")
    key, full = issue(
        container, access.team_id, access.user.id, name=old.name, scopes=old.scopes,
        allowed_models=old.allowed_models, expires_at=old.expires_at, rotated_from_id=old.id,
        project=old.project, end_user=old.end_user,
    )  # fmt: skip
    old.revoked_at = datetime.now(UTC) + timedelta(minutes=body.grace_minutes)
    db.add(key)
    await db.flush()
    # Budgets and limits belong to the credential's purpose, so they follow the new key.
    for table in (Budget, RateLimitPolicy):
        await db.execute(
            update(table)
            .where(table.api_key_id == old.id, table.team_id == access.team_id)
            .values(api_key_id=key.id)
        )
    # So do the old key and the ones it made, for as long as they still work.
    await db.execute(
        update(ApiKey)
        .where(or_(ApiKey.id == old.id, ApiKey.quota_key_id == old.id))
        .values(quota_key_id=key.id)
    )
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "api_key.rotated", "api_key", old.id, access.ip,
        new_id=str(key.id), grace_minutes=body.grace_minutes,
    )  # fmt: skip
    return {"id": key.id, "key": full}


@router.delete("/{key_id}", status_code=204)
async def revoke_key(key_id: UUID, access: KeyManager, db: DbDep) -> None:
    """Takes effect on the next request: keys are checked in PostgreSQL every time."""
    key = await _active(db, access, key_id)
    key.revoked_at = datetime.now(UTC)
    await bump_config(db, access.team_id)  # so that no cache still answers with what it brought in
    await audit(
        db, access.team_id, access.user, "api_key.revoked", "api_key", key_id, access.ip,
        name=key.name,
    )  # fmt: skip
