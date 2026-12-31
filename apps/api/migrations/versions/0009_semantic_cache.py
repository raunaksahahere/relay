"""The semantic cache: what a team allows, and what became of each lookup.

One new table and nullable columns, so the previous images run on this schema. Nothing is
turned on. A lookup's charge is in the ledger as attempt 0 of its request.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
AT = sa.DateTime(timezone=True)

COLUMNS = (
    sa.Column("semantic_status", sa.String(12)),
    sa.Column("semantic_reason", sa.String(40)),
    # No foreign key: what happened stays true after the settings are deleted.
    sa.Column("semantic_cache_id", UUID),
    sa.Column("semantic_similarity", sa.Double()),
    sa.Column("semantic_saved_micro", sa.BigInteger(), server_default="0", nullable=False),
    sa.Column("semantic_agreed", sa.Boolean()),
)


def upgrade() -> None:
    op.create_table(
        "semantic_caches",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("alias", sa.String(80), nullable=False),
        sa.Column("mode", sa.String(8), server_default="off", nullable=False),
        sa.Column(
            "embedding_model_id", UUID, sa.ForeignKey("models.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope", sa.String(8), server_default="key", nullable=False),
        sa.Column("threshold", sa.Double(), server_default="0.95", nullable=False),
        sa.Column("margin", sa.Double(), server_default="0.02", nullable=False),
        sa.Column("ttl_seconds", sa.Integer(), server_default="3600", nullable=False),
        sa.Column("max_entries", sa.Integer(), server_default="1000", nullable=False),
        sa.Column("deadline_ms", sa.Integer(), server_default="500", nullable=False),
        sa.Column("same_subject", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("protected_terms", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        # Since when what was observed says something about these settings.
        sa.Column("evidence_since", AT, server_default=NOW, nullable=False),
        sa.Column("confirmed_at", AT),
        sa.Column("confirmed_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.UniqueConstraint("team_id", "alias"),
        sa.CheckConstraint("mode IN ('off', 'observe', 'serve')", name="mode_valid"),
        sa.CheckConstraint("scope IN ('key', 'project', 'team')", name="scope_valid"),
        sa.CheckConstraint("threshold BETWEEN 0.8 AND 1", name="threshold_range"),
        sa.CheckConstraint("margin BETWEEN 0 AND 0.2", name="margin_range"),
        sa.CheckConstraint("ttl_seconds BETWEEN 60 AND 86400", name="ttl_range"),
        sa.CheckConstraint("max_entries BETWEEN 1 AND 10000", name="max_entries_range"),
        sa.CheckConstraint("deadline_ms BETWEEN 20 AND 5000", name="deadline_range"),
        sa.CheckConstraint("mode <> 'serve' OR confirmed_at IS NOT NULL", name="serve_confirmed"),
    )  # fmt: skip
    for column in COLUMNS:
        op.add_column("gateway_requests", column.copy())


def downgrade() -> None:
    for column in reversed(COLUMNS):
        op.drop_column("gateway_requests", column.name)
    op.drop_table("semantic_caches")
