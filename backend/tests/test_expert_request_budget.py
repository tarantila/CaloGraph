from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.gemini_tools as gemini_transport
import app.ai.generation as generation
import app.expert.request_budget as request_budget
import app.expert.runs as runs
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.models import User
from tests.test_expert_runs import _context, _prepare


def _escaped_context():
    context = _context(evidence_ids=())
    context.model_dump = lambda **_kwargs: {
        "days": [{"meal_names": ["\\" * 100 for _ in range(14)]} for _ in range(31)],
    }
    return context


def test_native_request_keeps_context_and_recent_history_with_escaped_wire_data(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    conversation, payload, _ = _prepare(db, user)
    service = runs.ExpertRunService(db, owner=user)
    context = [_context(evidence_ids=())]
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: context[0]),
    )
    monkeypatch.setattr(runs, "supports_gemini_native_tools", lambda _model: True)
    bodies: list[bytes] = []

    def fake_fetch(_url, _path, **kwargs):
        body = kwargs["request_body"]
        bodies.append(body)
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps({
                "presentation": "narrative", "text": '"' * 4000,
            })}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fake_fetch)
    for index in range(4):
        identifier = uuid4()
        message = f"Turn {index} " + "\\" * 7990
        service.put_run(conversation, identifier, payload.model_copy(update={"message": message}))
        runs.execute_run(user.id, identifier)
        outcome = service.get_run(identifier)
        assert outcome.state == "succeeded", outcome.error_code
    context[0] = _escaped_context()
    identifier = uuid4()
    service.put_run(conversation, identifier, payload.model_copy(update={"message": "Current question"}))
    runs.execute_run(user.id, identifier)
    result = service.get_run(identifier)
    assert len(bodies) == 5, result.error_code
    assert result.state == "succeeded", result.error_code
    assert len(bodies[-1]) <= 256 * 1024
    parts = json.loads(bodies[-1])["contents"]
    assert parts[-1]["parts"][0]["text"] == "Current question"
    assert any(part["parts"][0]["text"].startswith("CALOGRAPH_CONTEXT") for part in parts)
    assert any(part["role"] == "model" and part["parts"][0]["text"] == '"' * 4000 for part in parts)


def test_mandatory_context_over_wire_budget_fails_before_transport(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, payload, _ = _prepare(db, user)
    service = runs.ExpertRunService(db, owner=user)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _escaped_context()),
    )
    # Exercise the real serialization preflight with a smaller test-only limit.
    monkeypatch.setattr(request_budget, "MAX_PROVIDER_REQUEST_BYTES", 100_000)
    monkeypatch.setattr(generation, "fetch_provider_json", lambda *_a, **_k: pytest.fail("unexpected send"))
    monkeypatch.setattr(gemini_transport, "fetch_provider_json", lambda *_a, **_k: pytest.fail("unexpected send"))
    identifier = uuid4()
    service.put_run(conversation, identifier, payload)
    runs.execute_run(user.id, identifier)
    result = service.get_run(identifier)
    assert result.state == "failed"
    assert result.error_code == "context_too_large"
    assert result.dispatched_at is None
