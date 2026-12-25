from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.anthropic_tools as anthropic_transport
import app.ai.generation as generation
import app.expert.anthropic_tools as expert_anthropic
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import (
    CONSENT_POLICY_VERSION,
    AIConsentPut,
    ConsentHistory,
)
from app.ai.contracts import ProviderKind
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


@pytest.fixture(autouse=True)
def block_unmocked_anthropic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        anthropic_transport, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("Anthropic transport was not mocked"),
    )


def _anthropic_response(content: list[dict[str, object]], stop_reason: str) -> dict[str, object]:
    return {
        "type": "message", "role": "assistant", "model": "synthetic-anthropic-model",
        "content": content, "stop_reason": stop_reason,
        "usage": {"input_tokens": 12, "output_tokens": 8},
    }


def _answer(evidence_id: str) -> str:
    return json.dumps({
        "text": "Synthetic tool-backed answer.",
        "findings": [{
            "kind": "observation", "text": "Recorded nutrition evidence.",
            "evidence_ids": [evidence_id],
        }],
        "limitations": [], "follow_up": [], "conversation_title": None,
    })


def _contains_any_schema_bound(value: object) -> bool:
    unsupported = {"minLength", "maxLength", "maxItems"}
    if isinstance(value, dict):
        if unsupported & value.keys():
            return True
        if "minItems" in value and value["minItems"] not in (0, 1):
            return True
        return any(_contains_any_schema_bound(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_any_schema_bound(child) for child in value)
    return False


@pytest.mark.parametrize("mode", ["chat", "analysis"])
@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("forge_evidence", [False, True])
def test_anthropic_run_executes_tools_and_persists_only_actual_reads(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    mode: str, routed: bool, forge_evidence: bool,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic tool provider", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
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
    original_schema = runs._expert_response_schema()
    original_schema_json = json.dumps(original_schema, sort_keys=True)

    def fake_fetch(_base_url, _path, **kwargs):
        assert kwargs["native"] is True
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert payload["model"] == "synthetic-anthropic-model"
        if len(requests) == 1:
            schema = payload["output_config"]["format"]["schema"]
            assert not _contains_any_schema_bound(schema)
            assert "maxLength" in original_schema["$defs"]["AnswerFinding"]["properties"]["text"]
            assert json.dumps(original_schema, sort_keys=True) == original_schema_json
            assert schema != original_schema
            assert len(payload["tools"]) == 4
            names = {tool["name"] for tool in payload["tools"]}
            assert names == {
                "get_nutrition_days", "get_period_summary", "compare_periods",
                "get_nutrient_coverage",
            }
            return _anthropic_response([
                {"type": "text", "text": "Reading the requested day."},
                {"type": "tool_use", "id": "synthetic-call", "name": "get_nutrition_days",
                 "input": {"start": "2026-12-06", "end": "2026-12-06"}},
            ], "tool_use")
        tool_results = payload["messages"][-1]["content"]
        assert tool_results[0]["type"] == "tool_result"
        output = json.loads(tool_results[0]["content"])
        evidence_id = output["payload"]["evidence"][0]["id"]
        if forge_evidence:
            evidence_id = evidence_id.replace("tool:1:", "tool:99:")
        return _anthropic_response([{"type": "text", "text": _answer(evidence_id)}], "end_turn")

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fake_fetch)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if forge_evidence else "succeeded"), outcome.error_code
    assert outcome.provider_kind == ProviderKind.ANTHROPIC
    assert len(requests) == 2
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    reads = stored.context["tool_reads"]
    assert len(reads) == 1
    assert reads[0]["start"] == "2026-12-06" and reads[0]["end"] == "2026-12-06"
    assert reads[0]["evidence"][0]["id"].startswith("nutrition:tool:1:")
    assert (outcome.error_code == "invalid_evidence") is forge_evidence


def test_anthropic_schema_guidance_does_not_replace_local_answer_limits(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic bounded answer", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context()))
    requests = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert kwargs["native"] is True
        schema = payload["output_config"]["format"]["schema"]
        assert not _contains_any_schema_bound(schema)
        assert payload["tools"]
        assert runs._expert_response_schema()["properties"]["text"]["maxLength"] == 4000
        return _anthropic_response([{"type": "text", "text": json.dumps({
            "text": "x" * 4001, "findings": [], "limitations": [], "follow_up": [],
            "suggested_messages": [], "conversation_title": None,
        })}], "end_turn")

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        generation, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("Expected the native Anthropic transport"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "invalid_response"
    assert len(requests) == 1


def _change_authorization(db_owner_id, run_id, change: str) -> None:
    with SessionLocal() as db:
        owner = db.get(User, db_owner_id)
        assert owner is not None
        if change == "key":
            run = db.get(ExpertRun, (db_owner_id, run_id))
            assert run is not None
            credential = db.get(AIProviderCredential, (db_owner_id, run.connection_id))
            assert credential is not None
            credential.encrypted_api_key = encrypt_credential("synthetic-rotated-key")
        elif change == "consent":
            run = db.get(ExpertRun, (db_owner_id, run_id))
            assert run is not None
            from app.ai.consents import AIConsentService
            AIConsentService(db, owner=owner).revoke(run.consent_id)
        elif change == "preferences":
            ExpertPreferencesService(db, owner=owner).put(ExpertPreferencesPut(
                data_domains=("profile",), include_meal_names=False,
            ))
        elif change == "route":
            routing = AIRoutingService(db, owner=owner).get()
            run = db.get(ExpertRun, (db_owner_id, run_id))
            assert run is not None and run.routing_version is not None
            backup = uuid4()
            backup_connection, _ = ProviderConnectionService(db, owner=owner).put(
                backup, ProviderConnectionPut(
                    label="Synthetic route replacement", provider_kind="gemini",
                    model_id="synthetic-gemini-model", enabled=True, api_key=KEY,
                ),
            )
            AIRoutingService(db, owner=owner).put(AIRoutingPut(
                expected_configuration_version=routing.configuration_version,
                entries=(AIRoutingEntryPut(connection_id=backup_connection.id, enabled=True),),
            ))
        elif change == "cancel":
            runs.ExpertRunService(db, owner=owner).cancel(run_id)
        elif change == "inactive":
            owner.is_active = False
        db.commit()


@pytest.mark.parametrize("change", ["key", "consent"])
def test_anthropic_rechecks_key_and_consent_after_reply_before_first_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic authorization", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context(evidence_ids=())))
    sends = 0

    def fake_fetch(_base_url, _path, **_kwargs):
        nonlocal sends
        sends += 1
        _change_authorization(user.id, run_id, change)
        return _anthropic_response([{
            "type": "tool_use", "id": "synthetic-call", "name": "get_nutrition_days",
            "input": {"start": "2026-12-06", "end": "2026-12-06"},
        }], "tool_use")

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_a, **_k: pytest.fail("authorization changed before read"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sends == 1 and outcome.state == "failed" and outcome.error_code in {
        "authorization_changed", "credential_unavailable",
    }
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and not stored.context.get("tool_reads")


def test_anthropic_foreign_owner_continuation_is_rejected_before_any_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic continuation", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context(evidence_ids=())))
    original_generate = expert_anthropic.generate_anthropic_tool_turn

    def foreign_owner(*args, **kwargs):
        result = original_generate(*args, **kwargs)
        assert result.provider_state is not None
        envelope = json.loads(result.provider_state.payload_json)
        envelope["owner"] = str(uuid4())
        foreign_state = result.provider_state.model_copy(update={
            "payload_json": json.dumps(envelope, separators=(",", ":")),
        })
        return result.model_copy(update={"provider_state": foreign_state})

    monkeypatch.setattr(expert_anthropic, "generate_anthropic_tool_turn", foreign_owner)
    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", lambda *_a, **_k: _anthropic_response([{
        "type": "tool_use", "id": "synthetic-call", "name": "get_nutrition_days",
        "input": {"start": "2026-12-06", "end": "2026-12-06"},
    }], "tool_use"))
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_a, **_k: pytest.fail("foreign continuation reached tool reader"),
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "invalid_response"
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and not stored.context.get("tool_reads")


@pytest.mark.parametrize("change", ["key", "preferences", "route", "consent", "cancel", "inactive"])
def test_anthropic_rechecks_all_authorization_before_followup_send(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _persist_weekend_scenario(db, user)
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic routed authorization", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic route backup", provider_kind="gemini",
            model_id="synthetic-gemini-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=connection.id, enabled=True),
                 AIRoutingEntryPut(connection_id=backup.id, enabled=True)),
    ))
    run_id = _queue_for_connection(db, user, connection, route_version=routing.configuration_version)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context(evidence_ids=())))
    sends = 0
    original_execute = runs.NutritionExpertToolExecutor.execute

    def execute_then_change(executor, call):
        result = original_execute(executor, call)
        _change_authorization(user.id, run_id, change)
        return result

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_then_change)

    def fake_fetch(_base_url, _path, **_kwargs):
        nonlocal sends
        sends += 1
        if sends == 1:
            return _anthropic_response([{
                "type": "tool_use", "id": "synthetic-call", "name": "get_nutrition_days",
                "input": {"start": "2026-12-06", "end": "2026-12-06"},
            }], "tool_use")
        pytest.fail("authorization change did not block follow-up send")

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fake_fetch)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sends == 1 and outcome.state in {"failed", "cancelled"}
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and not stored.context.get("tool_reads")


def test_anthropic_without_tool_domains_remains_one_shot_without_schema(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic one-shot", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("profile",), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context()))
    requests: list[dict[str, object]] = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        assert "tools" not in payload and "output_config" not in payload
        return {
            "content": [{"type": "text", "text": json.dumps({
                "text": "One shot.", "findings": [], "limitations": [], "follow_up": [],
            })}],
            "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    monkeypatch.setattr(generation, "fetch_provider_json", fake_fetch)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and len(requests) == 1


def test_anthropic_safe_initial_failure_can_fallback_but_accepted_tool_round_cannot(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic primary", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini backup", provider_kind="gemini",
            model_id="synthetic-gemini-model", enabled=True, api_key=KEY,
        ),
    )
    prefs = ExpertPreferencesService(db, owner=user).get()
    for candidate in (primary, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=candidate.id, configuration_version=candidate.configuration_version,
            purpose="nutrition_chat", data_domains=prefs.data_domains,
            include_meal_names=prefs.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (primary, backup)),
    ))
    run_id = _queue_for_connection(db, user, primary, route_version=route.configuration_version)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context()))
    sends = 0

    def fail_before_response(*_args, **_kwargs):
        nonlocal sends
        sends += 1
        raise OutboundError("unavailable", status=503, fallback_safe=True)

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fail_before_response)
    monkeypatch.setattr(generation, "fetch_provider_json", lambda *_a, **_k: {
        "candidates": [{"content": {"parts": [{"text": _answer("nutrition:2026-01")}]}, "finishReason": "STOP"}],
    })
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sends == 1 and outcome.state == "succeeded"
    assert [attempt.state for attempt in outcome.provider_attempts] == ["failed", "succeeded"]


def test_anthropic_failure_after_accepted_tool_round_never_falls_back(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _persist_weekend_scenario(db, user)
    primary, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Anthropic primary", provider_kind="anthropic",
            model_id="synthetic-anthropic-model", enabled=True, api_key=KEY,
        ),
    )
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic Gemini backup", provider_kind="gemini",
            model_id="synthetic-gemini-model", enabled=True, api_key=KEY,
        ),
    )
    prefs = ExpertPreferencesService(db, owner=user).get()
    for candidate in (primary, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=candidate.id, configuration_version=candidate.configuration_version,
            purpose="nutrition_chat", data_domains=prefs.data_domains,
            include_meal_names=prefs.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (primary, backup)),
    ))
    run_id = _queue_for_connection(db, user, primary, route_version=route.configuration_version)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context(evidence_ids=())))
    sends = 0

    def fake_fetch(_base_url, _path, **_kwargs):
        nonlocal sends
        sends += 1
        if sends == 1:
            return _anthropic_response([{
                "type": "tool_use", "id": "synthetic-call", "name": "get_nutrition_days",
                "input": {"start": "2026-12-06", "end": "2026-12-06"},
            }], "tool_use")
        raise OutboundError("unavailable", status=503, fallback_safe=True)

    monkeypatch.setattr(anthropic_transport, "fetch_provider_json", fake_fetch)
    monkeypatch.setattr(generation, "fetch_provider_json", lambda *_a, **_k: pytest.fail("unsafe fallback"))
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sends == 2 and outcome.state == "failed" and outcome.error_code == "unavailable"
    assert [attempt.state for attempt in outcome.provider_attempts] == ["failed", "skipped"]
