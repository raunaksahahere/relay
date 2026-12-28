"""Provider deployments: connection checks, model discovery, change previews and imports.

Discovery only records what a provider offers. A model can be used after an administrator
imports it, and is routed to after they add it to a policy or call it by name.
"""

import json
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.container import Container
from app.core.errors import RelayError
from app.core.money import usd_to_micro
from app.models import DiscoveredModel, Model, ModelPricing, Provider, RoutingPolicy, RoutingRule
from app.providers import connection
from app.providers.connection import Check, Offer, Target
from app.providers.presets import PYTHON_ENGINE_PRESETS, Preset, preset_of, presets
from app.repositories.config import provider_spec
from app.services import capabilities
from app.services.provisioning import catalog_model, price_row, simulated_facts

_CHECKS_PER_MINUTE = 30
_KEEP_CHECK_S = 900
# Presets whose rows existed before capabilities had sources.
_LEGACY = {"openai", "anthropic", "ollama", "mock"}


async def allow_check(c: Container, team_id: UUID) -> None:
    """Checks make Relay call out, so a team can only ask for so many."""
    key = f"checks:{team_id}:{int(datetime.now(UTC).timestamp()) // 60}"
    async with c.redis.pipeline(transaction=False) as pipe:
        pipe.incr(key)
        pipe.expire(key, 120)
        used = (await pipe.execute())[0]
    if used > _CHECKS_PER_MINUTE:
        raise RelayError(
            429, "too_many_checks", "Too many connection checks. Try again in a minute",
            type_="rate_limit_error", headers={"Retry-After": "60"},
        )  # fmt: skip


def target_of(c: Container, row: Provider) -> Target | None:
    """None for simulated providers, which have no endpoint."""
    spec, preset = provider_spec(row), preset_of(row.kind, row.preset)
    if preset is None:
        return None
    key = row.credential_ciphertext
    return Target(
        preset=preset,
        base_url=row.base_url or "",
        auth=spec.auth or preset.auth[0],
        api_key=c.secrets.decrypt(key) if key else None,
        path_prefix=spec.profile.path_prefix,
        connect_timeout_s=row.connect_timeout_ms / 1000,
    )


async def check(c: Container, target: Target) -> Check:
    return await connection.check(c.registry.client, c.registry.outbound, target)


async def probe(c: Container, row: Provider) -> Check:
    """The recurring health check. Free: it never generates tokens."""
    if target := target_of(c, row):
        return await connection.ping(c.registry.client, c.registry.outbound, target)
    healthy, message = await c.registry.simulator.health(row.id)
    return Check("healthy" if healthy else "unreachable", message, 0.0)


async def record(c: Container, row: Provider, result: Check) -> str:
    """Stores a health result and returns the previous status."""
    interval = row.health_interval_seconds or 0
    fresh = interval + 2 * c.settings.health_interval_seconds if interval else 0
    if result.status == "rate_limited":  # it will be left alone for a while, see the worker
        fresh = max(fresh, RATE_LIMITED_PAUSE_S + 2 * c.settings.health_interval_seconds)
    status = "healthy" if result.up else "down"
    return await c.signals.record_health(
        row.id, status, result.latency_ms, result.message, result.status, fresh
    )


RATE_LIMITED_PAUSE_S = 300


# --- results of unsaved checks -----------------------------------------------


def _check_key(c: Container, team_id: UUID, target: Target) -> str:
    """Names the connection without containing any of it."""
    parts = [target.preset.id, target.base_url, target.auth, target.path_prefix]
    digest = c.secrets.digest("provider_check", "\n".join([*parts, target.api_key or ""]))
    return f"check:{team_id}:{digest}"


async def remember(c: Container, team_id: UUID, target: Target, offers: list[Offer]) -> None:
    """Keeps the model list between the setup steps, so saving need not ask again."""
    body = json.dumps([asdict(o) for o in offers])
    await c.redis.set(_check_key(c, team_id, target), body, ex=_KEEP_CHECK_S)


async def recall(c: Container, team_id: UUID, target: Target) -> list[Offer] | None:
    body = await c.redis.get(_check_key(c, team_id, target))
    return None if body is None else [Offer(**o) for o in json.loads(body)]


# --- discovery ---------------------------------------------------------------


async def store_offers(db: AsyncSession, row: Provider, offers: list[Offer]) -> None:
    """Records a successful listing. Configured models are marked, never removed."""
    now = datetime.now(UTC)
    row.discovery_status = "ok"
    row.discovery_error = ""
    row.discovery_attempted_at = row.discovered_at = now
    if not offers:
        return  # an empty list is more likely a fault than the end of every model
    for start in range(0, len(offers), 500):
        stmt = insert(DiscoveredModel).values(
            [
                {
                    "id": uuid4(), "team_id": row.team_id, "provider_id": row.id,
                    "upstream_id": o.id, "details": o.details(),
                    "first_seen_at": now, "last_seen_at": now, "missing_since": None,
                }
                for o in offers[start : start + 500]
            ]
        )  # fmt: skip
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=["provider_id", "upstream_id"],
                set_={
                    "details": stmt.excluded.details,
                    "last_seen_at": now,
                    "missing_since": None,
                },
            )
        )
    await db.execute(
        update(DiscoveredModel)
        .where(
            DiscoveredModel.provider_id == row.id,
            DiscoveredModel.last_seen_at < now,
            DiscoveredModel.missing_since.is_(None),
        )
        .values(missing_since=now)
    )
    by_id = {o.id: o for o in offers} | {a: o for o in offers for a in o.aliases}
    seen_before = set(
        await db.scalars(
            select(DiscoveredModel.upstream_id).where(DiscoveredModel.provider_id == row.id)
        )
    )
    for model in await db.scalars(select(Model).where(Model.provider_id == row.id)):
        wire = model.provider_model or model.upstream_id
        if offer := by_id.get(wire):
            model.lifecycle = offer.lifecycle
            model.lifecycle_note = offer.note[:200]
        elif wire in seen_before:
            # Never seen says nothing: some providers accept models they do not list.
            model.lifecycle = "unavailable"
            model.lifecycle_note = "The provider no longer lists this model"


async def discover(c: Container, db: AsyncSession, row: Provider) -> Check:
    """Refreshes what the provider offers. A failure leaves the last result in place."""
    target = target_of(c, row)
    if target is None:
        raise RelayError(
            409, "simulated_provider", "Simulated providers have a fixed set of models"
        )
    result = await check(c, target)
    if result.status == "unlisted":
        await store_offers(db, row, [])
    elif result.offers is None:
        row.discovery_status, row.discovery_error = "failed", result.message[:300]
        row.discovery_attempted_at = datetime.now(UTC)
    else:
        await store_offers(db, row, result.offers)
    return result


# --- what is known about a model ---------------------------------------------


def _facts(details: dict[str, Any] | None) -> capabilities.Facts:
    return dict((details or {}).get("capabilities") or {})


def _legacy_assumptions(preset_id: str, admin: dict[str, Any]) -> dict[str, Any]:
    """v0.2.0 had fewer flags, and each covered the finer ones added since."""
    if preset_id not in _LEGACY:
        return {}
    implied = {
        "supports_streaming_tools": "supports_tools",
        "supports_parallel_tools": "supports_tools",
        "supports_strict": "supports_json_schema",
    }
    found = {new: True for new, old in implied.items() if admin.get(old)}
    return {**found, "supports_dimensions": True}


def describe(
    preset: Preset | None,
    wire_id: str,
    details: dict[str, Any] | None,
    admin: dict[str, Any],
    kind: str | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """(kind, capability values, their sources) for a model about to be configured."""
    known = preset.known(wire_id) if preset else None
    stated = (details or {}).get("kind")
    kind = kind or (known.kind if known else None) or (stated if stated != "other" else None)
    kind = kind or "chat"
    claims = {
        "admin": admin,
        "discovery": _facts(details),
        "documentation": capabilities.documented(preset, known, kind),
    }
    if preset is None:
        path = Settings.model_fields["catalog_path"].default
        claims["fixture"] = simulated_facts(path, wire_id)
    values, sources = capabilities.resolve(claims)
    for name, value in _legacy_assumptions(preset.id if preset else "mock", admin).items():
        if sources[name]["source"] == "unknown":
            values[name] = value
    return kind, values, sources


def _start_of(day: date | None) -> datetime | None:
    return datetime(day.year, day.month, day.day, tzinfo=UTC) if day else None


def known_prices(
    preset: Preset | None, model_id: str, details: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Price rows from the provider's own list, else from its documentation. May be empty:
    an unknown price stays unknown."""
    found = (details or {}).get("prices") or {}
    if "input" in found and "output" in found:
        cached = found.get("cached_input")
        return [
            {
                "input_micro_per_mtok": usd_to_micro(found["input"]),
                "output_micro_per_mtok": usd_to_micro(found["output"]),
                "cached_input_micro_per_mtok": usd_to_micro(cached) if cached else None,
                "basis": "list",
                "source": "The provider's model list",
            }
        ]
    if preset and preset.models_from == "catalog":
        entry = catalog_model(Settings.model_fields["catalog_path"].default, preset.id, model_id)
        return [price_row(entry)] if entry else []
    known = preset.known(model_id) if preset else None
    now = datetime.now(UTC)
    rows = []
    for price in known.prices if known else ():
        starts, ends = _start_of(price.from_), _start_of(price.until)
        if ends and ends <= now:
            continue
        rows.append(
            {
                "input_micro_per_mtok": usd_to_micro(price.input),
                "output_micro_per_mtok": usd_to_micro(price.output),
                "cached_input_micro_per_mtok": usd_to_micro(price.cached_input)
                if price.cached_input is not None
                else None,
                "basis": price.basis,
                "source": preset.source if preset else "",
                **({"effective_from": starts} if starts and starts > now else {}),
            }
        )
    return rows


def suggestion(preset: Preset, offer_id: str, details: dict[str, Any] | None) -> dict[str, Any]:
    """How a model would be imported, for the setup wizard and the discovery list."""
    kind, values, sources = describe(preset, offer_id, details, {})
    known = preset.known(offer_id)
    prices = known_prices(preset, offer_id, details)
    current = next((p for p in prices if "effective_from" not in p), None)
    stated = (details or {}).get("kind")
    warnings = []
    if stated == "other":
        warnings.append("Neither a chat nor an embedding model, so Relay cannot use it")
    elif stated is None and known is None:
        warnings.append("The provider does not say what this model is for. Check before enabling")
    if current is None:
        warnings.append("No price is known. Relay will not call the model until you set one")
    unknown = [f for f in ("context_window",) if sources[f]["source"] == "unknown"]
    if unknown:
        warnings.append("The context window is unknown, so a small one is assumed")
    return {
        "id": offer_id,
        "name": (known.name if known else None) or (details or {}).get("name") or offer_id,
        "kind": kind,
        "importable": stated != "other",
        "capabilities": values,
        "sources": sources,
        "price": current,
        "lifecycle": (details or {}).get("lifecycle", "active"),
        "note": (details or {}).get("note", ""),
        "documented": known is not None,
        "warnings": warnings,
    }


# --- changes -----------------------------------------------------------------


async def _policies_using(db: AsyncSession, model_ids: Iterable[UUID]) -> dict[UUID, list[str]]:
    rows = await db.execute(
        select(RoutingRule.model_id, RoutingPolicy.alias)
        .join(RoutingPolicy, RoutingPolicy.id == RoutingRule.policy_id)
        .where(RoutingRule.model_id.in_(list(model_ids)))
        .order_by(RoutingPolicy.alias)
    )
    found: dict[UUID, list[str]] = {}
    for model_id, alias in rows:
        found.setdefault(model_id, []).append(alias)
    return found


def current_price(rows: Iterable[ModelPricing], now: datetime) -> ModelPricing | None:
    started = [p for p in rows if p.effective_from <= now]
    return max(started, key=lambda p: (p.effective_from, p.version), default=None)


async def changes(db: AsyncSession, row: Provider) -> dict[str, Any]:
    """How the last discovery differs from what is configured. Nothing here is applied yet."""
    now = datetime.now(UTC)
    found = {
        d.upstream_id: d
        for d in await db.scalars(
            select(DiscoveredModel).where(DiscoveredModel.provider_id == row.id)
        )
    }
    models = list(
        await db.scalars(
            select(Model).where(Model.provider_id == row.id).order_by(Model.upstream_id)
        )
    )
    used = await _policies_using(db, [m.id for m in models])
    prices: dict[UUID, list[ModelPricing]] = {}
    for p in await db.scalars(
        select(ModelPricing).join(Model, Model.id == ModelPricing.model_id)
        .where(Model.provider_id == row.id)
    ):  # fmt: skip
        prices.setdefault(p.model_id, []).append(p)
    aliases = {a: d for d in found.values() for a in d.details.get("aliases") or []}
    configured = {m.provider_model or m.upstream_id for m in models}
    first = min((d.first_seen_at for d in found.values()), default=now)
    new = [
        {"id": d.upstream_id, "name": d.details.get("name"), "kind": d.details.get("kind")}
        for d in sorted(found.values(), key=lambda d: d.upstream_id)
        # Everything is new the first time, which would say nothing.
        if d.first_seen_at == row.discovered_at and d.first_seen_at > first
        and d.upstream_id not in configured
    ]  # fmt: skip
    missing, changed = [], []
    for m in models:
        policies = used.get(m.id, [])
        about = {"id": m.id, "model": m.upstream_id, "enabled": m.enabled, "policies": policies}
        if m.lifecycle in ("unavailable", "deprecated"):
            impact = "Not used by any policy"
            if policies and m.enabled:
                names = ", ".join(policies)
                impact = f"Requests to {names} may fail over to the next model"
            missing.append(
                {**about, "state": m.lifecycle, "note": m.lifecycle_note, "impact": impact}
            )
        wire = m.provider_model or m.upstream_id
        offer = found.get(wire) or aliases.get(wire)
        if offer is None or offer.missing_since:
            continue
        fields = capabilities.proposals(m, _facts(offer.details))
        for f in fields:
            loses = f["current"] is True and f["proposed"] is False
            shrinks = (
                f["field"] in capabilities.NUMBERS
                and f["current"] is not None
                and f["proposed"] < f["current"]
            )
            f["impact"] = (
                "Requests that need this will no longer be sent to the model"
                if (loses or shrinks) and f["applies"]
                else ""
            )
        price = None
        listed = known_prices(None, "", offer.details)
        now_paid = current_price(prices.get(m.id, []), now)
        if listed and (now_paid is None or _differs(now_paid, listed[0])):
            price = {
                "current": price_json(now_paid),
                "proposed": listed[0],
                # A price someone entered is theirs to change.
                "applies": now_paid is None or now_paid.basis == "list",
            }
        if fields or price:
            changed.append({**about, "fields": fields, "price": price})
    return {
        "status": row.discovery_status,
        "error": row.discovery_error,
        "attempted_at": row.discovery_attempted_at,
        "discovered_at": row.discovered_at,
        "new": new,
        "missing": missing,
        "changed": changed,
    }


def _differs(price: ModelPricing, listed: dict[str, Any]) -> bool:
    return any(
        getattr(price, name) != listed[name]
        for name in (
            "input_micro_per_mtok", "output_micro_per_mtok", "cached_input_micro_per_mtok",
        )
    )  # fmt: skip


def price_json(price: ModelPricing | None) -> dict[str, Any] | None:
    if price is None:
        return None
    return {
        "version": price.version,
        "input_micro_per_mtok": price.input_micro_per_mtok,
        "output_micro_per_mtok": price.output_micro_per_mtok,
        "cached_input_micro_per_mtok": price.cached_input_micro_per_mtok,
        "long_context_threshold": price.long_context_threshold,
        "long_input_micro_per_mtok": price.long_input_micro_per_mtok,
        "long_output_micro_per_mtok": price.long_output_micro_per_mtok,
        "source": price.source,
        "basis": price.basis,
        "effective_from": price.effective_from,
        "created_at": price.created_at,
    }


async def apply_changes(
    db: AsyncSession, row: Provider, model_ids: set[UUID]
) -> list[dict[str, Any]]:
    """Accepts proposed changes for some models. Values an administrator set are kept."""
    preview = await changes(db, row)
    applied = []
    for item in preview["changed"]:
        if item["id"] not in model_ids:
            continue
        model = await db.get_one(Model, item["id"])
        fields = {f["field"]: f["proposed"] for f in item["fields"] if f["applies"]}
        for name, value in fields.items():
            setattr(model, name, value)
        capabilities.mark(model, "discovery", fields)
        new_price = item["price"] and item["price"]["applies"]
        if new_price:
            await add_price_row(db, model.id, item["price"]["proposed"])
        if fields or new_price:
            applied.append({"model": model.upstream_id, **fields, "price": bool(new_price)})
    return applied


async def add_price_row(db: AsyncSession, model_id: UUID, price: dict[str, Any]) -> int:
    versions = list(
        await db.scalars(select(ModelPricing.version).where(ModelPricing.model_id == model_id))
    )
    version = max(versions, default=0) + 1
    starts = price.get("effective_from") or datetime.now(UTC)
    db.add(
        ModelPricing(
            id=uuid4(), model_id=model_id, version=version, **{**price, "effective_from": starts}
        )
    )
    await db.flush()
    return version


# --- importing ---------------------------------------------------------------


async def import_model(
    db: AsyncSession,
    row: Provider,
    details: dict[str, Any] | None,
    *,
    upstream_id: str,
    provider_model: str | None,
    display_name: str | None,
    kind: str | None,
    enabled: bool,
    quality_tier: int,
    admin: dict[str, Any],
    price: dict[str, Any] | None,
) -> UUID:
    preset = preset_of(row.kind, row.preset)
    wire = provider_model or upstream_id
    kind, values, sources = describe(preset, wire, details, admin, kind)
    known = preset.known(wire) if preset else None
    name = display_name or (known.name if known else None) or (details or {}).get("name")
    model_id = uuid4()
    model = Model(
        id=model_id,
        team_id=row.team_id,
        provider_id=row.id,
        upstream_id=upstream_id,
        provider_model=provider_model if provider_model != upstream_id else None,
        display_name=(name or upstream_id)[:120],
        kind=kind,
        enabled=enabled,
        disabled_by_admin=False,
        quality_tier=quality_tier,
        capability_sources=sources,
        lifecycle=(details or {}).get("lifecycle", "active"),
        lifecycle_note=(details or {}).get("note", "")[:200],
        **values,
    )
    db.add(model)
    await db.flush()
    rows = [price] if price else known_prices(preset, wire, details)
    if row.is_local and not rows and preset and preset.id == "ollama":
        # What v0.2.0's catalog said about every Ollama model.
        rows = [free_price()]
    for r in rows:
        await add_price_row(db, model_id, r)
    return model_id


def free_price() -> dict[str, Any]:
    return {
        "input_micro_per_mtok": 0, "output_micro_per_mtok": 0, "basis": "free",
        "source": "Runs on your own hardware, whose cost Relay does not track",
    }  # fmt: skip


# --- diagnosis ---------------------------------------------------------------


def due_for_discovery(row: Provider, now: datetime) -> bool:
    if not row.discovery_interval_minutes:
        return False
    last = row.discovery_attempted_at
    return last is None or now - last >= timedelta(minutes=row.discovery_interval_minutes)


def warnings_of(
    row: Provider, models: list[Model], priced: set[UUID], engine: str
) -> list[dict[str, str]]:
    """Configuration that will not work as it stands, each with what to do."""
    spec = provider_spec(row)
    out = []

    def warn(code: str, message: str, fix: str) -> None:
        out.append({"code": code, "message": message, "fix": fix})

    if not spec.configured:
        warn("no_credential", "No API key is stored.", "Add a key under Configuration.")
    if engine == "python" and not spec.python_engine:
        warn(
            "engine", "The Python engine cannot call this provider.",
            "Set RELAY_GATEWAY_ENGINE=rust.",
        )  # fmt: skip
    usable = [m for m in models if m.enabled]
    if not models:
        warn("no_models", "No models are configured.", "Import models from the Models tab.")
    elif not usable:
        warn("no_enabled_models", "No model is enabled.", "Enable a model on the Models tab.")
    if unpriced := [m.upstream_id for m in usable if m.id not in priced]:
        warn(
            "no_price", f"No price is set for {', '.join(unpriced[:3])}"
            + (f" and {len(unpriced) - 3} more" if len(unpriced) > 3 else "") + ".",
            "Set a price or a maximum price. Relay does not call a model whose cost it cannot "
            "bound.",
        )  # fmt: skip
    if gone := [m.upstream_id for m in usable if m.lifecycle == "unavailable"]:
        warn(
            "models_missing", f"The provider no longer lists {', '.join(gone[:3])}.",
            "Refresh the available models, then replace or disable it.",
        )  # fmt: skip
    if old := [m.upstream_id for m in usable if m.lifecycle == "deprecated"]:
        warn(
            "models_deprecated", f"The provider is retiring {', '.join(old[:3])}.",
            "Plan a replacement before it stops working.",
        )  # fmt: skip
    return out


def all_presets(engine: str, outbound: Any) -> list[dict[str, Any]]:
    """The provider catalog for the setup wizard. Contains nothing about any team."""
    out = []
    for p in presets().values():
        blocked = ""
        if engine == "python" and p.id not in PYTHON_ENGINE_PRESETS:
            blocked = "Needs the Rust gateway (RELAY_GATEWAY_ENGINE=rust)"
        elif p.base_url and (refused := outbound.refusal(p.base_url)):
            blocked = refused[1] if p.category == "hosted" else ""
        out.append(
            {
                "id": p.id, "name": p.name, "category": p.category, "protocol": p.protocol,
                "auth": p.auth, "base_url": p.base_url, "endpoints": p.endpoints,
                "tunable": p.tunable, "docs": p.docs,
                "key_url": p.key_url, "setup": p.setup, "limitations": p.limitations,
                "profile": p.profile.model_dump(), "unavailable": blocked,
                "embeddings": any(m.kind == "embedding" for m in p.models),
            }
        )  # fmt: skip
    return out
