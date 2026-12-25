import hmac

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST
from sqlalchemy import text

from app.api.deps import ContainerDep
from app.core.db import DB_DOWN
from app.core.redis import REDIS_DOWN
from app.observability import metrics

router = APIRouter(tags=["system"])


@router.get("/health/live")
async def live() -> dict[str, str]:
    """The process is running. Does not touch dependencies, so an outage of one never
    makes an orchestrator restart healthy API workers."""
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(container: ContainerDep) -> JSONResponse:
    checks = {"postgres": "ok", "redis": "ok"}
    try:
        async with container.db.sessions() as db:
            await db.execute(text("SELECT 1"))
    except DB_DOWN:
        checks["postgres"] = "unavailable"
    try:
        await container.redis.ping()
    except REDIS_DOWN:
        checks["redis"] = "unavailable"
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if ok else "degraded", "checks": checks}, status_code=200 if ok else 503
    )


@router.get("/metrics", include_in_schema=False)
async def prometheus(request: Request, container: ContainerDep) -> Response:
    token = container.settings.metrics_token
    given = request.headers.get("authorization", "")
    if token and not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
        return Response(status_code=401)
    return Response(metrics.render(), media_type=CONTENT_TYPE_LATEST)
