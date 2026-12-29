"""Distributed token buckets.

One Lua call checks every bucket that applies to a request and debits all of them or
none, so a request rejected by one limit never uses up another. Time comes from Redis
itself, which makes refill independent of API-server clock skew.
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from redis.asyncio import Redis

from app.core.config import Settings
from app.core.redis import lua
from app.routing.types import TeamConfig


@dataclass(frozen=True, slots=True)
class Bucket:
    scope: str  # global | team | api_key
    metric: str  # requests | tokens
    subject: str
    per_minute: int
    burst: int

    @property
    def key(self) -> str:
        return f"rl:{self.scope}:{self.subject}:{self.metric}"

    @property
    def rate_per_ms(self) -> float:
        return self.per_minute / 60_000


def buckets_for(
    settings: Settings, config: TeamConfig, api_key_ids: Collection[UUID]
) -> list[Bucket]:
    out: list[Bucket] = []

    def add(scope: str, subject: str, metric: str, rate: int | None, burst: int | None) -> None:
        if rate:
            out.append(Bucket(scope, metric, subject, rate, burst or rate))

    add("global", "all", "requests", settings.global_rpm, None)
    add("global", "all", "tokens", settings.global_tpm, None)
    for limit in config.limits:
        if limit.api_key_id is None:
            scope, subject = "team", str(config.team_id)
        elif limit.api_key_id in api_key_ids:
            scope, subject = "api_key", str(limit.api_key_id)
        else:
            continue
        add(scope, subject, "requests", limit.rpm, limit.rpm_burst)
        add(scope, subject, "tokens", limit.tpm, limit.tpm_burst)
    return out


@dataclass(frozen=True, slots=True)
class LimitResult:
    allowed: bool
    remaining: dict[str, int]  # bucket key -> tokens left
    denied_by: Bucket | None = None
    retry_after_ms: int = 0  # -1: larger than the bucket, waiting will not help


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._acquire = redis.register_script(lua("limit_acquire"))
        self._adjust = redis.register_script(lua("limit_adjust"))
        self._peek = redis.register_script(lua("limit_peek"))

    async def acquire(self, buckets: list[Bucket], tokens: int) -> LimitResult:
        if not buckets:
            return LimitResult(True, {})
        args: list[Any] = []
        for b in buckets:
            args += [b.burst, f"{b.rate_per_ms:.10f}", 1 if b.metric == "requests" else tokens]
        denied, retry, *left = await self._acquire(keys=[b.key for b in buckets], args=args)
        remaining = {b.key: max(0, int(v)) for b, v in zip(buckets, left, strict=True)}
        if denied:
            return LimitResult(False, remaining, buckets[int(denied) - 1], int(retry))
        return LimitResult(True, remaining)

    async def reconcile(self, buckets: list[Bucket], estimated: int, actual: int) -> None:
        if (delta := estimated - actual) == 0:
            return
        for b in buckets:
            if b.metric == "tokens":
                await self._adjust(keys=[b.key], args=[b.burst, delta])

    async def peek(self, bucket: Bucket) -> int:
        rate = f"{bucket.rate_per_ms:.10f}"
        return max(0, int(await self._peek(keys=[bucket.key], args=[bucket.burst, rate])))

    async def reset(self, buckets: list[Bucket], redis: Redis) -> None:
        if buckets:
            await redis.delete(*[b.key for b in buckets])
