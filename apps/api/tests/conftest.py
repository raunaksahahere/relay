"""Shared fixtures. Integration tests use real PostgreSQL and Redis (docker-compose.test.yml).

Each xdist worker gets its own database and Redis index, so files can run in parallel.
Every test creates its own team, so tests inside a worker do not interfere either.
"""

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import uvicorn
from cryptography.fernet import Fernet
from fastapi import FastAPI

from app.core.config import Settings
from app.core.container import Container
from app.main import create_app
from app.providers.mock import Fault

ROOT = Path(__file__).resolve().parent.parent
PG = os.environ.get("TEST_POSTGRES", "relay:relay@127.0.0.1:55432")
REDIS = os.environ.get("TEST_REDIS", "redis://127.0.0.1:56379")
ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture(scope="session")
def worker_index(worker_id: str) -> int:
    return 0 if worker_id == "master" else int(worker_id.removeprefix("gw")) + 1


@pytest.fixture(scope="session")
async def database_url(worker_index: int) -> str:
    name = f"relay_test_{worker_index}"
    admin = await asyncpg.connect(f"postgresql://{PG}/relay_test")
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.execute(f'CREATE DATABASE "{name}"')
    await admin.close()
    url = f"postgresql+asyncpg://{PG}/{name}"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env={**os.environ, "RELAY_DATABASE_URL": url},
        check=True,
        capture_output=True,
    )
    return url


@pytest.fixture(scope="session")
def make_settings(database_url: str, worker_index: int) -> Callable[..., Settings]:
    def make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "environment": "test",
            "log_level": "ERROR",
            "database_url": database_url,
            "redis_url": f"{REDIS}/{worker_index}",
            "secret_key": "test-secret-key-that-is-long-enough-000",
            "encryption_keys": ENCRYPTION_KEY,
            "login_attempts_per_15m": 100_000,
            "retry_base_ms": 5,
            "retry_cap_ms": 20,
            "db_pool_size": 20,
        }
        return Settings(**{**values, **overrides})

    return make


@contextlib.asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[Container]:
    async with app.router.lifespan_context(app):
        yield app.state.container


@pytest.fixture(scope="session")
async def app(make_settings: Callable[..., Settings]) -> AsyncIterator[FastAPI]:
    application = create_app(make_settings())
    async with running(application) as container:
        await container.redis.flushdb()
        yield application


@pytest.fixture(scope="session")
def container(app: FastAPI) -> Container:
    return app.state.container


@dataclass
class Tenant:
    """A signed-in user with a team and helpers for the calls tests repeat."""

    http: httpx.AsyncClient
    team_id: UUID
    email: str
    container: Container
    key: str = ""
    key_id: str = ""
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def path(self, suffix: str = "") -> str:
        return f"/api/teams/{self.team_id}{suffix}"

    async def call(self, method: str, suffix: str, expect: int = 200, **kw: Any) -> Any:
        response = await self.http.request(method, self.path(suffix), **kw)
        assert response.status_code == expect, response.text
        return response.json() if response.content else None

    async def new_key(self, **body: Any) -> dict[str, str]:
        return await self.call("POST", "/keys", 201, json={"name": "k", **body})

    async def chat(
        self, model: str = "relay/auto", key: str | None = None, **body: Any
    ) -> httpx.Response:
        messages = body.pop("messages", [{"role": "user", "content": "Hello there"}])
        return await self.http.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key or self.key}"},
            json={"model": model, "messages": messages, "max_tokens": 300, **body},
        )

    async def load_providers(self) -> None:
        self.providers = {p["slug"]: p for p in await self.call("GET", "/providers")}

    async def fault(self, slug: str, mode: str | None = None, **kw: Any) -> None:
        await self.container.registry.faults.set(
            UUID(self.providers[slug]["id"]), Fault(mode, **kw)
        )

    async def heal(self, slug: str) -> None:
        await self.container.registry.faults.clear(UUID(self.providers[slug]["id"]))

    async def policy(
        self, alias: str = "relay/auto", models: list[str] | None = None, **changes: Any
    ) -> None:
        """Rewrites a policy; models are upstream ids in fallback order."""
        current = next(
            p for p in await self.call("GET", "/routing/policies") if p["alias"] == alias
        )
        ids = {m["upstream_id"]: m["id"] for p in self.providers.values() for m in p["models"]}
        policy_id = current.pop("id")
        current.pop("updated_at")
        if models is not None:
            current["rules"] = [{"model_id": ids[m]} for m in models]
        await self.call("PUT", f"/routing/policies/{policy_id}", json={**current, **changes})

    async def request(self, response: httpx.Response) -> dict[str, Any]:
        return await self.call("GET", f"/requests/{response.headers['x-relay-request-id']}")


THREE = ["sim-gpt-small", "sim-claude-small", "sim-llama"]


async def sign_up(app: FastAPI, base_url: str = "http://test", **extra: Any) -> Tenant:
    transport = httpx.ASGITransport(app=app) if base_url == "http://test" else None
    http = httpx.AsyncClient(transport=transport, base_url=base_url, timeout=30)
    email = f"u{uuid4().hex[:12]}@example.com"
    r = await http.post(
        "/api/auth/register",
        json={
            "email": email,
            "name": "Test",
            "password": "correct horse battery",
            "team_name": "Acme",
            **extra,
        },
    )
    assert r.status_code == 201, r.text
    http.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    teams = (await http.get("/api/auth/me")).json()["teams"]
    team_id = UUID(teams[0]["id"]) if teams else UUID(int=0)
    return Tenant(http, team_id, email, app.state.container)


@pytest.fixture
async def tenant(app: FastAPI) -> AsyncIterator[Tenant]:
    t = await sign_up(app)
    created = await t.new_key(name="test")
    t.key, t.key_id = created["key"], created["id"]
    await t.load_providers()
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await t.fault(slug, None, latency_ms=2)
    yield t
    await t.http.aclose()


@pytest.fixture
async def ordered(tenant: Tenant) -> Tenant:
    """relay/auto as a strict priority list across the three simulated providers."""
    await tenant.policy(
        models=THREE, strategy="priority", max_retries=0, attempt_timeout_ms=300, deadline_ms=5000
    )
    return tenant


@pytest.fixture(scope="session")
async def server(app: FastAPI) -> AsyncIterator[str]:
    """The app behind a real socket, for behaviour ASGITransport cannot show."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_config=None)
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    await task
