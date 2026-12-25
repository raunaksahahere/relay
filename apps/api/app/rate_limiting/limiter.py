"""Distributed token buckets.

One Lua call checks every bucket that applies to a request and debits all of them or
none, so a request rejected by one limit never uses up another. Time comes from Redis
itself, which makes refill independent of API-server clock skew.
"""

from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + t[2] / 1000
local n = #KEYS
local level, denied, retry = {}, 0, 0
for i = 1, n do
  local cap, rate, cost = tonumber(ARGV[i*3-2]), tonumber(ARGV[i*3-1]), tonumber(ARGV[i*3])
  local b = redis.call('HMGET', KEYS[i], 't', 'ts')
  local tokens = tonumber(b[1]) or cap
  local ts = tonumber(b[2]) or now
  tokens = math.min(cap, tokens + math.max(0, now - ts) * rate)
  level[i] = tokens
  if tokens < cost then
    local wait = cost > cap and -1 or math.ceil((cost - tokens) / rate)
    if denied == 0 or wait == -1 or (retry ~= -1 and wait > retry) then denied = i; retry = wait end
  end
end
local out = {denied, retry}
for i = 1, n do
  local cap, rate, cost = tonumber(ARGV[i*3-2]), tonumber(ARGV[i*3-1]), tonumber(ARGV[i*3])
  if denied == 0 then level[i] = level[i] - cost end
  redis.call('HSET', KEYS[i],
    't', string.format('%.6f', level[i]), 'ts', string.format('%.3f', now))
  redis.call('PEXPIRE', KEYS[i], math.ceil(2 * cap / rate) + 1000)
  out[i + 2] = math.floor(level[i])
end
return out
"""

# Reconciliation: positive credits return unused tokens, negative ones charge the excess.
# Debt is capped at one bucket so a single bad estimate cannot block a tenant for long.
_ADJUST = """
local cap, delta = tonumber(ARGV[1]), tonumber(ARGV[2])
local tokens = tonumber(redis.call('HGET', KEYS[1], 't'))
if tokens then
  tokens = math.max(-cap, math.min(cap, tokens + delta))
  redis.call('HSET', KEYS[1], 't', string.format('%.6f', tokens))
end
return 1
"""

_PEEK = """
local t = redis.call('TIME')
local now = t[1] * 1000 + t[2] / 1000
local cap, rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local b = redis.call('HMGET', KEYS[1], 't', 'ts')
local tokens = tonumber(b[1]) or cap
return math.floor(math.min(cap, tokens + math.max(0, now - (tonumber(b[2]) or now)) * rate))
"""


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


@dataclass(frozen=True, slots=True)
class LimitResult:
    allowed: bool
    remaining: dict[str, int]  # bucket key -> tokens left
    denied_by: Bucket | None = None
    retry_after_ms: int = 0  # -1: larger than the bucket, waiting will not help


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._acquire = redis.register_script(_ACQUIRE)
        self._adjust = redis.register_script(_ADJUST)
        self._peek = redis.register_script(_PEEK)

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
