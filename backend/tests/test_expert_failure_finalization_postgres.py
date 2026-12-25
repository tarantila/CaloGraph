"""Opt-in PostgreSQL coverage for expert failure lock admission."""

import os

import pytest
from sqlalchemy.orm import Session

from app.database import engine
from app.expert import runs
from app.models import User
from tests import test_expert_runs as expert_runs

POSTGRES_TESTS_ENABLED = (
    os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") == "1"
    and bool(os.environ.get("CALOGRAPH_POSTGRES_TEST_URL"))
)
pytestmark = pytest.mark.skipif(
    not POSTGRES_TESTS_ENABLED,
    reason="isolated PostgreSQL integration tests are not explicitly enabled",
)


@pytest.fixture(autouse=True)
def enable_expert_log_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    # Earlier migration tests run Alembic's fileConfig in this process, which
    # disables existing application loggers. Restore this logger only for the
    # test; caplog.set_level alone does not reset its disabled flag.
    monkeypatch.setattr(runs.logger, "disabled", False)


def test_failure_retries_after_exclusive_owner_lock(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert engine.dialect.name == "postgresql"
    expert_runs.test_failure_finalizes_after_transient_exclusive_owner_operation(
        db, user, monkeypatch, caplog, routed=True,
    )


def test_failure_lock_wait_is_bounded_without_open_sessions(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert engine.dialect.name == "postgresql"
    expert_runs.test_failure_lock_admission_is_bounded_and_closes_sessions(
        db, user, monkeypatch, caplog, advance_clock=True,
    )


def test_failure_does_not_override_cancellation_after_lock_wait(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    assert engine.dialect.name == "postgresql"
    expert_runs.test_failure_rechecks_run_and_account_after_lock_wait(
        db, user, monkeypatch, caplog, change="cancel",
    )
