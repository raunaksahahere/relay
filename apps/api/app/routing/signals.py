"""Live provider signals in Redis: latency, error rate, health and breaker state."""

import time
from collections.abc import Iterable
from uuid import UUID

from redis.asyncio import Redis

from app.core.redis import lua
from app.resilience.breaker import breaker_key
from app.routing.types import ModelSpec, RuleSpec, Signal

ALPHA = 0.2  # EWMA weight of the newest sample


class SignalStore:
    def __init__(self, redis: Redis, stats_stale_s: int, health_stale_s: int) -> None:
        self.redis = redis
        self.stats_stale_s = stats_stale_s
        self.health_stale_s = health_stale_s
        self._observe = redis.register_script(lua("signal_observe"))
        self._health = redis.register_script(lua("signal_health"))
        self._wrr = redis.register_script(lua("round_robin"))

    async def observe(self, model: ModelSpec, latency_ms: float | None, failed: bool) -> None:
        await self._observe(
            keys=[f"stats:{model.id}"],
            args=[
                ALPHA,
                "" if latency_ms is None else f"{latency_ms:.3f}",
                int(failed),
                int(time.time()),
            ],
        )

    async def record_health(
        self,
        provider_id: UUID,
        status: str,
        latency_ms: float,
        message: str,
        diagnosis: str = "",
        fresh_s: int = 0,
    ) -> str:
        """Stores a check result and returns the previous status.

        fresh_s keeps the result valid for providers that are checked less often than usual."""
        return str(
            await self._health(
                keys=[f"health:{provider_id}"],
                args=[
                    ALPHA,
                    status,
                    int(time.time()),
                    f"{latency_ms:.1f}",
                    message[:200],
                    diagnosis,
                    fresh_s,
                ],
            )
        )

    async def snapshot(
        self, models: Iterable[ModelSpec], count_request_key: str | None = None
    ) -> dict[str, Signal]:
        """Reads every signal in one round trip. Stale data is reported as unknown."""
        models = list(models)
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.time()
            for m in models:
                pipe.hgetall(f"stats:{m.id}")
                pipe.hgetall(f"health:{m.provider.id}")
                pipe.hmget(breaker_key(m.provider.id), "state", "until")
            if count_request_key:
                pipe.incr(count_request_key)
                pipe.expire(count_request_key, 20)
            rows = await pipe.execute()
        now_ms = rows[0][0] * 1000 + rows[0][1] // 1000
        now_s = now_ms / 1000
        out: dict[str, Signal] = {}
        for i, m in enumerate(models):
            stats, health, (state, until) = rows[1 + i * 3 : 4 + i * 3]
            if not stats or now_s - float(stats.get("ts", 0)) > self.stats_stale_s:
                stats = {}
            limit = max(self.health_stale_s, float(health.get("ttl", 0)))
            if not health or now_s - float(health.get("ts", 0)) > limit:
                health = {}
            wait = max(0, int(until or 0) - now_ms) if state == "open" else 0
            if state == "open" and wait == 0:
                state = "half_open"  # due for a probe; acquire() performs the transition
            out[m.ref] = Signal(
                breaker=state or "closed",
                breaker_retry_in_ms=wait,
                health=health.get("status", "unknown"),
                availability=float(health["avail"]) if "avail" in health else None,
                latency_ms=float(stats["lat"]) if "lat" in stats else None,
                error_rate=float(stats["err"]) if "err" in stats else None,
                samples=int(stats.get("n", 0)),
            )
        return out

    async def round_robin(self, scope: str, rules: list[RuleSpec]) -> str | None:
        weighted = [(r.model.ref, r.weight) for r in rules if r.weight > 0]
        if not weighted:
            return None
        args = [x for pair in weighted for x in pair]
        return str(await self._wrr(keys=[f"wrr:{scope}"], args=args))
