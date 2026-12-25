"""Which failures may be repeated, where, and after how long."""

import random
import time
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis

from app.providers.base import ErrorClass, ProviderError

# Failures that say something about provider health and so count toward opening the circuit.
# Rate limits do not: the provider is up, it is only refusing this account for now.
BREAKER_FAILURES = frozenset(
    {ErrorClass.UNAVAILABLE, ErrorClass.CONNECTION, ErrorClass.TIMEOUT, ErrorClass.INTERNAL}
)
_RETRY_SAME = BREAKER_FAILURES | {ErrorClass.RATE_LIMITED}
# The request itself was refused. Trying another provider would route around a client
# error or a safety decision, so these end the request.
TERMINAL = frozenset({ErrorClass.INVALID_REQUEST, ErrorClass.CONTENT_POLICY})


def can_retry_same(error: ProviderError) -> bool:
    """Never when the first try may already have run and been billed."""
    return error.kind in _RETRY_SAME and not error.may_have_executed


def can_fall_back(error: ProviderError, fallback_on_ambiguous: bool) -> bool:
    if error.kind in TERMINAL:
        return False
    return fallback_on_ambiguous or not error.may_have_executed


def breaker_outcome(error: ProviderError) -> str:
    return "failure" if error.kind in BREAKER_FAILURES else "neutral"


@dataclass(frozen=True, slots=True)
class Backoff:
    base_ms: int
    cap_ms: int
    retry_after_max_ms: int

    def delay_ms(self, retry_index: int, error: ProviderError) -> float | None:
        """Full-jitter exponential delay; None when the provider asks for too long a wait."""
        jittered = random.uniform(0, min(self.cap_ms, self.base_ms * 2**retry_index))
        if error.retry_after is None:
            return jittered
        asked = error.retry_after * 1000
        return None if asked > self.retry_after_max_ms else asked + jittered


class RetryBudget:
    """Caps retries at a share of recent traffic so they cannot amplify an outage."""

    WINDOW_S = 10

    def __init__(self, redis: Redis, ratio: float, burst: int) -> None:
        self.redis = redis
        self.ratio = ratio
        self.burst = burst

    def request_key(self, team_id: UUID) -> str:
        return f"retry:{team_id}:{int(time.time()) // self.WINDOW_S}:req"

    async def try_spend(self, team_id: UUID) -> bool:
        key = self.request_key(team_id)
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.get(key)
            pipe.incr(f"{key}:retries")
            pipe.expire(f"{key}:retries", self.WINDOW_S * 2)
            requests, retries, _ = await pipe.execute()
        return int(retries) <= max(self.burst, int(int(requests or 0) * self.ratio))
