"""Distributed circuit breaker: one state machine per provider, shared by all workers.

Every permit carries the breaker's generation. A result from an older generation, for
example a slow failure from before the circuit opened, is ignored, so late responses
cannot flip a state they know nothing about. Half-open probes are leased: a crashed
worker's probe expires instead of blocking recovery.
"""

import random
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID, uuid4

from redis.asyncio import Redis

from app.core.redis import lua


class BreakerState(StrEnum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class BreakerConfig:
    threshold: int = 5
    open_ms: int = 30_000
    probes: int = 2


@dataclass(frozen=True, slots=True)
class Transition:
    from_state: BreakerState
    to_state: BreakerState


@dataclass(frozen=True, slots=True)
class Permit:
    allowed: bool
    state: BreakerState
    generation: int = 0
    token: str = ""
    is_probe: bool = False
    retry_in_ms: int = 0
    transition: Transition | None = None


def breaker_key(provider_id: UUID) -> str:
    return f"cb:{{{provider_id}}}"


class CircuitBreaker:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._acquire = redis.register_script(lua("breaker_acquire"))
        self._record = redis.register_script(lua("breaker_record"))

    @staticmethod
    def _keys(provider_id: UUID) -> list[str]:
        base = breaker_key(provider_id)
        return [base, f"{base}:probes"]

    async def acquire(self, provider_id: UUID, config: BreakerConfig, lease_ms: int) -> Permit:
        token = uuid4().hex
        ok, state, gen, probe, retry_in, moved = await self._acquire(
            keys=self._keys(provider_id), args=[token, config.probes, lease_ms]
        )
        return Permit(
            allowed=bool(ok),
            state=BreakerState(state),
            generation=int(gen),
            token=token,
            is_probe=bool(probe),
            retry_in_ms=int(retry_in),
            transition=Transition(BreakerState.OPEN, BreakerState.HALF_OPEN) if moved else None,
        )

    async def record(
        self, provider_id: UUID, config: BreakerConfig, permit: Permit, outcome: str
    ) -> Transition | None:
        """outcome: success | failure | neutral (no verdict; only frees the probe slot)."""
        # Up to 20% jitter keeps circuits that opened together from all probing together.
        open_ms = int(config.open_ms * random.uniform(1.0, 1.2))
        old, new = await self._record(
            keys=self._keys(provider_id),
            args=[
                permit.token,
                permit.generation,
                outcome,
                config.threshold,
                open_ms,
                config.probes,
            ],
        )
        return Transition(BreakerState(old), BreakerState(new)) if old else None

    async def reset(self, provider_id: UUID) -> None:
        await self.redis.delete(*self._keys(provider_id))
