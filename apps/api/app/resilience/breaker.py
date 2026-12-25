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


_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local h = redis.call('HMGET', KEYS[1], 'state', 'gen', 'until')
local state, gen, till = h[1] or 'closed', tonumber(h[2]) or 0, tonumber(h[3]) or 0
local moved = 0
if state == 'open' then
  if now < till then return {0, state, gen, 0, till - now, 0} end
  state = 'half_open'; gen = gen + 1; moved = 1
  redis.call('HSET', KEYS[1], 'state', state, 'gen', gen, 'ok', 0)
  redis.call('DEL', KEYS[2])
end
if state == 'half_open' then
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
  if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then return {0, state, gen, 0, 0, moved} end
  redis.call('ZADD', KEYS[2], now + tonumber(ARGV[3]), ARGV[1])
  redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[3]))
  return {1, state, gen, 1, 0, moved}
end
return {1, state, gen, 0, 0, 0}
"""

_RECORD = """
local token, gen, outcome = ARGV[1], tonumber(ARGV[2]), ARGV[3]
local threshold, open_ms, probes = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
redis.call('ZREM', KEYS[2], token)
local h = redis.call('HMGET', KEYS[1], 'state', 'gen', 'fails', 'ok')
local state, cur = h[1] or 'closed', tonumber(h[2]) or 0
if outcome == 'neutral' or gen ~= cur or state == 'open' then return {'', state} end
local from = state
if outcome == 'success' then
  if state == 'closed' then
    if (tonumber(h[3]) or 0) > 0 then redis.call('HSET', KEYS[1], 'fails', 0) end
    return {'', state}
  end
  local ok = (tonumber(h[4]) or 0) + 1
  if ok >= probes then
    redis.call('HSET', KEYS[1], 'state', 'closed', 'gen', cur + 1, 'fails', 0, 'ok', 0)
    redis.call('DEL', KEYS[2])
    return {from, 'closed'}
  end
  redis.call('HSET', KEYS[1], 'ok', ok)
  return {'', state}
end
local fails = (tonumber(h[3]) or 0) + 1
if state == 'half_open' or fails >= threshold then
  local t = redis.call('TIME')
  local now = t[1] * 1000 + math.floor(t[2] / 1000)
  redis.call('HSET', KEYS[1], 'state', 'open', 'gen', cur + 1, 'fails', fails, 'ok', 0,
             'until', now + open_ms)
  redis.call('DEL', KEYS[2])
  return {from, 'open'}
end
redis.call('HSET', KEYS[1], 'fails', fails)
return {'', state}
"""


def breaker_key(provider_id: UUID) -> str:
    return f"cb:{{{provider_id}}}"


class CircuitBreaker:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._acquire = redis.register_script(_ACQUIRE)
        self._record = redis.register_script(_RECORD)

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
