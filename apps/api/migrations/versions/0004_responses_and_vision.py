"""The Responses API, reasoning efforts and image inputs, as facts about each model.

Everything is off for existing rows: an upgrade sends no model a kind of request that nobody
turned on. The previous images still run on this schema.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

FLAGS = ("supports_vision", "supports_responses", "supports_responses_tools")


def upgrade() -> None:
    for name in FLAGS:
        op.add_column(
            "models", sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False)
        )
    op.add_column(
        "models",
        sa.Column(
            "reasoning_efforts", JSONB, server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
    )
    # NULL means that nobody knows what an image costs, so a priced model takes none.
    op.add_column("models", sa.Column("image_rule", JSONB(none_as_null=True)))


def downgrade() -> None:
    for name in ("image_rule", "reasoning_efforts", *reversed(FLAGS)):
        op.drop_column("models", name)
