"""PostgreSQL session advisory lock regression tests."""

import os

import pytest

from app.database import engine
from app.services.withings_scheduler_supervisor import acquire_scheduler_leadership

POSTGRES_TESTS_ENABLED = (
    os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") == "1"
    and bool(os.environ.get("CALOGRAPH_POSTGRES_TEST_URL"))
)


@pytest.mark.skipif(not POSTGRES_TESTS_ENABLED, reason="isolated PostgreSQL tests not enabled")
def test_only_one_leader_and_invalidated_connection_cannot_retain_leadership() -> None:
    assert engine.dialect.name == "postgresql"
    leader = acquire_scheduler_leadership(engine)
    assert leader is not None
    try:
        assert leader.check()
        assert acquire_scheduler_leadership(engine) is None
        leader._connection.invalidate()
        assert not leader.check()
    finally:
        leader.close()
    successor = acquire_scheduler_leadership(engine)
    assert successor is not None
    try:
        assert successor.check()
    finally:
        successor.close()


def test_populated_routing_initialization_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    if not POSTGRES_TESTS_ENABLED:
        pytest.skip("isolated PostgreSQL tests not enabled")
    from datetime import UTC, datetime
    from uuid import uuid4

    import sqlalchemy as sa
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    from alembic import command
    from app.config import settings
    from app.models import User

    base_url = make_url(os.environ["CALOGRAPH_POSTGRES_TEST_URL"])
    schema = f"routing_init_{uuid4().hex}"
    admin = sa.create_engine(base_url, hide_parameters=True)
    with admin.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    schema_url = base_url.update_query_dict({"options": f"-csearch_path={schema}"})
    isolated = sa.create_engine(schema_url, hide_parameters=True)
    try:
        monkeypatch.setattr(settings, "database_url", schema_url.render_as_string(hide_password=False).replace("%", "%%"))
        config = Config("alembic.ini")
        command.upgrade(config, "20261220_0069")
        metadata = sa.MetaData()
        connections = sa.Table("ai_provider_connections", metadata, autoload_with=isolated)
        roots = sa.Table("ai_routing_configurations", metadata, autoload_with=isolated)
        entries = sa.Table("ai_routing_entries", metadata, autoload_with=isolated)
        owner, routed, draft, legacy, disabled = (uuid4() for _ in range(5))
        now = datetime.now(UTC)
        with isolated.begin() as connection:
            connection.execute(User.__table__.insert().values(
                id=owner, username=f"synthetic-{owner}", password_hash="synthetic",
            ))
            connection.execute(connections.insert(), [
                {"user_id": owner, "id": identifier, "label": "Synthetic", "provider_kind": "openai_api",
                 "model_id": None if identifier == draft else "synthetic",
                 "enabled": identifier not in (draft, disabled), "timeout_seconds": 60, "configuration_version": 1,
                 "created_at": now, "updated_at": now}
                for identifier in (routed, draft, legacy, disabled)
            ])
            connection.execute(roots.insert().values(user_id=owner, configuration_version=1, updated_at=now))
            connection.execute(entries.insert().values(user_id=owner, connection_id=routed, position=0, enabled=False))
        command.upgrade(config, "20261222_0070")
        with isolated.connect() as connection:
            initialized = dict(connection.execute(sa.text(
                "SELECT id, routing_initialized FROM ai_provider_connections"
            )).all())
            assert initialized == {routed: True, draft: False, legacy: True, disabled: True}
            assert connection.scalar(sa.text("SELECT enabled FROM ai_routing_entries")) is False
        command.downgrade(config, "20261220_0069")
        with isolated.connect() as connection:
            assert "routing_initialized" not in {
                column["name"] for column in sa.inspect(connection).get_columns("ai_provider_connections")
            }
    finally:
        isolated.dispose()
        with admin.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
