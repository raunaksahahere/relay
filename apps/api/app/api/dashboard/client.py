"""What a command-line client may read about its team, signed in with an API key.

Needs the `read` scope, which no key has unless someone asked for it. Answers hold configuration
and accounting: never prompts, credentials, members or the names of other keys.
"""

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime, Field
from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.api.dashboard import simulations as trials
from app.api.dashboard.auth import Name as Title
from app.api.dashboard.keys import Scope, issue
from app.api.dashboard.policy_file import FileAlias
from app.api.dashboard.prompts import by_name
from app.api.dashboard.providers import provider_list
from app.api.dashboard.quotas import Project
from app.api.dashboard.routing import PolicyIn, RuleIn, Strategy
from app.api.dashboard.semantic_cache import overview as semantic_overview
from app.api.deps import ContainerDep, DbDep, Report, client_ip
from app.api.gateway import authenticate
from app.billing.budgets import period_bounds
from app.core.errors import RelayError, bad_request, conflict, not_found, unavailable
from app.core.money import usd_to_micro
from app.core.redis import REDIS_DOWN
from app.models import (
    ApiKey,
    Budget,
    BudgetPeriod,
    GatewayRequest,
    ImportedUsage,
    ProviderAttempt,
    Team,
    TeamMember,
    UsageImport,
    UsageLedger,
    User,
)
from app.rate_limiting.limiter import Bucket
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.security.permissions import Permission, Role, allowed
from app.services.audit import audit
from app.services.costs import Dimension, breakdown, change, outlook, totals
from app.services.costs import Scope as Charges
from app.services.sessions import RANGES, Range, groups, session_detail

router = APIRouter(prefix="/api/client", tags=["command line"])

PER_MINUTE = 120
MOST_RECORDS = 2000
MOST_KEYS = 20


class ShortKey(Strict):
    name: Title
    scopes: Annotated[list[Scope], Field(max_length=10)] = []
    allowed_models: Annotated[list[str], Field(max_length=50)] = []
    project: Project | None = None
    expires_in_minutes: Annotated[int, Field(ge=1, le=1440)] = 60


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
Importer = Annotated[KeyAccess, Depends(with_scope("import"), scope="function")]
PromptReader = Annotated[KeyAccess, Depends(with_scope("prompts"), scope="function")]
Simulator = Annotated[KeyAccess, Depends(with_scope("simulate"), scope="function")]
KeyMaker = Annotated[KeyAccess, Depends(with_scope("keys"), scope="function")]
Holder = Annotated[KeyAccess, Depends(with_scope(None), scope="function")]


@router.get("/me")
async def me(access: Holder, container: ContainerDep, db: DbDep) -> dict[str, Any]:
    """What this key is, for whoever holds it."""
    key, now = access.key, datetime.now(UTC)
    team = await db.get_one(Team, access.team_id)
    budgets = []
    own = [k for k in (key.id, key.quota_key_id) if k]
    applies: ColumnElement[bool] = Budget.api_key_id.in_(own)
    if key.project:
        applies |= Budget.project == key.project
    if "read" in key.scopes:
        applies |= Budget.api_key_id.is_(None) & Budget.project.is_(None)
    for b in await db.scalars(
        select(Budget)
        .where(applies, Budget.team_id == team.id, Budget.enabled.is_(True))
        .order_by(Budget.api_key_id.is_(None), Budget.period)
    ):
        if b.per_end_user and not key.end_user:
            continue  # it says nothing about this key as a whole
        start, end = period_bounds(b.period, now)
        used = (
            await db.execute(
                select(BudgetPeriod.spent_micro, BudgetPeriod.reserved_micro).where(
                    BudgetPeriod.budget_id == b.id,
                    BudgetPeriod.period_start == start,
                    BudgetPeriod.subject == (key.end_user if b.per_end_user else ""),
                )
            )
        ).one_or_none()
        budgets.append(
            {
                "scope": "key" if b.api_key_id else "project" if b.project else "team",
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
            "project": key.project,
            "temporary": key.parent_id is not None,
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
    await bump_config(db, access.team_id)  # as when revoked in the dashboard
    owner = await db.get(User, access.key.created_by) if access.key.created_by else None
    await audit(
        db, access.team_id, owner, "api_key.revoked", "api_key", access.key.id,
        client_ip(request), name=access.key.name, via="the key itself",
    )  # fmt: skip


@router.post("/keys", status_code=201)
async def make_key(
    body: ShortKey, access: KeyMaker, container: ContainerDep, request: Request, db: DbDep
) -> dict[str, Any]:
    """A key for one task. It can do no more than the one that makes it, spends from the same
    budgets and ends with it."""
    parent, now = access.key, datetime.now(UTC)
    if parent.parent_id:
        raise RelayError(
            403, "key_derived", "A key made by another key cannot make keys",
            type_="permission_error",
        )  # fmt: skip
    own = [s for s in parent.scopes if s != "keys"]
    if extra := sorted(set(body.scopes or own) - set(own)):
        raise RelayError(
            403, "scope_missing", f"This key lacks: {', '.join(extra)}", type_="permission_error"
        )
    if parent.allowed_models and (set(body.allowed_models) - set(parent.allowed_models)):
        raise RelayError(
            403, "model_not_allowed", "This key may not use all of these models",
            type_="permission_error", param="allowed_models",
        )  # fmt: skip
    if parent.project and body.project not in (None, parent.project):
        raise RelayError(
            403, "project_not_allowed", f"This key is for the project '{parent.project}'",
            type_="permission_error", param="project",
        )  # fmt: skip
    if (
        body.project
        and not parent.project
        and await db.scalar(
            select(Budget.id).where(
                Budget.team_id == access.team_id, Budget.project == body.project
            )
        )
    ):
        raise RelayError(
            403, "project_not_allowed",
            f"The project '{body.project}' has a budget, so only a key made for it may use it",
            type_="permission_error", param="project",
        )  # fmt: skip
    # One at a time, so that the count holds.
    await db.execute(select(ApiKey.id).where(ApiKey.id == parent.id).with_for_update())
    live = await db.scalar(
        select(func.count()).where(
            ApiKey.parent_id == parent.id, ApiKey.revoked_at.is_(None), ApiKey.expires_at > now
        )
    )
    if (live or 0) >= MOST_KEYS:
        raise conflict(f"This key already has {MOST_KEYS} keys in use", "too_many_keys")
    expires = now + timedelta(minutes=body.expires_in_minutes)
    key, full = issue(
        container, access.team_id, parent.created_by, name=body.name, parent_id=parent.id,
        quota_key_id=parent.quota_key_id or parent.id, scopes=sorted(set(body.scopes or own)),
        allowed_models=body.allowed_models or parent.allowed_models,
        project=parent.project or body.project, end_user=parent.end_user,
        expires_at=min(expires, parent.expires_at or expires),
    )  # fmt: skip
    db.add(key)
    user = await db.get(User, parent.created_by) if parent.created_by else None
    await audit(
        db, access.team_id, user, "api_key.created", "api_key", key.id, client_ip(request),
        name=body.name, scopes=key.scopes, project=key.project, made_by=str(parent.id),
    )  # fmt: skip
    return {"id": key.id, "key": full, "scopes": key.scopes, "expires_at": key.expires_at}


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
                "protocol": m.provider.kind,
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


@router.get("/semantic-caches")
async def semantic_caches(
    access: Reader, container: ContainerDep, db: DbDep,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> dict[str, Any]:  # fmt: skip
    """What the semantic cache did, saved and cost."""
    return await semantic_overview(db, container, access.team_id, days)


@router.get("/costs", dependencies=[Report])
async def costs(
    access: Reader,
    db: DbDep,
    range_: Annotated[Range, Query(alias="range")] = "30d",
    by: Dimension = "model",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """What was spent on what, against the period before, and why it changed."""
    if by == "api_key":
        raise bad_request("A key cannot see the other keys of its team", param="by")
    now = datetime.now(UTC)
    scope = Charges(access.team_id, now - RANGES[range_], now)
    return {
        "range": range_,
        "start": scope.start,
        "end": scope.end,
        "current": await totals(db, scope),
        "previous": await totals(db, scope.before()),
        "breakdown": await breakdown(db, scope, by, limit),
        "change": await change(db, scope),
    }


@router.get("/forecast", dependencies=[Report])
async def forecast(access: Reader, db: DbDep) -> dict[str, Any]:
    """Without the budgets of other keys, which would name them."""
    found = await outlook(db, access.team_id, datetime.now(UTC))
    own = (None, access.key.id, access.key.quota_key_id)
    found["budgets"] = [b for b in found["budgets"] if b["api_key_id"] in own]
    return found


class Trial(trials.CohortIn):
    """The saved policy of the alias with another strategy, or a policy as policy files write it."""

    alias: Annotated[str, Field(max_length=160)] = "relay/auto"
    strategy: Strategy | None = None
    policy: FileAlias | None = None


@router.post("/simulations", status_code=201)
async def simulate(
    body: Trial, access: Simulator, request: Request, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Replays past requests under another policy. Sends nothing and changes no policy."""
    # The key acts for whoever made it, and can do no more than they can today.
    author = await db.get(User, access.key.created_by) if access.key.created_by else None
    role = author and await db.scalar(
        select(TeamMember.role).where(
            TeamMember.team_id == access.team_id, TeamMember.user_id == author.id
        )
    )
    if author is None or not role or not allowed(Role(role), Permission.USE_PLAYGROUND):
        raise RelayError(
            403, "permission_denied", "Whoever made this key may not start simulations",
            type_="permission_error",
        )  # fmt: skip
    if body.policy:
        config = await container.configs.get(access.team_id, access.config_version)
        ids = {m.ref: m.id for m in config.models}
        if missing := [r.model for r in body.policy.rules if r.model not in ids]:
            raise bad_request(f"{missing[0]} is not a model of this team", param="policy")
        rules = [
            RuleIn(model_id=ids[r.model], weight=r.weight, conditions=r.conditions)
            for r in body.policy.rules
        ]
        candidate = PolicyIn(**body.policy.model_dump(exclude={"rules"}), rules=rules)
    else:
        saved = await trials.saved_policy(db, access.team_id, body.alias)
        if saved is None:
            raise bad_request(f"{body.alias} is not a saved policy", param="alias")
        candidate = saved
    if body.strategy:
        candidate = candidate.model_copy(update={"strategy": body.strategy})
    id_ = await trials.begin(
        container, db, access.team_id, access.config_version, author, client_ip(request),
        trials.SimulationIn(
            candidate=candidate,
            **{n: getattr(body, n) for n in trials.CohortIn.model_fields},
        ),
    )  # fmt: skip
    return await trials.detail(db, access.team_id, id_)


@router.get("/simulations")
async def simulations(access: Reader, db: DbDep) -> list[dict[str, Any]]:
    return await trials.listed(db, access.team_id)


@router.get("/simulations/{simulation_id}")
async def simulation(simulation_id: UUID, access: Reader, db: DbDep) -> dict[str, Any]:
    return await trials.detail(db, access.team_id, simulation_id)


@router.get("/simulations/{simulation_id}/requests")
async def simulated_requests(
    simulation_id: UUID, access: Reader, db: DbDep, show: trials.Show = "all",
    after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:  # fmt: skip
    return await trials.page(db, access.team_id, simulation_id, show, after, limit)


@router.post("/simulations/{simulation_id}/cancel", status_code=204)
async def cancel_simulation(
    simulation_id: UUID, access: Simulator, request: Request, db: DbDep
) -> None:
    author = await db.get(User, access.key.created_by) if access.key.created_by else None
    await trials.stop(db, access.team_id, simulation_id, author, client_ip(request))


@router.get("/usage")
async def usage(
    access: Reader,
    db: DbDep,
    range_: Annotated[Range, Query(alias="range")] = "24h",
    mine: bool = False,
) -> dict[str, Any]:
    """Spending from the ledger, by model. `mine` limits it to the calling key."""
    since = datetime.now(UTC) - RANGES[range_]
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


def summary(r: GatewayRequest) -> dict[str, Any]:
    """A request without anything that was said in it, or that a provider said about it."""
    return {
        name: getattr(r, name)
        for name in (
            "id", "created_at", "status", "http_status", "error_code", "requested_model",
            "provider", "model", "simulated", "stream", "input_tokens", "output_tokens",
            "cost_micro", "cost_status", "latency_ms", "ttft_ms", "attempt_count",
            "fallback_count", "cache_status", "session_id", "project", "end_user",
        )
    }  # fmt: skip


def _page(container: ContainerDep, query: str) -> str:
    return f"{container.settings.web_origin.rstrip('/')}/app/{query}"


@router.get("/requests/{request_id}")
async def request_status(
    request_id: UUID, access: Reader, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """How one request went. Content is never included, even when the team logs it."""
    r = await db.scalar(
        select(GatewayRequest).where(
            GatewayRequest.id == request_id, GatewayRequest.team_id == access.team_id
        )
    )
    if r is None:
        raise not_found("Request")
    attempts = await db.scalars(
        select(ProviderAttempt)
        .where(ProviderAttempt.request_id == request_id)
        .order_by(ProviderAttempt.attempt_no)
    )
    shown = ("attempt_no", "provider", "model", "status", "error_class", "http_status",
             "is_fallback", "latency_ms", "ttft_ms", "cost_micro", "cost_status")  # fmt: skip
    return {
        **summary(r),
        "strategy": r.strategy,
        "trace_id": r.trace_id,
        "attempts": [{name: getattr(a, name) for name in shown} for a in attempts],
        "inspect": _page(container, f"requests?id={r.id}"),
    }


@router.get("/sessions")
async def sessions(
    access: Reader, db: DbDep, range_: Annotated[Range, Query(alias="range")] = "24h"
) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - RANGES[range_]
    return await groups(db, access.team_id, "session_id", since)


@router.get("/sessions/{session_id}")
async def session(
    session_id: str, access: Reader, container: ContainerDep, db: DbDep, cursor: str | None = None
) -> dict[str, Any]:
    found = await session_detail(db, access.team_id, session_id, cursor)
    # The names of other keys are not for a key to see.
    for item in found["items"]:
        del item["api_key_name"]
    return {**found, "inspect": _page(container, f"sessions?id={session_id}")}


Name = Annotated[str, Field(min_length=1, max_length=40, pattern=r"^[\w.:-]+$")]
Tokens = Annotated[int, Field(ge=0, le=10**12)]


class Record(Strict):
    id: Annotated[str, Field(min_length=1, max_length=200)]
    time: AwareDatetime
    provider: Name
    model: Annotated[str, Field(min_length=1, max_length=120)]
    input_tokens: Tokens
    output_tokens: Tokens
    cost_usd: Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=12)] | None = None


class UsageFile(Strict):
    """Usage that something else measured. `source` and a record's `id` identify it for good."""

    source: Name
    file_name: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^/\\\x00-\x1f]+$")]
    file_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    dry_run: bool = False
    records: Annotated[list[Record], Field(min_length=1, max_length=MOST_RECORDS)]


@router.post("/imported-usage")
async def import_usage(body: UsageFile, access: Importer, db: DbDep) -> dict[str, Any]:
    """Adds records that are not there yet. Never touches the ledger, budgets or limits."""
    latest = datetime.now(UTC) + timedelta(days=1)
    if any(r.time > latest for r in body.records):
        raise bad_request("A record lies in the future", param="records")
    team, u = access.team_id, ImportedUsage
    unique = {r.id: r for r in body.records}
    if body.dry_run:
        known = await db.scalar(
            select(func.count()).where(
                u.team_id == team, u.source == body.source, u.external_id.in_(unique)
            )
        )
        added = len(unique) - (known or 0)
    else:
        # A file sent in parts, or again, stays one entry.
        import_id = await db.scalar(
            insert(UsageImport)
            .values(
                id=uuid4(), team_id=team, api_key_id=access.key.id, source=body.source,
                file_name=body.file_name, file_sha256=body.file_sha256, records=0, duplicates=0,
            )
            .on_conflict_do_update(
                index_elements=["team_id", "source", "file_sha256"],
                set_={"file_name": body.file_name},
            )
            .returning(UsageImport.id)
        )  # fmt: skip
        rows = [
            {
                "id": uuid4(), "team_id": team, "import_id": import_id, "source": body.source,
                "external_id": r.id, "occurred_at": r.time, "provider": r.provider,
                "model": r.model, "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "cost_micro": None if r.cost_usd is None else usd_to_micro(r.cost_usd),
            }
            for r in unique.values()
        ]  # fmt: skip
        new = await db.scalars(
            insert(u).values(rows).on_conflict_do_nothing(
                index_elements=["team_id", "source", "external_id"]
            ).returning(u.id)
        )  # fmt: skip
        added = len(new.all())
        await db.execute(
            update(UsageImport)
            .where(UsageImport.id == import_id)
            .values(
                records=UsageImport.records + added,
                duplicates=UsageImport.duplicates + len(body.records) - added,
            )
        )
    return {
        "added": added,
        "duplicates": len(body.records) - added,
        "dry_run": body.dry_run,
    }


@router.get("/prompts/{name}")
async def prompt(
    name: str, access: PromptReader, db: DbDep, version: int | None = None, label: str | None = None
) -> dict[str, Any]:
    """The text of a published version, for a client that renders it itself. To run a prompt no
    key needs to read it: `relay.prompt` names it."""
    return await by_name(db, access.team_id, name, version, label)
