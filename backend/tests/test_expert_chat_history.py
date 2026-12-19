from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.expert.runs as runs
from app.ai.contracts import GenerationRequest
from app.expert.chat_contracts import AnswerFinding, ExpertAnswer
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.models import User
from tests.test_expert_runs import _context, _prepare, _success


def _setup(db: Session, user: User, monkeypatch: pytest.MonkeyPatch):
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("profile",), include_meal_names=False,
    ))
    conversation, payload, _ = _prepare(db, user)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    return conversation, payload, runs.ExpertRunService(db, owner=user)


def _history(request: GenerationRequest):
    return tuple(
        message for message in request.messages
        if not message.content.startswith("CALOGRAPH_CONTEXT ")
    )


def _answer_text(content: str) -> str:
    return json.loads(content)["text"] if content.startswith("{") else content


@pytest.mark.parametrize(
    "text", ["A normal answer.", "🙂" * 4000, '"' * 4000],
    ids=["normal", "unicode", "escaped"],
)
def test_followup_receives_complete_prior_answer_and_current_message_last(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, text: str,
) -> None:
    conversation, payload, service = _setup(db, user, monkeypatch)
    requests: list[GenerationRequest] = []

    def generate(_kind, **kwargs):
        requests.append(kwargs["request"])
        return _success(json.dumps({"text": text, "presentation": "narrative"}, ensure_ascii=False))

    monkeypatch.setattr(runs, "generate", generate)
    first = uuid4()
    service.put_run(conversation, first, payload)
    runs.execute_run(user.id, first)
    assert service.get_run(first).state == "succeeded"
    followup = uuid4()
    service.put_run(conversation, followup, payload.model_copy(update={"message": "Follow-up?"}))
    runs.execute_run(user.id, followup)
    assert service.get_run(followup).state == "succeeded"
    assert len(requests) == 2
    history = _history(requests[-1])
    assert [(item.role, item.content) for item in history[::2]] == [
        ("user", payload.message), ("user", "Follow-up?"),
    ]
    assert len(history) == 3 and history[1].role == "assistant"
    assert _answer_text(history[1].content) == text
    assert len(history[1].content) <= 8000
    if text == '"' * 4000:
        assert history[1].content == text
    else:
        assert ExpertAnswer.model_validate_json(history[1].content).presentation == "narrative"


def test_history_budget_keeps_newest_whole_pairs_in_chronological_order(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, payload, service = _setup(db, user, monkeypatch)
    requests: list[GenerationRequest] = []

    def generate(_kind, **kwargs):
        requests.append(kwargs["request"])
        return _success(json.dumps({"text": f"Answer {len(requests)}", "presentation": "narrative"}))

    monkeypatch.setattr(runs, "generate", generate)
    prompts = tuple(f"Turn {index} " + "🙂" * size for index, size in enumerate((7000, 4000, 5000, 6000)))
    for prompt in prompts:
        identifier = uuid4()
        service.put_run(conversation, identifier, payload.model_copy(update={"message": prompt}))
        runs.execute_run(user.id, identifier)
        assert service.get_run(identifier).state == "succeeded"
    identifier = uuid4()
    service.put_run(conversation, identifier, payload.model_copy(update={"message": "Current"}))
    runs.execute_run(user.id, identifier)
    assert service.get_run(identifier).state == "succeeded"
    assert len(requests) == 5
    history = _history(requests[-1])
    assert [item.role for item in history] == ["user", "assistant", "user", "assistant", "user"]
    assert [item.content == expected for item, expected in zip(history[::2], (prompts[2], prompts[3], "Current"), strict=True)] == [
        True, True, True,
    ]
    assert [_answer_text(item.content) for item in history[1::2]] == ["Answer 3", "Answer 4"]
    assert sum(len(item.content.encode()) for item in history[:-1]) <= 48 * 1024


def test_newest_pair_compacts_optional_components_to_fit_byte_budget(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, payload, service = _setup(db, user, monkeypatch)
    requests: list[GenerationRequest] = []
    answer = ExpertAnswer(
        presentation="narrative", text="🙂" * 4000,
        findings=tuple(
            AnswerFinding(kind="guidance", text="🙂" * 2000, evidence_ids=()) for _ in range(3)
        ),
    )

    def generate(_kind, **kwargs):
        requests.append(kwargs["request"])
        return _success(answer.model_dump_json())

    monkeypatch.setattr(runs, "generate", generate)
    first = uuid4()
    prompt = "🙂" * 8000
    service.put_run(conversation, first, payload.model_copy(update={"message": prompt}))
    runs.execute_run(user.id, first)
    assert service.get_run(first).state == "succeeded"
    followup = uuid4()
    service.put_run(conversation, followup, payload.model_copy(update={"message": "Current"}))
    runs.execute_run(user.id, followup)
    assert service.get_run(followup).state == "succeeded"
    assert len(requests) == 2
    history = _history(requests[-1])
    assert [item.role for item in history] == ["user", "assistant", "user"]
    assert history[0].content == prompt and history[-1].content == "Current"
    assert _answer_text(history[1].content) == answer.text
    assert sum(len(item.content.encode()) for item in history[:-1]) <= 48 * 1024


def test_history_text_fallback_respects_exact_utf8_budget() -> None:
    answer = ExpertAnswer(presentation="narrative", text="ä" * 10)
    assert runs._history_answer(answer, max_bytes=20) == answer.text
    assert runs._history_answer(answer, max_bytes=19) == ""


def test_history_includes_only_four_latest_successful_turns(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation, payload, service = _setup(db, user, monkeypatch)
    requests: list[GenerationRequest] = []

    def generate(_kind, **kwargs):
        requests.append(kwargs["request"])
        return _success(json.dumps({"text": f"Answer {len(requests)}", "presentation": "narrative"}))

    monkeypatch.setattr(runs, "generate", generate)
    for index in range(5):
        identifier = uuid4()
        service.put_run(conversation, identifier, payload.model_copy(update={"message": f"Turn {index}"}))
        runs.execute_run(user.id, identifier)
        assert service.get_run(identifier).state == "succeeded"
    identifier = uuid4()
    service.put_run(conversation, identifier, payload.model_copy(update={"message": "Current"}))
    runs.execute_run(user.id, identifier)
    assert service.get_run(identifier).state == "succeeded"
    assert len(requests) == 6
    history = _history(requests[-1])
    assert [item.role for item in history] == ["user", "assistant"] * 4 + ["user"]
    assert [item.content for item in history[::2]] == ["Turn 1", "Turn 2", "Turn 3", "Turn 4", "Current"]
    assert [_answer_text(item.content) for item in history[1::2]] == [
        "Answer 2", "Answer 3", "Answer 4", "Answer 5",
    ]
