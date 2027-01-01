"""Request dependencies: session authentication, CSRF, tenancy and permissions.

Team-scoped routes receive a TeamAccess, whose existence proves that the caller is a
member. Non-members get 404, so team IDs cannot be probed.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.core.errors import RelayError, not_found
from app.models import Session, Team, TeamMember, User
from app.security.permissions import Permission, Role, allowed

SESSION_COOKIE = "relay_session"
_SAFE = {"GET", "HEAD", "OPTIONS"}


def container_of(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


async def get_container(request: Request) -> Container:
    """The dependency. Async, because FastAPI sends plain functions to a thread pool."""
    return container_of(request)


ContainerDep = Annotated[Container, Depends(get_container)]


async def get_db(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    async with container.db.tx() as db:
        yield db


# scope="function": commit before the response is sent, so a client that immediately
# reads back its write always sees it.
DbDep = Annotated[AsyncSession, Depends(get_db, scope="function")]

REPORT_SECONDS = 60


async def limit_report(db: DbDep) -> AsyncIterator[None]:
    """For reports that read a whole period. A browser that leaves does not stop the query, so
    without an end a few impatient readers would take every connection."""
    await db.execute(text(f"SET LOCAL statement_timeout = {int(REPORT_SECONDS * 1000)}"))
    try:
        yield
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "57014":  # query_canceled
            raise
        raise RelayError(
            504, "report_timeout",
            "This report took too long and was stopped. Choose a shorter period.",
            type_="service_unavailable",
        ) from exc  # fmt: skip


Report = Depends(limit_report, scope="function")


def client_ip(request: Request) -> str:
    settings = container_of(request).settings
    if settings.trust_forwarded_for and (fwd := request.headers.get("x-forwarded-for")):
        return fwd.split(",")[-1].strip()[:64]  # appended by the nearest trusted proxy
    return request.client.host if request.client else ""


def check_origin(request: Request) -> None:
    """Rejects cross-site browser writes, including to login, before any other check."""
    origin = request.headers.get("origin")
    if request.method in _SAFE or origin is None:
        return
    if origin.rstrip("/") not in container_of(request).settings.allowed_origins:
        raise RelayError(403, "origin_not_allowed", "Cross-origin request refused")


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: UUID
    email: str
    name: str
    is_demo: bool
    session_id: UUID
    csrf_token: str


async def current_user(request: Request, container: ContainerDep, db: DbDep) -> CurrentUser:
    token = request.cookies.get(SESSION_COOKIE)
    unauthenticated = RelayError(
        401, "not_authenticated", "Sign in to continue", type_="authentication_error"
    )
    if not token:
        raise unauthenticated
    now = datetime.now(UTC)
    row = (
        await db.execute(
            select(Session, User)
            .join(User, User.id == Session.user_id)
            .where(
                Session.token_hash.in_(container.secrets.accepted("session", token)),
                Session.expires_at > now,
                Session.last_seen_at > now - timedelta(hours=container.settings.session_idle_hours),
            )
        )
    ).one_or_none()
    if row is None:
        raise unauthenticated
    session, user = row
    csrf = container.secrets.digest("csrf", token)
    if request.method not in _SAFE and not container.secrets.verify(
        "csrf", token, request.headers.get("x-csrf-token", "")
    ):
        raise RelayError(403, "csrf_failed", "Missing or invalid CSRF token")
    if now - session.last_seen_at > timedelta(minutes=5):
        await db.execute(update(Session).where(Session.id == session.id).values(last_seen_at=now))
    return CurrentUser(user.id, user.email, user.name, user.is_demo, session.id, csrf)


UserDep = Annotated[CurrentUser, Depends(current_user, scope="function")]


@dataclass(frozen=True, slots=True)
class TeamAccess:
    team_id: UUID
    slug: str
    config_version: int
    role: Role
    user: CurrentUser
    ip: str

    def can(self, permission: Permission) -> bool:
        return allowed(self.role, permission)


async def team_access(team_id: UUID, request: Request, user: UserDep, db: DbDep) -> TeamAccess:
    row = (
        await db.execute(
            select(Team.slug, Team.config_version, TeamMember.role)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(Team.id == team_id, Team.kind == "standard", TeamMember.user_id == user.id)
        )
    ).one_or_none()
    if row is None:
        raise not_found("Team")
    return TeamAccess(
        team_id, row.slug, row.config_version, Role(row.role), user, client_ip(request)
    )


class Require:
    """Depends(Require(Permission.X)) yields a TeamAccess holding that permission."""

    def __init__(self, permission: Permission) -> None:
        self.permission = permission

    def __call__(
        self, access: Annotated[TeamAccess, Depends(team_access, scope="function")]
    ) -> TeamAccess:
        if not access.can(self.permission):
            raise RelayError(
                403,
                "permission_denied",
                f"Your role ({access.role}) does not allow this action",
                type_="permission_error",
            )
        return access


Viewer = Annotated[TeamAccess, Depends(Require(Permission.VIEW), scope="function")]
Configurer = Annotated[TeamAccess, Depends(Require(Permission.MANAGE_CONFIG), scope="function")]
KeyManager = Annotated[TeamAccess, Depends(Require(Permission.MANAGE_KEYS), scope="function")]
MemberManager = Annotated[TeamAccess, Depends(Require(Permission.MANAGE_MEMBERS), scope="function")]
TeamManager = Annotated[TeamAccess, Depends(Require(Permission.MANAGE_TEAM), scope="function")]
Auditor = Annotated[TeamAccess, Depends(Require(Permission.VIEW_AUDIT), scope="function")]
AlertManager = Annotated[TeamAccess, Depends(Require(Permission.MANAGE_ALERTS), scope="function")]
PlaygroundUser = Annotated[
    TeamAccess, Depends(Require(Permission.USE_PLAYGROUND), scope="function")
]
LabUser = Annotated[TeamAccess, Depends(Require(Permission.USE_LAB), scope="function")]
