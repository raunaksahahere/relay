"""Public OpenAI-compatible API, authenticated with Relay API keys."""

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select, update
from sqlalchemy.orm import aliased

from app.api.deps import ContainerDep
from app.api.streaming import ClientGone, EventStream, cancel_on_disconnect
from app.core.container import Container
from app.core.db import DB_DOWN
from app.core.errors import RelayError, bad_request, needs_rust, unavailable
from app.models import ApiKey, Team
from app.observability import tracing
from app.schemas.chat import ChatCompletionRequest, parse_chat_request
from app.schemas.embeddings import EmbeddingRequest, parse_embedding_request
from app.security.crypto import Secrets
from app.services.run import Principal

router = APIRouter(prefix="/v1", tags=["gateway"])

_last_used: dict[Any, float] = {}
SERVED = {"chat", "embeddings"}


async def authenticate(container: Container, request: Request, scope: str | None) -> Principal:
    """One indexed lookup by public prefix, then a constant-time digest comparison."""
    invalid = RelayError(
        401,
        "invalid_api_key",
        "Missing, invalid, expired or revoked API key",
        type_="authentication_error",
        headers={"WWW-Authenticate": "Bearer"},
    )
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    lookup = Secrets.api_key_lookup(key.strip())
    if scheme.lower() != "bearer" or lookup is None:
        raise invalid
    try:
        async with container.db.sessions() as db:
            parent = aliased(ApiKey)
            row = (
                await db.execute(
                    select(ApiKey, Team.config_version, parent.revoked_at, parent.expires_at)
                    .join(Team, Team.id == ApiKey.team_id)
                    .outerjoin(parent, parent.id == ApiKey.parent_id)
                    .where(ApiKey.prefix == lookup)
                )
            ).one_or_none()
    except DB_DOWN as exc:
        raise unavailable("auth_unavailable", "Authentication store is unavailable") from exc
    if row is None or not container.secrets.verify("api_key", key.strip(), row[0].secret_hash):
        raise invalid
    record: ApiKey = row[0]
    now = datetime.now(UTC)
    if any(end and end <= now for end in (record.revoked_at, record.expires_at, *row[2:4])):
        raise invalid
    if scope is not None and scope not in record.scopes:
        raise RelayError(
            403, "scope_missing", f"This key lacks the '{scope}' scope", type_="permission_error"
        )
    if scope in SERVED and (record.project or record.end_user):
        raise needs_rust("A key for a project or an end user")
    if time.monotonic() - _last_used.get(record.id, -60) >= 60:  # once a minute is enough
        _last_used[record.id] = time.monotonic()
        container.tasks.spawn(_touch(container, record.id, now), "key-last-used")
    return Principal(
        team_id=record.team_id,
        config_version=row[1],
        source="api",
        api_key_id=record.id,
        allowed_models=tuple(record.allowed_models),
        quota_keys=tuple(k for k in (record.id, record.quota_key_id) if k),
    )


async def _touch(container: Container, key_id: Any, now: datetime) -> None:
    async with container.db.tx() as db:
        await db.execute(update(ApiKey).where(ApiKey.id == key_id).values(last_used_at=now))


async def read_json(request: Request) -> Any:
    try:
        return json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        raise bad_request("Request body is not valid JSON", code="invalid_json") from None


async def run_chat(
    container: Container,
    request: Request,
    principal: Principal,
    body: ChatCompletionRequest | EmbeddingRequest,
    t0: float,
    auth_ms: float,
    span: Any,
) -> Response:
    try:
        result = await cancel_on_disconnect(
            request, container.gateway.handle(principal, body, span, t0, auth_ms)
        )
    except ClientGone:
        return Response(status_code=499)
    if result.stream is not None:
        return EventStream(result.stream, result.headers)
    return JSONResponse(result.json, headers=result.headers)


def _documented(body: type[ChatCompletionRequest | EmbeddingRequest]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": body.model_json_schema()}},
        }
    }


async def _serve(
    container: Container,
    request: Request,
    route: str,
    scope: str,
    parse: Callable[[Any], ChatCompletionRequest | EmbeddingRequest],
) -> Response:
    t0 = time.perf_counter()
    span = tracing.start_root("gateway.request", dict(request.headers), {"http.route": route})
    try:
        with tracing.child(span, "auth.api_key"):
            principal = await authenticate(container, request, scope)
        auth_ms = (time.perf_counter() - t0) * 1000
        body = parse(await read_json(request))
    except RelayError as exc:
        tracing.fail(span, exc.code)
        span.end()
        raise
    return await run_chat(container, request, principal, body, t0, auth_ms, span)


@router.post(
    "/chat/completions",
    openapi_extra=_documented(ChatCompletionRequest),
    response_model=None,
)
async def chat_completions(request: Request, container: ContainerDep) -> Response:
    """Create a chat completion. Set stream=true for Server-Sent Events."""
    return await _serve(container, request, "/v1/chat/completions", "chat", parse_chat_request)


@router.post("/responses", response_model=None)
async def responses(request: Request, container: ContainerDep) -> Response:
    """Create a model response. Served by the Rust gateway only."""
    await authenticate(container, request, "chat")
    raise needs_rust("The Responses API")


@router.post("/embeddings", openapi_extra=_documented(EmbeddingRequest), response_model=None)
async def embeddings(request: Request, container: ContainerDep) -> Response:
    """Create embeddings for one string or an array of strings."""
    return await _serve(container, request, "/v1/embeddings", "embeddings", parse_embedding_request)


@router.get("/models")
async def list_models(request: Request, container: ContainerDep) -> dict[str, Any]:
    """Aliases and direct models this key may use."""
    principal = await authenticate(container, request, "models")
    config = await container.configs.get(principal.team_id, principal.config_version)
    allowed = principal.allowed_models
    names = [(alias, "relay") for alias in sorted(config.policies)]
    names += sorted(
        (m.ref, m.provider.slug)
        for m in config.models
        if m.enabled and m.provider.enabled and m.provider.configured
    )
    return {
        "object": "list",
        "data": [
            {"id": name, "object": "model", "created": 0, "owned_by": owner}
            for name, owner in names
            if not allowed or name in allowed
        ],
    }
