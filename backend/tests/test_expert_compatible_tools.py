from __future__ import annotations

import ipaddress
import json
import socket
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.ai.generation as generation
import app.ai.openai_tools as api_tools
import app.ai.outbound as outbound
import app.ai.provider_stream as provider_stream
import app.expert.compatible_tools as expert_compatible_tools
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import ProviderKind
from app.ai.generation import GenerationFailure
from app.ai.outbound import _Address
from app.ai.routing import AIRoutingService
from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut
from app.config import settings
from app.database import SessionLocal
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.models import (
    AIProviderConnection,
    AIProviderCredential,
    ExpertRun,
    ExpertRunProviderAttempt,
)
from app.services.credential_crypto import encrypt_credential
from tests.test_ai_connections import KEY
from tests.test_expert_evaluation_runs import _persist_weekend_scenario
from tests.test_expert_runs import _context, _queue_for_connection


def _grant_route_candidates(db: Session, owner, connections) -> None:
    preferences = ExpertPreferencesService(db, owner=owner).get()
    for connection in connections:
        AIConsentService(db, owner=owner).put(uuid4(), AIConsentPut(
            connection_id=connection.id,
            configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))


@pytest.mark.parametrize("provider", [ProviderKind.LOCAL, ProviderKind.GATEWAY])
@pytest.mark.parametrize("with_key", [False, True])
@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("mode", ["chat", "analysis"])
@pytest.mark.parametrize("forge_evidence", [False, True])
def test_compatible_runs_use_correlated_tool_turns_and_run_local_evidence(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
    provider: ProviderKind,
    with_key: bool,
    routed: bool,
    mode: str,
    forge_evidence: bool,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible provider", provider_kind=provider.value,
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True, api_key=KEY if with_key else None,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    route_version = None
    if routed:
        route = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=connection.id, enabled=True),),
        ))
        route_version = route.configuration_version
    run_id = _queue_for_connection(db, user, connection, mode=mode, route_version=route_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(
            build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=()),
        ),
    )
    requests: list[dict[str, object]] = []

    def fake_fetch(base_url, path, **kwargs):
        assert base_url == "http://provider.example/v1"
        assert path == "/chat/completions"
        if with_key:
            assert kwargs["headers"] == {"Authorization": f"Bearer {KEY}"}
        else:
            assert kwargs["headers"] == {}
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "max_tokens" in payload and "max_completion_tokens" not in payload
        assert payload["response_format"]["json_schema"]["strict"] is True
        if len(requests) == 1:
            assert "tools" in payload and payload["tool_choice"] == "auto"
            assert any(item["function"]["name"] == "get_nutrition_days" for item in payload["tools"])
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                    "name": "get_nutrition_days",
                    "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
                }}],
            }, "finish_reason": "tool_calls"}]}
        assert payload["messages"][-2]["role"] == "assistant"
        assert payload["messages"][-1]["role"] == "tool"
        assert payload["messages"][-1]["tool_call_id"] == "synthetic-call"
        output = json.loads(payload["messages"][-1]["content"])
        evidence_id = output["payload"]["evidence"][0]["id"]
        cited_id = evidence_id if not forge_evidence else evidence_id.replace("tool:1:", "tool:99:")
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic compatible tool-backed answer.", "findings": [{
                    "kind": "observation", "text": "Recorded nutrition evidence.",
                    "evidence_ids": [cited_id],
                }], "limitations": [], "follow_up": [], "conversation_title": None,
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected one-shot generation transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if forge_evidence else "succeeded"), outcome.error_code
    assert outcome.provider_kind == provider
    assert len(requests) == 2
    assert requests[0]["tools"] == requests[1]["tools"]
    assert requests[0]["response_format"] == requests[1]["response_format"]
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    reads = stored.context["tool_reads"]
    assert len(reads) == 1
    assert reads[0]["start"] == "2026-12-06" and reads[0]["end"] == "2026-12-06"
    assert reads[0]["evidence"][0]["id"].startswith("nutrition:tool:1:")
    assert (outcome.error_code == "invalid_evidence") is forge_evidence


@pytest.mark.parametrize("provider", [ProviderKind.LOCAL, ProviderKind.GATEWAY])
def test_compatible_run_does_not_downgrade_after_unsupported_tool_request(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
    provider: ProviderKind,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic incompatible provider", provider_kind=provider.value,
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    requests: list[dict[str, object]] = []

    def reject_tools(_base_url, _path, **kwargs):
        requests.append(json.loads(kwargs["request_body"]))
        raise GenerationFailure("provider_rejected", fallback_safe=False)

    monkeypatch.setattr(api_tools, "fetch_provider_json", reject_tools)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unsupported tool request was downgraded"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed"
    assert len(requests) == 1 and "tools" in requests[0] and "response_format" in requests[0]


@pytest.mark.parametrize("change", ["add_key", "remove_key", "change_destination", "disable_tools"])
def test_compatible_send_revalidates_exact_key_presence_and_destination(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    has_key = change == "remove_key"
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible reauthorization", provider_kind="local",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True, api_key=KEY if has_key else None,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sent: list[dict[str, object]] = []

    def first_turn(_base_url, _path, **kwargs):
        sent.append(json.loads(kwargs["request_body"]))
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                "name": "get_nutrition_days",
                "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
            }}],
        }, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", first_turn)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected one-shot generation transport"),
    )
    original_execute = runs.NutritionExpertToolExecutor.execute

    def execute_then_change(executor, call):
        result = original_execute(executor, call)
        with SessionLocal() as session:
            if change == "add_key":
                session.add(AIProviderCredential(
                    user_id=user.id, connection_id=connection.id,
                    encrypted_api_key=encrypt_credential(KEY),
                ))
            elif change == "remove_key":
                credential = session.get(AIProviderCredential, (user.id, connection.id))
                assert credential is not None
                session.delete(credential)
            elif change == "change_destination":
                current = session.get(AIProviderConnection, (user.id, connection.id))
                assert current is not None
                current.base_url = "http://changed.example/v1"
            else:
                current = session.get(AIProviderConnection, (user.id, connection.id))
                assert current is not None
                current.compatible_tools_enabled = False  # Simulate an out-of-band write without a version bump.
            session.commit()
        return result

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_then_change)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed"
    assert outcome.error_code == ("credential_unavailable" if change in {"add_key", "remove_key"} else "authorization_changed")
    assert len(sent) == 1
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and stored.context.get("tool_reads", []) == []


def test_compatible_outbound_policy_is_rechecked_before_followup_send(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_url = "http://provider.example/v1"
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible outbound policy", provider_kind="local",
            model_id="synthetic-compatible-model", base_url=base_url,
            enabled=True, compatible_tools_enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible backup", provider_kind="gateway",
            model_id="backup-compatible-model", base_url="http://backup.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    _grant_route_candidates(db, user, (connection, backup))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (connection, backup)),
    ))
    run_id = _queue_for_connection(db, user, connection, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(settings, "ai_allowed_endpoints", base_url)
    resolver_calls: list[str] = []

    def resolve(host, *_args, **_kwargs):
        resolver_calls.append(host)
        return (_Address(socket.AF_INET, ipaddress.ip_address("127.0.0.1")),)

    monkeypatch.setattr(outbound, "_resolve", resolve)
    requests: list[dict[str, object]] = []

    class Response:
        status = 200

        def __init__(self) -> None:
            chunk = {"choices": [{"index": 0, "delta": {
                "role": "assistant", "content": None,
                "tool_calls": [{"index": 0, "id": "synthetic-call", "type": "function", "function": {
                    "name": "get_nutrition_days",
                    "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
                }}],
            }, "finish_reason": "tool_calls"}]}
            body = ("data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n").encode()
            self.body = body
            self.offset = 0

        def getheader(self, name, default=None):
            return {"Content-Type": "text/event-stream", "Content-Length": str(len(self.body))}.get(name, default)

        def read1(self, size):
            chunk = self.body[self.offset:self.offset + size]
            self.offset += len(chunk)
            return chunk

        def close(self):
            return None

    class Connection:
        sock = None

        def __init__(self, *_args) -> None:
            pass

        def putrequest(self, method, path, **_kwargs):
            requests.append({"method": method, "path": path})

        def putheader(self, name, value):
            if requests:
                requests[-1][name.lower()] = value

        def endheaders(self, body=None):
            if requests and body is not None:
                requests[-1]["body"] = body

        def getresponse(self):
            return Response()

        def close(self):
            return None

    monkeypatch.setattr(outbound, "_PinnedHTTPConnection", Connection)
    monkeypatch.setattr(provider_stream, "fetch_provider_events", outbound.fetch_provider_events)
    original_execute = runs.NutritionExpertToolExecutor.execute

    def execute_then_remove_allowlist(executor, call):
        result = original_execute(executor, call)
        settings.ai_allowed_endpoints = ""
        return result

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_then_remove_allowlist)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "destination_blocked"
    assert len(requests) == 1 and requests[0]["path"] == "/v1/chat/completions"
    assert requests[0]["authorization"] == f"Bearer {KEY}"
    assert resolver_calls == ["provider.example"]
    attempts = list(db.scalars(select(ExpertRunProviderAttempt).where(
        ExpertRunProviderAttempt.user_id == user.id,
        ExpertRunProviderAttempt.run_id == run_id,
    ).order_by(ExpertRunProviderAttempt.position)))
    assert [(item.state, item.error_code) for item in attempts] == [
        ("failed", "destination_blocked"), ("skipped", "unsafe_failure"),
    ]


def test_compatible_wire_schema_and_local_validation_reject_4001_character_answer(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible response bound", provider_kind="gateway",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sent: list[dict[str, object]] = []

    def has_max_length_4000(value: object) -> bool:
        if isinstance(value, dict):
            return value.get("maxLength") == 4000 or any(has_max_length_4000(child) for child in value.values())
        if isinstance(value, list):
            return any(has_max_length_4000(child) for child in value)
        return False

    def oversized_answer(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        sent.append(payload)
        schema = payload["response_format"]["json_schema"]["schema"]
        assert has_max_length_4000(schema)
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "x" * 4001, "findings": [], "limitations": [],
                "follow_up": [], "conversation_title": None,
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", oversized_answer)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected one-shot generation transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "invalid_response"
    assert len(sent) == 1 and "tools" in sent[0] and "response_format" in sent[0]


def test_compatible_profile_only_run_stays_one_shot_without_tool_schema(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible profile-only", provider_kind="local",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("profile",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    requests: list[dict[str, object]] = []

    def one_shot(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" not in payload and "response_format" not in payload
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic profile-only answer.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(generation, "fetch_provider_json", one_shot)
    monkeypatch.setattr(
        api_tools, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("profile-only request used compatible tool transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


def test_compatible_mode_defaults_to_one_shot_with_enabled_data_domains(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible default mode", provider_kind="local",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True,
        ),
    )
    assert connection.compatible_tools_enabled is False
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    requests: list[dict[str, object]] = []

    def one_shot(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" not in payload and "response_format" not in payload
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic one-shot answer.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(generation, "fetch_provider_json", one_shot)
    monkeypatch.setattr(
        api_tools, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("default mode used compatible tool transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


def test_compatible_foreign_owner_continuation_is_rejected_before_tool_read(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible owner binding", provider_kind="local",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )

    def tool_call(_base_url, _path, **_kwargs):
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                "name": "get_nutrition_days",
                "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
            }}],
        }, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", tool_call)
    original_validate = expert_compatible_tools.validate_compatible_tool_continuation

    def alter_only_owner(owner_id, connection_id, invocation_id, version, provider, base_url, key, request, turn):
        state = turn.provider_state
        assert state is not None
        envelope = json.loads(state.payload_json)
        envelope["owner"] = str(uuid4())
        foreign = turn.model_copy(update={
            "provider_state": state.model_copy(update={
                "payload_json": json.dumps(envelope, separators=(",", ":")),
            }),
        })
        original_validate(
            owner_id, connection_id, invocation_id, version, provider,
            base_url, key, request, foreign,
        )

    monkeypatch.setattr(expert_compatible_tools, "validate_compatible_tool_continuation", alter_only_owner)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("foreign owner continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "invalid_response"


def test_compatible_safe_initial_fallback_uses_each_candidate_configuration_and_consent(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_url, backup_url = "http://primary.example/v1", "http://backup.example/v1"
    primary, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible primary", provider_kind="local",
            model_id="primary-compatible-model", base_url=primary_url,
            enabled=True, compatible_tools_enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible backup", provider_kind="gateway",
            model_id="backup-compatible-model", base_url=backup_url,
            enabled=True,
        ),
    )
    _grant_route_candidates(db, user, (primary, backup))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (primary, backup)),
    ))
    run_id = _queue_for_connection(db, user, primary, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    observed: list[tuple[str, str, str | None]] = []
    one_shot_requests: list[dict[str, object]] = []

    def candidate_fetch(base_url, path, **kwargs):
        assert path == "/chat/completions"
        payload = json.loads(kwargs["request_body"])
        authorization = kwargs["headers"].get("Authorization")
        observed.append((base_url, payload["model"], authorization))
        if base_url == primary_url:
            assert authorization == f"Bearer {KEY}"
            assert "tools" in payload and "response_format" in payload
            raise GenerationFailure("unavailable", fallback_safe=True, status=503)

    def backup_one_shot(base_url, _path, **kwargs):
        assert base_url == backup_url and kwargs["headers"] == {}
        payload = json.loads(kwargs["request_body"])
        one_shot_requests.append(payload)
        assert "tools" not in payload and "response_format" not in payload
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic compatible fallback answer.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", candidate_fetch)
    monkeypatch.setattr(generation, "fetch_provider_json", backup_one_shot)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded"
    assert observed == [
        (primary_url, "primary-compatible-model", f"Bearer {KEY}"),
    ]
    assert len(one_shot_requests) == 1 and one_shot_requests[0]["model"] == "backup-compatible-model"
    attempts = list(db.scalars(select(ExpertRunProviderAttempt).where(
        ExpertRunProviderAttempt.user_id == user.id,
        ExpertRunProviderAttempt.run_id == run_id,
    ).order_by(ExpertRunProviderAttempt.position)))
    assert [item.state for item in attempts] == ["failed", "succeeded"]
    assert [item.connection_id for item in attempts] == [primary.id, backup.id]
    assert attempts[0].consent_id is not None and attempts[1].consent_id is not None
    assert attempts[0].consent_id != attempts[1].consent_id


@pytest.mark.parametrize("change", ["add_key", "change_destination"])
def test_compatible_changed_key_or_destination_after_reply_blocks_first_tool_read(
    db: Session,
    user,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic compatible pre-read reauthorization", provider_kind="local",
            model_id="synthetic-compatible-model", base_url="http://provider.example/v1",
            enabled=True, compatible_tools_enabled=True,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sent: list[int] = []

    def reply_then_change(_base_url, _path, **_kwargs):
        sent.append(1)
        with SessionLocal() as session:
            if change == "add_key":
                session.add(AIProviderCredential(
                    user_id=user.id, connection_id=connection.id,
                    encrypted_api_key=encrypt_credential(KEY),
                ))
            else:
                current = session.get(AIProviderConnection, (user.id, connection.id))
                assert current is not None
                current.base_url = "http://changed.example/v1"
            session.commit()
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                "name": "get_nutrition_days",
                "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
            }}],
        }, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", reply_then_change)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("changed authorization reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    expected_error = "credential_unavailable" if change == "add_key" else "authorization_changed"
    assert outcome.state == "failed" and outcome.error_code == expected_error
    assert sent == [1]
