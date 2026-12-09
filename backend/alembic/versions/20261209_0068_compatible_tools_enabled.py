"""Add explicit compatible tool mode to provider connections.

Revision ID: 20261209_0068
Revises: 20261130_0067
"""

from alembic import op
import sqlalchemy as sa

revision = "20261209_0068"
down_revision = "20261130_0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_provider_connections",
        sa.Column("compatible_tools_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_check_constraint(
        "ck_ai_provider_connections_compatible_tools_provider",
        "ai_provider_connections",
        "NOT compatible_tools_enabled OR provider_kind IN ('local', 'gateway')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_ai_provider_connections_compatible_tools_provider",
        "ai_provider_connections",
        type_="check",
    )
    op.drop_column("ai_provider_connections", "compatible_tools_enabled")
