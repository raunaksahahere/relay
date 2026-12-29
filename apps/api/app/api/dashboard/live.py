"""Playground, Failover Lab and live event streams."""

import asyncio
import time
from collections.abc import AsyncGenerator
from contextlib import suppress
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import Field
from sqlalchemy import select
from starlette.requests import ClientDisconnect

from app.api.dashboard.requests import request_detail
from app.api.deps import ContainerDep, DbDep, LabUser, PlaygroundUser, Viewer
from app.api.gateway import read_json, run_chat
from app.api.streaming import ClientGone, EventStream, cancel_on_disconnect
from app.core.container import Container
from app.core.errors import RelayError, needs_rust, not_found, unavailable
from app.core.redis import REDIS_DOWN
from app.models import GatewayRequest
from app.observability import tracing
from app.providers.mock import Fault
from app.schemas.chat import Strict, parse_chat_request
from app.services.inference import Endpoint, InferenceClient, forwarded_headers, read, relay
from app.services.lab import MAX_TRAFFIC_SECONDS, Lab
from app.services.run import Principal

router = APIRouter(prefix="/api/teams/{team_id}", tags=["live"])

_MAX_STREAM_SECONDS = 3600


@router.post("/playground/chat/completions", response_model=None)
async def playground(access: PlaygroundUser, request: Request, container: ContainerDep) -> Response:
    """The public endpoint's pipeline, authenticated by the dashboard session."""
    if container.inference is not None:
        return await _forward(container, container.inference, access, request, "chat")
    t0 = time.perf_counter()
    span = tracing.start_root("gateway.request", {}, {"http.route": "playground"})
    try:
        body = parse_chat_request(await read_json(request))
    except RelayError:
        span.end()
        raise
    principal = Principal(
        access.team_id, access.config_version, "playground", user_id=access.user.id
    )
    return await run_chat(container, request, principal, body, t0, 0.0, span)


@router.post("/playground/responses", response_model=None)
async def playground_responses(
    access: PlaygroundUser, request: Request, container: ContainerDep
) -> Response:
    """The same for the Responses endpoint, which only the Rust gateway has."""
    if container.inference is None:
        raise needs_rust("The Responses API")
    return await _forward(container, container.inference, access, request, "responses")


# Each of these may hold MAX_IMAGE_BODY_BYTES in memory.
_large_bodies = asyncio.Semaphore(4)


async def _forward(
    container: Container,
    client: InferenceClient,
    access: PlaygroundUser,
    request: Request,
    endpoint: Endpoint,
) -> Response:
    """The gateway validates and runs the request; the session and role were checked here."""
    size = request.headers.get("content-length", "")
    if size.isdigit() and int(size) <= container.settings.max_body_bytes:
        return await _pass_on(client, access, request, endpoint)
    if _large_bodies.locked():
        await _discard(request)
        raise unavailable("overloaded", "Relay is handling too many images")
    async with _large_bodies:
        return await _pass_on(client, access, request, endpoint)


async def _discard(request: Request) -> None:
    """Reads what the edge proxy lets through. Closing with unread data can hide the answer."""
    left = 32_000_000
    with suppress(ClientDisconnect, TimeoutError):
        async with asyncio.timeout(5):
            async for piece in request.stream():
                left -= len(piece)
                if left <= 0:
                    return


async def _pass_on(
    client: InferenceClient, access: PlaygroundUser, request: Request, endpoint: Endpoint
) -> Response:
    body = await request.body()
    session = request.headers.get("x-relay-session-id")  # the gateway checks what it may hold
    call = client.generate(endpoint, "playground", access.team_id, access.user.id, body, session)
    try:
        response = await cancel_on_disconnect(request, call)
        headers = forwarded_headers(response)
        if headers.get("content-type", "").startswith("text/event-stream"):
            return EventStream(relay(response, endpoint), headers)
        content = await cancel_on_disconnect(request, read(response))
    except ClientGone:
        return Response(status_code=499)
    return Response(content, response.status_code, headers)


async def _events(container: Container, team_id: UUID, last_id: str) -> AsyncGenerator[bytes]:
    started = time.monotonic()
    yield b"retry: 2000\n\n"
    try:
        async for event_id, data in container.events.subscribe(team_id, last_id):
            yield f"id: {event_id}\ndata: {data}\n\n".encode() if event_id else b": ping\n\n"
            if time.monotonic() - started > _MAX_STREAM_SECONDS:
                return  # EventSource reconnects, which checks the session again
    except REDIS_DOWN:
        return


def _resume_from(request: Request) -> str:
    """Continues after the last event the browser saw, if its ID is well formed."""
    last = request.headers.get("last-event-id", "")
    ms, _, seq = last.partition("-")
    return last if ms.isdigit() and seq.isdigit() else "$"


@router.get("/events", response_model=None)
async def events(access: Viewer, request: Request, container: ContainerDep) -> Response:
    return EventStream(_events(container, access.team_id, _resume_from(request)), {})


# --- failover lab ------------------------------------------------------------

lab_router = APIRouter(prefix="/api/teams/{team_id}/lab", tags=["failover lab"])

FaultMode = Literal[
    "timeout", "http_500", "http_503", "rate_limit", "connection", "high_latency", "mid_stream"
]


class SendIn(Strict):
    stream: bool = False


class FaultIn(Strict):
    provider: Annotated[str, Field(max_length=40)]
    mode: FaultMode


class RecoverIn(Strict):
    provider: Annotated[str, Field(max_length=40)] | None = None


class TrafficIn(Strict):
    rps: Annotated[float, Field(ge=0.5, le=10)] = 2
    seconds: Annotated[int, Field(ge=5, le=MAX_TRAFFIC_SECONDS)] = 60


async def _sandbox(access: LabUser, container: Container) -> tuple[Lab, UUID]:
    if not container.settings.lab_enabled:
        raise not_found("Failover Lab")
    lab = Lab(container)
    return lab, await lab.ensure(access.team_id)


@lab_router.get("")
async def lab_state(access: LabUser, container: ContainerDep) -> dict[str, Any]:
    lab, lab_id = await _sandbox(access, container)
    return await lab.state(lab_id)


@lab_router.post("/scenarios/{name}")
async def lab_scenario(name: str, access: LabUser, container: ContainerDep) -> dict[str, Any]:
    lab, lab_id = await _sandbox(access, container)
    return await lab.run_scenario(lab_id, access.user.id, name)


@lab_router.post("/send")
async def lab_send(body: SendIn, access: LabUser, container: ContainerDep) -> dict[str, Any]:
    lab, lab_id = await _sandbox(access, container)
    return await lab.send(lab_id, access.user.id, stream=body.stream)


@lab_router.post("/fault")
async def lab_fault(body: FaultIn, access: LabUser, container: ContainerDep) -> dict[str, bool]:
    lab, lab_id = await _sandbox(access, container)
    slow = 850 if body.mode == "high_latency" else None
    await lab.inject(lab_id, body.provider, Fault(body.mode, latency_ms=slow))
    return {"ok": True}


@lab_router.post("/recover")
async def lab_recover(body: RecoverIn, access: LabUser, container: ContainerDep) -> dict[str, bool]:
    lab, lab_id = await _sandbox(access, container)
    await lab.recover(lab_id, body.provider)
    return {"ok": True}


@lab_router.post("/traffic")
async def lab_traffic(body: TrafficIn, access: LabUser, container: ContainerDep) -> dict[str, bool]:
    lab, lab_id = await _sandbox(access, container)
    await lab.start_traffic(lab_id, access.user.id, body.rps, body.seconds)
    return {"ok": True}


@lab_router.delete("/traffic")
async def lab_pause(access: LabUser, container: ContainerDep) -> dict[str, bool]:
    lab, lab_id = await _sandbox(access, container)
    await lab.stop_traffic(lab_id)
    return {"ok": True}


@lab_router.post("/reset")
async def lab_reset(access: LabUser, container: ContainerDep) -> dict[str, bool]:
    lab, lab_id = await _sandbox(access, container)
    await lab.reset(lab_id)
    return {"ok": True}


@lab_router.get("/requests")
async def lab_requests(access: LabUser, container: ContainerDep, db: DbDep) -> list[dict[str, Any]]:
    """Recorded runs, for replay."""
    _, lab_id = await _sandbox(access, container)
    rows = await db.scalars(
        select(GatewayRequest)
        .where(GatewayRequest.team_id == lab_id, GatewayRequest.status != "in_progress")
        .order_by(GatewayRequest.created_at.desc())
        .limit(25)
    )
    return [
        {
            c: getattr(r, c)
            for c in (
                "id", "created_at", "status", "error_code", "provider", "latency_ms",
                "attempt_count", "fallback_count", "cost_micro", "cache_status",
            )
        }
        for r in rows
    ]  # fmt: skip


@lab_router.get("/requests/{request_id}")
async def lab_request(
    request_id: UUID, access: LabUser, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    _, lab_id = await _sandbox(access, container)
    return await request_detail(db, lab_id, request_id, show_content=False)


@lab_router.get("/events", response_model=None)
async def lab_events(access: LabUser, request: Request, container: ContainerDep) -> Response:
    _, lab_id = await _sandbox(access, container)
    return EventStream(_events(container, lab_id, _resume_from(request)), {})
