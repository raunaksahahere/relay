"""Simulations of a routing policy on past requests.

Two new tables. Nothing that exists is changed, so the previous images run on this schema.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
AT = sa.DateTime(timezone=True)
STATUSES = "'queued', 'running', 'completed', 'cancelled', 'stopped'"


def upgrade() -> None:
    op.create_table(
        "simulations",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("stop_reason", sa.String(60)),
        sa.Column("alias", sa.String(160), nullable=False),
        sa.Column("baseline", JSONB, nullable=False),
        sa.Column("candidate", JSONB, nullable=False),
        sa.Column("scenario", JSONB, nullable=False),
        sa.Column("snapshot", JSONB),
        sa.Column("report", JSONB),
        sa.Column("seed", sa.String(40), nullable=False),
        sa.Column("window_start", AT, nullable=False),
        sa.Column("window_end", AT, nullable=False),
        sa.Column("population", sa.Integer(), nullable=False),
        sa.Column("sampled", sa.Integer(), nullable=False),
        sa.Column("cohort_digest", sa.String(64), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("created_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.Column("started_at", AT),
        sa.Column("finished_at", AT),
        sa.Column("expires_at", AT, nullable=False),
        sa.CheckConstraint(f"status IN ({STATUSES})", name="status_valid"),
    )
    op.create_index(
        "ix_simulations_team_created", "simulations", ["team_id", sa.text("created_at DESC")]
    )
    op.create_table(
        "simulation_requests",
        sa.Column(
            "simulation_id", UUID, sa.ForeignKey("simulations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("position", sa.Integer(), primary_key=True, autoincrement=False),
        # No foreign key: the log may be deleted while a simulation is kept.
        sa.Column("request_id", UUID, nullable=False),
        sa.Column("requested_at", AT, nullable=False),
        sa.Column("done", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("excluded", sa.String(40)),
        sa.Column("changed", sa.Boolean()),
        sa.Column("unknown", JSONB),
        sa.Column("observed", JSONB),
        sa.Column("baseline", JSONB),
        sa.Column("candidate", JSONB),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_table("simulation_requests")
    op.drop_table("simulations")
