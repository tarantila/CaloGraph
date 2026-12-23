"""PostgreSQL-led, lifespan-owned Withings scheduling."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Protocol

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.url import make_url

from app.config import settings
from app.services.user_operation_lock import advisory_lock_id
from app.services.withings_scheduler import run_due_withings_syncs

LOGGER = logging.getLogger(__name__)
WITHINGS_SCHEDULER_LOCK_ID = advisory_lock_id("withings-scheduler", "singleton")


class _Leadership(Protocol):
    def check(self) -> bool: ...

    def close(self) -> None: ...


def _create_scheduler_engine(database_url: str) -> Engine:
    # The leader connection must never be returned to the request pool.
    return create_engine(
        database_url, pool_size=1, max_overflow=0, pool_timeout=5,
        pool_pre_ping=False, hide_parameters=True,
    )


class SchedulerLeadership:
    """Own a PostgreSQL session-level advisory lock on one dedicated connection."""

    def __init__(self, connection: Connection, lock_id: int) -> None:
        self._connection = connection
        self._lock_id = lock_id
        self._backend_pid = connection.scalar(text("SELECT pg_backend_pid()"))
        connection.commit()
        self._guard = threading.Lock()
        self._lost = False
        self._closed = False

    def check(self) -> bool:
        with self._guard:
            if self._lost or self._closed:
                return False
            try:
                # A SQLAlchemy connection can reconnect after invalidation.
                # A new PostgreSQL session does not own the original lock.
                unsigned = self._lock_id & ((1 << 64) - 1)
                owned = self._connection.scalar(text("""
                    SELECT pg_backend_pid() = :pid AND EXISTS (
                        SELECT 1 FROM pg_locks
                        WHERE locktype = 'advisory' AND pid = pg_backend_pid()
                          AND classid::bigint = :high AND objid::bigint = :low
                          AND objsubid = 1 AND granted
                    )
                """), {"pid": self._backend_pid, "high": unsigned >> 32, "low": unsigned & 0xFFFFFFFF})
                if not owned:
                    self._lost = True
                    self._invalidate_connection()
                    LOGGER.warning("withings_scheduler_leadership_lost")
                    return False
                self._connection.commit()
            except Exception as exc:
                self._lost = True
                self._invalidate_connection()
                LOGGER.warning(
                    "withings_scheduler_leadership_lost error_type=%s",
                    type(exc).__name__,
                )
                return False
            return True

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            if not self._lost:
                try:
                    released = bool(
                        self._connection.scalar(
                            text("SELECT pg_advisory_unlock(:lock_id)"),
                            {"lock_id": self._lock_id},
                        )
                    )
                    self._connection.commit()
                    if not released:
                        self._lost = True
                        self._invalidate_connection()
                        LOGGER.warning("withings_scheduler_leadership_unlock_missing")
                except Exception as exc:
                    self._lost = True
                    self._invalidate_connection()
                    LOGGER.warning(
                        "withings_scheduler_leadership_release_failed error_type=%s",
                        type(exc).__name__,
                    )
            else:
                self._invalidate_connection()
            try:
                self._connection.close()
            except Exception as exc:
                LOGGER.warning(
                    "withings_scheduler_leadership_connection_close_failed error_type=%s",
                    type(exc).__name__,
                )

    def _invalidate_connection(self) -> None:
        with suppress(Exception):
            self._connection.invalidate()


def acquire_scheduler_leadership(engine: Engine) -> SchedulerLeadership | None:
    """Try one database-scoped lock; a returned handle owns its checked-out session."""
    connection = engine.connect()
    try:
        acquired = bool(
            connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": WITHINGS_SCHEDULER_LOCK_ID},
            )
        )
        connection.commit()
        if not acquired:
            connection.close()
            return None
        return SchedulerLeadership(connection, WITHINGS_SCHEDULER_LOCK_ID)
    except Exception:
        try:
            connection.invalidate()
        finally:
            connection.close()
        raise


class WithingsSchedulerSupervisor:
    """One local supervisor per worker, with one PostgreSQL leader per database."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        engine_factory: Callable[[], Engine] | None = None,
        leadership_factory: Callable[[Engine], _Leadership | None] = acquire_scheduler_leadership,
        runner: Callable[..., tuple[int, int]] = run_due_withings_syncs,
        retry_seconds: float = 5,
        check_seconds: float = 1,
    ) -> None:
        self._database_url = database_url or settings.database_url
        self._engine_factory = engine_factory or (
            lambda: _create_scheduler_engine(self._database_url)
        )
        self._leadership_factory = leadership_factory
        self._runner = runner
        self._retry_seconds = retry_seconds
        self._check_seconds = check_seconds
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._epoch: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None or not settings.withings_enabled or not settings.withings_scheduler_enabled:
            return
        try:
            if make_url(self._database_url).get_backend_name() != "postgresql":
                LOGGER.info("withings_scheduler_not_started reason=postgresql_required")
                return
            self._thread = threading.Thread(
                target=self._run, name="calograph-withings-supervisor", daemon=True,
            )
            self._thread.start()
        except Exception as exc:
            self._thread = None
            LOGGER.warning("withings_scheduler_start_failed error_type=%s", type(exc).__name__)

    def stop(self) -> None:
        self._stop.set()
        with self._guard:
            if self._epoch is not None:
                self._epoch.set()

    def join(self, timeout: float | None = None) -> bool:
        if self._thread is None:
            return True
        if self._thread is threading.current_thread():
            return False
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _run(self) -> None:
        engine: Engine | None = None
        try:
            engine = self._engine_factory()
            if engine.dialect.name != "postgresql":
                return
            while not self._stop.is_set():
                leadership: _Leadership | None = None
                try:
                    leadership = self._leadership_factory(engine)
                    if leadership is not None:
                        epoch = threading.Event()
                        with self._guard:
                            self._epoch = epoch
                            if self._stop.is_set():
                                epoch.set()
                        self._serve(leadership, epoch)
                except Exception as exc:
                    LOGGER.warning("withings_scheduler_iteration_failed error_type=%s", type(exc).__name__)
                finally:
                    if leadership is not None:
                        leadership.close()
                    with self._guard:
                        self._epoch = None
                self._stop.wait(self._retry_seconds)
        except Exception as exc:
            LOGGER.warning("withings_scheduler_failed error_type=%s", type(exc).__name__)
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception as exc:
                    LOGGER.warning("withings_scheduler_dispose_failed error_type=%s", type(exc).__name__)

    def _serve(self, leadership: _Leadership, epoch: threading.Event) -> None:
        def should_continue() -> bool:
            if self._stop.is_set() or epoch.is_set():
                return False
            if not leadership.check():
                epoch.set()
                return False
            return not self._stop.is_set() and not epoch.is_set()

        def run_lane() -> None:
            while should_continue():
                try:
                    attempted, succeeded = self._runner(
                        should_continue=should_continue,
                        between_connections=lambda: epoch.wait(1),
                    )
                    if attempted:
                        LOGGER.info("withings_scheduler_cycle attempted=%s succeeded=%s", attempted, succeeded)
                except Exception as exc:
                    LOGGER.warning("withings_scheduler_cycle_failed error_type=%s", type(exc).__name__)
                if epoch.wait(settings.withings_scheduler_poll_seconds):
                    return

        lane = threading.Thread(target=run_lane, name="calograph-withings-sync", daemon=True)
        lane.start()
        try:
            while should_continue():
                if self._stop.wait(self._check_seconds):
                    break
        finally:
            epoch.set()
            # A started canonical sync completes its domain commits before
            # leadership is released. Account locks protect work during DB loss.
            lane.join()
