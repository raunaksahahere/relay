"""Exact-match response cache. Keys are tenant-scoped by construction."""

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

from redis.asyncio import Redis


@dataclass(frozen=True, slots=True)
class CachedResponse:
    text: str
    finish_reason: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_micro: int
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def cache_digest(config_version: int, request: dict[str, Any]) -> str:
    """Covers everything that can change the answer, including the configuration version:
    any routing, model or price change starts a fresh key space."""
    canonical = json.dumps(
        {"v": 1, "config": config_version, "request": request},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


class ResponseCache:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    @staticmethod
    def key(team_id: UUID, digest: str) -> str:
        return f"cache:{team_id}:{digest}"

    async def get(self, team_id: UUID, digest: str) -> CachedResponse | None:
        raw = await self.redis.get(self.key(team_id, digest))
        return CachedResponse(**json.loads(raw)) if raw else None

    async def put(self, team_id: UUID, digest: str, value: CachedResponse, ttl_s: int) -> None:
        await self.redis.set(self.key(team_id, digest), json.dumps(asdict(value)), ex=ttl_s)

    async def entries(self, team_id: UUID) -> int:
        return len([k async for k in self.redis.scan_iter(f"cache:{team_id}:*", count=500)])

    async def clear(self, team_id: UUID) -> int:
        removed = 0
        async for key in self.redis.scan_iter(f"cache:{team_id}:*", count=500):
            removed += await self.redis.unlink(key)
        return removed
