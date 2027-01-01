"""Replays a routing policy on past requests.

The gateway decides, with the code that decides live requests; this module chooses the requests,
hands over what was kept about each and stores the outcome. It sends nothing to a provider and
writes only `simulations` and `simulation_requests`, so it cannot use up a limit, a budget or a
turn. A worker that dies leaves nothing half done: a batch is stored whole or is done again, with
the same result.
"""

import asyncio
import logging
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, delete, func, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.core.errors import RelayError
from app.models import (
    ApiKey,
    GatewayRequest,
    Simulation,
    SimulationRequest,
    TeamMember,
    UsageLedger,
)
from app.routing.replay import Row, report
from app.security.permissions import Permission, Role, allowed

log = logging.getLogger("relay.simulations")

BATCH = 500
TOGETHER = 4
SLICE_S = 20.0
# The Failover Lab breaks things on purpose, which is not how the team's traffic was.
SOURCES = ("api", "playground", "seed")
_SIGNAL = ("breaker", "health", "availability", "latency_ms", "error_rate", "samples")

S, Q, R = Simulation, SimulationRequest, GatewayRequest


# --- which requests ---------------------------------------------------------------------------


async def freeze(
    db: AsyncSession, id_: UUID, team_id: UUID, alias: str, start: datetime, end: datetime,
    seed: str, most: int,
) -> tuple[int, int, str]:  # fmt: skip
    """Stores which requests take part: all, or a sample that depends on the seed and on nothing
    else. Returns how many there were, how many were taken and a digest of which."""
    where = (
        R.team_id == team_id, R.requested_model == alias, R.created_at >= start,
        R.created_at < end, R.source.in_(SOURCES), R.status != "in_progress",
    )  # fmt: skip
    population = int(await db.scalar(select(func.count()).where(*where)) or 0)
    drawn = (
        select(R.id, R.created_at)
        .where(*where)
        .order_by(func.md5(literal(seed) + cast(R.id, String)), R.id)
        .limit(most)
        .subquery()
    )
    place = func.row_number().over(order_by=(drawn.c.created_at, drawn.c.id))
    await db.execute(
        insert(Q).from_select(
            ["simulation_id", "position", "request_id", "requested_at"],
            select(literal(id_), place, drawn.c.id, drawn.c.created_at),
        )
    )
    listed = func.string_agg(
        cast(Q.request_id, String), aggregate_order_by(literal(","), Q.position)
    )
    row = (
        await db.execute(
            select(
                func.count(),
                func.encode(func.sha256(func.convert_to(func.coalesce(listed, ""), "UTF8")), "hex"),
            ).where(Q.simulation_id == id_)
        )
    ).one()
    return population, int(row[0]), str(row[1])


# --- what was kept about them -----------------------------------------------------------------


def permission(
    keys: dict[UUID, ApiKey], r: GatewayRequest, alias: str, now: datetime
) -> str | None:
    """Why the request could not be made today, or None. A key that was replaced, or that another
    one made, stands for the key that took its place."""
    if r.source != "api":
        return None
    key = keys.get(r.api_key_id) if r.api_key_id else None
    seen = set()
    while key is not None and key.id not in seen:
        seen.add(key.id)
        if key.revoked_at is None and (key.expires_at is None or key.expires_at > now):
            listed = key.allowed_models
            return None if not listed or alias in listed else "not_permitted_now"
        key = keys.get(key.quota_key_id) if key.quota_key_id else None
    return "key_no_longer_valid"


def unusable(r: GatewayRequest) -> str | None:
    """Why there is no decision to replay."""
    if r.cache_status == "hit" or r.semantic_status == "hit":
        return "answered_from_cache"
    if not r.routing.get("candidates"):
        return "refused_before_routing"
    if r.params.get("estimated_input_tokens") is None:
        return "size_not_recorded"
    facts = r.params.get("routing") or {}
    if facts.get("sealed"):
        return "bound_to_one_model"
    if r.params.get("image_count") and "images" not in facts:
        return "image_sizes_not_recorded"
    return None


def facts_of(r: GatewayRequest) -> tuple[dict[str, Any], list[str]]:
    """What routing has to know, and what of it was not kept."""
    p = r.params
    kept: dict[str, Any] = dict(p.get("routing") or {})
    known = kept.pop("v", None) is not None
    kept.pop("config", None)
    endpoint = p.get("endpoint") or "chat.completions"
    case = {
        "endpoint": endpoint,
        "input_tokens": p["estimated_input_tokens"],
        "max_tokens": p.get("max_tokens") or 0,
        "stream": r.stream,
        "has_stop": bool(p.get("stop_sequences")),
        "json_format": p.get("response_format"),
        "dimensions": p.get("dimensions"),
        "effort": p.get("reasoning_effort"),
        "project": r.project,
        **kept,
    }
    if known:
        return case, []
    # Recorded by an earlier release, which kept less.
    unknown = []
    choice = p.get("tool_choice")
    if p.get("tool_count"):
        case |= {"tools": True, "forced_tool": choice not in (None, "auto", "none")}
        unknown += ["strict_tools", "parallel_tools"]
    temperature = p.get("temperature")
    case["custom_temperature"] = temperature is not None and temperature != 1
    if case["json_format"] == "json_schema":
        unknown.append("strict_schema")
    if endpoint == "messages":
        unknown.append("messages_features")
    if endpoint == "embeddings" and (p.get("input_count") or 1) > 1:
        unknown.append("largest_input")
    return case, unknown


def recorded_signals(r: GatewayRequest, models: set[str]) -> dict[str, dict[str, Any]]:
    found = {}
    for c in r.routing.get("candidates", []):
        ref = f"{c.get('provider')}/{c.get('model')}"
        if ref in models:
            found[ref] = {k: c[k] for k in _SIGNAL if c.get(k) is not None}
    return found


def _observed(r: GatewayRequest, charges: Sequence[Any]) -> tuple[dict[str, Any], Any]:
    """What happened, with the money from the ledger, and the tokens of the answer."""
    last = max(charges, key=lambda c: c.attempt_no, default=None)
    answered = last if last and r.status == "success" and last.cost_status != "unknown" else None
    usage = None if answered is None else {
        "input_tokens": answered.input_tokens, "output_tokens": answered.output_tokens,
        "cached_tokens": answered.cached_input_tokens,
    }  # fmt: skip
    return {
        "status": r.status,
        "served": f"{r.provider}/{r.model}" if r.provider and r.model else None,
        "decided": r.routing.get("selected"),
        "strategy": r.strategy,
        "cost_micro": sum(c.cost_micro for c in charges),
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "latency_ms": r.latency_ms,
        "fallbacks": r.fallback_count,
        "config_version": (r.params.get("routing") or {}).get("config"),
    }, usage


# --- the job ----------------------------------------------------------------------------------


async def _finish(c: Container, id_: UUID, status: str, reason: str | None = None) -> None:
    async with c.db.tx() as db:
        await db.execute(
            update(S)
            .where(S.id == id_, S.status.in_(["queued", "running"]))
            .values(status=status, stop_reason=reason, finished_at=datetime.now(UTC))
        )


async def _begin(c: Container, id_: UUID) -> Simulation | None:
    async with c.db.tx() as db:
        row: Simulation | None = await db.scalar(
            select(S).where(S.id == id_, S.status.in_(["queued", "running"])).with_for_update()
        )
        if row is None:
            return None
        if row.status == "queued":
            row.status, row.started_at = "running", datetime.now(UTC)
        role = await db.scalar(
            select(TeamMember.role).where(
                TeamMember.team_id == row.team_id, TeamMember.user_id == row.created_by
            )
        )
        await db.flush()
        db.expunge(row)
    if role is None or not allowed(Role(role), Permission.USE_PLAYGROUND):
        await _finish(c, id_, "stopped", "author_lost_access")
        return None
    return row


async def _batch(c: Container, s: Simulation) -> list[dict[str, Any]] | None:
    """The outcome of the next requests. None if there are none left."""
    assert c.inference is not None
    assert s.created_by is not None
    async with c.db.sessions() as db:
        rows = list(
            await db.scalars(
                select(Q)
                .where(Q.simulation_id == s.id, Q.done.is_(False))
                .order_by(Q.position)
                .limit(BATCH)
            )
        )
        if not rows:
            return None
        ids = [q.request_id for q in rows]
        kept = {r.id: r for r in await db.scalars(
            select(R).where(R.id.in_(ids), R.team_id == s.team_id)
        )}  # fmt: skip
        charges: dict[UUID, list[Any]] = {}
        for charge in await db.scalars(
            select(UsageLedger).where(
                UsageLedger.request_id.in_(ids), UsageLedger.team_id == s.team_id
            )
        ):
            charges.setdefault(charge.request_id, []).append(charge)
        keys = {k.id: k for k in await db.scalars(
            select(ApiKey).where(ApiKey.team_id == s.team_id)
        )}  # fmt: skip

    scenario, now = s.scenario, datetime.now(UTC)
    models = set(scenario["models"])
    out: dict[UUID, dict[str, Any]] = {}
    cases = []
    for q in rows:
        base: dict[str, Any] = {
            "p_position": q.position, "excluded": None, "changed": None, "unknown": None,
            "observed": None, "baseline": None, "candidate": None,
        }  # fmt: skip
        out[q.request_id] = base
        r = kept.get(q.request_id)
        if r is None:
            base["excluded"] = "no_longer_in_the_log"
            continue
        base["observed"], usage = _observed(r, charges.get(r.id, []))
        base["excluded"] = unusable(r) or permission(keys, r, s.alias, now)
        if base["excluded"]:
            continue
        case, unknown = facts_of(r)
        signals = {}
        if scenario["signals"] == "recorded":
            signals = recorded_signals(r, models)
            unknown += [f"signals of {ref}" for ref in sorted(models - signals.keys())]
        base["unknown"] = unknown
        cases.append({**case, "id": str(r.id), "usage": usage, "signals": signals})
    if cases:
        current = scenario["signals"] == "current"
        answer = await c.inference.ask(
            "routing/replay", s.team_id, s.created_by,
            {
                "seed": s.seed, "baseline": s.baseline, "candidate": s.candidate, "cases": cases,
                "outages": scenario["outages"], "price_percent": scenario["price_percent"],
                "output_percent": scenario.get("output_percent"),
                "signals": (s.snapshot or {}).get("signals") if current else None,
                "read_signals": current and not s.snapshot,
            },
        )  # fmt: skip
        if answer["config_version"] != s.config_version:
            # Half of one configuration and half of another would describe neither.
            await _finish(c, s.id, "stopped", "configuration_changed")
            return None
        if s.snapshot is None:
            s.snapshot = {"signals": answer["signals"], "prices": answer["prices"]}
        for found in answer["results"]:
            row = out[UUID(found["id"])]
            row["baseline"], row["candidate"] = found["baseline"], found["candidate"]
            row["changed"] = found["baseline"]["ranked"][:1] != found["candidate"]["ranked"][:1]
    return list(out.values())


async def _store(c: Container, s: Simulation, rows: list[dict[str, Any]]) -> bool:
    """All of a batch or nothing. False if it was cancelled meanwhile."""
    async with c.db.tx() as db:
        status = await db.scalar(select(S.status).where(S.id == s.id).with_for_update())
        if status != "running":
            return False
        await db.execute(update(S).where(S.id == s.id).values(snapshot=s.snapshot))
        for row in rows:
            position = row.pop("p_position")
            await db.execute(
                update(Q)
                .where(Q.simulation_id == s.id, Q.position == position)
                .values(done=True, **{k: v for k, v in row.items() if v is not None})
            )
    return True


async def _conclude(c: Container, s: Simulation) -> None:
    async with c.db.tx() as db:
        rows = await db.execute(
            select(Q.requested_at, Q.observed, Q.baseline, Q.candidate, Q.excluded, Q.unknown)
            .where(Q.simulation_id == s.id)
            .order_by(Q.position)
        )
        listed = [Row(r[0], r[1], r[2], r[3], r[4], r[5] or []) for r in rows]
        found = await asyncio.to_thread(
            report, listed, population=s.population, scenario=s.scenario, baseline=s.baseline,
            candidate=s.candidate, budget_micro=s.scenario.get("budget_micro"),
        )  # fmt: skip
        await db.execute(
            update(S)
            .where(S.id == s.id, S.status == "running")
            .values(status="completed", report=found, finished_at=datetime.now(UTC))
        )


async def _slice(c: Container, id_: UUID, until: float, stop: asyncio.Event) -> None:
    s = await _begin(c, id_)
    while s is not None and time.monotonic() < until and not stop.is_set():
        try:
            rows = await _batch(c, s)
        except RelayError as exc:
            if exc.status == 503 or exc.status == 502:
                return  # the gateway is away; the next round goes on from here
            await _finish(c, id_, "stopped", exc.code[:60])
            return
        if rows is None:
            await _conclude(c, s)
            return
        if not await _store(c, s, rows):
            return


async def run_simulations(c: Container, stop: asyncio.Event) -> None:
    if c.inference is None:
        return
    async with c.db.sessions() as db:
        ids = list(
            await db.scalars(
                select(S.id)
                .where(S.status.in_(["queued", "running"]))
                .order_by(S.created_at)
                .limit(TOGETHER)
            )
        )
    until = time.monotonic() + SLICE_S
    # One after the other: they are short, and live traffic uses the same database.
    for id_ in ids:
        try:
            await _slice(c, id_, until, stop)
        except Exception:
            log.exception("a simulation failed", extra={"simulation": str(id_)})
            await _finish(c, id_, "stopped", "internal_error")


async def forget(c: Container) -> None:
    async with c.db.tx() as db:
        await db.execute(delete(S).where(S.expires_at < datetime.now(UTC)))


async def lock_team(db: AsyncSession, team_id: UUID) -> None:
    """Two requests at once must not both find the last free place."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"simulations:{team_id}"}
    )
