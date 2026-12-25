"""Separate server processes sharing one PostgreSQL and one Redis."""

import asyncio
import contextlib
import os
import subprocess
import sys

import httpx
import pytest

from tests.conftest import (
    ENCRYPTION_KEY,
    ENGINE,
    ROOT,
    SECRET_KEY,
    THREE,
    GatewayProcess,
    Tenant,
    free_port,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
async def instances(database_url: str, redis_url: str):
    if ENGINE == "rust":
        pair = [GatewayProcess(database_url, redis_url) for _ in range(2)]
        yield [(await g.ready()).url for g in pair]
        assert [g.stop() for g in pair] == [0, 0]
        return
    env = {
        **os.environ,
        "RELAY_ENVIRONMENT": "test",
        "RELAY_GATEWAY_ENGINE": "python",
        "RELAY_LOG_LEVEL": "ERROR",
        "RELAY_DATABASE_URL": database_url,
        "RELAY_REDIS_URL": redis_url,
        "RELAY_SECRET_KEY": SECRET_KEY,
        "RELAY_ENCRYPTION_KEYS": ENCRYPTION_KEY,
    }
    processes, urls = [], []
    for _ in range(2):
        port = free_port()
        command = [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory",
                   "--port", str(port), "--log-level", "error"]  # fmt: skip
        processes.append(subprocess.Popen(command, cwd=ROOT, env=env))
        urls.append(f"http://127.0.0.1:{port}")
    async with httpx.AsyncClient() as http:
        for url in urls:
            for _ in range(150):
                with contextlib.suppress(httpx.HTTPError):
                    if (await http.get(f"{url}/health/ready")).status_code == 200:
                        break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("server did not start")
    yield urls
    for p in processes:
        p.terminate()
    assert [p.wait(15) for p in processes] == [-15, -15], (
        "ends by re-raising SIGTERM after a graceful stop"
    )


async def spread(t: Tenant, urls: list[str], n: int, **body) -> list[httpx.Response]:
    payload = {"model": "relay/auto", "max_tokens": 300,
               "messages": [{"role": "user", "content": "hi"}], **body}  # fmt: skip
    async with httpx.AsyncClient(timeout=30) as http:
        return await asyncio.gather(
            *(
                http.post(f"{urls[i % 2]}/v1/chat/completions", json=payload,
                          headers={"Authorization": f"Bearer {t.key}"})
                for i in range(n)
            )
        )  # fmt: skip


async def test_rate_limit_is_shared(tenant: Tenant, instances):
    await tenant.call(
        "PUT", "/rate-limits", json={"api_key_id": tenant.key_id, "rpm": 1, "rpm_burst": 12}
    )
    codes = [r.status_code for r in await spread(tenant, instances, 60)]
    assert codes.count(200) == 12 and codes.count(429) == 48


async def test_budget_is_shared(tenant: Tenant, instances):
    for b in await tenant.call("GET", "/budgets"):
        await tenant.call("DELETE", f"/budgets/{b['id']}", 204)
    await tenant.call(
        "POST", "/budgets", 201, json={"name": "b", "period": "daily", "limit_usd": "0.01"}
    )
    codes = [r.status_code for r in await spread(tenant, instances, 60, model="sim-gpt-large")]
    assert codes.count(200) > 0 and codes.count(402) > 0 and set(codes) == {200, 402}
    (budget,) = await tenant.call("GET", "/budgets")
    assert budget["spent_micro"] <= budget["limit_micro"] and budget["reserved_micro"] == 0
    overview = await tenant.call("GET", "/analytics/overview?range=1h")
    assert overview["current"]["cost_micro"] == budget["spent_micro"]


async def test_circuit_and_config_are_shared(ordered: Tenant, instances):
    provider = ordered.providers["openai-sim"]["id"]
    await ordered.call("PATCH", f"/providers/{provider}", json={"breaker_threshold": 2})
    await ordered.fault("openai-sim", "http_500")
    only_first = [instances[0], instances[0]]
    await spread(ordered, only_first, 1)
    await spread(ordered, only_first, 1)
    (r,) = await spread(ordered, [instances[1]] * 2, 1)
    detail = await ordered.request(r)
    assert detail["attempts"][0]["provider"] == "anthropic-sim"
    assert "circuit_open" in {c["excluded"] for c in detail["routing"]["candidates"]}
    await ordered.policy(models=THREE[2:])  # changed through a third process
    done = await spread(ordered, instances, 4)
    assert {r.headers["x-relay-provider"] for r in done} == {"ollama-sim"}


async def test_revocation_reaches_every_instance(tenant: Tenant, instances):
    assert {r.status_code for r in await spread(tenant, instances, 2)} == {200}
    await tenant.call("DELETE", f"/keys/{tenant.key_id}", 204)
    assert {r.status_code for r in await spread(tenant, instances, 4)} == {401}
