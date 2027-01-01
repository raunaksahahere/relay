"""Failure handling through the public API, with deterministic faults."""

import asyncio
import contextlib
import re

import httpx
import pytest
from sqlalchemy import select

from app.main import create_app
from app.models import CircuitBreakerEvent
from tests.conftest import ENGINE, THREE, GatewayProcess, Tenant, eventually, running
from tests.integration.test_gateway import sse

pytestmark = pytest.mark.integration


async def attempts(t: Tenant, r) -> list[tuple[str, str, str | None]]:
    detail = await t.request(r)
    return [(a["provider"], a["status"], a["error_class"]) for a in detail["attempts"]]


async def test_healthy_primary(ordered: Tenant):
    r = await ordered.chat()
    assert await attempts(ordered, r) == [("openai-sim", "success", None)]


@pytest.mark.parametrize(
    ("mode", "error"),
    [("http_500", "internal"), ("http_503", "unavailable"), ("rate_limit", "rate_limited"),
     ("connection", "connection"), ("invalid_credentials", "invalid_credentials")],
)  # fmt: skip
async def test_falls_back_without_charge(ordered: Tenant, mode, error):
    await ordered.fault("openai-sim", mode)
    r = await ordered.chat()
    assert r.status_code == 200
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    assert r.headers["x-relay-fallback-count"] == "1"
    detail = await ordered.request(r)
    first, second = detail["attempts"]
    assert (first["status"], first["error_class"], first["cost_micro"]) == ("failed", error, 0)
    assert second["is_fallback"] is True
    # Only the attempt that answered is in the ledger.
    assert [e["provider"] for e in detail["ledger"]] == ["anthropic-sim"]


async def test_timeout_falls_back_and_is_charged_as_unknown(ordered: Tenant):
    await ordered.fault("openai-sim", "timeout")
    r = await ordered.chat()
    assert r.status_code == 200
    detail = await ordered.request(r)
    first = detail["attempts"][0]
    assert first["error_class"] == "timeout" and 290 <= first["latency_ms"] < 600
    assert first["cost_status"] == "unknown" and first["cost_micro"] > 0
    assert detail["ledger"][0]["cost_micro"] == detail["ledger"][0]["estimated_micro"]


async def test_timeout_is_not_repeated_on_the_same_provider(ordered: Tenant):
    await ordered.policy(models=THREE, max_retries=3)
    await ordered.fault("openai-sim", "timeout")
    r = await ordered.chat()
    assert [a[0] for a in await attempts(ordered, r)] == ["openai-sim", "anthropic-sim"]


async def test_fallback_after_timeout_can_be_disabled(ordered: Tenant):
    await ordered.policy(models=THREE, fallback_on_timeout=False)
    await ordered.fault("openai-sim", "timeout")
    r = await ordered.chat()
    assert r.status_code == 504 and len(await attempts(ordered, r)) == 1


async def test_retry_then_success(ordered: Tenant):
    await ordered.policy(models=THREE, max_retries=1)
    await ordered.fault("openai-sim", "http_500", remaining=1, latency_ms=1)
    r = await ordered.chat()
    assert await attempts(ordered, r) == [
        ("openai-sim", "failed", "internal"), ("openai-sim", "success", None)]  # fmt: skip
    assert r.headers["x-relay-fallback-count"] == "0"


async def test_two_failures_reach_the_third_provider(ordered: Tenant):
    await ordered.fault("openai-sim", "http_500")
    await ordered.fault("anthropic-sim", "http_503")
    r = await ordered.chat()
    assert r.headers["x-relay-provider"] == "ollama-sim"
    assert r.headers["x-relay-fallback-count"] == "2"


async def test_all_providers_failing(ordered: Tenant):
    for slug in ordered.providers:
        if slug.endswith("-sim"):
            await ordered.fault(slug, "http_500")
    r = await ordered.chat()
    assert r.status_code == 502
    error = r.json()["error"]
    assert error["code"] == "provider_error" and error["request_id"]
    detail = await ordered.request(r)
    assert detail["status"] == "error" and detail["cost_micro"] == 0 and detail["ledger"] == []


async def test_max_fallbacks(ordered: Tenant):
    await ordered.policy(models=THREE, max_fallbacks=0)
    await ordered.fault("openai-sim", "http_500")
    r = await ordered.chat()
    assert r.status_code == 502 and len(await attempts(ordered, r)) == 1


async def test_policy_refusals_are_not_routed_around(ordered: Tenant):
    await ordered.fault("openai-sim", "content_policy")
    r = await ordered.chat()
    assert r.status_code == 400 and r.json()["error"]["code"] == "content_policy_violation"
    assert len(await attempts(ordered, r)) == 1


async def test_total_deadline(ordered: Tenant):
    await ordered.policy(models=THREE, deadline_ms=1000, attempt_timeout_ms=600)
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await ordered.fault(slug, "timeout")
    r = await ordered.chat()
    assert r.status_code == 504
    detail = await ordered.request(r)
    assert 990 <= detail["latency_ms"] < 1500
    # The second attempt gets only the time that is left.
    assert [a["provider"] for a in detail["attempts"]] == ["openai-sim", "anthropic-sim"]


async def test_circuit_opens_skips_and_recovers(ordered: Tenant, container):
    provider = ordered.providers["openai-sim"]["id"]
    await ordered.call("PATCH", f"/providers/{provider}",
                       json={"breaker_threshold": 2, "breaker_open_ms": 1000, "breaker_probes": 1})  # fmt: skip
    await ordered.fault("openai-sim", "http_500")
    for _ in range(2):
        assert len(await attempts(ordered, await ordered.chat())) == 2
    skipped = await ordered.chat()
    detail = await ordered.request(skipped)
    assert [a["provider"] for a in detail["attempts"]] == ["anthropic-sim"]
    excluded = next(c for c in detail["routing"]["candidates"] if c["provider"] == "openai-sim")
    assert excluded["excluded"] == "circuit_open"
    # Being skipped by routing is not a fallback: nothing failed in this request.
    assert skipped.headers["x-relay-fallback-count"] == "0"

    await ordered.heal("openai-sim")
    await asyncio.sleep(1.3)
    probe = await ordered.chat()
    assert (await ordered.request(probe))["attempts"][0]["is_probe"] is True
    assert probe.headers["x-relay-provider"] == "openai-sim"

    async def transitions() -> list[tuple[str, str]]:
        async with container.db.sessions() as db:
            rows = await db.execute(
                select(CircuitBreakerEvent.from_state, CircuitBreakerEvent.to_state)
                .where(CircuitBreakerEvent.team_id == ordered.team_id)
                .order_by(CircuitBreakerEvent.created_at)
            )
        return [tuple(r) for r in rows]

    # Written in the background.
    expected = [("closed", "open"), ("open", "half_open"), ("half_open", "closed")]
    assert sorted(await eventually(transitions, lambda t: len(t) >= 3)) == sorted(expected)


async def test_rate_limited_provider_does_not_open_the_circuit(ordered: Tenant, container):
    await ordered.fault("openai-sim", "rate_limit")
    for _ in range(8):
        await ordered.chat()
    key = f"cb:{{{ordered.providers['openai-sim']['id']}}}"
    assert (await container.redis.hget(key, "state")) in (None, "closed")


async def test_stream_fails_over_before_the_first_token(ordered: Tenant):
    await ordered.fault("openai-sim", "http_500")
    r = await ordered.chat(stream=True)
    assert r.status_code == 200 and r.headers["x-relay-provider"] == "anthropic-sim"
    assert r.text.endswith("data: [DONE]\n\n")


async def test_interrupted_stream_never_mixes_providers(ordered: Tenant):
    await ordered.fault("openai-sim", "mid_stream", latency_ms=2)
    r = await ordered.chat(stream=True)
    events = sse(r.text)
    assert "[DONE]" not in events
    assert events[-1]["error"]["code"] == "stream_interrupted"
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events[:-1])
    assert "openai-sim" in text and "anthropic-sim" not in text
    detail = await ordered.request(r)
    assert detail["status"] == "interrupted" and len(detail["attempts"]) == 1
    assert detail["cost_status"] == "estimated" and detail["cost_micro"] > 0


async def test_client_disconnect_mid_stream(ordered: Tenant, gateway: str, container):
    """Closing the socket must stop upstream, charge what was produced and free the slot."""
    await ordered.fault("openai-sim", None, latency_ms=400)
    payload = {"model": "relay/auto", "max_tokens": 300, "stream": True,
               "messages": [{"role": "user", "content": "long"}]}  # fmt: skip
    async with (
        httpx.AsyncClient() as http,
        http.stream("POST", f"{gateway}/v1/chat/completions", json=payload,
                    headers={"Authorization": f"Bearer {ordered.key}"}) as r,
    ):  # fmt: skip
        request_id = r.headers["x-relay-request-id"]
        async for line in r.aiter_lines():
            if '"content"' in line:
                break
    detail = await eventually(
        lambda: ordered.call("GET", f"/requests/{request_id}"), lambda d: d["status"] == "cancelled"
    )
    assert detail["attempts"][0]["status"] == "cancelled"
    assert await container.redis.zcard(f"conc:{ordered.providers['openai-sim']['id']}") == 0
    for b in await ordered.call("GET", "/budgets"):
        assert b["reserved_micro"] == 0


async def test_client_disconnect_before_answer(ordered: Tenant, gateway: str, container):
    await ordered.policy(models=THREE, attempt_timeout_ms=3000)
    await ordered.fault("openai-sim", None, latency_ms=2000)
    async with httpx.AsyncClient(timeout=0.3) as http:
        with pytest.raises(httpx.ReadTimeout):
            await http.post(
                f"{gateway}/v1/chat/completions",
                headers={"Authorization": f"Bearer {ordered.key}"},
                json={"model": "relay/auto", "messages": [{"role": "user", "content": "x"}]},
            )
    listed = await eventually(
        lambda: ordered.call("GET", "/requests"),
        lambda page: [i["status"] for i in page["items"]] == ["cancelled"],
    )
    assert listed["items"][0]["attempt_count"] == 1
    assert await container.redis.zcard(f"conc:{ordered.providers['openai-sim']['id']}") == 0


async def test_concurrency_limit_moves_on_to_the_next_provider(ordered: Tenant):
    provider = ordered.providers["openai-sim"]["id"]
    await ordered.call("PATCH", f"/providers/{provider}", json={"max_concurrency": 1})
    # The slot must stay taken until all three have been routed, on a slow CI runner too.
    await ordered.policy(attempt_timeout_ms=3000)
    await ordered.fault("openai-sim", None, latency_ms=1500)
    done = await asyncio.gather(*(ordered.chat() for _ in range(3)))
    used = sorted(r.headers["x-relay-provider"] for r in done)
    assert used.count("openai-sim") == 1 and used.count("anthropic-sim") == 2


async def test_routing_reasons_are_stored(ordered: Tenant):
    disabled = ordered.providers["anthropic-sim"]["id"]
    await ordered.call("PATCH", f"/providers/{disabled}", json={"enabled": False})
    routing = (await ordered.request(await ordered.chat()))["routing"]
    reasons = {c["provider"]: c["excluded"] for c in routing["candidates"]}
    assert reasons == {"openai-sim": None, "anthropic-sim": "provider_disabled",
                       "ollama-sim": None}  # fmt: skip


async def test_local_only_never_leaves_the_machine(ordered: Tenant):
    await ordered.call("PATCH", "", json={"local_only": True})
    r = await ordered.chat()
    assert r.headers["x-relay-provider"] == "ollama-sim"
    await ordered.fault("ollama-sim", "http_500")
    assert (await ordered.chat()).status_code == 502


@contextlib.asynccontextmanager
async def engine_with(make_settings, database: str, redis: str, **override: str):
    """A separate instance of the engine under test whose database or Redis is unreachable."""
    if ENGINE == "rust":
        urls = {"database_url": database, "redis_url": redis, **override}
        gateway = await GatewayProcess(**urls).ready("/health/live")
        async with httpx.AsyncClient(base_url=gateway.url, timeout=20) as http:
            yield http
        assert gateway.stop() == 0
        return
    app = create_app(make_settings(**override))
    async with running(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http


async def ask(http: httpx.AsyncClient, key: str) -> httpx.Response:
    return await http.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "relay/auto", "messages": [{"role": "user", "content": "x"}]},
    )


async def test_redis_outage_fails_closed(make_settings, database_url, redis_url, ordered: Tenant):
    down = {"redis_url": "redis://127.0.0.1:1/0"}
    async with engine_with(make_settings, database_url, redis_url, **down) as http:
        r = await ask(http, ordered.key)
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "rate_limiter_unavailable"
        assert (await http.get("/health/ready")).status_code == 503
        assert (await http.get("/health/live")).status_code == 200


async def test_postgres_outage_refuses_cleanly(
    make_settings, database_url, redis_url, ordered: Tenant
):
    down = {"database_url": "postgresql+asyncpg://relay:relay@127.0.0.1:1/none"}
    async with engine_with(make_settings, database_url, redis_url, **down) as http:
        r = await ask(http, ordered.key)
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "auth_unavailable"
        assert not re.search("asyncpg|sqlx|127.0.0.1", r.text)
