"""Loads a team's configuration as an immutable snapshot, cached by version.

Every configuration change bumps teams.config_version in its own transaction, and the
gateway reads that version with each request's authentication query. Changes therefore
apply to the next request on every worker, with no invalidation messages.
"""

from collections import OrderedDict
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import Database
from app.core.errors import not_found
from app.core.money import Price
from app.models import (
    Budget,
    Guardrail,
    Model,
    ModelPricing,
    Provider,
    RateLimitPolicy,
    RoutingPolicy,
    RoutingRule,
    Team,
)
from app.providers.presets import Profile
from app.resilience.breaker import BreakerConfig
from app.routing.types import (
    DEFAULT_WEIGHTS,
    BudgetSpec,
    LimitSpec,
    ModelSpec,
    PolicySpec,
    ProviderSpec,
    RuleSpec,
    TeamConfig,
)

_CACHE_SIZE = 1000


async def bump_config(db: AsyncSession, team_id: UUID) -> None:
    await db.execute(
        update(Team).where(Team.id == team_id).values(config_version=Team.config_version + 1)
    )


def provider_spec(p: Provider) -> ProviderSpec:
    return ProviderSpec(
        id=p.id,
        slug=p.slug,
        name=p.name,
        kind=p.kind,
        base_url=p.base_url,
        credential_ciphertext=p.credential_ciphertext,
        enabled=p.enabled,
        is_local=p.is_local,
        priority=p.priority,
        weight=p.weight,
        timeout_ms=p.timeout_ms,
        max_concurrency=p.max_concurrency,
        rpm=p.rpm,
        tpm=p.tpm,
        breaker=BreakerConfig(p.breaker_threshold, p.breaker_open_ms, p.breaker_probes),
        preset=p.preset,
        auth=p.auth,
        options=p.options,
        connect_timeout_ms=p.connect_timeout_ms,
        max_retries=p.max_retries,
    )


def _automatic_writes(profile: Profile) -> int:
    """This engine never asks a provider to cache, so only automatic writes can cost more."""
    return 100 if profile.cache_on_request else profile.cache_write_percent


def price_of(row: ModelPricing, cache_write_percent: int) -> Price:
    return Price(
        version=row.version,
        input_micro=row.input_micro_per_mtok,
        output_micro=row.output_micro_per_mtok,
        long_context_threshold=row.long_context_threshold,
        long_input_micro=row.long_input_micro_per_mtok,
        long_output_micro=row.long_output_micro_per_mtok,
        cached_micro=row.cached_input_micro_per_mtok,
        cache_write_percent=cache_write_percent,
        is_maximum=row.basis == "maximum",
    )


async def load_team_config(db: AsyncSession, team_id: UUID) -> TeamConfig:
    team = await db.get(Team, team_id)
    if team is None:
        raise not_found("Team")
    providers = {
        p.id: provider_spec(p)
        for p in await db.scalars(select(Provider).where(Provider.team_id == team_id))
    }
    prices = {
        r.model_id: r
        for r in await db.scalars(
            select(ModelPricing)
            .join(Model, Model.id == ModelPricing.model_id)
            .where(Model.team_id == team_id, ModelPricing.effective_from <= func.now())
            # The one that started last wins.
            .order_by(ModelPricing.model_id, ModelPricing.effective_from, ModelPricing.version)
        )
    }
    next_price_at = await db.scalar(
        select(func.min(ModelPricing.effective_from))
        .join(Model, Model.id == ModelPricing.model_id)
        .where(Model.team_id == team_id, ModelPricing.effective_from > func.now())
    )
    models = {
        m.id: ModelSpec(
            id=m.id,
            provider=providers[m.provider_id],
            upstream_id=m.upstream_id,
            display_name=m.display_name,
            context_window=m.context_window,
            max_output_tokens=m.max_output_tokens,
            supports_streaming=m.supports_streaming,
            supports_temperature=m.supports_temperature,
            supports_stop=m.supports_stop,
            kind=m.kind,
            supports_tools=m.supports_tools,
            supports_tool_choice=m.supports_tool_choice,
            supports_json_mode=m.supports_json_mode,
            supports_json_schema=m.supports_json_schema,
            supports_streaming_tools=m.supports_streaming_tools,
            supports_parallel_tools=m.supports_parallel_tools,
            supports_strict=m.supports_strict,
            supports_dimensions=m.supports_dimensions,
            embedding_dimensions=m.embedding_dimensions,
            provider_model=m.provider_model,
            capability_sources=m.capability_sources,
            quality_tier=m.quality_tier,
            enabled=m.enabled,
            price=price_of(
                prices[m.id],
                _automatic_writes(providers[m.provider_id].profile) if m.kind == "chat" else 100,
            )
            if m.id in prices
            else None,
        )
        for m in await db.scalars(select(Model).where(Model.team_id == team_id))
    }
    rules: dict[UUID, list[RuleSpec]] = {}
    for r in await db.scalars(
        select(RoutingRule)
        .join(RoutingPolicy, RoutingPolicy.id == RoutingRule.policy_id)
        .where(RoutingPolicy.team_id == team_id)
        .order_by(RoutingRule.position)
    ):
        rules.setdefault(r.policy_id, []).append(
            RuleSpec(models[r.model_id], r.position, r.weight, r.conditions)
        )
    policies = {
        p.alias: PolicySpec(
            alias=p.alias,
            strategy=p.strategy,
            rules=tuple(rules.get(p.id, ())),
            weights={**DEFAULT_WEIGHTS, **p.weights},
            max_retries=p.max_retries,
            max_fallbacks=p.max_fallbacks,
            deadline_ms=p.deadline_ms,
            attempt_timeout_ms=p.attempt_timeout_ms,
            fallback_on_timeout=p.fallback_on_timeout,
            local_only=p.local_only,
        )
        for p in await db.scalars(
            select(RoutingPolicy).where(
                RoutingPolicy.team_id == team_id, RoutingPolicy.enabled.is_(True)
            )
        )
    }
    limits = tuple(
        LimitSpec(r.api_key_id, r.rpm, r.tpm, r.rpm_burst, r.tpm_burst)
        for r in await db.scalars(select(RateLimitPolicy).where(RateLimitPolicy.team_id == team_id))
    )
    budgets = tuple(
        BudgetSpec(
            b.id,
            b.api_key_id,
            b.name,
            b.period,
            b.limit_micro,
            b.hard_limit,
            b.project,
            b.per_end_user,
        )
        for b in await db.scalars(
            select(Budget).where(Budget.team_id == team_id, Budget.enabled.is_(True))
        )
    )
    return TeamConfig(
        team_id=team.id,
        slug=team.slug,
        kind=team.kind,
        version=team.config_version,
        cache_enabled=team.cache_enabled,
        cache_ttl_seconds=team.cache_ttl_seconds,
        log_content=team.log_content,
        local_only=team.local_only,
        models=tuple(models.values()),
        policies=policies,
        limits=limits,
        budgets=budgets,
        next_price_at=next_price_at,
        guarded=bool(
            await db.scalar(
                select(Guardrail.id)
                .where(Guardrail.team_id == team_id, Guardrail.mode == "enforce")
                .limit(1)
            )
        ),
    )


def _current(config: TeamConfig) -> bool:
    return config.next_price_at is None or datetime.now(UTC) < config.next_price_at


class ConfigStore:
    def __init__(self, database: Database) -> None:
        self.database = database
        self._cache: OrderedDict[UUID, TeamConfig] = OrderedDict()

    async def get(self, team_id: UUID, version: int | None = None) -> TeamConfig:
        cached = self._cache.get(team_id)
        if cached and not _current(cached):
            cached = None
        if cached and version is not None and cached.version >= version:
            self._cache.move_to_end(team_id)
            return cached
        # Repeatable read: one consistent view across the snapshot's queries.
        async with self.database.sessions() as db:
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            if cached:
                current = await db.scalar(select(Team.config_version).where(Team.id == team_id))
                if current == cached.version:
                    return cached
            config = await load_team_config(db, team_id)
        self._cache[team_id] = config
        self._cache.move_to_end(team_id)
        while len(self._cache) > _CACHE_SIZE:
            self._cache.popitem(last=False)
        return config
