"""Keys that belong to a parent, a project or an end user, ceilings for those, conditions on routes,
quotas of deployments, guardrails, saved versions of the policy file and granted tools.

Nullable columns, defaults that change nothing, and new tables. The previous images still run on
this schema as long as none of the new kinds of budget exist.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

NOW = sa.text("now()")
AT = sa.DateTime(timezone=True)
SCOPE = "uq_budgets_scope"
WINDOW = "uq_budget_periods_window"


def team() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "team_id", UUID, sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False
    )


def author() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column("created_by", UUID, sa.ForeignKey("users.id", ondelete="SET NULL"))


def _unique(table: str) -> str:
    """The name of the only unique constraint a table has besides its key."""
    found = sa.inspect(op.get_bind()).get_unique_constraints(table)
    return str(found[0]["name"])


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("parent_id", UUID, sa.ForeignKey("api_keys.id", ondelete="CASCADE")),
    )
    op.create_index("ix_api_keys_parent_id", "api_keys", ["parent_id"])
    op.add_column(
        "api_keys",
        sa.Column("quota_key_id", UUID, sa.ForeignKey("api_keys.id", ondelete="SET NULL")),
    )
    op.create_index("ix_api_keys_quota_key_id", "api_keys", ["quota_key_id"])
    op.add_column("api_keys", sa.Column("project", sa.String(60)))
    op.add_column("api_keys", sa.Column("end_user", sa.String(40)))

    op.add_column("budgets", sa.Column("project", sa.String(60)))
    op.add_column(
        "budgets",
        sa.Column("per_end_user", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_check_constraint("one_scope", "budgets", "api_key_id IS NULL OR project IS NULL")
    op.drop_constraint(_unique("budgets"), "budgets")
    op.create_unique_constraint(
        SCOPE, "budgets", ["team_id", "api_key_id", "project", "per_end_user", "period"],
        postgresql_nulls_not_distinct=True,
    )  # fmt: skip
    op.add_column(
        "budget_periods",
        sa.Column("subject", sa.String(40), server_default="", nullable=False),
    )
    op.drop_constraint(_unique("budget_periods"), "budget_periods")
    op.create_unique_constraint(
        WINDOW, "budget_periods", ["budget_id", "period_start", "subject"]
    )
    # In the ledger, because the request log is deleted earlier.
    op.add_column("usage_ledger", sa.Column("project", sa.String(60)))
    op.add_column("usage_ledger", sa.Column("end_user", sa.String(40)))

    for name in ("rpm", "tpm"):
        op.add_column("providers", sa.Column(name, sa.Integer()))
        op.create_check_constraint(f"{name}_positive", "providers", f"{name} > 0")
    op.add_column(
        "routing_rules",
        sa.Column("conditions", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
    )

    op.create_table(
        "guardrails",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("stage", sa.String(8), nullable=False),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("mode", sa.String(8), server_default="preview", nullable=False),
        sa.Column("settings", JSONB, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.Column("updated_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("team_id", "name"),
        sa.CheckConstraint("kind IN ('patterns', 'words', 'tools', 'content')", name="kind_valid"),
        sa.CheckConstraint("stage IN ('input', 'output', 'both')", name="stage_valid"),
        sa.CheckConstraint("action IN ('flag', 'redact', 'block')", name="action_valid"),
        sa.CheckConstraint("mode IN ('off', 'preview', 'enforce')", name="mode_valid"),
    )
    op.add_column("gateway_requests", sa.Column("guardrails", JSONB))

    op.create_table(
        "policy_revisions",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("document", JSONB, nullable=False),
        sa.Column("note", sa.String(300), server_default="", nullable=False),
        author(),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("team_id", "number"),
    )

    op.create_table(
        "tool_grants",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column("server", sa.String(40), nullable=False),
        sa.Column("tool", sa.String(128), nullable=False),
        sa.Column("definition", JSONB, nullable=False),
        sa.Column("calls_per_day", sa.Integer(), nullable=False),
        author(),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.UniqueConstraint("team_id", "server", "tool"),
        sa.CheckConstraint("calls_per_day > 0", name="calls_positive"),
    )
    op.create_table(
        "tool_calls",
        sa.Column("id", UUID, primary_key=True),
        team(),
        sa.Column("server", sa.String(40), nullable=False),
        sa.Column("tool", sa.String(128), nullable=False),
        sa.Column("api_key_id", UUID, sa.ForeignKey("api_keys.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(8), server_default="running", nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("latency_ms", sa.Float()),
        sa.Column("bytes_in", sa.Integer(), server_default="0", nullable=False),
        sa.Column("bytes_out", sa.Integer(), server_default="0", nullable=False),
        sa.Column("pages", sa.Integer()),
        sa.Column("created_at", AT, server_default=NOW, nullable=False),
        sa.CheckConstraint("status IN ('running', 'success', 'error')", name="status_valid"),
    )
    op.create_index("ix_tool_calls_team_created", "tool_calls", ["team_id", "created_at"])
    op.create_index("ix_tool_calls_api_key_id", "tool_calls", ["api_key_id"])


def downgrade() -> None:
    op.drop_table("tool_calls")
    op.drop_table("tool_grants")
    op.drop_table("policy_revisions")
    op.drop_column("gateway_requests", "guardrails")
    op.drop_table("guardrails")
    op.drop_column("routing_rules", "conditions")
    op.drop_column("providers", "rpm")
    op.drop_column("providers", "tpm")
    op.drop_column("usage_ledger", "project")
    op.drop_column("usage_ledger", "end_user")
    # The old version would read these as budgets of the whole team, so they cannot stay.
    op.execute("DELETE FROM budgets WHERE project IS NOT NULL OR per_end_user")
    op.drop_constraint(WINDOW, "budget_periods")
    op.drop_column("budget_periods", "subject")
    op.create_unique_constraint(None, "budget_periods", ["budget_id", "period_start"])
    op.drop_constraint(SCOPE, "budgets")
    op.drop_constraint("one_scope", "budgets", type_="check")
    op.drop_column("budgets", "project")
    op.drop_column("budgets", "per_end_user")
    op.create_unique_constraint(
        None, "budgets", ["team_id", "api_key_id", "period"], postgresql_nulls_not_distinct=True
    )
    # Nor could it enforce what binds these keys.
    op.execute(
        "UPDATE api_keys SET revoked_at = least(coalesce(revoked_at, now()), now())"
        " WHERE parent_id IS NOT NULL OR project IS NOT NULL OR end_user IS NOT NULL"
    )
    op.drop_column("api_keys", "end_user")
    op.drop_column("api_keys", "project")
    op.drop_column("api_keys", "quota_key_id")
    op.drop_column("api_keys", "parent_id")
