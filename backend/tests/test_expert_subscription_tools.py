from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

import app.ai.openai_tools as ai_openai_tools
import app.ai.subscription_tools as subscription_adapter
import app.expert.runs as runs
import app.expert.subscription_tools as expert_tools
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import (
    AIMessage,
    AIProviderState,
    AIToolCall,
    FinishReason,
    GenerationRequest,
    GenerationResult,
    ProviderKind,
    ToolTurnResult,
)
from app.ai.outbound import OutboundError
from app.ai.routing import AIRoutingService
from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut
from app.ai.subscription_generation import SubscriptionGenerationFailure
from app.expert.chat_contracts import AnswerFinding, ExpertAnswer
from app.expert.contracts import (
    NUTRITION_METRICS,
    ActivityHistoryDay,
    ActivityHistoryEvidence,
    ActivityHistoryPage,
    ComparePeriodEvidence,
    ComparePeriodsPage,
    MealEvidenceEntry,
    MealEvidencePage,
    NutrientCoverageContributor,
    NutrientCoverageEvidence,
    NutrientCoveragePage,
    NutritionDay,
    NutritionDaysPage,
    NutritionEvidence,
    NutritionValues,
    PeriodSummaryData,
    PeriodSummaryEvidence,
    PeriodSummaryMetric,
    PeriodSummaryPage,
    PeriodSummaryProvider,
    TargetHistoryDay,
    TargetHistoryEvidence,
    TargetHistoryPage,
    WeightHistoryDay,
    WeightHistoryEvidence,
    WeightHistoryPage,
)
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.tools import ToolSuccess
from app.models import AIProviderConnection, ExpertRun, SubscriptionCredential, User
from tests.test_ai_connections import KEY
from tests.test_ai_subscription_tools import _grant, _stream
from tests.test_expert_runs import _context, _plan_connection, _queue_for_connection, _success


@pytest.fixture(scope="module", autouse=True)
def block_unmocked_openai_transport():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        ai_openai_tools, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected live OpenAI API transport"),
    )
    yield
    monkeypatch.undo()


def _fail_openai_native_turn(calls: list[bool], *, fallback_safe: bool = True):
    def fail(*_args, **_kwargs):
        calls.append(True)
        raise OutboundError("unavailable", fallback_safe=fallback_safe)

    return fail


def test_response_schema_is_private_strict_copy_of_public_answer_schema() -> None:
    public = ExpertAnswer.model_json_schema()
    schema = runs._expert_response_schema()

    def assert_closed(value):
        if isinstance(value, dict):
            assert "default" not in value
            if value.get("type") == "object" or isinstance(value.get("properties"), dict):
                assert value["required"] == list(value.get("properties", {}))
                assert value["additionalProperties"] is False
            for child in value.values():
                assert_closed(child)
        elif isinstance(value, list):
            for child in value:
                assert_closed(child)

    assert_closed(schema)
    assert public == ExpertAnswer.model_json_schema()
    assert schema["properties"]["conversation_title"]["anyOf"]
    assert schema["properties"]["presentation"]["enum"] == ["sections", "narrative"]
    assert schema["properties"]["suggested_messages"]["maxItems"] == 4
    assert schema["properties"]["suggested_messages"]["items"]["maxLength"] == 500
    assert "new responses must use an empty list" in schema["properties"]["follow_up"]["description"]


@pytest.mark.parametrize("mode", ["chat", "analysis"])
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("prior_analysis", [False, True])
def test_assembled_subscription_request_reaches_transport_once(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, mode: str, native: bool,
    prior_analysis: bool,
) -> None:
    import app.ai.subscription_generation as one_shot_adapter

    domains = ("nutrition", "targets", "weight", "activity", "profile", "health_context") if native else ("profile",)
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=domains, include_meal_names=native,
    ))
    user.language = "de"
    db.commit()
    plan = _plan_connection(db, user)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    sent: list[dict[str, object]] = []
    lengths: list[int] = []
    original_turn = subscription_adapter.generate_subscription_turn
    original_generate = runs.generate

    def native_turn(grant, turn_request, timeout, **_preview):
        lengths.append(len(turn_request.request.system_instruction))
        return original_turn(grant, turn_request, timeout, **_preview)

    def one_shot(*args, **kwargs):
        lengths.append(len(kwargs["request"].system_instruction))
        return original_generate(*args, **kwargs)

    @contextmanager
    def fetch(_token, _workspace, body, *, timeout_seconds):
        assert 1 <= timeout_seconds <= 60
        sent.append(json.loads(body))
        answer = json.dumps({"presentation": "narrative", "text": "Synthetic answer.", "findings": []})
        yield _stream([{
            "id": "synthetic-final", "type": "message", "role": "assistant", "status": "completed",
            "phase": "final_answer", "content": [{"type": "output_text", "text": answer}],
        }])

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    monkeypatch.setattr(runs, "generate", one_shot)
    monkeypatch.setattr(subscription_adapter, "fetch_chatgpt_subscription_events", fetch)
    monkeypatch.setattr(one_shot_adapter, "fetch_chatgpt_subscription_events", fetch)
    if prior_analysis:
        prior_id = _queue_for_connection(db, user, plan, mode="analysis")
        runs.execute_run(user.id, prior_id)
        prior = runs.ExpertRunService(db, owner=user).get_run(prior_id)
        assert prior.state == "succeeded", prior.error_code
        sent.clear()
        lengths.clear()
    run_id = _queue_for_connection(
        db, user, plan, mode=mode, message="Sag mal was zum Wochenvergleich der letzten Wochen",
    )
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert len(sent) == 1, (lengths, outcome.error_code)
    assert len(lengths) == 1 and lengths[0] <= (6_500 if native else 7_900)
    assert outcome.state == "succeeded", outcome.error_code
    instruction = sent[0]["instructions"]
    assert f'"generate_conversation_title": {str(mode == "chat").lower()}' in instruction
    if prior_analysis:
        assert '"previous_check_in_coverage_end": "2026-01-02"' in instruction
    else:
        assert '"previous_check_in_coverage_end": null' in instruction
    schema = sent[0]["text"]["format"]["schema"]
    assert schema["properties"]["presentation"]["enum"] == ["sections", "narrative"]
    assert schema["additionalProperties"] is False
    if native:
        assert "get_meal_evidence" in {tool["name"] for tool in sent[0]["tools"]}
        assert "actual" in schema["$defs"]["AnswerFinding"]["properties"]["evidence_ids"]["description"]
    else:
        assert sent[0]["tools"] == []


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("forged", [False, True])
def test_native_meal_tool_round_accepts_only_its_actual_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, fallback: bool, forged: bool,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=True,
    ))
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(
                AIRoutingEntryPut(connection_id=api.id, enabled=True),
                AIRoutingEntryPut(connection_id=plan.id, enabled=True),
            ),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=routing.configuration_version)
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    else:
        run_id = _queue_for_connection(db, user, plan)

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(call_id=call.call_id, payload=_meal_page()),
    )
    provider_turns = []

    def native_turn(grant, turn_request, timeout_seconds, **_preview):
        provider_turns.append(turn_request)
        assert grant.user_id == user.id and timeout_seconds <= 60
        assert "get_meal_evidence" in {tool.name for tool in turn_request.tools}
        assert len(turn_request.request.system_instruction.encode("utf-8")) <= 8_000
        if len(provider_turns) == 1:
            call = AIToolCall(
                call_id="meal-call", name="get_meal_evidence",
                arguments_json='{"date":"2026-01-02","page_size":10}',
            )
            return ToolTurnResult(
                model_id=turn_request.request.model_id, calls=(call,),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN, model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": turn_request.request.model_id,
                        "items": [{
                            "id": "meal-item", "type": "function_call", "status": "completed",
                            "call_id": "meal-call", "name": "get_meal_evidence",
                            "arguments": call.arguments_json,
                        }],
                    }),
                ),
            )
        output = json.loads(turn_request.exchanges[0].outputs[0].content)
        meal = output["payload"]["meals"][0]
        assert meal["id"] == "nutrition:tool:1:meal:2026-01-02:00000000-0000-0000-0000-00000000002a"
        assert meal["serving_amount"] == "1.250"
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "Synthetic named meal evidence.", "findings": [{
                        "kind": "observation", "text": "The meal is listed.",
                        "evidence_ids": ["nutrition:tool:99:meal:2026-01-02:00000000-0000-0000-0000-00000000002a"]
                        if forged else [meal["id"]],
                    }],
                }),
                model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert len(provider_turns) == 2
    if fallback:
        assert len(api_turns) == 1
    assert outcome.state == ("failed" if forged else "succeeded")
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    saved = stored.context["tool_reads"]
    assert saved[0]["meals"][0]["id"] == "nutrition:tool:1:meal:2026-01-02:00000000-0000-0000-0000-00000000002a"
    if forged:
        assert outcome.error_code == "invalid_evidence" and outcome.answer is None
    else:
        assert outcome.answer is not None
        assert outcome.answer.findings[0].evidence_ids == (
            "nutrition:tool:1:meal:2026-01-02:00000000-0000-0000-0000-00000000002a",
        )


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("forged", [False, True])
def test_native_nutrient_coverage_tool_round_accepts_only_actual_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, fallback: bool, forged: bool,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=False,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(
                AIRoutingEntryPut(connection_id=api.id, enabled=True),
                AIRoutingEntryPut(connection_id=plan.id, enabled=True),
            ),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=routing.configuration_version)
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    else:
        run_id = _queue_for_connection(db, user, plan)

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(call_id=call.call_id, payload=_nutrient_coverage_page()),
    )
    provider_turns = []

    def native_turn(grant, turn_request, timeout_seconds, **_preview):
        provider_turns.append(turn_request)
        assert grant.user_id == user.id and timeout_seconds <= 60
        assert "get_nutrient_coverage" in {tool.name for tool in turn_request.tools}
        assert "get_meal_evidence" not in {tool.name for tool in turn_request.tools}
        if len(provider_turns) == 1:
            call = AIToolCall(
                call_id="coverage-call", name="get_nutrient_coverage",
                arguments_json='{"start":"2026-01-02","end":"2026-01-02","metric_key":"vitamin_c_mg"}',
            )
            return ToolTurnResult(
                model_id=turn_request.request.model_id, calls=(call,),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN, model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": turn_request.request.model_id,
                        "items": [{
                            "id": "coverage-item", "type": "function_call", "status": "completed",
                            "call_id": call.call_id, "name": call.name,
                            "arguments": call.arguments_json,
                        }],
                    }),
                ),
            )
        output = json.loads(turn_request.exchanges[0].outputs[0].content)
        record = output["payload"]["evidence"][0]
        evidence_id = record["id"]
        assert evidence_id == "nutrition:tool:1:nutrient:2026-01-02:2026-01-02:vitamin_c_mg"
        assert record["total"] == "12.345" and "series" not in output["payload"]
        cited_id = "nutrition:tool:99:nutrient:2026-01-02:2026-01-02:vitamin_c_mg" if forged else evidence_id
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "Synthetic nutrient coverage observation.", "findings": [{
                        "kind": "observation", "text": "A nutrient value was recorded.",
                        "evidence_ids": [cited_id],
                    }],
                }),
                model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert len(provider_turns) == 2
    if fallback:
        assert len(api_turns) == 1
    assert outcome.state == ("failed" if forged else "succeeded")
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    saved = stored.context["tool_reads"]
    assert saved[0]["evidence"][0]["id"] == (
        "nutrition:tool:1:nutrient:2026-01-02:2026-01-02:vitamin_c_mg"
    )
    if forged:
        assert outcome.error_code == "invalid_evidence" and outcome.answer is None
    else:
        assert outcome.answer is not None
        assert outcome.answer.findings[0].evidence_ids == (
            "nutrition:tool:1:nutrient:2026-01-02:2026-01-02:vitamin_c_mg",
        )


def test_period_summary_success_payload_uses_only_actual_run_local_evidence() -> None:
    result, snapshot = expert_tools._success_payload(
        ToolSuccess(call_id="summary-call", payload=_period_summary_page()), 4,
    )
    evidence = next(item for item in snapshot["evidence"] if item["metric"] == "protein_g")
    assert evidence["id"] == "nutrition:tool:4:summary:2026-01-02:2026-01-02:protein_g"
    assert evidence["total"] == "2.5"
    assert not {"days", "meals", "targets"} & set(snapshot)
    assert result["payload"]["evidence"] == snapshot["evidence"]


def test_native_period_summary_round_records_bounded_live_evidence(monkeypatch) -> None:
    grant = _grant()
    sends, authorized = [], []

    def native_turn(grant, request, timeout, **_preview):
        sends.append(request)
        assert "get_period_summary" in {item.name for item in request.tools}
        if len(sends) == 1:
            call = AIToolCall(
                call_id="summary-call", name="get_period_summary",
                arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
            )
            return ToolTurnResult(
                model_id=request.request.model_id, calls=(call,),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN, model_id=request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": request.request.model_id,
                        "items": [{
                            "id": "summary-item", "type": "function_call", "status": "completed",
                            "call_id": call.call_id, "name": call.name,
                            "arguments": call.arguments_json,
                        }],
                    }),
                ),
            )
        output = json.loads(request.exchanges[0].outputs[0].content)
        assert len(output["payload"]["evidence"]) == 7
        assert "days" not in output["payload"] and "meals" not in output["payload"]
        return ToolTurnResult(model_id=request.request.model_id, final=_success())

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    final, evidence_ids = expert_tools.execute_subscription_tool_turns(
        grant, _loop_request(), timeout_seconds=30,
        authorize_send=lambda snapshots: authorized.append(snapshots),
        authorize_read=lambda: None,
        execute_call=lambda call: ToolSuccess(call_id=call.call_id, payload=_period_summary_page()),
    )
    assert final.finish_reason == FinishReason.SUCCESS
    assert len(sends) == 2
    assert len(evidence_ids) == 7
    assert all(item.startswith("nutrition:tool:1:summary:") for item in evidence_ids)
    assert len(authorized) == 2 and len(authorized[1]) == 1


def test_compare_periods_success_payload_rewrites_only_actual_top_level_evidence() -> None:
    result, snapshot = expert_tools._success_payload(
        ToolSuccess(call_id="compare-call", payload=_compare_periods_page()), 3,
    )
    evidence = next(item for item in snapshot["evidence"] if item["metric"] == "protein_g")
    assert evidence["id"].startswith("nutrition:tool:3:compare:")
    assert evidence["baseline"]["mean"] == "2.5"
    assert evidence["comparison"]["mean"] == "5"
    assert evidence["mean_difference"] == "2.5"
    assert snapshot["baseline"]["providers"][0]["provider_key"] == "apple_health"
    assert result["payload"]["evidence"] == snapshot["evidence"]


def test_native_compare_periods_round_uses_fresh_nutrition_tool_and_actual_evidence(monkeypatch) -> None:
    grant = _grant()
    sends, authorized = [], []

    def native_turn(grant, request, timeout, **_preview):
        sends.append(request)
        assert "compare_periods" in {item.name for item in request.tools}
        if len(sends) == 1:
            call = AIToolCall(
                call_id="compare-call", name="compare_periods",
                arguments_json=(
                    '{"baseline_start":"2026-01-02","baseline_end":"2026-01-02",'
                    '"comparison_start":"2026-01-04","comparison_end":"2026-01-04"}'
                ),
            )
            return ToolTurnResult(
                model_id=request.request.model_id, calls=(call,),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN, model_id=request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": request.request.model_id,
                        "items": [{
                            "id": "compare-item", "type": "function_call", "status": "completed",
                            "call_id": call.call_id, "name": call.name,
                            "arguments": call.arguments_json,
                        }],
                    }),
                ),
            )
        output = json.loads(request.exchanges[0].outputs[0].content)
        assert len(output["payload"]["evidence"]) == 7
        assert output["payload"]["evidence"][1]["mean_difference"] == "2.5"
        return ToolTurnResult(model_id=request.request.model_id, final=_success())

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    final, evidence_ids = expert_tools.execute_subscription_tool_turns(
        grant, _loop_request(), timeout_seconds=30,
        authorize_send=lambda snapshots: authorized.append(snapshots),
        authorize_read=lambda: None,
        execute_call=lambda call: ToolSuccess(call_id=call.call_id, payload=_compare_periods_page()),
    )
    assert final.finish_reason == FinishReason.SUCCESS
    assert len(sends) == 2 and len(evidence_ids) == 7
    assert all(item.startswith("nutrition:tool:1:compare:") for item in evidence_ids)
    assert len(authorized) == 2 and len(authorized[1]) == 1


def test_meal_name_preference_change_after_read_prevents_resend_and_persistence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=True,
    ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )

    def execute_and_revoke(self, call):
        ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
            data_domains=("nutrition",), include_meal_names=False,
        ))
        return ToolSuccess(call_id=call.call_id, payload=_meal_page())

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_and_revoke)
    calls = []

    def native_turn(grant, turn_request, _timeout, **_preview):
        calls.append(turn_request)
        assert "get_meal_evidence" in {tool.name for tool in turn_request.tools}
        call = AIToolCall(
            call_id="meal-call", name="get_meal_evidence",
            arguments_json='{"date":"2026-01-02"}',
        )
        return ToolTurnResult(
            model_id=turn_request.request.model_id, calls=(call,),
            provider_state=AIProviderState(
                provider=ProviderKind.CHATGPT_PLAN, model_id=turn_request.request.model_id,
                payload_json=json.dumps({
                    "version": 1, "owner": str(grant.user_id),
                    "connection": str(grant.connection_id),
                    "credential_version": grant.credential_version,
                    "model": turn_request.request.model_id,
                    "items": [{
                        "id": "meal-item", "type": "function_call", "status": "completed",
                        "call_id": "meal-call", "name": call.name,
                        "arguments": call.arguments_json,
                    }],
                }),
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    assert len(calls) == 1
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and "tool_reads" not in stored.context


def test_activity_consent_revocation_after_read_prevents_resend_and_persistence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("activity",), include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )

    def execute_and_revoke(_self, call):
        run = db.get(ExpertRun, (user.id, run_id))
        assert run is not None
        AIConsentService(db, owner=user).revoke(run.consent_id)
        return ToolSuccess(call_id=call.call_id, payload=_activity_page())

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", execute_and_revoke)
    calls = []

    def native_turn(grant, turn_request, _timeout, **_preview):
        calls.append(turn_request)
        assert [tool.name for tool in turn_request.tools] == ["get_activity_history"]
        return _call_turn(grant, turn_request.request.model_id, tool_name="get_activity_history")

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    stored = db.get(ExpertRun, (user.id, run_id))
    assert len(calls) == 1
    assert outcome.state == "failed" and outcome.error_code == "authorization_changed"
    assert stored is not None and "tool_reads" not in stored.context


def test_suggested_messages_are_optional_compatible_and_bounded() -> None:
    legacy = ExpertAnswer.model_validate({"text": "Historical answer", "follow_up": ["Was ist dein Ziel?"]})
    assert legacy.suggested_messages == ()
    assert legacy.follow_up == ("Was ist dein Ziel?",)
    assert ExpertAnswer(text="Answer").suggested_messages == ()
    assert ExpertAnswer(text="Answer", suggested_messages=("  Ich möchte mein Gewicht halten.  ",)).suggested_messages == (
        "Ich möchte mein Gewicht halten.",
    )
    for invalid in ("   ", "x" * 501, "bad\x00text"):
        with pytest.raises(ValueError):
            ExpertAnswer(text="Answer", suggested_messages=(invalid,))
    with pytest.raises(ValueError):
        ExpertAnswer(text="Answer", suggested_messages=tuple("Option" for _ in range(5)))


def test_prior_assistant_history_stays_well_formed_structured_json() -> None:
    answer = ExpertAnswer(
        text='Prior answer with "quotes", \n and Grün.',
        findings=(AnswerFinding(
            kind="guidance", text="A complete prior finding.", evidence_ids=(),
        ),),
        limitations=("Historical context only.",),
    )
    encoded = runs._history_answer(answer)
    restored = ExpertAnswer.model_validate_json(encoded)
    assert restored.text == answer.text
    assert restored.findings == answer.findings
    assert restored.limitations == answer.limitations
    assert len(encoded.encode("utf-8")) <= 7_800


def test_answer_presentation_defaults_and_round_trips() -> None:
    legacy = ExpertAnswer.model_validate({"text": "Historical answer"})
    assert legacy.presentation == "sections"
    answer = ExpertAnswer(text="Complete answer", presentation="narrative")
    assert ExpertAnswer.model_validate_json(runs._history_answer(answer)) == answer
    with pytest.raises(ValueError):
        ExpertAnswer.model_validate({"text": "Answer", "presentation": "unknown"})


def test_oversized_prior_answer_keeps_only_whole_structured_components() -> None:
    answer = ExpertAnswer(
        presentation="narrative",
        text="Prior text.",
        findings=tuple(AnswerFinding(
            kind="guidance", text=f"Whole finding {index}." + "x" * 2_400, evidence_ids=(),
        ) for index in range(4)),
        limitations=("An omitted component.",),
    )
    encoded = runs._history_answer(answer)
    restored = ExpertAnswer.model_validate_json(encoded)
    assert restored.presentation == "narrative"
    assert restored.text == answer.text
    assert 0 < len(restored.findings) < len(answer.findings)
    assert all(finding.text.endswith("x" * 2_400) for finding in restored.findings)
    assert restored.limitations == answer.limitations


def _page() -> NutritionDaysPage:
    return NutritionDaysPage(
        start=date(2026, 1, 2), end=date(2026, 1, 2), timezone="Europe/Berlin",
        days=(NutritionDay(
            date=date(2026, 1, 2), provider_key="synthetic-food", values=NutritionValues(
                dietary_energy_kcal=Decimal("0"), protein_g=Decimal("42.50"),
                carbohydrates_g=None, fat_g=None, fiber_g=None, sugar_g=None,
                saturated_fat_g=None,
            ),
        ),),
        evidence=(NutritionEvidence(
            id="nutrition:2026-01-02:protein_g", date=date(2026, 1, 2),
            provider_key="synthetic-food", metric="protein_g", value=Decimal("42.50"), unit="g",
        ),),
        next_after=None,
    )


def _weight_page() -> WeightHistoryPage:
    return WeightHistoryPage(
        start=date(2026, 1, 2), end=date(2026, 1, 2), timezone="Europe/Berlin",
        selected_provider="withings",
        days=(WeightHistoryDay(
            date=date(2026, 1, 2), value_kg=Decimal("70.125"), provider_key="withings",
        ),),
        evidence=(WeightHistoryEvidence(
            id="weight:2026-01-02:weight_kg", date=date(2026, 1, 2),
            provider_key="withings", value=Decimal("70.125"),
        ),),
        next_after=None,
    )


def _activity_page() -> ActivityHistoryPage:
    return ActivityHistoryPage(
        start=date(2026, 1, 2), end=date(2026, 1, 2), timezone="Europe/Berlin",
        selected_provider="apple_health",
        days=(ActivityHistoryDay(
            date=date(2026, 1, 2), active_energy_kcal=Decimal("0.000"), provider_key="apple_health",
        ),),
        evidence=(ActivityHistoryEvidence(
            id="activity:2026-01-02:active_energy_kcal", date=date(2026, 1, 2),
            provider_key="apple_health", value=Decimal("0.000"),
        ),), next_after=None,
    )


def _meal_page() -> MealEvidencePage:
    identifier = UUID(int=42)
    return MealEvidencePage(
        date=date(2026, 1, 2), timezone="Europe/Berlin", provider_key="apple_health",
        meals=(MealEvidenceEntry(
            id=f"nutrition:meal:2026-01-02:{identifier}",
            event_id=identifier, date=date(2026, 1, 2), provider_key="apple_health",
            display_name="Synthetic lunch", meal_type="lunch", local_time="12:30",
            serving_amount=Decimal("1.250"), serving_unit="portion",
            dietary_energy_kcal=Decimal("123.450"), protein_g=Decimal("0"),
            carbohydrates_g=None, fat_g=None, fiber_g=None, sugar_g=None, saturated_fat_g=None,
        ),), next_after=None,
    )


def _nutrient_coverage_page() -> NutrientCoveragePage:
    return NutrientCoveragePage(
        start=date(2026, 1, 2), end=date(2026, 1, 2), timezone="Europe/Berlin",
        evidence=(NutrientCoverageEvidence(
            id="nutrition:nutrient:2026-01-02:2026-01-02:vitamin_c_mg",
            metric="vitamin_c_mg", label="Vitamin C", unit="mg",
            total=Decimal("12.345"), days_with_data=1,
            nutrition_days_with_data=1, calendar_days=1,
            coverage_percent=Decimal("100"), mean_recorded=Decimal("12.345"),
            contributors=(NutrientCoverageContributor(provider_key="apple_health", days_with_data=1),),
        ),),
    )


def _period_summary_page() -> PeriodSummaryPage:
    start = end = date(2026, 1, 2)
    metrics = tuple(PeriodSummaryMetric(
        metric=metric, count=(1 if metric == "protein_g" else 0),
        total=(Decimal("2.5") if metric == "protein_g" else None),
        mean=(Decimal("2.5") if metric == "protein_g" else None),
        unit="kcal" if metric == "dietary_energy_kcal" else "g",
    ) for metric in NUTRITION_METRICS)
    evidence = tuple(PeriodSummaryEvidence(
        id=f"nutrition:summary:{start}:{end}:{item.metric}", metric=item.metric,
        count=item.count, total=item.total, mean=item.mean, unit=item.unit,
    ) for item in metrics)
    return PeriodSummaryPage(
        start=start, end=end, timezone="Europe/Berlin", calendar_days=1,
        nutrition_days_with_data=1, metrics=metrics,
        providers=(PeriodSummaryProvider(provider_key="apple_health", days_with_data=1),),
        evidence=evidence,
    )


def _compare_periods_page() -> ComparePeriodsPage:
    baseline_start = date(2026, 1, 2)
    comparison_start = date(2026, 1, 4)
    baseline_metrics = tuple(PeriodSummaryMetric(
        metric=metric, count=(1 if metric == "protein_g" else 0),
        total=(Decimal("2.5") if metric == "protein_g" else None),
        mean=(Decimal("2.5") if metric == "protein_g" else None),
        unit="kcal" if metric == "dietary_energy_kcal" else "g",
    ) for metric in NUTRITION_METRICS)
    comparison_metrics = tuple(PeriodSummaryMetric(
        metric=metric, count=(1 if metric == "protein_g" else 0),
        total=(Decimal("5") if metric == "protein_g" else None),
        mean=(Decimal("5") if metric == "protein_g" else None),
        unit="kcal" if metric == "dietary_energy_kcal" else "g",
    ) for metric in NUTRITION_METRICS)
    baseline = PeriodSummaryData(
        start=baseline_start, end=baseline_start, timezone="Europe/Berlin",
        calendar_days=1, nutrition_days_with_data=1, metrics=baseline_metrics,
        providers=(PeriodSummaryProvider(provider_key="apple_health", days_with_data=1),),
    )
    comparison = PeriodSummaryData(
        start=comparison_start, end=comparison_start, timezone="Europe/Berlin",
        calendar_days=1, nutrition_days_with_data=1, metrics=comparison_metrics,
        providers=(PeriodSummaryProvider(provider_key="apple_health", days_with_data=1),),
    )
    return ComparePeriodsPage(
        start=baseline_start, end=comparison_start, timezone="Europe/Berlin",
        baseline=baseline, comparison=comparison,
        evidence=tuple(ComparePeriodEvidence(
            id=f"nutrition:compare:{baseline_start}:{baseline_start}:{comparison_start}:{comparison_start}:{metric}",
            metric=metric, unit=baseline_metric.unit,
            baseline=baseline_metric, comparison=comparison_metric,
            mean_difference=(
                comparison_metric.mean - baseline_metric.mean
                if comparison_metric.mean is not None and baseline_metric.mean is not None else None
            ),
        ) for metric, baseline_metric, comparison_metric in zip(
            NUTRITION_METRICS, baseline_metrics, comparison_metrics, strict=True,
        )),
    )


def _target_history_page() -> TargetHistoryPage:
    return TargetHistoryPage(
        start=date(2026, 1, 2), end=date(2026, 1, 2), timezone="Europe/Berlin",
        days=(TargetHistoryDay(date=date(2026, 1, 2), evidence_id="targets:2026-01-02:base"),),
        evidence=(TargetHistoryEvidence(
            id="targets:2026-01-02:base", date=date(2026, 1, 2),
            valid_from=date(2026, 1, 1), valid_to=None,
            calories_kcal=Decimal("1800.000"), maintenance_kcal=None,
            protein_g=Decimal("0.000"), carbs_g=None, fat_g=None, fiber_g=None,
        ),), next_after=None,
    )


@pytest.mark.parametrize("fallback", [False, True])
def test_targets_only_subscription_uses_native_tool_and_actual_target_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, fallback: bool,
) -> None:
    expert_tools._result_output(
        ToolSuccess(call_id="call-1", payload=_target_history_page()), 1, "get_target_history",
    )
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(data_domains=("targets",), include_meal_names=False))
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=False,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=api.id, enabled=True),
                     AIRoutingEntryPut(connection_id=plan.id, enabled=True)),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=routing.configuration_version)
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    else:
        run_id = _queue_for_connection(db, user, plan)

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(call_id=call.call_id, payload=_target_history_page()),
    )
    sent = []

    def native_turn(grant, turn_request, _timeout, **_preview):
        sent.append(turn_request)
        assert [tool.name for tool in turn_request.tools] == ["get_target_history"]
        assert "historical base-target" in turn_request.request.system_instruction
        if len(sent) == 1:
            return _call_turn(grant, turn_request.request.model_id, "get_target_history")
        output = json.loads(turn_request.exchanges[0].outputs[0].content)
        evidence = output["payload"]["evidence"][0]
        assert evidence["id"] == "targets:tool:1:2026-01-02:base"
        assert output["payload"]["days"][0]["evidence_id"] == evidence["id"]
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "The base calorie target was recorded.",
                    "findings": [{
                        "kind": "observation", "text": "The target is 1800 kcal.",
                        "evidence_ids": [evidence["id"]],
                    }],
                }),
                model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    assert len(sent) == 2, runs.ExpertRunService(db, owner=user).get_run(run_id).error_code
    if fallback:
        assert len(api_turns) == 1
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    assert stored.context["tool_reads"][0]["evidence"][0]["id"] == "targets:tool:1:2026-01-02:base"
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded"
    assert outcome.answer is not None
    assert outcome.answer.findings[0].evidence_ids == ("targets:tool:1:2026-01-02:base",)


@pytest.mark.parametrize("reasoning_content", [None, []])
def test_execute_run_replays_empty_reasoning_content_through_native_compare_tool(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, reasoning_content,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    reads = []

    def read(_self, call):
        reads.append(call)
        return ToolSuccess(call_id=call.call_id, payload=_compare_periods_page())

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", read)
    sent: list[dict[str, object]] = []
    arguments = (
        '{"baseline_start":"2026-01-02","baseline_end":"2026-01-02",'
        '"comparison_start":"2026-01-04","comparison_end":"2026-01-04"}'
    )
    reasoning = {
        "id": "reasoning-1", "type": "reasoning", "status": None,
        "summary": [], "encrypted_content": "opaque-synthetic", "content": reasoning_content,
    }
    call = {
        "id": "function-1", "type": "function_call", "status": "completed",
        "call_id": "compare-call", "name": "compare_periods", "arguments": arguments,
    }
    evidence_id = (
        "nutrition:tool:1:compare:2026-01-02:2026-01-02:2026-01-04:2026-01-04:protein_g"
    )
    final_answer = json.dumps({
        "text": "Protein was higher in the comparison period.",
        "findings": [{
            "kind": "observation", "text": "Mean protein was 2.5 g higher.",
            "evidence_ids": [evidence_id],
        }],
    })

    def response(output: list[dict[str, object]], sequence: int) -> list[bytes]:
        event = {
            "type": "response.completed", "sequence_number": sequence,
            "response": {"id": f"response-{sequence}", "status": "completed", "output": output},
        }
        return [b"event: response.completed\ndata: " + json.dumps(event).encode() + b"\n\n"]

    @contextmanager
    def fake_fetch(_token: str, _workspace: str, body: bytes, *, timeout_seconds: int) -> Iterator[list[bytes]]:
        sent.append(json.loads(body))
        assert timeout_seconds <= 60
        if len(sent) == 1:
            yield response([reasoning, call], 0)
        else:
            yield response([{
                "id": "message-2", "type": "message", "role": "assistant",
                "status": "completed", "phase": "final_answer",
                "content": [{"type": "output_text", "text": final_answer}],
            }], 1)

    monkeypatch.setattr(subscription_adapter, "fetch_chatgpt_subscription_events", fake_fetch)
    runs.execute_run(user.id, run_id)

    assert len(sent) == 2
    assert len(reads) == 1
    assert reads[0].name == "compare_periods" and reads[0].call_id == "compare-call"
    normalized_reasoning = {
        key: value for key, value in reasoning.items()
        if key != "content" and (key != "status" or value is not None)
    }
    replayed_output = json.loads(sent[1]["input"][-1]["output"])
    assert sent[1]["input"][-3:] == [normalized_reasoning, call, {
        "type": "function_call_output", "call_id": "compare-call",
        "output": json.dumps(replayed_output, ensure_ascii=False, separators=(",", ":")),
    }]
    assert replayed_output["status"] == "success" and replayed_output["call_id"] == "compare-call"
    assert replayed_output["payload"]["evidence"][1]["id"].startswith("nutrition:tool:1:compare:")
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and len(stored.context["tool_reads"]) == 1
    saved_evidence = next(
        item for item in stored.context["tool_reads"][0]["evidence"] if item["metric"] == "protein_g"
    )
    assert saved_evidence["id"] == evidence_id
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded", outcome.error_code
    assert outcome.answer is not None
    assert outcome.answer.findings[0].evidence_ids == (evidence_id,)


def test_target_read_revocation_prevents_next_send_and_snapshot(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("targets",), include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    reads = []

    def read(_self, call):
        reads.append(True)
        ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
            data_domains=("profile",), include_meal_names=False,
        ))
        return ToolSuccess(call_id=call.call_id, payload=_target_history_page())

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", read)
    sent = []

    def native_turn(grant, turn_request, _timeout, **_preview):
        sent.append(turn_request)
        return _call_turn(grant, turn_request.request.model_id, "get_target_history")

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    stored = db.get(ExpertRun, (user.id, run_id))
    assert outcome.state == "failed"
    assert len(sent) == len(reads) == 1
    assert stored is not None and not stored.context.get("tool_reads")


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("guessed_evidence", [False, True])
def test_execute_run_native_two_turn_grounding_and_scoped_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, fallback: bool, guessed_evidence: bool,
) -> None:
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(
                AIRoutingEntryPut(connection_id=api.id, enabled=True),
                AIRoutingEntryPut(connection_id=plan.id, enabled=True),
            ),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=routing.configuration_version)
    else:
        run_id = _queue_for_connection(db, user, plan)

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(call_id=call.call_id, payload=_page()),
    )
    if fallback:
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))

    sent: list[object] = []

    def native_turn(grant, turn_request, timeout_seconds, **_preview):
        sent.append(turn_request)
        assert grant.user_id == user.id
        assert timeout_seconds <= 60
        assert "get_nutrition_days" in {tool.name for tool in turn_request.tools}
        assert "server-provided canonical nutrition/weight tool result" in turn_request.request.system_instruction
        assert "Never copy or rephrase an assistant question from prior" in turn_request.request.system_instruction
        assert len(turn_request.request.system_instruction.encode("utf-8")) <= 8_000
        if len(sent) == 1:
            return ToolTurnResult(
                model_id=turn_request.request.model_id,
                calls=(AIToolCall(
                    call_id="call-1", name="get_nutrition_days",
                    arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
                ),),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN,
                    model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1,
                        "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": turn_request.request.model_id,
                        "items": [{
                            "id": "item-1", "type": "function_call", "status": "completed",
                            "call_id": "call-1", "name": "get_nutrition_days",
                            "arguments": '{"start":"2026-01-02","end":"2026-01-02"}',
                        }],
                    }),
                ),
            )
        assert len(turn_request.exchanges) == 1
        output = json.loads(turn_request.exchanges[0].outputs[0].content)
        evidence = output["payload"]["evidence"][0]
        assert evidence["id"] == "nutrition:tool:1:2026-01-02:protein_g"
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "Protein was recorded.",
                    "follow_up": ["Was ist dein Ziel?"],
                    "suggested_messages": ["Ich möchte mein Gewicht halten."],
                    "findings": [{
                        "kind": "observation", "text": "The recorded amount was 42.50 g.",
                        "evidence_ids": ["nutrition:tool:99:2026-01-02:protein_g" if guessed_evidence else evidence["id"]],
                    }],
                }),
                model_id=turn_request.request.model_id,
                finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    assert len(sent) == 2, (runs.ExpertRunService(db, owner=user).get_run(run_id).error_code, len(sent[0].request.system_instruction.encode()), sent[0].request.system_instruction[-250:])
    if fallback:
        assert len(api_turns) == 1
    for turn_request in sent:
        schema = turn_request.request.response_schema
        assert schema is not None and schema.name == "expert_answer"
        assert schema.json_schema["required"] == list(schema.json_schema["properties"])
        assert schema.json_schema["additionalProperties"] is False
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if guessed_evidence else "succeeded"), outcome.error_code
    stored = db.get(runs.ExpertRun, (user.id, run_id))
    assert stored is not None
    saved = stored.context["tool_reads"]
    assert len(saved) == 1
    assert saved[0]["evidence"][0]["id"] == "nutrition:tool:1:2026-01-02:protein_g"
    if guessed_evidence:
        assert outcome.error_code == "invalid_evidence" and outcome.answer is None
        return
    assert outcome.answer is not None
    assert outcome.answer.findings[0].evidence_ids == ("nutrition:tool:1:2026-01-02:protein_g",)
    assert outcome.answer.follow_up == ("Was ist dein Ziel?",)
    assert outcome.answer.suggested_messages == ("Ich möchte mein Gewicht halten.",)


@pytest.mark.parametrize("domains", [("weight",), ("nutrition", "weight")])
@pytest.mark.parametrize("forged", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_weight_only_and_mixed_native_runs_ground_only_actual_weight_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    domains: tuple[str, ...], forged: bool, fallback: bool,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=domains, include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        route = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=api.id, enabled=True),
                     AIRoutingEntryPut(connection_id=plan.id, enabled=True)),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=route.configuration_version)
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    else:
        run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(
            call_id=call.call_id,
            payload=(
                _page() if call.name == "get_nutrition_days"
                else _weight_page() if call.name == "get_weight_history" else _activity_page()
            ),
        ),
    )
    sent = []
    expected_evidence = (
        ["weight:tool:1:2026-01-02:weight_kg"] if domains == ("weight",)
        else [
            "nutrition:tool:1:2026-01-02:protein_g",
            "weight:tool:2:2026-01-02:weight_kg",
        ]
    )

    def native_turn(grant, turn_request, _timeout, **_preview):
        sent.append(turn_request)
        assert [tool.name for tool in turn_request.tools] == (
            ["get_weight_history"] if domains == ("weight",)
            else ["get_nutrition_days", "get_period_summary", "compare_periods", "get_nutrient_coverage", "get_weight_history"]
        )
        if len(sent) == 1:
            weight_call = AIToolCall(
                call_id="weight-call", name="get_weight_history",
                arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
            )
            calls = (weight_call,)
            items = [{
                "id": "weight-item", "type": "function_call", "status": "completed",
                "call_id": weight_call.call_id, "name": weight_call.name,
                "arguments": weight_call.arguments_json,
            }]
            if domains == ("nutrition", "weight"):
                nutrition_call = AIToolCall(
                    call_id="nutrition-call", name="get_nutrition_days",
                    arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
                )
                calls = (nutrition_call, weight_call)
                items.insert(0, {
                    "id": "nutrition-item", "type": "function_call", "status": "completed",
                    "call_id": nutrition_call.call_id, "name": nutrition_call.name,
                    "arguments": nutrition_call.arguments_json,
                })
            return ToolTurnResult(
                model_id=turn_request.request.model_id, calls=calls,
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN,
                    model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id),
                        "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version,
                        "model": turn_request.request.model_id,
                        "items": items,
                    }),
                ),
            )
        outputs = [json.loads(item.content) for item in turn_request.exchanges[0].outputs]
        if domains == ("weight",):
            assert outputs[0]["payload"]["evidence"][0]["id"] == "weight:tool:1:2026-01-02:weight_kg"
            cited_ids = ["weight:tool:99:2026-01-02:weight_kg" if forged else outputs[0]["payload"]["evidence"][0]["id"]]
        else:
            assert outputs[0]["payload"]["evidence"][0]["id"] == "nutrition:tool:1:2026-01-02:protein_g"
            assert outputs[1]["payload"]["evidence"][0]["id"] == "weight:tool:2:2026-01-02:weight_kg"
            cited_ids = [
                "nutrition:tool:1:2026-01-02:protein_g",
                "weight:tool:99:2026-01-02:weight_kg" if forged else "weight:tool:2:2026-01-02:weight_kg",
            ]
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "A recorded weight was returned.",
                    "findings": [{
                        "kind": "observation", "text": "The provider returned the recorded amounts.",
                        "evidence_ids": cited_ids,
                    }],
                }),
                model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    assert len(sent) == 2
    if fallback:
        assert len(api_turns) == 1
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == ("failed" if forged else "succeeded")
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    observed_evidence = [
        snapshot["evidence"][0]["id"] for snapshot in stored.context["tool_reads"]
    ]
    assert observed_evidence == expected_evidence
    if forged:
        assert outcome.error_code == "invalid_evidence"


@pytest.mark.parametrize("domains", [("activity",), ("nutrition", "activity")])
@pytest.mark.parametrize("forged", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_activity_only_and_mixed_native_runs_ground_only_actual_activity_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    domains: tuple[str, ...], forged: bool, fallback: bool,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=domains, include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    if fallback:
        api, _ = ProviderConnectionService(db, owner=user).put(
            uuid4(), ProviderConnectionPut(
                label="Synthetic API primary", provider_kind="openai_api",
                model_id="synthetic-api-model", enabled=True, api_key=KEY,
            ),
        )
        preferences = ExpertPreferencesService(db, owner=user).get()
        for connection in (api, plan):
            AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
                connection_id=connection.id, configuration_version=connection.configuration_version,
                purpose="nutrition_chat", data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ))
        route = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=api.id, enabled=True),
                     AIRoutingEntryPut(connection_id=plan.id, enabled=True)),
        ))
        run_id = _queue_for_connection(db, user, api, route_version=route.configuration_version)
        api_turns: list[bool] = []
        monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    else:
        run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda _self, call: ToolSuccess(
            call_id=call.call_id, payload=_page() if call.name == "get_nutrition_days" else _activity_page(),
        ),
    )
    sent = []
    expected_ids = (
        ["activity:tool:1:2026-01-02:active_energy_kcal"] if domains == ("activity",)
        else ["nutrition:tool:1:2026-01-02:protein_g", "activity:tool:2:2026-01-02:active_energy_kcal"]
    )

    def native_turn(grant, turn_request, _timeout, **_preview):
        sent.append(turn_request)
        expected_tools = ["get_activity_history"] if domains == ("activity",) else [
            "get_nutrition_days", "get_period_summary", "compare_periods", "get_nutrient_coverage", "get_activity_history",
        ]
        assert [tool.name for tool in turn_request.tools] == expected_tools
        if len(sent) == 1:
            calls = []
            items = []
            if "nutrition" in domains:
                calls.append(AIToolCall(
                    call_id="nutrition-call", name="get_nutrition_days",
                    arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
                ))
            calls.append(AIToolCall(
                call_id="activity-call", name="get_activity_history",
                arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
            ))
            for index, call in enumerate(calls):
                items.append({
                    "id": f"item-{index}", "type": "function_call", "status": "completed",
                    "call_id": call.call_id, "name": call.name, "arguments": call.arguments_json,
                })
            return ToolTurnResult(
                model_id=turn_request.request.model_id, calls=tuple(calls),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN, model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
                        "credential_version": grant.credential_version, "model": turn_request.request.model_id,
                        "items": items,
                    }),
                ),
            )
        outputs = [json.loads(item.content) for item in turn_request.exchanges[0].outputs]
        assert [output["payload"]["evidence"][0]["id"] for output in outputs] == expected_ids
        cited_ids = list(expected_ids)
        if forged:
            cited_ids[-1] = "activity:tool:99:2026-01-02:active_energy_kcal"
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(content=json.dumps({
                "text": "A recorded activity point was returned.",
                "findings": [{
                    "kind": "observation", "text": "The selected provider returned the recorded value.",
                    "evidence_ids": cited_ids,
                }],
            }), model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert len(sent) == 2
    if fallback:
        assert len(api_turns) == 1
    assert outcome.state == ("failed" if forged else "succeeded")
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None
    observed_evidence = [snapshot["evidence"][0]["id"] for snapshot in stored.context["tool_reads"]]
    assert observed_evidence == expected_ids
    if forged:
        assert outcome.error_code == "invalid_evidence"


@pytest.mark.parametrize("tool_name", ["get_nutrition_days", "get_period_summary", "compare_periods", "get_nutrient_coverage", "get_target_history"])
@pytest.mark.parametrize("change", ["cancel", "revoke", "preferences", "disconnect", "model", "timezone"])
def test_native_tool_loop_rechecks_authorization_after_first_reply(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, change: str, tool_name: str,
) -> None:
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    reads: list[bool] = []
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args: reads.append(True) or ToolSuccess(
            call_id="call-1",
            payload=(
                _nutrient_coverage_page() if tool_name == "get_nutrient_coverage"
                else _target_history_page() if tool_name == "get_target_history" else _page()
            ),
        ),
    )
    sent = 0

    def mutate_authorization(grant) -> None:
        if change == "cancel":
            runs.ExpertRunService(db, owner=user).cancel(run_id)
        elif change == "revoke":
            run = db.get(ExpertRun, (user.id, run_id))
            assert run is not None
            AIConsentService(db, owner=user).revoke(run.consent_id)
        elif change == "preferences":
            if tool_name == "get_target_history":
                ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
                    data_domains=("profile",), include_meal_names=False,
                ))
            else:
                current = ExpertPreferencesService(db, owner=user).get()
                ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
                    data_domains=current.data_domains,
                    include_meal_names=not current.include_meal_names,
                ))
        elif change == "disconnect":
            credential = db.get(SubscriptionCredential, (user.id, plan.id))
            assert credential is not None
            credential.state, credential.encrypted_tokens, credential.expires_at = "disconnected", None, None
            credential.credential_version += 1
            db.commit()
        elif change == "model":
            connection = db.get(AIProviderConnection, (user.id, plan.id))
            assert connection is not None
            connection.model_id = "changed-plan-model"
            connection.configuration_version += 1
            db.commit()
        elif change == "timezone":
            user.timezone = "UTC"
            db.commit()

    def native_turn(grant, turn_request, _timeout, **_preview):
        nonlocal sent
        sent += 1
        if sent == 1:
            mutate_authorization(grant)
            return _call_turn(grant, turn_request.request.model_id, tool_name=tool_name)
        return ToolTurnResult(model_id=turn_request.request.model_id, final=_success())

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sent == 1
    assert reads == []
    if change == "cancel":
        assert outcome.state == "cancelled"
    else:
        assert outcome.state == "failed"


def test_weight_only_native_loop_rechecks_domain_before_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("weight",), include_meal_names=False,
    ))
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())),
    )
    reads = []
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args: reads.append(True) or ToolSuccess(call_id="weight-call", payload=_weight_page()),
    )
    sends = []

    def native_turn(grant, turn_request, _timeout, **_preview):
        sends.append(turn_request)
        ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
            data_domains=("targets",), include_meal_names=False,
        ))
        call = AIToolCall(
            call_id="weight-call", name="get_weight_history",
            arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
        )
        return ToolTurnResult(
            model_id=turn_request.request.model_id, calls=(call,),
            provider_state=AIProviderState(
                provider=ProviderKind.CHATGPT_PLAN,
                model_id=turn_request.request.model_id,
                payload_json=json.dumps({
                    "version": 1, "owner": str(grant.user_id),
                    "connection": str(grant.connection_id),
                    "credential_version": grant.credential_version,
                    "model": turn_request.request.model_id,
                    "items": [{
                        "id": "weight-item", "type": "function_call", "status": "completed",
                        "call_id": call.call_id, "name": call.name,
                        "arguments": call.arguments_json,
                    }],
                }),
            ),
        )

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    assert len(sends) == 1 and reads == []
    assert runs.ExpertRunService(db, owner=user).get_run(run_id).state == "failed"


def _call_turn(grant, model_id: str, tool_name: str = "get_nutrition_days") -> ToolTurnResult:
    return ToolTurnResult(
        model_id=model_id,
        calls=(AIToolCall(
            call_id="call-1", name=tool_name,
            arguments_json=(
                '{"start":"2026-01-02","end":"2026-01-02","metric_key":"vitamin_c_mg"}'
                if tool_name == "get_nutrient_coverage"
                else '{"start":"2026-01-02","end":"2026-01-02"}'
            ),
        ),),
        provider_state=AIProviderState(
            provider=ProviderKind.CHATGPT_PLAN,
            model_id=model_id,
            payload_json=json.dumps({
                "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
                "credential_version": grant.credential_version, "model": model_id,
                "items": [{
                    "id": "item-1", "type": "function_call", "status": "completed",
                    "call_id": "call-1", "name": tool_name,
                    "arguments": (
                        '{"start":"2026-01-02","end":"2026-01-02","metric_key":"vitamin_c_mg"}'
                        if tool_name == "get_nutrient_coverage"
                        else '{"start":"2026-01-02","end":"2026-01-02"}'
                    ),
                }],
            }),
        ),
    )


@pytest.mark.parametrize("tool_name", ["get_nutrition_days", "get_nutrient_coverage", "get_period_summary", "compare_periods"])
def test_read_result_is_not_sent_if_authorization_changes_after_tool_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, tool_name: str,
) -> None:
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    reads = 0

    def read(_self, call):
        nonlocal reads
        reads += 1
        current = ExpertPreferencesService(db, owner=user).get()
        ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
            data_domains=current.data_domains,
            include_meal_names=not current.include_meal_names,
        ))
        return ToolSuccess(
            call_id=call.call_id,
            payload=(
                _nutrient_coverage_page() if tool_name == "get_nutrient_coverage"
                else _compare_periods_page() if tool_name == "compare_periods"
                else _period_summary_page() if tool_name == "get_period_summary" else _page()
            ),
        )

    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", read)
    sent = 0

    def native_turn(grant, turn_request, _timeout, **_preview):
        nonlocal sent
        sent += 1
        return _call_turn(grant, turn_request.request.model_id, tool_name=tool_name)

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed"
    assert reads == sent == 1
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and not stored.context.get("tool_reads")


def test_route_change_after_first_plan_reply_blocks_tool_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan_connection(db, user)
    api, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API backup", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=user).get()
    for connection in (api, plan):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=connection.id, configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=api.id, enabled=True),
                 AIRoutingEntryPut(connection_id=plan.id, enabled=True)),
    ))
    run_id = _queue_for_connection(db, user, api, route_version=routing.configuration_version)
    api_turns: list[bool] = []
    monkeypatch.setattr(ai_openai_tools, "fetch_provider_json", _fail_openai_native_turn(api_turns))
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    monkeypatch.setattr(
        runs.NutritionExpertToolExecutor, "execute",
        lambda *_args: pytest.fail("a changed route must prevent the canonical read"),
    )
    sent = 0

    def native_turn(grant, turn_request, _timeout, **_preview):
        nonlocal sent
        sent += 1
        current = AIRoutingService(db, owner=user).get()
        AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=current.configuration_version,
            entries=(AIRoutingEntryPut(connection_id=plan.id, enabled=True),
                     AIRoutingEntryPut(connection_id=api.id, enabled=True)),
        ))
        return _call_turn(grant, turn_request.request.model_id)

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert sent == 1 and len(api_turns) == 1 and outcome.state == "failed"


@pytest.mark.parametrize("failure", ["partial_chain", "malformed_initial"])
def test_native_tool_failure_never_falls_back_after_chain_or_bad_envelope(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    plan = _plan_connection(db, user)
    api, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API backup", provider_kind="openai_api",
            model_id="synthetic-api-model", enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=user).get()
    for connection in (plan, api):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=connection.id, configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    routing = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=plan.id, enabled=True),
                 AIRoutingEntryPut(connection_id=api.id, enabled=True)),
    ))
    run_id = _queue_for_connection(db, user, plan, route_version=routing.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: pytest.fail("unsafe fallback"))
    monkeypatch.setattr(
        ai_openai_tools, "fetch_provider_json",
        lambda *_args, **_kwargs: pytest.fail("unsafe native fallback"),
    )
    sent = 0

    def native_turn(grant, turn_request, _timeout, **_preview):
        nonlocal sent
        sent += 1
        if failure == "partial_chain" and sent == 2:
            raise SubscriptionGenerationFailure("temporary", fallback_safe=True)
        result = _call_turn(grant, turn_request.request.model_id)
        if failure == "malformed_initial":
            return result.model_copy(update={
                "provider_state": AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN,
                    model_id=turn_request.request.model_id,
                    payload_json="{}",
                ),
            })
        return result

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "failed"
    assert sent == (2 if failure == "partial_chain" else 1)


def _batch_turn(grant, model_id: str, round_number: int, count: int = 4) -> ToolTurnResult:
    calls = tuple(AIToolCall(
        call_id=f"call-{round_number}-{index}", name="get_nutrition_days",
        arguments_json='{"start":"2026-01-02","end":"2026-01-02"}',
    ) for index in range(count))
    items = [
        {"id": f"item-{call.call_id}", "type": "function_call", "status": "completed",
         "call_id": call.call_id, "name": call.name, "arguments": call.arguments_json}
        for call in calls
    ]
    return ToolTurnResult(
        model_id=model_id, calls=calls,
        provider_state=AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id=model_id, payload_json=json.dumps({
            "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
            "credential_version": grant.credential_version, "model": model_id, "items": items,
        })),
    )


def _loop_request() -> GenerationRequest:
    return GenerationRequest(
        model_id="synthetic-model", system_instruction="Synthetic bounded verification.",
        messages=(AIMessage(role="user", content="Synthetic test"),),
    )


@pytest.mark.parametrize("tool_name", [
    "get_nutrition_days", "get_weight_history", "get_activity_history", "get_meal_evidence",
    "get_nutrient_coverage", "get_period_summary",
    "compare_periods",
])
def test_wrong_typed_tool_result_stops_before_another_send(monkeypatch, tool_name: str) -> None:
    grant = _grant()
    sends, reads, authorized_snapshots = [], [], []

    def native_turn(grant, request, timeout, **_preview):
        sends.append(timeout)
        turn = _batch_turn(grant, request.request.model_id, 1, count=1)
        call = turn.calls[0].model_copy(update={"name": tool_name})
        state = turn.provider_state
        assert state is not None
        envelope = json.loads(state.payload_json)
        envelope["items"][0]["name"] = tool_name
        return turn.model_copy(update={
            "calls": (call,),
            "provider_state": state.model_copy(update={"payload_json": json.dumps(envelope)}),
        })

    def execute(call):
        reads.append(call.call_id)
        wrong_page = _weight_page() if tool_name == "get_nutrition_days" else _page()
        return ToolSuccess(call_id=call.call_id, payload=wrong_page)

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    with pytest.raises(expert_tools.ToolLoopFailure) as error:
        expert_tools.execute_subscription_tool_turns(
            grant, _loop_request(), timeout_seconds=30,
            authorize_send=lambda snapshots: authorized_snapshots.append(snapshots),
            authorize_read=lambda: None, execute_call=execute,
            data_domains=("nutrition", "weight"), include_meal_names=True,
        )
    assert error.value.code == "invalid_response" and not error.value.fallback_safe
    assert len(sends) == len(reads) == 1
    assert authorized_snapshots == [()]


@pytest.mark.parametrize("final_answer", [False, True])
def test_three_full_rounds_allow_final_but_never_a_fourth_read_round(monkeypatch, final_answer) -> None:
    grant = _grant()
    sends, reads, snapshots = [], [], []

    def native_turn(grant, request, timeout, **_preview):
        sends.append(timeout)
        if final_answer and len(sends) == 4:
            return ToolTurnResult(model_id=request.request.model_id, final=_success())
        return _batch_turn(grant, request.request.model_id, len(sends))

    def execute(call):
        reads.append(call.call_id)
        return ToolSuccess(call_id=call.call_id, payload=_page())

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    kwargs = dict(timeout_seconds=60, authorize_send=lambda items: snapshots.extend(items),
                  authorize_read=lambda: None, execute_call=execute)
    if final_answer:
        final, evidence_ids = expert_tools.execute_subscription_tool_turns(grant, _loop_request(), **kwargs)
        assert final.finish_reason == FinishReason.SUCCESS
        assert len(evidence_ids) == 12
    else:
        with pytest.raises(expert_tools.ToolLoopFailure) as error:
            expert_tools.execute_subscription_tool_turns(grant, _loop_request(), **kwargs)
        assert error.value.code == "tool_limit" and not error.value.fallback_safe
    assert len(sends) == 4 and len(reads) == len(set(reads)) == 12
    assert len(snapshots) == 12 and max(sends) <= 60
    assert len({item["evidence"][0]["id"] for item in snapshots}) == 12
    assert all(item["days"][0]["values"]["dietary_energy_kcal"] == "0" for item in snapshots)


def test_aggregate_tool_output_cap_prevents_another_send(monkeypatch) -> None:
    grant = _grant()
    sends = []
    snapshots = []
    page = _page()
    # Each individual result stays below 64KiB; four together exceed 128KiB.
    provider = "synthetic-" + "p" * 18000
    large_page = page.model_copy(update={
        "days": tuple(day.model_copy(update={"provider_key": provider}) for day in page.days),
        "evidence": tuple(item.model_copy(update={"provider_key": provider}) for item in page.evidence),
    })

    def native_turn(grant, request, _timeout, **_preview):
        sends.append(True)
        return _batch_turn(grant, request.request.model_id, len(sends))

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    with pytest.raises(expert_tools.ToolLoopFailure) as error:
        expert_tools.execute_subscription_tool_turns(
            grant, _loop_request(), timeout_seconds=60,
            authorize_send=lambda items: snapshots.extend(items), authorize_read=lambda: None,
            execute_call=lambda call: ToolSuccess(call_id=call.call_id, payload=large_page),
        )
    assert error.value.code == "tool_output_too_large" and not error.value.fallback_safe
    assert len(sends) == 1 and snapshots == []


def test_inherited_absolute_deadline_bounds_timeout_and_blocks_resend_after_read(monkeypatch) -> None:
    grant = _grant()
    clock = [100.0]
    timeouts = []
    monkeypatch.setattr(expert_tools.time, "monotonic", lambda: clock[0])

    def native_turn(grant, request, timeout, **_preview):
        timeouts.append(timeout)
        return _batch_turn(grant, request.request.model_id, 1, count=1)

    def execute(call):
        clock[0] = 126.0
        return ToolSuccess(call_id=call.call_id, payload=_page())

    monkeypatch.setattr(expert_tools, "generate_subscription_turn", native_turn)
    with pytest.raises(expert_tools.ToolLoopFailure) as error:
        expert_tools.execute_subscription_tool_turns(
            grant, _loop_request(), timeout_seconds=60, deadline=125.0,
            authorize_send=lambda _items: None, authorize_read=lambda: None, execute_call=execute,
        )
    assert error.value.code == "provider_deadline" and not error.value.fallback_safe
    assert timeouts == [25]


def test_already_expired_absolute_deadline_sends_nothing(monkeypatch) -> None:
    monkeypatch.setattr(expert_tools.time, "monotonic", lambda: 125.0)
    monkeypatch.setattr(expert_tools, "generate_subscription_turn", lambda *_a: pytest.fail("expired send"))
    with pytest.raises(expert_tools.ToolLoopFailure) as error:
        expert_tools.execute_subscription_tool_turns(
            _grant(), _loop_request(), timeout_seconds=60, deadline=125.0,
            authorize_send=lambda _items: None, authorize_read=lambda: pytest.fail("expired read"),
            execute_call=lambda _call: pytest.fail("expired read"),
        )
    assert error.value.code == "provider_deadline"


@pytest.mark.parametrize("fallback", [False, True])
def test_non_tool_domain_subscription_uses_one_shot_without_tool_hint(db, user, monkeypatch, fallback) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(data_domains=("profile",), include_meal_names=False))
    plan = _plan_connection(db, user)
    route_version = None
    if fallback:
        route = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=plan.id, enabled=True),),
        ))
        route_version = route.configuration_version
    run_id = _queue_for_connection(db, user, plan, route_version=route_version)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_kw: SimpleNamespace(build=lambda _prefs: _context(evidence_ids=())))
    monkeypatch.setattr(expert_tools, "generate_subscription_turn", lambda *_a: pytest.fail("no tool domain enabled"))
    monkeypatch.setattr(runs.NutritionExpertToolExecutor, "execute", lambda *_a: pytest.fail("no tool domain enabled"))
    sends = []

    def one_shot(kind, **kwargs):
        assert kind == ProviderKind.CHATGPT_PLAN
        assert "get_target_history" not in kwargs["request"].system_instruction
        assert kwargs["subscription_grant"].user_id == user.id
        schema = kwargs["request"].response_schema
        assert schema is not None and schema.name == "expert_answer"
        assert schema.json_schema["required"] == list(schema.json_schema["properties"])
        assert schema.json_schema["additionalProperties"] is False
        sends.append(True)
        return _success(json.dumps({"text": "Synthetic general guidance", "findings": []}))

    monkeypatch.setattr(runs, "generate", one_shot)
    runs.execute_run(user.id, run_id)
    assert sends == [True]
    assert runs.ExpertRunService(db, owner=user).get_run(run_id).state == "succeeded"
