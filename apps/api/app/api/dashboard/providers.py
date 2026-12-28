"""Provider deployments: configuration, credentials, discovery, models, prices, diagnosis."""

import re
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from pydantic import Field, model_validator
from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auditor, Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.core.container import Container
from app.core.errors import RelayError, bad_request, conflict, not_found
from app.core.money import usd_to_micro
from app.models import (
    ApiKey,
    AuditLog,
    CircuitBreakerEvent,
    DiscoveredModel,
    Model,
    ModelPricing,
    Provider,
    ProviderAttempt,
    ProviderHealthEvent,
    RoutingPolicy,
    RoutingRule,
    UsageLedger,
)
from app.providers.connection import STATUSES, Check, Target
from app.providers.presets import (
    Auth,
    Effort,
    ImageRule,
    Options,
    Preset,
    preset_of,
    presets,
    read_on,
)
from app.repositories.config import bump_config, provider_spec
from app.schemas.chat import Strict
from app.security.outbound import default_base_url, validate_base_url
from app.services import capabilities, deployments
from app.services.audit import audit
from app.services.deployments import current_price, price_json

router = APIRouter(prefix="/api/teams/{team_id}/providers", tags=["providers"])

Usd = Annotated[Decimal, Field(ge=0, le=100_000, max_digits=12, decimal_places=6)]
Name = Annotated[str, Field(min_length=1, max_length=80)]
ModelId = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[\w.:/@~+\-]+$")]
WireId = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[\w.:/@~+\-]+$")]
# The gateway keeps one HTTP client for each of these.
ConnectTimeout = Literal[1000, 2000, 5000, 10_000, 30_000]
HealthInterval = Annotated[int, Field(ge=30, le=3600)]
DiscoveryInterval = Annotated[int, Field(ge=60, le=43_200)]
_MAX_DEPLOYMENTS = 100
_DISCOVERY_COOLDOWN = timedelta(seconds=10)


class Limits(Strict):
    """Settings that a new deployment and an edit have in common."""

    priority: Annotated[int, Field(ge=0, le=10_000)] | None = None
    weight: Annotated[int, Field(ge=0, le=1000)] | None = None
    timeout_ms: Annotated[int, Field(ge=100, le=300_000)] | None = None
    connect_timeout_ms: ConnectTimeout | None = None
    max_concurrency: Annotated[int, Field(ge=1, le=10_000)] | None = None
    # These can be cleared by sending null.
    rpm: Annotated[int, Field(ge=1, le=100_000_000)] | None = None
    tpm: Annotated[int, Field(ge=1, le=2_000_000_000)] | None = None
    max_retries: Annotated[int, Field(ge=0, le=5)] | None = None
    health_interval_seconds: HealthInterval | None = None
    discovery_interval_minutes: DiscoveryInterval | None = None


_CLEARABLE = {
    "max_retries", "health_interval_seconds", "discovery_interval_minutes", "rpm", "tpm",
}  # fmt: skip


class ProviderPatch(Limits):
    name: Name | None = None
    enabled: bool | None = None
    breaker_threshold: Annotated[int, Field(ge=1, le=1000)] | None = None
    breaker_open_ms: Annotated[int, Field(ge=1000, le=3_600_000)] | None = None
    breaker_probes: Annotated[int, Field(ge=1, le=20)] | None = None
    base_url: Annotated[str, Field(max_length=300)] | None = None
    auth: Auth | None = None
    options: Options | None = None


Secret = Annotated[str, Field(min_length=8, max_length=500)]


class Credential(Strict):
    api_key: Secret


class Connection(Strict):
    preset: Annotated[str, Field(max_length=32)]
    base_url: Annotated[str, Field(max_length=300)] | None = None
    auth: Auth | None = None
    api_key: Secret | None = None
    options: Options = Options()
    connect_timeout_ms: ConnectTimeout = 5000


class PriceIn(Strict):
    input_usd_per_mtok: Usd
    output_usd_per_mtok: Usd
    cached_input_usd_per_mtok: Usd | None = None
    long_context_threshold: Annotated[int, Field(gt=0)] | None = None
    long_input_usd_per_mtok: Usd | None = None
    long_output_usd_per_mtok: Usd | None = None
    source: Annotated[str, Field(max_length=300)] = "entered manually"
    # maximum: the most a call may cost, for when the exact price is not known.
    # free: nothing is charged, as for a model on your own hardware.
    basis: Literal["custom", "maximum", "free"] | None = None
    effective_from: datetime | None = None

    @model_validator(mode="after")
    def _coherent(self) -> "PriceIn":
        zero = not (self.input_usd_per_mtok or self.output_usd_per_mtok)
        if self.basis == "free" and not zero:
            raise ValueError("A free price has to be zero")
        if self.basis == "maximum" and zero:
            raise ValueError("A maximum price of zero would allow no calls")
        if self.effective_from is not None:
            if self.effective_from.tzinfo is None:
                raise ValueError("effective_from needs a time zone")
            if self.effective_from < datetime.now(UTC) - timedelta(minutes=5):
                raise ValueError("effective_from cannot be in the past: old charges do not change")
        return self

    def row(self) -> dict[str, Any]:
        def micro(value: Decimal | None) -> int | None:
            return None if value is None else usd_to_micro(value)

        zero = not (self.input_usd_per_mtok or self.output_usd_per_mtok)
        return {
            "input_micro_per_mtok": usd_to_micro(self.input_usd_per_mtok),
            "output_micro_per_mtok": usd_to_micro(self.output_usd_per_mtok),
            "cached_input_micro_per_mtok": micro(self.cached_input_usd_per_mtok),
            "long_context_threshold": self.long_context_threshold,
            "long_input_micro_per_mtok": micro(self.long_input_usd_per_mtok),
            "long_output_micro_per_mtok": micro(self.long_output_usd_per_mtok),
            "source": self.source,
            "basis": self.basis or ("free" if zero else "custom"),
            "effective_from": self.effective_from,
        }


class CapabilitiesIn(Strict):
    """What an administrator states. Anything left out is taken from the next best source."""

    context_window: Annotated[int, Field(gt=0, le=100_000_000)] | None = None
    max_output_tokens: Annotated[int, Field(gt=0, le=10_000_000)] | None = None
    embedding_dimensions: Annotated[int, Field(gt=0, le=100_000)] | None = None
    supports_streaming: bool | None = None
    supports_temperature: bool | None = None
    supports_stop: bool | None = None
    supports_tools: bool | None = None
    supports_streaming_tools: bool | None = None
    supports_tool_choice: bool | None = None
    supports_parallel_tools: bool | None = None
    supports_json_mode: bool | None = None
    supports_json_schema: bool | None = None
    supports_strict: bool | None = None
    supports_dimensions: bool | None = None
    supports_vision: bool | None = None
    supports_responses: bool | None = None
    supports_responses_tools: bool | None = None
    reasoning_efforts: Annotated[list[Effort], Field(max_length=6)] | None = None
    image_rule: ImageRule | None = None

    def stated(self) -> dict[str, Any]:
        given = self.model_dump(mode="json", exclude_none=True)
        return {k: v for k, v in given.items() if k in capabilities.FIELDS}


class ModelIn(CapabilitiesIn):
    upstream_id: ModelId
    # The provider's own ID, when requests should use another name for the model.
    provider_model: WireId | None = None
    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    kind: Literal["chat", "embedding"] | None = None
    quality_tier: Annotated[int, Field(ge=1, le=5)] = 3
    enabled: bool = True
    price: PriceIn | None = None


class ImportIn(Strict):
    models: Annotated[list[ModelIn], Field(min_length=1, max_length=200)]


class DeploymentIn(Connection, Limits):
    connect_timeout_ms: ConnectTimeout = 5000
    name: Name
    slug: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9\-]{0,38}$")] | None = None
    enabled: bool = True
    models: Annotated[list[ModelIn], Field(max_length=200)] = []


class ModelPatch(CapabilitiesIn):
    display_name: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    provider_model: WireId | None = None
    quality_tier: Annotated[int, Field(ge=1, le=5)] | None = None
    enabled: bool | None = None
    # Capabilities to stop overriding: they go back to what the best other source says.
    reset: Annotated[list[capabilities.Field], Field(max_length=20)] = []


class ApplyIn(Strict):
    model_ids: Annotated[list[UUID], Field(min_length=1, max_length=500)]


# --- the provider catalog and unsaved connections ----------------------------


@router.get("/presets")
async def list_presets(access: Viewer, container: ContainerDep) -> dict[str, Any]:
    settings = container.settings
    return {
        "read_on": read_on(),
        "custom_endpoints": settings.custom_endpoints,
        "presets": deployments.all_presets(settings.gateway_engine, container.registry.outbound),
    }


def _target(body: Connection, container: Container) -> tuple[Preset, Target]:
    """Checks a connection someone typed in against the preset and the operator's policy."""
    preset = presets().get(body.preset)
    if preset is None:
        raise bad_request("This provider is not known", param="preset")
    auth = body.auth or preset.auth[0]
    if auth not in preset.auth:
        raise bad_request(f"{preset.name} does not use this kind of sign-in", param="auth")
    options = body.options.model_dump(exclude_none=True)
    if options and not preset.tunable:
        raise bad_request(f"The compatibility settings of {preset.name} are fixed", param="options")
    url = body.base_url or default_base_url(preset.id, container.settings)
    if not url:
        raise bad_request("This provider needs a base URL", param="base_url")
    url = validate_base_url(url, preset.id, container.settings)
    if auth == "none":
        if body.api_key:
            raise bad_request("This endpoint is set up to need no API key", param="api_key")
        if not container.registry.outbound.is_local(url):
            raise bad_request(
                "Only local endpoints approved by the operator can be used without a key",
                code="credential_required", param="auth",
            )  # fmt: skip
    profile = preset.profile.model_copy(update=options)
    target = Target(
        preset, url, auth, body.api_key.strip() if body.api_key else None, profile.path_prefix,
        body.connect_timeout_ms / 1000,
    )  # fmt: skip
    return preset, target


def _report(result: Check) -> dict[str, Any]:
    return {
        "ok": result.up,
        "status": result.status,
        "message": result.message,
        "remedy": result.remedy,
        "latency_ms": round(result.latency_ms, 1),
        "steps": result.steps(),
        # Named here because people ask: listing models costs nothing, but it is a request.
        "billable": False,
    }


@router.post("/validate")
async def validate(body: Connection, access: Configurer, container: ContainerDep) -> dict[str, Any]:
    """Tries a connection before it is saved. Free: it reads the list of models."""
    preset, target = _target(body, container)
    if target.auth != "none" and not target.api_key:
        raise bad_request("Enter the API key to test the connection", param="api_key")
    await deployments.allow_check(container, access.team_id)
    result = await deployments.check(container, target)
    offers = result.offers or []
    if result.offers is not None:
        await deployments.remember(container, access.team_id, target, offers)
    listed = {o.id: o.details() for o in offers}
    # A documented model that this key does not list is not offered as if it were available.
    ids = list(listed) or [m.id for m in preset.models]
    return {
        **_report(result),
        "listed": result.offers is not None,
        "models": [deployments.suggestion(preset, i, listed.get(i)) for i in ids],
    }


async def _free_slug(db: DbDep, team_id: UUID, wanted: str | None, name: str) -> str:
    taken = set(await db.scalars(select(Provider.slug).where(Provider.team_id == team_id)))
    if len(taken) >= _MAX_DEPLOYMENTS:
        raise conflict(f"A team can have {_MAX_DEPLOYMENTS} deployments", "too_many_deployments")
    # "relay/..." names policies, and "new" is the address of the setup page.
    taken |= {"relay", "new"}
    if wanted:
        if wanted in taken:
            raise conflict(f"The deployment ID '{wanted}' is already in use", "slug_exists")
        return wanted
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:34].strip("-") or "provider"
    return next(
        s for s in (base, *(f"{base}-{n}" for n in range(2, _MAX_DEPLOYMENTS + 3)))
        if s not in taken
    )  # fmt: skip


@router.post("", status_code=201)
async def create_provider(
    body: DeploymentIn, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Saves a deployment and the chosen models in one step. No policy is changed."""
    preset, target = _target(body, container)
    if body.enabled and target.auth != "none" and not target.api_key:
        raise conflict("Add an API key before enabling this provider", "credential_required")
    # One at a time per team, so two quick submissions cannot both find the name free.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"dep:{access.team_id}"))))
    slug = await _free_slug(db, access.team_id, body.slug, body.name)
    limits = {k: v for k in Limits.model_fields if (v := getattr(body, k)) is not None}
    row = Provider(
        id=uuid4(), team_id=access.team_id, slug=slug, name=body.name.strip(),
        kind=preset.protocol, preset=preset.id, auth=target.auth,
        options=body.options.model_dump(exclude_none=True), base_url=target.base_url,
        enabled=body.enabled, is_local=container.registry.outbound.is_local(target.base_url),
        **limits,
    )  # fmt: skip
    if target.api_key:
        _store_key(row, target.api_key, container)
    db.add(row)
    await db.flush()
    offers = await deployments.recall(container, access.team_id, target)
    if offers is not None:
        await deployments.store_offers(db, row, offers)
    details = {o.id: o.details() for o in offers or []}
    await _import(db, row, body.models, details)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.created", "provider", slug, access.ip,
        provider=slug, preset=preset.id, base_url=row.base_url, auth=row.auth,
        models=len(body.models),
    )  # fmt: skip
    return {"id": row.id, "slug": slug}


async def _import(
    db: DbDep, row: Provider, models: list[ModelIn], details: dict[str, dict[str, Any]]
) -> list[UUID]:
    wanted = [m.upstream_id for m in models]
    taken = set(
        await db.scalars(
            select(Model.upstream_id).where(
                Model.provider_id == row.id, Model.upstream_id.in_(wanted)
            )
        )
    )
    if taken or len(set(wanted)) != len(wanted):
        names = ", ".join(sorted(taken)[:3]) or "a model named twice"
        raise conflict(f"This model is already configured: {names}", "model_exists")
    return [
        await deployments.import_model(
            db, row, details.get(m.provider_model or m.upstream_id),
            upstream_id=m.upstream_id, provider_model=m.provider_model,
            display_name=m.display_name, kind=m.kind, enabled=m.enabled,
            quality_tier=m.quality_tier, admin=m.stated(),
            price=m.price.row() if m.price else None,
        )
        for m in models
    ]  # fmt: skip


# --- configured deployments --------------------------------------------------


_OK = ProviderAttempt.status == "success"


@router.get("")
async def list_providers(
    access: Viewer, container: ContainerDep, db: DbDep
) -> list[dict[str, Any]]:
    return await provider_list(container, db, access.team_id)


async def provider_list(
    container: Container, db: AsyncSession, team_id: UUID
) -> list[dict[str, Any]]:
    since = datetime.now(UTC) - timedelta(hours=24)
    stats = {
        r.provider_id: r
        for r in await db.execute(
            select(
                ProviderAttempt.provider_id,
                func.count().label("total"),
                func.count().filter(ProviderAttempt.status == "failed").label("failed"),
                func.avg(ProviderAttempt.latency_ms).filter(_OK).label("latency"),
                func.percentile_cont(0.5)
                .within_group(ProviderAttempt.latency_ms)
                .filter(_OK)
                .label("p50"),
                func.percentile_cont(0.95)
                .within_group(ProviderAttempt.latency_ms)
                .filter(_OK)
                .label("p95"),
            )
            .where(ProviderAttempt.team_id == team_id, ProviderAttempt.created_at >= since)
            .group_by(ProviderAttempt.provider_id)
        )
    }
    spent: dict[str, int] = {
        slug: int(cost)
        for slug, cost in await db.execute(
            select(UsageLedger.provider, func.sum(UsageLedger.cost_micro))
            .where(UsageLedger.team_id == team_id, UsageLedger.created_at >= since)
            .group_by(UsageLedger.provider)
        )
    }
    offered: dict[UUID, int] = {
        provider_id: count
        for provider_id, count in await db.execute(
            select(DiscoveredModel.provider_id, func.count())
            .where(DiscoveredModel.team_id == team_id, DiscoveredModel.missing_since.is_(None))
            .group_by(DiscoveredModel.provider_id)
        )
    }
    prices: dict[UUID, list[ModelPricing]] = {}
    for p in await db.scalars(
        select(ModelPricing)
        .join(Model, Model.id == ModelPricing.model_id)
        .where(Model.team_id == team_id)
        .order_by(ModelPricing.version)
    ):
        prices.setdefault(p.model_id, []).append(p)
    models: dict[UUID, list[Model]] = {}
    for m in await db.scalars(
        select(Model).where(Model.team_id == team_id).order_by(Model.created_at, Model.id)
    ):
        models.setdefault(m.provider_id, []).append(m)
    now = datetime.now(UTC)
    # Which keys can name a model directly, past every alias and its policy.
    reach = [
        set(allowed)
        for allowed in await db.scalars(
            select(ApiKey.allowed_models).where(
                ApiKey.team_id == team_id,
                ApiKey.scopes.bool_op("?|")(array(["chat", "embeddings"])),
                or_(ApiKey.revoked_at.is_(None), ApiKey.revoked_at > now),
                or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
            )
        )
    ]
    unrestricted = sum(not allowed for allowed in reach)

    def direct(slug: str, m: Model) -> dict[str, int]:
        named = sum(f"{slug}/{m.upstream_id}" in allowed for allowed in reach)
        return {"unrestricted_keys": unrestricted, "named_keys": named}

    rows = list(
        await db.scalars(
            select(Provider)
            .where(Provider.team_id == team_id)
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
        limit = max(container.settings.health_stale_seconds, float(health.get("ttl") or 0))
        stale = not health or time.time() - float(health.get("ts", 0)) > limit
        spec, preset = provider_spec(provider), preset_of(provider.kind, provider.preset)
        configured = spec.configured
        if not configured:
            status = "not_configured"
        elif not provider.enabled:
            status = "disabled"
        else:
            status = "unknown" if stale else health["status"]
        own = models.get(provider.id, [])
        errors = stat.failed / stat.total if stat and stat.total else 0.0
        diagnosis = _diagnose(
            status, health.get("diag") or "", health.get("msg") or "", state,
            degraded=bool(stat and stat.total >= _MIN_SAMPLE and errors >= _DEGRADED_ERRORS),
            gone=any(m.enabled and m.lifecycle == "unavailable" for m in own),
        )  # fmt: skip
        out.append(
            {
                "id": provider.id,
                "slug": provider.slug,
                "name": provider.name,
                "kind": provider.kind,
                "preset": provider.preset or provider.kind,
                "provider_name": preset.name if preset else "Simulated",
                "auth": spec.auth or (preset.auth[0] if preset else "none"),
                "options": provider.options,
                "tunable": bool(preset and preset.tunable),
                "engine_supported": container.settings.gateway_engine == "rust"
                or spec.python_engine,
                "simulated": provider.kind == "mock",
                "is_local": provider.is_local,
                "enabled": provider.enabled,
                "base_url": provider.base_url,
                "credential_hint": provider.credential_hint,
                "needs_credential": _needs_key(provider),
                "priority": provider.priority,
                "weight": provider.weight,
                "timeout_ms": provider.timeout_ms,
                "connect_timeout_ms": provider.connect_timeout_ms,
                "max_retries": provider.max_retries,
                "health_interval_seconds": provider.health_interval_seconds,
                "discovery_interval_minutes": provider.discovery_interval_minutes,
                "discovery": {
                    "status": provider.discovery_status,
                    "error": provider.discovery_error,
                    "attempted_at": provider.discovery_attempted_at,
                    "discovered_at": provider.discovered_at,
                    "available": offered.get(provider.id, 0),
                },
                "max_concurrency": provider.max_concurrency,
                "rpm": provider.rpm,
                "tpm": provider.tpm,
                "breaker_threshold": provider.breaker_threshold,
                "breaker_open_ms": provider.breaker_open_ms,
                "breaker_probes": provider.breaker_probes,
                "status": status,
                "diagnosis": diagnosis,
                "breaker": state,
                "last_check": datetime.fromtimestamp(float(health["ts"]), UTC) if health else None,
                "last_check_message": health.get("msg") if health else None,
                "requests_24h": stat.total if stat else 0,
                "error_rate_24h": errors if stat else None,
                "avg_latency_ms_24h": stat.latency if stat else None,
                "p50_latency_ms_24h": stat.p50 if stat else None,
                "p95_latency_ms_24h": stat.p95 if stat else None,
                "cost_micro_24h": spent.get(provider.slug, 0),
                "models": [
                    {**_model_json(m, prices.get(m.id, [])), **direct(provider.slug, m)}
                    for m in own
                ],
            }
        )
    return out


_MIN_SAMPLE = 5
_DEGRADED_ERRORS = 0.1


def _diagnose(
    status: str, check: str, message: str, breaker: str, *, degraded: bool, gone: bool
) -> dict[str, str]:
    """One word for how a deployment is doing, the evidence, and what to do about it."""
    if status == "disabled":
        kind, message = "disabled", ""
    elif status == "not_configured":
        return {
            "status": "not_configured", "message": "No API key is stored.",
            "remedy": "Add an API key to use this provider.",
        }  # fmt: skip
    elif status == "unknown":
        kind, message = "unknown", "Not checked recently."
    elif status == "down" or check not in ("", "healthy"):
        kind = check if check in STATUSES else "unreachable"
    elif gone:
        kind, message = "model_unavailable", "The provider no longer lists an enabled model."
    elif breaker != "closed" or degraded:
        kind = "degraded"
        message = (
            "The circuit breaker is not closed." if breaker != "closed"
            else "More than 10% of calls failed in the last 24 hours."
        )  # fmt: skip
    else:
        kind = "healthy"
    return {"status": kind, "message": message, "remedy": STATUSES[kind][1]}


def _state(m: Model) -> str:
    if not m.enabled:
        return "disabled" if m.disabled_by_admin else "configured"
    return "enabled" if m.lifecycle == "active" else m.lifecycle


def _model_json(m: Model, prices: list[ModelPricing]) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "id": m.id,
        "upstream_id": m.upstream_id,
        "provider_model": m.provider_model,
        "display_name": m.display_name,
        "kind": m.kind,
        **{name: getattr(m, name) for name in capabilities.FIELDS},
        "capability_sources": m.capability_sources,
        "quality_tier": m.quality_tier,
        "enabled": m.enabled,
        "state": _state(m),
        "lifecycle": m.lifecycle,
        "lifecycle_note": m.lifecycle_note,
        "price": price_json(current_price(prices, now)),
        "next_price": next(
            (
                price_json(p)
                for p in sorted(prices, key=lambda p: p.effective_from)
                if p.effective_from > now
            ),
            None,
        ),
    }


def _needs_key(row: Provider) -> bool:
    preset = preset_of(row.kind, row.preset)
    return (row.auth or (preset.auth[0] if preset else "none")) != "none"


def _store_key(row: Provider, secret: str, container: Container) -> None:
    row.credential_ciphertext = container.secrets.encrypt(secret)
    row.credential_hint = f"…{secret[-4:]}"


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
    sent = body.model_dump(exclude_unset=True, exclude={"options"})
    changes = {k: v for k, v in sent.items() if v is not None or k in _CLEARABLE}
    preset = preset_of(row.kind, row.preset)
    if body.options is not None:
        if preset is None or not preset.tunable:
            raise bad_request("The compatibility settings of this provider are fixed")
        changes["options"] = body.options.model_dump(exclude_none=True)
    if "auth" in changes and (preset is None or changes["auth"] not in preset.auth):
        raise bad_request("This provider does not use this kind of sign-in", param="auth")
    if "base_url" in changes:
        if row.kind == "mock":
            raise bad_request("Simulated providers have no base URL", param="base_url")
        changes["base_url"] = validate_base_url(
            changes["base_url"], row.preset or row.kind, container.settings
        )
        if changes["base_url"] != row.base_url:
            if row.credential_ciphertext:
                # Otherwise an editor could redirect a key they are not able to read.
                row.credential_ciphertext = row.credential_hint = None
                changes["credential_removed"] = True
            # Ollama is always one's own machine; every other endpoint has to qualify.
            row.is_local = row.kind == "ollama" or container.registry.outbound.is_local(
                changes["base_url"]
            )
            # What the old endpoint offered says nothing about the new one.
            await db.execute(delete(DiscoveredModel).where(DiscoveredModel.provider_id == row.id))
            row.discovery_status = "never"
            row.discovery_error = ""
            row.discovered_at = None
    for name, value in changes.items():
        if name != "credential_removed":
            setattr(row, name, value)
    if not _needs_key(row) and row.kind not in ("mock", "ollama") and not row.is_local:
        raise bad_request(
            "Only local endpoints approved by the operator can be used without a key", param="auth"
        )
    if changes.get("enabled") and _needs_key(row) and not row.credential_ciphertext:
        raise conflict("Add an API key before enabling this provider", "credential_required")
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.updated", "provider", row.slug, access.ip,
        provider=row.slug, **changes,
    )  # fmt: skip
    return {"ok": True}


@router.put("/{provider_id}/credential")
async def set_credential(
    provider_id: UUID, body: Credential, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, str]:
    row = await _provider(db, access, provider_id)
    if not _needs_key(row):
        raise bad_request("This provider does not use an API key")
    secret = body.api_key.strip()
    _store_key(row, secret, container)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.credential_set", "provider", row.slug,
        access.ip, provider=row.slug,
    )  # fmt: skip
    return {"credential_hint": row.credential_hint or ""}


@router.delete("/{provider_id}/credential", status_code=204)
async def delete_credential(provider_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _provider(db, access, provider_id)
    row.credential_ciphertext = row.credential_hint = None
    row.enabled = row.enabled and not _needs_key(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.credential_removed", "provider", row.slug,
        access.ip, provider=row.slug,
    )  # fmt: skip


@router.delete("/{provider_id}", status_code=204)
async def delete_provider(provider_id: UUID, access: Configurer, db: DbDep) -> None:
    """Removes a deployment that no policy uses. Its requests and charges stay on record."""
    row = await _provider(db, access, provider_id)
    used = list(
        await db.scalars(
            select(RoutingPolicy.alias)
            .join(RoutingRule, RoutingRule.policy_id == RoutingPolicy.id)
            .join(Model, Model.id == RoutingRule.model_id)
            .where(Model.provider_id == provider_id)
            .distinct()
            .order_by(RoutingPolicy.alias)
        )
    )
    if used:
        raise conflict(f"Remove its models from {', '.join(used)} first", "provider_in_use")
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "provider.deleted", "provider", row.slug, access.ip,
        provider=row.slug,
    )  # fmt: skip


# --- checks and discovery ----------------------------------------------------


async def _callable(db: DbDep, access: TeamAccess, provider_id: UUID) -> Provider:
    row = await _provider(db, access, provider_id)
    if not provider_spec(row).configured:
        raise conflict("Add an API key before testing this provider", "credential_required")
    return row


@router.post("/{provider_id}/test")
async def test_provider(
    provider_id: UUID, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Connectivity check. Free: it never generates tokens."""
    row = await _callable(db, access, provider_id)
    await deployments.allow_check(container, access.team_id)
    target = deployments.target_of(container, row)
    if target is None:
        result = await deployments.probe(container, row)
    else:
        result = await deployments.check(container, target)
        if result.offers is not None:
            await deployments.store_offers(db, row, result.offers)
    await deployments.record(container, row, result)
    return _report(result)


@router.post("/{provider_id}/discover")
async def discover(
    provider_id: UUID, access: Configurer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Refreshes the list of offered models and says what changed. Changes nothing in use."""
    row = await _callable(db, access, provider_id)
    last = row.discovery_attempted_at
    if last and datetime.now(UTC) - last < _DISCOVERY_COOLDOWN:
        raise RelayError(
            429, "too_soon", "The models were refreshed a moment ago", type_="rate_limit_error",
            headers={"Retry-After": str(int(_DISCOVERY_COOLDOWN.total_seconds()))},
        )  # fmt: skip
    await deployments.allow_check(container, access.team_id)
    result = await deployments.discover(container, db, row)
    await db.flush()
    await audit(
        db, access.team_id, access.user, "provider.discovered", "provider", row.slug, access.ip,
        provider=row.slug, outcome=result.status, models=len(result.offers or []),
    )  # fmt: skip
    return {**_report(result), "changes": await deployments.changes(db, row)}


@router.get("/{provider_id}/changes")
async def preview_changes(provider_id: UUID, access: Viewer, db: DbDep) -> dict[str, Any]:
    return await deployments.changes(db, await _provider(db, access, provider_id))


@router.post("/{provider_id}/changes/apply")
async def apply_changes(
    provider_id: UUID, body: ApplyIn, access: Configurer, db: DbDep
) -> dict[str, Any]:
    """Accepts what discovery proposed for the chosen models."""
    row = await _provider(db, access, provider_id)
    applied = await deployments.apply_changes(db, row, set(body.model_ids))
    if applied:
        await bump_config(db, access.team_id)
        await audit(
            db, access.team_id, access.user, "provider.changes_applied", "provider", row.slug,
            access.ip, provider=row.slug, changes=applied,
        )  # fmt: skip
    return {"applied": applied}


@router.get("/{provider_id}/available-models")
async def available_models(
    provider_id: UUID,
    access: Viewer,
    db: DbDep,
    search: Annotated[str, Query(max_length=80)] = "",
    kind: Literal["chat", "embedding"] | None = None,
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """What the provider offered at the last discovery. Reading it calls nobody."""
    row = await _provider(db, access, provider_id)
    preset = preset_of(row.kind, row.preset)
    query = select(DiscoveredModel).where(DiscoveredModel.provider_id == row.id)
    if search:
        query = query.where(
            or_(
                DiscoveredModel.upstream_id.icontains(search, autoescape=True),
                DiscoveredModel.details["name"].astext.icontains(search, autoescape=True),
            )
        )
    if kind:
        query = query.where(DiscoveredModel.details["kind"].astext == kind)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    page = await db.scalars(query.order_by(DiscoveredModel.upstream_id).offset(offset).limit(limit))
    configured = {
        m.provider_model or m.upstream_id: _state(m)
        for m in await db.scalars(select(Model).where(Model.provider_id == row.id))
    }
    return {
        "total": total or 0,
        "discovered_at": row.discovered_at,
        "models": [
            {
                **deployments.suggestion(preset, d.upstream_id, d.details),
                "state": configured.get(
                    d.upstream_id, "unavailable" if d.missing_since else "discovered"
                ),
                "configured": d.upstream_id in configured,
                "first_seen_at": d.first_seen_at,
                "missing_since": d.missing_since,
            }
            for d in page
            if preset
        ],
    }


@router.get("/{provider_id}/diagnostics")
async def diagnostics(
    provider_id: UUID, access: Viewer, container: ContainerDep, db: DbDep
) -> dict[str, Any]:
    """Configuration that cannot work, and recent failures by kind. No prompts, no keys."""
    row = await _provider(db, access, provider_id)
    models = list(await db.scalars(select(Model).where(Model.provider_id == row.id)))
    priced = set(
        await db.scalars(
            select(ModelPricing.model_id).where(
                ModelPricing.model_id.in_([m.id for m in models]),
                ModelPricing.effective_from <= func.now(),
            )
        )
    )
    since = datetime.now(UTC) - timedelta(days=7)
    failed = (
        ProviderAttempt.provider_id == row.id,
        ProviderAttempt.status == "failed",
        ProviderAttempt.created_at >= since,
    )
    kinds = await db.execute(
        select(
            ProviderAttempt.error_class,
            func.count().label("count"),
            func.max(ProviderAttempt.created_at).label("last_at"),
        )
        .where(*failed)
        .group_by(ProviderAttempt.error_class)
        .order_by(func.count().desc())
    )
    recent = await db.scalars(
        select(ProviderAttempt).where(*failed).order_by(ProviderAttempt.created_at.desc()).limit(20)
    )
    engine = container.settings.gateway_engine
    return {
        "warnings": deployments.warnings_of(row, models, priced, engine),
        "error_kinds": [
            {
                "kind": k.error_class, "count": k.count, "last_at": k.last_at,
                "remedy": _ERROR_REMEDIES.get(k.error_class or "", ""),
            }
            for k in kinds
        ],
        "recent_errors": [
            {
                "request_id": a.request_id, "model": a.model, "kind": a.error_class,
                "message": a.error_message, "http_status": a.http_status,
                "created_at": a.created_at,
            }
            for a in recent
        ],
    }  # fmt: skip


_ERROR_REMEDIES = {
    "invalid_credentials": "Check that the key is active and the account has credit.",
    "rate_limited": "Review the provider's quota, or lower this deployment's concurrency.",
    "unsupported_capability": "Refresh the available models and check the model's name.",
    "timeout": "Raise the request timeout, or check how busy the server is.",
    "connection": "Check the endpoint and whether the server is running.",
    "unavailable": "The provider is overloaded or down. Fallbacks cover this.",
    "internal": "The provider failed. Check its status page if this continues.",
    "invalid_request": "The provider refused the request. Check the model's capabilities.",
    "content_policy": "The provider refused the content. Another provider may judge differently.",
}


@router.get("/{provider_id}/activity")
async def activity(provider_id: UUID, access: Auditor, db: DbDep) -> list[dict[str, Any]]:
    """Who changed this deployment, newest first."""
    row = await _provider(db, access, provider_id)
    entries = await db.scalars(
        select(AuditLog)
        .where(AuditLog.team_id == access.team_id, AuditLog.details["provider"].astext == row.slug)
        .order_by(AuditLog.created_at.desc())
        .limit(100)
    )
    return [
        {
            "id": a.id, "action": a.action, "actor": a.actor_email, "target_id": a.target_id,
            "details": {k: v for k, v in a.details.items() if k != "provider"},
            "created_at": a.created_at,
        }
        for a in entries
    ]  # fmt: skip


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


async def _details(db: DbDep, row: Provider, ids: list[str]) -> dict[str, dict[str, Any]]:
    found = await db.scalars(
        select(DiscoveredModel).where(
            DiscoveredModel.provider_id == row.id, DiscoveredModel.upstream_id.in_(ids)
        )
    )
    return {d.upstream_id: d.details for d in found}


@router.post("/{provider_id}/import", status_code=201)
async def import_models(
    provider_id: UUID, body: ImportIn, access: Configurer, db: DbDep
) -> dict[str, list[UUID]]:
    """Configures several models at once. No policy is changed."""
    row = await _provider(db, access, provider_id)
    details = await _details(db, row, [m.provider_model or m.upstream_id for m in body.models])
    ids = await _import(db, row, body.models, details)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.imported", "provider", row.slug, access.ip,
        provider=row.slug, models=[m.upstream_id for m in body.models],
    )  # fmt: skip
    return {"ids": ids}


@router.post("/{provider_id}/models", status_code=201)
async def create_model(
    provider_id: UUID, body: ModelIn, access: Configurer, db: DbDep
) -> dict[str, UUID]:
    row = await _provider(db, access, provider_id)
    details = await _details(db, row, [body.provider_model or body.upstream_id])
    [model_id] = await _import(db, row, [body], details)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.added", "model",
        f"{row.slug}/{body.upstream_id}"[:80], access.ip, provider=row.slug,
        model=body.upstream_id, stated=body.stated(),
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
    provider = await _provider(db, access, provider_id)
    stated = body.stated()
    if both := sorted(set(stated) & set(body.reset)):
        raise bad_request(f"{both[0]} is both set and reset", param="reset")
    changes = {k: getattr(body, k) for k in ("display_name", "quality_tier", "enabled")}
    changes = {k: v for k, v in changes.items() if v is not None} | stated
    if body.provider_model is not None:
        same = body.provider_model == row.upstream_id
        changes["provider_model"] = None if same else body.provider_model
    before = {name: getattr(row, name) for name in stated}
    for name, value in changes.items():
        setattr(row, name, value)
    if body.enabled is not None:
        row.disabled_by_admin = not body.enabled
    capabilities.mark(row, "admin", stated)
    adopt = list(body.reset)
    if stated.get("supports_vision") and row.image_rule is None:
        # A priced model takes no images without a limit on their cost, so use a known one.
        adopt.append("image_rule")
    if adopt:
        wire = row.provider_model or row.upstream_id
        details = await _details(db, provider, [wire])
        preset = preset_of(provider.kind, provider.preset)
        _, values, sources = deployments.describe(preset, wire, details.get(wire), {}, row.kind)
        for name in adopt:
            setattr(row, name, values[name])
        row.capability_sources = {
            **row.capability_sources, **{n: sources[n] for n in adopt}
        }  # fmt: skip
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.updated", "model", row.upstream_id[:80], access.ip,
        provider=provider.slug, model=row.upstream_id, **changes,
        **({"previous": before} if before else {}), **({"reset": body.reset} if body.reset else {}),
    )  # fmt: skip
    return {"ok": True}


@router.delete("/{provider_id}/models/{model_id}", status_code=204)
async def delete_model(provider_id: UUID, model_id: UUID, access: Configurer, db: DbDep) -> None:
    provider = await _provider(db, access, provider_id)
    row = await _model(db, access, provider_id, model_id)
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.removed", "model", row.upstream_id[:80], access.ip,
        provider=provider.slug, model=row.upstream_id,
    )  # fmt: skip


@router.post("/{provider_id}/models/{model_id}/prices", status_code=201)
async def add_price(
    provider_id: UUID, model_id: UUID, body: PriceIn, access: Configurer, db: DbDep
) -> dict[str, int]:
    """Adds a price version. Charges already in the ledger keep the version they used."""
    provider = await _provider(db, access, provider_id)
    row = await _model(db, access, provider_id, model_id)
    version = await deployments.add_price_row(db, model_id, body.row())
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "model.price_changed", "model", row.upstream_id[:80],
        access.ip, provider=provider.slug, model=row.upstream_id, version=version,
        effective_from=body.effective_from.isoformat() if body.effective_from else None,
        basis=body.row()["basis"],
    )  # fmt: skip
    return {"version": version}


@router.get("/{provider_id}/models/{model_id}/prices")
async def list_prices(
    provider_id: UUID, model_id: UUID, access: Viewer, db: DbDep
) -> list[dict[str, Any]]:
    """Every price the model has had or will have, newest first."""
    await _model(db, access, provider_id, model_id)
    rows = list(
        await db.scalars(
            select(ModelPricing)
            .where(ModelPricing.model_id == model_id)
            .order_by(ModelPricing.effective_from.desc(), ModelPricing.version.desc())
        )
    )
    current = current_price(rows, datetime.now(UTC))
    return [{**(price_json(p) or {}), "current": p is current} for p in rows]
