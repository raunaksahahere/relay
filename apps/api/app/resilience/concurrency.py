"""Per-provider concurrency cap shared by all workers.

Slots are leases in a sorted set scored by expiry, so slots held by a crashed worker free
themselves.
"""

from uuid import UUID, uuid4

from redis.asyncio import Redis

_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then return 0 end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[1])
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]) + 1000)
return 1
"""


class ConcurrencyLimiter:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._acquire = redis.register_script(_ACQUIRE)

    async def acquire(self, provider_id: UUID, limit: int, lease_ms: int) -> str | None:
        token = uuid4().hex
        ok = await self._acquire(keys=[f"conc:{provider_id}"], args=[token, limit, lease_ms])
        return token if ok else None

    async def release(self, provider_id: UUID, token: str) -> None:
        await self.redis.zrem(f"conc:{provider_id}", token)
