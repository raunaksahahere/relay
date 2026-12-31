"""PostgreSQL schema. Money is BIGINT microdollars; timestamps are UTC timestamptz."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    Float,
    ForeignKey,
    Index,
    MetaData,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

UTCDateTime = DateTime(timezone=True)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        uuid.UUID: UUID(as_uuid=True),
        datetime: UTCDateTime,
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
    }


def pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def created() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


def fk(target: str, *, ondelete: str = "CASCADE", **kw: Any) -> Any:
    return mapped_column(ForeignKey(target, ondelete=ondelete), **kw)


def one_of(column: str, *values: str) -> CheckConstraint:
    listed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({listed})", name=f"{column}_valid")


# --- identity and tenancy ---------------------------------------------------


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lower"),)
    id: Mapped[uuid.UUID] = pk()
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    password_hash: Mapped[str] = mapped_column(Text)
    is_demo: Mapped[bool] = mapped_column(server_default=text("false"))
    preferences: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = created()


class Session(Base):
    __tablename__ = "sessions"
    id: Mapped[uuid.UUID] = pk()
    user_id: Mapped[uuid.UUID] = fk("users.id", index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_agent: Mapped[str] = mapped_column(String(300), server_default="")
    ip: Mapped[str] = mapped_column(String(64), server_default="")
    created_at: Mapped[datetime] = created()
    last_seen_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime]


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (
        one_of("kind", "standard", "lab"),
        CheckConstraint("(kind = 'lab') = (parent_team_id IS NOT NULL)", name="lab_has_parent"),
        CheckConstraint("log_retention_days BETWEEN 1 AND 365", name="retention_range"),
        CheckConstraint("cache_ttl_seconds BETWEEN 1 AND 604800", name="cache_ttl_range"),
        # One lab sandbox per real team.
        Index("uq_teams_lab_parent", "parent_team_id", unique=True),
    )
    id: Mapped[uuid.UUID] = pk()
    name: Mapped[str] = mapped_column(String(80))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    kind: Mapped[str] = mapped_column(String(16), server_default="standard")
    parent_team_id: Mapped[uuid.UUID | None] = fk("teams.id")
    is_demo: Mapped[bool] = mapped_column(server_default=text("false"))
    # Bumped in the same transaction as any routing-relevant change; keys config snapshots.
    config_version: Mapped[int] = mapped_column(server_default="1")
    cache_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    cache_ttl_seconds: Mapped[int] = mapped_column(server_default="300")
    log_content: Mapped[bool] = mapped_column(server_default=text("false"))
    log_retention_days: Mapped[int] = mapped_column(server_default="30")
    local_only: Mapped[bool] = mapped_column(server_default=text("false"))
    mcp_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = created()


class TeamMember(Base):
    __tablename__ = "team_members"
    __table_args__ = (one_of("role", "OWNER", "ADMIN", "DEVELOPER", "VIEWER"),)
    team_id: Mapped[uuid.UUID] = fk("teams.id", primary_key=True)
    user_id: Mapped[uuid.UUID] = fk("users.id", primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = created()


class Invitation(Base):
    __tablename__ = "invitations"
    __table_args__ = (one_of("role", "OWNER", "ADMIN", "DEVELOPER", "VIEWER"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    name: Mapped[str] = mapped_column(String(80))
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    last_four: Mapped[str] = mapped_column(String(4))
    secret_hash: Mapped[str] = mapped_column(String(64))
    scopes: Mapped[list[Any]] = mapped_column(server_default=text('\'["chat", "models"]\'::jsonb'))
    # Empty means every model the team can use; otherwise aliases or provider/model names.
    allowed_models: Mapped[list[Any]] = mapped_column(server_default=text("'[]'::jsonb"))
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    rotated_from_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL")
    # A key made by another key, for a short time. It ends when its parent does.
    parent_id: Mapped[uuid.UUID | None] = fk("api_keys.id", index=True)
    # The key whose budgets and limits count for this one too: its parent, or what replaced it.
    quota_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL", index=True)
    # Whatever this key is used for belongs to these. The end user is a digest, never the name.
    project: Mapped[str | None] = mapped_column(String(60))
    end_user: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = created()
    last_used_at: Mapped[datetime | None]
    expires_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


# --- providers and routing --------------------------------------------------


class Provider(Base):
    """One deployment: a team's own connection to a provider. `kind` is its wire protocol."""

    __tablename__ = "providers"
    __table_args__ = (
        UniqueConstraint("team_id", "slug"),
        one_of("kind", "openai", "anthropic", "gemini", "ollama", "mock"),
        one_of("auth", "bearer", "api-key", "x-api-key", "x-goog-api-key", "none"),
        one_of("discovery_status", "never", "ok", "failed"),
        CheckConstraint("connect_timeout_ms BETWEEN 100 AND 30000", name="connect_timeout_range"),
        CheckConstraint("max_retries BETWEEN 0 AND 5", name="provider_retries_range"),
        CheckConstraint("timeout_ms BETWEEN 100 AND 300000", name="timeout_range"),
        CheckConstraint("max_concurrency BETWEEN 1 AND 10000", name="concurrency_range"),
        CheckConstraint("rpm > 0", name="rpm_positive"),
        CheckConstraint("tpm > 0", name="tpm_positive"),
        CheckConstraint("weight BETWEEN 0 AND 1000", name="weight_range"),
        CheckConstraint(
            "breaker_threshold > 0 AND breaker_open_ms > 0 AND breaker_probes > 0",
            name="breaker_positive",
        ),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    slug: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16))
    # NULL means the preset named like the protocol, and that preset's first way to sign in.
    preset: Mapped[str | None] = mapped_column(String(32))
    auth: Mapped[str | None] = mapped_column(String(16))
    # Compatibility settings that differ from the preset's.
    options: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    base_url: Mapped[str | None] = mapped_column(String(300))
    credential_ciphertext: Mapped[str | None] = mapped_column(Text)
    credential_hint: Mapped[str | None] = mapped_column(String(12))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    is_local: Mapped[bool] = mapped_column(server_default=text("false"))
    priority: Mapped[int] = mapped_column(server_default="100")
    weight: Mapped[int] = mapped_column(server_default="1")
    timeout_ms: Mapped[int] = mapped_column(server_default="30000")
    connect_timeout_ms: Mapped[int] = mapped_column(server_default="5000")
    max_retries: Mapped[int | None]  # lowers the policy's retries, never raises them
    max_concurrency: Mapped[int] = mapped_column(server_default="64")
    # What the vendor lets this account do in a minute; empty means unknown or unlimited.
    rpm: Mapped[int | None]
    tpm: Mapped[int | None]
    breaker_threshold: Mapped[int] = mapped_column(server_default="5")
    breaker_open_ms: Mapped[int] = mapped_column(server_default="30000")
    breaker_probes: Mapped[int] = mapped_column(server_default="2")
    health_interval_seconds: Mapped[int | None]
    discovery_interval_minutes: Mapped[int | None]  # NULL: only when someone asks
    discovery_status: Mapped[str] = mapped_column(String(16), server_default="never")
    discovery_error: Mapped[str] = mapped_column(String(300), server_default="")
    discovery_attempted_at: Mapped[datetime | None]
    discovered_at: Mapped[datetime | None]  # last success
    created_at: Mapped[datetime] = created()


class Model(Base):
    __tablename__ = "models"
    __table_args__ = (
        UniqueConstraint("provider_id", "upstream_id"),
        CheckConstraint("context_window > 0 AND max_output_tokens > 0", name="limits_positive"),
        CheckConstraint("quality_tier BETWEEN 1 AND 5", name="quality_range"),
        CheckConstraint("kind IN ('chat', 'embedding')", name="kind_known"),
        one_of("lifecycle", "active", "deprecated", "unavailable"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    provider_id: Mapped[uuid.UUID] = fk("providers.id")
    upstream_id: Mapped[str] = mapped_column(String(120))
    display_name: Mapped[str] = mapped_column(String(120))
    context_window: Mapped[int]
    max_output_tokens: Mapped[int]
    supports_streaming: Mapped[bool] = mapped_column(server_default=text("true"))
    supports_temperature: Mapped[bool] = mapped_column(server_default=text("true"))
    supports_stop: Mapped[bool] = mapped_column(server_default=text("true"))
    kind: Mapped[str] = mapped_column(String(16), server_default="chat")
    supports_tools: Mapped[bool] = mapped_column(server_default=text("false"))
    supports_tool_choice: Mapped[bool] = mapped_column(server_default=text("false"))
    supports_json_mode: Mapped[bool] = mapped_column(server_default=text("false"))
    supports_json_schema: Mapped[bool] = mapped_column(server_default=text("false"))
    # These refine the ones above, so they default to what v0.2.0 assumed.
    supports_streaming_tools: Mapped[bool] = mapped_column(server_default=text("true"))
    supports_parallel_tools: Mapped[bool] = mapped_column(server_default=text("true"))
    supports_strict: Mapped[bool] = mapped_column(server_default=text("true"))
    supports_dimensions: Mapped[bool] = mapped_column(server_default=text("true"))
    embedding_dimensions: Mapped[int | None]
    # Image inputs, and the deployment's Responses API. Off until somebody knows better.
    supports_vision: Mapped[bool] = mapped_column(server_default=text("false"))
    supports_responses: Mapped[bool] = mapped_column(server_default=text("false"))
    supports_responses_tools: Mapped[bool] = mapped_column(server_default=text("false"))
    reasoning_efforts: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    # The most an image can cost, see ImageRule in providers/presets.py
    image_rule: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # The ID to send, when it differs from upstream_id.
    provider_model: Mapped[str | None] = mapped_column(String(200))
    # {field: {"source": ..., "at": ...}}, see services/capabilities.py
    capability_sources: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    lifecycle: Mapped[str] = mapped_column(String(16), server_default="active")
    lifecycle_note: Mapped[str] = mapped_column(String(200), server_default="")
    quality_tier: Mapped[int] = mapped_column(server_default="3")
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    disabled_by_admin: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = created()


class DiscoveredModel(Base):
    """What a provider last said it offers. Routing never reads this table."""

    __tablename__ = "discovered_models"
    __table_args__ = (UniqueConstraint("provider_id", "upstream_id"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    provider_id: Mapped[uuid.UUID] = fk("providers.id")
    upstream_id: Mapped[str] = mapped_column(String(200))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    first_seen_at: Mapped[datetime] = created()
    last_seen_at: Mapped[datetime] = created()
    missing_since: Mapped[datetime | None]


class ModelPricing(Base):
    """Append-only: a price change adds a version, so old ledger rows stay explainable."""

    __tablename__ = "model_pricing"
    __table_args__ = (
        UniqueConstraint("model_id", "version"),
        CheckConstraint(
            "input_micro_per_mtok >= 0 AND output_micro_per_mtok >= 0", name="non_negative"
        ),
        CheckConstraint("cached_input_micro_per_mtok >= 0", name="cached_non_negative"),
        one_of("basis", "list", "custom", "maximum", "free"),
    )
    id: Mapped[uuid.UUID] = pk()
    model_id: Mapped[uuid.UUID] = fk("models.id")
    version: Mapped[int]
    input_micro_per_mtok: Mapped[int] = mapped_column(BigInteger)
    output_micro_per_mtok: Mapped[int] = mapped_column(BigInteger)
    cached_input_micro_per_mtok: Mapped[int | None] = mapped_column(BigInteger)
    long_context_threshold: Mapped[int | None]
    long_input_micro_per_mtok: Mapped[int | None] = mapped_column(BigInteger)
    long_output_micro_per_mtok: Mapped[int | None] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(300), server_default="")
    # maximum: an upper bound, so charges from it are estimates. free: configured as costless.
    basis: Mapped[str] = mapped_column(String(12), server_default="list")
    # The current price is the one that started last.
    effective_from: Mapped[datetime] = created()
    created_at: Mapped[datetime] = created()


STRATEGIES = ("priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin")


class RoutingPolicy(Base):
    """One model alias (relay/auto, relay/fast, ...) and how to resolve it."""

    __tablename__ = "routing_policies"
    __table_args__ = (
        UniqueConstraint("team_id", "alias"),
        one_of("strategy", *STRATEGIES),
        CheckConstraint("max_retries BETWEEN 0 AND 5", name="retries_range"),
        CheckConstraint("max_fallbacks BETWEEN 0 AND 10", name="fallbacks_range"),
        CheckConstraint("deadline_ms BETWEEN 100 AND 300000", name="deadline_range"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    alias: Mapped[str] = mapped_column(String(80))
    description: Mapped[str] = mapped_column(String(200), server_default="")
    strategy: Mapped[str] = mapped_column(String(32))
    weights: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    max_retries: Mapped[int] = mapped_column(server_default="1")
    max_fallbacks: Mapped[int] = mapped_column(server_default="2")
    deadline_ms: Mapped[int] = mapped_column(server_default="60000")
    attempt_timeout_ms: Mapped[int] = mapped_column(server_default="30000")
    fallback_on_timeout: Mapped[bool] = mapped_column(server_default=text("true"))
    local_only: Mapped[bool] = mapped_column(server_default=text("false"))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class RoutingRule(Base):
    __tablename__ = "routing_rules"
    __table_args__ = (
        UniqueConstraint("policy_id", "model_id"),
        CheckConstraint("weight BETWEEN 0 AND 1000", name="weight_range"),
    )
    id: Mapped[uuid.UUID] = pk()
    policy_id: Mapped[uuid.UUID] = fk("routing_policies.id")
    model_id: Mapped[uuid.UUID] = fk("models.id", index=True)
    position: Mapped[int]
    weight: Mapped[int] = mapped_column(server_default="1")
    # When the rule applies (`Conditions` in api/dashboard/routing.py and snapshot.rs).
    conditions: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class Guardrail(Base):
    """`guardrails.rs` reads the settings; `api/dashboard/guardrails.py` checks them."""

    __tablename__ = "guardrails"
    __table_args__ = (
        UniqueConstraint("team_id", "name"),
        one_of("kind", "patterns", "words", "tools", "content"),
        one_of("stage", "input", "output", "both"),
        one_of("action", "flag", "redact", "block"),
        one_of("mode", "off", "preview", "enforce"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    name: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(16))
    stage: Mapped[str] = mapped_column(String(8))
    action: Mapped[str] = mapped_column(String(8))
    mode: Mapped[str] = mapped_column(String(8), server_default="preview")
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = created()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class PolicyRevision(Base):
    """What a team's policy file said after it was applied."""

    __tablename__ = "policy_revisions"
    __table_args__ = (UniqueConstraint("team_id", "number"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    number: Mapped[int]
    document: Mapped[dict[str, Any]]
    note: Mapped[str] = mapped_column(String(300), server_default="")
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()


# --- tools ------------------------------------------------------------------


class ToolGrant(Base):
    """A tool of an approved server that the team's keys may call, as it was when granted."""

    __tablename__ = "tool_grants"
    __table_args__ = (
        UniqueConstraint("team_id", "server", "tool"),
        CheckConstraint("calls_per_day > 0", name="calls_positive"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    server: Mapped[str] = mapped_column(String(40))
    tool: Mapped[str] = mapped_column(String(128))
    definition: Mapped[dict[str, Any]]
    calls_per_day: Mapped[int]
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()


class ToolCall(Base):
    """That a tool was called, never with what or what came back."""

    __tablename__ = "tool_calls"
    __table_args__ = (
        one_of("status", "running", "success", "error"),
        Index("ix_tool_calls_team_created", "team_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    server: Mapped[str] = mapped_column(String(40))
    tool: Mapped[str] = mapped_column(String(128))
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL", index=True)
    status: Mapped[str] = mapped_column(String(8), server_default="running")
    error_code: Mapped[str | None] = mapped_column(String(64))
    latency_ms: Mapped[float | None] = mapped_column(Float)
    bytes_in: Mapped[int] = mapped_column(server_default="0")
    bytes_out: Mapped[int] = mapped_column(server_default="0")
    pages: Mapped[int | None]
    created_at: Mapped[datetime] = created()


# --- quotas and accounting --------------------------------------------------


class RateLimitPolicy(Base):
    """NULL api_key_id is the team-wide limit. NULL rpm/tpm means unlimited."""

    __tablename__ = "rate_limit_policies"
    __table_args__ = (
        UniqueConstraint("team_id", "api_key_id", postgresql_nulls_not_distinct=True),
        CheckConstraint("rpm IS NULL OR rpm > 0", name="rpm_positive"),
        CheckConstraint("tpm IS NULL OR tpm > 0", name="tpm_positive"),
        CheckConstraint("rpm_burst IS NULL OR rpm_burst > 0", name="rpm_burst_positive"),
        CheckConstraint("tpm_burst IS NULL OR tpm_burst > 0", name="tpm_burst_positive"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", index=True)
    rpm: Mapped[int | None]
    tpm: Mapped[int | None]
    rpm_burst: Mapped[int | None]
    tpm_burst: Mapped[int | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        UniqueConstraint(
            "team_id",
            "api_key_id",
            "project",
            "per_end_user",
            "period",
            name="uq_budgets_scope",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("api_key_id IS NULL OR project IS NULL", name="one_scope"),
        one_of("period", "daily", "monthly"),
        CheckConstraint("limit_micro > 0", name="limit_positive"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", index=True)
    project: Mapped[str | None] = mapped_column(String(60))
    # The limit holds for each end user on their own.
    per_end_user: Mapped[bool] = mapped_column(server_default=text("false"))
    name: Mapped[str] = mapped_column(String(80))
    period: Mapped[str] = mapped_column(String(16))
    limit_micro: Mapped[int] = mapped_column(BigInteger)
    warn_percents: Mapped[list[Any]] = mapped_column(server_default=text("'[80]'::jsonb"))
    hard_limit: Mapped[bool] = mapped_column(server_default=text("true"))
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    created_at: Mapped[datetime] = created()


class BudgetPeriod(Base):
    """Running totals for one budget window. Reservations lock this row, not the ledger."""

    __tablename__ = "budget_periods"
    __table_args__ = (
        UniqueConstraint("budget_id", "period_start", "subject", name="uq_budget_periods_window"),
        CheckConstraint("spent_micro >= 0 AND reserved_micro >= 0", name="non_negative"),
    )
    id: Mapped[uuid.UUID] = pk()
    budget_id: Mapped[uuid.UUID] = fk("budgets.id")
    # The end user's digest in a budget per end user, else empty.
    subject: Mapped[str] = mapped_column(String(40), server_default="")
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    spent_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    reserved_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")


REQUEST_STATUSES = (
    "in_progress", "success", "error", "cancelled", "interrupted",
    "rate_limited", "budget_rejected", "rejected",
)  # fmt: skip


class GatewayRequest(Base):
    __tablename__ = "gateway_requests"
    __table_args__ = (
        one_of("status", *REQUEST_STATUSES),
        one_of("source", "api", "playground", "lab", "seed"),
        one_of("cache_status", "off", "hit", "miss", "bypass"),
        one_of("cost_status", "none", "metered", "estimated", "unknown"),
        Index(
            "ix_gateway_requests_team_created", "team_id", text("created_at DESC"), text("id DESC")
        ),
        Index("ix_gateway_requests_key_created", "api_key_id", text("created_at DESC")),
        Index(
            "ix_gateway_requests_in_progress",
            "created_at",
            postgresql_where=text("status = 'in_progress'"),
        ),
        *(
            Index(
                f"ix_gateway_requests_team_{name}",
                "team_id",
                name,
                text("created_at DESC"),
                postgresql_where=text(f"{name} IS NOT NULL"),
            )
            for name in ("session_id", "project", "end_user")
        ),
        Index(
            "ix_gateway_requests_team_prompt_id",
            "team_id",
            "prompt_id",
            text("created_at DESC"),
            postgresql_where=text("prompt_id IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL")
    # Given by the caller to group requests. The end user is a keyed digest, see labels.rs.
    session_id: Mapped[str | None] = mapped_column(String(80))
    project: Mapped[str | None] = mapped_column(String(60))
    end_user: Mapped[str | None] = mapped_column(String(40))
    # Which version of a template it was, and the split that chose it. The log outlives both.
    prompt_id: Mapped[uuid.UUID | None]
    prompt_version: Mapped[int | None]
    prompt_label: Mapped[str | None] = mapped_column(String(40))
    prompt_split: Mapped[uuid.UUID | None]
    user_id: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    source: Mapped[str] = mapped_column(String(16))
    simulated: Mapped[bool] = mapped_column(server_default=text("false"))
    requested_model: Mapped[str] = mapped_column(String(160))
    strategy: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str | None] = mapped_column(String(40))
    model: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(20))
    http_status: Mapped[int | None]
    error_code: Mapped[str | None] = mapped_column(String(60))
    error_message: Mapped[str | None] = mapped_column(String(500))
    stream: Mapped[bool] = mapped_column(server_default=text("false"))
    input_tokens: Mapped[int] = mapped_column(server_default="0")
    output_tokens: Mapped[int] = mapped_column(server_default="0")
    cost_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    cost_status: Mapped[str] = mapped_column(String(12), server_default="none")
    saved_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    latency_ms: Mapped[float | None] = mapped_column(Float)
    ttft_ms: Mapped[float | None] = mapped_column(Float)
    overhead_ms: Mapped[float | None] = mapped_column(Float)
    attempt_count: Mapped[int] = mapped_column(server_default="0")
    fallback_count: Mapped[int] = mapped_column(server_default="0")
    cache_status: Mapped[str] = mapped_column(String(8), server_default="off")
    finish_reason: Mapped[str | None] = mapped_column(String(32))
    routing: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    timeline: Mapped[list[Any]] = mapped_column(server_default=text("'[]'::jsonb"))
    params: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # What guardrails found: rule, stage, outcome and counts, never the text.
    guardrails: Mapped[list[Any] | None]
    # Only populated when the team explicitly turns content logging on.
    content: Mapped[dict[str, Any] | None]
    trace_id: Mapped[str | None] = mapped_column(String(32))
    # Null unless the request asked for the semantic cache. The lookup's charge is attempt 0.
    semantic_status: Mapped[str | None] = mapped_column(String(12))
    semantic_reason: Mapped[str | None] = mapped_column(String(40))
    semantic_cache_id: Mapped[uuid.UUID | None]
    semantic_similarity: Mapped[float | None] = mapped_column(Double)
    # What generating the stored answer had cost. In observe mode it was not saved.
    semantic_saved_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    semantic_agreed: Mapped[bool | None]
    created_at: Mapped[datetime] = created()
    completed_at: Mapped[datetime | None]


class ProviderAttempt(Base):
    __tablename__ = "provider_attempts"
    __table_args__ = (
        UniqueConstraint("request_id", "attempt_no"),
        Index("ix_provider_attempts_provider_created", "provider_id", text("created_at DESC")),
        Index("ix_provider_attempts_team_created", "team_id", text("created_at DESC")),
    )
    id: Mapped[uuid.UUID] = pk()
    request_id: Mapped[uuid.UUID] = fk("gateway_requests.id")
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    provider_id: Mapped[uuid.UUID | None] = fk("providers.id", ondelete="SET NULL")
    attempt_no: Mapped[int]
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    error_class: Mapped[str | None] = mapped_column(String(32))
    error_message: Mapped[str | None] = mapped_column(String(500))
    http_status: Mapped[int | None]
    is_fallback: Mapped[bool] = mapped_column(server_default=text("false"))
    is_probe: Mapped[bool] = mapped_column(server_default=text("false"))
    started_ms: Mapped[float] = mapped_column(Float)
    latency_ms: Mapped[float] = mapped_column(Float)
    ttft_ms: Mapped[float | None] = mapped_column(Float)
    backoff_ms: Mapped[float] = mapped_column(Float, server_default="0")
    input_tokens: Mapped[int] = mapped_column(server_default="0")
    output_tokens: Mapped[int] = mapped_column(server_default="0")
    cached_input_tokens: Mapped[int] = mapped_column(server_default="0")
    upstream_provider: Mapped[str | None] = mapped_column(String(80))
    cost_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    cost_status: Mapped[str] = mapped_column(String(12), server_default="none")
    created_at: Mapped[datetime] = created()


class BudgetReservation(Base):
    __tablename__ = "budget_reservations"
    __table_args__ = (
        UniqueConstraint("request_id", "attempt_no", "budget_period_id"),
        one_of("status", "active", "settled", "released"),
        CheckConstraint("amount_micro >= 0", name="amount_non_negative"),
        Index(
            "ix_budget_reservations_active",
            "expires_at",
            postgresql_where=text("status = 'active'"),
        ),
    )
    id: Mapped[uuid.UUID] = pk()
    request_id: Mapped[uuid.UUID] = fk("gateway_requests.id")
    attempt_no: Mapped[int]
    budget_period_id: Mapped[uuid.UUID] = fk("budget_periods.id", index=True)
    amount_micro: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(12), server_default="active")
    created_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime]
    settled_at: Mapped[datetime | None]


class UsageLedger(Base):
    """Append-only charges; unique (request_id, attempt_no) gives exactly-once posting.

    request_id deliberately has no foreign key: financial records outlive request logs,
    which are deleted by the team's retention setting.
    """

    __tablename__ = "usage_ledger"
    __table_args__ = (
        UniqueConstraint("request_id", "attempt_no"),
        one_of("cost_status", "metered", "estimated", "unknown"),
        CheckConstraint("cost_micro >= 0", name="cost_non_negative"),
        Index("ix_usage_ledger_team_created", "team_id", text("created_at DESC")),
        Index("ix_usage_ledger_key_created", "api_key_id", text("created_at DESC")),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL")
    request_id: Mapped[uuid.UUID]
    attempt_no: Mapped[int]
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(120))
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cached_input_tokens: Mapped[int] = mapped_column(server_default="0")
    # What the provider itself said the call cost, where it says so.
    reported_micro: Mapped[int | None] = mapped_column(BigInteger)
    estimated_micro: Mapped[int] = mapped_column(BigInteger)
    cost_micro: Mapped[int] = mapped_column(BigInteger)
    cost_status: Mapped[str] = mapped_column(String(12))
    price_version: Mapped[int]
    project: Mapped[str | None] = mapped_column(String(60))
    # Cleared when the request itself is deleted.
    end_user: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = created()


class UsageImport(Base):
    """One file of usage from elsewhere. Never part of the ledger, budgets or limits."""

    __tablename__ = "usage_imports"
    __table_args__ = (UniqueConstraint("team_id", "source", "file_sha256"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    api_key_id: Mapped[uuid.UUID | None] = fk("api_keys.id", ondelete="SET NULL")
    source: Mapped[str] = mapped_column(String(40))
    file_name: Mapped[str] = mapped_column(String(120))
    file_sha256: Mapped[str] = mapped_column(String(64))
    records: Mapped[int]
    duplicates: Mapped[int]
    created_at: Mapped[datetime] = created()


class ImportedUsage(Base):
    __tablename__ = "imported_usage"
    __table_args__ = (
        UniqueConstraint("team_id", "source", "external_id"),
        CheckConstraint("cost_micro >= 0", name="imported_cost_non_negative"),
        Index("ix_imported_usage_team_time", "team_id", text("occurred_at DESC")),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    import_id: Mapped[uuid.UUID] = fk("usage_imports.id", index=True)
    source: Mapped[str] = mapped_column(String(40))
    external_id: Mapped[str] = mapped_column(String(200))
    occurred_at: Mapped[datetime]
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(120))
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    # None: the export did not say. Relay does not guess a price for it.
    cost_micro: Mapped[int | None] = mapped_column(BigInteger)


# --- operations -------------------------------------------------------------


class ProviderHealthEvent(Base):
    __tablename__ = "provider_health_events"
    __table_args__ = (Index("ix_provider_health_events_provider", "provider_id", "created_at"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    provider_id: Mapped[uuid.UUID] = fk("providers.id")
    previous_status: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    message: Mapped[str] = mapped_column(String(300), server_default="")
    latency_ms: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = created()


class CircuitBreakerEvent(Base):
    __tablename__ = "circuit_breaker_events"
    __table_args__ = (Index("ix_circuit_breaker_events_provider", "provider_id", "created_at"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id", index=True)
    provider_id: Mapped[uuid.UUID] = fk("providers.id")
    from_state: Mapped[str] = mapped_column(String(12))
    to_state: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = created()


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_team_created", "team_id", text("created_at DESC")),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    actor_user_id: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    actor_email: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(60))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String(80), server_default="")
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    ip: Mapped[str] = mapped_column(String(64), server_default="")
    created_at: Mapped[datetime] = created()


ALERT_KINDS = (
    "budget_warning", "budget_exhausted", "high_error_rate", "provider_unavailable",
    "circuit_open", "high_latency", "high_fallback_rate",
)  # fmt: skip


class AlertRule(Base):
    __tablename__ = "alert_rules"
    __table_args__ = (
        UniqueConstraint("team_id", "kind"),
        one_of("kind", *ALERT_KINDS),
        one_of("severity", "info", "warning", "critical"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(12))
    # Percent for rates, milliseconds for latency; unused where the event is binary.
    threshold: Mapped[int] = mapped_column(server_default="0")
    window_minutes: Mapped[int] = mapped_column(server_default="5")
    min_requests: Mapped[int] = mapped_column(server_default="20")
    cooldown_minutes: Mapped[int] = mapped_column(server_default="15")
    enabled: Mapped[bool] = mapped_column(server_default=text("true"))


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        one_of("status", "open", "acknowledged", "resolved"),
        Index("ix_notifications_team_last_seen", "team_id", text("last_seen_at DESC")),
        # At most one live alert per condition: this is the deduplication guarantee.
        Index(
            "uq_notifications_live",
            "team_id",
            "dedupe_key",
            unique=True,
            postgresql_where=text("status <> 'resolved'"),
        ),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    kind: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(String(80))
    dedupe_key: Mapped[str] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(16), server_default="open")
    occurrences: Mapped[int] = mapped_column(server_default="1")
    first_seen_at: Mapped[datetime] = created()
    last_seen_at: Mapped[datetime] = created()
    acknowledged_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    acknowledged_at: Mapped[datetime | None]
    resolved_at: Mapped[datetime | None]


class Prompt(Base):
    """A named template. What runs is always one of its versions, never the draft."""

    __tablename__ = "prompts"
    __table_args__ = (UniqueConstraint("team_id", "name"),)
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    name: Mapped[str] = mapped_column(String(60))
    description: Mapped[str] = mapped_column(String(300), server_default="")
    draft: Mapped[dict[str, Any] | None]
    draft_revision: Mapped[int] = mapped_column(server_default="0")
    latest_version: Mapped[int] = mapped_column(server_default="0")
    archived_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class PromptVersion(Base):
    """Final once written: a trigger refuses to change the content."""

    __tablename__ = "prompt_versions"
    __table_args__ = (
        UniqueConstraint("prompt_id", "version"),
        CheckConstraint("version > 0", name="version_positive"),
    )
    id: Mapped[uuid.UUID] = pk()
    prompt_id: Mapped[uuid.UUID] = fk("prompts.id")
    version: Mapped[int]
    content: Mapped[dict[str, Any]]
    note: Mapped[str] = mapped_column(String(300), server_default="")
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()


class PromptLabel(Base):
    """A name such as `production` that points to a version, or splits between two."""

    __tablename__ = "prompt_labels"
    __table_args__ = (
        UniqueConstraint("prompt_id", "label"),
        CheckConstraint("candidate_percent BETWEEN 1 AND 99", name="percent_range"),
        CheckConstraint(
            "(candidate_version IS NULL) = (candidate_percent IS NULL) "
            "AND (candidate_version IS NULL) = (split_id IS NULL)",
            name="split_complete",
        ),
    )
    id: Mapped[uuid.UUID] = pk()
    prompt_id: Mapped[uuid.UUID] = fk("prompts.id")
    label: Mapped[str] = mapped_column(String(40))
    version: Mapped[int]
    previous_version: Mapped[int | None]
    candidate_version: Mapped[int | None]
    candidate_percent: Mapped[int | None]
    split_id: Mapped[uuid.UUID | None]
    split_started_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Experiment(Base):
    """Versions of a prompt against fixed models with a fixed dataset."""

    __tablename__ = "experiments"
    __table_args__ = (
        CheckConstraint("budget_micro > 0", name="budget_positive"),
        one_of(
            "status",
            "ready", "queued", "running", "cancelled", "completed", "over_budget", "stopped",
        ),
        Index("ix_experiments_team_created", "team_id", text("created_at DESC")),
    )  # fmt: skip
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    prompt_id: Mapped[uuid.UUID] = fk("prompts.id", index=True)
    name: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(16))
    stop_reason: Mapped[str | None] = mapped_column(String(60))
    versions: Mapped[list[Any]]
    models: Mapped[list[Any]]
    settings: Mapped[dict[str, Any]]
    budget_micro: Mapped[int] = mapped_column(BigInteger)
    estimated_micro: Mapped[int] = mapped_column(BigInteger)
    keep_outputs: Mapped[bool]
    content_expires_at: Mapped[datetime]
    content_deleted_at: Mapped[datetime | None]
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class SemanticCache(Base):
    """What an administrator allows the semantic cache to do for one routing alias."""

    __tablename__ = "semantic_caches"
    __table_args__ = (
        UniqueConstraint("team_id", "alias"),
        one_of("mode", "off", "observe", "serve"),
        one_of("scope", "key", "project", "team"),
        CheckConstraint("threshold BETWEEN 0.8 AND 1", name="threshold_range"),
        CheckConstraint("margin BETWEEN 0 AND 0.2", name="margin_range"),
        CheckConstraint("ttl_seconds BETWEEN 60 AND 86400", name="ttl_range"),
        CheckConstraint("max_entries BETWEEN 1 AND 10000", name="max_entries_range"),
        CheckConstraint("deadline_ms BETWEEN 20 AND 5000", name="deadline_range"),
        CheckConstraint("mode <> 'serve' OR confirmed_at IS NOT NULL", name="serve_confirmed"),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    alias: Mapped[str] = mapped_column(String(80))
    mode: Mapped[str] = mapped_column(String(8), server_default="off")
    embedding_model_id: Mapped[uuid.UUID] = fk("models.id")
    scope: Mapped[str] = mapped_column(String(8), server_default="key")
    threshold: Mapped[float] = mapped_column(Double, server_default="0.95")
    margin: Mapped[float] = mapped_column(Double, server_default="0.02")
    ttl_seconds: Mapped[int] = mapped_column(server_default="3600")
    max_entries: Mapped[int] = mapped_column(server_default="1000")
    deadline_ms: Mapped[int] = mapped_column(server_default="500")
    same_subject: Mapped[bool] = mapped_column(server_default=text("true"))
    protected_terms: Mapped[list[Any]] = mapped_column(server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = created()
    evidence_since: Mapped[datetime] = created()
    confirmed_at: Mapped[datetime | None]
    confirmed_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")


class Simulation(Base):
    """A policy replayed on past requests. Holds decisions and numbers, never content."""

    __tablename__ = "simulations"
    __table_args__ = (
        one_of("status", "queued", "running", "completed", "cancelled", "stopped"),
        Index("ix_simulations_team_created", "team_id", text("created_at DESC")),
    )
    id: Mapped[uuid.UUID] = pk()
    team_id: Mapped[uuid.UUID] = fk("teams.id")
    name: Mapped[str] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(12))
    stop_reason: Mapped[str | None] = mapped_column(String(60))
    # The requests are those that were sent to this alias.
    alias: Mapped[str] = mapped_column(String(160))
    baseline: Mapped[dict[str, Any]]
    candidate: Mapped[dict[str, Any]]
    scenario: Mapped[dict[str, Any]]
    # Live signals, read once at the start, where the scenario asks for them.
    snapshot: Mapped[dict[str, Any] | None]
    report: Mapped[dict[str, Any] | None]
    seed: Mapped[str] = mapped_column(String(40))
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    population: Mapped[int]
    sampled: Mapped[int]
    cohort_digest: Mapped[str] = mapped_column(String(64))
    config_version: Mapped[int]
    created_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    created_at: Mapped[datetime] = created()
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    expires_at: Mapped[datetime]


class SimulationRequest(Base):
    __tablename__ = "simulation_requests"
    simulation_id: Mapped[uuid.UUID] = fk("simulations.id", primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    # No foreign key: the log may be deleted while a simulation is kept.
    request_id: Mapped[uuid.UUID]
    requested_at: Mapped[datetime]
    done: Mapped[bool] = mapped_column(server_default=text("false"))
    excluded: Mapped[str | None] = mapped_column(String(40))
    # The two policies would start with different models.
    changed: Mapped[bool | None]
    unknown: Mapped[list[Any] | None]
    observed: Mapped[dict[str, Any] | None]
    baseline: Mapped[dict[str, Any] | None]
    candidate: Mapped[dict[str, Any] | None]


class ExperimentCase(Base):
    """One row of the dataset. The values are deleted with the experiment's content."""

    __tablename__ = "experiment_cases"
    __table_args__ = (UniqueConstraint("experiment_id", "position"),)
    id: Mapped[uuid.UUID] = pk()
    experiment_id: Mapped[uuid.UUID] = fk("experiments.id")
    position: Mapped[int]
    variables: Mapped[dict[str, Any] | None]


class ExperimentResult(Base):
    __tablename__ = "experiment_results"
    __table_args__ = (
        UniqueConstraint("experiment_id", "position"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="rating_range"),
        one_of("status", "waiting", "running", "success", "error", "unknown"),
    )
    id: Mapped[uuid.UUID] = pk()
    experiment_id: Mapped[uuid.UUID] = fk("experiments.id")
    position: Mapped[int]
    case_position: Mapped[int]
    repetition: Mapped[int]
    version: Mapped[int]
    model: Mapped[str] = mapped_column(String(160))
    estimated_micro: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(12), server_default="waiting")
    error_code: Mapped[str | None] = mapped_column(String(60))
    request_id: Mapped[uuid.UUID | None]
    latency_ms: Mapped[float | None] = mapped_column(Float)
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cost_micro: Mapped[int] = mapped_column(BigInteger, server_default="0")
    schema_ok: Mapped[bool | None]
    output: Mapped[str | None] = mapped_column(Text)
    rating: Mapped[int | None] = mapped_column(SmallInteger)
    rated_by: Mapped[uuid.UUID | None] = fk("users.id", ondelete="SET NULL")
    started_at: Mapped[datetime | None]
