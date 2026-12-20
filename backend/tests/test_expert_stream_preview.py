"""Exercise the durable preview through the run worker and owner-scoped API."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.stream_preview as stream_preview
import app.ai.subscription_generation as one_shot
import app.ai.subscription_tools as native_tools
import app.expert.runs as runs
from app.database import SessionLocal
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.run_preview import RunPreview
from app.models import ExpertRun, User
from app.services.user_lifecycle import _apply_deactivation
from app.services.user_operation_lock import exclusive_user_lifecycle_operation
from tests.test_ai_connections import login
from tests.test_ai_stream_preview import beginning, delta
from tests.test_ai_subscription_generation import _message, _sse, _terminal_event
from tests.test_ai_subscription_tools import _call_item
from tests.test_expert_runs import _context, _plan_connection, _queue_for_connection


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("outcome", ["success", "cancel", "invalid_evidence", "delete", "deactivate"])
def test_worker_publishes_only_live_owner_scoped_preview(
    db: Session, user: User, client, monkeypatch, native: bool, outcome: str,
):
    owner_id = user.id
    if not native:
        ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
            data_domains=("profile",), include_meal_names=False,
        ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    row = db.get(ExpertRun, (owner_id, run_id))
    assert row is not None
    conversation_id = row.conversation_id
    login(client)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_kw: SimpleNamespace(build=lambda _p: _context()))
    ticks = iter(range(10000))
    monkeypatch.setattr(stream_preview, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 2))
    sent: list[dict] = []
    observed: list[dict] = []
    raw = json.dumps({
        "text": "First synthetic answer.", "presentation": "narrative",
        "findings": ([{"kind": "observation", "text": "Unsupported", "evidence_ids": ["unknown"]}]
                     if outcome == "invalid_evidence" else []),
    }, separators=(",", ":"))

    def status():
        response = client.get(f"/api/v1/expert/runs/{run_id}")
        assert response.status_code == 200
        return response.json()

    def chunks():
        for item in beginning():
            yield _sse(item)
        yield _sse(delta(3, '{"text":"First'))
        snapshot = status()
        observed.append(snapshot)
        assert snapshot["state"] == "running" and snapshot["answer"] is None
        assert snapshot["preview_text"] == "First" and snapshot["preview_version"] > 0
        assert "preview_epoch" not in snapshot
        if outcome == "cancel":
            with SessionLocal() as session:
                owner = session.get(User, owner_id)
                assert owner is not None
                runs.ExpertRunService(session, owner=owner).cancel(run_id)
        elif outcome == "delete":
            with SessionLocal() as session:
                owner = session.get(User, owner_id)
                assert owner is not None
                runs.ExpertRunService(session, owner=owner).delete_conversation(conversation_id)
        elif outcome == "deactivate":
            with SessionLocal() as session, exclusive_user_lifecycle_operation(session, owner_id):
                owner = session.get(User, owner_id)
                assert owner is not None
                _apply_deactivation(session, owner, datetime.now(UTC))
                session.commit()
        yield _sse(delta(4, raw[len('{"text":"First'):]))
        if outcome in ("cancel", "delete", "deactivate"):
            with SessionLocal() as session:
                current = session.get(ExpertRun, (owner_id, run_id))
                assert current is None or current.preview_text is None
        terminal = _terminal_event(output=[_message(raw)])
        terminal[1]["sequence_number"] = 5
        yield _sse(terminal)

    @contextmanager
    def transport(_token, _workspace, body, *, timeout_seconds):
        sent.append(json.loads(body))
        if native and len(sent) == 1:
            call = _call_item(arguments='{"start":"2026-01-02","end":"2026-01-02"}')
            yield iter([_sse(_terminal_event(output=[call]))])
        else:
            yield chunks()

    monkeypatch.setattr(native_tools if native else one_shot, "fetch_chatgpt_subscription_events", transport)
    db.rollback()
    runs.execute_run(owner_id, run_id)
    assert len(sent) == (2 if native else 1)
    assert observed
    with SessionLocal() as session:
        final = session.get(ExpertRun, (owner_id, run_id))
        if outcome == "delete":
            assert final is None
        else:
            assert final is not None and final.preview_text is None and final.preview_epoch is None
            if outcome == "success":
                assert final.state == "succeeded" and final.answer["text"] == "First synthetic answer."
            elif outcome == "cancel":
                assert final.state == "cancelled" and final.answer is None
            elif outcome == "invalid_evidence":
                assert final.state == "failed" and final.error_code == "invalid_evidence" and final.answer is None


def test_preview_epoch_owner_and_lifecycle_guards(db: Session, user: User):
    owner_id = user.id
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    row = db.get(ExpertRun, (owner_id, run_id))
    assert row is not None
    row.state = "running"
    other = User(username=f"synthetic-{uuid4()}", password_hash="synthetic-only")
    db.add(other)
    db.commit()
    assert RunPreview(other.id, run_id).begin() is None
    preview = RunPreview(owner_id, run_id)
    first = preview.begin()
    assert first is not None
    first.publish("First")
    second = preview.begin()
    assert second is not None
    second.publish("Second")
    first.publish("Late first")
    first.clear()
    db.expire_all()
    current = db.get(ExpertRun, (owner_id, run_id))
    assert current is not None and current.preview_text == "Second"
    version = current.preview_version
    with SessionLocal() as session:
        owner = session.get(User, owner_id)
        assert owner is not None
        runs.ExpertRunService(session, owner=owner).cancel(run_id)
    second.publish("Late second")
    db.expire_all()
    current = db.get(ExpertRun, (owner_id, run_id))
    assert current is not None and current.preview_text is None
    assert current.preview_epoch is None and current.preview_version > version
