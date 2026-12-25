from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.gemini_tools as gemini_transport
import app.ai.generation as generation
import app.expert.gemini_tools as expert_gemini_tools
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import (
    CONSENT_POLICY_VERSION,
    AIConsentPut,
    ConsentHistory,
)
from app.ai.contracts import AIProviderState, AIToolCall, ProviderKind, ToolTurnResult
from app.ai.generation import GenerationFailure
from app.ai.outbound import OutboundError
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


def _grant_route_candidates(db: Session, owner: User, connections) -> None:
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


def _find_schema_bound(value: object, key: str, expected: int) -> bool:
    if isinstance(value, dict):
        return value.get(key) == expected or any(
            _find_schema_bound(child, key, expected) for child in value.values()
        )
    if isinstance(value, list):
        return any(_find_schema_bound(child, key, expected) for child in value)
    return False


@pytest.mark.parametrize("mode", ["chat", "analysis"])
@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("forge_evidence", [False, True])
def test_gemini_native_run_executes_real_canonical_tool_and_validates_evidence(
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
            label="Synthetic Gemini tool provider", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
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

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        if len(requests) == 1:
            assert "tools" in payload and "toolConfig" in payload
            assert "responseJsonSchema" in payload["generationConfig"]
            assert _find_schema_bound(
                payload["generationConfig"]["responseJsonSchema"], "maxLength", 4000,
            )
            tool_names = {
                tool["name"] for tool in payload["tools"][0]["functionDeclarations"]
            }
            assert {"get_nutrition_days", "get_period_summary", "compare_periods"} <= tool_names
            return {"candidates": [{"content": {"role": "model", "parts": [{
                "functionCall": {
                    **({"id": "synthetic-call-id"} if not routed else {}),
                    "name": "get_nutrition_days",
                    "args": {"start": "2026-12-06", "end": "2026-12-06"},
                },
                "thoughtSignature": "synthetic-signature",
            }]}, "finishReason": "STOP"}]}
        assert payload["contents"][-1]["role"] == "user"
        function_response = payload["contents"][-1]["parts"][0]["functionResponse"]
        assert function_response.get("id") == (None if routed else "synthetic-call-id")
        output = function_response["response"]["output"]
        assert isinstance(output, str)
        parsed_output = json.loads(output)
        evidence_id = parsed_output["payload"]["evidence"][0]["id"]
        cited_id = evidence_id if not forge_evidence else evidence_id.replace("tool:1:", "tool:99:")
        answer = {
            "text": "Synthetic Gemini tool-backed answer.",
            "findings": [{
                "kind": "observation", "text": "Recorded nutrition evidence.",
                "evidence_ids": [cited_id],
            }],
            "limitations": [], "follow_up": [], "conversation_title": None,
        }
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps(answer)}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected one-shot Gemini transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if forge_evidence else "succeeded"), outcome.error_code
    assert outcome.provider_kind == ProviderKind.GEMINI
    assert len(requests) == 2
    assert (
        requests[0]["generationConfig"]["responseJsonSchema"]
        == requests[1]["generationConfig"]["responseJsonSchema"]
    )
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    reads = stored.context["tool_reads"]
    assert len(reads) == 1
    assert reads[0]["start"] == "2026-12-06" and reads[0]["end"] == "2026-12-06"
    assert reads[0]["evidence"][0]["id"].startswith("nutrition:tool:1:")
    assert (outcome.error_code == "invalid_evidence") is forge_evidence


@pytest.mark.parametrize("model_id", ["gemini-2.5-flash", "gemini-unknown", "custom-model"])
def test_ineligible_gemini_model_keeps_one_shot_request_unmodified(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini one-shot", provider_kind="gemini",
            model_id=model_id, enabled=True, api_key=KEY,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    requests: list[dict[str, object]] = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" not in payload and "responseJsonSchema" not in payload["generationConfig"]
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps({
                "text": "Synthetic one-shot answer.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            })}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(generation, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        gemini_transport, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("ineligible model used native tool transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


@pytest.mark.parametrize("model_id", ["gemini-3-synthetic-model", "gemini-4-synthetic-model"])
def test_eligible_gemini_model_without_native_domain_keeps_one_shot_request(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini one-shot", provider_kind="gemini",
            model_id=model_id, enabled=True, api_key=KEY,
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
        assert "tools" not in payload and "responseJsonSchema" not in payload["generationConfig"]
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps({
                "text": "Synthetic profile-only answer.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            })}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(generation, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        gemini_transport, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("eligible model used tools without an enabled native domain"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


def test_gemini_native_answer_over_4000_characters_fails_local_validation(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini tool provider", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(
            build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=()),
        ),
    )
    requests: list[dict[str, object]] = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" in payload
        schema = payload["generationConfig"]["responseJsonSchema"]
        assert _find_schema_bound(schema, "maxLength", 4000)
        if len(requests) == 1:
            return {"candidates": [{
                "content": {"role": "model", "parts": [{
                    "functionCall": {
                        "id": "synthetic-call", "name": "get_nutrition_days",
                        "args": {"start": "2026-12-06", "end": "2026-12-06"},
                    },
                }]},
                "finishReason": "STOP",
            }]}
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps({
                "text": "x" * 4001, "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            })}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("native answer unexpectedly downgraded to one-shot"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert len(requests) == 2
    assert requests[0]["generationConfig"]["responseJsonSchema"] == requests[1]["generationConfig"]["responseJsonSchema"]
    assert outcome.state == "failed" and outcome.error_code == "invalid_response"


def test_gemini_failure_after_accepted_tool_round_never_falls_back(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _persist_weekend_scenario(db, user)
    primary, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini primary", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini backup", provider_kind="gemini",
            model_id="gemini-4-synthetic-model", enabled=True, api_key=KEY,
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
        lambda *_args, **_kwargs: SimpleNamespace(
            build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=()),
        ),
    )
    sends: list[int] = []

    def fail_after_tool_call(_base_url, _path, **_kwargs):
        sends.append(1)
        if len(sends) == 1:
            return {"candidates": [{
                "content": {"role": "model", "parts": [{
                    "functionCall": {
                        "id": "synthetic-call", "name": "get_nutrition_days",
                        "args": {"start": "2026-12-06", "end": "2026-12-06"},
                    },
                }]},
                "finishReason": "STOP",
            }]}
        raise OutboundError("unavailable", fallback_safe=True, status=503)

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fail_after_tool_call)
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: pytest.fail("unsafe fallback after tool read"))
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sends == [1, 1]
    assert outcome.state == "failed" and outcome.error_code == "unavailable"
    assert [attempt.state for attempt in outcome.provider_attempts] == ["failed", "skipped"]


def test_gemini_native_first_send_failure_can_use_authorized_routed_one_shot_fallback(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini 3", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini 2.5", provider_kind="gemini",
            model_id="gemini-2.5-synthetic-model", enabled=True, api_key=KEY,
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
    sends: list[int] = []

    def fail_before_response(_base_url, _path, **_kwargs):
        sends.append(1)
        raise OutboundError("unavailable", fallback_safe=True, status=503)

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fail_before_response)
    fallback_models: list[str] = []

    def fallback_generate(kind, **kwargs):
        fallback_models.append(kwargs["request"].model_id)
        return runs.GenerationResult(
            content=json.dumps({
                "text": "Authorized one-shot fallback.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            }),
            model_id=kwargs["request"].model_id, finish_reason=runs.FinishReason.SUCCESS,
        )

    monkeypatch.setattr(runs, "generate", fallback_generate)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded", (outcome.error_code, fallback_models, [a.error_code for a in outcome.provider_attempts])
    assert sends == [1] and fallback_models == ["gemini-2.5-synthetic-model"]


def test_supported_gemini_fallback_is_native_even_after_ineligible_gemini_candidate(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini 2.5", provider_kind="gemini",
            model_id="gemini-2.5-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    second, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini 4", provider_kind="gemini",
            model_id="gemini-4-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    _grant_route_candidates(db, user, (first, second))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (first, second)),
    ))
    run_id = _queue_for_connection(db, user, first, route_version=route.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    one_shots: list[str] = []

    def initial_failure(kind, **kwargs):
        one_shots.append(kwargs["request"].model_id)
        raise GenerationFailure("unavailable", fallback_safe=True, status=503)

    monkeypatch.setattr(runs, "generate", initial_failure)
    native_requests: list[dict[str, object]] = []

    def native_final(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        native_requests.append(payload)
        assert "tools" in payload
        return {"candidates": [{
            "content": {"role": "model", "parts": [{"text": json.dumps({
                "text": "Native routed fallback.", "findings": [],
                "limitations": [], "follow_up": [], "conversation_title": None,
            })}]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", native_final)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded", outcome.error_code
    assert one_shots == ["gemini-2.5-synthetic-model"]
    assert len(native_requests) == 1


def test_foreign_gemini_continuation_is_rejected_before_any_tool_read(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini tool provider", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
        ),
    )
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    calls: list[int] = []

    def foreign_turn(owner_id, connection_id, invocation_id, version, _key, turn_request, _timeout, **_preview):
        calls.append(1)
        name = "get_nutrition_days"
        arguments = {"start": "2026-12-06", "end": "2026-12-06"}
        call = AIToolCall(
            call_id="foreign-call", name=name,
            arguments_json=json.dumps(arguments, separators=(",", ":")),
        )
        state = {
            "version": 1, "owner": str(uuid4()), "connection": str(connection_id),
            "invocation": str(invocation_id), "configuration_version": version,
            "model": turn_request.request.model_id,
            "fingerprint": gemini_transport._fingerprint(
                turn_request.request, turn_request.tools,
            ),
            "round": 0,
            "parts": [{"functionCall": {"id": "foreign-call", "name": name, "args": arguments}}],
        }
        return ToolTurnResult(
            model_id=turn_request.request.model_id, calls=(call,),
            provider_state=AIProviderState(
                provider=ProviderKind.GEMINI,
                model_id=turn_request.request.model_id,
                payload_json=json.dumps(state, separators=(",", ":")),
            ),
        )

    monkeypatch.setattr(expert_gemini_tools, "generate_gemini_tool_turn", foreign_turn)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("foreign continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert calls == [1]
    assert stored is not None and stored.state == "failed" and stored.error_code == "invalid_response"


@pytest.mark.parametrize("change", ["key", "consent"])
def test_gemini_revocation_or_key_rotation_after_response_blocks_first_read(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini tool provider", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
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
        return {"candidates": [{
            "content": {"role": "model", "parts": [{
                "functionCall": {
                    "id": "synthetic-call", "name": "get_nutrition_days",
                    "args": {"start": "2026-12-06", "end": "2026-12-06"},
                },
            }]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args, **_kwargs: pytest.fail("revoked Gemini continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert sends == [1]
    assert stored is not None and stored.state == "failed"


@pytest.mark.parametrize("change", ["key", "preferences", "consent", "route", "cancel", "deactivate"])
def test_gemini_tool_loop_rechecks_bindings_after_read_before_followup_send(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini tool provider", provider_kind="gemini",
            model_id="gemini-3-synthetic-model", enabled=True, api_key=KEY,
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
        lambda *_args, **_kwargs: SimpleNamespace(
            build=lambda _prefs: _context(end=date(2026, 12, 6), evidence_ids=()),
        ),
    )
    sends: list[int] = []

    def fake_fetch(_base_url, _path, **_kwargs):
        sends.append(1)
        return {"candidates": [{
            "content": {"role": "model", "parts": [{
                "functionCall": {
                    "id": "synthetic-call", "name": "get_nutrition_days",
                    "args": {"start": "2026-12-06", "end": "2026-12-06"},
                },
            }]},
            "finishReason": "STOP",
        }]}

    monkeypatch.setattr(gemini_transport, "fetch_provider_json", fake_fetch)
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
