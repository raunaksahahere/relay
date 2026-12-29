"""A team's policy as a file: export, a preview of what an import would change, and rollback.

The file names models and never holds a credential: `secret://providers/<slug>` says which one is
needed. A section that is left out stays as it is. A section that is there is complete, so what
it does not list is removed.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field, field_serializer, field_validator, model_validator
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.guardrails import MAX_RULES, GuardrailIn
from app.api.dashboard.quotas import BudgetIn, Limit
from app.api.dashboard.routing import Conditions, PolicyFields, RuleIn, RuleWeight, write_rules
from app.api.deps import Configurer, DbDep, TeamAccess, Viewer
from app.core.errors import RelayError, conflict, not_found
from app.core.money import usd_to_micro
from app.models import (
    Budget,
    Guardrail,
    Model,
    ModelPricing,
    PolicyRevision,
    Provider,
    RateLimitPolicy,
    RoutingPolicy,
    RoutingRule,
    Team,
    User,
)
from app.providers.presets import auth_of
from app.repositories.config import bump_config, provider_spec
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/policy", tags=["policy file"])

VERSION: Literal["relay.policy/v1"] = "relay.policy/v1"
KEPT = 100  # revisions of a team

ModelRef = Annotated[str, Field(pattern=r"^[^/]+/.+$", max_length=170)]  # provider/model


class FileRule(Strict):
    model: ModelRef
    weight: RuleWeight = 1
    conditions: Conditions = Conditions()

    @field_serializer("conditions")
    def _given(self, value: Conditions) -> dict[str, Any]:
        return value.stored()


class FileAlias(PolicyFields):
    rules: Annotated[list[FileRule], Field(max_length=50)]

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        self.check_rules([r.model for r in self.rules], [r.weight for r in self.rules])
        return self


class FileBudget(BudgetIn):
    # A budget of one key belongs to that key and stays out of the file.
    api_key_id: Annotated[None, Field(exclude=True)] = None
    enabled: bool = True

    @field_serializer("limit_usd")
    def _plain(self, value: Decimal) -> str:
        return format(value.normalize(), "f")


class FileLimits(Strict):
    """Of the whole team. None is no limit."""

    rpm: Limit | None = None
    tpm: Limit | None = None
    rpm_burst: Limit | None = None
    tpm_burst: Limit | None = None

    @model_validator(mode="after")
    def _bursts(self) -> Self:
        if (self.rpm_burst and not self.rpm) or (self.tpm_burst and not self.tpm):
            raise ValueError("A burst needs a matching per-minute limit")
        return self


class NeededModel(Strict):
    """What the exporting team's model was, so that a different one is not taken for it."""

    model: ModelRef
    kind: Literal["chat", "embedding"]
    dimensions: int | None = None


class NeededCredential(Strict):
    provider: Annotated[str, Field(max_length=40)]
    preset: Annotated[str, Field(max_length=32)] | None = None
    credential: Annotated[str, Field(pattern=r"^secret://providers/[a-z0-9][a-z0-9\-]{0,39}$")]


class Requires(Strict):
    """Checked on import, never created or changed by it."""

    local_only: bool = False
    models: Annotated[list[NeededModel], Field(max_length=5000)] = []
    credentials: Annotated[list[NeededCredential], Field(max_length=500)] = []


class PolicyFile(Strict):
    relay: Literal["relay.policy/v1"]
    requires: Requires = Requires()
    aliases: Annotated[list[FileAlias], Field(max_length=200)] | None = None
    guardrails: Annotated[list[GuardrailIn], Field(max_length=MAX_RULES)] | None = None
    limits: FileLimits | None = None
    budgets: Annotated[list[FileBudget], Field(max_length=500)] | None = None

    @field_validator("aliases", "guardrails", "budgets")
    @classmethod
    def _once(cls, items: list[Any] | None) -> list[Any] | None:
        keys = [_key_of(i) for i in items or []]
        if twice := next((k for k in keys if keys.count(k) > 1), None):
            raise ValueError(f"Listed twice: {twice}")
        return items


def _key_of(item: Any) -> str:
    if isinstance(item, FileAlias):
        return item.alias
    if isinstance(item, GuardrailIn):
        return item.name
    whose = f"project {item.project}" if item.project else "team"
    return f"{item.period}, {whose}{', each end user' if item.per_end_user else ''}"


# --- reading -----------------------------------------------------------------


async def _models(db: AsyncSession, team_id: UUID) -> dict[str, tuple[Model, Provider]]:
    rows = await db.execute(
        select(Model, Provider)
        .join(Provider, Provider.id == Model.provider_id)
        .where(Model.team_id == team_id)
    )
    return {f"{p.slug}/{m.upstream_id}": (m, p) for m, p in rows}


def _keyless(p: Provider) -> bool:
    return p.kind == "mock" or auth_of(p.kind, p.preset, p.auth) == "none"


async def current_file(db: AsyncSession, team_id: UUID) -> PolicyFile:
    models = await _models(db, team_id)
    names = {m.id: ref for ref, (m, _) in models.items()}
    rules: dict[UUID, list[FileRule]] = {}
    for r in await db.scalars(
        select(RoutingRule)
        .join(RoutingPolicy, RoutingPolicy.id == RoutingRule.policy_id)
        .where(RoutingPolicy.team_id == team_id)
        .order_by(RoutingRule.position)
    ):
        rule = {"model": names[r.model_id], "weight": r.weight, "conditions": r.conditions}
        rules.setdefault(r.policy_id, []).append(FileRule.model_validate(rule))
    aliases = [
        FileAlias(
            **{name: getattr(p, name) for name in PolicyFields.model_fields if name != "weights"},
            weights=p.weights,
            rules=rules.get(p.id, []),
        )
        for p in await db.scalars(
            select(RoutingPolicy)
            .where(RoutingPolicy.team_id == team_id)
            .order_by(RoutingPolicy.alias)
        )
    ]
    guardrails = [
        GuardrailIn(**{name: getattr(g, name) for name in GuardrailIn.model_fields})
        for g in await db.scalars(
            select(Guardrail).where(Guardrail.team_id == team_id).order_by(Guardrail.name)
        )
    ]
    limit = await db.scalar(
        select(RateLimitPolicy).where(
            RateLimitPolicy.team_id == team_id, RateLimitPolicy.api_key_id.is_(None)
        )
    )
    budgets = [
        FileBudget(
            name=b.name,
            period=b.period,
            limit_usd=Decimal(b.limit_micro) / 1_000_000,
            project=b.project,
            per_end_user=b.per_end_user,
            warn_percents=b.warn_percents,
            hard_limit=b.hard_limit,
            enabled=b.enabled,
        )
        for b in await db.scalars(
            select(Budget)
            .where(Budget.team_id == team_id, Budget.api_key_id.is_(None))
            .order_by(Budget.project.is_not(None), Budget.project, Budget.period, Budget.id)
        )
    ]
    used = [models[ref] for ref in sorted({r.model for a in aliases for r in a.rules})]
    needed = {p.slug: p for _, p in used if not _keyless(p)}
    return PolicyFile(
        relay=VERSION,
        requires=Requires(
            local_only=bool(await db.scalar(select(Team.local_only).where(Team.id == team_id))),
            models=[
                NeededModel(
                    model=f"{p.slug}/{m.upstream_id}", kind=m.kind,
                    dimensions=m.embedding_dimensions,
                )
                for m, p in used
            ],
            credentials=[
                NeededCredential(
                    provider=slug, preset=p.preset, credential=f"secret://providers/{slug}"
                )
                for slug, p in sorted(needed.items())
            ],
        ),
        aliases=aliases,
        guardrails=guardrails,
        limits=FileLimits(**{n: getattr(limit, n, None) for n in FileLimits.model_fields}),
        budgets=budgets,
    )  # fmt: skip


def dump(file: PolicyFile) -> dict[str, Any]:
    return file.model_dump(mode="json", exclude_none=True)


# --- comparing ---------------------------------------------------------------


def _loosens(section: str, old: dict[str, Any], new: dict[str, Any] | None) -> bool:
    """Whether a change takes a restriction away. Shown, not forbidden: that is the admin's call."""
    if section == "aliases":
        return new is not None and old["local_only"] and not new["local_only"]
    if section == "guardrails":
        return old["mode"] == "enforce" and (new is None or new != old)
    if section == "budgets":
        held = old["enabled"] and old["hard_limit"]
        return held and (
            new is None
            or not (new["enabled"] and new["hard_limit"])
            or Decimal(new["limit_usd"]) > Decimal(old["limit_usd"])
        )
    return any(
        (new or {}).get(name) is None or (new or {})[name] > value
        for name, value in old.items()
        if value is not None and name in ("rpm", "tpm")
    )


def _change(section: str, name: str, old: Any, new: Any) -> dict[str, Any] | None:
    if old == new:
        return None
    fields = {}
    if old is not None and new is not None:
        fields = {
            key: {"from": old.get(key), "to": new.get(key)}
            for key in {**old, **new}
            if old.get(key) != new.get(key)
        }
    return {
        "section": section,
        "name": name,
        "change": "add" if old is None else "remove" if new is None else "update",
        "fields": fields,
        "loosens": old is not None and _loosens(section, old, new),
    }


def compare(now: PolicyFile, then: PolicyFile) -> list[dict[str, Any]]:
    changes = []
    for section in ("aliases", "guardrails", "budgets"):
        if getattr(then, section) is None:
            continue
        old, new = (
            {_key_of(i): i.model_dump(mode="json") for i in getattr(f, section) or []}
            for f in (now, then)
        )
        changes += [_change(section, k, old.get(k), new.get(k)) for k in {**old, **new}]
    if then.limits is not None:
        old_limits = (now.limits or FileLimits()).model_dump()
        changes.append(_change("limits", "team", old_limits, then.limits.model_dump()))
    return [c for c in changes if c is not None]


async def _check(db: AsyncSession, team: Team, file: PolicyFile) -> tuple[list[str], list[str]]:
    """What stops an import, and what an administrator should know before it."""
    problems, warnings = [], []
    models = await _models(db, team.id)
    priced = set(await db.scalars(select(ModelPricing.model_id).where(
        ModelPricing.model_id.in_([m.id for m, _ in models.values()]),
        ModelPricing.effective_from <= func.now(),
    )))  # fmt: skip
    if file.requires.local_only and not team.local_only:
        problems.append(
            "The file comes from a team that uses local models only, and this team does not. "
            "Turn that on in the settings first, or remove requires.local_only from the file"
        )
    needed = {n.model: n for n in file.requires.models}
    keys: set[str] = set()
    for ref in sorted({r.model for a in file.aliases or [] for r in a.rules}):
        if ref not in models:
            problems.append(f"{ref} is not configured here. Add the provider and the model first")
            continue
        model, provider = models[ref]
        want = needed.get(ref)
        if want and (want.kind, want.dimensions) != (model.kind, model.embedding_dimensions):
            problems.append(
                f"{ref} is not the same here: the file expects {_shape(want.kind, want.dimensions)}"
                f", this one is {_shape(model.kind, model.embedding_dimensions)}"
            )
        if not provider_spec(provider).configured:
            keys.add(provider.slug)
        elif not (model.enabled and provider.enabled):
            warnings.append(f"{ref} is turned off, so it gets no requests")
        if model.id not in priced:
            warnings.append(f"{ref} has no price, so it gets no requests")
    warnings += [f"{slug} has no credential: enter secret://providers/{slug}" for slug in keys]
    if file.aliases is not None and all(a.alias != "relay/auto" for a in file.aliases):
        problems.append("relay/auto is the default alias and has to be in the file")
    return problems, sorted(warnings)


def _shape(kind: str, dimensions: int | None) -> str:
    return f"{kind} with {dimensions} dimensions" if dimensions else kind


async def _survey(
    db: AsyncSession, team: Team, file: PolicyFile
) -> tuple[PolicyFile, dict[str, Any]]:
    now = await current_file(db, team.id)
    problems, warnings = await _check(db, team, file)
    changes = compare(now, file)
    kept = await db.scalar(
        select(func.count()).where(Budget.team_id == team.id, Budget.api_key_id.is_not(None))
    )
    if kept and file.budgets is not None:
        warnings.append(f"{kept} budget(s) of single keys are not part of the file and stay")
    return now, {
        "base_version": team.config_version,
        "changes": changes,
        "problems": problems,
        "warnings": warnings,
    }


# --- writing -----------------------------------------------------------------


async def _sync(
    db: AsyncSession, table: Any, rows: dict[str, Any], wanted: dict[str, dict[str, Any]],
    team_id: UUID,
) -> dict[str, UUID]:  # fmt: skip
    """Makes the rows be the wanted ones. An existing row keeps its ID, and a budget with it
    what is reserved."""
    if gone := [row.id for key, row in rows.items() if key not in wanted]:
        await db.execute(delete(table).where(table.id.in_(gone)))
    ids = {}
    for key, values in wanted.items():
        row = rows.get(key)
        ids[key] = row.id if row else uuid4()
        if row:
            await db.execute(update(table).where(table.id == row.id).values(**values))
        else:
            await db.execute(insert(table).values(id=ids[key], team_id=team_id, **values))
    return ids


async def _write(db: AsyncSession, team_id: UUID, file: PolicyFile) -> None:
    async def rows(table: Any, key: Callable[[Any], str], *where: Any) -> dict[str, Any]:
        found = await db.scalars(select(table).where(table.team_id == team_id, *where))
        return {key(r): r for r in found}

    if file.aliases is not None:
        models = {ref: m.id for ref, (m, _) in (await _models(db, team_id)).items()}
        ids = await _sync(
            db, RoutingPolicy, await rows(RoutingPolicy, lambda p: p.alias),
            {a.alias: a.model_dump(exclude={"rules"}) for a in file.aliases}, team_id,
        )  # fmt: skip
        for a in file.aliases:
            rules = [
                RuleIn(model_id=models[r.model], weight=r.weight, conditions=r.conditions)
                for r in a.rules
            ]
            await write_rules(db, ids[a.alias], rules)
    if file.guardrails is not None:
        await _sync(
            db, Guardrail, await rows(Guardrail, lambda g: g.name),
            {g.name: g.model_dump() for g in file.guardrails}, team_id,
        )  # fmt: skip
    if file.budgets is not None:
        wanted = {
            _key_of(b): b.model_dump(exclude={"limit_usd"})
            | {"limit_micro": usd_to_micro(b.limit_usd)}
            for b in file.budgets
        }
        existing = await rows(Budget, _key_of, Budget.api_key_id.is_(None))
        await _sync(db, Budget, existing, wanted, team_id)
    if file.limits is not None:
        limits = file.limits.model_dump()
        given = {"team": limits} if file.limits.rpm or file.limits.tpm else {}
        team_wide = RateLimitPolicy.api_key_id.is_(None)
        existing = await rows(RateLimitPolicy, lambda _: "team", team_wide)
        await _sync(db, RateLimitPolicy, existing, given, team_id)


async def _remember(
    db: AsyncSession, access: TeamAccess, document: dict[str, Any], note: str
) -> int:
    """Keeps a state that can be returned to. One that is already the latest is not repeated."""
    latest = (
        await db.execute(
            select(PolicyRevision.number, PolicyRevision.document)
            .where(PolicyRevision.team_id == access.team_id)
            .order_by(PolicyRevision.number.desc())
            .limit(1)
        )
    ).one_or_none()
    if latest and latest.document == document:
        return int(latest.number)
    number = latest.number + 1 if latest else 1
    await db.execute(
        insert(PolicyRevision).values(
            id=uuid4(), team_id=access.team_id, number=number, document=document, note=note,
            created_by=access.user.id,
        )
    )  # fmt: skip
    await db.execute(
        delete(PolicyRevision).where(
            PolicyRevision.team_id == access.team_id, PolicyRevision.number <= number - KEPT
        )
    )
    return number


class PreviewIn(Strict):
    document: PolicyFile


class ApplyIn(Strict):
    document: PolicyFile
    # From the preview. If anything changed since, what would be applied is not what was shown.
    base_version: int
    note: Annotated[str, Field(max_length=300)] = ""


@router.get("")
async def export_policy(access: Viewer, db: DbDep) -> dict[str, Any]:
    return dump(await current_file(db, access.team_id))


@router.post("/preview")
async def preview_import(body: PreviewIn, access: Viewer, db: DbDep) -> dict[str, Any]:
    """What applying the file would change. Changes nothing."""
    team = await db.get_one(Team, access.team_id)
    return (await _survey(db, team, body.document))[1]


@router.post("/apply")
async def apply_policy(body: ApplyIn, access: Configurer, db: DbDep) -> dict[str, Any]:
    # Every configuration change ends by updating this row, so versions are compared safely.
    team = await db.scalar(
        select(Team)
        .where(Team.id == access.team_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if team is None:
        raise not_found("Team")
    if team.config_version != body.base_version:
        raise conflict(
            "The configuration changed after the preview. Look at the changes again",
            "configuration_changed",
        )
    before, found = await _survey(db, team, body.document)
    if found["problems"]:
        raise RelayError(
            422, "policy_not_applicable", "; ".join(found["problems"]),
            details={"problems": found["problems"]},
        )  # fmt: skip
    if not found["changes"]:
        return {"revision": None, "changes": 0}
    await _remember(db, access, dump(before), "Before the next import")
    await _write(db, access.team_id, body.document)
    db.expire_all()
    number = await _remember(db, access, dump(await current_file(db, access.team_id)), body.note)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "policy.applied", "policy_file", number, access.ip,
        note=body.note, changes=len(found["changes"]),
        loosened=[f"{c['section']}: {c['name']}" for c in found["changes"] if c["loosens"]][:20],
    )  # fmt: skip
    return {"revision": number, "changes": len(found["changes"])}


@router.get("/revisions")
async def list_revisions(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(PolicyRevision.number, PolicyRevision.note, PolicyRevision.created_at, User.name)
        .outerjoin(User, User.id == PolicyRevision.created_by)
        .where(PolicyRevision.team_id == access.team_id)
        .order_by(PolicyRevision.number.desc())
    )
    return [
        {"number": r.number, "note": r.note, "created_at": r.created_at, "created_by": r.name}
        for r in rows
    ]


@router.get("/revisions/{number}")
async def revision(number: int, access: Viewer, db: DbDep) -> dict[str, Any]:
    """An earlier state as a file. To return to it, preview and apply it."""
    document: dict[str, Any] | None = await db.scalar(
        select(PolicyRevision.document).where(
            PolicyRevision.team_id == access.team_id, PolicyRevision.number == number
        )
    )
    if document is None:
        raise not_found("Revision")
    return document
