"""Verify backend readiness and scheduler takeover without contacting providers."""

import sys
import time

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.config import settings
from app.healthcheck import check_liveness
from app.services.provider_scheduler import SCHEDULER_LOCK_ID, _create_scheduler_engine


def scheduler_ready(connection: Connection) -> bool:
    unsigned = SCHEDULER_LOCK_ID & ((1 << 64) - 1)
    return bool(connection.scalar(text("""
        SELECT (
            SELECT count(*) = 1 FROM pg_locks
            WHERE locktype = 'advisory' AND granted AND objsubid = 1
              AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND classid::bigint = :high AND objid::bigint = :low
        ) AND EXISTS (
            SELECT 1 FROM scheduler_maintenance_state
            WHERE name = 'security' AND next_run_at > clock_timestamp()
        )
    """), {"high": unsigned >> 32, "low": unsigned & 0xFFFFFFFF}))


def check_transition(timeout_seconds: float = 30) -> None:
    engine = _create_scheduler_engine(settings.database_url)
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            try:
                check_liveness(settings.calograph_public_url,
                               backend_url="http://127.0.0.1:8000/health/ready")
                with engine.connect() as connection:
                    if scheduler_ready(connection):
                        return
            except Exception:
                # Do not expose connection URLs, proxy credentials, or SQL parameters.
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("Backend readiness or scheduler takeover check failed")
            time.sleep(1)
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        check_transition()
    except Exception:
        print("Backend readiness or scheduler takeover check failed", file=sys.stderr)
        raise SystemExit(1) from None
