"""Application factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.api import gateway, mcp, system
from app.api.dashboard import (
    alerts,
    analytics,
    auth,
    cli_login,
    client,
    costs,
    experiments,
    guardrails,
    keys,
    live,
    policy_file,
    prompts,
    providers,
    quotas,
    requests,
    routing,
    semantic_cache,
    sessions,
    setup,
    simulations,
    teams,
    tools,
)
from app.api.deps import check_origin
from app.core.config import Settings, get_settings
from app.core.container import Container
from app.core.db import DB_DOWN
from app.core.errors import RelayError, unavailable
from app.middleware.asgi import BodyLimit, SecurityHeaders
from app.observability.logging import configure_logging
from app.observability.tracing import configure_tracing
from app.services import documents

log = logging.getLogger("relay.api")


def _respond(exc: RelayError) -> JSONResponse:
    request_id = exc.headers.get("X-Relay-Request-Id")
    return JSONResponse(exc.body(request_id), status_code=exc.status, headers=exc.headers)


def create_app(
    settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, "relay-api")
        tracing = configure_tracing(settings, "relay-api")
        container = Container(settings, transport)
        container.start()
        local = settings.provider_hosts & {"localhost", "127.0.0.1", "host.docker.internal"}
        if settings.environment == "production" and settings.registration_enabled and local:
            log.warning(
                "open registration lets any account reach these hosts through a provider URL; "
                "set RELAY_REGISTRATION_ENABLED=false or remove them from "
                "RELAY_PROVIDER_HOST_ALLOWLIST",
                extra={"hosts": sorted(local)},
            )
        app.state.container = container
        yield
        await container.close()
        tracing.shutdown()

    app = FastAPI(
        title="Relay API",
        version="0.6.0",
        description="A self-hosted gateway for language models.",
        lifespan=lifespan,
        # Relay traces its own requests. FastAPI's spans would bury them under health checks.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    images = settings.max_image_body_bytes if settings.gateway_engine == "rust" else None
    app.add_middleware(
        BodyLimit,
        max_bytes=settings.max_body_bytes,
        image_bytes=images,
        document_bytes=documents.MAX_BYTES if settings.documents_enabled else None,
    )
    app.add_middleware(SecurityHeaders)  # outside, so refusals carry the headers too
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=sorted(settings.allowed_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            allow_headers=["authorization", "content-type", "x-csrf-token"],
        )

    @app.exception_handler(RelayError)
    async def relay_error(_: Request, exc: RelayError) -> JSONResponse:
        return _respond(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        param = ".".join(str(p) for p in first["loc"][1:]) or None
        message = str(first["msg"]).removeprefix("Value error, ")
        return _respond(
            RelayError(422, "validation_error", f"{param}: {message}" if param else message,
                       param=param)
        )  # fmt: skip

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        headers = dict(exc.headers or {})  # a 405 must name the allowed methods
        return _respond(RelayError(exc.status_code, code, str(exc.detail), headers=headers))

    async def store_down(_: Request, exc: Exception) -> JSONResponse:
        log.error("dependency unavailable", extra={"error": type(exc).__name__})
        return _respond(unavailable("dependency_unavailable", "A backing store is unavailable"))

    for kind in DB_DOWN:
        app.add_exception_handler(kind, store_down)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        # Details go to the log only: they can contain SQL, paths or upstream text.
        log.error("unhandled error", exc_info=exc)
        return _respond(RelayError(500, "internal_error", "Unexpected error", type_="server_error"))

    app.include_router(gateway.router)
    app.include_router(system.router)
    guard = [Depends(check_origin)]
    for module in (
        auth, cli_login, client, teams, keys, providers, routing, quotas, requests, analytics,
        alerts, live, setup, sessions, prompts, experiments, guardrails, policy_file, tools,
        costs, simulations, semantic_cache,
    ):  # fmt: skip
        app.include_router(module.router, dependencies=guard)
    app.include_router(mcp.router, dependencies=guard)
    app.include_router(tools.client_router, dependencies=guard)
    app.include_router(analytics.teams_router, dependencies=guard)
    app.include_router(live.lab_router, dependencies=guard)
    app.include_router(cli_login.public, dependencies=guard)
    return app
