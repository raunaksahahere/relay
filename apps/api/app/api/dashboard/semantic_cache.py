"""The semantic cache: what a team allows, what it did, and how to stop and empty it."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from pydantic import Field
from sqlalchemy import Float, and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.caching.semantic_cache import SemanticStore
from app.core.container import Container
from app.core.errors import bad_request, conflict, needs_rust, not_found
from app.models import GatewayRequest, Model, Provider, RoutingPolicy, SemanticCache, UsageLedger
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/semantic-caches", tags=["cache"])

R, S = GatewayRequest, SemanticCache
Term = Annotated[str, Field(min_length=2, max_length=60)]
Mode = Literal["off", "observe", "serve"]
Scope = Literal["key", "project", "team"]
_WIDTH = {"key": 0, "project": 1, "team": 2}
# With no wrong answer among n, the true rate is below 3/n with 95% confidence.
ENOUGH = 100


class Settings(Strict):
    embedding_model_id: UUID | None = None
    mode: Mode | None = None
    scope: Scope | None = None
    threshold: Annotated[float, Field(ge=0.8, le=1)] | None = None
    margin: Annotated[float, Field(ge=0, le=0.2)] | None = None
    ttl_seconds: Annotated[int, Field(ge=60, le=86_400)] | None = None
    max_entries: Annotated[int, Field(ge=1, le=10_000)] | None = None
    deadline_ms: Annotated[int, Field(ge=20, le=5_000)] | None = None
    # Both questions have to name the same things. Without it only their similarity tells
    # one medicine from another, so it can be turned off for observing only.
    same_subject: bool | None = None
    protected_terms: Annotated[list[Term], Field(max_length=200)] | None = None
    # That these answers may be given to other questions than the ones they were written for.
    confirm: bool = False


class NewCache(Settings):
    alias: Annotated[str, Field(max_length=80)]


class Purge(Strict):
    """Only what this key, project or end user brought in. By default everything."""

    api_key_id: UUID | None = None
    project: Annotated[str, Field(max_length=60)] = ""
    end_user: Annotated[str, Field(max_length=256)] = ""


async def _usable(db: AsyncSession, team_id: UUID, model_id: UUID) -> None:
    kind = await db.scalar(select(Model.kind).where(Model.id == model_id, Model.team_id == team_id))
    if kind != "embedding":
        raise bad_request("Choose an embedding model of this team", param="embedding_model_id")


async def _found(db: AsyncSession, access: TeamAccess, cache_id: UUID) -> SemanticCache:
    row = await db.scalar(
        select(S).where(S.id == cache_id, S.team_id == access.team_id).with_for_update()
    )
    if row is None:
        raise not_found("Semantic cache")
    return row


def _apply(row: SemanticCache, body: Settings, user_id: UUID) -> None:
    """Sets what was given. What makes wrong answers more likely ends serving until someone
    has confirmed it again, and starts the evidence over."""
    given = body.model_dump(exclude_none=True, exclude={"confirm", "alias"})
    guarded = ("embedding_model_id", "threshold", "margin", "scope", "same_subject")
    before = {k: getattr(row, k) for k in guarded}
    terms = {t.lower() for t in row.protected_terms or []}
    for name, value in given.items():
        setattr(row, name, value)
    riskier = (
        row.embedding_model_id != before["embedding_model_id"]
        or row.threshold < before["threshold"]
        or row.margin < before["margin"]
        or _WIDTH[row.scope] > _WIDTH[before["scope"]]
        or (before["same_subject"] and not row.same_subject)
        or bool(terms - {t.lower() for t in row.protected_terms})
    )
    if riskier:
        row.evidence_since = datetime.now(UTC)
        row.confirmed_at = row.confirmed_by = None
    if row.mode == "serve" and not row.same_subject:
        if given.get("mode") == "serve" or body.confirm:
            raise bad_request(
                "Without comparing the subject words, answers can only be observed, not served",
                param="same_subject",
            )
        row.mode = "observe"
    if row.mode != "serve":
        row.confirmed_at = row.confirmed_by = None
    elif row.confirmed_at is None:
        if body.confirm:
            row.confirmed_at, row.confirmed_by = datetime.now(UTC), user_id
        elif given.get("mode") == "serve":
            raise bad_request(
                "Serving answers to similar questions has to be confirmed", param="confirm"
            )
        else:
            row.mode = "observe"


async def _statistics(db: AsyncSession, team_id: UUID, days: int) -> dict[UUID | None, Any]:
    """By rule, over requests that are still in the log. Money comes from the ledger."""
    since = datetime.now(UTC) - timedelta(days=days)
    window = (R.team_id == team_id, R.created_at >= since, R.semantic_status.is_not(None))
    found: dict[UUID | None, dict[str, Any]] = {}

    def of(rule: UUID | None) -> dict[str, Any]:
        return found.setdefault(rule, {"asked": 0, "results": {}, "reasons": [], "saved_micro": 0,
            "would_have_saved_micro": 0, "lookup_micro": 0, "unknown_lookup_micro": 0,
            "lookups": 0})  # fmt: skip

    rows = await db.execute(
        select(
            R.semantic_cache_id, R.semantic_status, R.semantic_reason, func.count(),
            func.sum(R.semantic_saved_micro),
        ).where(*window).group_by(R.semantic_cache_id, R.semantic_status, R.semantic_reason)
        .order_by(func.count().desc())
    )  # fmt: skip
    for rule, status, reason, n, saved in rows:
        entry = of(rule)
        entry["asked"] += n
        entry["results"][status] = entry["results"].get(status, 0) + n
        if reason:
            entry["reasons"].append({"result": status, "reason": reason, "requests": n})
        if status in ("hit", "would_hit"):
            name = "saved_micro" if status == "hit" else "would_have_saved_micro"
            entry[name] += int(saved)
    charges = await db.execute(
        select(
            R.semantic_cache_id, func.count(), func.sum(UsageLedger.cost_micro),
            func.coalesce(
                func.sum(UsageLedger.cost_micro).filter(UsageLedger.cost_status == "unknown"), 0
            ),
        )
        .join(R, and_(R.id == UsageLedger.request_id, UsageLedger.attempt_no == 0))
        .where(UsageLedger.team_id == team_id, *window)
        .group_by(R.semantic_cache_id)
    )  # fmt: skip
    for rule, n, cost, unknown in charges:
        of(rule).update(lookups=n, lookup_micro=int(cost), unknown_lookup_micro=int(unknown))
    for entry in found.values():
        entry["net_micro"] = entry["saved_micro"] - entry["lookup_micro"]
        # What serving every match would have come to, and the share of lookups that has to match
        # to pay for all of them. None: nothing matched, so nobody knows what a match is worth.
        worth = entry["saved_micro"] + entry["would_have_saved_micro"]
        matches = sum(entry["results"].get(r, 0) for r in ("hit", "would_hit"))
        entry["net_if_served_micro"] = worth - entry["lookup_micro"]
        entry["match_rate"] = matches / entry["lookups"] if entry["lookups"] else None
        entry["break_even_rate"] = (
            (entry["lookup_micro"] / entry["lookups"]) / (worth / matches)
            if worth and entry["lookups"]
            else None
        )
    return found


async def _evidence(db: AsyncSession, row: SemanticCache) -> dict[str, Any]:
    """What observing has shown about the settings as they are now."""
    counts = (
        await db.execute(
            select(
                func.count(),
                func.count().filter(R.semantic_status == "would_hit"),
                func.count().filter(R.semantic_agreed.is_(True)),
                func.count().filter(R.semantic_agreed.is_(False)),
                func.min(R.semantic_similarity.cast(Float)).filter(
                    R.semantic_status == "would_hit"
                ),
            ).where(
                R.team_id == row.team_id, R.semantic_cache_id == row.id,
                R.created_at >= row.evidence_since,
                R.semantic_status.in_(("miss", "abstain", "would_hit")),
            )
        )
    ).one()  # fmt: skip
    looked, matches, same, other, lowest = counts
    return {
        "since": row.evidence_since,
        "lookups": looked,
        "matches": matches,
        # The words of both answers were the same, or were not. Different words are no error
        # and the same words are no proof.
        "same_words": same,
        "different_words": other,
        "lowest_similarity": lowest,
        "enough": matches >= ENOUGH,
        "needed": ENOUGH,
        "quality": "not_measured",
    }


def _shown(row: SemanticCache, model: str) -> dict[str, Any]:
    fields = ("id", "alias", "mode", "embedding_model_id", "scope", "threshold", "margin",
              "ttl_seconds", "max_entries", "deadline_ms", "same_subject", "protected_terms",
              "confirmed_at")  # fmt: skip
    return {f: getattr(row, f) for f in fields} | {"embedding_model": model}


async def overview(
    db: AsyncSession, container: Container, team_id: UUID, days: int
) -> dict[str, Any]:
    store = SemanticStore(container.redis)
    rows = (
        await db.execute(
            select(S, Provider.slug + "/" + Model.upstream_id)
            .join(Model, Model.id == S.embedding_model_id)
            .join(Provider, Provider.id == Model.provider_id)
            .where(S.team_id == team_id)
            .order_by(S.alias)
        )
    ).all()
    found = await _statistics(db, team_id, days)
    return {
        "available": container.settings.gateway_engine == "rust",
        "days": days,
        "items": [
            _shown(row, model)
            | {
                "entries": await store.entries(row.id),
                "statistics": found.get(row.id),
                "evidence": await _evidence(db, row),
            }
            for row, model in rows
        ],
        # Requests that asked for it where nothing was allowed.
        "without_settings": found.get(None),
    }


@router.get("")
async def list_caches(
    access: Viewer, container: ContainerDep, db: DbDep,
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> dict[str, Any]:  # fmt: skip
    return await overview(db, container, access.team_id, days)


@router.post("", status_code=201)
async def create_cache(
    body: NewCache, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    if container.settings.gateway_engine != "rust":
        raise needs_rust("The semantic cache")
    if body.embedding_model_id is None:
        raise bad_request("Choose the model that embeds questions", param="embedding_model_id")
    await _usable(db, access.team_id, body.embedding_model_id)
    known = select(RoutingPolicy.id).where(
        RoutingPolicy.team_id == access.team_id, RoutingPolicy.alias == body.alias
    )
    if await db.scalar(known) is None:
        raise bad_request("There is no routing policy with this alias", param="alias")
    if await db.scalar(select(S.id).where(S.team_id == access.team_id, S.alias == body.alias)):
        raise conflict("This alias already has a semantic cache")
    row = SemanticCache(
        id=uuid4(), team_id=access.team_id, alias=body.alias, mode="off", scope="key",
        embedding_model_id=body.embedding_model_id, threshold=0.95, margin=0.02, same_subject=True,
        protected_terms=[], evidence_since=datetime.now(UTC),
    )  # fmt: skip
    _apply(row, body, access.user.id)
    db.add(row)
    await db.flush()
    await SemanticStore(container.redis).open(row.id)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "semantic_cache.created", "semantic_cache", row.id,
        access.ip, alias=row.alias, mode=row.mode, scope=row.scope, threshold=row.threshold,
    )  # fmt: skip
    return {"id": row.id, "mode": row.mode}


@router.post("/stop")
async def stop_all(access: Configurer, container: ContainerDep, db: DbDep) -> dict[str, int]:
    """Turns all of them off from the next request on, and removes what they stored."""
    rows = list(await db.scalars(update(S).where(S.team_id == access.team_id)
        .values(mode="off", confirmed_at=None, confirmed_by=None).returning(S.id)))  # fmt: skip
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "semantic_cache.stopped", "team", access.team_id, access.ip
    )
    await db.commit()  # first, so that no new request fills what is emptied
    store = SemanticStore(container.redis)
    return {"removed": sum([await store.purge(rule) for rule in rows])}


@router.patch("/{cache_id}")
async def change_cache(
    cache_id: UUID, body: Settings, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    row = await _found(db, access, cache_id)
    if body.embedding_model_id is not None:
        await _usable(db, access.team_id, body.embedding_model_id)
    if body.mode in ("observe", "serve") and container.settings.gateway_engine != "rust":
        raise needs_rust("The semantic cache")
    _apply(row, body, access.user.id)
    await bump_config(db, access.team_id)
    changes = body.model_dump(mode="json", exclude_none=True, exclude={"protected_terms"})
    await audit(
        db, access.team_id, access.user, "semantic_cache.updated", "semantic_cache", row.id,
        access.ip, alias=row.alias, **(changes | {"mode": row.mode}),
    )  # fmt: skip
    if row.mode == "off":
        await db.commit()
        await SemanticStore(container.redis).purge(cache_id)
    return {"id": cache_id, "mode": row.mode}


@router.post("/{cache_id}/purge")
async def purge_cache(
    cache_id: UUID, body: Purge, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, int]:
    row = await _found(db, access, cache_id)
    end_user = container.secrets.end_user(access.team_id, body.end_user) if body.end_user else ""
    if not (body.api_key_id or body.project or end_user):
        await bump_config(db, access.team_id)  # out of reach at once, also for requests in flight
    await audit(
        db, access.team_id, access.user, "semantic_cache.purged", "semantic_cache", row.id,
        access.ip, api_key_id=str(body.api_key_id or ""), project=body.project,
        end_user=bool(body.end_user),
    )  # fmt: skip
    await db.commit()
    removed = await SemanticStore(container.redis).purge(
        cache_id, key=body.api_key_id, project=body.project, end_user=end_user
    )
    return {"removed": removed}


@router.delete("/{cache_id}", status_code=204)
async def delete_cache(
    cache_id: UUID, access: Configurer, container: ContainerDep, db: DbDep
) -> None:
    row = await _found(db, access, cache_id)
    await audit(
        db, access.team_id, access.user, "semantic_cache.deleted", "semantic_cache", row.id,
        access.ip, alias=row.alias,
    )  # fmt: skip
    store = SemanticStore(container.redis)
    # Once before as well: if Redis is away, the row stays and this can be repeated.
    await store.purge(cache_id)
    await db.delete(row)
    await bump_config(db, access.team_id)
    await db.commit()
    await store.purge(cache_id)
