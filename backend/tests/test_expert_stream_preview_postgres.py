"""Migration and compare-and-set checks for the disposable PostgreSQL database."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy import event, select, text

from alembic import command
from app.database import Base, SessionLocal, engine
from app.expert.run_preview import RunPreview, clear_run_preview
from app.models import ExpertRun
from tests.test_expert_runs import _plan_connection, _queue_for_connection

ENABLED = (
    os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") == "1"
    and bool(os.environ.get("CALOGRAPH_POSTGRES_TEST_URL"))
)
pytestmark = pytest.mark.skipif(not ENABLED, reason="isolated PostgreSQL tests are not enabled")


def test_preview_migration_fresh_upgrade_existing_row_and_downgrade_guard():
    assert engine.dialect.name == "postgresql"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", os.environ["CALOGRAPH_POSTGRES_TEST_URL"])
    owner_id, conversation_id, run_id, connection_id, consent_id = (uuid4() for _ in range(5))
    now = datetime.now(UTC)
    # The test fixture has already checked the opt-in and disposable database URL.
    Base.metadata.drop_all(engine)
    command.stamp(config, "base")
    command.upgrade(config, "head")
    command.downgrade(config, "20261209_0068")
    try:
        with engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO users (id, username, password_hash, language, timezone, week_starts_on, "
                "preferred_weight_unit, raw_payload_retention_days, is_active, is_admin, created_at, updated_at) "
                "VALUES (:id, :username, 'synthetic-hash', 'de', 'Europe/Berlin', 1, 'kg', 0, true, false, :now, :now)"
            ), {"id": owner_id, "username": f"preview-migration-{uuid4()}", "now": now})
            connection.execute(text(
                "INSERT INTO expert_conversations (user_id, id, mode, created_at, updated_at) "
                "VALUES (:owner, :id, 'chat', :now, :now)"
            ), {"owner": owner_id, "id": conversation_id, "now": now})
            connection.execute(text(
                "INSERT INTO expert_runs (user_id, id, conversation_id, request_hash, kind, message, "
                "connection_id, connection_version, preferences_version, consent_id, provider_kind, model_id, state, created_at) "
                "VALUES (:owner, :id, :conversation, :hash, 'chat', 'synthetic', :connection, 1, 1, :consent, "
                "'chatgpt_plan', 'synthetic-model', 'succeeded', :now)"
            ), {"owner": owner_id, "id": run_id, "conversation": conversation_id, "hash": "a" * 64,
                "connection": connection_id, "consent": consent_id, "now": now})
        command.upgrade(config, "head")
        with engine.begin() as connection:
            assert connection.execute(text(
                "SELECT preview_text, preview_version, preview_epoch FROM expert_runs WHERE user_id=:owner AND id=:run"
            ), {"owner": owner_id, "run": run_id}).one() == (None, 0, None)
            connection.execute(text(
                "UPDATE expert_runs SET preview_text='synthetic', preview_epoch=:epoch WHERE user_id=:owner AND id=:run"
            ), {"owner": owner_id, "run": run_id, "epoch": uuid4()})
        with pytest.raises(RuntimeError, match="Clear active expert response previews"):
            command.downgrade(config, "20261209_0068")
        with engine.begin() as connection:
            connection.execute(text(
                "UPDATE expert_runs SET preview_text=NULL, preview_epoch=NULL WHERE user_id=:owner AND id=:run"
            ), {"owner": owner_id, "run": run_id})
        command.downgrade(config, "20261209_0068")
        with engine.connect() as connection:
            columns = {column["name"] for column in sa.inspect(connection).get_columns("expert_runs")}
            assert not {"preview_text", "preview_version", "preview_epoch"} & columns
    finally:
        command.upgrade(config, "head")


def test_preview_write_rechecks_epoch_and_state_after_waiting_for_row_lock(db, user):
    assert engine.dialect.name == "postgresql"
    owner_id = user.id
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    row = db.get(ExpertRun, (owner_id, run_id))
    assert row is not None
    row.state = "running"
    db.commit()
    writer = RunPreview(owner_id, run_id).begin()
    assert writer is not None
    writer.publish("First")
    waiting = Event()

    def before_execute(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("UPDATE expert_runs SET") and "preview_text" in statement:
            waiting.set()

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        with SessionLocal() as session, ThreadPoolExecutor(max_workers=1) as pool:
            locked = session.scalar(select(ExpertRun).where(
                ExpertRun.user_id == owner_id, ExpertRun.id == run_id,
            ).with_for_update())
            assert locked is not None
            late = pool.submit(writer.publish, "Late")
            try:
                assert waiting.wait(10)
                locked.state = "cancelled"
                clear_run_preview(locked)
                session.commit()
            finally:
                session.rollback()
            late.result(timeout=10)
        db.expire_all()
        result = db.get(ExpertRun, (owner_id, run_id))
        assert result is not None and result.state == "cancelled"
        assert result.preview_text is None and result.preview_epoch is None
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
