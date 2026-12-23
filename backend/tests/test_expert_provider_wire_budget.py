from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.anthropic_tools as anthropic
import app.ai.gemini_tools as gemini
import app.ai.generation as generation
import app.ai.openai_tools as openai
import app.ai.subscription_generation as subscription
import app.ai.subscription_tools as subscription_tools
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import ProviderKind
from app.ai.outbound import (
    MAX_MEDIA_PROVIDER_REQUEST_BYTES,
    MAX_PROVIDER_REQUEST_BYTES,
    OutboundError,
)
from app.ai.routing import AIRoutingService
from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut
from app.expert.attachments import AttachmentService
from app.expert.chat_contracts import ExpertAnswer, RunPut
from app.expert.context_encoding import encode_context
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.request_budget import message_json_bytes
from app.models import ExpertRun, User
from tests.test_ai_connections import KEY
from tests.test_ai_subscription_generation import _message
from tests.test_ai_subscription_tools import _stream
from tests.test_expert_attachments import PDF
from tests.test_expert_runs import _context, _plan_connection, _queue_for_connection

_FILES = (
    ("application/pdf", ".pdf", PDF),
    ("image/png", ".png", b"\x89PNG\r\n\x1a\nsynthetic"),
    ("image/jpeg", ".jpg", b"\xff\xd8\xffsynthetic"),
    ("image/webp", ".webp", b"RIFF0000WEBPsynthetic"),
)


def _wire_messages(body: dict):
    entries = body.get("contents", body.get("input", body.get("messages")))
    result = []
    for entry in entries:
        role = "assistant" if entry["role"] == "model" else entry["role"]
        content = entry.get("parts", entry.get("content"))
        if isinstance(content, str):
            result.append((role, content))
        elif isinstance(content, list):
            result.extend((role, part["text"]) for part in content if "text" in part)
    return result


@pytest.mark.parametrize("kind", list(ProviderKind))
@pytest.mark.parametrize("native", [False, True], ids=["one-shot", "native"])
@pytest.mark.parametrize("media", [False, True], ids=["text", "media"])
def test_actual_wire_bodies_fit_budget_and_preserve_required_content(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    kind: ProviderKind, native: bool, media: bool,
) -> None:
    domains = ("nutrition", "targets", "weight", "activity") if native else ("profile",)
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=domains, include_meal_names=native,
    ))
    if kind == ProviderKind.CHATGPT_PLAN:
        connection = _plan_connection(db, user)
    else:
        compatible = kind in {ProviderKind.LOCAL, ProviderKind.GATEWAY}
        model = ("gemini-3-synthetic" if native else "gemini-2-synthetic") if kind == ProviderKind.GEMINI else "synthetic-model"
        connection, _ = ProviderConnectionService(db, owner=user).put(uuid4(), ProviderConnectionPut(
            label="Synthetic provider", provider_kind=kind.value, model_id=model, enabled=True,
            base_url="http://provider.example/v1" if compatible else None,
            compatible_tools_enabled=native if compatible else None, api_key=KEY,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=connection.id, enabled=True),),
    ))
    prompts = tuple(f"Turn {index} " + "\\" * 7990 for index in range(4))
    first_id = _queue_for_connection(
        db, user, connection, route_version=route.configuration_version, message=prompts[0],
    )
    first = db.get(ExpertRun, (user.id, first_id))
    assert first is not None
    conversation = first.conversation_id
    payload = RunPut(
        kind="chat", message=prompts[0], connection_id=first.connection_id,
        connection_version=first.connection_version, preferences_version=first.preferences_version,
        consent_id=first.consent_id, routing_configuration_version=route.configuration_version,
    )
    answer = ExpertAnswer(presentation="narrative", text='"' * 4000).model_dump(mode="json")
    first.state, first.answer = "succeeded", answer
    db.commit()
    service = runs.ExpertRunService(db, owner=user)
    for prompt in prompts[1:]:
        identifier = uuid4()
        service.put_run(conversation, identifier, payload.model_copy(update={"message": prompt}))
        prior = db.get(ExpertRun, (user.id, identifier))
        assert prior is not None
        prior.state, prior.answer = "succeeded", answer
        db.commit()

    if media:
        grant = AIConsentService(db, owner=user).get(payload.consent_id)
        permission, _ = AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=grant.connection_id, configuration_version=grant.configuration_version,
            purpose=grant.purpose, data_domains=grant.data_domains,
            include_meal_names=grant.include_meal_names, include_attachments=True,
            history=grant.history, policy_version=grant.policy_version,
        ))
        identifiers = tuple(uuid4() for _ in range(20))
        for index, identifier in enumerate(identifiers):
            media_type, extension, data = _FILES[index % len(_FILES)]
            AttachmentService(db, owner=user).put(
                conversation, identifier, name='🙂"' * 57 + extension,
                media_type=media_type, data=data,
            )
        payload = payload.model_copy(update={"attachment_ids": identifiers, "consent_id": permission.id})

    context = _context(evidence_ids=())
    context.model_dump = lambda **_kwargs: {
        "days": [{"meal_names": ["\\" * 100 for _ in range(14)]} for _ in range(31)],
    }
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: context),
    )
    estimates: list[int] = []
    selected = []
    original_headroom = runs.request_headroom
    original_history = runs._budget_history
    limit = MAX_MEDIA_PROVIDER_REQUEST_BYTES if media else MAX_PROVIDER_REQUEST_BYTES

    def record_headroom(request, tools):
        remaining = original_headroom(request, tools)
        estimates.append(limit - remaining)
        return remaining

    def record_history(history, headroom):
        messages = original_history(history, headroom)
        selected.extend(messages)
        return messages

    monkeypatch.setattr(runs, "request_headroom", record_headroom)
    monkeypatch.setattr(runs, "_budget_history", record_history)
    bodies: list[bytes] = []
    final = json.dumps({"presentation": "narrative", "text": "Synthetic final."})

    def fake_json(_url, _path, **kwargs):
        bodies.append(kwargs["request_body"])
        if kind == ProviderKind.ANTHROPIC:
            return {"type": "message", "role": "assistant", "model": "synthetic-model",
                    "content": [{"type": "text", "text": final}], "stop_reason": "end_turn", "usage": {}}
        if kind == ProviderKind.GEMINI:
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": final}]},
                                    "finishReason": "STOP"}]}
        return {"choices": [{"message": {"role": "assistant", "content": final}, "finish_reason": "stop"}],
                "usage": {}}

    @contextmanager
    def fake_subscription(_token, _workspace, body, **_kwargs):
        bodies.append(body)
        yield _stream([_message(final)])

    for module in (generation, anthropic, gemini, openai):
        monkeypatch.setattr(module, "fetch_provider_json", fake_json)
    for module in (subscription, subscription_tools):
        monkeypatch.setattr(module, "fetch_chatgpt_subscription_events", fake_subscription)

    identifier = uuid4()
    service.put_run(conversation, identifier, payload.model_copy(update={"message": "Current question"}))
    runs.execute_run(user.id, identifier)
    result = service.get_run(identifier)
    assert result.state == "succeeded", result.error_code
    assert len(bodies) == len(estimates) == 1
    body = bodies[0]
    assert len(body) <= limit
    assert len(body) <= estimates[0] + sum(message_json_bytes(item) + 1 for item in selected)
    assert KEY.encode() not in body
    assert b"synthetic-plan-access" not in body
    messages = _wire_messages(json.loads(body))
    context_parts = [text.split("\n", 1)[1] for _, text in messages if text.startswith("CALOGRAPH_CONTEXT ")]
    assert "".join(context_parts) == encode_context(context.model_dump())
    assert any(role == "user" and text == "Current question" for role, text in messages)
    history = [(role, text) for role, text in messages if text.startswith("Turn ") or text == '"' * 4000]
    count = len(history) // 2
    assert 1 <= count <= 4
    assert history == [
        item for prompt in prompts[-count:] for item in (("user", prompt), ("assistant", '"' * 4000))
    ]
    if not media:
        assert count < 4
    else:
        assert count == 4
        assert all(base64.b64encode(data) in body for _, _, data in _FILES)


def test_fallback_variants_share_history_fitting_both_wire_budgets(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    preferences = ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition", "targets", "weight", "activity"), include_meal_names=True,
    ))
    primary, _ = ProviderConnectionService(db, owner=user).put(uuid4(), ProviderConnectionPut(
        label="Synthetic one-shot", provider_kind="local", model_id="synthetic-local",
        base_url="http://provider.example/v1", compatible_tools_enabled=False, enabled=True,
    ))
    backup, _ = ProviderConnectionService(db, owner=user).put(uuid4(), ProviderConnectionPut(
        label="Synthetic native", provider_kind="anthropic", model_id="synthetic-model",
        api_key=KEY, enabled=True,
    ))
    for connection in (primary, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=connection.id, configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains, include_meal_names=True,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (primary, backup)),
    ))
    prompts = tuple(f"Turn {index} " + "\\" * 7990 for index in range(4))
    first_id = _queue_for_connection(
        db, user, primary, route_version=route.configuration_version, message=prompts[0],
    )
    first = db.get(ExpertRun, (user.id, first_id))
    assert first is not None
    conversation = first.conversation_id
    payload = RunPut(
        kind="chat", message=prompts[0], connection_id=first.connection_id,
        connection_version=first.connection_version, preferences_version=first.preferences_version,
        consent_id=first.consent_id, routing_configuration_version=route.configuration_version,
    )
    answer = ExpertAnswer(presentation="narrative", text='"' * 4000).model_dump(mode="json")
    first.state, first.answer = "succeeded", answer
    db.commit()
    service = runs.ExpertRunService(db, owner=user)
    for prompt in prompts[1:]:
        identifier = uuid4()
        service.put_run(conversation, identifier, payload.model_copy(update={"message": prompt}))
        prior = db.get(ExpertRun, (user.id, identifier))
        assert prior is not None
        prior.state, prior.answer = "succeeded", answer
        db.commit()
    context = _context(evidence_ids=())
    context.model_dump = lambda **_kwargs: {
        "days": [{"meal_names": ["\\" * 100 for _ in range(14)]} for _ in range(31)],
    }
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: context),
    )
    headrooms: list[int] = []
    tool_counts: list[int] = []
    original_headroom = runs.request_headroom

    def record_headroom(request, tools):
        value = original_headroom(request, tools)
        headrooms.append(value)
        tool_counts.append(len(tools))
        return value

    def record_history(history, headroom):
        assert headroom == min(headrooms)
        return original_history(history, headroom)

    original_history = runs._budget_history
    monkeypatch.setattr(runs, "request_headroom", record_headroom)
    monkeypatch.setattr(runs, "_budget_history", record_history)
    bodies: list[bytes] = []

    def fail_primary(_url, _path, **kwargs):
        bodies.append(kwargs["request_body"])
        raise OutboundError("unavailable", fallback_safe=True)

    def answer_backup(_url, _path, **kwargs):
        bodies.append(kwargs["request_body"])
        return {"type": "message", "role": "assistant", "model": "synthetic-model",
                "content": [{"type": "text", "text": '{"text":"Synthetic final."}'}],
                "stop_reason": "end_turn", "usage": {}}

    monkeypatch.setattr(generation, "fetch_provider_json", fail_primary)
    monkeypatch.setattr(anthropic, "fetch_provider_json", answer_backup)
    identifier = uuid4()
    service.put_run(conversation, identifier, payload.model_copy(update={"message": "Current question"}))
    runs.execute_run(user.id, identifier)
    result = service.get_run(identifier)
    assert result.state == "succeeded", result.error_code
    assert len(bodies) == len(headrooms) == 2 and tool_counts == [0, 8]
    assert all(len(body) <= MAX_PROVIDER_REQUEST_BYTES for body in bodies)
    histories = [
        [(role, text) for role, text in _wire_messages(json.loads(body))
         if text.startswith("Turn ") or text == '"' * 4000 or text == "Current question"]
        for body in bodies
    ]
    assert histories[0] == histories[1]
    assert histories[0][-3:] == [("user", prompts[-1]), ("assistant", '"' * 4000), ("user", "Current question")]
