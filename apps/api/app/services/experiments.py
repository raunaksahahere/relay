"""Runs experiments: versions of a prompt against fixed models, with a budget of their own.

Every call goes through the inference gateway like any other, so the team's limits, budgets and
ledger apply. A call names one deployment and never falls back to another: an answer of a
different model would say nothing about the one under test.

The worker claims each call in the database before it makes it. If the worker dies meanwhile, the
call is marked unknown and not repeated, because the provider may have charged for it.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from sqlalchemy import func, null, select, update

from app.core.container import Container
from app.core.errors import RelayError
from app.models import (
    Experiment,
    ExperimentCase,
    ExperimentResult,
    GatewayRequest,
    Prompt,
    TeamMember,
    UsageLedger,
)
from app.security.permissions import Permission, Role, allowed
from app.services.inference import read

log = logging.getLogger("relay.experiments")

AT_ONCE = 3  # calls of one experiment
TOGETHER = 5  # experiments
SLICE_S = 20.0
MOST_OUTPUT = 100_000  # characters kept of one answer


def check_schema(schema: dict[str, Any]) -> None:
    """Raises ValueError for a schema that is wrong, or that could reach out or run for long."""

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 40:
            raise ValueError("The schema is nested too deeply")
        if isinstance(node, dict):
            if "pattern" in node and isinstance(node["pattern"], str):
                raise ValueError("The schema may not use pattern")
            if "patternProperties" in node:
                raise ValueError("The schema may not use patternProperties")
            for name in ("$ref", "$dynamicRef"):
                if not str(node.get(name, "#")).startswith("#"):
                    raise ValueError(f"{name} may only point into the schema itself")
        for child in node.values() if isinstance(node, dict) else node:
            if isinstance(child, (dict, list)):
                walk(child, depth + 1)

    walk(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"Not a valid JSON Schema: {exc.message[:200]}") from exc


def matches(schema: dict[str, Any], output: str) -> bool:
    try:
        value = json.loads(output)
        # An empty registry: nothing is ever downloaded.
        Draft202012Validator(schema, registry=Registry()).validate(value)
    except (ValueError, ValidationError, RecursionError):
        return False
    except Exception:  # a reference that leads nowhere
        return False
    return True


async def _finish(c: Container, id_: UUID, status: str, reason: str | None = None) -> None:
    e = Experiment
    async with c.db.tx() as db:
        await db.execute(
            update(e)
            .where(e.id == id_, e.status.in_(["queued", "running"]))
            .values(status=status, stop_reason=reason, finished_at=datetime.now(UTC))
        )


async def _begin(c: Container, id_: UUID) -> tuple[Experiment, str] | None:
    """Marks it as running and settles what a worker that died has left behind."""
    e, r = Experiment, ExperimentResult
    async with c.db.tx() as db:
        row = await db.scalar(
            select(e).where(e.id == id_, e.status.in_(["queued", "running"])).with_for_update()
        )
        if row is None:
            return None
        if row.status == "queued":
            row.status, row.started_at = "running", datetime.now(UTC)
        await db.execute(
            update(r)
            .where(r.experiment_id == id_, r.status == "running")
            .values(status="unknown", error_code="interrupted", cost_micro=r.estimated_micro)
        )
        role = await db.scalar(
            select(TeamMember.role).where(
                TeamMember.team_id == row.team_id, TeamMember.user_id == row.created_by
            )
        )
        prompt = await db.scalar(select(Prompt.name).where(Prompt.id == row.prompt_id))
        db.expunge(row)
    if role is None or not allowed(Role(role), Permission.USE_PLAYGROUND):
        await _finish(c, id_, "stopped", "author_lost_access")
        return None
    return row, str(prompt)


async def _claim(c: Container, e: Experiment) -> ExperimentResult | str | None:
    """The next call, or the state in which the run ends, or None while others are under way."""
    r = ExperimentResult
    async with c.db.tx() as db:
        # The lock makes counting and claiming one step, and sees a cancellation at once.
        status = await db.scalar(
            select(Experiment.status).where(Experiment.id == e.id).with_for_update()
        )
        if status != "running":
            return "cancelled"
        row = await db.scalar(
            select(r)
            .where(r.experiment_id == e.id, r.status == "waiting")
            .order_by(r.position)
            .limit(1)
        )
        held, running = (
            await db.execute(
                select(
                    func.coalesce(func.sum(r.cost_micro).filter(r.status != "running"), 0)
                    + func.coalesce(func.sum(r.estimated_micro).filter(r.status == "running"), 0),
                    func.count().filter(r.status == "running"),
                ).where(r.experiment_id == e.id)
            )
        ).one()
        if row is None:
            return None if running else "completed"
        if held + row.estimated_micro > e.budget_micro:
            return None if running else "over_budget"  # those may cost less than was held
        row.status, row.started_at = "running", datetime.now(UTC)
        await db.flush()
        db.expunge(row)
        return row


async def _call(c: Container, e: Experiment, prompt: str, row: ExperimentResult) -> str | None:
    """One call and its record. Returns a reason if the whole run has to stop."""
    assert c.inference is not None
    assert e.created_by is not None
    async with c.db.sessions() as db:
        variables = await db.scalar(
            select(ExperimentCase.variables).where(
                ExperimentCase.experiment_id == e.id, ExperimentCase.position == row.case_position
            )
        )
    s = e.settings
    body = {
        "model": row.model,
        "max_tokens": s["max_tokens"],
        **({"temperature": s["temperature"]} if s.get("temperature") is not None else {}),
        "relay": {
            "cache": "bypass",
            "prompt": {"name": prompt, "version": row.version, "variables": variables or {}},
        },
    }
    values: dict[str, Any] = {}
    stop = None
    try:
        response = await c.inference.generate(
            "chat", "playground", e.team_id, e.created_by, json.dumps(body).encode(),
            f"experiment-{e.id}",
        )  # fmt: skip
        found = json.loads(await read(response))
    except (RelayError, ValueError) as exc:
        # The gateway may have been lost after the provider was called.
        code = exc.code if isinstance(exc, RelayError) else "invalid_answer"
        values = {"status": "unknown", "error_code": code, "cost_micro": row.estimated_micro}
    else:
        code = str(found.get("error", {}).get("code", ""))[:60]
        if code == "rate_limit_exceeded" and "x-relay-provider" not in response.headers:
            # The team's own limit. Nothing was sent, so it can wait for its turn again.
            await asyncio.sleep(min(10.0, float(response.headers.get("retry-after", 1))))
            await _store(c, row, {"status": "waiting", "started_at": None})
            return None
        request_id = response.headers.get("x-relay-request-id")
        values["request_id"] = UUID(request_id) if request_id else None
        if response.status_code == 200:
            output = found["choices"][0]["message"].get("content") or ""
            values |= {"status": "success", "error_code": None}
            if s.get("schema"):
                values["schema_ok"] = await asyncio.to_thread(matches, s["schema"], output)
            if e.keep_outputs:
                values["output"] = output[:MOST_OUTPUT].replace("\x00", "")
        else:
            values |= {"status": "error", "error_code": code or "error"}
            if response.status_code == 402:
                stop = code
        values |= await _measured(c, values["request_id"])
    await _store(c, row, values)
    return stop


async def _measured(c: Container, request_id: UUID | None) -> dict[str, Any]:
    """Time and tokens from the request's record, the cost from the ledger."""
    if request_id is None:
        return {}
    async with c.db.sessions() as db:
        r = await db.get(GatewayRequest, request_id)
        spent = await db.scalar(
            select(func.coalesce(func.sum(UsageLedger.cost_micro), 0)).where(
                UsageLedger.request_id == request_id
            )
        )
    known = {} if r is None else {
        "latency_ms": r.latency_ms, "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
    }  # fmt: skip
    return {**known, "cost_micro": int(spent or 0)}


async def _store(c: Container, row: ExperimentResult, values: dict[str, Any]) -> None:
    async with c.db.tx() as db:
        await db.execute(
            update(ExperimentResult).where(ExperimentResult.id == row.id).values(**values)
        )


async def _slice(c: Container, id_: UUID, until: float, stop: asyncio.Event) -> None:
    begun = await _begin(c, id_)
    if begun is None:
        return
    e, prompt = begun

    async def lane() -> str | None:
        while time.monotonic() < until and not stop.is_set():
            claimed = await _claim(c, e)
            if claimed is None:
                await asyncio.sleep(0.2)
                continue
            if isinstance(claimed, str):
                return claimed
            if reason := await _call(c, e, prompt, claimed):
                await _finish(c, id_, "stopped", reason)
                return None
        return None

    ends = {end for end in await asyncio.gather(*(lane() for _ in range(AT_ONCE))) if end}
    for end in ends - {"cancelled"}:
        await _finish(c, id_, end)


async def forget_content(c: Container) -> None:
    """Deletes datasets and answers whose time is up. Numbers and ratings stay."""
    e, now = Experiment, datetime.now(UTC)
    async with c.db.tx() as db:
        ids = list(
            await db.scalars(
                update(e)
                .where(
                    e.content_expires_at < now,
                    e.content_deleted_at.is_(None),
                    e.status.not_in(["queued", "running"]),
                )
                .values(content_deleted_at=now)
                .returning(e.id)
            )
        )
        for row, column in ((ExperimentCase, "variables"), (ExperimentResult, "output")):
            await db.execute(update(row).where(row.experiment_id.in_(ids)).values({column: null()}))


async def run_experiments(c: Container, stop: asyncio.Event) -> None:
    """Works on what was started for a while, so that the job's lock is not held for long."""
    if c.inference is None:
        return
    e, r = Experiment, ExperimentResult
    async with c.db.tx() as db:
        # Left behind by a worker that died after a cancellation.
        over = select(e.id).where(e.status.not_in(["queued", "running"]))
        await db.execute(
            update(r)
            .where(
                r.status == "running",
                r.started_at < datetime.now(UTC) - timedelta(minutes=15),
                r.experiment_id.in_(over),
            )
            .values(status="unknown", error_code="interrupted", cost_micro=r.estimated_micro)
        )
    async with c.db.sessions() as db:
        ids = list(
            await db.scalars(
                select(e.id)
                .where(e.status.in_(["queued", "running"]))
                .order_by(func.random())
                .limit(TOGETHER)
            )
        )
    until = time.monotonic() + SLICE_S
    done = await asyncio.gather(
        *(_slice(c, id_, until, stop) for id_ in ids), return_exceptions=True
    )
    for error in done:
        if isinstance(error, Exception):
            log.error("an experiment failed", exc_info=error)
