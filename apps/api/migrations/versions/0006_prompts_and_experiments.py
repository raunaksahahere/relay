"""Prompt templates with immutable versions, labels with splits, and experiments.

New tables and nullable columns only. The previous images still run on this schema.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
AT = sa.DateTime(timezone=True)
COLUMNS = (
    ("prompt_id", UUID()), ("prompt_version", sa.Integer()), ("prompt_label", sa.String(40)),
    ("prompt_split", UUID()),
)  # fmt: skip


def team() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )


def author() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column("created_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"))


def upgrade() -> None:
    op.create_table(
        "prompts",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column("name", sa.String(60), nullable=False),
        sa.Column("description", sa.String(300), server_default="", nullable=False),
        sa.Column("draft", JSONB),
        sa.Column("draft_revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("latest_version", sa.Integer(), server_default="0", nullable=False),
        sa.Column("archived_at", AT),
        author(),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.Column("updated_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("team_id", "name"),
    )
    op.create_table(
        "prompt_versions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "prompt_id", UUID, sa.ForeignKey("prompts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content", JSONB, nullable=False),
        sa.Column("note", sa.String(300), server_default="", nullable=False),
        author(),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("prompt_id", "version"),
        sa.CheckConstraint("version > 0", name="version_positive"),
    )
    # Whoever pinned a version relies on it, so the database refuses what the API never does.
    op.execute(
        "CREATE FUNCTION relay_prompt_version_is_final() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'a published prompt version cannot be changed'; END $$"
    )
    op.execute(
        "CREATE TRIGGER prompt_versions_final BEFORE UPDATE OF prompt_id, version, content "
        "ON prompt_versions FOR EACH ROW EXECUTE FUNCTION relay_prompt_version_is_final()"
    )
    op.create_table(
        "prompt_labels",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "prompt_id", UUID, sa.ForeignKey("prompts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("label", sa.String(40), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("previous_version", sa.Integer()),
        sa.Column("candidate_version", sa.Integer()),
        sa.Column("candidate_percent", sa.Integer()),
        sa.Column("split_id", UUID),
        sa.Column("split_started_at", AT),
        sa.Column("updated_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("prompt_id", "label"),
        sa.CheckConstraint("candidate_percent BETWEEN 1 AND 99", name="percent_range"),
        sa.CheckConstraint(
            "(candidate_version IS NULL) = (candidate_percent IS NULL) "
            "AND (candidate_version IS NULL) = (split_id IS NULL)",
            name="split_complete",
        ),
    )
    for name, kind in COLUMNS:
        op.add_column("gateway_requests", sa.Column(name, kind))
    op.create_index(
        "ix_gateway_requests_team_prompt_id",
        "gateway_requests",
        ["team_id", "prompt_id", sa.text("created_at DESC")],
        postgresql_where=sa.text("prompt_id IS NOT NULL"),
    )

    op.create_table(
        "experiments",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column(
            "prompt_id", UUID, sa.ForeignKey("prompts.id", ondelete="CASCADE"), nullable=False,
            index=True,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stop_reason", sa.String(60)),
        sa.Column("versions", JSONB, nullable=False),
        sa.Column("models", JSONB, nullable=False),
        sa.Column("settings", JSONB, nullable=False),
        sa.Column("budget_micro", sa.BigInteger(), nullable=False),
        sa.Column("estimated_micro", sa.BigInteger(), nullable=False),
        sa.Column("keep_outputs", sa.Boolean(), nullable=False),
        sa.Column("content_expires_at", AT, nullable=False),
        sa.Column("content_deleted_at", AT),
        author(),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.Column("started_at", AT),
        sa.Column("finished_at", AT),
        sa.CheckConstraint("budget_micro > 0", name="budget_positive"),
        sa.CheckConstraint(
            "status IN ('ready', 'queued', 'running', 'cancelled', 'completed', 'over_budget', "
            "'stopped')",
            name="status_valid",
        ),
        sa.Index("ix_experiments_team_created", "team_id", sa.text("created_at DESC")),
    )  # fmt: skip
    op.create_table(
        "experiment_cases",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "experiment_id", UUID, sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("variables", JSONB),
        sa.UniqueConstraint("experiment_id", "position"),
    )  # fmt: skip
    op.create_table(
        "experiment_results",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "experiment_id", UUID, sa.ForeignKey("experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("case_position", sa.Integer(), nullable=False),
        sa.Column("repetition", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(160), nullable=False),
        sa.Column("estimated_micro", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(12), server_default="waiting", nullable=False),
        sa.Column("error_code", sa.String(60)),
        sa.Column("request_id", UUID),
        sa.Column("latency_ms", sa.Float()),
        sa.Column("input_tokens", sa.Integer()),
        sa.Column("output_tokens", sa.Integer()),
        sa.Column("cost_micro", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("schema_ok", sa.Boolean()),
        sa.Column("output", sa.Text()),
        sa.Column("rating", sa.SmallInteger()),
        sa.Column("rated_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("started_at", AT),
        sa.UniqueConstraint("experiment_id", "position"),
        sa.CheckConstraint("rating BETWEEN 1 AND 5", name="rating_range"),
        sa.CheckConstraint(
            "status IN ('waiting', 'running', 'success', 'error', 'unknown')", name="status_valid"
        ),
    )  # fmt: skip


def downgrade() -> None:
    for table in ("experiment_results", "experiment_cases", "experiments"):
        op.drop_table(table)
    op.drop_index("ix_gateway_requests_team_prompt_id", "gateway_requests")
    for name, _ in reversed(COLUMNS):
        op.drop_column("gateway_requests", name)
    op.drop_table("prompt_labels")
    op.drop_table("prompt_versions")
    op.execute("DROP FUNCTION relay_prompt_version_is_final()")
    op.drop_table("prompts")
