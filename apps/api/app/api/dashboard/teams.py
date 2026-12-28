"""Teams, members, invitations, audit log and caching settings."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from pydantic import EmailStr, Field
from sqlalchemy import func, insert, or_, select, tuple_, update

from app.api.dashboard.auth import Name
from app.api.dashboard.paging import decode_cursor, encode_cursor
from app.api.deps import (
    Auditor,
    Configurer,
    ContainerDep,
    DbDep,
    MemberManager,
    TeamManager,
    UserDep,
    Viewer,
)
from app.core.errors import RelayError, bad_request, conflict, not_found
from app.models import AuditLog, GatewayRequest, Invitation, Team, TeamMember, User
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.security.permissions import MATRIX, Permission, Role, can_assign
from app.services.audit import audit
from app.services.provisioning import create_team

router = APIRouter(prefix="/api/teams", tags=["teams"])


class TeamCreate(Strict):
    name: Name


class TeamPatch(Strict):
    name: Name | None = None
    log_retention_days: Annotated[int, Field(ge=1, le=365)] | None = None
    log_content: bool | None = None
    local_only: bool | None = None
    mcp_enabled: bool | None = None


class CachePatch(Strict):
    cache_enabled: bool | None = None
    cache_ttl_seconds: Annotated[int, Field(ge=1, le=604_800)] | None = None


class RolePatch(Strict):
    role: Role


class Invite(Strict):
    email: EmailStr
    role: Role = Role.DEVELOPER


@router.post("", status_code=201)
async def create(
    body: TeamCreate, user: UserDep, container: ContainerDep, db: DbDep
) -> dict[str, UUID]:
    owned = await db.scalar(
        select(func.count()).where(TeamMember.user_id == user.id, TeamMember.role == Role.OWNER)
    )
    if (owned or 0) >= 20:
        raise RelayError(403, "team_limit", "You can own at most 20 teams")
    # Teams made by the demo account are demo data too, so a reset removes them.
    team_id = await create_team(db, container.settings, body.name, user.id, is_demo=user.is_demo)
    await audit(db, team_id, user, "team.created", "team", team_id, name=body.name)
    return {"id": team_id}


@router.get("/{team_id}")
async def get_team(access: Viewer, db: DbDep) -> dict[str, Any]:
    team = await db.get_one(Team, access.team_id)
    return {
        "id": team.id,
        "name": team.name,
        "slug": team.slug,
        "is_demo": team.is_demo,
        "role": access.role,
        "permissions": sorted(MATRIX[access.role]),
        "log_retention_days": team.log_retention_days,
        "log_content": team.log_content,
        "local_only": team.local_only,
        "mcp_enabled": team.mcp_enabled,
        "cache_enabled": team.cache_enabled,
        "cache_ttl_seconds": team.cache_ttl_seconds,
        "created_at": team.created_at,
    }


@router.patch("/{team_id}")
async def patch_team(body: TeamPatch, access: TeamManager, db: DbDep) -> dict[str, bool]:
    changes = body.model_dump(exclude_none=True)
    if changes:
        await db.execute(update(Team).where(Team.id == access.team_id).values(changes))
        await bump_config(db, access.team_id)
        await audit(
            db, access.team_id, access.user, "team.updated", "team", access.team_id, access.ip,
            **changes,
        )  # fmt: skip
    return {"ok": True}


# --- members -----------------------------------------------------------------


@router.get("/{team_id}/members")
async def members(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(User.id, User.name, User.email, TeamMember.role, TeamMember.created_at)
        .join(TeamMember, TeamMember.user_id == User.id)
        .where(TeamMember.team_id == access.team_id)
        .order_by(TeamMember.created_at, User.email)
    )
    return [dict(r) for r in rows.mappings()]


async def _member(db: DbDep, team_id: UUID, user_id: UUID) -> TeamMember:
    # Locking the owner rows serializes changes, so two owners cannot demote each other
    # at the same moment and leave the team with none.
    await db.execute(
        select(TeamMember.user_id)
        .where(TeamMember.team_id == team_id, TeamMember.role == Role.OWNER)
        .order_by(TeamMember.user_id)
        .with_for_update()
    )
    member = await db.get(TeamMember, (team_id, user_id), with_for_update=True)
    if member is None:
        raise not_found("Member")
    return member


async def _keep_an_owner(db: DbDep, team_id: UUID, member: TeamMember) -> None:
    if member.role != Role.OWNER:
        return
    owners = await db.scalar(
        select(func.count()).where(TeamMember.team_id == team_id, TeamMember.role == Role.OWNER)
    )
    if (owners or 0) <= 1:
        raise conflict("A team needs at least one owner", "last_owner")


@router.patch("/{team_id}/members/{user_id}")
async def change_role(
    user_id: UUID, body: RolePatch, access: MemberManager, db: DbDep
) -> dict[str, bool]:
    member = await _member(db, access.team_id, user_id)
    if not can_assign(access.role, Role(member.role), body.role):
        raise RelayError(403, "permission_denied", "Only owners can change owners and admins")
    if body.role != Role.OWNER:
        await _keep_an_owner(db, access.team_id, member)
    old, member.role = member.role, body.role
    await audit(
        db, access.team_id, access.user, "member.role_changed", "user", user_id, access.ip,
        old=old, new=body.role,
    )  # fmt: skip
    return {"ok": True}


@router.delete("/{team_id}/members/{user_id}", status_code=204)
async def remove_member(user_id: UUID, access: Viewer, db: DbDep) -> None:
    """Managers remove others; anyone may leave."""
    member = await _member(db, access.team_id, user_id)
    if user_id != access.user.id and not (
        access.can(Permission.MANAGE_MEMBERS) and can_assign(access.role, Role(member.role), None)
    ):
        raise RelayError(403, "permission_denied", "You may not remove this member")
    await _keep_an_owner(db, access.team_id, member)
    await db.delete(member)
    await audit(db, access.team_id, access.user, "member.removed", "user", user_id, access.ip)


# --- invitations -------------------------------------------------------------


@router.get("/{team_id}/invitations")
async def invitations(access: MemberManager, db: DbDep) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(Invitation)
        .where(
            Invitation.team_id == access.team_id,
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
        )
        .order_by(Invitation.created_at.desc())
    )
    now = datetime.now(UTC)
    return [
        {
            "id": i.id,
            "email": i.email,
            "role": i.role,
            "created_at": i.created_at,
            "expires_at": i.expires_at,
            "expired": i.expires_at <= now,
        }
        for i in rows
    ]


@router.post("/{team_id}/invitations", status_code=201)
async def invite(
    body: Invite, access: MemberManager, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Returns a one-time link to share. Relay does not send email."""
    if not can_assign(access.role, None, body.role):
        raise RelayError(403, "permission_denied", "Only owners can invite owners and admins")
    email = body.email.lower()
    if await db.scalar(
        select(User.id)
        .join(TeamMember, TeamMember.user_id == User.id)
        .where(TeamMember.team_id == access.team_id, User.email == email)
    ):
        raise conflict("This person is already a member", "already_member")
    await db.execute(
        update(Invitation)
        .where(
            Invitation.team_id == access.team_id,
            Invitation.email == email,
            Invitation.accepted_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
    )
    token, invitation_id = secrets.token_urlsafe(32), uuid4()
    await db.execute(
        insert(Invitation).values(
            id=invitation_id,
            team_id=access.team_id,
            email=email,
            role=body.role,
            token_hash=container.secrets.digest("invitation", token),
            invited_by=access.user.id,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )
    await audit(
        db, access.team_id, access.user, "member.invited", "invitation", invitation_id, access.ip,
        email=email, role=body.role,
    )  # fmt: skip
    # In the fragment, so the token never reaches server logs or Referer headers.
    return {"id": invitation_id, "url": f"{container.settings.web_origin}/invite#{token}"}


@router.delete("/{team_id}/invitations/{invitation_id}", status_code=204)
async def revoke_invitation(invitation_id: UUID, access: MemberManager, db: DbDep) -> None:
    done = await db.scalar(
        update(Invitation)
        .where(Invitation.id == invitation_id, Invitation.team_id == access.team_id)
        .values(revoked_at=datetime.now(UTC))
        .returning(Invitation.id)
    )
    if done is None:
        raise not_found("Invitation")
    await audit(
        db, access.team_id, access.user, "member.invitation_revoked", "invitation", invitation_id,
        access.ip,
    )  # fmt: skip


# --- audit log ---------------------------------------------------------------


@router.get("/{team_id}/audit")
async def audit_log(
    access: Auditor,
    db: DbDep,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    search: Annotated[str, Query(max_length=80)] = "",
) -> dict[str, Any]:
    query = select(AuditLog).where(AuditLog.team_id == access.team_id)
    if search:
        query = query.where(
            or_(
                AuditLog.action.icontains(search, autoescape=True),
                AuditLog.actor_email.icontains(search, autoescape=True),
            )
        )
    if cursor:
        value, row_id = decode_cursor(cursor)
        try:
            at = datetime.fromisoformat(str(value))
        except ValueError:
            raise bad_request("Invalid cursor", param="cursor") from None
        query = query.where(tuple_(AuditLog.created_at, AuditLog.id) < (at, row_id))
    order = (AuditLog.created_at.desc(), AuditLog.id.desc())
    rows = list(await db.scalars(query.order_by(*order).limit(limit + 1)))
    page = rows[:limit]
    return {
        "items": [
            {
                "id": a.id,
                "action": a.action,
                "actor": a.actor_email,
                "target_type": a.target_type,
                "target_id": a.target_id,
                "details": a.details,
                "ip": a.ip,
                "created_at": a.created_at,
            }
            for a in page
        ],
        "next_cursor": encode_cursor(page[-1].created_at.isoformat(), page[-1].id)
        if len(rows) > limit
        else None,
    }


# --- response cache ----------------------------------------------------------


@router.get("/{team_id}/cache")
async def cache_status(access: Viewer, container: ContainerDep, db: DbDep) -> dict[str, Any]:
    team = await db.get_one(Team, access.team_id)
    since = datetime.now(UTC) - timedelta(days=30)
    counts = (
        await db.execute(
            select(
                func.count().filter(GatewayRequest.cache_status == "hit"),
                func.count().filter(GatewayRequest.cache_status == "miss"),
                func.coalesce(func.sum(GatewayRequest.saved_micro), 0),
            ).where(GatewayRequest.team_id == access.team_id, GatewayRequest.created_at >= since)
        )
    ).one()
    return {
        "enabled": team.cache_enabled,
        "ttl_seconds": team.cache_ttl_seconds,
        "entries": await container.cache.entries(access.team_id),
        "hits_30d": counts[0],
        "misses_30d": counts[1],
        "estimated_saved_micro_30d": int(counts[2]),
    }


@router.patch("/{team_id}/cache")
async def cache_settings(body: CachePatch, access: Configurer, db: DbDep) -> dict[str, bool]:
    changes = body.model_dump(exclude_none=True)
    if changes:
        await db.execute(update(Team).where(Team.id == access.team_id).values(changes))
        await bump_config(db, access.team_id)
        await audit(
            db, access.team_id, access.user, "cache.updated", "team", access.team_id, access.ip,
            **changes,
        )  # fmt: skip
    return {"ok": True}


@router.delete("/{team_id}/cache")
async def clear_cache(access: Configurer, container: ContainerDep, db: DbDep) -> dict[str, int]:
    removed = await container.cache.clear(access.team_id)
    await audit(
        db, access.team_id, access.user, "cache.cleared", "team", access.team_id, access.ip,
        entries=removed,
    )  # fmt: skip
    return {"removed": removed}
