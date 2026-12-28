"""Prompt templates: drafts, versions, labels and splits.

Developers write drafts and publish versions, which changes nothing for anybody. What a label such
as `production` points to is configuration, so moving it takes an administrator.
"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Path, Query
from pydantic import Field
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Configurer, ContainerDep, DbDep, PlaygroundUser, TeamAccess, Viewer
from app.core.errors import RelayError, bad_request, conflict, needs_rust, not_found
from app.models import Prompt, PromptLabel, PromptVersion, User
from app.repositories.config import bump_config
from app.schemas.chat import Strict
from app.services import prompts as service
from app.services.audit import audit
from app.services.prompts import LABEL, NAME, Content

router = APIRouter(prefix="/api/teams/{team_id}/prompts", tags=["prompts"])

PromptName = Annotated[str, Field(pattern=NAME)]
LabelName = Annotated[str, Path(pattern=LABEL)]
VersionNo = Annotated[int, Field(ge=1, le=1_000_000)]


class CreateIn(Strict):
    name: PromptName
    description: Annotated[str, Field(max_length=300)] = ""
    draft: Content


class ChangeIn(Strict):
    description: Annotated[str, Field(max_length=300)] | None = None
    archived: bool | None = None


class DraftIn(Strict):
    content: Content
    revision: int  # the one that was edited


class PublishIn(Strict):
    revision: int
    note: Annotated[str, Field(max_length=300)] = ""


class CloneIn(Strict):
    name: PromptName
    version: VersionNo | None = None  # the draft or, without one, the latest version


class SplitIn(Strict):
    candidate_version: VersionNo
    percent: Annotated[int, Field(ge=1, le=99)]


class LabelIn(Strict):
    version: VersionNo
    split: SplitIn | None = None


class PreviewIn(Strict):
    content: Content
    variables: dict[str, Any] = {}


class SidesIn(Strict):
    end_users: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=256)]],
        Field(min_length=1, max_length=20),
    ]


async def find(db: AsyncSession, team_id: UUID, prompt_id: UUID, *, lock: bool = False) -> Prompt:
    query = select(Prompt).where(Prompt.id == prompt_id, Prompt.team_id == team_id)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise not_found("Prompt")
    return row


async def content_of(db: AsyncSession, prompt_id: UUID, version: int) -> dict[str, Any]:
    v = PromptVersion
    found = await db.scalar(select(v.content).where(v.prompt_id == prompt_id, v.version == version))
    if found is None:
        raise not_found("Version")
    return dict(found)


def _label(row: PromptLabel) -> dict[str, Any]:
    split = None
    if row.candidate_version is not None:
        split = {
            "candidate_version": row.candidate_version,
            "percent": row.candidate_percent,
            "started_at": row.split_started_at,
        }
    return {
        "label": row.label,
        "version": row.version,
        "previous_version": row.previous_version,
        "updated_at": row.updated_at,
        "split": split,
    }


def _summary(p: Prompt, labels: list[PromptLabel]) -> dict[str, Any]:
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "latest_version": p.latest_version,
        "has_draft": p.draft is not None,
        "archived": p.archived_at is not None,
        "updated_at": p.updated_at,
        "labels": [_label(row) for row in labels if row.prompt_id == p.id],
    }


async def _labels(db: AsyncSession, *prompt_ids: UUID) -> list[PromptLabel]:
    row = PromptLabel
    query = select(row).where(row.prompt_id.in_(prompt_ids)).order_by(row.label)
    return list(await db.scalars(query))


@router.get("")
async def list_prompts(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    rows = list(
        await db.scalars(
            select(Prompt).where(Prompt.team_id == access.team_id).order_by(Prompt.name)
        )
    )
    labels = await _labels(db, *(p.id for p in rows))
    return [_summary(p, labels) for p in rows]


async def _create(
    db: AsyncSession, access: TeamAccess, name: str, description: str, draft: dict[str, Any]
) -> UUID:
    taken = select(Prompt.id).where(Prompt.team_id == access.team_id, Prompt.name == name)
    if await db.scalar(taken):
        raise conflict(f"There is a prompt named {name} already", "prompt_exists")
    prompt_id = uuid4()
    await db.execute(
        insert(Prompt).values(
            id=prompt_id, team_id=access.team_id, name=name, description=description,
            draft=draft, draft_revision=1, created_by=access.user.id,
        )
    )  # fmt: skip
    await bump_config(db, access.team_id)
    await audit(db, access.team_id, access.user, "prompt.created", "prompt", name, access.ip)
    return prompt_id


@router.post("", status_code=201)
async def create(body: CreateIn, access: PlaygroundUser, db: DbDep) -> dict[str, UUID]:
    draft = body.draft.stored()
    return {"id": await _create(db, access, body.name, body.description, draft)}


@router.post("/preview")
async def preview(body: PreviewIn, access: PlaygroundUser, container: ContainerDep) -> Any:
    """The messages a request would get. Rendered by the gateway, kept by nobody."""
    if container.inference is None:
        raise needs_rust("Prompt templates")
    question = {"content": body.content.stored(), "cases": [body.variables]}
    found = await container.inference.ask(
        "prompts/preview", access.team_id, access.user.id, question
    )
    return found["cases"][0]


@router.get("/{prompt_id}")
async def detail(prompt_id: UUID, access: Viewer, db: DbDep) -> dict[str, Any]:
    p = await find(db, access.team_id, prompt_id)
    v = PromptVersion
    versions = await db.execute(
        select(v.version, v.note, v.created_at, User.name.label("author"))
        .outerjoin(User, User.id == v.created_by)
        .where(v.prompt_id == p.id)
        .order_by(v.version.desc())
    )
    return {
        **_summary(p, await _labels(db, p.id)),
        "draft": p.draft,
        "draft_revision": p.draft_revision,
        "versions": [row._asdict() for row in versions],
    }


@router.patch("/{prompt_id}", status_code=204)
async def change(prompt_id: UUID, body: ChangeIn, access: Configurer, db: DbDep) -> None:
    p = await find(db, access.team_id, prompt_id, lock=True)
    if body.description is not None:
        p.description = body.description
    if body.archived is not None and body.archived != (p.archived_at is not None):
        p.archived_at = datetime.now(UTC) if body.archived else None
        await bump_config(db, access.team_id)
        action = "prompt.archived" if body.archived else "prompt.restored"
        await audit(db, access.team_id, access.user, action, "prompt", p.name, access.ip)


@router.put("/{prompt_id}/draft")
async def save_draft(
    prompt_id: UUID, body: DraftIn, access: PlaygroundUser, db: DbDep
) -> dict[str, int]:
    p = await find(db, access.team_id, prompt_id, lock=True)
    _same_revision(p, body.revision)
    p.draft, p.draft_revision = body.content.stored(), p.draft_revision + 1
    return {"revision": p.draft_revision}


def _same_revision(p: Prompt, revision: int) -> None:
    if p.archived_at is not None:
        raise conflict("This prompt is archived", "prompt_archived")
    if p.draft_revision != revision:
        raise conflict("Somebody else changed this draft. Reload it first.", "draft_changed")


@router.post("/{prompt_id}/versions", status_code=201)
async def publish(
    prompt_id: UUID, body: PublishIn, access: PlaygroundUser, db: DbDep
) -> dict[str, int]:
    """Turns the draft into the next version. Nobody gets it until they ask for it."""
    p = await find(db, access.team_id, prompt_id, lock=True)
    _same_revision(p, body.revision)
    if p.draft is None:
        raise conflict("There is no draft to publish", "no_draft")
    if p.latest_version and await content_of(db, p.id, p.latest_version) == p.draft:
        raise conflict(f"The draft is the same as version {p.latest_version}", "nothing_changed")
    version = p.latest_version + 1
    await db.execute(
        insert(PromptVersion).values(
            id=uuid4(), prompt_id=p.id, version=version, content=p.draft, note=body.note,
            created_by=access.user.id,
        )
    )  # fmt: skip
    p.latest_version, p.draft, p.draft_revision = version, None, p.draft_revision + 1
    await audit(
        db, access.team_id, access.user, "prompt.published", "prompt", p.name, access.ip,
        version=version,
    )  # fmt: skip
    return {"version": version}


@router.get("/{prompt_id}/versions/{version}")
async def one_version(prompt_id: UUID, version: int, access: Viewer, db: DbDep) -> dict[str, Any]:
    p = await find(db, access.team_id, prompt_id)
    return {"version": version, "content": await content_of(db, p.id, version)}


@router.get("/{prompt_id}/diff")
async def compare_versions(
    prompt_id: UUID,
    access: Viewer,
    db: DbDep,
    old: Annotated[int, Query(alias="from")],
    new: Annotated[int | None, Query(alias="to")] = None,
) -> list[dict[str, str]]:
    """Line by line. Without `to`, against the draft."""
    p = await find(db, access.team_id, prompt_id)
    if new is None and p.draft is None:
        raise not_found("Draft")
    after = p.draft if new is None else await content_of(db, p.id, new)
    return service.diff(await content_of(db, p.id, old), after or {})


@router.post("/{prompt_id}/clone", status_code=201)
async def clone(
    prompt_id: UUID, body: CloneIn, access: PlaygroundUser, db: DbDep
) -> dict[str, UUID]:
    """A new prompt whose draft is a version of this one."""
    p = await find(db, access.team_id, prompt_id)
    if body.version is None and p.draft is not None:
        content = p.draft
    else:
        content = await content_of(db, p.id, body.version or p.latest_version)
    return {"id": await _create(db, access, body.name, p.description, content)}


# --- labels -------------------------------------------------------------------


async def _find_label(db: AsyncSession, prompt_id: UUID, label: str) -> PromptLabel | None:
    row = PromptLabel
    query = select(row).where(row.prompt_id == prompt_id, row.label == label).with_for_update()
    return (await db.scalars(query)).one_or_none()


async def _existing_label(db: AsyncSession, prompt_id: UUID, label: str) -> PromptLabel:
    row = await _find_label(db, prompt_id, label)
    if row is None:
        raise not_found("Label")
    return row


@router.put("/{prompt_id}/labels/{label}")
async def set_label(
    prompt_id: UUID, label: LabelName, body: LabelIn, access: Configurer, db: DbDep
) -> dict[str, Any]:
    """Points a label to a version, and starts, changes or stops a split."""
    p = await find(db, access.team_id, prompt_id, lock=True)
    await content_of(db, p.id, body.version)
    row = await _find_label(db, p.id, label)
    moved = row is None or row.version != body.version
    if row is None:
        row = PromptLabel(id=uuid4(), prompt_id=p.id, label=label, version=body.version)
        db.add(row)
    elif moved:
        row.previous_version, row.version = row.version, body.version
    if body.split is None:
        _stop(row)
    else:
        candidate = body.split.candidate_version
        await content_of(db, p.id, candidate)
        if candidate == body.version:
            raise bad_request("A split needs two different versions", param="split")
        # A larger share of the same comparison keeps everybody where they are.
        if moved or row.split_id is None or row.candidate_version != candidate:
            row.split_id, row.split_started_at = uuid4(), datetime.now(UTC)
        row.candidate_version, row.candidate_percent = candidate, body.split.percent
    return await _moved(db, access, p, row, "prompt.label_set")


def _stop(row: PromptLabel) -> None:
    row.candidate_version = row.candidate_percent = None
    row.split_id = row.split_started_at = None


async def _moved(
    db: AsyncSession, access: TeamAccess, p: Prompt, row: PromptLabel, action: str
) -> dict[str, Any]:
    await db.flush()
    await db.refresh(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, action, "prompt", p.name, access.ip, label=row.label,
        version=row.version, candidate=row.candidate_version, percent=row.candidate_percent,
    )  # fmt: skip
    return _label(row)


@router.post("/{prompt_id}/labels/{label}/rollback")
async def roll_back(
    prompt_id: UUID, label: LabelName, access: Configurer, db: DbDep
) -> dict[str, Any]:
    """Back to the version before, and out of any split."""
    p = await find(db, access.team_id, prompt_id, lock=True)
    row = await _existing_label(db, p.id, label)
    if row.previous_version is None:
        raise conflict("This label has not pointed anywhere else", "nothing_to_roll_back")
    row.version, row.previous_version = row.previous_version, row.version
    _stop(row)
    return await _moved(db, access, p, row, "prompt.rolled_back")


@router.delete("/{prompt_id}/labels/{label}", status_code=204)
async def delete_label(prompt_id: UUID, label: LabelName, access: Configurer, db: DbDep) -> None:
    p = await find(db, access.team_id, prompt_id, lock=True)
    row = await _existing_label(db, p.id, label)
    await db.execute(delete(PromptLabel).where(PromptLabel.id == row.id))
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "prompt.label_removed", "prompt", p.name, access.ip,
        label=label,
    )  # fmt: skip


@router.get("/{prompt_id}/labels/{label}/split")
async def split_results(
    prompt_id: UUID, label: LabelName, access: Viewer, db: DbDep
) -> dict[str, Any]:
    p = await find(db, access.team_id, prompt_id)
    row = await _existing_label(db, p.id, label)
    if row.split_id is None:
        raise not_found("Split")
    found = await service.compare(db, access.team_id, row.split_id)
    sides = {"control": row.version, "candidate": row.candidate_version}
    return {
        **_label(row),
        "few": service.FEW,
        "sides": {
            name: {"version": version, "result": found.get(version or 0)}
            for name, version in sides.items()
        },
    }


@router.post("/{prompt_id}/labels/{label}/split/sides")
async def split_sides(
    prompt_id: UUID, label: LabelName, body: SidesIn, access: PlaygroundUser,
    container: ContainerDep, db: DbDep,
) -> list[dict[str, Any]]:  # fmt: skip
    """Which version these end users get."""
    p = await find(db, access.team_id, prompt_id)
    row = await _existing_label(db, p.id, label)
    if row.split_id is None:
        raise not_found("Split")
    if container.inference is None:
        raise needs_rust("Prompt templates")
    question = {
        "split_id": str(row.split_id),
        "percent": row.candidate_percent,
        "end_users": body.end_users,
    }
    found = await container.inference.ask("prompts/split", access.team_id, access.user.id, question)
    return [
        {"end_user": who, "version": row.candidate_version if candidate else row.version}
        for who, candidate in zip(body.end_users, found["candidate"], strict=True)
    ]


async def by_name(
    db: AsyncSession, team_id: UUID, name: str, version: int | None, label: str | None
) -> dict[str, Any]:
    """For a key that may read templates. A split shows its ordinary version."""
    if version is not None and label is not None:
        raise bad_request("Ask for a version or a label, not both", param="label")
    p = await db.scalar(
        select(Prompt).where(
            Prompt.team_id == team_id, Prompt.name == name, Prompt.archived_at.is_(None)
        )
    )
    if p is None:
        raise not_found("Prompt")
    if version is None:
        row = next((r for r in await _labels(db, p.id) if r.label == (label or "production")), None)
        if row is None:
            raise RelayError(404, "prompt_not_found", "The prompt has no such label", param="label")
        version = row.version
    return {"name": name, "version": version, "content": await content_of(db, p.id, version)}
