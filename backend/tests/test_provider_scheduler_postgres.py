from __future__ import annotations

import multiprocessing
import os
import threading
import time
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine

from app.config import settings
from app.services.provider_scheduler import (
    ProviderSchedulerSupervisor,
    acquire_scheduler_leadership,
)


def _require_isolated_postgres_url() -> str:
    url = os.environ.get("CALOGRAPH_POSTGRES_TEST_URL")
    if not url:
        pytest.skip("isolated PostgreSQL test URL is not configured")
    if os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") != "1":
        pytest.skip("explicit PostgreSQL test opt-in is not configured")
    database = urlsplit(url).path.lstrip("/")
    if not database.endswith("_test"):
        pytest.fail("scheduler leadership tests require a database name ending in _test")
    return url


def _hold_scheduler_lock_until_terminated(database_url: str, ready) -> None:
    engine = create_engine(database_url, pool_size=1, max_overflow=0)
    leadership = acquire_scheduler_leadership(engine)
    ready.put(leadership is not None)
    if leadership is None:
        engine.dispose()
        return
    while True:
        time.sleep(0.1)


def test_scheduler_workers_share_one_postgresql_leader_and_drain_before_handover(
    monkeypatch,
) -> None:
    database_url = _require_isolated_postgres_url()
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_scheduler_enabled", True)
    monkeypatch.setattr(settings, "yazio_scheduler_poll_seconds", 10)
    monkeypatch.setattr(settings, "withings_enabled", False)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", False)

    active = 0
    max_active = 0
    call_count = 0
    state_lock = threading.Lock()
    account_started = threading.Event()
    finish_account = threading.Event()

    def runner(*, should_continue, between_connections):
        nonlocal active, max_active, call_count
        del between_connections
        if not should_continue():
            return (0, 0)
        with state_lock:
            active += 1
            call_count += 1
            max_active = max(max_active, active)
        account_started.set()
        finish_account.wait(timeout=5)
        with state_lock:
            active -= 1
        return (1, 1)

    supervisors = [
        ProviderSchedulerSupervisor(
            database_url=database_url,
            yazio_runner=runner,
            withings_runner=lambda **_kwargs: (0, 0),
            maintenance_runner=lambda: {},
            leader_retry_seconds=0.02,
            leadership_check_seconds=0.01,
        )
        for _ in range(2)
    ]
    for supervisor in supervisors:
        supervisor.start()
    try:
        assert account_started.wait(timeout=10)
        time.sleep(0.1)
        with state_lock:
            assert call_count == 1
            assert max_active == 1
    finally:
        for supervisor in supervisors:
            supervisor.stop()
        finish_account.set()
        for supervisor in supervisors:
            assert supervisor.join(timeout=10)

    with state_lock:
        assert active == 0
        assert max_active == 1


def test_postgresql_leader_process_death_releases_lock_for_takeover() -> None:
    database_url = _require_isolated_postgres_url()
    context = multiprocessing.get_context("spawn")
    ready = context.Queue()
    process = context.Process(
        target=_hold_scheduler_lock_until_terminated,
        args=(database_url, ready),
    )
    engine = create_engine(database_url, pool_size=1, max_overflow=0)
    process.start()
    try:
        assert ready.get(timeout=15) is True
        assert acquire_scheduler_leadership(engine) is None
        process.terminate()
        process.join(timeout=15)
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        assert not process.is_alive()

        # PostgreSQL may observe a closed TCP session just after the child exits.
        deadline = time.monotonic() + 5
        leadership = acquire_scheduler_leadership(engine)
        while leadership is None and time.monotonic() < deadline:
            time.sleep(0.01)
            leadership = acquire_scheduler_leadership(engine)
        assert leadership is not None
        leadership.close()
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout=5)
        engine.dispose()
        ready.close()
        ready.join_thread()


def test_concurrent_security_cleanup_commits_one_interval(monkeypatch) -> None:
    _require_isolated_postgres_url()
    from app.services.provider_scheduler import run_scheduler_housekeeping

    monkeypatch.setattr(settings, "yazio_enabled", False)
    monkeypatch.setattr(settings, "withings_enabled", False)
    gate = threading.Barrier(2)
    results = []
    errors = []

    def run():
        try:
            gate.wait(timeout=5)
            results.append(run_scheduler_housekeeping())
        except Exception as exc:
            errors.append(exc)

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
        assert not worker.is_alive()
    assert not errors
    assert len(results) == 2
    assert sum(bool(result) for result in results) == 1
    assert run_scheduler_housekeeping() == {}


def test_cleanup_lock_survives_earlier_purge_until_final_commit(monkeypatch) -> None:
    _require_isolated_postgres_url()
    from app.services import provider_scheduler

    entered, finish = threading.Event(), threading.Event()
    original = provider_scheduler.purge_expired_sessions
    errors = []

    def blocked(db, **kwargs):
        entered.set()
        assert finish.wait(5)
        return original(db, **kwargs)

    def run():
        try:
            provider_scheduler.run_scheduler_housekeeping()
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(provider_scheduler, "purge_expired_sessions", blocked)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(3)
        assert provider_scheduler.run_scheduler_housekeeping() == {}
    finally:
        finish.set()
        worker.join(5)
    assert not worker.is_alive()
    assert not errors
    assert provider_scheduler.run_scheduler_housekeeping() == {}


def test_scheduler_takeover_health_requires_leader_and_completed_maintenance() -> None:
    database_url = _require_isolated_postgres_url()
    from app.scheduler_healthcheck import scheduler_ready
    from app.services.provider_scheduler import run_scheduler_housekeeping

    engine = create_engine(database_url, pool_size=2, max_overflow=0)
    leader = acquire_scheduler_leadership(engine)
    assert leader is not None
    try:
        with engine.connect() as connection:
            assert not scheduler_ready(connection)
        run_scheduler_housekeeping()
        with engine.connect() as connection:
            assert scheduler_ready(connection)
        leader.close()
        with engine.connect() as connection:
            assert not scheduler_ready(connection)
    finally:
        leader.close()
        engine.dispose()


def test_takeover_health_ignores_leaders_in_other_databases() -> None:
    database_url = _require_isolated_postgres_url()
    from uuid import uuid4

    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from app.scheduler_healthcheck import scheduler_ready
    from app.services.provider_scheduler import run_scheduler_housekeeping

    database = f"scheduler_health_{uuid4().hex}_test"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database}"'))
    other = create_engine(make_url(database_url).set(database=database))
    local = create_engine(database_url)
    foreign_leader = local_leader = None
    try:
        foreign_leader = acquire_scheduler_leadership(other)
        assert foreign_leader is not None
        run_scheduler_housekeeping()
        with local.connect() as connection:
            assert not scheduler_ready(connection)
        local_leader = acquire_scheduler_leadership(local)
        assert local_leader is not None
        with local.connect() as connection:
            assert scheduler_ready(connection)
    finally:
        if foreign_leader is not None:
            foreign_leader.close()
        if local_leader is not None:
            local_leader.close()
        other.dispose()
        local.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database}"'))
        admin.dispose()


def test_terminated_leader_session_cannot_continue_after_reconnection() -> None:
    database_url = _require_isolated_postgres_url()
    from sqlalchemy import text

    engine = create_engine(database_url, pool_size=2, max_overflow=0)
    leader = acquire_scheduler_leadership(engine)
    assert leader is not None
    try:
        with engine.begin() as connection:
            assert connection.scalar(text("SELECT pg_terminate_backend(:pid)"),
                                     {"pid": leader._backend_pid})
        assert not leader.check()
        assert not leader.check()
        successor = acquire_scheduler_leadership(engine)
        assert successor is not None
        try:
            assert successor.check()
        finally:
            successor.close()
    finally:
        leader.close()
        engine.dispose()
