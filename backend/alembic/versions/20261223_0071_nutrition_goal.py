"""Add an optional account-local nutrition goal.

Revision ID: 20261223_0071
Revises: 20261222_0070
"""

from alembic import op
import sqlalchemy as sa

revision = "20261223_0071"
down_revision = "20261222_0070"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("nutrition_goal", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        "ck_user_profiles_nutrition_goal",
        "user_profiles",
        "nutrition_goal IS NULL OR nutrition_goal IN "
        "('lose_weight', 'maintain_weight', 'gain_weight', 'build_muscle', 'balanced_nutrition')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_user_profiles_nutrition_goal", "user_profiles", type_="check")
    op.drop_column("user_profiles", "nutrition_goal")
