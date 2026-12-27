"""Model kind and capabilities for tools, JSON output and embeddings.

Unknown means no: only models whose support is documented are switched on. Models added by
hand keep every capability off until someone says otherwise in the dashboard.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

CAPABILITIES = (
    "supports_tools",
    "supports_tool_choice",
    "supports_json_mode",
    "supports_json_schema",
)

# (provider kind, upstream ids or None for every model, capabilities)
KNOWN: tuple[tuple[str, tuple[str, ...] | None, tuple[str, ...]], ...] = (
    ("mock", None, CAPABILITIES),
    # Ollama constrains output itself, whichever model runs. Tool support depends on the model.
    ("ollama", None, ("supports_json_mode", "supports_json_schema")),
    (
        "openai",
        ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"),
        ("supports_json_mode", "supports_json_schema"),
    ),
    ("openai", ("gpt-6-luna",), ("supports_tools", "supports_tool_choice")),
    (
        "anthropic",
        ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"),
        ("supports_tools", "supports_json_schema"),
    ),
    ("anthropic", ("claude-haiku-5-5",), ("supports_tool_choice",)),
)


def upgrade() -> None:
    op.add_column("models", sa.Column("kind", sa.String(16), server_default="chat", nullable=False))
    op.create_check_constraint("kind_known", "models", "kind IN ('chat', 'embedding')")
    for name in CAPABILITIES:
        op.add_column(
            "models", sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False)
        )
    for kind, ids, names in KNOWN:
        assignments = ", ".join(f"{n} = true" for n in names)
        matching = "" if ids is None else " AND m.upstream_id IN :ids"
        statement = sa.text(
            f"UPDATE models m SET {assignments} FROM providers p "  # noqa: S608 - constants
            f"WHERE p.id = m.provider_id AND p.kind = :kind{matching}"
        ).bindparams(kind=kind)
        if ids is not None:
            statement = statement.bindparams(sa.bindparam("ids", ids, expanding=True))
        op.execute(statement)


def downgrade() -> None:
    for name in reversed(CAPABILITIES):
        op.drop_column("models", name)
    op.drop_constraint("kind_known", "models", type_="check")
    op.drop_column("models", "kind")
