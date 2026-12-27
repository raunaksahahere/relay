"""Provider configuration, credentials, models, prices and incident history."""

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import func, select

from app.api.deps import Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.core.container import Container
from app.core.errors import bad_request, conflict, not_found
from app.core.money import usd_to_micro
from app.models import (
    CircuitBreakerEvent,
    Model,
    ModelPricing,
    Provider,
    ProviderAttempt,
    ProviderHealthEvent,
)
from app.providers.base import CallContext, ProviderError
from app.repositories.config import bump_config, provider_spec
from app.routing.types import ProviderSpec
from app.schemas.chat import Strict
from app.security.outbound import validate_base_url
from app.services.audit import audit
from app.services.provisioning import add_model

router = APIRouter(prefix="/api/teams/{team_id}/providers", tags=["providers"])

Usd = Annotated[Decimal, Field(ge=0, le=100_000, max_digits=12, decimal_places=6)]


class ProviderPatch(Strict):
    enabled: bool | None = None
    priority: Annotated[int, Field(ge=0, le=10_000)] | None = None
    weight: Annotated[int, Field(ge=0, le=1000)] | None = None
    timeout_ms: Annotated[int, Field(ge=100, le=300_000)] | None = None
    max_concurrency: Annotated[int, Field(ge=1, le=10_000)] | None = None
    breaker_threshold: Annotated[int, Field(ge=1, le=1000)] | None = None
    breaker_open_ms: Annotated[int, Field(ge=1000, le=3_600_000)] | None = None
    breaker_probes: Annotated[int, Field(ge=1, le=20)] | None = None
    base_url: Annotated[str, Field(max_length=300)] | None = None


class Credential(Strict):
    api_key: Annotated[str, Field(min_length=8, max_length=500)]


class PriceIn(Strict):
    input_usd_per_mtok: Usd
    output_usd_per_mtok: Usd
    long_context_threshold: Annotated[int, Field(gt=0)] | None = None
    long_input_usd_per_mtok: Usd | None = None
    long_output_usd_per_mtok: Usd | None = None
    source: Annotated[str, Field(max_length=300)] = "entered manually"

    def row(self) -> dict[str, Any]:
        def micro(value: Decimal | None) -> int | None:
            return None if value is None else usd_to_micro(value)

        return {
            "input_micro_per_mtok": usd_to_micro(self.input_usd_per_mtok),
            "output_micro_per_mtok": usd_to_micro(self.output_usd_per_mtok),
            "long_context_threshold": self.long_context_threshold,
            "long_input_micro_per_mtok": micro(self.long_input_usd_per_mtok),
            "long_output_micro_per_mtok": micro(self.long_output_usd_per_mtok),
            "source": self.source,
        }


class ModelIn(Strict):
    upstream_id: Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[\w.:/\-]+$")]
    display_name: Annotated[str, Field(min_length=1, max_length=120)]
    context_window: Annotated[int, Field(gt=0, le=100_000_000)]
    max_output_tokens: Annotated[int, Field(gt=0, le=10_000_000)]
    supports_streaming: bool = True
    supports_temperature: bool = True
    supports_stop: bool = True
    kind: Literal["chat", "embedding"] = "chat"
    supports_tools: bool = False
    supports_tool_choice: bool = False
    supports_json_mode: bool = False
    supports_json_schema: bool = False
    quality_tier: Annotated[int, Field(ge=1, le=5)] = 3
    price: PriceIn


class ModelPatch(Strict):
    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    context_window: Annotated[int, Field(gt=0, le=100_000_000)] | None = None
    max_output_tokens: Annotated[int, Field(gt=0, le=10_000_000)] | None = None
    supports_streaming: bool | None = None
    supports_temperature: bool | None = None
    supports_stop: bool | None = None
    supports_tools: bool | None = None
    supports_tool_choice: bool | None = None
    supports_json_mode: bool | None = None
    supports_json_schema: bool | None = None
    quality_tier: Annotated[int, Field(ge=1, le=5)] | None = None
    enabled: bool | None = None


@router.get("")
async def list_providers(
    access: Viewer, container: ContainerDep, db: DbDep
) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - timedelta(hours=24)
    stats = {
        r.provider_id: r
        for r in await db.execute(
            select(
                ProviderAttempt.provider_id,
                func.count().label("total"),
                func.count().filter(ProviderAttempt.status == "failed").label("failed"),
                func.avg(ProviderAttempt.latency_ms)
                .filter(ProviderAttempt.status == "success")
                .label("latency"),
            )
            .where(ProviderAttempt.team_id == access.team_id, ProviderAttempt.created_at >= since)
            .group_by(ProviderAttempt.provider_id)
        )
    }
    prices: dict[UUID, ModelPricing] = {}
    for p in await db.scalars(
        select(ModelPricing)
        .join(Model, Model.id == ModelPricing.model_id)
        .where(Model.team_id == access.team_id)
        .order_by(ModelPricing.version)
    ):
        prices[p.model_id] = p
    models: dict[UUID, list[Model]] = {}
    for m in await db.scalars(
        select(Model).where(Model.team_id == access.team_id).order_by(Model.created_at, Model.id)
    ):
        models.setdefault(m.provider_id, []).append(m)
    rows = list(
        await db.scalars(
            select(Provider)
            .where(Provider.team_id == access.team_id)
            .order_by(Provider.priority, Provider.slug)
        )
    )
    async with container.redis.pipeline(transaction=False) as pipe:
        pipe.time()
        for provider in rows:
            pipe.hgetall(f"health:{provider.id}")
            pipe.hgetall(f"cb:{{{provider.id}}}")
        live = await pipe.execute()
    now_ms = live[0][0] * 1000
    out = []
    for i, provider in enumerate(rows):
        health, breaker = live[1 + i * 2], live[2 + i * 2]
        stat = stats.get(provider.id)
        state = breaker.get("state", "closed")
        if state == "open" and int(breaker.get("until", 0)) <= now_ms:
            state = "half_open"
        stale = not health or time.time() - float(health.get("ts", 0)) > (
            container.settings.health_stale_seconds
        )
        configured = provider.kind in ("mock", "ollama") or provider.credential_ciphertext
        if not configured:
            status = "not_configured"
        elif not provider.enabled:
            status = "disabled"
        else:
            status = "unknown" if stale else health["status"]
        out.append(
            {
                "id": provider.id,
                "slug": provider.slug,
                "name": provider.name,
                "kind": provider.kind,
                "simulated": provider.kind == "mock",
                "is_local": provider.is_local,
                "enabled": provider.enabled,
                "base_url": provider.base_url,
                "credential_hint": provider.credential_hint,
                "needs_credential": provider.kind in ("openai", "anthropic"),
                "priority": provider.priority,
                "weight": provider.weight,
                "timeout_ms": provider.timeout_ms,
                "max_concurrency": provider.max_concurrency,
                "breaker_threshold": provider.breaker_threshold,
                "breaker_open_ms": provider.breaker_open_ms,
                "breaker_probes": provider.breaker_probes,
                "status": status,
                "breaker": state,
                "last_check": datetime.fromtimestamp(float(health["ts"]), UTC) if health else None,
                "last_check_message": health.get("msg") if health else None,
                "requests_24h": stat.total if stat else 0,
                "error_rate_24h": stat.failed / stat.total if stat else None,
                "avg_latency_ms_24h": stat.latency if stat else None,
                "models": [_model_json(m, prices.get(m.id)) for m in models.get(provider.id, [])],
            }
        )
    return out


def _model_json(m: Model, price: ModelPricing | None) -> dict[str, Any]:
    return {
        "id": m.id,
        "upstream_id": m.upstream_id,
        "display_name": m.display_name,
        "context_window": m.context_window,
        "max_output_tokens": m.max_output_tokens,
        "supports_streaming": m.supports_streaming,
        "supports_temperature": m.supports_temperature,
        "supports_stop": m.supports_stop,
        "kind": m.kind,
        "supports_tools": m.supports_tools,
        "supports_tool_choice": m.supports_tool_choice,
        "supports_json_mode": m.supports_json_mode,
        "supports_json_schema": m.supports_json_schema,
        "quality_tier": m.quality_tier,
        "enabled": m.enabled,
        "price": {
            "version": price.version,
            "input_micro_per_mtok": price.input_micro_per_mtok,
            "output_micro_per_mtok": price.output_micro_per_mtok,
            "long_context_threshold": price.long_context_threshold,
            "long_input_micro_per_mtok": price.long_input_micro_per_mtok,
            "long_output_micro_per_mtok": price.long_output_micro_per_mtok,
            "source": price.source,
        }
        if price
        else None,
    }


async def _provider(db: DbDep, access: TeamAccess, provider_id: UUID) -> Provider:
    row = await db.scalar(
        select(Provider).where(Provider.id == provider_id, Provider.team_id == access.team_id)
    )
    if row is None:
        raise not_found("Provider")
    return row


@router.patch("/{provider_id}")
async def patch_provider(
    provider_id: UUID, body: ProviderPatch, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, bool]:
    row = await _provider(db, access, provider_id)
    changes = body.model_dump(exclude_none=True)
    if "base_url" in changes:
        if row.kind == "mock":
            raise bad_request("Simulated providers have no base URL", param="base_url")
        changes["base_url"] = validate_base_url(changes["base_url"], row.kind, container.settings)
        if changes["base_url"] != row.base_url and row.credential_ciphertext:
            # Otherwise an editor could redirect a key they are not able to read.
            row.credential_ciphertext = row.credential_hint = None
            changes["credential_removed"] = True
    if (
        changes.get("enabled")
        and row.kind in ("openai", "anthropic")
        and not row.credential_ciphertext
    ):
        raise conflict("Add an API key before enabling this provider", "credential_required")
    for name, value in changes.items():
        if name != "credential_removed":
            setattr(row, name, value)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.updated", "provider", row.slug, access.ip,
        **changes,
    )  # fmt: skip
    return {"ok": True}


@router.put("/{provider_id}/credential")
async def set_credential(
    provider_id: UUID, body: Credential, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, str]:
    row = await _provider(db, access, provider_id)
    if row.kind not in ("openai", "anthropic"):
        raise bad_request("This provider does not use an API key")
    secret = body.api_key.strip()
    row.credential_ciphertext = container.secrets.encrypt(secret)
    row.credential_hint = f"…{secret[-4:]}"
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.credential_set", "provider", row.slug, access.ip
    )
    return {"credential_hint": row.credential_hint}


@router.delete("/{provider_id}/credential", status_code=204)
async def delete_credential(provider_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _provider(db, access, provider_id)
    row.credential_ciphertext = row.credential_hint = None
    row.enabled = row.enabled and row.kind in ("mock", "ollama")
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.credential_removed", "provider", row.slug,
        access.ip,
    )  # fmt: skip


async def probe(container: Container, spec: ProviderSpec) -> tuple[bool, float, str]:
    """Runs the adapter's free health check: (healthy, latency in ms, message)."""
    key = spec.credential_ciphertext
    ctx = CallContext(
        spec.id, spec.slug, spec.base_url, container.secrets.decrypt(key) if key else None, 5.0
    )
    started = time.perf_counter()
    try:
        result = await container.registry.get(spec.kind).health(ctx)
        ok, message = result.healthy, result.message
    except ProviderError as exc:
        ok, message = False, exc.message
    return ok, (time.perf_counter() - started) * 1000, message


async def _spec(db: DbDep, access: TeamAccess, provider_id: UUID) -> ProviderSpec:
    spec = provider_spec(await _provider(db, access, provider_id))
    if not spec.configured:
        raise conflict("Add an API key before testing this provider", "credential_required")
    return spec


@router.post("/{provider_id}/test")
async def test_provider(
    provider_id: UUID, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Connectivity check. Free: it never generates tokens."""
    spec = await _spec(db, access, provider_id)
    ok, latency, message = await probe(container, spec)
    await container.signals.record_health(spec.id, "healthy" if ok else "down", latency, message)
    return {"ok": ok, "latency_ms": round(latency, 1), "message": message}


@router.get("/{provider_id}/available-models")
async def available_models(
    provider_id: UUID, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, list[str]]:
    """Model IDs the provider itself reports, for adding to the catalog."""
    spec = await _spec(db, access, provider_id)
    key = spec.credential_ciphertext
    ctx = CallContext(
        spec.id, spec.slug, spec.base_url, container.secrets.decrypt(key) if key else None, 5.0
    )
    try:
        return {"models": await container.registry.get(spec.kind).list_models(ctx)}
    except ProviderError as exc:
        raise bad_request(f"The provider could not list models: {exc.message}") from None


@router.get("/{provider_id}/incidents")
async def incidents(provider_id: UUID, access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    """Health changes and circuit transitions, newest first."""
    await _provider(db, access, provider_id)
    health = await db.scalars(
        select(ProviderHealthEvent)
        .where(ProviderHealthEvent.provider_id == provider_id)
        .order_by(ProviderHealthEvent.created_at.desc())
        .limit(50)
    )
    breaker = await db.scalars(
        select(CircuitBreakerEvent)
        .where(CircuitBreakerEvent.provider_id == provider_id)
        .order_by(CircuitBreakerEvent.created_at.desc())
        .limit(50)
    )
    items: list[dict[str, Any]] = [
        {"id": h.id, "kind": "health", "from": h.previous_status, "to": h.status,
         "message": h.message, "created_at": h.created_at}
        for h in health
    ] + [
        {"id": b.id, "kind": "circuit", "from": b.from_state, "to": b.to_state,
         "message": b.reason, "created_at": b.created_at}
        for b in breaker
    ]  # fmt: skip
    return sorted(items, key=lambda i: i["created_at"], reverse=True)[:50]


# --- models and prices -------------------------------------------------------


@router.post("/{provider_id}/models", status_code=201)
async def create_model(
    provider_id: UUID, body: ModelIn, access: Configurer, db: DbDep
) -> dict[str, UUID]:
    provider = await _provider(db, access, provider_id)
    if await db.scalar(
        select(Model.id).where(
            Model.provider_id == provider_id, Model.upstream_id == body.upstream_id
        )
    ):
        raise conflict("This model is already configured", "model_exists")
    model_id = await add_model(
        db,
        access.team_id,
        provider_id,
        price=body.price.row(),
        **body.model_dump(exclude={"price"}),
    )
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.added", "model",
        f"{provider.slug}/{body.upstream_id}", access.ip,
    )  # fmt: skip
    return {"id": model_id}


async def _model(db: DbDep, access: TeamAccess, provider_id: UUID, model_id: UUID) -> Model:
    row = await db.scalar(
        select(Model).where(
            Model.id == model_id,
            Model.provider_id == provider_id,
            Model.team_id == access.team_id,
        )
    )
    if row is None:
        raise not_found("Model")
    return row


@router.patch("/{provider_id}/models/{model_id}")
async def patch_model(
    provider_id: UUID, model_id: UUID, body: ModelPatch, access: Configurer, db: DbDep
) -> dict[str, bool]:
    row = await _model(db, access, provider_id, model_id)
    changes = body.model_dump(exclude_none=True)
    for name, value in changes.items():
        setattr(row, name, value)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.updated", "model", row.upstream_id, access.ip,
        **changes,
    )  # fmt: skip
    return {"ok": True}


@router.delete("/{provider_id}/models/{model_id}", status_code=204)
async def delete_model(provider_id: UUID, model_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _model(db, access, provider_id, model_id)
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.removed", "model", row.upstream_id, access.ip
    )


@router.post("/{provider_id}/models/{model_id}/prices", status_code=201)
async def add_price(
    provider_id: UUID, model_id: UUID, body: PriceIn, access: Configurer, db: DbDep
) -> dict[str, int]:
    """Adds a price version. Charges already in the ledger keep the version they used."""
    row = await _model(db, access, provider_id, model_id)
    latest = await db.scalar(
        select(func.max(ModelPricing.version)).where(ModelPricing.model_id == model_id)
    )
    version = (latest or 0) + 1
    db.add(ModelPricing(id=uuid4(), model_id=model_id, version=version, **body.row()))
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.price_changed", "model", row.upstream_id, access.ip,
        version=version,
    )  # fmt: skip
    return {"version": version}
