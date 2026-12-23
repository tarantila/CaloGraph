from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.generation as generation
import app.ai.openai_tools as api_tools
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import AIProviderState, AIToolCall, ProviderKind, ToolTurnResult
from app.ai.generation import GenerationFailure
from app.ai.routing import AIRoutingService
from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut
from app.database import SessionLocal
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.models import AIProviderCredential, ExpertRun, User
from app.services.credential_crypto import encrypt_credential
from tests.test_ai_connections import KEY
from tests.test_expert_evaluation_runs import _persist_weekend_scenario
from tests.test_expert_runs import _context, _queue_for_connection


@pytest.mark.parametrize("mode", ["chat", "analysis"])
@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("forge_evidence", [False, True])
def test_openai_api_run_executes_allowlisted_tools_and_retains_only_actual_reads(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    routed: bool,
    forge_evidence: bool,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API tool provider", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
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
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=())),
    )
    responses: list[dict[str, object]] = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        responses.append(payload)
        if len(responses) == 1:
            assert payload["response_format"]["json_schema"]["strict"] is True
            names = {item["function"]["name"] for item in payload["tools"]}
            assert names == {
                "get_nutrition_days", "get_period_summary", "compare_periods",
                "get_nutrient_coverage",
            }
            assert "get_meal_evidence" not in names
            assert not names & {"get_weight_history", "get_activity_history", "get_target_history"}
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                    "name": "get_nutrition_days",
                    "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
                }}],
            }, "finish_reason": "tool_calls"}]}
        assert payload["messages"][-1]["role"] == "tool"
        output = json.loads(payload["messages"][-1]["content"])
        evidence_id = output["payload"]["evidence"][0]["id"]
        cited_id = evidence_id if not forge_evidence else evidence_id.replace("tool:1:", "tool:99:")
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic tool-backed answer.", "findings": [{
                    "kind": "observation", "text": "Recorded nutrition evidence.",
                    "evidence_ids": [cited_id],
                }],
                "limitations": [], "follow_up": [],
            }), "tool_calls": None,
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", fake_fetch)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if forge_evidence else "succeeded"), outcome.error_code
    assert outcome.provider_kind == ProviderKind.OPENAI_API
    assert len(responses) == 2
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    reads = stored.context["tool_reads"]
    assert len(reads) == 1
    assert reads[0]["start"] == "2026-12-06" and reads[0]["end"] == "2026-12-06"
    assert reads[0]["evidence"][0]["id"].startswith("nutrition:tool:1:")
    assert (outcome.error_code == "invalid_evidence") is forge_evidence


def test_native_tool_loop_never_falls_back_after_a_tool_round(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API tool provider", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic backup", provider_kind="gemini",
            model_id="synthetic-backup", enabled=True, api_key=KEY,
        ),
    )
    prefs = ExpertPreferencesService(db, owner=user).get()
    for candidate in (connection, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=candidate.id, configuration_version=candidate.configuration_version,
            purpose="nutrition_chat", data_domains=prefs.data_domains,
            include_meal_names=prefs.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (connection, backup)),
    ))
    run_id = _queue_for_connection(db, user, connection, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sends: list[int] = []

    def fake_fetch(_base_url, _path, **_kwargs):
        sends.append(1)
        if len(sends) == 1:
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                    "name": "get_nutrition_days",
                    "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
                }}],
            }, "finish_reason": "tool_calls"}]}
        raise GenerationFailure("unavailable", fallback_safe=True, status=503)

    monkeypatch.setattr(api_tools, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: pytest.fail("unsafe fallback"))
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "unavailable"
    assert sends == [1, 1]
    assert [attempt.state for attempt in outcome.provider_attempts] == ["failed", "skipped"]


def test_api_one_shot_with_no_tool_domain_does_not_force_response_schema(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API one-shot", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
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

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" not in payload and "response_format" not in payload
        return {"choices": [{"message": {
            "role": "assistant", "content": json.dumps({
                "text": "Synthetic one-shot answer.", "findings": [],
                "limitations": [], "follow_up": [],
            }),
        }, "finish_reason": "stop"}]}

    monkeypatch.setattr(generation, "fetch_provider_json", fake_fetch)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


def test_api_safe_first_turn_failure_can_use_its_authorized_fallback(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API primary", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic fallback", provider_kind="gemini",
            model_id="synthetic-backup", enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=user).get()
    for candidate in (api, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=candidate.id, configuration_version=candidate.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (api, backup)),
    ))
    run_id = _queue_for_connection(db, user, api, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sends: list[int] = []

    def fail_before_response(_base_url, _path, **_kwargs):
        sends.append(1)
        raise GenerationFailure("unavailable", fallback_safe=True, status=503)

    monkeypatch.setattr(api_tools, "fetch_provider_json", fail_before_response)
    backup_calls: list[ProviderKind] = []

    def backup_success(kind, **_kwargs):
        backup_calls.append(kind)
        return runs.GenerationResult(
            content=json.dumps({"text": "Authorized fallback.", "findings": []}),
            model_id="synthetic-backup", finish_reason=runs.FinishReason.SUCCESS,
        )

    monkeypatch.setattr(runs, "generate", backup_success)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded"
    assert sends == [1] and backup_calls == [ProviderKind.GEMINI]


def test_foreign_api_continuation_is_rejected_before_any_tool_read(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API tool provider", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    calls: list[int] = []

    def foreign_turn(_owner, _connection, _invocation, _version, _key, turn_request, _timeout, **_preview):
        calls.append(1)
        call = AIToolCall(
            call_id="foreign-call", name="get_nutrition_days",
            arguments_json='{"start":"2026-12-06","end":"2026-12-06"}',
        )
        return ToolTurnResult(
            model_id=turn_request.request.model_id, calls=(call,),
            provider_state=AIProviderState(
                provider=ProviderKind.OPENAI_API,
                model_id=turn_request.request.model_id,
                payload_json=json.dumps({
                    "version": 1,
                    "owner": str(uuid4()),
                    "connection": str(connection.id),
                    "invocation": str(run_id),
                    "configuration_version": connection.configuration_version,
                    "model": turn_request.request.model_id,
                    "fingerprint": api_tools._fingerprint(turn_request.request, turn_request.tools),
                    "round": 0,
                    "assistant": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": call.call_id, "type": "function",
                            "function": {"name": call.name, "arguments": call.arguments_json},
                        }],
                    },
                }),
            ),
        )

    monkeypatch.setattr("app.expert.openai_tools.generate_openai_tool_turn", foreign_turn)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("foreign continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert calls == [1]
    assert stored is not None and stored.state == "failed" and stored.error_code == "invalid_response"


@pytest.mark.parametrize("change", ["key", "consent"])
def test_api_revocation_or_key_rotation_after_response_blocks_first_tool_read(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API tool provider", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sends: list[int] = []

    def fake_fetch(_base_url, _path, **_kwargs):
        sends.append(1)
        with SessionLocal() as mutation_db:
            mutation_owner = mutation_db.get(User, user.id, populate_existing=True)
            assert mutation_owner is not None
            if change == "key":
                credential = mutation_db.get(AIProviderCredential, (user.id, connection.id))
                assert credential is not None
                credential.encrypted_api_key = encrypt_credential("synthetic-rotated-key")
                mutation_db.commit()
            else:
                consent_id = mutation_db.get(ExpertRun, (user.id, run_id)).consent_id
                assert consent_id is not None
                AIConsentService(mutation_db, owner=mutation_owner).revoke(consent_id)
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                "name": "get_nutrition_days",
                "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
            }}],
        }, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("unauthorized continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert sends == [1]
    assert stored is not None and stored.state == "failed"


@pytest.mark.parametrize("change", ["key", "preferences", "consent", "route", "cancel", "deactivate"])
def test_api_tool_loop_rechecks_authorization_before_followup_send(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API tool provider", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=connection.id, enabled=True),),
    ))
    run_id = _queue_for_connection(db, user, connection, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=())),
    )
    sends: list[int] = []

    def fake_fetch(_base_url, _path, **_kwargs):
        sends.append(1)
        return {"choices": [{"message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "synthetic-call", "type": "function", "function": {
                "name": "get_nutrition_days",
                "arguments": '{"start":"2026-12-06","end":"2026-12-06"}',
            }}],
        }, "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(api_tools, "fetch_provider_json", fake_fetch)
    original_execute = runs.NutritionExpertToolExecutor.execute
    reads: list[bool] = []

    def execute_then_change(executor, call):
        result = original_execute(executor, call)
        reads.append(True)
        with SessionLocal() as mutation_db:
            mutation_owner = mutation_db.get(User, user.id, populate_existing=True)
            assert mutation_owner is not None
            if change == "key":
                credential = mutation_db.get(AIProviderCredential, (user.id, connection.id))
                assert credential is not None
                credential.encrypted_api_key = encrypt_credential("synthetic-rotated-key")
                mutation_db.commit()
            elif change == "preferences":
                ExpertPreferencesService(mutation_db, owner=mutation_owner).put(
                    ExpertPreferencesPut(data_domains=("profile",), include_meal_names=False),
                )
            elif change == "consent":
                consent_id = mutation_db.get(ExpertRun, (user.id, run_id)).consent_id
                assert consent_id is not None
                AIConsentService(mutation_db, owner=mutation_owner).revoke(consent_id)
            elif change == "route":
                current = AIRoutingService(mutation_db, owner=mutation_owner).get()
                AIRoutingService(mutation_db, owner=mutation_owner).put(AIRoutingPut(
                    expected_configuration_version=current.configuration_version,
                    entries=(),
                ))
            elif change == "cancel":
                runs.ExpertRunService(mutation_db, owner=mutation_owner).cancel(run_id)
            elif change == "deactivate":
                mutation_owner.is_active = False
                mutation_db.commit()
        return result

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_then_change)
    runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert len(sends) == 1
    assert reads == [True]
    assert stored is not None and stored.state != "succeeded"
