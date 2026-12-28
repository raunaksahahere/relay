"""Provider presets, discovered models, capability sources and dated prices.

Everything is added with a default that keeps v0.2.0 behaviour, so the previous images still
run on this schema. Existing rows keep their IDs, credentials and prices.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

NOW = sa.func.now()
EMPTY = sa.text("'{}'::jsonb")
TIME = sa.DateTime(timezone=True)
LEGACY = "('openai', 'anthropic', 'ollama', 'mock')"

PROVIDER_COLUMNS = (
    # NULL means the preset with the same name as the protocol, and that preset's first choice.
    ("preset", sa.String(32), None),
    ("auth", sa.String(16), None),
    ("options", JSONB, EMPTY),
    ("connect_timeout_ms", sa.Integer(), "5000"),
    ("max_retries", sa.Integer(), None),
    ("health_interval_seconds", sa.Integer(), None),
    ("discovery_interval_minutes", sa.Integer(), None),
    ("discovery_status", sa.String(16), "never"),
    ("discovery_error", sa.String(300), ""),
    ("discovery_attempted_at", TIME, None),
    ("discovered_at", TIME, None),
)
MODEL_COLUMNS = (
    ("provider_model", sa.String(200), None),
    ("supports_streaming_tools", sa.Boolean(), sa.true()),
    ("supports_parallel_tools", sa.Boolean(), sa.true()),
    ("supports_strict", sa.Boolean(), sa.true()),
    ("supports_dimensions", sa.Boolean(), sa.true()),
    ("embedding_dimensions", sa.Integer(), None),
    ("capability_sources", JSONB, EMPTY),
    ("lifecycle", sa.String(16), "active"),
    ("lifecycle_note", sa.String(200), ""),
    ("disabled_by_admin", sa.Boolean(), sa.false()),
)
PRICE_COLUMNS = (
    ("cached_input_micro_per_mtok", sa.BigInteger(), None),
    ("effective_from", TIME, NOW),
    ("basis", sa.String(12), "list"),
)


def _add(table: str, columns: tuple[tuple[str, object, object], ...]) -> None:
    for name, kind, default in columns:
        op.add_column(
            table,
            sa.Column(name, kind, server_default=default, nullable=default is None),  # type: ignore[arg-type]
        )


def upgrade() -> None:
    op.drop_constraint("kind_valid", "providers", type_="check")
    op.create_check_constraint(
        "kind_valid", "providers", "kind IN ('openai', 'anthropic', 'gemini', 'ollama', 'mock')"
    )
    _add("providers", PROVIDER_COLUMNS)
    op.create_check_constraint(
        "auth_valid",
        "providers",
        "auth IN ('bearer', 'api-key', 'x-api-key', 'x-goog-api-key', 'none')",
    )
    op.create_check_constraint(
        "discovery_status_valid", "providers", "discovery_status IN ('never', 'ok', 'failed')"
    )
    op.create_check_constraint(
        "connect_timeout_range", "providers", "connect_timeout_ms BETWEEN 100 AND 30000"
    )
    op.create_check_constraint(
        "provider_retries_range", "providers", "max_retries BETWEEN 0 AND 5"
    )
    _add("models", MODEL_COLUMNS)
    op.create_check_constraint(
        "lifecycle_valid", "models", "lifecycle IN ('active', 'deprecated', 'unavailable')"
    )
    op.execute("UPDATE models SET disabled_by_admin = true WHERE NOT enabled")
    _add("model_pricing", PRICE_COLUMNS)
    op.create_check_constraint(
        "basis_valid", "model_pricing", "basis IN ('list', 'custom', 'maximum', 'free')"
    )
    op.create_check_constraint(
        "cached_non_negative", "model_pricing", "cached_input_micro_per_mtok >= 0"
    )
    op.execute("UPDATE model_pricing SET effective_from = created_at")

    op.add_column(
        "provider_attempts",
        sa.Column("cached_input_tokens", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("provider_attempts", sa.Column("upstream_provider", sa.String(80)))
    op.add_column(
        "usage_ledger",
        sa.Column("cached_input_tokens", sa.Integer(), server_default="0", nullable=False),
    )
    # What the provider itself said the call cost, where it says so.
    op.add_column("usage_ledger", sa.Column("reported_micro", sa.BigInteger()))

    op.create_table(
        "discovered_models",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("team_id", UUID(as_uuid=True), nullable=False),
        sa.Column("provider_id", UUID(as_uuid=True), nullable=False),
        sa.Column("upstream_id", sa.String(200), nullable=False),
        sa.Column("details", JSONB, server_default=EMPTY, nullable=False),
        sa.Column("first_seen_at", TIME, server_default=NOW, nullable=False),
        sa.Column("last_seen_at", TIME, server_default=NOW, nullable=False),
        sa.Column("missing_since", TIME),
        sa.PrimaryKeyConstraint("id", name="pk_discovered_models"),
        sa.ForeignKeyConstraint(
            ["team_id"], ["teams.id"], name="fk_discovered_models_team_id", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["provider_id"],
            ["providers.id"],
            name="fk_discovered_models_provider_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "provider_id", "upstream_id", name="uq_discovered_models_provider_id_upstream_id"
        ),
    )
    op.create_index("ix_discovered_models_team_id", "discovered_models", ["team_id"])


def downgrade() -> None:
    # v0.2.0 cannot represent these providers. Deleting them loses their credentials, so that
    # takes an explicit decision: alembic -x drop_new_providers=1 downgrade 0002
    new = f"kind NOT IN {LEGACY} OR coalesce(preset, kind) NOT IN {LEGACY}"
    found = op.get_bind().execute(sa.text(f"SELECT count(*) FROM providers WHERE {new}")).scalar()  # noqa: S608
    if found:
        if context.get_x_argument(as_dictionary=True).get("drop_new_providers") != "1":
            raise RuntimeError(
                f"{found} providers use presets that v0.2.0 does not have. Remove them first, or "
                "run: alembic -x drop_new_providers=1 downgrade 0002"
            )
        op.execute(f"DELETE FROM providers WHERE {new}")  # noqa: S608
    # v0.2.0 takes the highest version. A price that has not started must not become current.
    op.execute("DELETE FROM model_pricing WHERE effective_from > now()")
    op.drop_table("discovered_models")
    op.drop_column("usage_ledger", "reported_micro")
    op.drop_column("usage_ledger", "cached_input_tokens")
    op.drop_column("provider_attempts", "upstream_provider")
    op.drop_column("provider_attempts", "cached_input_tokens")
    for name in ("cached_non_negative", "basis_valid"):
        op.drop_constraint(name, "model_pricing", type_="check")
    op.drop_constraint("lifecycle_valid", "models", type_="check")
    for name in (
        "provider_retries_range",
        "connect_timeout_range",
        "discovery_status_valid",
        "auth_valid",
        "kind_valid",
    ):
        op.drop_constraint(name, "providers", type_="check")
    op.create_check_constraint("kind_valid", "providers", f"kind IN {LEGACY}")
    for table, columns in (
        ("model_pricing", PRICE_COLUMNS),
        ("models", MODEL_COLUMNS),
        ("providers", PROVIDER_COLUMNS),
    ):
        for name, _, _ in reversed(columns):
            op.drop_column(table, name)
