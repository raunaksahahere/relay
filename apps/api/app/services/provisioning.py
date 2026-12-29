"""Creates teams with a working default configuration from the catalog."""

import json
import re
import secrets
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.money import usd_to_micro
from app.models import (
    AlertRule,
    Model,
    ModelPricing,
    Provider,
    RateLimitPolicy,
    RoutingPolicy,
    RoutingRule,
    Team,
    TeamMember,
)
from app.providers.presets import KnownModel, presets
from app.security.outbound import default_base_url
from app.security.permissions import Role
from app.services import capabilities

DEFAULT_ALERTS: list[dict[str, Any]] = [
    {"kind": "budget_warning", "severity": "warning", "cooldown_minutes": 60},
    {"kind": "budget_exhausted", "severity": "critical", "cooldown_minutes": 60},
    {"kind": "high_error_rate", "severity": "critical", "threshold": 10},
    {"kind": "provider_unavailable", "severity": "critical"},
    {"kind": "circuit_open", "severity": "warning"},
    {"kind": "high_latency", "severity": "warning", "threshold": 10_000},
    {"kind": "high_fallback_rate", "severity": "warning", "threshold": 25},
]


@lru_cache
def load_catalog(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text())
    return data


# What a catalog entry states. The other capabilities keep their defaults, unverified.
_CATALOG_FIELDS = (
    "context_window", "max_output_tokens", "supports_streaming", "supports_temperature",
    "supports_stop", "supports_tools", "supports_tool_choice", "supports_json_mode",
    "supports_json_schema",
)  # fmt: skip


def _newer(entry: dict[str, Any]) -> dict[str, Any]:
    """Images, the Responses API and reasoning, where the entry says something about them."""
    names = ("vision", "responses", "responses_tools", "reasoning_efforts", "image_rule")
    known = KnownModel(id="", name="", **{n: entry[n] for n in names if n in entry})
    return known.capabilities()


def slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "team"
    return f"{base}-{secrets.token_hex(3)}"


def _price(value: str | None) -> int | None:
    return None if value is None else usd_to_micro(Decimal(value))


def price_row(entry: dict[str, Any]) -> dict[str, Any]:
    free = not Decimal(entry["input"]) and not Decimal(entry["output"])
    return {
        "input_micro_per_mtok": _price(entry["input"]),
        "output_micro_per_mtok": _price(entry["output"]),
        "long_context_threshold": entry.get("long_threshold"),
        "long_input_micro_per_mtok": _price(entry.get("long_input")),
        "cached_input_micro_per_mtok": _price(entry.get("cached_input")),
        "long_output_micro_per_mtok": _price(entry.get("long_output")),
        "source": entry.get("source", ""),
        "basis": "free" if free else "list",
    }


def catalog_model(path: Path, provider: str, model_id: str) -> dict[str, Any] | None:
    found = next((p for p in load_catalog(path)["providers"] if p["slug"] == provider), None)
    models = found["models"] if found else []
    return next((m for m in models if m["id"] == model_id), None)


def simulated_facts(path: Path, model_id: str) -> dict[str, Any]:
    """What the simulation of a model does, for models set up before it could."""
    listed = (m for p in load_catalog(path)["simulated_providers"] for m in p["models"])
    found = next((m for m in listed if m["id"] == model_id), None)
    return _newer(found) if found else {}


async def add_provider(
    db: AsyncSession, team_id: UUID, entry: dict[str, Any], settings: Settings
) -> dict[str, UUID]:
    """Adds one catalog provider and returns {model id: row id}."""
    provider_id = uuid4()
    await db.execute(
        insert(Provider).values(
            id=provider_id,
            team_id=team_id,
            slug=entry["slug"],
            name=entry["name"],
            kind=entry["kind"],
            base_url=default_base_url(entry["kind"], settings),
            enabled=entry["enabled"],
            is_local=entry.get("local", False),
            priority=entry["priority"],
            weight=entry.get("weight", 1),
        )
    )
    source = "documentation" if entry["kind"] in presets() else "fixture"
    ids: dict[str, UUID] = {}
    for m in entry["models"]:
        ids[m["id"]] = await add_model(
            db,
            team_id,
            provider_id,
            upstream_id=m["id"],
            display_name=m["name"],
            context_window=m["context_window"],
            max_output_tokens=m["max_output_tokens"],
            supports_temperature=m.get("temperature", True),
            supports_stop=m.get("stop", True),
            kind=m.get("kind", "chat"),
            supports_tools=m.get("tools", False),
            supports_tool_choice=m.get("tool_choice", False),
            supports_json_mode=m.get("json_mode", False),
            supports_json_schema=m.get("json_schema", False),
            **(newer := _newer(m)),
            capability_sources=capabilities.stated_by(source, (*_CATALOG_FIELDS, *newer)),
            quality_tier=m["quality"],
            price=price_row(m),
        )
    return ids


async def add_model(
    db: AsyncSession, team_id: UUID, provider_id: UUID, *, price: dict[str, Any], **fields: Any
) -> UUID:
    model_id = uuid4()
    await db.execute(
        insert(Model).values(id=model_id, team_id=team_id, provider_id=provider_id, **fields)
    )
    await db.execute(insert(ModelPricing).values(id=uuid4(), model_id=model_id, version=1, **price))
    return model_id


async def add_policy(
    db: AsyncSession, team_id: UUID, alias: str, strategy: str, model_ids: list[UUID], **fields: Any
) -> UUID:
    policy_id = uuid4()
    await db.execute(
        insert(RoutingPolicy).values(
            id=policy_id, team_id=team_id, alias=alias, strategy=strategy, **fields
        )
    )
    if model_ids:
        await db.execute(
            insert(RoutingRule),
            [
                {"id": uuid4(), "policy_id": policy_id, "model_id": m, "position": i, "weight": 1}
                for i, m in enumerate(model_ids)
            ],
        )
    return policy_id


async def _default_policies(
    db: AsyncSession, team_id: UUID, entries: list[dict[str, Any]], ids: dict[str, UUID]
) -> None:
    # Embedding models get no alias: their vectors cannot be mixed, so callers name one.
    ranked = [(e, m) for e in entries for m in e["models"] if m.get("kind", "chat") == "chat"]

    def pick(keep: Any) -> list[UUID]:
        return [ids[m["id"]] for e, m in ranked if keep(e, m)]

    small = pick(lambda e, m: m["quality"] <= 3)
    best = sorted(ranked, key=lambda p: -p[1]["quality"])
    policies: list[tuple[str, str, list[UUID], dict[str, Any]]] = [
        ("relay/auto", "balanced", small, {"description": "Weighted mix of cost, speed, health"}),
        ("relay/fast", "lowest_latency", small, {"description": "Lowest recent latency"}),
        (
            "relay/cheap",
            "lowest_cost",
            pick(lambda e, m: True),
            {"description": "Lowest estimated cost"},
        ),
        (
            "relay/quality",
            "priority",
            [ids[m["id"]] for _, m in best if m["quality"] >= 4],
            {"description": "Strongest models, in order"},
        ),
        (
            "relay/local",
            "priority",
            pick(lambda e, m: e.get("local")),
            {"description": "Local providers only", "local_only": True},
        ),
    ]
    for alias, strategy, models, extra in policies:
        await add_policy(db, team_id, alias, strategy, models, **extra)


async def create_team(
    db: AsyncSession,
    settings: Settings,
    name: str,
    owner_id: UUID,
    *,
    is_demo: bool = False,
    slug: str | None = None,
    team_id: UUID | None = None,
) -> UUID:
    team_id = team_id or uuid4()
    await db.execute(
        insert(Team).values(id=team_id, name=name, slug=slug or slugify(name), is_demo=is_demo)
    )
    await db.execute(insert(TeamMember).values(team_id=team_id, user_id=owner_id, role=Role.OWNER))
    catalog = load_catalog(settings.catalog_path)
    entries = list(catalog["providers"])
    if settings.mock_providers_enabled:
        entries += catalog["simulated_providers"]
    ids: dict[str, UUID] = {}
    for entry in entries:
        ids |= await add_provider(db, team_id, entry, settings)
    await _default_policies(db, team_id, entries, ids)
    await db.execute(
        insert(RateLimitPolicy).values(id=uuid4(), team_id=team_id, rpm=600, tpm=1_000_000)
    )
    await db.execute(
        insert(AlertRule),
        [{"id": uuid4(), "team_id": team_id, "threshold": 0, **a} for a in DEFAULT_ALERTS],
    )
    return team_id
