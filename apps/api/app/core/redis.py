from functools import cache
from pathlib import Path

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from app.core.config import Settings

# What a Redis outage looks like to a caller.
REDIS_DOWN = (RedisError, OSError, TimeoutError)


def create_redis(settings: Settings, connections: int = 64) -> Redis:
    """A burst larger than the pool waits its turn; the default pool raises instead, which
    would look like a Redis outage and turn requests away."""
    pool = BlockingConnectionPool.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        health_check_interval=30,
        max_connections=connections,
        timeout=2,
    )
    return Redis(connection_pool=pool)


@cache
def lua(name: str) -> str:
    """A script from app/lua. The Rust gateway compiles in the same files, so both engines
    change shared state in exactly the same way."""
    return (Path(__file__).resolve().parent.parent / "lua" / f"{name}.lua").read_text()
