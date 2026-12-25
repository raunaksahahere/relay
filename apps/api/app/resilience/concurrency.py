"""Per-provider concurrency cap shared by all workers.

Slots are leases in a sorted set scored by expiry, so slots held by a crashed worker free
themselves.
"""

from uuid import UUID, uuid4

from redis.asyncio import Redis

from app.core.redis import lua


class ConcurrencyLimiter:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._acquire = redis.register_script(lua("slot_acquire"))

    async def acquire(self, provider_id: UUID, limit: int, lease_ms: int) -> str | None:
        token = uuid4().hex
        ok = await self._acquire(keys=[f"conc:{provider_id}"], args=[token, limit, lease_ms])
        return token if ok else None

    async def release(self, provider_id: UUID, token: str) -> None:
        await self.redis.zrem(f"conc:{provider_id}", token)
