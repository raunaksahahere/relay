"""What the dashboard API does with the semantic cache's store: count and remove.

The gateway fills it (`apps/gateway/src/pipeline/similar.rs`). Everything that is stored is
listed under its rule, so neither operation has to look through the keyspace.
"""

from itertools import batched
from pathlib import Path
from uuid import UUID

from redis.asyncio import Redis

_PURGE = (Path(__file__).parent.parent / "lua" / "semantic_purge.lua").read_text()
_BATCH = 200
_MARK_MS = 30 * 86_400_000  # as MARK_MS in state.rs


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

    async def open(self, rule: UUID) -> None:
        """For a new rule, of which nothing can have been removed yet."""
        await self.redis.set(f"sem:since:{rule}", 1, px=_MARK_MS)

    async def purge(
        self, rule: UUID, *, key: UUID | None = None, project: str = "", end_user: str = ""
    ) -> int:
        """All of a rule's answers, or those that one key, project or end user brought in.

        Afterwards no gateway stores an answer for the rule whose request arrived before this,
        whoever asked: that costs others at most one answer that is not kept."""
        keys = ["sem:all", "sem:bytes", f"sem:r:{rule}", f"sem:since:{rule}"]
        await self._purge(keys=keys, args=[_MARK_MS])
        # Nothing begun earlier can be added from here on, so this list is complete.
        wanted = (str(key or ""), project, end_user)
        listed = [str(m) for m in await self.redis.zrange(f"sem:r:{rule}", 0, -1)]
        members = [
            m for m in listed
            if all(not w or w == has for w, has in zip(wanted, m.split("|")[1:4], strict=True))
        ]  # fmt: skip
        removed = 0
        for batch in batched(members, _BATCH):
            removed += int(await self._purge(keys=keys, args=[_MARK_MS, *batch]))
        return removed
