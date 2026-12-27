"""Shared fixtures. Integration tests use real PostgreSQL and Redis (docker-compose.test.yml).

Each xdist worker gets its own database and Redis index, so files can run in parallel.
Every test creates its own team, so tests inside a worker do not interfere either.

RELAY_TEST_ENGINE picks the inference engine: "python" runs it inside the app under test,
"rust" starts the gateway binary on the same database and Redis and sends /v1 there. The
tests themselves are the same, which makes this suite the contract both engines must meet.
"""

import asyncio
import contextlib
import fcntl
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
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
from app.gateway_role import ROLE, grant
from app.main import create_app
from app.providers.mock import Fault

ROOT = Path(__file__).resolve().parent.parent
PG = os.environ.get("TEST_POSTGRES", "relay:relay@127.0.0.1:55432")
REDIS = os.environ.get("TEST_REDIS", "redis://127.0.0.1:56379")
ENCRYPTION_KEY = Fernet.generate_key().decode()
ENGINE = os.environ.get("RELAY_TEST_ENGINE", "python")
GATEWAY_BIN = Path(
    os.environ.get("RELAY_GATEWAY_BIN", ROOT.parent / "gateway/target/debug/relay-gateway")
)
SECRET_KEY = "test-secret-key-that-is-long-enough-000"
INTERNAL_KEY = "test-internal-key-that-is-long-enough-0"
ROLE_PASSWORD = "test-gateway-role-password"

only_python = pytest.mark.skipif(ENGINE != "python", reason="inspects the Python engine")
only_rust = pytest.mark.skipif(ENGINE != "rust", reason="about the Rust gateway")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Pipe:
    """A TCP forwarder that can cut a dependency off in the middle of a request."""

    def __init__(self, port: int) -> None:
        self.target, self.port, self.up = port, 0, True
        self.open: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> "Pipe":
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_: object) -> None:
        self.cut()
        self.server.close()

    def cut(self) -> None:
        self.up = False
        for writer in self.open:
            writer.transport.abort()
        self.open.clear()

    def restore(self) -> None:
        self.up = True

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.up:
            writer.transport.abort()
            return
        far_reader, far_writer = await asyncio.open_connection("127.0.0.1", self.target)
        self.open |= {writer, far_writer}

        async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(ConnectionError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))


async def eventually[T](
    read: Callable[[], Any], accept: Callable[[T], bool], within: float = 5
) -> T:
    """Polls for something written in the background."""
    end = time.monotonic() + within
    while not accept(value := await read()) and time.monotonic() < end:
        await asyncio.sleep(0.05)
    assert accept(value), value
    return value


# Short, so that tests of stalled streams finish quickly. A real model on a CPU pauses longer.
STREAM_IDLE_MS = 30_000 if os.environ.get("RELAY_LIVE_OLLAMA_MODEL") else 1000


class GatewayProcess:
    """One Rust gateway on ports of its own."""

    def __init__(self, database_url: str, redis_url: str, **env: Any) -> None:
        self.port, self.internal_port = free_port(), free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.internal_url = f"http://127.0.0.1:{self.internal_port}"
        self.log = tempfile.TemporaryFile()  # noqa: SIM115
        self.process = subprocess.Popen(
            [GATEWAY_BIN],
            stdout=self.log,
            stderr=self.log,
            env={
                "RELAY_ENVIRONMENT": "test",
                "RELAY_LOG_LEVEL": "WARNING",
                "RELAY_DATABASE_URL": database_url.replace(
                    PG.split("@")[0], f"{ROLE}:{ROLE_PASSWORD}"
                ),
                "RELAY_REDIS_URL": redis_url,
                "RELAY_SECRET_KEY": SECRET_KEY,
                "RELAY_ENCRYPTION_KEYS": ENCRYPTION_KEY,
                "RELAY_INTERNAL_KEY": INTERNAL_KEY,
                "RELAY_GATEWAY_LISTEN": f"127.0.0.1:{self.port}",
                "RELAY_GATEWAY_INTERNAL_LISTEN": f"127.0.0.1:{self.internal_port}",
                "RELAY_GATEWAY_DB_POOL_SIZE": "10",
                "RELAY_MOCK_FAULTS": "all",
                "RELAY_RETRY_BASE_MS": "5",
                "RELAY_RETRY_CAP_MS": "20",
                "RELAY_STREAM_IDLE_TIMEOUT_MS": str(STREAM_IDLE_MS),
                **{k: str(v) for k, v in env.items()},
            },
        )

    def output(self) -> str:
        self.log.seek(0)
        return self.log.read().decode()

    async def ready(self, path: str = "/health/ready") -> "GatewayProcess":
        async with httpx.AsyncClient() as http:
            for _ in range(200):
                assert self.process.poll() is None, self.output()
                with contextlib.suppress(httpx.HTTPError):
                    if (await http.get(self.url + path)).status_code == 200:
                        return self
                await asyncio.sleep(0.05)
        self.process.kill()
        raise AssertionError(f"the gateway did not start: {self.output()}")

    def stop(self, how: signal.Signals = signal.SIGTERM) -> int:
        self.process.send_signal(how)
        return self.process.wait(40)


@pytest.fixture(scope="session")
def worker_index(worker_id: str) -> int:
    index = 0 if worker_id == "master" else int(worker_id.removeprefix("gw")) + 1
    assert index < 8, "Redis has 16 databases: use at most 7 workers"
    return index + (8 if ENGINE == "rust" else 0)  # so both engines can be tested at once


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
    # Roles belong to the whole server, so the parallel workers take turns.
    with (Path(tempfile.gettempdir()) / "relay-test-role.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        await grant(url, ROLE_PASSWORD)
    return url


@pytest.fixture(scope="session")
def redis_url(worker_index: int) -> str:
    return f"{REDIS}/{worker_index}"


@pytest.fixture(scope="session")
async def rust(database_url: str, redis_url: str) -> AsyncIterator[GatewayProcess | None]:
    """The session's Rust gateway, or None when the Python engine is under test."""
    if ENGINE != "rust":
        yield None
        return
    gateway = await GatewayProcess(database_url, redis_url).ready()
    yield gateway
    assert gateway.stop() == 0, gateway.output()


@pytest.fixture(scope="session")
def make_settings(
    database_url: str, redis_url: str, rust: GatewayProcess | None
) -> Callable[..., Settings]:
    def make(**overrides: Any) -> Settings:
        values: dict[str, Any] = {
            "environment": "test",
            "log_level": "ERROR",
            "database_url": database_url,
            "redis_url": redis_url,
            "secret_key": SECRET_KEY,
            "session_secret": "test-session-secret-that-is-long-enough",
            "gateway_engine": ENGINE,
            "gateway_internal_url": rust.internal_url if rust else "http://127.0.0.1:1",
            "internal_key": INTERNAL_KEY,
            "encryption_keys": ENCRYPTION_KEY,
            "login_attempts_per_15m": 100_000,
            "retry_base_ms": 5,
            "retry_cap_ms": 20,
            "stream_idle_timeout_ms": STREAM_IDLE_MS,
            "db_pool_size": 20,
        }
        return Settings(**{**values, **overrides})

    return make


@contextlib.asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[Container]:
    async with app.router.lifespan_context(app):
        yield app.state.container


@pytest.fixture(scope="session")
async def app(
    make_settings: Callable[..., Settings], rust: GatewayProcess | None
) -> AsyncIterator[FastAPI]:
    application = create_app(make_settings())
    application.state.gateway_url = rust.url if rust else None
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


class Edge(httpx.AsyncBaseTransport):
    """Routes like the edge proxy: /v1 to the engine, everything else to the dashboard API."""

    def __init__(self, app: FastAPI, gateway_url: str | None) -> None:
        self.api = httpx.ASGITransport(app=app)
        self.gateway = httpx.AsyncHTTPTransport() if gateway_url else None
        self.gateway_url = httpx.URL(gateway_url or "")

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.gateway is None or not request.url.path.startswith("/v1/"):
            return await self.api.handle_async_request(request)
        request.url = request.url.copy_with(
            scheme="http", host=self.gateway_url.host, port=self.gateway_url.port
        )
        return await self.gateway.handle_async_request(request)

    async def aclose(self) -> None:
        if self.gateway is not None:
            await self.gateway.aclose()


THREE = ["sim-gpt-small", "sim-claude-small", "sim-llama"]


async def sign_up(app: FastAPI, **extra: Any) -> Tenant:
    transport = Edge(app, getattr(app.state, "gateway_url", None))
    http = httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30)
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
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_config=None)
    srv = uvicorn.Server(config)
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    await task


@pytest.fixture(scope="session")
def gateway(server: str, rust: GatewayProcess | None) -> str:
    """Base URL of the engine that serves /v1, over a real socket."""
    return rust.url if rust else server
