"""Experiments: prepare, look at the estimate, start, follow, rate, repeat."""

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter
from fastapi.responses import Response
from pydantic import Field, field_validator
from sqlalchemy import Float, cast, delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.prompts import VersionNo, content_of, find
from app.api.deps import ContainerDep, DbDep, PlaygroundUser, TeamAccess, Viewer
from app.core.container import Container
from app.core.errors import bad_request, conflict, needs_rust, not_found
from app.core.money import usd_to_micro
from app.models import Experiment, ExperimentCase, ExperimentResult, Prompt
from app.schemas.chat import Strict
from app.services import experiments as service
from app.services.audit import audit
from app.services.prompts import wilson

router = APIRouter(prefix="/api/teams/{team_id}/experiments", tags=["prompts"])

MOST_CALLS = 1000


class ExperimentIn(Strict):
    name: Annotated[str, Field(min_length=1, max_length=80)]
    prompt_id: UUID
    versions: Annotated[list[VersionNo], Field(min_length=1, max_length=4)]
    # `deployment/model`. An alias could answer with another model each time.
    models: Annotated[
        list[Annotated[str, Field(max_length=160)]], Field(min_length=1, max_length=6)
    ]
    cases: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=200)]
    repetitions: Annotated[int, Field(ge=1, le=5)] = 1
    max_tokens: Annotated[int, Field(ge=1, le=100_000)] = 500
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    json_schema: dict[str, Any] | None = None
    budget_usd: Annotated[Decimal, Field(gt=0, le=1000, decimal_places=6)]
    keep_outputs: bool = False
    # When the dataset and the answers are deleted. Numbers and ratings stay.
    retention_days: Annotated[int, Field(ge=1, le=30)] = 7

    @field_validator("versions", "models")
    @classmethod
    def _unique(cls, value: list[Any]) -> list[Any]:
        if len(set(value)) != len(value):
            raise ValueError("must not repeat an entry")
        return value

    @field_validator("json_schema")
    @classmethod
    def _schema(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            service.check_schema(value)
        return value


class RatingIn(Strict):
    rating: Annotated[int, Field(ge=1, le=5)] | None


async def _find(db: AsyncSession, access: TeamAccess, id_: UUID, *, lock: bool = False) -> Any:
    query = select(Experiment).where(Experiment.id == id_, Experiment.team_id == access.team_id)
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise not_found("Experiment")
    return row


async def _prepare(
    container: Container, db: AsyncSession, access: TeamAccess, body: ExperimentIn
) -> UUID:
    if container.inference is None:
        raise needs_rust("Experiments")
    calls = len(body.versions) * len(body.models) * len(body.cases) * body.repetitions
    if calls > MOST_CALLS:
        raise bad_request(f"That is {calls} calls. An experiment has at most {MOST_CALLS}.")
    prompt = await find(db, access.team_id, body.prompt_id)
    if prompt.archived_at is not None:
        raise conflict("This prompt is archived", "prompt_archived")
    config = await container.configs.get(access.team_id, access.config_version)
    known = {m.ref: m for m in config.models if m.enabled and m.provider.enabled}
    models = []
    for ref in body.models:
        m = known.get(ref)
        if m is None or m.kind != "chat":
            raise bad_request(f"{ref} is not a chat model in use", param="models")
        if m.price is None:
            raise bad_request(f"{ref} has no price", param="models")
        if body.max_tokens > m.max_output_tokens:
            raise bad_request(
                f"{ref} writes at most {m.max_output_tokens} tokens", param="max_tokens"
            )
        models.append(m)
    sizes: dict[int, list[int]] = {}
    for version in body.versions:
        content = await content_of(db, prompt.id, version)
        # Also finds a case that does not fit the variables, before anything costs money.
        found = await container.inference.ask(
            "prompts/preview", access.team_id, access.user.id,
            {"content": content, "cases": body.cases, "measure": True},
        )  # fmt: skip
        sizes[version] = [case["tokens"] for case in found["cases"]]

    now, id_ = datetime.now(UTC), uuid4()
    results = [
        {
            "id": uuid4(), "experiment_id": id_, "case_position": case, "repetition": repetition,
            "version": version, "model": m.ref,
            "estimated_micro": m.price.cost(sizes[version][case], body.max_tokens),
        }
        for repetition in range(body.repetitions)
        for case in range(len(body.cases))
        for version in body.versions
        for m in models
        if m.price is not None
    ]  # fmt: skip
    await db.execute(
        insert(Experiment).values(
            id=id_, team_id=access.team_id, prompt_id=prompt.id, name=body.name, status="ready",
            versions=body.versions, models=body.models, budget_micro=usd_to_micro(body.budget_usd),
            settings={
                "max_tokens": body.max_tokens, "temperature": body.temperature,
                "schema": body.json_schema, "repetitions": body.repetitions,
                "retention_days": body.retention_days,
            },
            estimated_micro=sum(r["estimated_micro"] for r in results),
            keep_outputs=body.keep_outputs, created_by=access.user.id,
            content_expires_at=now + timedelta(days=body.retention_days),
        )
    )  # fmt: skip
    await db.execute(
        insert(ExperimentCase),
        [
            {"id": uuid4(), "experiment_id": id_, "position": i, "variables": case}
            for i, case in enumerate(body.cases)
        ],
    )
    await db.execute(
        insert(ExperimentResult), [{**r, "position": i} for i, r in enumerate(results)]
    )
    return id_


@router.post("", status_code=201)
async def prepare(
    body: ExperimentIn, access: PlaygroundUser, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Checks everything and estimates the cost. Nothing is sent until it is started."""
    id_ = await _prepare(container, db, access, body)
    return await _detail(db, access, id_)


def _json(e: Experiment, prompt: str) -> dict[str, Any]:
    shown = ("id", "name", "status", "stop_reason", "versions", "models", "settings",
             "budget_micro", "estimated_micro", "keep_outputs", "content_expires_at",
             "content_deleted_at", "created_at", "started_at", "finished_at")  # fmt: skip
    return {**{k: getattr(e, k) for k in shown}, "prompt": {"id": e.prompt_id, "name": prompt}}


@router.get("")
async def list_experiments(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    r = ExperimentResult
    count = (
        select(
            r.experiment_id,
            func.count().label("calls"),
            func.count().filter(r.status.not_in(["waiting", "running"])).label("done"),
            func.sum(r.cost_micro).label("cost"),
        )
        # Filtered here too: the outer join's condition does not reach into a grouped subquery.
        .where(
            r.experiment_id.in_(select(Experiment.id).where(Experiment.team_id == access.team_id))
        )
        .group_by(r.experiment_id)
        .subquery()
    )
    rows = await db.execute(
        select(Experiment, Prompt.name, count.c.calls, count.c.done, count.c.cost)
        .join(Prompt, Prompt.id == Experiment.prompt_id)
        .join(count, count.c.experiment_id == Experiment.id)
        .where(Experiment.team_id == access.team_id)
        .order_by(Experiment.created_at.desc())
        .limit(100)
    )
    return [
        {**_json(e, name), "calls": calls, "done": done, "cost_micro": int(cost)}
        for e, name, calls, done, cost in rows
    ]


async def _detail(db: AsyncSession, access: TeamAccess, id_: UUID) -> dict[str, Any]:
    e = await _find(db, access, id_)
    prompt = await db.scalar(select(Prompt.name).where(Prompt.id == e.prompt_id))
    r = ExperimentResult
    ok = r.status == "success"
    rows = await db.execute(
        select(
            r.version,
            r.model,
            func.count().label("calls"),
            func.count().filter(r.status.not_in(["waiting", "running"])).label("done"),
            func.count().filter(ok).label("ok"),
            func.avg(r.latency_ms).filter(ok).label("latency"),
            func.sum(r.cost_micro).label("cost"),
            func.sum(r.output_tokens).label("output"),
            func.count(r.schema_ok).label("checked"),
            func.count().filter(r.schema_ok.is_(True)).label("valid"),
            func.count(r.rating).label("rated"),
            func.avg(cast(r.rating, Float)).label("rating"),
        )
        .where(r.experiment_id == id_)
        .group_by(r.version, r.model)
        .order_by(r.version, r.model)
    )
    groups = [
        {
            "version": g.version,
            "model": g.model,
            "calls": g.calls,
            "done": g.done,
            "successful": g.ok,
            "success_interval": wilson(g.ok, g.done),
            "latency_ms": g.latency,
            "cost_micro": int(g.cost),
            "output_tokens": int(g.output or 0),
            "schema_checked": g.checked,
            "schema_valid": g.valid,
            "schema_interval": wilson(g.valid, g.checked),
            "rated": g.rated,
            "rating": g.rating,
        }
        for g in rows
    ]
    return {
        **_json(e, str(prompt)),
        "calls": sum(g["calls"] for g in groups),
        "done": sum(g["done"] for g in groups),
        "cost_micro": sum(g["cost_micro"] for g in groups),
        "groups": groups,
    }


@router.get("/{experiment_id}")
async def detail(experiment_id: UUID, access: Viewer, db: DbDep) -> dict[str, Any]:
    return await _detail(db, access, experiment_id)


@router.get("/{experiment_id}/results")
async def results(experiment_id: UUID, access: PlaygroundUser, db: DbDep) -> list[dict[str, Any]]:
    """Call by call, with the dataset and the answers for as long as they are kept."""
    await _find(db, access, experiment_id)
    r, c = ExperimentResult, ExperimentCase
    rows = await db.execute(
        select(r, c.variables)
        .join(c, (c.experiment_id == r.experiment_id) & (c.position == r.case_position))
        .where(r.experiment_id == experiment_id)
        .order_by(r.position)
    )
    shown = ("position", "case_position", "repetition", "version", "model", "status", "error_code",
             "request_id", "latency_ms", "input_tokens", "output_tokens", "cost_micro",
             "schema_ok", "output", "rating")  # fmt: skip
    return [{**{k: getattr(row, k) for k in shown}, "variables": v} for row, v in rows]


@router.get("/{experiment_id}/results.csv")
async def export(experiment_id: UUID, access: PlaygroundUser, db: DbDep) -> Response:
    rows = await results(experiment_id, access, db)
    out = io.StringIO()
    writer = csv.writer(out)
    names = [k for k in rows[0] if k not in ("variables", "output")]
    writer.writerow([*names, "variables", "output"])
    for row in rows:
        output = row["output"] or ""
        # A cell that starts like a formula would run in a spreadsheet.
        guarded = f"'{output}" if output.lstrip()[:1] in ("=", "+", "-", "@") else output
        writer.writerow([*(row[k] for k in names), json.dumps(row["variables"]), guarded])
    name = f'attachment; filename="experiment-{experiment_id}.csv"'
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": name})


@router.post("/{experiment_id}/start", status_code=204)
async def start(experiment_id: UUID, access: PlaygroundUser, db: DbDep) -> None:
    e = await _find(db, access, experiment_id, lock=True)
    if e.status != "ready":
        raise conflict("This experiment was started already", "already_started")
    if e.content_deleted_at or e.content_expires_at <= datetime.now(UTC):
        raise conflict("Its dataset was deleted", "content_expired")
    # Whoever starts it answers for what it does.
    e.status, e.created_by = "queued", access.user.id
    await audit(
        db, access.team_id, access.user, "experiment.started", "experiment", e.name, access.ip,
        estimated_micro=e.estimated_micro, budget_micro=e.budget_micro,
    )  # fmt: skip


@router.post("/{experiment_id}/cancel", status_code=204)
async def cancel(experiment_id: UUID, access: PlaygroundUser, db: DbDep) -> None:
    """Calls under way end as they would have and are counted. Nothing new starts."""
    e = await _find(db, access, experiment_id, lock=True)
    if e.status not in ("ready", "queued", "running"):
        raise conflict("This experiment is over", "already_finished")
    e.status, e.finished_at = "cancelled", datetime.now(UTC)
    await audit(
        db, access.team_id, access.user, "experiment.cancelled", "experiment", e.name, access.ip
    )


@router.post("/{experiment_id}/repeat", status_code=201)
async def repeat(
    experiment_id: UUID, access: PlaygroundUser, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """The same again, as a new experiment that still has to be started."""
    e = await _find(db, access, experiment_id)
    cases = list(
        await db.scalars(
            select(ExperimentCase.variables)
            .where(ExperimentCase.experiment_id == e.id)
            .order_by(ExperimentCase.position)
        )
    )
    if e.content_deleted_at or any(c is None for c in cases):
        raise conflict("Its dataset was deleted", "content_expired")
    s = e.settings
    body = ExperimentIn(
        name=e.name, prompt_id=e.prompt_id, versions=e.versions, models=e.models,
        cases=[c or {} for c in cases], repetitions=s["repetitions"], max_tokens=s["max_tokens"],
        temperature=s["temperature"], json_schema=s["schema"], keep_outputs=e.keep_outputs,
        budget_usd=Decimal(e.budget_micro) / 1_000_000, retention_days=s["retention_days"],
    )  # fmt: skip
    return await _detail(db, access, await _prepare(container, db, access, body))


@router.put("/{experiment_id}/results/{position}/rating", status_code=204)
async def rate(
    experiment_id: UUID, position: int, body: RatingIn, access: PlaygroundUser, db: DbDep
) -> None:
    await _find(db, access, experiment_id)
    r = ExperimentResult
    rated = await db.scalar(
        update(r)
        .where(r.experiment_id == experiment_id, r.position == position, r.status == "success")
        .values(rating=body.rating, rated_by=access.user.id if body.rating else None)
        .returning(r.id)
    )
    if rated is None:
        raise not_found("Answer")


@router.delete("/{experiment_id}", status_code=204)
async def remove(experiment_id: UUID, access: PlaygroundUser, db: DbDep) -> None:
    """Its requests stay in the log and its charges in the ledger."""
    e = await _find(db, access, experiment_id, lock=True)
    if e.status in ("queued", "running"):
        raise conflict("Cancel the experiment first", "still_running")
    await db.execute(delete(Experiment).where(Experiment.id == e.id))
    await audit(
        db, access.team_id, access.user, "experiment.deleted", "experiment", e.name, access.ip
    )
