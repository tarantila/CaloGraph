from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.services.provider_scheduler import ProviderSchedulerSupervisor


class FakeLease:
    def __init__(self) -> None:
        self.closed = threading.Event()
        self.valid = True

    def check(self) -> bool:
        return self.valid

    def close(self) -> None:
        self.closed.set()


class FakeEngine:
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self) -> None:
        self.disposed = False

    def dispose(self) -> None:
        self.disposed = True


def _configure_providers(monkeypatch, *, yazio: bool, withings: bool) -> None:
    monkeypatch.setattr(settings, "yazio_enabled", yazio)
    monkeypatch.setattr(settings, "yazio_scheduler_enabled", yazio)
    monkeypatch.setattr(settings, "yazio_scheduler_poll_seconds", 1)
    monkeypatch.setattr(settings, "withings_enabled", withings)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", withings)
    monkeypatch.setattr(settings, "withings_scheduler_poll_seconds", 1, raising=False)


def _supervisor(
    lease: FakeLease,
    *,
    yazio_runner,
    withings_runner,
    engine: FakeEngine | None = None,
    maintenance_runner=lambda: {},
) -> ProviderSchedulerSupervisor:
    return ProviderSchedulerSupervisor(
        database_url="postgresql+psycopg://scheduler-test",
        engine_factory=lambda: engine or FakeEngine(),
        leadership_factory=lambda _engine: lease,
        yazio_runner=yazio_runner,
        withings_runner=withings_runner,
        maintenance_runner=maintenance_runner,
        leader_retry_seconds=0.01,
        leadership_check_seconds=0.01,
    )


@pytest.mark.parametrize(
    ("yazio", "withings", "expected"),
    [
        (True, False, {"yazio"}),
        (False, True, {"withings"}),
        (True, True, {"yazio", "withings"}),
        (False, False, set()),
    ],
)
def test_provider_lanes_follow_independent_enablement(
    monkeypatch, yazio: bool, withings: bool, expected: set[str]
) -> None:
    _configure_providers(monkeypatch, yazio=yazio, withings=withings)
    lease = FakeLease()
    calls: set[str] = set()
    calls_lock = threading.Lock()

    def runner(name: str):
        def run(*, should_continue, between_connections):
            del between_connections
            if should_continue():
                with calls_lock:
                    calls.add(name)
            return (0, 0)

        return run

    supervisor = _supervisor(
        lease,
        yazio_runner=runner("yazio"),
        withings_runner=runner("withings"),
    )
    supervisor.start()
    try:
        deadline = time.monotonic() + 1
        while calls != expected and expected and time.monotonic() < deadline:
            time.sleep(0.005)
        if not expected:
            time.sleep(0.03)
        assert calls == expected
    finally:
        supervisor.stop()
        assert supervisor.join(timeout=1)
    assert lease.closed.is_set()



@pytest.mark.parametrize(("provider", "expected_delay"), [("yazio", 90), ("withings", 1)])
def test_provider_lanes_keep_provider_specific_inter_account_pacing(
    provider: str, expected_delay: int
) -> None:
    delays: list[float] = []

    class FakeCancellation:
        def is_set(self) -> bool:
            return False

        def wait(self, timeout: float) -> bool:
            delays.append(timeout)
            return True

    def runner(*, should_continue, between_connections):
        assert should_continue()
        between_connections()
        return 1, 1

    supervisor = ProviderSchedulerSupervisor(
        database_url="postgresql+psycopg://scheduler-test",
        engine_factory=FakeEngine,
        leadership_factory=lambda _engine: None,
    )
    supervisor._run_provider_lane(
        provider,
        runner,
        999,
        FakeLease(),
        FakeCancellation(),
    )

    assert delays == [expected_delay, 999]

def test_provider_failure_does_not_block_other_lane_or_log_provider_body(
    monkeypatch, caplog
) -> None:
    _configure_providers(monkeypatch, yazio=True, withings=True)
    lease = FakeLease()
    withings_ran = threading.Event()

    def fail_yazio(*, should_continue, between_connections):
        del should_continue, between_connections
        raise RuntimeError("private provider response body")

    def run_withings(*, should_continue, between_connections):
        del between_connections
        if should_continue():
            withings_ran.set()
        return (1, 1)

    supervisor = _supervisor(
        lease,
        yazio_runner=fail_yazio,
        withings_runner=run_withings,
    )
    with caplog.at_level(logging.WARNING, logger="app.services.provider_scheduler"):
        supervisor.start()
        try:
            assert withings_ran.wait(timeout=1)
        finally:
            supervisor.stop()
            assert supervisor.join(timeout=1)

    assert "provider_scheduler_provider_failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert "private provider response body" not in caplog.text


def test_shutdown_does_not_release_leadership_until_active_account_drains(monkeypatch) -> None:
    _configure_providers(monkeypatch, yazio=True, withings=False)
    lease = FakeLease()
    account_started = threading.Event()
    finish_account = threading.Event()

    def blocking_yazio(*, should_continue, between_connections):
        del between_connections
        assert should_continue()
        account_started.set()
        finish_account.wait(timeout=2)
        return (1, 1)

    supervisor = _supervisor(
        lease,
        yazio_runner=blocking_yazio,
        withings_runner=lambda **_kwargs: (0, 0),
    )
    supervisor.start()
    assert account_started.wait(timeout=1)
    supervisor.stop()
    assert not supervisor.join(timeout=0.02)
    assert not lease.closed.is_set()

    finish_account.set()
    assert supervisor.join(timeout=1)
    assert lease.closed.is_set()


def test_backend_lifespan_keeps_http_responsive_while_scheduler_runs(monkeypatch) -> None:
    import app.main as main

    scheduler_running = threading.Event()
    release_scheduler = threading.Event()
    scheduler_stopped = threading.Event()

    class BlockingScheduler:
        def start(self) -> None:
            def work() -> None:
                scheduler_running.set()
                release_scheduler.wait(timeout=2)

            self.worker = threading.Thread(target=work, daemon=True)
            self.worker.start()

        def stop(self) -> None:
            release_scheduler.set()
            scheduler_stopped.set()

        def join(self, timeout: float | None = None) -> bool:
            self.worker.join(timeout)
            return not self.worker.is_alive()

    scheduler = BlockingScheduler()
    monkeypatch.setattr(main, "ProviderSchedulerSupervisor", lambda: scheduler)

    with TestClient(main.app) as client:
        assert scheduler_running.wait(timeout=1)
        response = client.get("/health/live")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    assert scheduler_stopped.is_set()
    assert not scheduler.worker.is_alive()


def test_shutdown_stops_lane_after_provider_failure_and_leaves_no_worker_thread(monkeypatch) -> None:
    _configure_providers(monkeypatch, yazio=True, withings=True)
    lease = FakeLease()
    withings_ran = threading.Event()

    def fail_yazio(*, should_continue, between_connections):
        del should_continue, between_connections
        raise OSError("synthetic provider failure")

    def run_withings(*, should_continue, between_connections):
        del between_connections
        if should_continue():
            withings_ran.set()
        return (0, 0)

    supervisor = _supervisor(
        lease,
        yazio_runner=fail_yazio,
        withings_runner=run_withings,
    )
    supervisor.start()
    assert withings_ran.wait(timeout=1)
    supervisor.stop()
    assert supervisor.join(timeout=1)
    assert lease.closed.is_set()


def test_slow_provider_does_not_block_other_provider_or_maintenance(monkeypatch) -> None:
    _configure_providers(monkeypatch, yazio=True, withings=True)
    lease = FakeLease()
    started, release, withings, maintenance = (threading.Event() for _ in range(4))

    def slow(**_kwargs):
        started.set()
        assert release.wait(3)
        return 1, 1

    def fast(**_kwargs):
        assert started.wait(1)
        withings.set()
        return 1, 1

    def cleanup():
        assert started.wait(1)
        maintenance.set()
        return {}

    supervisor = _supervisor(lease, yazio_runner=slow, withings_runner=fast,
                             maintenance_runner=cleanup)
    supervisor.start()
    try:
        assert withings.wait(2)
        assert maintenance.wait(2)
        assert not lease.closed.is_set()
    finally:
        supervisor.stop()
        release.set()
        assert supervisor.join(2)


def test_maintenance_runs_with_both_providers_disabled(monkeypatch) -> None:
    _configure_providers(monkeypatch, yazio=False, withings=False)
    cleaned = threading.Event()
    lease = FakeLease()

    def unexpected(**_kwargs):
        pytest.fail("disabled provider ran")

    def cleanup():
        cleaned.set()
        return {}

    supervisor = _supervisor(lease, yazio_runner=unexpected, withings_runner=unexpected,
                             maintenance_runner=cleanup)
    supervisor.start()
    try:
        assert cleaned.wait(2)
    finally:
        supervisor.stop()
        assert supervisor.join(2)


def test_housekeeping_persists_cadence_and_purges_expired_recovery_token(db, user, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    from app.models import AccountRecoveryToken, SchedulerMaintenanceState
    from app.services.provider_scheduler import run_scheduler_housekeeping

    _configure_providers(monkeypatch, yazio=False, withings=False)
    expired = AccountRecoveryToken(user_id=user.id, token_hash="e" * 64,
                                   created_at=datetime(2000, 1, 1, tzinfo=UTC),
                                   expires_at=datetime(2000, 1, 2, tzinfo=UTC))
    db.add(expired)
    db.commit()
    identifier = expired.id
    result = run_scheduler_housekeeping()
    assert set(result) == {"rate_limit_buckets", "recovery_tokens", "sessions",
                           "webauthn_challenges", "security_audit_events"}
    assert result["recovery_tokens"] == 1
    db.expire_all()
    assert db.get(AccountRecoveryToken, identifier) is None
    # A new DB session (as used after a leader change) sees the persisted gate.
    assert run_scheduler_housekeeping() == {}
    state = db.get(SchedulerMaintenanceState, "security")
    assert state is not None
    state.next_run_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    assert run_scheduler_housekeeping().keys() == result.keys()


def test_housekeeping_failure_rolls_back_cadence_for_retry(db, monkeypatch) -> None:
    from app.models import SchedulerMaintenanceState
    from app.services import provider_scheduler

    original = provider_scheduler.purge_expired_sessions

    def fail(_db, **_kwargs):
        raise RuntimeError("synthetic cleanup failure")

    monkeypatch.setattr(provider_scheduler, "purge_expired_sessions", fail)
    with pytest.raises(RuntimeError, match="synthetic cleanup failure"):
        provider_scheduler.run_scheduler_housekeeping()
    assert db.get(SchedulerMaintenanceState, "security") is None
    monkeypatch.setattr(provider_scheduler, "purge_expired_sessions", original)
    assert provider_scheduler.run_scheduler_housekeeping()
