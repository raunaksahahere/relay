"""Rules about what may go to a model and what may come back. The gateway applies them
(guardrails.rs) and reads the settings written here."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field, StringConstraints, TypeAdapter, model_validator
from sqlalchemy import column, func, insert, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.auth import Name
from app.api.deps import Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.core.errors import conflict, needs_rust, not_found
from app.models import GatewayRequest, Guardrail
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/guardrails", tags=["guardrails"])

Kind = Literal["patterns", "words", "tools", "content"]
Pattern = Literal["email", "phone", "card", "iban", "us_ssn", "ip_address", "secret"]
Word = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
ToolName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_\-]{1,128}$")]
DAYS = 7
# Every rule of a team is compiled and kept by each gateway. A list of 200 long words takes
# about 3 MiB, so this bounds a team to some 64 MiB.
MAX_RULES = 20


class Patterns(Strict):
    patterns: Annotated[list[Pattern], Field(min_length=1, max_length=20)]


class Words(Strict):
    words: Annotated[list[Word], Field(min_length=1, max_length=200)]


class Tools(Strict):
    # Empty: no tool at all.
    allowed: Annotated[list[ToolName], Field(max_length=200)]


class Content(Strict):
    max_characters: Annotated[int, Field(ge=1, le=100_000_000)] | None = None
    # False refuses them.
    links: bool | None = None
    images: bool | None = None

    @model_validator(mode="after")
    def _something(self) -> Self:
        if self.max_characters is None and self.links is not False and self.images is not False:
            raise ValueError("Set a length, or refuse links or images")
        return self


SETTINGS: dict[str, TypeAdapter[Any]] = {
    "patterns": TypeAdapter(Patterns),
    "words": TypeAdapter(Words),
    "tools": TypeAdapter(Tools),
    "content": TypeAdapter(Content),
}


class Rule(Strict):
    kind: Kind
    action: Literal["flag", "redact", "block"]
    settings: dict[str, Any]

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.action == "redact" and self.kind not in ("patterns", "words"):
            raise ValueError("Only patterns and words can be redacted")
        read = SETTINGS[self.kind].validate_python(self.settings)
        self.settings = read.model_dump(exclude_none=True)
        return self


class GuardrailIn(Rule):
    name: Name
    stage: Literal["input", "output", "both"] = "both"
    mode: Literal["off", "preview", "enforce"] = "preview"


class TryIn(Rule):
    kind: Literal["patterns", "words", "content"]
    sample: Annotated[str, Field(max_length=20_000)]


def _json(g: Guardrail, seen: dict[str, dict[str, int]]) -> dict[str, Any]:
    return {
        "id": g.id,
        "name": g.name,
        "kind": g.kind,
        "stage": g.stage,
        "action": g.action,
        "mode": g.mode,
        "settings": g.settings,
        "updated_at": g.updated_at,
        # Requests of the last days by outcome.
        "seen": seen.get(g.name, {}),
    }


@router.get("")
async def list_guardrails(access: Viewer, db: DbDep) -> dict[str, Any]:
    rows = list(
        await db.scalars(
            select(Guardrail)
            .where(Guardrail.team_id == access.team_id)
            .order_by(Guardrail.created_at, Guardrail.id)
        )
    )
    found = func.jsonb_array_elements(GatewayRequest.guardrails).table_valued(
        column("value", JSONB), name="found"
    )
    rule, outcome = found.c.value["rule"].astext, found.c.value["outcome"].astext
    seen: dict[str, dict[str, int]] = {}
    if rows:
        for name, what, times in await db.execute(
            select(rule, outcome, func.count(GatewayRequest.id.distinct()))
            .select_from(GatewayRequest)
            .join(found, true())
            .where(
                GatewayRequest.team_id == access.team_id,
                GatewayRequest.created_at > datetime.now(UTC) - timedelta(days=DAYS),
            )
            .group_by(rule, outcome)
        ):
            seen.setdefault(name, {})[what] = times
    return {"days": DAYS, "rules": [_json(g, seen) for g in rows]}


async def _free(db: AsyncSession, access: TeamAccess, name: str) -> None:
    if await db.scalar(
        select(Guardrail.id).where(Guardrail.team_id == access.team_id, Guardrail.name == name)
    ):
        raise conflict(f"A rule named {name} already exists", "name_exists")


@router.post("", status_code=201)
async def create_guardrail(body: GuardrailIn, access: Configurer, db: DbDep) -> dict[str, UUID]:
    await _free(db, access, body.name)
    rule_id = uuid4()
    await db.execute(
        insert(Guardrail).values(id=rule_id, team_id=access.team_id, **body.model_dump())
    )
    await bump_config(db, access.team_id)  # also makes rules created at once wait their turn
    count = select(func.count()).select_from(Guardrail).where(Guardrail.team_id == access.team_id)
    if (await db.scalar(count) or 0) > MAX_RULES:
        raise conflict(f"A team has at most {MAX_RULES} rules", "too_many_rules")
    await audit(
        db, access.team_id, access.user, "guardrail.created", "guardrail", body.name, access.ip,
        kind=body.kind, effect=body.action, mode=body.mode,
    )  # fmt: skip
    return {"id": rule_id}


async def _rule(db: AsyncSession, access: TeamAccess, rule_id: UUID) -> Guardrail:
    row = await db.scalar(
        select(Guardrail)
        .where(Guardrail.id == rule_id, Guardrail.team_id == access.team_id)
        .with_for_update()
    )
    if row is None:
        raise not_found("Guardrail")
    return row


@router.put("/{rule_id}")
async def update_guardrail(
    rule_id: UUID, body: GuardrailIn, access: Configurer, db: DbDep
) -> dict[str, bool]:
    row = await _rule(db, access, rule_id)
    if body.name != row.name:
        await _free(db, access, body.name)
    old = row.mode
    for name, value in body.model_dump().items():
        setattr(row, name, value)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "guardrail.updated", "guardrail", body.name, access.ip,
        kind=body.kind, effect=body.action, old_mode=old, mode=body.mode,
    )  # fmt: skip
    return {"ok": True}


@router.delete("/{rule_id}", status_code=204)
async def delete_guardrail(rule_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _rule(db, access, rule_id)
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "guardrail.deleted", "guardrail", row.name, access.ip
    )


@router.post("/try")
async def try_guardrail(body: TryIn, access: Viewer, container: ContainerDep) -> dict[str, Any]:
    """What an unsaved rule finds in a sample. The sample is neither stored nor logged."""
    if container.inference is None:
        raise needs_rust("Trying a guardrail")
    question = body.model_dump(mode="json")
    answer: dict[str, Any] = await container.inference.ask(
        "guardrails/try", access.team_id, access.user.id, question
    )
    return answer
