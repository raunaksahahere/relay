"""Demo account with 30 days of generated history.

The history is written to the same tables real traffic uses, with source='seed', so every
dashboard number is computed from it the same way. The content is deterministic for a
given seed; timestamps are placed relative to the moment of seeding. Routing decisions in
the history are produced by the real routing engine from generated signals.

Usage: python -m app.services.demo [--reset]
"""

import argparse
import asyncio
import hashlib
import logging
import math
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.auth import DEMO_EMAIL
from app.core.config import Settings, get_settings
from app.core.db import Database
from app.models import (
    ApiKey,
    AuditLog,
    Budget,
    CircuitBreakerEvent,
    GatewayRequest,
    Notification,
    Provider,
    ProviderAttempt,
    ProviderHealthEvent,
    RateLimitPolicy,
    SemanticCache,
    Team,
    TeamMember,
    UsageLedger,
    User,
)
from app.observability.logging import configure_logging
from app.repositories.config import bump_config, load_team_config
from app.routing.engine import evaluate, rank
from app.routing.types import CandidateReport, RequestTraits, Signal, TeamConfig
from app.security.crypto import Secrets, hash_password
from app.services.provisioning import create_team

log = logging.getLogger("relay.demo")

SEED = 20_260_101
DAYS = 30
_LATENCY = {"openai-sim": 520.0, "anthropic-sim": 680.0, "ollama-sim": 310.0}
_FAILURES = {
    "internal": (500, "Simulated HTTP 500"),
    "unavailable": (503, "Simulated HTTP 503"),
    "rate_limited": (429, "Simulated HTTP 429"),
    "timeout": (None, "No response within 30000ms"),
}


@dataclass(frozen=True)
class Outage:
    """A stretch of history in which one provider misbehaves."""

    provider: str
    hours_ago: float
    minutes: int
    kind: str
    rate: float

    def active(self, hours_ago: float) -> bool:
        return self.hours_ago - self.minutes / 60 <= hours_ago <= self.hours_ago


OUTAGES = (
    Outage("openai-sim", 412, 95, "unavailable", 0.95),
    Outage("anthropic-sim", 201, 60, "rate_limited", 0.7),
    Outage("openai-sim", 76, 140, "internal", 0.9),
    Outage("openai-sim", 9.5, 50, "unavailable", 0.95),
)


@dataclass(frozen=True)
class TeamPlan:
    name: str
    slug: str
    per_day: int
    keys: tuple[str, ...]
    monthly_usd: int
    daily_usd: int
    cache: bool
    # How many requests a batch job sent by mistake three days ago, and a semantic cache that
    # has been watching for ten days.
    spike: int = 0
    semantic: bool = False


SPIKE_HOURS = 66.0
SEMANTIC_ALIAS, SEMANTIC_DAYS = "relay/fast", 10
PLANS = (
    TeamPlan("Acme Platform", "demo-acme-platform", 330,
             ("Production API", "Support assistant", "Nightly batch"), 14, 1, True, 36, True),
    TeamPlan("Acme Research", "demo-acme-research", 90,
             ("Evaluation runner", "Notebooks"), 5, 1, False),
)  # fmt: skip

_MIX = (("relay/auto", 58), ("relay/fast", 12), ("relay/cheap", 14), ("relay/quality", 12),
        ("relay/local", 4))  # fmt: skip


def _labels(key: UUID, at: datetime) -> dict[str, str | None]:
    """What the application behind a key would say about itself. Takes no random numbers, so the
    rest of the history stays what it was."""
    hour = int(at.timestamp()) // 3600
    grouped = (key.int + hour) % 3 == 0
    user = hashlib.sha256(f"{key}{hour % 11}".encode()).hexdigest()[:24]
    return {
        "project": ("web-app", "support-bot", "data-jobs")[key.int % 3],
        "session_id": f"demo-{key.hex[:4]}-{at:%m%d%H}" if grouped else None,
        "end_user": f"eu_{user}" if grouped else None,
    }


class History:
    """Generates one team's requests."""

    def __init__(self, rng: random.Random, config: TeamConfig, keys: list[UUID], plan: TeamPlan):
        self.rng, self.config, self.keys, self.plan = rng, config, keys, plan
        self.requests: list[dict[str, Any]] = []
        self.attempts: list[dict[str, Any]] = []
        self.ledger: list[dict[str, Any]] = []
        # Later additions draw from here, so the rest of the history stays what it was.
        self.extra = random.Random(SEED + 1)
        self.semantic_id: UUID | None = None
        self.lookups = 0

    def _id(self) -> UUID:
        return UUID(int=self.rng.getrandbits(128), version=4)

    def _signals(self, hours_ago: float) -> dict[str, Signal]:
        out = {}
        for m in self.config.models:
            slug = m.provider.slug
            outage = next((o for o in OUTAGES if o.provider == slug and o.active(hours_ago)), None)
            # Breakers trip on real failures, not on rate limits.
            tripped = outage and outage.kind != "rate_limited" and self.rng.random() < 0.55
            out[m.ref] = Signal(
                breaker="open" if tripped else "closed",
                breaker_retry_in_ms=self.rng.randrange(2000, 28_000) if tripped else 0,
                health="healthy",
                availability=0.6 if outage else 1.0,
                latency_ms=round(self._latency(slug, 300) * 0.9, 1),
                error_rate=0.4 if outage else 0.005,
                samples=80,
            )
        return out

    def _latency(self, slug: str, output_tokens: int) -> float:
        base = _LATENCY.get(slug, 500.0) + output_tokens * 1.6
        return base * self.rng.lognormvariate(0, 0.28)

    def add(self, at: datetime, hours_ago: float, *, alias: str = "", key: UUID | None = None,
            tokens_in: int = 0) -> None:  # fmt: skip
        rng = self.rng
        alias = alias or rng.choices([a for a, _ in _MIX], [w for _, w in _MIX])[0]
        policy = self.config.policies[alias]
        tokens_in = tokens_in or int(min(24_000, rng.lognormvariate(7.4, 0.9)))
        tokens_out = int(min(1800, rng.lognormvariate(5.7, 0.6)))
        stream = rng.random() < 0.45
        request_id, t = self._id(), 1.5 + rng.random() * 2
        timeline: list[dict[str, Any]] = []

        def step(stage: str, message: str, status: str = "ok", **data: Any) -> None:
            timeline.append(
                {"t": round(t, 2), "stage": stage, "status": status, "message": message, **data}
            )

        row: dict[str, Any] = {
            "id": request_id, "team_id": self.config.team_id,
            "api_key_id": key or rng.choices(self.keys, range(len(self.keys), 0, -1))[0],
            "source": "seed", "simulated": True, "requested_model": alias,
            "strategy": policy.strategy, "provider": None, "model": None, "status": "success",
            "http_status": 200, "error_code": None, "error_message": None, "stream": stream,
            "input_tokens": 0, "output_tokens": 0, "cost_micro": 0, "cost_status": "none",
            "saved_micro": 0, "latency_ms": 0.0, "ttft_ms": None, "overhead_ms": None,
            "attempt_count": 0, "fallback_count": 0, "cache_status": "off", "finish_reason": "stop",
            "routing": {}, "timeline": timeline,
            "params": {
                "temperature": 0 if rng.random() < 0.4 else None, "max_tokens": 2048,
                "stop_sequences": 0, "message_count": rng.randrange(1, 9),
                "input_characters": tokens_in * 4, "estimated_input_tokens": tokens_in * 2,
                "cache_mode": "default",
            },
            "semantic_status": None, "semantic_reason": None, "semantic_cache_id": None,
            "semantic_similarity": None, "semantic_saved_micro": 0, "semantic_agreed": None,
            "created_at": at, "completed_at": at,
        }  # fmt: skip
        row |= _labels(row["api_key_id"], at)
        # What a simulation needs to know, as the gateway records it.
        row["params"]["routing"] = {"v": 1, "config": self.config.version} | (
            {"custom_temperature": True} if row["params"]["temperature"] == 0 else {}
        )
        self.requests.append(row)
        step("received", "Request received", model=alias, stream=stream)
        step("auth", "API key validated")
        t += 0.8
        roll = rng.random()
        if roll < 0.006:
            row |= {"status": "rate_limited", "http_status": 429, "strategy": None,
                    "error_code": "rate_limit_exceeded", "finish_reason": None,
                    "error_message": "Rate limit reached: 600 requests per minute (team). "
                    "Retry in 1s.", "latency_ms": round(t, 2)}  # fmt: skip
            step("rejected", row["error_message"], "error", code="rate_limit_exceeded")
            return
        step("rate_limit", "Rate limit accepted", estimated_tokens=tokens_in * 2 + 2048)
        if self.plan.cache:
            row["cache_status"] = "miss" if row["params"]["temperature"] == 0 else "off"
            if row["cache_status"] == "miss" and rng.random() < 0.34:
                # The cheapest candidate, so the generated savings are not flattering.
                model = min(
                    (r.model for r in policy.rules if r.model.price and r.model.provider.enabled),
                    key=lambda m: m.price.cost(tokens_in, tokens_out) or 10**9,  # type: ignore[union-attr]
                )
                assert model.price is not None
                t += 1.1
                row |= {"cache_status": "hit", "provider": model.provider.slug, "strategy": None,
                        "model": model.upstream_id, "latency_ms": round(t, 2),
                        "saved_micro": model.price.cost(tokens_in, tokens_out)}  # fmt: skip
                step("cache", "Cache hit")
                step("completed", "Served from cache; no provider was called")
                return
            if row["cache_status"] == "miss":
                step("cache", "Cache miss")

        traits = RequestTraits(tokens_in * 2, 2048, stream, False, False)
        decision = evaluate(policy, traits, self._signals(hours_ago))
        rank(policy, decision.ranked)
        row["routing"] = decision.as_json()
        for c in decision.excluded:
            step("excluded", f"{c.model.ref} excluded: {c.detail}", "warn",
                 provider=c.model.provider.slug, reason=c.excluded)  # fmt: skip
        if not decision.ranked:
            row |= {"status": "error", "http_status": 503, "error_code": "no_eligible_provider",
                    "error_message": f"No provider is currently available for '{alias}'",
                    "finish_reason": None, "latency_ms": round(t, 2)}  # fmt: skip
            step("rejected", row["error_message"], "error", code="no_eligible_provider")
            return
        t += 1.2
        step("routing", f"{decision.ranked[0].model.ref} selected ({decision.strategy})",
             provider=decision.ranked[0].model.provider.slug, strategy=decision.strategy)  # fmt: skip

        waited, answered = 0.0, False
        # A few requests fail everywhere, as they do in practice.
        doomed = rng.random() < 0.004
        tried = decision.ranked[: policy.max_fallbacks + 1]
        for number, candidate in enumerate(tried, 1):
            slug = candidate.model.provider.slug
            if number > 1:
                step("fallback", f"Falling back to {candidate.model.ref}", "warn", provider=slug)
            step("attempt", f"Calling {candidate.model.ref} (attempt {number})", provider=slug,
                 attempt=number)  # fmt: skip
            failure = "internal" if doomed else self._failure(slug, hours_ago)
            started = t
            took = rng.uniform(25, 120) if failure else self._latency(slug, tokens_out)
            if failure == "timeout":
                took = 30_000.0
            t += took
            waited += took
            self._attempt(row, candidate, number, started, took, failure, tokens_in, tokens_out)
            if failure is None:
                answered = True
                if stream:
                    row["ttft_ms"] = round(started + took * rng.uniform(0.18, 0.35), 2)
                    self.attempts[-1]["ttft_ms"] = round(row["ttft_ms"] - started, 2)
                row |= {"provider": slug, "model": candidate.model.upstream_id}
                step("response", f"Response received from {slug}", provider=slug,
                     attempt=number, took_ms=round(took, 1))  # fmt: skip
                break
            step("attempt_failed", f"{slug} failed: {_FAILURES[failure][1]}", "error",
                 provider=slug, attempt=number, error_class=failure, took_ms=round(took, 1))  # fmt: skip
        if not answered:
            row |= {"status": "error", "http_status": 502, "error_code": "provider_error",
                    "error_message": "All provider attempts failed", "finish_reason": None}  # fmt: skip
        if self.semantic_id and answered:
            self._semantic(row, at, hours_ago)
        t += 2 + rng.random() * 3
        step("settled", f"Usage recorded: ${row['cost_micro'] / 1e6:.6f}",
             cost_micro=row["cost_micro"], cost_status=row["cost_status"])  # fmt: skip
        row |= {
            "latency_ms": round(t, 2),
            "overhead_ms": round(t - waited, 2),
            "completed_at": at + timedelta(milliseconds=t),
            "fallback_count": row["attempt_count"] - 1,
        }

    def _semantic(self, row: dict[str, Any], at: datetime, hours_ago: float) -> None:
        """A lookup in observe mode: paid for, and without effect on the answer."""
        eligible = row["params"]["temperature"] == 0 and not row["stream"]
        if (
            row["requested_model"] != SEMANTIC_ALIAS or hours_ago > SEMANTIC_DAYS * 24
            or not eligible
        ):  # fmt: skip
            return
        rng, model = (
            self.extra,
            next(m for m in self.config.models if m.upstream_id == "sim-embed-words"),
        )
        row["semantic_cache_id"] = self.semantic_id
        if row["session_id"]:
            row |= {"semantic_status": "bypass", "semantic_reason": "session",
                    "semantic_cache_id": None}  # fmt: skip
            return
        generated = row["cost_micro"]
        # In turn, so that even a short history has one of each.
        outcome = "hmamhmmhmm"[self.lookups % 10]
        self.lookups += 1
        if outcome == "h":
            row |= {"semantic_status": "would_hit", "semantic_saved_micro": generated,
                    "semantic_similarity": round(rng.uniform(0.95, 1), 4),
                    "semantic_agreed": rng.random() < 0.8}  # fmt: skip
        elif outcome == "a":
            row |= {"semantic_status": "abstain", "semantic_reason": "decisive_words_differ",
                    "semantic_similarity": round(rng.uniform(0.95, 0.99), 4)}  # fmt: skip
        else:
            row |= {"semantic_status": "miss", "semantic_reason": "below_threshold",
                    "semantic_similarity": round(rng.uniform(0.2, 0.9), 4)}  # fmt: skip
        assert model.price is not None
        tokens = rng.randrange(8, 40)
        cost = model.price.cost(tokens, 0)
        both = {
            "request_id": row["id"], "team_id": row["team_id"], "attempt_no": 0,
            "provider": model.provider.slug, "model": model.upstream_id, "input_tokens": tokens,
            "output_tokens": 0, "cost_micro": cost, "cost_status": "metered", "created_at": at,
        }  # fmt: skip
        self.attempts.append(both | {
            "id": uuid4(), "provider_id": model.provider.id, "status": "success",
            "error_class": None, "error_message": None, "http_status": 200, "is_fallback": False,
            "is_probe": False, "started_ms": 1.0, "latency_ms": round(rng.uniform(8, 25), 2),
            "ttft_ms": None, "backoff_ms": 0.0,
        })  # fmt: skip
        self.ledger.append(both | {
            "id": uuid4(), "api_key_id": row["api_key_id"], "estimated_micro": cost,
            "price_version": model.price.version,
        })  # fmt: skip
        row["cost_micro"] += cost

    def spike(self, now: datetime) -> None:
        """A batch job that sent whole documents to the dearest model for one evening."""
        rng, self.rng = self.rng, self.extra
        for i in range(self.plan.spike):
            ago = SPIKE_HOURS - i / 12
            at, before = now - timedelta(hours=ago), len(self.requests)
            self.add(
                at, ago, alias="relay/quality", key=self.keys[-1], tokens_in=(6000, 17_000)[i % 2]
            )
            assert len(self.requests) == before + 1
        self.rng = rng

    def _failure(self, slug: str, hours_ago: float) -> str | None:
        for o in OUTAGES:
            if o.provider == slug and o.active(hours_ago):
                return o.kind if self.rng.random() < o.rate else None
        roll = self.rng.random()
        if roll < 0.004:
            return "internal"
        return "timeout" if roll < 0.0046 else None

    def _attempt(self, row: dict[str, Any], c: CandidateReport, number: int, started: float,
                 took: float, failure: str | None, tokens_in: int, tokens_out: int) -> None:  # fmt: skip
        assert c.model.price is not None
        provider, name = c.model.provider, c.model.upstream_id
        cost, status, used = 0, "none", (0, 0)
        if failure is None:
            cost, status = c.model.price.cost(tokens_in, tokens_out), "metered"
            used = (tokens_in, tokens_out)
        elif failure == "timeout":
            cost, status, used = c.estimated_micro, "unknown", (tokens_in * 2, 0)
        self.attempts.append(
            {
                "id": self._id(), "request_id": row["id"], "team_id": row["team_id"],
                "provider_id": provider.id, "attempt_no": number, "provider": provider.slug,
                "model": name, "status": "failed" if failure else "success",
                "error_class": failure, "error_message": _FAILURES[failure][1] if failure else None,
                "http_status": _FAILURES[failure][0] if failure else 200,
                "is_fallback": number > 1, "is_probe": False, "started_ms": round(started, 2),
                "latency_ms": round(took, 2), "ttft_ms": None, "backoff_ms": 0.0,
                "input_tokens": used[0], "output_tokens": used[1], "cost_micro": cost,
                "cost_status": status, "created_at": row["created_at"],
            }
        )  # fmt: skip
        row["attempt_count"] = number
        if status == "none":
            return
        row["cost_micro"] += cost
        row["input_tokens"] += used[0]
        row["output_tokens"] += used[1]
        row["cost_status"] = "unknown" if "unknown" in (status, row["cost_status"]) else status
        self.ledger.append(
            {
                "id": self._id(), "team_id": row["team_id"], "api_key_id": row["api_key_id"],
                "request_id": row["id"], "attempt_no": number, "provider": provider.slug,
                "model": name, "input_tokens": used[0], "output_tokens": used[1],
                "estimated_micro": max(cost, c.estimated_micro), "cost_micro": cost,
                "cost_status": status, "price_version": c.model.price.version,
                "created_at": row["created_at"],
            }
        )  # fmt: skip


def _arrivals(rng: random.Random, now: datetime, per_day: float) -> list[tuple[datetime, float]]:
    """Times with a daily cycle, quieter weekends and slight growth over the month."""
    out = []
    for hour in range(DAYS * 24, 0, -1):
        start = now - timedelta(hours=hour)
        daily = 1 + 0.65 * math.sin((start.hour - 8) / 24 * 2 * math.pi)
        weekly = 0.55 if start.weekday() >= 5 else 1.0
        growth = 0.8 + 0.4 * (1 - hour / (DAYS * 24))
        expected = per_day / 24 * daily * weekly * growth
        count = max(0, round(rng.gauss(expected, math.sqrt(expected))))
        # The last hours are denser, so short ranges also have something to show.
        if hour <= 2:
            count = max(count, 24)
        for _ in range(count):
            ago = hour - rng.random()
            out.append((now - timedelta(hours=ago), ago))
    return sorted(out, reverse=False)


async def _incidents(db: AsyncSession, team_id: UUID, now: datetime) -> None:
    ids = {
        p.slug: p.id for p in await db.scalars(select(Provider).where(Provider.team_id == team_id))
    }
    for o in OUTAGES:
        began = now - timedelta(hours=o.hours_ago)
        ended = began + timedelta(minutes=o.minutes)
        base = {"team_id": team_id, "provider_id": ids[o.provider]}
        name = o.provider
        if o.kind == "rate_limited":
            kind, title = "high_fallback_rate", "Fallback rate at 38.2%"
            text, source, severity = (
                "Requests needed a fallback after HTTP 429",
                "routing",
                "warning",
            )
        else:
            kind, title = "circuit_open", f"{name} circuit opened"
            text, source, severity = (
                "Repeated failures; traffic is routed elsewhere",
                name,
                "warning",
            )
            health = _FAILURES[o.kind][1]
            await db.execute(insert(ProviderHealthEvent), [
                {"id": uuid4(), **base, "previous_status": "healthy", "status": "down",
                 "message": health, "latency_ms": 41.0, "created_at": began},
                {"id": uuid4(), **base, "previous_status": "down", "status": "healthy",
                 "message": "", "latency_ms": 38.0, "created_at": ended},
            ])  # fmt: skip
            await db.execute(insert(CircuitBreakerEvent), [
                {"id": uuid4(), **base, "from_state": a, "to_state": b, "reason": why,
                 "created_at": at}
                for a, b, why, at in (
                    ("closed", "open", f"{o.kind}: {health}", began + timedelta(seconds=20)),
                    ("open", "half_open", "Open period elapsed", ended),
                    ("half_open", "closed", "Probes succeeded", ended + timedelta(seconds=4)),
                )
            ])  # fmt: skip
        await db.execute(insert(Notification).values(
            id=uuid4(), team_id=team_id, kind=kind, severity=severity, title=title,
            description=text, source=source, dedupe_key=f"{kind}:{o.provider}:{o.hours_ago}",
            status="resolved", occurrences=max(1, o.minutes * 4), first_seen_at=began,
            last_seen_at=ended, resolved_at=ended,
        ))  # fmt: skip


async def _people(db: AsyncSession, now: datetime) -> list[UUID]:
    # Random, discarded passwords: the only way in is the demo-session endpoint.
    people = (("Demo User", DEMO_EMAIL), ("Priya Sharma", "priya@relay.example"),
              ("Marcus Webb", "marcus@relay.example"), ("Lena Fischer", "lena@relay.example"))  # fmt: skip
    ids = [uuid4() for _ in people]
    await db.execute(insert(User), [
        {"id": i, "email": email, "name": name, "is_demo": True,
         "password_hash": hash_password(uuid4().hex + uuid4().hex),
         "created_at": now - timedelta(days=DAYS + 2)}
        for i, (name, email) in zip(ids, people, strict=True)
    ])  # fmt: skip
    return ids


async def _team(
    db: AsyncSession, settings: Settings, secrets: Secrets, plan: TeamPlan, people: list[UUID],
    now: datetime,
    rng: random.Random,
    scale: float,
) -> None:  # fmt: skip
    owner = people[0]
    team_id = await create_team(db, settings, plan.name, owner, is_demo=True, slug=plan.slug)
    await db.execute(update(Team).where(Team.id == team_id).values(
        cache_enabled=plan.cache, created_at=now - timedelta(days=DAYS + 1)))  # fmt: skip
    await db.execute(insert(TeamMember), [
        {"team_id": team_id, "user_id": u, "role": r}
        for u, r in zip(people[1:], ("ADMIN", "DEVELOPER", "VIEWER"), strict=True)
    ])  # fmt: skip
    keys: list[UUID] = []
    for i, name in enumerate(plan.keys):
        full, lookup, digest = secrets.new_api_key()  # the plaintext is discarded
        keys.append(uuid4())
        await db.execute(insert(ApiKey).values(
            id=keys[-1], team_id=team_id, name=name, prefix=lookup, last_four=full[-4:],
            secret_hash=digest, created_by=people[i % 3],
            created_at=now - timedelta(days=DAYS, hours=i), last_used_at=now - timedelta(minutes=i * 7),
        ))  # fmt: skip
    await db.execute(insert(RateLimitPolicy).values(
        id=uuid4(), team_id=team_id, api_key_id=keys[-1], rpm=60, tpm=200_000))  # fmt: skip
    await db.execute(insert(Budget), [
        {"id": uuid4(), "team_id": team_id, "api_key_id": key, "name": name, "period": period,
         "limit_micro": usd * 1_000_000, "warn_percents": warn, "hard_limit": hard}
        for key, name, period, usd, warn, hard in (
            (None, "Team monthly", "monthly", plan.monthly_usd, [50, 80, 95], True),
            (None, "Team daily", "daily", plan.daily_usd, [80], True),
            (keys[-1], f"{plan.keys[-1]} daily", "daily", max(1, plan.daily_usd // 3), [80], False),
        )
    ])  # fmt: skip
    actions = (("team.created", "team", 0), ("api_key.created", "api_key", 1),
               ("budget.created", "budget", 1), ("rate_limit.updated", "rate_limit", 2),
               ("routing.updated", "policy", 12), ("cache.updated", "team", 14))  # fmt: skip
    await db.execute(insert(AuditLog), [
        {"id": uuid4(), "team_id": team_id, "actor_user_id": owner, "actor_email": DEMO_EMAIL,
         "action": action, "target_type": target, "target_id": plan.slug,
         "details": {"generated": True}, "created_at": now - timedelta(days=DAYS - day)}
        for action, target, day in actions
    ])  # fmt: skip

    history = History(rng, await load_team_config(db, team_id), keys, plan)
    if plan.semantic:
        history.semantic_id = uuid4()
        embedding = next(m for m in history.config.models if m.upstream_id == "sim-embed-words")
        await db.execute(insert(SemanticCache).values(
            id=history.semantic_id, team_id=team_id, alias=SEMANTIC_ALIAS, mode="observe",
            embedding_model_id=embedding.id, protected_terms=["basic", "pro"],
            created_at=now - timedelta(days=SEMANTIC_DAYS),
            evidence_since=now - timedelta(days=SEMANTIC_DAYS),
        ))  # fmt: skip
    for at, ago in _arrivals(rng, now, plan.per_day * scale):
        history.add(at, ago)
    history.spike(now)
    for table, rows in ((GatewayRequest, history.requests), (ProviderAttempt, history.attempts),
                        (UsageLedger, history.ledger)):  # fmt: skip
        for i in range(0, len(rows), 1000):
            await db.execute(insert(table), rows[i : i + 1000])
    await _incidents(db, team_id, now)
    await bump_config(db, team_id)
    log.info("team seeded", extra={"team": plan.slug, "requests": len(history.requests)})


async def seed(
    settings: Settings, database: Database, *, reset: bool = False, scale: float = 1.0
) -> bool:
    """Creates the demo data, or does nothing if it exists. Never touches other accounts."""
    if not settings.demo_mode:
        raise SystemExit("Refusing to seed: RELAY_DEMO_MODE is not true")
    secrets = Secrets(settings)
    now, rng = datetime.now(UTC), random.Random(SEED)
    async with database.tx() as db:
        exists = await db.scalar(select(User.id).where(User.email == DEMO_EMAIL, User.is_demo))
        if exists and not reset:
            log.info("demo data already present")
            return False
        await db.execute(delete(Team).where(Team.is_demo))
        await db.execute(delete(User).where(User.is_demo))
        people = await _people(db, now)
        for plan in PLANS:
            await _team(db, settings, secrets, plan, people, now, rng, scale)
    return True


async def main() -> None:
    parser = argparse.ArgumentParser(description="Create the demo account and its history")
    parser.add_argument("--reset", action="store_true", help="delete and recreate demo data")
    settings = get_settings()
    configure_logging(settings.log_level, "relay-seed")
    database = Database(settings)
    try:
        await seed(settings, database, reset=parser.parse_args().reset)
    finally:
        await database.close()


if __name__ == "__main__":
    asyncio.run(main())
