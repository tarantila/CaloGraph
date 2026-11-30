"""Allow explicitly granted ChatGPT-plan Expert runs.

Revision ID: 20261130_0067
Revises: 20261128_0066
"""

import sqlalchemy as sa

from alembic import op

revision = "20261130_0067"
down_revision = "20261128_0066"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_ai_consents_provider_kind"
_TABLE = "ai_consents"
_OLD = "provider_kind IN ('openai_api', 'anthropic', 'gemini', 'local', 'gateway')"
_NEW = "provider_kind IN ('openai_api', 'chatgpt_plan', 'anthropic', 'gemini', 'local', 'gateway')"


def _replace(expression: str) -> None:
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.create_check_constraint(_CONSTRAINT, expression)


def upgrade() -> None:
    _replace(_NEW)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.scalar(sa.text(
        "SELECT 1 FROM ai_consents WHERE provider_kind = 'chatgpt_plan' LIMIT 1"
    )) is not None:
        raise RuntimeError(
            "Refusing to remove the ChatGPT-plan consent constraint while plan permissions exist. "
            "No schema or consent data changes were made."
        )
    _replace(_OLD)
