"""Sessions, projects and end users on requests, imported usage, and the MCP switch.

Everything is nullable or off. The previous images still run on this schema.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

LABELS = (("session_id", 80), ("project", 60), ("end_user", 40))
NOW = sa.text("now()")


def upgrade() -> None:
    for name, length in LABELS:
        op.add_column("gateway_requests", sa.Column(name, sa.String(length)))
        op.create_index(
            f"ix_gateway_requests_team_{name}",
            "gateway_requests",
            ["team_id", name, sa.text("created_at DESC")],
            postgresql_where=sa.text(f"{name} IS NOT NULL"),
        )
    op.add_column(
        "teams", sa.Column("mcp_enabled", sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.create_table(
        "usage_imports",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False,
            index=True,
        ),
        sa.Column("api_key_id", UUID, sa.ForeignKey("api_keys.id", ondelete="SET NULL")),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("file_name", sa.String(120), nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("records", sa.Integer(), nullable=False),
        sa.Column("duplicates", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.UniqueConstraint("team_id", "source", "file_sha256"),
    )  # fmt: skip
    op.create_table(
        "imported_usage",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "import_id", UUID, sa.ForeignKey("usage_imports.id", ondelete="CASCADE"),
            nullable=False, index=True,
        ),
        sa.Column("source", sa.String(40), nullable=False),
        sa.Column("external_id", sa.String(200), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_micro", sa.BigInteger()),
        sa.UniqueConstraint("team_id", "source", "external_id"),
        sa.CheckConstraint("cost_micro >= 0", name="imported_cost_non_negative"),
        sa.Index("ix_imported_usage_team_time", "team_id", sa.text("occurred_at DESC")),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_table("imported_usage")
    op.drop_table("usage_imports")
    op.drop_column("teams", "mcp_enabled")
    for name, _ in reversed(LABELS):
        op.drop_index(f"ix_gateway_requests_team_{name}", "gateway_requests")
        op.drop_column("gateway_requests", name)
