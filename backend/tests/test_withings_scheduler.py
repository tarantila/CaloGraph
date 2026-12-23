"""Scheduled Withings work uses the canonical sync and the account lock."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import User, WithingsConnection
from app.services.user_operation_lock import UserOperationBusy
from app.services.withings_scheduler import run_due_withings_syncs
from app.withings.constants import WITHINGS_REQUIRED_SCOPES


def _connection(db: Session, owner: User, **overrides) -> WithingsConnection:
    values = {
        "user_id": owner.id, "state": "active", "client_id": "synthetic",
        "encrypted_client_secret": b"synthetic", "encrypted_access_token": b"synthetic",
        "encrypted_refresh_token": b"synthetic", "granted_scopes": list(WITHINGS_REQUIRED_SCOPES),
        **overrides,
    }
    connection = WithingsConnection(**values)
    db.add(connection)
    db.commit()
    return connection


def test_scheduler_kill_switch_never_opens_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "withings_enabled", False)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", True)
    def unexpected():
        raise AssertionError("database must not be used")
    assert run_due_withings_syncs(session_factory=unexpected) == (0, 0)
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", False)
    assert run_due_withings_syncs(session_factory=unexpected) == (0, 0)


def test_due_accounts_use_local_days_interval_and_isolate_failures(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", True)
    monkeypatch.setattr(settings, "withings_sync_interval_hours", 24)
    monkeypatch.setattr(settings, "withings_sync_days", 7)
    now = datetime(2026, 12, 21, 23, 30, tzinfo=UTC)
    other = User(username="synthetic-withings-other", password_hash="synthetic", timezone="America/Los_Angeles")
    recent = User(username="synthetic-withings-recent", password_hash="synthetic")
    revoked = User(username="synthetic-withings-revoked", password_hash="synthetic")
    incomplete = User(username="synthetic-withings-incomplete", password_hash="synthetic")
    db.add_all([other, recent, revoked, incomplete])
    db.commit()
    _connection(db, user, last_attempt_at=now - timedelta(hours=24))
    _connection(db, other)
    _connection(db, recent, last_attempt_at=now - timedelta(hours=23, minutes=59))
    _connection(db, revoked, state="reauth_required")
    _connection(db, incomplete, encrypted_refresh_token=None)
    calls = []

    class Service:
        def sync(self, **kwargs):
            calls.append((kwargs["user_id"], kwargs["requested_start"], kwargs["requested_end"], kwargs["_operation_locked"]))
            if kwargs["user_id"] == user.id:
                raise RuntimeError("private provider content")
            return SimpleNamespace(status="partial")

    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)
    assert run_due_withings_syncs(
        session_factory=factory, sync_service=Service(), now=now, between_connections=lambda: None,
    ) == (2, 0)
    assert set(calls) == {
        (user.id, datetime(2026, 12, 16).date(), datetime(2026, 12, 22).date(), True),
        (other.id, datetime(2026, 12, 15).date(), datetime(2026, 12, 21).date(), True),
    }
    assert run_due_withings_syncs(
        session_factory=factory, sync_service=Service(), now=now + timedelta(hours=23),
        between_connections=lambda: None,
    ) == (1, 0)  # Only the previously recent account is now due.
    assert len(calls) == 3


def test_busy_account_and_shutdown_do_not_start_sync(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", True)
    connection = _connection(db, user)
    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)

    @contextmanager
    def busy(*args):
        raise UserOperationBusy
        yield

    monkeypatch.setattr("app.services.withings_scheduler.exclusive_user_lifecycle_operation", busy)
    assert run_due_withings_syncs(session_factory=factory) == (0, 0)
    db.refresh(connection)
    assert connection.last_attempt_at is None
    assert run_due_withings_syncs(session_factory=factory, should_continue=lambda: False) == (0, 0)
