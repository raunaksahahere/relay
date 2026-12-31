"""What the dashboard API does with the semantic cache's store: count and remove.

The gateway fills it (`apps/gateway/src/pipeline/similar.rs`). Everything that is stored is
listed under its rule, so neither operation has to look through the keyspace.
"""

from pathlib import Path
from uuid import UUID

from redis.asyncio import Redis

_PURGE = (Path(__file__).parent.parent / "lua" / "semantic_purge.lua").read_text()
_BATCH = 200


class SemanticStore:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._purge = redis.register_script(_PURGE)

    async def entries(self, rule: UUID) -> int:
        seconds, micros = await self.redis.time()
        now = seconds * 1000 + micros // 1000
        return int(await self.redis.zcount(f"sem:r:{rule}", f"({now}", "+inf"))

    async def bytes_used(self) -> int:
        return int(await self.redis.get("sem:bytes") or 0)

    async def purge(
        self, rule: UUID, *, key: UUID | None = None, project: str = "", end_user: str = ""
    ) -> int:
        """All of a rule's answers, or those that one key, project or end user brought in."""
        removed = offset = 0
        gone: int
        seen: int
        while True:
            gone, seen = await self._purge(
                keys=["sem:all", "sem:bytes", f"sem:r:{rule}"],
                args=[offset, _BATCH, str(key or ""), project, end_user],
            )
            removed += gone
            offset += seen - gone
            if seen < _BATCH:
                return removed
