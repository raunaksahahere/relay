"""Signing in a command-line client through the browser.

The client gets a secret device code and shows a short user code. A signed-in member looks the
user code up, chooses what the key may do and approves. The client then trades the device code for
a new API key, once. Nothing usable is stored in between: the key is made when it is collected.
"""

import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request
from pydantic import Field, StringConstraints
from sqlalchemy import insert, select

from app.api.dashboard.auth import throttle
from app.api.dashboard.keys import Scope, check_models, issue
from app.api.dashboard.quotas import LimitUsd
from app.api.deps import ContainerDep, DbDep, KeyManager, client_ip
from app.core.container import Container
from app.core.errors import RelayError, not_found
from app.core.money import usd_to_micro
from app.models import Budget, Team, TeamMember, User
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.security.permissions import Permission, Role, allowed
from app.services.audit import audit

public = APIRouter(prefix="/api/client/login", tags=["command line"])
router = APIRouter(prefix="/api/teams/{team_id}/cli-logins", tags=["command line"])

LIFETIME = 600
INTERVAL = 2
_LETTERS = "BCDFGHJKLMNPQRSTVWXZ"  # no vowels and nothing that looks like a digit

ClientName = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=60, pattern=r"^[\w .:()@+\-]+$")
]
UserCode = Annotated[str, StringConstraints(to_upper=True, pattern=r"^[A-Za-z]{4}-?[A-Za-z]{4}$")]


class Start(Strict):
    client: ClientName = "Relay CLI"


class Collect(Strict):
    device_code: Annotated[str, Field(min_length=20, max_length=100)]


class Approval(Strict):
    scopes: Annotated[list[Scope], Field(min_length=1)] = [
        "chat",
        "embeddings",
        "models",
        "read",
        "keys",
    ]
    allowed_models: Annotated[list[str], Field(max_length=50)] = []
    expires_in_days: Annotated[int, Field(ge=1, le=90)] = 7
    limit_usd: LimitUsd | None = None
    period: Literal["daily", "monthly"] = "daily"


def _device(container: Container, code: str) -> str:
    return f"cli:device:{container.secrets.digest('cli-device', code)}"


def _user(code: str) -> str:
    return f"cli:user:{code.replace('-', '').upper()}"


@public.post("", status_code=201)
async def start(body: Start, request: Request, container: ContainerDep) -> dict[str, Any]:
    await throttle(container, f"cli:{client_ip(request)}")
    device = secrets.token_urlsafe(32)
    code = "".join(secrets.choice(_LETTERS) for _ in range(8))
    state = {"status": "pending", "client": body.client, "ip": client_ip(request)}
    key = _device(container, device)
    async with container.redis.pipeline() as pipe:
        pipe.set(key, json.dumps(state), ex=LIFETIME)
        pipe.set(_user(code), key, ex=LIFETIME)
        await pipe.execute()
    shown = f"{code[:4]}-{code[4:]}"
    page = f"{container.settings.web_origin.rstrip('/')}/app/cli"
    return {
        "device_code": device,
        "user_code": shown,
        # The user code is not a credential: approving it needs a session with the permission.
        "verification_uri": page,
        "verification_uri_complete": f"{page}?code={shown}",
        "expires_in": LIFETIME,
        "interval": INTERVAL,
    }


@public.post("/token")
async def collect(body: Collect, container: ContainerDep, db: DbDep) -> dict[str, Any]:
    key = _device(container, body.device_code)
    gone = RelayError(400, "login_expired", "This sign-in has expired or was already used")
    stored = await container.redis.get(key)
    if stored is None:
        raise gone
    state = json.loads(stored)
    if state["status"] == "pending":
        raise RelayError(400, "login_pending", "Waiting for approval in the browser")
    # Only one caller gets the approval, and only once.
    if not (stored := await container.redis.getdel(key)):
        raise gone
    state = json.loads(stored)
    if state["status"] != "approved":
        raise RelayError(403, "login_denied", "The sign-in was declined in the browser")
    team_id, user_id = UUID(state["team"]), UUID(state["user"])
    row = (
        await db.execute(
            select(User, Team.name, Team.slug, TeamMember.role)
            .join(TeamMember, TeamMember.user_id == User.id)
            .join(Team, Team.id == TeamMember.team_id)
            .where(User.id == user_id, Team.id == team_id, Team.kind == "standard")
        )
    ).one_or_none()
    # Between approving and collecting, the member may have lost the permission.
    if row is None or not allowed(Role(row.role), Permission.MANAGE_KEYS):
        raise RelayError(403, "login_denied", "The approval is no longer valid")
    grant = Approval(**state["grant"])
    expires = datetime.now(UTC) + timedelta(days=grant.expires_in_days)
    api_key, full = issue(
        container, team_id, user_id, name=state["client"], scopes=sorted(set(grant.scopes)),
        allowed_models=grant.allowed_models, expires_at=expires,
    )  # fmt: skip
    db.add(api_key)
    await db.flush()
    if grant.limit_usd is not None:
        await db.execute(
            insert(Budget).values(
                id=uuid4(), team_id=team_id, api_key_id=api_key.id, name=state["client"],
                period=grant.period, limit_micro=usd_to_micro(grant.limit_usd),
            )
        )  # fmt: skip
        await bump_config(db, team_id)
    await audit(
        db, team_id, row[0], "api_key.created", "api_key", api_key.id, state["ip"],
        name=state["client"], scopes=grant.scopes, via="command line",
        limit_usd=str(grant.limit_usd) if grant.limit_usd is not None else None,
    )  # fmt: skip
    return {
        "key": full,
        "id": api_key.id,
        "team": {"name": row.name, "slug": row.slug},
        "scopes": api_key.scopes,
        "expires_at": expires,
    }


async def _pending(container: Container, code: str) -> tuple[str, dict[str, Any]]:
    key = await container.redis.get(_user(code))
    stored = await container.redis.get(key) if key else None
    if not key or not stored or (state := json.loads(stored))["status"] != "pending":
        raise not_found("Sign-in request")
    return str(key), state


@router.get("/{code}")
async def look_up(code: UserCode, access: KeyManager, container: ContainerDep) -> dict[str, Any]:
    await throttle(container, f"cli-code:{access.user.id}")
    _, state = await _pending(container, code)
    return {"client": state["client"], "ip": state["ip"], "same_address": state["ip"] == access.ip}


async def _decide(container: Container, code: str, **outcome: Any) -> None:
    key, state = await _pending(container, code)
    # The user code stops working with the first decision.
    if not await container.redis.delete(_user(code)):
        raise not_found("Sign-in request")
    await container.redis.set(key, json.dumps({**state, **outcome}), ex=120, xx=True)


@router.post("/{code}/approve")
async def approve(
    code: UserCode, body: Approval, access: KeyManager, container: ContainerDep
) -> dict[str, bool]:
    await throttle(container, f"cli-code:{access.user.id}")
    await check_models(container, access, body.allowed_models)
    await _decide(
        container, code, status="approved", team=str(access.team_id), user=str(access.user.id),
        grant=body.model_dump(mode="json"),
    )  # fmt: skip
    return {"ok": True}


@router.post("/{code}/deny")
async def deny(code: UserCode, access: KeyManager, container: ContainerDep) -> dict[str, bool]:
    await throttle(container, f"cli-code:{access.user.id}")
    await _decide(container, code, status="denied")
    return {"ok": True}
