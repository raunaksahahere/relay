"""Failover Lab: drives simulated providers through the real gateway pipeline.

Each team gets a hidden sandbox team that contains only mock providers. It has its own
budgets, quotas, circuits, cache and logs, so nothing done here can reach real providers,
real spending or real traffic data. Tenant isolation is the sandbox.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.container import Container
from app.core.errors import RelayError, bad_request, needs_rust
from app.core.tasks import TaskRegistry
from app.models import Budget, Model, Provider, RateLimitPolicy, Team
from app.observability import tracing
from app.providers.mock import Fault
from app.rate_limiting.limiter import buckets_for
from app.repositories.config import bump_config
from app.resilience.breaker import breaker_key
from app.schemas.chat import ChatCompletionRequest, Message, RelayOptions
from app.services import inference
from app.services.provisioning import add_policy, add_provider, load_catalog, simulated_facts
from app.services.run import Principal

log = logging.getLogger("relay.lab")

PRIMARY, SECONDARY, LOCAL = "openai-sim", "anthropic-sim", "ollama-sim"
SLUGS = (PRIMARY, SECONDARY, LOCAL)
LAB_BUDGET_MICRO = 5_000_000
LAB_RPM = 600
MAX_TRAFFIC_SECONDS = 120
# A grey square of 64 by 64 pixels, so that image scenarios need no file.
PICTURE = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAAAAACPAi4CAAAAKklEQVR42u3MQREAAAwCIPsnM5Yh9ttB"
    "ANKjCAQCgUAgEAgEAoFAIPgeDAQKgLWRjkNPAAAAAElFTkSuQmCC"
)


@dataclass(frozen=True, slots=True)
class Scenario:
    title: str
    description: str
    faults: dict[str, Fault]
    requests: int = 1
    stream: bool = False
    cache: bool = False
    budget_micro: int = LAB_BUDGET_MICRO
    rpm: int = LAB_RPM
    disabled: tuple[str, ...] = ()
    image: bool = False
    blind: tuple[str, ...] = ()  # providers whose models take no images during the scenario
    responses: bool = False  # sent to the Responses endpoint instead of chat
    recover: bool = False  # clear the faults afterwards, then probe until circuits close

    @property
    def rust_only(self) -> bool:
        return self.image or self.responses


_DOWN = Fault("http_500")

SCENARIOS: dict[str, Scenario] = {
    "normal": Scenario("Normal operation", "All providers healthy; the primary answers.", {}),
    "primary_timeout": Scenario(
        "Primary provider timeout",
        "The primary never answers. After 1s the attempt is cut off and the next provider "
        "answers. The timed-out attempt is charged as unknown, because it may have run.",
        {PRIMARY: Fault("timeout")},
    ),
    "primary_500": Scenario(
        "Primary provider HTTP 500",
        "One retry with jittered backoff, then fallback.",
        {PRIMARY: _DOWN},
    ),
    "rate_limited": Scenario(
        "Provider rate limit",
        "The primary returns 429 with Retry-After: 20, longer than Relay may wait, so it "
        "falls back at once. The circuit is not affected.",
        {PRIMARY: Fault("rate_limit")},
    ),
    "high_latency": Scenario(
        "High latency",
        "The primary is slow but inside its 1s timeout, so Relay waits for it.",
        {PRIMARY: Fault("high_latency", latency_ms=850)},
    ),
    "multiple_failures": Scenario(
        "Multiple provider failures",
        "Primary and secondary both fail; the local model answers.",
        {PRIMARY: _DOWN, SECONDARY: Fault("http_503")},
    ),
    "recovery": Scenario(
        "Provider recovery",
        "The primary fails twice, then heals. The next request succeeds on it again.",
        {PRIMARY: Fault("http_500", remaining=2)},
        requests=2,
    ),
    "breaker_open": Scenario(
        "Circuit breaker opening",
        "Repeated failures open the primary's circuit. Later requests skip it with no wait.",
        {PRIMARY: _DOWN},
        requests=4,
    ),
    "breaker_recovery": Scenario(
        "Half-open recovery",
        "Opens the circuit, heals the provider, waits out the open period, then lets a few "
        "probes through until the circuit closes.",
        {PRIMARY: _DOWN},
        requests=3,
        recover=True,
    ),
    "budget_exhausted": Scenario(
        "Budget exhaustion",
        "The budget cannot cover the request's maximum cost, so Relay refuses it before any "
        "provider is called. The free local model is switched off here; otherwise it would answer.",
        {},
        budget_micro=10,
        disabled=(LOCAL,),
    ),
    "rate_limit_exhausted": Scenario(
        "Rate limit exhaustion",
        "Six requests against a limit of three: three pass and three get HTTP 429.",
        {},
        requests=6,
        rpm=3,
    ),
    "cache_hit": Scenario(
        "Cache hit",
        "The same request twice. The second is answered from Redis without a provider call.",
        {},
        requests=2,
        cache=True,
    ),
    "mid_stream": Scenario(
        "Mid-stream interruption",
        "The provider drops after 12 tokens. Relay reports the break instead of silently "
        "splicing in another provider's answer.",
        {PRIMARY: Fault("mid_stream")},
        stream=True,
    ),
    "vision_incompatible": Scenario(
        "Image the primary cannot read",
        "A request with an image, while the primary takes only text. Relay skips it before any "
        "call, so nothing fails and no other provider sees the image.",
        {},
        image=True,
        blind=(PRIMARY,),
    ),
    "vision_nowhere": Scenario(
        "No model for the image",
        "None of the models takes images. Relay refuses the request and names the reason for "
        "each, instead of dropping the image.",
        {},
        image=True,
        blind=SLUGS,
    ),
    "responses_fallback": Scenario(
        "Responses API fallback",
        "A streamed Responses request whose primary fails before the first event. The next "
        "provider has no Responses API, so Relay translates. The client sees one clean stream.",
        {PRIMARY: _DOWN},
        stream=True,
        responses=True,
    ),
    "responses_interrupted": Scenario(
        "Responses stream interruption",
        "The provider drops midway. The stream ends with response.failed, and what was received "
        "is charged as an estimate.",
        {PRIMARY: Fault("mid_stream")},
        stream=True,
        responses=True,
    ),
}


def _chat_body(text: str, cache: bool, image: bool) -> dict[str, Any]:
    parts = [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": PICTURE}}]
    return {
        "model": "relay/auto",
        "messages": [{"role": "user", "content": parts if image else text}],
        "max_tokens": 200,
        "relay": {"cache": "use" if cache else "bypass"},
    }


def _responses_body(text: str) -> dict[str, Any]:
    return {"model": "relay/auto", "input": text, "max_output_tokens": 200, "store": False}


class Lab:
    def __init__(self, container: Container) -> None:
        self.c = container
        self.tasks: TaskRegistry = container.tasks

    # --- sandbox -------------------------------------------------------------

    async def ensure(self, parent: UUID) -> UUID:
        """Finds or creates the sandbox. The unique parent index makes creation race-safe."""
        find = select(Team.id).where(Team.parent_team_id == parent, Team.kind == "lab")
        async with self.c.db.tx() as db:
            if existing := await db.scalar(find):
                return existing
            row = (
                await db.execute(
                    select(Team.name, Team.slug, Team.is_demo).where(Team.id == parent)
                )
            ).one()
            lab_id = await db.scalar(
                pg_insert(Team)
                .values(
                    id=uuid4(),
                    name=f"{row.name} lab"[:80],
                    slug=f"lab-{row.slug}"[:100],
                    kind="lab",
                    parent_team_id=parent,
                    is_demo=row.is_demo,
                    cache_enabled=True,
                    cache_ttl_seconds=60,
                    log_retention_days=7,
                )
                .on_conflict_do_nothing()
                .returning(Team.id)
            )
            if lab_id is None:
                return (await db.execute(find)).scalar_one()
            await self._populate(db, lab_id)
            return UUID(str(lab_id))

    async def _populate(self, db: AsyncSession, lab_id: UUID) -> None:
        ids: dict[str, UUID] = {}
        for entry in load_catalog(self.c.settings.catalog_path)["simulated_providers"]:
            ids |= await add_provider(db, lab_id, entry, self.c.settings)
        # Short windows, so breaker recovery fits in a live demonstration.
        await db.execute(
            update(Provider)
            .where(Provider.team_id == lab_id)
            .values(breaker_threshold=3, breaker_open_ms=5000, breaker_probes=2, timeout_ms=1000)
        )
        await add_policy(
            db,
            lab_id,
            "relay/auto",
            "priority",
            [ids["sim-gpt-small"], ids["sim-claude-small"], ids["sim-llama"]],
            max_retries=1,
            max_fallbacks=2,
            deadline_ms=8000,
            attempt_timeout_ms=1000,
        )
        await db.execute(
            insert(RateLimitPolicy).values(id=uuid4(), team_id=lab_id, rpm=LAB_RPM, tpm=1_000_000)
        )
        await db.execute(
            insert(Budget).values(
                id=uuid4(),
                team_id=lab_id,
                name="Lab budget",
                period="daily",
                limit_micro=LAB_BUDGET_MICRO,
            )
        )

    async def _limits(
        self,
        lab_id: UUID,
        budget_micro: int,
        rpm: int,
        disabled: tuple[str, ...] = (),
        blind: tuple[str, ...] = (),
    ) -> None:
        async with self.c.db.tx() as db:
            taught = await self._teach(db, lab_id, blind)
            changed = await db.scalar(
                update(Budget)
                .where(Budget.team_id == lab_id, Budget.limit_micro != budget_micro)
                .values(limit_micro=budget_micro)
                .returning(Budget.id)
            )
            changed_rpm = await db.scalar(
                update(RateLimitPolicy)
                .where(RateLimitPolicy.team_id == lab_id, RateLimitPolicy.rpm != rpm)
                .values(rpm=rpm)
                .returning(RateLimitPolicy.id)
            )
            enabled = Provider.slug.not_in(disabled)
            toggled = (
                await db.scalars(
                    update(Provider)
                    .where(Provider.team_id == lab_id, Provider.enabled != enabled)
                    .values(enabled=enabled)
                    .returning(Provider.id)
                )
            ).all()
            if changed or changed_rpm or toggled or taught:
                await bump_config(db, lab_id)

    async def _teach(self, db: AsyncSession, lab_id: UUID, blind: tuple[str, ...]) -> bool:
        """What the simulated models can do. Sandboxes from before 0.4.0 do not say it yet."""
        rows = await db.execute(
            select(Model, Provider.slug)
            .join(Provider, Provider.id == Model.provider_id)
            .where(Provider.team_id == lab_id, Model.kind == "chat")
        )
        changed = False
        for model, slug in rows:
            facts = simulated_facts(self.c.settings.catalog_path, model.upstream_id)
            if slug in blind:
                facts["supports_vision"] = False
            for name, value in facts.items():
                if getattr(model, name) != value:
                    setattr(model, name, value)
                    changed = True
        await db.flush()
        return changed

    async def _providers(self, lab_id: UUID) -> dict[str, UUID]:
        config = await self.c.configs.get(lab_id)
        return {m.provider.slug: m.provider.id for m in config.models}

    def _note(self, lab_id: UUID, message: str, **data: Any) -> None:
        self.c.events.publish(
            lab_id, {"type": "note", "at": time.time(), "message": message, **data}
        )

    # --- state ---------------------------------------------------------------

    async def state(self, lab_id: UUID) -> dict[str, Any]:
        config = await self.c.configs.get(lab_id)
        signals = await self.c.signals.snapshot(config.models)
        traffic = await self.c.redis.get(f"lab:{lab_id}:traffic")
        budget = next(iter(config.budgets), None)
        limit = next(iter(config.limits), None)
        providers: list[dict[str, Any]] = []
        for provider in {m.provider.id: m.provider for m in config.models}.values():
            model = next(
                r.model
                for r in config.policies["relay/auto"].rules
                if r.model.provider.id == provider.id
            )
            signal = signals[model.ref]
            fault = await self.c.registry.faults.peek(provider.id)
            providers.append(
                {
                    "id": str(provider.id),
                    "slug": provider.slug,
                    "name": provider.name,
                    "model": model.upstream_id,
                    "breaker": signal.breaker,
                    "breaker_retry_in_ms": signal.breaker_retry_in_ms,
                    "latency_ms": signal.latency_ms,
                    "error_rate": signal.error_rate,
                    "fault": fault.mode,
                    "priority": provider.priority,
                }
            )
        providers.sort(key=lambda p: p["priority"])
        return {
            "lab_team_id": str(lab_id),
            "simulated": True,
            "providers": providers,
            "traffic": json.loads(traffic) if traffic else None,
            "budget_limit_micro": budget.limit_micro if budget else None,
            "rpm": limit.rpm if limit else None,
            "policy": {
                "strategy": config.policies["relay/auto"].strategy,
                "deadline_ms": config.policies["relay/auto"].deadline_ms,
                "attempt_timeout_ms": config.policies["relay/auto"].attempt_timeout_ms,
                "max_retries": config.policies["relay/auto"].max_retries,
            },
            "scenarios": [
                {"id": k, "title": s.title, "description": s.description, "requests": s.requests}
                for k, s in SCENARIOS.items()
                if self.c.inference is not None or not s.rust_only
            ],
        }

    async def reset(self, lab_id: UUID, *, note: bool = True) -> None:
        await self.stop_traffic(lab_id)
        await self._limits(lab_id, LAB_BUDGET_MICRO, LAB_RPM)
        config = await self.c.configs.get(lab_id)
        for provider_id in {m.provider.id for m in config.models}:
            await self.c.registry.faults.clear(provider_id)
            await self.c.breaker.reset(provider_id)
        await self.c.redis.delete(*[f"stats:{m.id}" for m in config.models])
        await self.c.limiter.reset(buckets_for(self.c.settings, config, None), self.c.redis)
        await self.c.cache.clear(lab_id)
        if note:
            self._note(lab_id, "Lab reset: all providers healthy", kind="reset")

    async def recover(self, lab_id: UUID, slug: str | None = None) -> None:
        """Heals providers but leaves circuits alone: Relay has to discover the recovery."""
        providers = await self._providers(lab_id)
        targets = [slug] if slug else list(providers)
        for name in targets:
            if name not in providers:
                raise bad_request(f"Unknown lab provider '{name}'", param="provider")
            await self.c.registry.faults.clear(providers[name])
        self._note(lab_id, f"Provider recovered: {', '.join(targets)}", kind="recover")

    async def inject(self, lab_id: UUID, slug: str, fault: Fault) -> None:
        providers = await self._providers(lab_id)
        if slug not in providers:
            raise bad_request(f"Unknown lab provider '{slug}'", param="provider")
        await self.c.registry.faults.set(providers[slug], fault)
        self._note(lab_id, f"Fault injected: {slug} → {fault.mode}", kind="fault", provider=slug)

    # --- traffic -------------------------------------------------------------

    async def send(
        self,
        lab_id: UUID,
        user_id: UUID,
        *,
        stream: bool = False,
        cache: bool = False,
        prompt: str | None = None,
        image: bool = False,
        responses: bool = False,
    ) -> dict[str, Any]:
        """One request through the real pipeline, summarized for the caller."""
        if self.c.inference is not None:
            text = prompt or f"Lab request {uuid4().hex[:8]}"
            body = _responses_body(text) if responses else _chat_body(text, cache, image)
            endpoint: Literal["chat", "responses"] = "responses" if responses else "chat"
            return await self._send_to_gateway(lab_id, user_id, endpoint, body | {"stream": stream})
        config = await self.c.configs.get(lab_id)
        request = ChatCompletionRequest(
            model="relay/auto",
            messages=[Message(role="user", content=prompt or f"Lab request {uuid4().hex[:8]}")],
            max_tokens=200,
            stream=stream,
            relay=RelayOptions(cache="use" if cache else "bypass"),
        )
        t0 = time.perf_counter()
        span = tracing.start_root("lab.request", {}, {"relay.simulated": True})
        principal = Principal(lab_id, config.version, "lab", user_id=user_id)
        try:
            result = await self.c.gateway.handle(principal, request, span, t0, 0.0)
            if result.stream is not None:
                interrupted = False
                async for chunk in result.stream:
                    interrupted = interrupted or b'"stream_interrupted"' in chunk
                return {
                    "ok": not interrupted,
                    "request_id": result.headers["X-Relay-Request-Id"],
                    "code": "stream_interrupted" if interrupted else None,
                }
            assert result.json is not None
            return {"ok": True, **result.json["relay"]}
        except RelayError as exc:
            return {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                "request_id": exc.headers.get("X-Relay-Request-Id"),
            }

    async def _send_to_gateway(
        self,
        lab_id: UUID,
        user_id: UUID,
        endpoint: Literal["chat", "responses"],
        body: dict[str, Any],
    ) -> dict[str, Any]:
        assert self.c.inference is not None
        request_id: str | None = None
        try:
            response = await self.c.inference.generate(
                endpoint, "lab", lab_id, user_id, json.dumps(body).encode()
            )
            request_id = response.headers.get("x-relay-request-id")
            content = await inference.read(response)
            if response.status_code != 200:
                raise inference.error_of(response, content)
        except RelayError as exc:
            return {
                "ok": False, "code": exc.code, "message": exc.message, "request_id": request_id,
            }  # fmt: skip
        if body["stream"]:
            broken = b'"response.failed"' if endpoint == "responses" else b'"stream_interrupted"'
            interrupted = broken in content
            return {
                "ok": not interrupted,
                "request_id": request_id,
                "code": "stream_interrupted" if interrupted else None,
            }
        return {"ok": True, **json.loads(content)["relay"]}

    async def run_scenario(self, lab_id: UUID, user_id: UUID, name: str) -> dict[str, Any]:
        scenario = SCENARIOS.get(name)
        if scenario is None:
            raise bad_request(f"Unknown scenario '{name}'", param="scenario")
        if scenario.rust_only and self.c.inference is None:
            raise needs_rust("This scenario")
        lock = f"lab:{lab_id}:scenario"
        if not await self.c.redis.set(lock, name, nx=True, ex=30):
            raise RelayError(409, "scenario_running", "A scenario is already running")
        try:
            await self.reset(lab_id, note=False)
            self._note(lab_id, f"Scenario: {scenario.title}", kind="scenario", scenario=name)
            await self._limits(
                lab_id, scenario.budget_micro, scenario.rpm, scenario.disabled, scenario.blind
            )
            for slug, fault in scenario.faults.items():
                await self.inject(lab_id, slug, fault)
            prompt = f"Cached lab question {uuid4().hex[:6]}" if scenario.cache else None
            results = [
                await self.send(
                    lab_id,
                    user_id,
                    stream=scenario.stream,
                    cache=scenario.cache,
                    prompt=prompt,
                    image=scenario.image,
                    responses=scenario.responses,
                )
                for _ in range(scenario.requests)
            ]
            if scenario.recover:
                await self.recover(lab_id, PRIMARY)
                results += await self._await_recovery(lab_id, user_id)
            return {"scenario": name, "results": results}
        finally:
            await self.c.redis.delete(lock)

    async def _await_recovery(self, lab_id: UUID, user_id: UUID) -> list[dict[str, Any]]:
        provider_id = (await self._providers(lab_id))[PRIMARY]
        self._note(lab_id, "Waiting for the circuit's open period to elapse", kind="wait")
        results = []
        for _ in range(40):
            raw = await self.c.redis.hmget(breaker_key(provider_id), ["state", "until"])
            if raw[0] in (None, "closed"):
                break
            if raw[0] == "open" and int(raw[1] or 0) > time.time() * 1000:
                await asyncio.sleep(0.25)
                continue
            results.append(await self.send(lab_id, user_id))
        return results

    async def start_traffic(self, lab_id: UUID, user_id: UUID, rps: float, seconds: int) -> None:
        token = uuid4().hex
        seconds = min(seconds, MAX_TRAFFIC_SECONDS)
        info = json.dumps({"token": token, "rps": rps, "until": time.time() + seconds})
        await self.c.redis.set(f"lab:{lab_id}:traffic", info, ex=seconds)
        self._note(lab_id, f"Continuous traffic: {rps:g} requests/s", kind="traffic")
        self.tasks.spawn(self._traffic(lab_id, user_id, token, rps), "lab-traffic")

    async def _traffic(self, lab_id: UUID, user_id: UUID, token: str, rps: float) -> None:
        """Ends when paused, replaced or expired, on whichever worker the click lands."""
        running: set[asyncio.Task[Any]] = set()
        while True:
            raw = await self.c.redis.get(f"lab:{lab_id}:traffic")
            if raw is None or json.loads(raw)["token"] != token:
                return
            if len(running) < 20:
                task = asyncio.create_task(self.send(lab_id, user_id))
                running.add(task)
                task.add_done_callback(running.discard)
            await asyncio.sleep(1 / rps)

    async def stop_traffic(self, lab_id: UUID) -> None:
        if await self.c.redis.delete(f"lab:{lab_id}:traffic"):
            self._note(lab_id, "Traffic paused", kind="traffic")
