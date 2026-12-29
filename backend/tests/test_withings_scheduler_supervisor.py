"""Supervisor ownership, loss, and shutdown without provider traffic."""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.config import settings
from app.services.provider_scheduler import ProviderSchedulerSupervisor


def test_workers_share_leadership_and_reacquire_after_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "yazio_enabled", False)
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "withings_scheduler_enabled", True)
    monkeypatch.setattr(settings, "withings_scheduler_poll_seconds", 60)
    gate = threading.Lock()
    started = threading.Event()
    lost = threading.Event()
    reacquired = threading.Event()
    guard = threading.Lock()
    counts = {"active": 0, "max": 0, "acquired": 0, "runs": 0}

    class Leadership:
        def __init__(self, number: int) -> None:
            self.number = number

        def check(self) -> bool:
            return self.number != 1 or not lost.is_set()

        def close(self) -> None:
            with guard:
                counts["active"] -= 1
            gate.release()

    def acquire(_engine):
        if not gate.acquire(blocking=False):
            return None
        with guard:
            counts["active"] += 1
            counts["max"] = max(counts["max"], counts["active"])
            counts["acquired"] += 1
            return Leadership(counts["acquired"])

    def runner(**kwargs):
        assert kwargs["should_continue"]()
        with guard:
            counts["runs"] += 1
            (started if counts["runs"] == 1 else reacquired).set()
        return 0, 0

    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), dispose=Mock())
    supervisors = [ProviderSchedulerSupervisor(
        database_url="postgresql://localhost/synthetic_test", engine_factory=lambda: engine,
        leadership_factory=acquire, withings_runner=runner, maintenance_runner=lambda: {}, leader_retry_seconds=0.01, leadership_check_seconds=0.01,
    ) for _ in range(2)]
    try:
        for supervisor in supervisors:
            supervisor.start()
        assert started.wait(3)
        lost.set()
        assert reacquired.wait(3)
    finally:
        for supervisor in supervisors:
            supervisor.stop()
        assert all(supervisor.join(3) for supervisor in supervisors)
    assert counts["max"] == 1 and counts["active"] == 0
    assert counts["acquired"] >= 2


def test_disabled_and_shutdown_do_not_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "yazio_enabled", False)
    monkeypatch.setattr(settings, "withings_enabled", False)
    engine_factory = Mock()
    runner = Mock()
    supervisor = ProviderSchedulerSupervisor(
        database_url="postgresql://localhost/synthetic_test", engine_factory=engine_factory,
        withings_runner=runner, maintenance_runner=lambda: {},
    )
    supervisor.start()
    supervisor.stop()
    assert supervisor.join(1)
    runner.assert_not_called()
