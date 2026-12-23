"""Track whether a provider has received its initial routing choice.

Revision ID: 20261222_0070
Revises: 20261220_0069
"""

from alembic import op
import sqlalchemy as sa

revision = "20261222_0070"
down_revision = "20261220_0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_provider_connections",
        sa.Column("routing_initialized", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # Persisted routes and already configured legacy connections may represent
    # explicit user choices. Preserve them even when currently unavailable.
    op.execute(sa.text("""
        UPDATE ai_provider_connections AS connection
        SET routing_initialized = true
        WHERE connection.model_id IS NOT NULL OR EXISTS (
            SELECT 1 FROM ai_routing_entries AS entry
            WHERE entry.user_id = connection.user_id
              AND entry.connection_id = connection.id
        )
    """))


def downgrade() -> None:
    op.drop_column("ai_provider_connections", "routing_initialized")
