"""Per-team live event feed over Redis Streams, read by the dashboard through SSE."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from redis.asyncio import Redis

from app.core.redis import REDIS_DOWN

log = logging.getLogger("relay.events")
MAX_LEN = 2000


def stream_key(team_id: UUID) -> str:
    return f"events:{team_id}"


class EventBus:
    """Publishing never blocks or fails a request: events go through a bounded queue."""

    def __init__(self, redis: Redis, feed: Redis) -> None:
        self.redis = redis
        self.feed = feed
        self._queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=10_000)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._pump(), name="event-pump")

    async def stop(self) -> None:
        if self._task:
            try:
                await asyncio.wait_for(self._queue.join(), 2)
            except TimeoutError:
                pass
            self._task.cancel()

    def publish(self, team_id: UUID, event: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait((stream_key(team_id), json.dumps(event, default=str)))
        except asyncio.QueueFull:
            log.warning("event dropped: queue full")

    async def _pump(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < 100 and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            try:
                async with self.redis.pipeline(transaction=False) as pipe:
                    for key, data in batch:
                        pipe.xadd(key, {"d": data}, maxlen=MAX_LEN, approximate=True)
                        pipe.expire(key, 86400)
                    await pipe.execute()
            except REDIS_DOWN:
                log.warning("events dropped: Redis unavailable", extra={"count": len(batch)})
            finally:
                for _ in batch:
                    self._queue.task_done()

    async def subscribe(self, team_id: UUID, last_id: str = "$") -> AsyncIterator[tuple[str, str]]:
        """Yields (stream id, JSON). An empty id marks a heartbeat."""
        if last_id == "$":
            # Resolve "newest" once; repeating "$" would drop events between two reads.
            newest: Any = await self.feed.xrevrange(stream_key(team_id), count=1)
            last_id = newest[0][0] if newest else "0-0"
        while True:
            # Block for less than the client's 2s socket timeout.
            result: Any = await self.feed.xread(
                {stream_key(team_id): last_id}, count=200, block=1500
            )
            if not result:
                yield "", ""
                continue
            entries = result[0][1] if isinstance(result, list) else next(iter(result.values()))
            for entry_id, fields in entries:
                last_id = entry_id
                yield entry_id, fields["d"]
