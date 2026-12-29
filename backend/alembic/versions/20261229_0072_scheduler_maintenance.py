"""Persist scheduler maintenance cadence across leader changes.

Revision ID: 20261229_0072
Revises: 20261223_0071
"""

import sqlalchemy as sa
from alembic import op

revision = "20261229_0072"
down_revision = "20261223_0071"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduler_maintenance_state",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("scheduler_maintenance_state")
