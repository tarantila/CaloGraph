"""Add bounded, provisional response previews to expert runs.

Revision ID: 20261220_0069
Revises: 20261209_0068
"""

from alembic import op
import sqlalchemy as sa

revision = "20261220_0069"
down_revision = "20261209_0068"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("expert_runs", sa.Column("preview_text", sa.Text(), nullable=True))
    op.add_column("expert_runs", sa.Column("preview_version", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column("expert_runs", sa.Column("preview_epoch", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        "ck_expert_runs_preview", "expert_runs",
        "preview_version >= 0 AND (preview_text IS NULL OR length(preview_text) <= 4000)",
    )


def downgrade() -> None:
    # A downgrade must not silently discard a currently active preview.
    connection = op.get_bind()
    if connection.execute(sa.text(
        "SELECT 1 FROM expert_runs WHERE preview_text IS NOT NULL OR preview_epoch IS NOT NULL LIMIT 1"
    )).first() is not None:
        raise RuntimeError("Clear active expert response previews before downgrading.")
    op.drop_constraint("ck_expert_runs_preview", "expert_runs", type_="check")
    op.drop_column("expert_runs", "preview_epoch")
    op.drop_column("expert_runs", "preview_version")
    op.drop_column("expert_runs", "preview_text")
