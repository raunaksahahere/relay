"""Simulations: what a policy would have decided about past requests, without sending any."""

import csv
import io
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from fastapi.responses import Response, StreamingResponse
from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.requests import _cell
from app.api.dashboard.routing import PolicyIn
from app.api.deps import ContainerDep, DbDep, PlaygroundUser, Viewer
from app.core.container import Container
from app.core.errors import bad_request, conflict, needs_rust, not_found
from app.core.money import micro_to_usd, usd_to_micro
from app.models import RoutingPolicy, RoutingRule, Simulation, SimulationRequest, User
from app.schemas.chat import Strict
from app.services import simulations as service
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/simulations", tags=["routing"])

MOST_REQUESTS = 5000
AT_ONCE = 2
KEPT = 50
LONGEST = timedelta(days=90)

ModelName = Annotated[str, Field(min_length=1, max_length=170)]
Show = Literal["all", "changed", "lost", "excluded"]
Q = SimulationRequest


class Scenario(Strict):
    """What is assumed about the time of the requests. It holds for both policies."""

    signals: Literal["recorded", "current", "neutral"] = "recorded"
    # Deployments (`openai`) or models (`openai/gpt-6-luna`) that are taken to be down.
    outages: Annotated[list[ModelName], Field(max_length=20)] = []
    # By model, its price in percent of today's.
    price_percent: Annotated[
        dict[ModelName, Annotated[int, Field(ge=0, le=1000)]], Field(max_length=50)
    ] = {}
    # Also show the cost if every model other than the one that answered wrote this many percent
    # less, and more. Chosen by whoever asks: nothing says that it would.
    output_percent: Annotated[int, Field(ge=1, le=100)] | None = None
    # A spending limit that starts with the window.
    budget_usd: Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=6)] | None = None


class CohortIn(Strict):
    name: Annotated[str, Field(max_length=80)] = ""
    # The alias the requests were sent to. By default the one of the policy.
    alias: Annotated[str, Field(max_length=160)] | None = None
    days: Annotated[int, Field(ge=1, le=90)] = 7
    # Instead of the last `days`.
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    sample: Annotated[int, Field(ge=1, le=MOST_REQUESTS)] = 1000
    seed: Annotated[str, Field(min_length=1, max_length=40, pattern=r"^[\x20-\x7e]+$")] = "relay"
    scenario: Scenario = Scenario()
    keep_days: Annotated[int, Field(ge=1, le=30)] = 7

    @model_validator(mode="after")
    def _window(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("Give both a start and an end, or neither")
        if self.start and self.end and not timedelta(0) < self.end - self.start <= LONGEST:
            raise ValueError("The window must be longer than nothing and at most 90 days")
        return self


class SimulationIn(CohortIn):
    candidate: PolicyIn
    # What to compare with. By default the saved policy of the alias.
    baseline: PolicyIn | None = None


async def saved_policy(db: AsyncSession, team_id: UUID, alias: str) -> PolicyIn | None:
    row = await db.scalar(
        select(RoutingPolicy).where(RoutingPolicy.team_id == team_id, RoutingPolicy.alias == alias)
    )
    if row is None:
        return None
    rules = await db.scalars(
        select(RoutingRule).where(RoutingRule.policy_id == row.id).order_by(RoutingRule.position)
    )
    fields = {n: getattr(row, n) for n in PolicyIn.model_fields if n != "rules"}
    return PolicyIn.model_validate(
        {
            **fields,
            "rules": [
                {"model_id": r.model_id, "weight": r.weight, "conditions": r.conditions}
                for r in rules
            ],
        }
    )


async def begin(
    container: Container, db: AsyncSession, team_id: UUID, config_version: int, user: Any,
    ip: str, body: SimulationIn,
) -> UUID:  # fmt: skip
    if container.inference is None:
        raise needs_rust("Simulations")
    alias = body.alias or body.candidate.alias
    baseline = body.baseline or await saved_policy(db, team_id, alias)
    if baseline is None:
        raise bad_request(
            f"{alias} is not a saved policy, so a baseline is needed", param="baseline"
        )
    config = await container.configs.get(team_id, config_version)
    refs = {m.id: m.ref for m in config.models}
    if any(r.model_id not in refs for p in (body.candidate, baseline) for r in p.rules):
        raise bad_request("The policy refers to a model that does not exist", param="rules")
    known = set(refs.values()) | {m.provider.slug for m in config.models}
    if strange := sorted({*body.scenario.outages, *body.scenario.price_percent} - known):
        raise bad_request(f"{strange[0]} is not a deployment or model here", param="scenario")
    if strange := sorted(body.scenario.price_percent.keys() - set(refs.values())):
        raise bad_request(
            f"{strange[0]} is a deployment. Prices belong to models", param="scenario"
        )

    await service.lock_team(db, team_id)
    count = select(func.count()).where(Simulation.team_id == team_id)
    if (await db.scalar(count.where(Simulation.status.in_(["queued", "running"]))) or 0) >= AT_ONCE:
        raise conflict(f"{AT_ONCE} simulations are under way already", "too_many_simulations")
    if (await db.scalar(count) or 0) >= KEPT:
        raise conflict(f"{KEPT} simulations are kept. Delete one first", "too_many_simulations")

    now, id_ = datetime.now(UTC), uuid4()
    end = body.end or now
    start = body.start or end - timedelta(days=body.days)
    policies = {
        name: p.model_dump(mode="json", by_alias=True)
        for name, p in (("baseline", baseline), ("candidate", body.candidate))
    }
    limit = body.scenario.budget_usd
    scenario = {
        **body.scenario.model_dump(exclude={"budget_usd"}),
        "budget_micro": usd_to_micro(limit) if limit else None,
        "models": sorted({refs[r.model_id] for p in (baseline, body.candidate) for r in p.rules}),
        "names": {str(r.model_id): refs[r.model_id] for p in (baseline, body.candidate)
                  for r in p.rules},
    }  # fmt: skip
    await db.execute(
        insert(Simulation).values(
            id=id_, team_id=team_id, name=body.name or f"{alias} as {body.candidate.strategy}",
            status="queued", alias=alias, scenario=scenario, seed=body.seed, window_start=start,
            window_end=end, population=0, sampled=0, cohort_digest="",
            config_version=config_version, created_by=user.id,
            expires_at=now + timedelta(days=body.keep_days), **policies,
        )
    )  # fmt: skip
    population, sampled, digest = await service.freeze(
        db, id_, team_id, alias, start, end, body.seed, body.sample
    )
    if not sampled:
        raise bad_request(f"No request was sent to {alias} in this time", param="alias")
    row = await db.get_one(Simulation, id_)
    row.population, row.sampled, row.cohort_digest = population, sampled, digest
    await audit(
        db, team_id, user, "simulation.started", "simulation", row.name, ip,
        alias=alias, requests=sampled,
    )  # fmt: skip
    return id_


_SHOWN = ("id", "name", "status", "stop_reason", "alias", "seed", "window_start", "window_end",
          "population", "sampled", "config_version", "created_at", "started_at", "finished_at",
          "expires_at")  # fmt: skip


async def listed(db: AsyncSession, team_id: UUID) -> list[dict[str, Any]]:
    rows = await db.execute(
        select(Simulation, User.name)
        .outerjoin(User, User.id == Simulation.created_by)
        .where(Simulation.team_id == team_id, Simulation.expires_at > func.now())
        .order_by(Simulation.created_at.desc())
    )
    out = []
    for s, author in rows:
        cost = (s.report or {}).get("cost", {})
        out.append(
            {
                **{k: getattr(s, k) for k in _SHOWN},
                "created_by": author,
                "strategy": s.candidate["strategy"],
                "delta_micro": cost.get("delta_micro"),
                "delta_share": cost.get("delta_share"),
                "lost": (s.report or {}).get("lost", {}).get("requests"),
            }
        )
    return out


async def find(db: AsyncSession, team_id: UUID, id_: UUID, *, lock: bool = False) -> Simulation:
    query = select(Simulation).where(
        Simulation.id == id_, Simulation.team_id == team_id, Simulation.expires_at > func.now()
    )
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise not_found("Simulation")
    return row


async def detail(db: AsyncSession, team_id: UUID, id_: UUID) -> dict[str, Any]:
    s = await find(db, team_id, id_)
    done = await db.scalar(select(func.count()).where(Q.simulation_id == id_, Q.done.is_(True)))
    scenario = {k: v for k, v in s.scenario.items() if k not in ("models", "names")}
    return {
        **{k: getattr(s, k) for k in _SHOWN},
        "done": done,
        "cohort_digest": s.cohort_digest,
        "baseline": s.baseline,
        "candidate": s.candidate,
        "models": s.scenario["names"],
        "scenario": scenario,
        "prices": (s.snapshot or {}).get("prices"),
        "report": s.report,
    }


def _rows(id_: UUID, show: Show) -> Any:
    query = select(Q).where(Q.simulation_id == id_, Q.done.is_(True)).order_by(Q.position)
    if show == "excluded":
        return query.where(Q.excluded.is_not(None))
    if show == "changed":
        return query.where(Q.changed.is_(True))
    if show == "lost":
        return query.where(Q.changed.is_(True), func.jsonb_array_length(Q.candidate["ranked"]) == 0)
    return query


def _row(q: SimulationRequest) -> dict[str, Any]:
    names = ("position", "request_id", "requested_at", "excluded", "changed", "unknown",
             "observed", "baseline", "candidate")  # fmt: skip
    return {k: getattr(q, k) for k in names}


async def page(
    db: AsyncSession, team_id: UUID, id_: UUID, show: Show, after: int, limit: int
) -> dict[str, Any]:
    await find(db, team_id, id_)
    query = _rows(id_, show).where(Q.position > after).limit(limit + 1)
    rows = [_row(q) for q in await db.scalars(query)]
    more, rows = len(rows) > limit, rows[:limit]
    return {"items": rows, "next": rows[-1]["position"] if more else None}


async def stop(db: AsyncSession, team_id: UUID, id_: UUID, user: Any, ip: str) -> None:
    s = await find(db, team_id, id_, lock=True)
    if s.status not in ("queued", "running"):
        raise conflict("This simulation is over", "already_finished")
    s.status, s.finished_at = "cancelled", datetime.now(UTC)
    await audit(db, team_id, user, "simulation.cancelled", "simulation", s.name, ip)


@router.post("", status_code=201)
async def start(
    body: SimulationIn, access: PlaygroundUser, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    id_ = await begin(
        container, db, access.team_id, access.config_version, access.user, access.ip, body
    )
    return await detail(db, access.team_id, id_)


@router.get("")
async def list_simulations(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    return await listed(db, access.team_id)


@router.get("/{simulation_id}")
async def show_simulation(simulation_id: UUID, access: Viewer, db: DbDep) -> dict[str, Any]:
    return await detail(db, access.team_id, simulation_id)


@router.get("/{simulation_id}/requests")
async def requests(
    simulation_id: UUID, access: Viewer, db: DbDep, show: Show = "all",
    after: Annotated[int, Query(ge=0)] = 0, limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:  # fmt: skip
    """Request by request: what happened, and what each policy would have done and why."""
    return await page(db, access.team_id, simulation_id, show, after, limit)


_COLUMNS = ("position", "request_id", "requested_at", "excluded", "changed", "unknown", "status",
            "served", "decided", "input_tokens", "output_tokens", "observed_usd",
            "baseline_model", "baseline_usd", "baseline_fallbacks",
            "candidate_model", "candidate_usd", "candidate_fallbacks",
            "candidate_exclusions")  # fmt: skip


def _flat(q: SimulationRequest) -> dict[str, Any]:
    seen = q.observed or {}
    out = {
        **_row(q),
        "unknown": ", ".join(q.unknown or []),
        **{k: seen.get(k) for k in ("status", "served", "decided", "input_tokens",
                                    "output_tokens")},
        "observed_usd": micro_to_usd(seen["cost_micro"]) if seen else None,
        "candidate_exclusions": "; ".join(
            f"{ref}: {why[1]}" for ref, why in (q.candidate or {}).get("excluded", {}).items()
        ),
    }  # fmt: skip
    for side, choice in (("baseline", q.baseline or {}), ("candidate", q.candidate or {})):
        cost = choice.get("cost_micro")
        out[f"{side}_model"] = next(iter(choice.get("ranked", [])), None)
        out[f"{side}_usd"] = None if cost is None else micro_to_usd(cost)
        out[f"{side}_fallbacks"] = choice.get("fallbacks")
    return out


@router.get("/{simulation_id}/requests.csv")
async def export_csv(
    simulation_id: UUID, access: Viewer, container: ContainerDep, db: DbDep
) -> StreamingResponse:
    await find(db, access.team_id, simulation_id)

    async def lines() -> AsyncGenerator[str]:
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_COLUMNS)
        async with container.db.sessions() as session:
            query = _rows(simulation_id, "all")
            async for q in await session.stream_scalars(
                query, execution_options={"yield_per": 500}
            ):
                item = _flat(q)
                writer.writerow([_cell(item[c]) for c in _COLUMNS])
                if buffer.tell() > 32_768:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate()
        yield buffer.getvalue()

    name = f'attachment; filename="simulation-{simulation_id}.csv"'
    return StreamingResponse(lines(), media_type="text/csv", headers={"Content-Disposition": name})


@router.get("/{simulation_id}/report.json")
async def export_json(simulation_id: UUID, access: Viewer, db: DbDep) -> Response:
    """Everything needed to understand the numbers, or to run it again."""
    found = await detail(db, access.team_id, simulation_id)
    name = f'attachment; filename="simulation-{simulation_id}.json"'
    return Response(
        json.dumps(found, default=str, indent=2), media_type="application/json",
        headers={"Content-Disposition": name},
    )  # fmt: skip


@router.post("/{simulation_id}/cancel", status_code=204)
async def cancel(simulation_id: UUID, access: PlaygroundUser, db: DbDep) -> None:
    await stop(db, access.team_id, simulation_id, access.user, access.ip)


@router.delete("/{simulation_id}", status_code=204)
async def remove(simulation_id: UUID, access: PlaygroundUser, db: DbDep) -> None:
    s = await find(db, access.team_id, simulation_id, lock=True)
    if s.status in ("queued", "running"):
        raise conflict("Cancel the simulation first", "still_running")
    await db.delete(s)
    await audit(
        db, access.team_id, access.user, "simulation.deleted", "simulation", s.name, access.ip
    )
