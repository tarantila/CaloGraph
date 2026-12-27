import os
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy import create_engine, text

from alembic import command

POSTGRES_TESTS_ENABLED = (
    os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") == "1"
    and bool(os.environ.get("CALOGRAPH_POSTGRES_TEST_URL"))
)
PREVIOUS_REVISION = "20261222_0070"
TARGET_REVISION = "20261223_0071"


@pytest.mark.skipif(
    not POSTGRES_TESTS_ENABLED,
    reason="isolated PostgreSQL integration tests are not explicitly enabled",
)
def test_nutrition_goal_migration_preserves_profile_and_enforces_nullable_enum() -> None:
    database_url = os.environ["CALOGRAPH_POSTGRES_TEST_URL"]
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    engine = create_engine(database_url, pool_pre_ping=True)
    user_id = uuid4()
    now = datetime.now(UTC)

    try:
        command.upgrade(config, "head")
        command.downgrade(config, PREVIOUS_REVISION)
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO users (id, username, password_hash, language, timezone, "
                "week_starts_on, preferred_weight_unit, raw_payload_retention_days, "
                "is_active, is_admin, created_at, updated_at) VALUES "
                "(:id, :username, 'test-password-hash', 'de', 'Europe/Berlin', 1, 'kg', "
                "0, true, false, :now, :now)"
            ), {"id": user_id, "username": f"goal-migration-{user_id.hex}", "now": now})
            connection.execute(text(
                "INSERT INTO user_profiles (user_id, display_name, gender, birth_date, "
                "height_cm, diet_type, health_notes, intolerances, created_at, updated_at) "
                "VALUES (:user_id, 'Existing profile', 'female', '1990-01-02', 171.25, "
                "'vegetarian', 'Synthetic note', 'Synthetic intolerance', :now, :now)"
            ), {"user_id": user_id, "now": now})

        command.upgrade(config, TARGET_REVISION)
        with engine.connect() as connection:
            inspector = sa.inspect(connection)
            columns = {column["name"]: column for column in inspector.get_columns("user_profiles")}
            assert columns["nutrition_goal"]["nullable"] is True
            checks = {
                constraint["name"]
                for constraint in inspector.get_check_constraints("user_profiles")
            }
            assert "ck_user_profiles_nutrition_goal" in checks
            existing = connection.execute(text(
                "SELECT display_name, gender, birth_date, height_cm, diet_type, "
                "health_notes, intolerances, nutrition_goal FROM user_profiles WHERE user_id = :id"
            ), {"id": user_id}).mappings().one()
            assert existing["display_name"] == "Existing profile"
            assert existing["gender"] == "female"
            assert existing["birth_date"] == date(1990, 1, 2)
            assert existing["height_cm"] == Decimal("171.25")
            assert existing["diet_type"] == "vegetarian"
            assert existing["health_notes"] == "Synthetic note"
            assert existing["intolerances"] == "Synthetic intolerance"
            assert existing["nutrition_goal"] is None

        for goal in (None, "lose_weight", "maintain_weight", "gain_weight", "build_muscle", "balanced_nutrition"):
            with engine.begin() as connection:
                connection.execute(text(
                    "UPDATE user_profiles SET nutrition_goal = :goal WHERE user_id = :id"
                ), {"goal": goal, "id": user_id})
                assert connection.scalar(text(
                    "SELECT nutrition_goal FROM user_profiles WHERE user_id = :id"
                ), {"id": user_id}) == goal

        with pytest.raises(sa.exc.IntegrityError), engine.begin() as connection:
            connection.execute(text(
                "UPDATE user_profiles SET nutrition_goal = 'invalid' WHERE user_id = :id"
            ), {"id": user_id})
    finally:
        with engine.begin() as connection:
            if connection.scalar(text("SELECT to_regclass('public.users')")) is not None:
                connection.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        command.upgrade(config, "head")
        engine.dispose()
