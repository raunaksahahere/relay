"""What a command-line client may read about its team, signed in with an API key.

Needs the `read` scope, which no key has unless someone asked for it. Answers hold configuration
and accounting: never prompts, credentials, members or the names of other keys.
"""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select, update

from app.api.dashboard.providers import provider_list
from app.api.deps import ContainerDep, DbDep, client_ip
from app.api.gateway import authenticate
from app.billing.budgets import period_bounds
from app.core.errors import RelayError, not_found, unavailable
from app.core.redis import REDIS_DOWN
from app.models import ApiKey, Budget, BudgetPeriod, GatewayRequest, Team, UsageLedger, User
from app.rate_limiting.limiter import Bucket
from app.services.audit import audit

router = APIRouter(prefix="/api/client", tags=["command line"])

PER_MINUTE = 120
_RANGES = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "7d": timedelta(days=7),
           "30d": timedelta(days=30)}  # fmt: skip


@dataclass(frozen=True, slots=True)
class KeyAccess:
    team_id: UUID
    config_version: int
    key: ApiKey


def with_scope(scope: str | None) -> Callable[..., Coroutine[Any, Any, KeyAccess]]:
    async def dependency(request: Request, container: ContainerDep, db: DbDep) -> KeyAccess:
        principal = await authenticate(container, request, scope)
        bucket = Bucket("client", "requests", str(principal.api_key_id), PER_MINUTE, PER_MINUTE)
        try:
            limit = await container.limiter.acquire([bucket], 1)
        except REDIS_DOWN as exc:
            raise unavailable("limits_unavailable", "Rate limits are unavailable") from exc
        if not limit.allowed:
            wait = str(max(1, limit.retry_after_ms // 1000))
            raise RelayError(
                429, "rate_limited", f"More than {PER_MINUTE} reads a minute",
                type_="rate_limit_error", headers={"Retry-After": wait},
            )  # fmt: skip
        key = await db.get(ApiKey, principal.api_key_id)
        if key is None:
            raise not_found("API key")
        return KeyAccess(principal.team_id, principal.config_version, key)

    return dependency


Reader = Annotated[KeyAccess, Depends(with_scope("read"), scope="function")]
Holder = Annotated[KeyAccess, Depends(with_scope(None), scope="function")]


@router.get("/me")
async def me(access: Holder, container: ContainerDep, db: DbDep) -> dict[str, Any]:
    """What this key is, for whoever holds it."""
    key, now = access.key, datetime.now(UTC)
    team = await db.get_one(Team, access.team_id)
    budgets = []
    for b in await db.scalars(
        select(Budget)
        .where(Budget.api_key_id == key.id, Budget.team_id == team.id, Budget.enabled.is_(True))
        .order_by(Budget.period)
    ):
        start, end = period_bounds(b.period, now)
        used = (
            await db.execute(
                select(BudgetPeriod.spent_micro, BudgetPeriod.reserved_micro).where(
                    BudgetPeriod.budget_id == b.id, BudgetPeriod.period_start == start
                )
            )
        ).one_or_none()
        budgets.append(
            {
                "period": b.period,
                "limit_micro": b.limit_micro,
                "spent_micro": used.spent_micro if used else 0,
                "reserved_micro": used.reserved_micro if used else 0,
                "resets_at": end,
            }
        )
    return {
        "team": {"name": team.name, "slug": team.slug},
        "key": {
            "id": key.id,
            "name": key.name,
            "scopes": key.scopes,
            "allowed_models": key.allowed_models,
            "expires_at": key.expires_at,
        },
        "budgets": budgets,
        "dashboard": container.settings.web_origin.rstrip("/"),
    }


@router.delete("/me", status_code=204)
async def sign_out(access: Holder, request: Request, db: DbDep) -> None:
    """Revokes the key the call was made with, and no other."""
    await db.execute(
        update(ApiKey).where(ApiKey.id == access.key.id).values(revoked_at=datetime.now(UTC))
    )
    owner = await db.get(User, access.key.created_by) if access.key.created_by else None
    await audit(
        db, access.team_id, owner, "api_key.revoked", "api_key", access.key.id,
        client_ip(request), name=access.key.name, via="the key itself",
    )  # fmt: skip


@router.get("/providers")
async def providers(access: Reader, container: ContainerDep, db: DbDep) -> list[dict[str, Any]]:
    shown = (
        "slug", "name", "provider_name", "kind", "preset", "enabled", "is_local", "simulated",
        "status", "diagnosis", "breaker", "requests_24h", "error_rate_24h", "p50_latency_ms_24h",
        "cost_micro_24h",
    )  # fmt: skip
    return [
        {**{name: p[name] for name in shown}, "models": len(p["models"])}
        for p in await provider_list(container, db, access.team_id)
    ]


@router.get("/models")
async def models(access: Reader, container: ContainerDep) -> list[dict[str, Any]]:
    """Every model and alias of the team, and whether this key may call it."""
    config = await container.configs.get(access.team_id, access.config_version)
    allowed = set(access.key.allowed_models)

    def callable_(name: str, usable: bool) -> bool:
        return usable and (not allowed or name in allowed)

    aliases = [
        {
            "id": alias,
            "kind": "alias",
            "strategy": policy.strategy,
            "models": [r.model.ref for r in policy.rules],
            "callable": callable_(alias, True),
        }
        for alias, policy in sorted(config.policies.items())
    ]
    direct = []
    for m in sorted(config.models, key=lambda m: m.ref):
        available = m.enabled and m.provider.enabled and m.provider.configured
        direct.append(
            {
                "id": m.ref,
                "kind": m.kind,
                "context_window": m.context_window,
                "max_output_tokens": m.max_output_tokens,
                "input_micro_per_mtok": m.price.input_micro if m.price else None,
                "output_micro_per_mtok": m.price.output_micro if m.price else None,
                "local": m.provider.is_local,
                "simulated": m.provider.kind == "mock",
                # An alias may use it even when this key may not name it.
                "available": available,
                "callable": callable_(m.ref, available),
            }
        )
    return [*aliases, *direct]


@router.get("/usage")
async def usage(
    access: Reader,
    db: DbDep,
    range_: Annotated[Literal["1h", "24h", "7d", "30d"], Query(alias="range")] = "24h",
    mine: bool = False,
) -> dict[str, Any]:
    """Spending from the ledger, by model. `mine` limits it to the calling key."""
    since = datetime.now(UTC) - _RANGES[range_]
    entries, calls = UsageLedger, GatewayRequest
    spent = select(
        entries.provider,
        entries.model,
        func.sum(entries.cost_micro).label("cost"),
        func.sum(entries.cost_micro).filter(entries.cost_status != "metered").label("unconfirmed"),
        func.sum(entries.input_tokens).label("input"),
        func.sum(entries.output_tokens).label("output"),
    ).where(entries.team_id == access.team_id, entries.created_at >= since)
    counted = select(
        func.count().label("total"), func.count().filter(calls.status == "success").label("ok")
    ).where(
        calls.team_id == access.team_id, calls.created_at >= since, calls.status != "in_progress"
    )
    if mine:
        spent = spent.where(entries.api_key_id == access.key.id)
        counted = counted.where(calls.api_key_id == access.key.id)
    rows = [
        {
            "provider": r.provider,
            "model": r.model,
            "cost_micro": int(r.cost),
            "unconfirmed_micro": int(r.unconfirmed or 0),
            "input_tokens": int(r.input),
            "output_tokens": int(r.output),
        }
        for r in await db.execute(
            spent.group_by(entries.provider, entries.model).order_by(
                func.sum(entries.cost_micro).desc(), entries.provider, entries.model
            )
        )
    ]
    n = (await db.execute(counted)).one()
    return {
        "range": range_,
        "scope": "key" if mine else "team",
        "requests": n.total,
        "successful": n.ok,
        "cost_micro": sum(r["cost_micro"] for r in rows),
        "models": rows,
    }


@router.get("/requests/{request_id}")
async def request_status(request_id: UUID, access: Reader, db: DbDep) -> dict[str, Any]:
    """How one request went. Content is never included, even when the team logs it."""
    r = await db.scalar(
        select(GatewayRequest).where(
            GatewayRequest.id == request_id, GatewayRequest.team_id == access.team_id
        )
    )
    if r is None:
        raise not_found("Request")
    return {
        name: getattr(r, name)
        for name in (
            "id", "created_at", "status", "http_status", "error_code", "requested_model",
            "provider", "model", "simulated", "stream", "input_tokens", "output_tokens",
            "cost_micro", "cost_status", "latency_ms", "ttft_ms", "attempt_count",
            "fallback_count", "cache_status",
        )
    }  # fmt: skip
