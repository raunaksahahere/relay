"""The Rust gateway's own responsibilities: the private endpoint, isolation, crashes, outages."""

import asyncio
import contextlib
import hashlib
import json
import signal
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import grpc
import httpx
import jwt
import pytest
from cryptography.fernet import Fernet
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as otlp
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2_grpc as otlp_grpc
from sqlalchemy import select, update

from app.models import (
    BudgetPeriod,
    BudgetReservation,
    GatewayRequest,
    Provider,
    RateLimitPolicy,
    Team,
    UsageLedger,
)
from app.repositories.config import bump_config
from app.workers.main import reconcile
from tests.conftest import (
    INTERNAL_KEY,
    PG,
    ROLE_PASSWORD,
    THREE,
    GatewayProcess,
    Pipe,
    Tenant,
    eventually,
    free_port,
    only_rust,
)

pytestmark = pytest.mark.integration

HI = {"model": "relay/auto", "max_tokens": 300, "messages": [{"role": "user", "content": "hi"}]}


@contextlib.asynccontextmanager
async def another(database_url: str, redis_url: str, **env: Any):
    gateway = await GatewayProcess(database_url, redis_url, **env).ready()
    try:
        yield gateway
    finally:
        if gateway.process.poll() is None:
            # In a thread: what it flushes on the way out may be received on this event loop.
            assert await asyncio.to_thread(gateway.stop) == 0, gateway.output()


async def post(url: str, key: str, **body: Any) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as http:
        headers = {"Authorization": f"Bearer {key}"}
        return await http.post(f"{url}/v1/chat/completions", headers=headers, json={**HI, **body})


async def reserved(t: Tenant) -> int:
    return sum(b["reserved_micro"] for b in await t.call("GET", "/budgets"))


async def only_request(t: Tenant) -> dict[str, Any]:
    async with t.container.db.sessions() as db:  # the request list hides unfinished ones
        ids = list(await db.scalars(
            select(GatewayRequest.id).where(GatewayRequest.team_id == t.team_id)
        ))  # fmt: skip
    (request_id,) = ids
    return await t.call("GET", f"/requests/{request_id}")


async def slow_primary(t: Tenant, latency_ms: int, **policy: Any) -> None:
    """A team with a budget whose first provider takes a while."""
    budget = {"name": "daily", "period": "daily", "limit_usd": "1"}
    await t.call("POST", "/budgets", 201, json=budget)
    await t.fault("openai-sim", None, latency_ms=latency_ms)
    await t.policy(models=THREE, strategy="priority", **policy)


# --- the private endpoint ----------------------------------------------------


def token(body: bytes, op: str, team: Any, key: str = INTERNAL_KEY, **change: Any) -> str:
    claims = {
        "iss": "relay-api", "aud": "relay-gateway", "exp": time.time() + 30, "sub": str(uuid4()),
        "team": str(team), "op": op, "body": hashlib.sha256(body).hexdigest(), **change,
    }  # fmt: skip
    return jwt.encode(claims, key, algorithm="HS256")


async def internal(rust: GatewayProcess, path: str, credential: str, body: bytes):
    async with httpx.AsyncClient() as http:
        headers = {"Authorization": f"Bearer {credential}"}
        return await http.post(f"{rust.internal_url}{path}", headers=headers, content=body)


@only_rust
async def test_private_endpoint_needs_a_valid_service_token(tenant: Tenant, rust: GatewayProcess):
    body, team, chat = json.dumps(HI).encode(), tenant.team_id, "/internal/v1/chat"
    bad = {
        "nonsense": "x",
        "a customer's API key": tenant.key,
        "another key": token(body, "playground", team, key="x" * 40),
        "expired": token(body, "playground", team, exp=time.time() - 60),
        "another audience": token(body, "playground", team, aud="other"),
        "another issuer": token(body, "playground", team, iss="other"),
        "another body": token(b"{}", "playground", team),
        "unsigned": jwt.encode({"sub": "x"}, None, algorithm="none"),
    }
    for name, credential in bad.items():
        r = await internal(rust, chat, credential, body)
        assert (r.status_code, r.json()["error"]["code"]) == (401, "service_token_invalid"), name
    for path, op in ((chat, "preview"), ("/internal/v1/routing/preview", "playground")):
        r = await internal(rust, path, token(body, op, team), body)
        assert (r.status_code, r.json()["error"]["code"]) == (403, "operation_not_allowed")
    assert (await tenant.call("GET", "/requests"))["items"] == []
    async with httpx.AsyncClient(base_url=rust.url) as http:  # the public listener has none of it
        for path in (chat, "/internal/v1/routing/preview", "/metrics"):
            assert (await http.post(path)).status_code == 404
            assert (await http.get(path)).status_code == 404


@only_rust
async def test_operations_stay_in_their_own_kind_of_team(tenant: Tenant, rust: GatewayProcess):
    """The gateway checks this itself, whatever the dashboard API vouches for."""
    body = json.dumps(HI).encode()
    lab_id = (await tenant.call("GET", "/lab"))["lab_team_id"]
    for op, team in (("lab", tenant.team_id), ("playground", lab_id)):
        r = await internal(rust, "/internal/v1/chat", token(body, op, team), body)
        assert (r.status_code, r.json()["error"]["code"]) == (403, "sandbox_violation")
    r = await internal(rust, "/internal/v1/chat", token(body, "playground", uuid4()), body)
    assert r.status_code == 404


@only_rust
async def test_lab_with_a_real_provider_is_refused(tenant: Tenant, rust: GatewayProcess):
    lab_id = UUID((await tenant.call("GET", "/lab"))["lab_team_id"])
    async with tenant.container.db.tx() as db:
        await db.execute(
            update(Provider)
            .where(Provider.team_id == lab_id, Provider.slug == "ollama-sim")
            .values(kind="openai", base_url="http://127.0.0.1:9")
        )
        await bump_config(db, lab_id)
    result = await tenant.call("POST", "/lab/send", json={})
    assert (result["ok"], result["code"]) == (False, "sandbox_violation")


async def test_playground_ignores_identity_from_the_browser(tenant: Tenant, app):
    from tests.conftest import sign_up

    other = await sign_up(app)
    headers = {"X-Relay-Team": str(other.team_id), "Authorization": f"Bearer {tenant.key}",
               "X-Relay-User": str(uuid4()), "traceparent": f"00-{'a' * 32}-{'b' * 16}-01"}  # fmt: skip
    r = await tenant.http.post(
        tenant.path("/playground/chat/completions"), json=HI, headers=headers
    )
    assert r.status_code == 200 and r.headers["x-relay-provider"]
    detail = await tenant.request(r)
    assert detail["source"] == "playground" and detail["trace_id"] != "a" * 32
    assert (await other.call("GET", "/requests"))["items"] == []
    path = f"/api/teams/{other.team_id}/playground/chat/completions"
    assert (await tenant.http.post(path, json=HI)).status_code == 404
    for name in r.headers:
        assert "authorization" not in name
    assert INTERNAL_KEY not in r.text


async def test_playground_streams_and_cancels(tenant: Tenant, server: str):
    await slow_primary(tenant, 2000)
    url = f"{server}{tenant.path('/playground/chat/completions')}"
    cookies, headers = (
        dict(tenant.http.cookies),
        {"X-CSRF-Token": tenant.http.headers["x-csrf-token"]},
    )
    async with (
        httpx.AsyncClient(cookies=cookies, headers=headers) as http,
        http.stream("POST", url, json={**HI, "stream": True}) as r,
    ):
        started = time.monotonic()
        seen = 0
        async for line in r.aiter_lines():
            seen += line.startswith("data: ")
            if seen == 5:
                break
        assert time.monotonic() - started < 1  # chunk by chunk, not all at the end
    done = await eventually(lambda: only_request(tenant), lambda d: d["status"] != "in_progress")
    assert done["status"] == "cancelled" and done["cost_micro"] > 0
    assert await reserved(tenant) == 0


@only_rust
async def test_playground_when_the_gateway_is_down(tenant: Tenant, make_settings):
    """The dashboard says so. It never runs the request on the other engine."""
    from app.main import create_app
    from tests.conftest import running

    app = create_app(make_settings(gateway_internal_url=f"http://127.0.0.1:{free_port()}"))
    async with running(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", cookies=tenant.http.cookies,
            headers={"X-CSRF-Token": tenant.http.headers["x-csrf-token"]},
        ) as http:  # fmt: skip
            r = await http.post(tenant.path("/playground/chat/completions"), json=HI)
            assert (r.status_code, r.json()["error"]["code"]) == (503, "gateway_unavailable")
            r = await http.post(tenant.path("/lab/send"), json={})
            assert r.json()["code"] == "gateway_unavailable"
    assert (await tenant.call("GET", "/requests"))["items"] == []


@only_rust
async def test_a_wrong_shared_key_does_not_look_like_a_lost_session(tenant: Tenant, make_settings):
    from app.services.inference import InferenceClient

    client = InferenceClient(make_settings(internal_key="another-key-that-is-long-enough-0000"))
    with pytest.raises(Exception, match="refused the dashboard's token") as e:
        await client.generate("chat", "playground", tenant.team_id, uuid4(), b"{}")
    assert e.value.status == 502
    await client.close()


async def test_preview_and_live_routing_agree(ordered: Tenant):
    await ordered.fault("openai-sim", "http_500")
    policy = next(
        p for p in await ordered.call("GET", "/routing/policies") if p["alias"] == "relay/auto"
    )
    keep = {k: v for k, v in policy.items() if k not in ("id", "updated_at")}
    for strategy in ("priority", "lowest_cost", "lowest_latency", "balanced"):
        body = {"policy": {**keep, "strategy": strategy}, "input_tokens": 3, "max_tokens": 300}
        preview = await ordered.call("POST", "/routing/preview", json=body)
        live = await ordered.request(await ordered.chat(relay={"strategy": strategy}))
        assert [c["model"] for c in preview["candidates"]] == [
            c["model"] for c in live["routing"]["candidates"]
        ]
        assert preview["selected"] == live["routing"]["selected"]


@only_rust
async def test_faults_apply_only_in_the_lab_by_default(tenant: Tenant, database_url, redis_url):
    async with another(database_url, redis_url, RELAY_MOCK_FAULTS="lab") as gateway:
        await tenant.policy(models=THREE, strategy="priority")
        await tenant.fault("openai-sim", "http_500")
        r = await post(gateway.url, tenant.key)
        assert r.headers["x-relay-provider"] == "openai-sim"


# --- the restricted database role --------------------------------------------


@only_rust
async def test_database_role_is_limited(tenant: Tenant, database_url: str):
    host = PG.split("@")[1]
    name = database_url.rsplit("/", 1)[1]
    db = await asyncpg.connect(f"postgresql://relay_gateway:{ROLE_PASSWORD}@{host}/{name}")
    try:
        refused = [
            "SELECT * FROM users", "SELECT * FROM sessions", "SELECT * FROM invitations",
            "SELECT * FROM audit_logs", "UPDATE teams SET name = 'x'", "DELETE FROM usage_ledger",
            "UPDATE usage_ledger SET cost_micro = 0", "UPDATE budgets SET limit_micro = 1",
            "UPDATE api_keys SET revoked_at = NULL", "UPDATE providers SET base_url = 'x'",
            "INSERT INTO api_keys (id) VALUES (gen_random_uuid())", "CREATE TABLE x (y int)",
        ]  # fmt: skip
        for statement in refused:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await db.execute(statement)
        assert await db.fetchval("SELECT count(*) FROM teams") > 0
    finally:
        await db.close()


# --- crashes, draining and outages -------------------------------------------


@only_rust
async def test_crash_after_reservation_is_recovered(tenant: Tenant, database_url, redis_url):
    await slow_primary(tenant, 20_000, attempt_timeout_ms=30_000)
    gateway = await GatewayProcess(database_url, redis_url).ready()
    call = asyncio.create_task(post(gateway.url, tenant.key))
    held = await eventually(lambda: reserved(tenant), lambda r: r > 0)
    gateway.stop(signal.SIGKILL)
    with pytest.raises(httpx.HTTPError):
        await call
    assert (await only_request(tenant))["status"] == "in_progress"
    await reconcile(tenant.container)
    assert await reserved(tenant) == held, "a hold that may still be in use is left alone"

    past = datetime.now(UTC) - timedelta(days=1)
    async with tenant.container.db.tx() as db:
        request_id = await db.scalar(
            update(GatewayRequest).where(GatewayRequest.team_id == tenant.team_id)
            .values(created_at=past).returning(GatewayRequest.id)
        )  # fmt: skip
        await db.execute(
            update(BudgetReservation).where(BudgetReservation.request_id == request_id)
            .values(expires_at=past)
        )  # fmt: skip
    await reconcile(tenant.container)
    await reconcile(tenant.container)
    detail = await tenant.call("GET", f"/requests/{request_id}")
    assert detail["error_code"] == "orphaned"
    (entry,) = detail["ledger"]
    assert (entry["cost_status"], entry["cost_micro"]) == ("unknown", held)
    assert await reserved(tenant) == 0
    for budget in await tenant.call("GET", "/budgets"):
        assert budget["spent_micro"] == held


@only_rust
async def test_sigterm_lets_open_streams_finish(tenant: Tenant, database_url, redis_url):
    await slow_primary(tenant, 1500)
    async with another(database_url, redis_url) as gateway:
        call = asyncio.create_task(post(gateway.url, tenant.key, stream=True))
        await asyncio.sleep(1.0)
        gateway.process.send_signal(signal.SIGTERM)
        r = await call
        assert r.text.endswith("data: [DONE]\n\n")
        assert await asyncio.to_thread(gateway.process.wait, 10) == 0
    assert (await only_request(tenant))["status"] == "success"


@only_rust
async def test_drain_limit_settles_what_is_still_open(tenant: Tenant, database_url, redis_url):
    await slow_primary(tenant, 20_000, attempt_timeout_ms=30_000)
    async with another(database_url, redis_url, RELAY_GATEWAY_DRAIN_SECONDS=1) as gateway:
        call = asyncio.create_task(post(gateway.url, tenant.key))
        await eventually(lambda: reserved(tenant), lambda r: r > 0)
        started = time.monotonic()
        assert await asyncio.to_thread(gateway.stop) == 0
        assert time.monotonic() - started < 5
        await asyncio.gather(call, return_exceptions=True)
    detail = await only_request(tenant)
    assert detail["status"] == "cancelled" and detail["ledger"][0]["cost_status"] == "unknown"
    assert await reserved(tenant) == 0


@only_rust
async def test_requests_beyond_the_in_flight_limit_are_refused(
    tenant: Tenant, database_url, redis_url
):
    await slow_primary(tenant, 700)
    async with another(database_url, redis_url, RELAY_GATEWAY_MAX_IN_FLIGHT=1) as gateway:
        first = asyncio.create_task(post(gateway.url, tenant.key))
        await eventually(lambda: reserved(tenant), lambda r: r > 0)
        refused = await post(gateway.url, tenant.key)
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "overloaded"
        assert refused.headers["retry-after"] == "1"
        assert (await first).status_code == 200
        # The place is given back, and the refused request left no trace in the books.
        assert (await post(gateway.url, tenant.key)).status_code == 200
    assert await reserved(tenant) == 0


def through(url: str, port: int) -> str:
    """The same address by way of a Pipe."""
    old = url.rsplit(":", 1)[1].split("/")[0]
    return url.replace(f":{old}/", f":{port}/")


@only_rust
async def test_postgres_lost_during_a_request(tenant: Tenant, database_url, redis_url):
    """The answer is delivered. The hold remains, and the reconciler charges it once."""
    await slow_primary(tenant, 700)
    async with Pipe(int(PG.rsplit(":", 1)[1])) as pipe:
        async with another(through(database_url, pipe.port), redis_url) as gateway:
            call = asyncio.create_task(post(gateway.url, tenant.key))
            held = await eventually(lambda: reserved(tenant), lambda r: r > 0)
            pipe.cut()
            r = await call
            assert r.status_code == 200
            assert await reserved(tenant) == held
            r = await post(gateway.url, tenant.key)
            assert (r.status_code, r.json()["error"]["code"]) == (503, "auth_unavailable")
            pipe.restore()
            assert (await post(gateway.url, tenant.key)).status_code == 200


@only_rust
async def test_short_postgres_outage_is_ridden_out(tenant: Tenant, database_url, redis_url):
    await slow_primary(tenant, 600)
    async with Pipe(int(PG.rsplit(":", 1)[1])) as pipe:
        async with another(through(database_url, pipe.port), redis_url) as gateway:
            call = asyncio.create_task(post(gateway.url, tenant.key))
            await eventually(lambda: reserved(tenant), lambda r: r > 0)
            pipe.cut()
            await asyncio.sleep(1.0)
            pipe.restore()
            assert (await call).status_code == 200
    detail = await only_request(tenant)
    assert detail["status"] == "success" and len(detail["ledger"]) == 1
    assert await reserved(tenant) == 0


@only_rust
async def test_redis_lost_during_a_request(tenant: Tenant, database_url, redis_url):
    """Open requests finish and are charged. New ones are refused, because quotas cannot be
    checked, and service returns with Redis."""
    await slow_primary(tenant, 700)
    async with Pipe(int(redis_url.rsplit(":", 1)[1].split("/")[0])) as pipe:
        async with another(database_url, through(redis_url, pipe.port)) as gateway:
            call = asyncio.create_task(post(gateway.url, tenant.key, stream=True))
            await eventually(lambda: reserved(tenant), lambda r: r > 0)
            pipe.cut()
            r = await call
            assert r.text.endswith("data: [DONE]\n\n")
            assert await reserved(tenant) == 0
            r = await post(gateway.url, tenant.key)
            assert (r.status_code, r.json()["error"]["code"]) == (503, "rate_limiter_unavailable")
            pipe.restore()

            async def status() -> int:
                return (await post(gateway.url, tenant.key)).status_code

            assert await eventually(status, lambda s: s == 200) == 200


@only_rust
async def test_fail_open_is_a_choice_and_budgets_still_hold(tenant: Tenant, database_url):
    """Without Redis, RELAY_RATE_LIMIT_FAIL_MODE=open skips quotas but never the budget."""
    nowhere = "redis://127.0.0.1:1/0"
    env = {"RELAY_RATE_LIMIT_FAIL_MODE": "open", "RELAY_MOCK_FAULTS": "lab"}
    gateway = await GatewayProcess(database_url, nowhere, **env).ready("/health/live")
    try:
        assert (await post(gateway.url, tenant.key)).status_code == 200
        for b in await tenant.call("GET", "/budgets"):
            await tenant.call("DELETE", f"/budgets/{b['id']}", 204)
        budget = {"name": "none", "period": "daily", "limit_usd": "0.000001"}
        await tenant.call("POST", "/budgets", 201, json=budget)
        assert (await post(gateway.url, tenant.key, model="sim-gpt-large")).status_code == 402
    finally:
        assert gateway.stop() == 0


# --- clients and data that misbehave -----------------------------------------


@only_rust
async def test_reader_that_stops_reading(tenant: Tenant, rust: GatewayProcess, container):
    """It holds no memory or provider slot beyond the idle timeout, and pays for its answer."""
    from tests.contract.test_upstreams import connect
    from tests.contract.upstream import Answer, upstream
    from tests.contract.upstream import sse as frames

    big = {"choices": [{"delta": {"content": "x" * 50_000}}]}
    async with upstream(Answer(body=frames(*[big] * 400))) as fake:
        await connect(tenant, "openai", fake)
        reader, writer = await asyncio.open_connection("127.0.0.1", rust.port, limit=1024)
        body = json.dumps({**HI, "stream": True}).encode()
        writer.write(
            f"POST /v1/chat/completions HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {tenant.key}\r\n"
            f"content-length: {len(body)}\r\n\r\n".encode()
            + body
        )
        await reader.read(100)
        await asyncio.wait_for(fake.hung_up_or_done(), 8)
        done = await eventually(
            lambda: only_request(tenant), lambda d: d["status"] != "in_progress"
        )
        writer.close()
    assert done["status"] == "cancelled" and done["cost_status"] == "estimated"
    assert await container.redis.zcard(f"conc:{tenant.providers['openai']['id']}") == 0


async def test_nul_characters_do_not_lose_the_record(tenant: Tenant):
    await tenant.call("PATCH", "", json={"log_content": True})
    r = await tenant.chat(messages=[{"role": "user", "content": "a\0b"}])
    assert r.status_code == 200
    assert (await tenant.request(r))["content"]["messages"][0]["content"] == "a\ufffdb"


async def test_unreadable_credential_falls_back(tenant: Tenant):
    from tests.contract.test_upstreams import connect
    from tests.contract.upstream import Answer, upstream

    async with upstream(Answer()) as fake:
        await connect(tenant, "openai", fake)
        async with tenant.container.db.tx() as db:
            lost = Fernet(Fernet.generate_key()).encrypt(b"sk-lost").decode()
            await db.execute(
                update(Provider)
                .where(Provider.id == UUID(tenant.providers["openai"]["id"]))
                .values(credential_ciphertext=lost)
            )
            await bump_config(db, tenant.team_id)
        r = await tenant.chat()
        assert fake.requests == []
    assert r.headers["x-relay-provider"] == "anthropic-sim"
    detail = await tenant.request(r)
    assert detail["attempts"][0]["error_class"] == "invalid_credentials"
    assert detail["attempts"][0]["cost_micro"] == 0


# --- shared state ------------------------------------------------------------


@only_rust
async def test_both_engines_draw_on_the_same_quota_and_budget(tenant: Tenant, app):
    """During a switch both may serve. Together they must not grant more than one would."""
    await tenant.call(
        "PUT", "/rate-limits", json={"api_key_id": tenant.key_id, "rpm": 1, "rpm_burst": 10}
    )
    python = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    headers = {"Authorization": f"Bearer {tenant.key}"}
    calls = [
        http.post("/v1/chat/completions", headers=headers, json=HI)
        for http in (python, tenant.http) * 20
    ]
    codes = [r.status_code for r in await asyncio.gather(*calls)]
    assert (codes.count(200), codes.count(429)) == (10, 30)
    async with tenant.container.db.tx() as db:
        await db.execute(
            update(RateLimitPolicy)
            .where(RateLimitPolicy.api_key_id == UUID(tenant.key_id))
            .values(rpm=None, rpm_burst=None)
        )
        await bump_config(db, tenant.team_id)
    for b in await tenant.call("GET", "/budgets"):
        await tenant.call("DELETE", f"/budgets/{b['id']}", 204)
    budget = {"name": "small", "period": "daily", "limit_usd": "0.01"}
    await tenant.call("POST", "/budgets", 201, json=budget)
    calls = [
        http.post("/v1/chat/completions", headers=headers, json={**HI, "model": "sim-gpt-large"})
        for http in (python, tenant.http) * 25
    ]
    codes = [r.status_code for r in await asyncio.gather(*calls)]
    assert set(codes) == {200, 402}
    (b,) = await tenant.call("GET", "/budgets")
    assert b["reserved_micro"] == 0 and b["spent_micro"] <= b["limit_micro"]
    async with tenant.container.db.sessions() as db:
        period = await db.scalar(
            select(BudgetPeriod).where(BudgetPeriod.budget_id == UUID(b["id"]))
        )
        entries = list(
            await db.scalars(select(UsageLedger).where(UsageLedger.team_id == tenant.team_id))
        )
    assert period.spent_micro == sum(e.cost_micro for e in entries)
    await python.aclose()


@only_rust
async def test_cache_entries_work_across_engines(tenant: Tenant, app):
    await tenant.call("PATCH", "/cache", json={"cache_enabled": True})
    python = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    for first, second, text in (
        (python, tenant.http, "one é"),
        (tenant.http, python, "two \u2028"),
    ):
        body = {**HI, "temperature": 0, "messages": [{"role": "user", "content": text}]}
        headers = {"Authorization": f"Bearer {tenant.key}"}
        a = await first.post("/v1/chat/completions", headers=headers, json=body)
        b = await second.post("/v1/chat/completions", headers=headers, json=body)
        assert (a.headers["x-relay-cache"], b.headers["x-relay-cache"]) == ("miss", "hit")
        assert a.json()["choices"] == b.json()["choices"]
    await python.aclose()


# --- traces ------------------------------------------------------------------


class Collector(otlp_grpc.TraceServiceServicer):
    def __init__(self) -> None:
        self.spans: list[Any] = []
        self.services: set[str] = set()

    async def Export(self, request, context):
        for resource in request.resource_spans:
            for a in resource.resource.attributes:
                if a.key == "service.name":
                    self.services.add(a.value.string_value)
            for scope in resource.scope_spans:
                assert scope.scope.name == "relay.gateway"
                self.spans += scope.spans
        return otlp.ExportTraceServiceResponse()


@only_rust
async def test_traces_are_exported_without_prompts(tenant: Tenant, database_url, redis_url):
    collector, port = Collector(), free_port()
    server = grpc.aio.server()
    otlp_grpc.add_TraceServiceServicer_to_server(collector, server)
    server.add_insecure_port(f"127.0.0.1:{port}")
    await server.start()
    secret, parent = "a-very-private-question", "c" * 32
    async with another(
        database_url, redis_url, RELAY_OTEL_ENDPOINT=f"http://127.0.0.1:{port}"
    ) as gateway:
        async with httpx.AsyncClient() as http:
            await http.get(f"{gateway.url}/health/ready")
            r = await http.post(
                f"{gateway.url}/v1/chat/completions",
                json={**HI, "messages": [{"role": "user", "content": secret}]},
                headers={"Authorization": f"Bearer {tenant.key}",
                         "traceparent": f"00-{parent}-{'d' * 16}-01"},
            )  # fmt: skip
        assert r.status_code == 200 and r.json()["relay"]["trace_id"] == parent
    log = gateway.output()
    await server.stop(1)
    names = {s.name for s in collector.spans}
    assert collector.spans, log
    assert names >= {
        "gateway.request", "auth.api_key", "rate_limit", "routing.decide", "budget.reserve",
        "provider.attempt", "usage.settle",
    }  # fmt: skip
    assert collector.services == {"relay-gateway"}
    assert {s.trace_id.hex() for s in collector.spans} == {parent}
    everything = "".join(str(s) for s in collector.spans) + log
    assert secret not in everything and tenant.key not in everything


@only_rust
async def test_a_sandbox_team_has_no_public_access(tenant: Tenant):
    """Even an API key planted in a sandbox does not open it."""
    lab_id = UUID((await tenant.call("GET", "/lab"))["lab_team_id"])
    async with tenant.container.db.tx() as db:
        from app.models import ApiKey

        await db.execute(
            update(ApiKey).where(ApiKey.id == UUID(tenant.key_id)).values(team_id=lab_id)
        )
        assert await db.scalar(select(Team.kind).where(Team.id == lab_id)) == "lab"
    assert (await tenant.chat()).status_code == 401
