"""Accounts, sessions and invitation acceptance."""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request, Response
from pydantic import EmailStr, Field, StringConstraints
from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.api.deps import (
    SESSION_COOKIE,
    ContainerDep,
    CurrentUser,
    DbDep,
    UserDep,
    client_ip,
)
from app.core.container import Container
from app.core.errors import RelayError, bad_request, conflict, not_found, unavailable
from app.core.redis import REDIS_DOWN
from app.models import Invitation, Session, Team, TeamMember, User
from app.rate_limiting.limiter import Bucket
from app.schemas.chat import Strict
from app.security.crypto import hash_password, verify_password
from app.services.audit import audit
from app.services.provisioning import create_team

router = APIRouter(prefix="/api", tags=["auth"])

Password = Annotated[str, Field(min_length=10, max_length=200)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
DEMO_EMAIL = "demo@relay.example"


class Register(Strict):
    email: EmailStr
    name: Name
    password: Password
    team_name: Name | None = None
    invitation_token: str | None = None


class Login(Strict):
    email: EmailStr
    password: str = Field(max_length=200)


class ProfilePatch(Strict):
    name: Name | None = None
    theme: Literal["dark", "light", "system"] | None = None
    notify_severity: Literal["info", "warning", "critical", "none"] | None = None


class PasswordChange(Strict):
    current_password: str
    new_password: Password


async def throttle(container: Container, *subjects: str) -> None:
    """Per-account and per-address login throttling. Fails closed."""
    per_window = container.settings.login_attempts_per_15m
    buckets = [
        Bucket("auth", "requests", s, per_minute=max(1, per_window // 15), burst=per_window)
        for s in subjects
    ]
    try:
        result = await container.limiter.acquire(buckets, 1)
    except REDIS_DOWN as exc:
        raise unavailable("auth_unavailable", "Sign-in is temporarily unavailable") from exc
    if not result.allowed:
        wait = str(max(1, result.retry_after_ms // 1000))
        raise RelayError(
            429, "too_many_attempts", "Too many attempts. Try again later.",
            type_="rate_limit_error", headers={"Retry-After": wait},
        )  # fmt: skip


async def _start_session(
    container: Container, db: Any, request: Request, response: Response, user_id: UUID
) -> str:
    token = secrets.token_urlsafe(32)
    ttl = timedelta(hours=container.settings.session_ttl_hours)
    await db.execute(
        insert(Session).values(
            id=uuid4(),
            user_id=user_id,
            token_hash=container.secrets.digest("session", token),
            user_agent=request.headers.get("user-agent", "")[:300],
            ip=client_ip(request),
            expires_at=datetime.now(UTC) + ttl,
        )
    )
    response.set_cookie(
        SESSION_COOKIE, token, max_age=int(ttl.total_seconds()), httponly=True, samesite="lax",
        secure=container.settings.cookie_secure, path="/",
    )  # fmt: skip
    return container.secrets.digest("csrf", token)


@router.get("/config")
async def public_config(container: ContainerDep) -> dict[str, Any]:
    """Non-secret facts the frontend needs before sign-in."""
    s = container.settings
    return {
        "environment": s.environment,
        "demo_mode": s.demo_mode,
        "lab_enabled": s.lab_enabled,
        "registration_enabled": s.registration_enabled,
        "public_api_url": s.public_api_url.rstrip("/"),
        "github_url": s.github_url or None,
        "trace_ui_url": s.trace_ui_url or None,
    }


@router.post("/auth/register", status_code=201)
async def register(
    body: Register, request: Request, response: Response, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    if not container.settings.registration_enabled and not body.invitation_token:
        raise RelayError(403, "registration_disabled", "Registration is by invitation only")
    await throttle(container, f"ip:{client_ip(request)}")
    email = body.email.lower()
    user_id = await db.scalar(
        pg_insert(User)
        .values(
            id=uuid4(),
            email=email,
            name=body.name,
            password_hash=await asyncio.to_thread(hash_password, body.password),
        )
        .on_conflict_do_nothing(index_elements=["email"])
        .returning(User.id)
    )
    if user_id is None:
        raise conflict("An account with this email already exists", "email_taken")
    if body.invitation_token:
        await _accept(container, db, body.invitation_token, user_id, email, client_ip(request))
    elif body.team_name:
        await create_team(db, container.settings, body.team_name, user_id)
    return {"csrf_token": await _start_session(container, db, request, response, user_id)}


@router.post("/auth/login")
async def login(
    body: Login, request: Request, response: Response, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    email = body.email.lower()
    await throttle(container, f"email:{email}", f"ip:{client_ip(request)}")
    user = await db.scalar(select(User).where(User.email == email))
    stored = user.password_hash if user else None
    if not await asyncio.to_thread(verify_password, stored, body.password) or user is None:
        raise RelayError(
            401, "invalid_credentials", "Email or password is incorrect",
            type_="authentication_error",
        )  # fmt: skip
    await container.redis.delete(f"rl:auth:email:{email}:requests")
    return {"csrf_token": await _start_session(container, db, request, response, user.id)}


@router.post("/demo/session")
async def demo_session(
    request: Request, response: Response, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """One-click sign-in to the seeded demo account. Exists only in demo mode."""
    if not container.settings.demo_mode:
        raise not_found("Demo")
    user_id = await db.scalar(select(User.id).where(User.email == DEMO_EMAIL, User.is_demo))
    if user_id is None:
        raise RelayError(503, "demo_not_seeded", "Demo data is missing. Run: make demo-reset")
    return {"csrf_token": await _start_session(container, db, request, response, user_id)}


@router.post("/auth/logout", status_code=204)
async def logout(user: UserDep, response: Response, db: DbDep) -> None:
    await db.execute(delete(Session).where(Session.id == user.session_id))
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.get("/auth/me")
async def me(user: UserDep, db: DbDep) -> dict[str, Any]:
    teams = (
        await db.execute(
            select(Team.id, Team.name, Team.slug, Team.is_demo, TeamMember.role)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(TeamMember.user_id == user.id, Team.kind == "standard")
            .order_by(Team.created_at, Team.name)
        )
    ).mappings()
    preferences = await db.scalar(select(User.preferences).where(User.id == user.id))
    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "is_demo": user.is_demo,
            "preferences": preferences,
        },
        "csrf_token": user.csrf_token,
        "teams": [dict(t) for t in teams],
    }


@router.patch("/auth/me")
async def update_profile(body: ProfilePatch, user: UserDep, db: DbDep) -> dict[str, bool]:
    row = await db.get_one(User, user.id)
    if body.name:
        row.name = body.name
    changes = body.model_dump(include={"theme", "notify_severity"}, exclude_none=True)
    row.preferences = {**row.preferences, **changes}
    return {"ok": True}


def _not_demo(user: CurrentUser) -> None:
    if user.is_demo:
        raise RelayError(403, "demo_account", "The shared demo account cannot change this")


@router.post("/auth/password")
async def change_password(
    body: PasswordChange, user: UserDep, container: ContainerDep, db: DbDep
) -> dict[str, bool]:
    _not_demo(user)
    await throttle(container, f"password:{user.id}")
    row = await db.get_one(User, user.id)
    if not await asyncio.to_thread(verify_password, row.password_hash, body.current_password):
        raise bad_request("Current password is incorrect", param="current_password")
    row.password_hash = await asyncio.to_thread(hash_password, body.new_password)
    # Changing a password signs out every other device.
    await db.execute(
        delete(Session).where(Session.user_id == user.id, Session.id != user.session_id)
    )
    return {"ok": True}


@router.get("/auth/sessions")
async def list_sessions(user: UserDep, db: DbDep) -> list[dict[str, Any]]:
    rows = await db.scalars(
        select(Session)
        .where(Session.user_id == user.id, Session.expires_at > datetime.now(UTC))
        .order_by(Session.last_seen_at.desc())
        .limit(50)
    )
    return [
        {
            "id": s.id,
            "user_agent": s.user_agent,
            "ip": s.ip,
            "created_at": s.created_at,
            "last_seen_at": s.last_seen_at,
            "current": s.id == user.session_id,
        }
        for s in rows
    ]


@router.delete("/auth/sessions/{session_id}", status_code=204)
async def revoke_session(session_id: UUID, user: UserDep, db: DbDep) -> None:
    _not_demo(user)
    deleted = await db.scalar(
        delete(Session)
        .where(Session.id == session_id, Session.user_id == user.id)
        .returning(Session.id)
    )
    if deleted is None:
        raise not_found("Session")


# --- invitations -------------------------------------------------------------


async def _pending(container: Container, db: Any, token: str) -> Invitation:
    invitation: Invitation | None = await db.scalar(
        select(Invitation)
        .where(
            Invitation.token_hash.in_(container.secrets.accepted("invitation", token)),
            Invitation.accepted_at.is_(None),
            Invitation.revoked_at.is_(None),
            Invitation.expires_at > datetime.now(UTC),
        )
        .with_for_update()
    )
    if invitation is None:
        raise RelayError(404, "invitation_invalid", "This invitation is invalid or has expired")
    return invitation


async def _accept(
    container: Container, db: Any, token: str, user_id: UUID, email: str, ip: str
) -> UUID:
    invitation = await _pending(container, db, token)
    if invitation.email != email:
        raise RelayError(
            403, "invitation_email_mismatch", "This invitation was sent to a different email"
        )
    await db.execute(
        pg_insert(TeamMember)
        .values(team_id=invitation.team_id, user_id=user_id, role=invitation.role)
        .on_conflict_do_nothing()
    )
    await db.execute(
        update(Invitation)
        .where(Invitation.id == invitation.id)
        .values(accepted_at=datetime.now(UTC))
    )
    actor = await db.get_one(User, user_id)
    await audit(
        db, invitation.team_id, actor, "member.joined", "user", user_id, ip, role=invitation.role
    )
    return invitation.team_id


class InvitationToken(Strict):
    token: str = Field(min_length=20, max_length=200)


@router.post("/invitations/preview")
async def preview_invitation(
    body: InvitationToken, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    invitation = await _pending(container, db, body.token)
    team = await db.get_one(Team, invitation.team_id)
    exists = await db.scalar(select(User.id).where(User.email == invitation.email))
    return {
        "team_name": team.name,
        "email": invitation.email,
        "role": invitation.role,
        "has_account": exists is not None,
    }


@router.post("/invitations/accept")
async def accept_invitation(
    body: InvitationToken, request: Request, user: UserDep, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    team_id = await _accept(container, db, body.token, user.id, user.email, client_ip(request))
    return {"team_id": team_id}
