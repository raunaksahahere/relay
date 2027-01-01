"""What was begun before answers were removed does not bring them back."""

import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from app.caching.semantic_cache import SemanticStore
from app.models import GatewayRequest, UsageLedger
from tests.conftest import GatewayProcess, Tenant, eventually, only_rust
from tests.integration.test_semantic_cache import AGAIN, ASK, allow, ask, result

pytestmark = [pytest.mark.integration, only_rust]
WHO = {"headers": {"X-Relay-End-User": "ann", "X-Relay-Project": "shop"}}
TOPICS = ["invoice", "parcel", "voucher", "receipt", "warranty", "catalogue"]


async def slow_answers(t: Tenant, ms: int = 1200) -> None:
    """Embeddings come from another provider, so only the answer is slow."""
    await t.policy(models=["sim-claude-small"], max_retries=0, attempt_timeout_ms=8000,
                   deadline_ms=20000)  # fmt: skip
    await t.fault("anthropic-sim", None, latency_ms=ms)


async def lookups(t: Tenant, number: int) -> None:
    """Waits until so many lookups are settled. Those requests are now waiting for an answer."""

    async def count() -> int:
        async with t.container.db.sessions() as db:
            query = select(func.count()).where(
                UsageLedger.team_id == t.team_id, UsageLedger.attempt_no == 0
            )
            return int(await db.scalar(query) or 0)

    assert await eventually(count, lambda n: n >= number) >= number


async def stored(t: Tenant, cache: str) -> int:
    return int(await t.container.redis.zcard(f"sem:r:{cache}"))


async def remove(t: Tenant, cache: str, what: str) -> None:
    if what == "stop":
        await t.call("POST", "/semantic-caches/stop")
    elif what == "off":
        await t.call("PATCH", f"/semantic-caches/{cache}", json={"mode": "off"})
    elif what == "delete":
        await t.call("DELETE", f"/semantic-caches/{cache}", 204)
    else:
        body = {"all": {}, "key": {"api_key_id": t.key_id}, "project": {"project": "shop"},
                "end_user": {"end_user": "ann"}}[what]  # fmt: skip
        await t.call("POST", f"/semantic-caches/{cache}/purge", json=body)


@pytest.mark.parametrize("what", ["all", "key", "project", "end_user", "stop", "off", "delete"])
async def test_an_answer_being_written_is_not_stored_after_a_removal(
    ordered: Tenant, what: str
) -> None:
    cache = await allow(ordered)
    await slow_answers(ordered)
    early = asyncio.create_task(ask(ordered, **WHO))
    await lookups(ordered, 1)
    await remove(ordered, cache, what)
    assert (await early).status_code == 200  # the client gets its answer all the same
    assert await stored(ordered, cache) == 0
    if what in ("stop", "off", "delete"):
        return
    # Whoever asks after the removal fills the cache as always.
    await ordered.heal("anthropic-sim")
    assert await result(ordered, AGAIN, **WHO) == "miss"
    assert await result(ordered, ASK, **WHO) == "hit"


@pytest.mark.parametrize("what", ["all", "end_user"])
async def test_a_question_being_embedded_counts_as_begun(ordered: Tenant, what: str) -> None:
    cache = await allow(ordered)
    await ordered.policy(models=["sim-claude-small"], attempt_timeout_ms=8000,
                         deadline_ms=20000)  # fmt: skip
    await ordered.fault("openai-sim", None, latency_ms=1000)
    early = asyncio.create_task(ask(ordered, **WHO))

    async def begun() -> int:
        async with ordered.container.db.sessions() as db:
            query = select(func.count()).where(GatewayRequest.team_id == ordered.team_id)
            return int(await db.scalar(query) or 0)

    assert await eventually(begun, lambda n: n == 1) == 1
    await remove(ordered, cache, what)
    assert (await early).status_code == 200
    assert await stored(ordered, cache) == 0


async def test_others_keep_their_answers_when_one_user_is_removed(ordered: Tenant) -> None:
    cache = await allow(ordered)
    bob: Any = {"headers": {"X-Relay-End-User": "bob"}}
    for who in (WHO, bob):
        assert await result(ordered, **who) == "miss"
    await remove(ordered, cache, "end_user")
    assert await result(ordered, AGAIN, **bob) == "hit"
    assert await stored(ordered, cache) == 1


async def test_many_at_once_two_gateways_and_several_removals(
    ordered: Tenant, rust: GatewayProcess, database_url: str, redis_url: str
) -> None:
    cache = await allow(ordered)
    await slow_answers(ordered)
    other = await GatewayProcess(database_url, redis_url).ready()

    async def at(gateway: GatewayProcess, text: str) -> str:
        body = {"model": "relay/auto", "messages": [{"role": "user", "content": text}],
                "temperature": 0, "max_tokens": 200, "relay": {"semantic_cache": True}}  # fmt: skip
        headers = {"Authorization": f"Bearer {ordered.key}", **WHO["headers"]}
        response = await http.post(f"{gateway.url}/v1/chat/completions", headers=headers, json=body)
        assert response.status_code == 200, response.text
        return response.headers["x-relay-semantic-cache"]

    def both(verb: str) -> list[asyncio.Task[str]]:
        return [asyncio.create_task(at(g, f"How do I {verb} the {topic}?"))
                for topic in TOPICS for g in (rust, other)]  # fmt: skip

    try:
        async with httpx.AsyncClient(timeout=30) as http:
            first = both("print")
            await lookups(ordered, len(first))
            await remove(ordered, cache, "end_user")
            await asyncio.sleep(0.1)
            second = both("archive")
            await lookups(ordered, len(first) + len(second))
            for what in ("project", "key"):
                await remove(ordered, cache, what)
            await asyncio.sleep(0.1)
            third = both("forward")  # after the last removal
            assert set(await asyncio.gather(*first, *second)) == {"miss"}
            await asyncio.gather(*third)
            assert await stored(ordered, cache) == len(third)
            await ordered.heal("anthropic-sim")
            for gateway in (rust, other):
                assert await at(gateway, "How do I forward the parcel?") == "hit"
                assert await at(gateway, "How do I print the parcel?") in ("miss", "hit")
    finally:
        assert await asyncio.to_thread(other.stop) == 0, other.output()


async def test_a_store_that_forgot_the_removal_refuses_what_was_begun(ordered: Tenant) -> None:
    """Redis came back empty, or the mark expired: nobody can say what was removed meanwhile."""
    cache = await allow(ordered)
    await slow_answers(ordered)
    early = asyncio.create_task(ask(ordered, **WHO))
    await lookups(ordered, 1)
    await remove(ordered, cache, "end_user")
    await ordered.container.redis.delete(f"sem:since:{cache}")
    assert (await early).status_code == 200
    assert await stored(ordered, cache) == 0
    await asyncio.sleep(0.1)
    await ordered.heal("anthropic-sim")
    assert await result(ordered, AGAIN, **WHO) == "miss"
    assert await result(ordered, ASK, **WHO) == "hit"


async def test_a_gateway_that_dies_or_starts_anew_brings_nothing_back(
    ordered: Tenant, database_url: str, redis_url: str
) -> None:
    cache = await allow(ordered)
    await slow_answers(ordered, 2000)
    gateway = await GatewayProcess(database_url, redis_url).ready()
    body = {"model": "relay/auto", "messages": [{"role": "user", "content": ASK}],
            "temperature": 0, "max_tokens": 200, "relay": {"semantic_cache": True}}  # fmt: skip
    headers = {"Authorization": f"Bearer {ordered.key}", **WHO["headers"]}
    async with httpx.AsyncClient(timeout=30) as http:
        early = asyncio.create_task(
            http.post(f"{gateway.url}/v1/chat/completions", headers=headers, json=body)
        )
        await lookups(ordered, 1)
        await remove(ordered, cache, "end_user")
        # A shutdown lets the request finish, which must not store its answer either.
        assert await asyncio.to_thread(gateway.stop) == 0, gateway.output()
        await asyncio.gather(early, return_exceptions=True)
    assert await stored(ordered, cache) == 0
    await ordered.heal("anthropic-sim")
    assert await result(ordered, AGAIN, **WHO) == "miss"
    assert await result(ordered, ASK, **WHO) == "hit"


async def test_a_removal_misses_nothing_while_others_expire(ordered: Tenant) -> None:
    """More than one batch, and the front of the list goes away between two of them."""
    cache = await allow(ordered)
    redis = ordered.container.redis
    names = [f"{cache}|k|shop|{'ann' if n % 2 else 'bob'}|part|{n:04}|10" for n in range(900)]
    await redis.zadd(f"sem:r:{cache}", {m: 10**13 + n for n, m in enumerate(names)})
    await redis.zadd("sem:all", {m: 10**13 + n for n, m in enumerate(names)})
    before = await redis.incrby("sem:bytes", 9000)
    store = SemanticStore(redis)
    real = store._purge

    async def meanwhile(*a: Any, **kw: Any) -> Any:
        found = await real(*a, **kw)
        for member in await redis.zrange(f"sem:r:{cache}", 0, 99):
            await redis.zrem(f"sem:r:{cache}", member)
        return found

    store._purge = meanwhile  # type: ignore[assignment]
    await store.purge(cache, end_user="ann")  # type: ignore[arg-type]
    left = [str(m) for m in await redis.zrange(f"sem:r:{cache}", 0, -1)]
    assert not [m for m in left if "|ann|" in m]
    assert await redis.get("sem:bytes") is not None and before >= 9000
    await redis.zrem("sem:all", *names)
    await redis.incrby("sem:bytes", -int(await redis.get("sem:bytes")))


async def test_a_removal_that_failed_says_so_and_can_be_repeated(
    ordered: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = await allow(ordered)
    assert await result(ordered, **WHO) == "miss"

    async def down(*a: Any, **kw: Any) -> int:
        raise ConnectionError("redis is away")

    with monkeypatch.context() as broken:
        broken.setattr(SemanticStore, "purge", down)
        gone = await ordered.http.delete(ordered.path(f"/semantic-caches/{cache}"))
        assert gone.status_code == 503
    assert await stored(ordered, cache) == 1
    await remove(ordered, cache, "delete")  # still there to be deleted
    assert await stored(ordered, cache) == 0
