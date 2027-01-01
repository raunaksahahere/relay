"""Distributed state under real concurrency: limiter, circuit breaker, slots."""

import asyncio
import time
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models import GatewayRequest
from app.rate_limiting.limiter import Bucket, RateLimiter
from app.resilience.breaker import BreakerConfig, BreakerState, CircuitBreaker
from app.resilience.concurrency import ConcurrencyLimiter
from app.resilience.retry import RetryBudget
from tests.conftest import Tenant

pytestmark = pytest.mark.integration


def bucket(per_minute=60, burst=10, metric="requests", scope="team") -> Bucket:
    return Bucket(scope, metric, uuid4().hex, per_minute, burst)


@pytest.fixture
def limiter(container) -> RateLimiter:
    return container.limiter


async def test_concurrent_requests_get_exactly_the_burst(limiter: RateLimiter):
    b = bucket(per_minute=1, burst=50)
    results = await asyncio.gather(*(limiter.acquire([b], 0) for _ in range(300)))
    assert sum(r.allowed for r in results) == 50


async def test_refill_and_retry_after(limiter: RateLimiter):
    b = bucket(per_minute=600, burst=1)  # one token every 100ms
    assert (await limiter.acquire([b], 0)).allowed
    denied = await limiter.acquire([b], 0)
    assert not denied.allowed and 50 < denied.retry_after_ms <= 100
    await asyncio.sleep(denied.retry_after_ms / 1000 + 0.02)
    assert (await limiter.acquire([b], 0)).allowed


async def test_refill_never_exceeds_the_burst(limiter: RateLimiter):
    b = bucket(per_minute=60_000, burst=5)
    await limiter.acquire([b], 0)
    await asyncio.sleep(0.05)
    assert await limiter.peek(b) == 5


async def test_a_denied_bucket_leaves_the_others_untouched(limiter: RateLimiter):
    team, key = bucket(burst=100), bucket(burst=1, scope="api_key")
    assert (await limiter.acquire([team, key], 0)).allowed
    denied = await limiter.acquire([team, key], 0)
    assert denied.denied_by == key
    assert await limiter.peek(team) == 99


async def test_token_bucket_reconciliation(limiter: RateLimiter):
    b = bucket(per_minute=1, burst=1000, metric="tokens")
    await limiter.acquire([b], 600)
    assert not (await limiter.acquire([b], 600)).allowed
    await limiter.reconcile([b], 600, 100)
    assert await limiter.peek(b) == 900
    await limiter.reconcile([b], 100, 700)  # used more than estimated: goes into debt
    assert await limiter.peek(b) == 300


async def test_request_larger_than_the_bucket(limiter: RateLimiter):
    r = await limiter.acquire([bucket(burst=100, metric="tokens")], 101)
    assert not r.allowed and r.retry_after_ms == -1


async def test_idle_buckets_expire(limiter: RateLimiter, container):
    b = bucket(per_minute=60, burst=10)
    await limiter.acquire([b], 0)
    assert 0 < await container.redis.ttl(b.key) <= 60


async def test_rejection_response(tenant: Tenant):
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": tenant.key_id, "rpm": 2})
    ok = [await tenant.chat() for _ in range(2)]
    assert [r.status_code for r in ok] == [200, 200]
    assert ok[1].headers["x-ratelimit-remaining"] == "0"
    r = await tenant.chat()
    assert r.status_code == 429 and 1 <= int(r.headers["retry-after"]) <= 30
    details = r.json()["error"]["details"]
    assert details["scope"] == "api_key" and details["metric"] == "requests"
    other = await tenant.new_key()
    assert (await tenant.chat(key=other["key"])).status_code == 200
    rejected = await tenant.call("GET", "/rate-limits/rejections")
    assert [x["error_code"] for x in rejected] == ["rate_limit_exceeded"]


async def test_a_flood_of_refusals_does_not_reach_the_database(tenant: Tenant):
    began = time.monotonic()
    refused = await asyncio.gather(*(tenant.chat(model="no/such") for _ in range(100)))
    assert {r.status_code for r in refused} == {404}
    seconds = int(time.monotonic() - began) + 2
    async with tenant.container.db.sessions() as db:
        stored = await db.scalar(
            select(func.count()).where(GatewayRequest.team_id == tenant.team_id)
        )
    assert 0 < stored < 100 and stored <= 20 * seconds


async def test_token_limit_counts_actual_usage(tenant: Tenant):
    await tenant.call("PUT", "/rate-limits", json={"api_key_id": tenant.key_id, "tpm": 1000})
    r = await tenant.chat()
    used = r.json()["usage"]["total_tokens"]
    policy = next(p for p in await tenant.call("GET", "/rate-limits") if p["api_key_id"])
    assert abs(policy["tokens"]["available"] - (1000 - used)) <= 20
    r = await tenant.chat(max_tokens=5000)
    assert r.status_code == 429 and r.json()["error"]["code"] == "request_exceeds_token_limit"
    assert "retry-after" not in r.headers  # waiting would not help


# --- circuit breaker ---------------------------------------------------------

CONFIG = BreakerConfig(threshold=3, open_ms=100, probes=2)


@pytest.fixture
def breaker(container) -> CircuitBreaker:
    return container.breaker


async def trip(cb: CircuitBreaker, provider) -> None:
    for _ in range(CONFIG.threshold):
        await cb.record(provider, CONFIG, await cb.acquire(provider, CONFIG, 1000), "failure")


async def test_success_resets_the_failure_count(breaker: CircuitBreaker):
    p = uuid4()
    for outcome in ("failure", "failure", "success", "failure", "failure"):
        await breaker.record(p, CONFIG, await breaker.acquire(p, CONFIG, 1000), outcome)
    assert (await breaker.acquire(p, CONFIG, 1000)).state == BreakerState.CLOSED


async def test_opens_once_under_concurrent_failures(breaker: CircuitBreaker):
    p = uuid4()
    # Open for long enough that a busy machine cannot reach the next line after it has expired.
    config = BreakerConfig(threshold=3, open_ms=30_000, probes=2)
    permits = [await breaker.acquire(p, config, 1000) for _ in range(20)]
    moved = await asyncio.gather(*(breaker.record(p, config, x, "failure") for x in permits))
    assert [m.to_state for m in moved if m] == ["open"]
    denied = await breaker.acquire(p, config, 1000)
    assert not denied.allowed and denied.retry_in_ms > 0


async def test_only_the_configured_probes_pass_half_open(breaker: CircuitBreaker):
    p = uuid4()
    await trip(breaker, p)
    await asyncio.sleep(0.15)
    permits = await asyncio.gather(*(breaker.acquire(p, CONFIG, 1000) for _ in range(30)))
    allowed = [x for x in permits if x.allowed]
    assert len(allowed) == 2 and all(x.is_probe for x in allowed)
    assert sum(x.transition is not None for x in permits) == 1
    assert await breaker.record(p, CONFIG, allowed[0], "success") is None
    closed = await breaker.record(p, CONFIG, allowed[1], "success")
    assert closed.to_state == "closed"


async def test_failed_probe_reopens(breaker: CircuitBreaker):
    p = uuid4()
    await trip(breaker, p)
    await asyncio.sleep(0.15)
    probe = await breaker.acquire(p, CONFIG, 1000)
    assert (await breaker.record(p, CONFIG, probe, "failure")).to_state == "open"


async def test_late_result_from_before_the_trip_is_ignored(breaker: CircuitBreaker):
    p = uuid4()
    slow = await breaker.acquire(p, CONFIG, 1000)
    await trip(breaker, p)
    await asyncio.sleep(0.15)
    probes = [await breaker.acquire(p, CONFIG, 1000) for _ in range(2)]
    assert await breaker.record(p, CONFIG, slow, "failure") is None
    for probe in probes:
        await breaker.record(p, CONFIG, probe, "success")
    assert await breaker.record(p, CONFIG, slow, "failure") is None
    assert (await breaker.acquire(p, CONFIG, 1000)).state == BreakerState.CLOSED


async def test_a_crashed_probe_does_not_block_recovery(breaker: CircuitBreaker):
    p = uuid4()
    await trip(breaker, p)
    await asyncio.sleep(0.15)
    for _ in range(2):
        assert (await breaker.acquire(p, CONFIG, 80)).is_probe  # never recorded
    assert not (await breaker.acquire(p, CONFIG, 80)).allowed
    await asyncio.sleep(0.1)
    assert (await breaker.acquire(p, CONFIG, 80)).is_probe


async def test_concurrency_slots(container):
    slots = ConcurrencyLimiter(container.redis)
    p = uuid4()
    tokens = await asyncio.gather(*(slots.acquire(p, 5, 10_000) for _ in range(40)))
    held = [t for t in tokens if t]
    assert len(held) == 5
    await slots.release(p, held[0])
    assert await slots.acquire(p, 5, 10_000)
    q = uuid4()
    assert await slots.acquire(q, 1, 50)
    await asyncio.sleep(0.08)
    assert await slots.acquire(q, 1, 50), "an expired lease must free its slot"


async def test_retry_budget_caps_amplification(container):
    budget, team = RetryBudget(container.redis, ratio=0.2, burst=5), uuid4()
    if time.time() % budget.WINDOW_S > budget.WINDOW_S - 1:
        await asyncio.sleep(1.1)  # keep the whole test inside one window
    granted = [await budget.try_spend(team) for _ in range(20)]
    assert sum(granted) == 5
