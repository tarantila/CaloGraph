"""Synthetic quality scenarios through real native Nutrition Expert transports.

Provider generations are scripted at the outbound JSON boundary. These tests
verify canonical reads, provider continuations, correlation and durable evidence
wiring; they do not score model reasoning or unstructured prose.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.ai.anthropic_tools as anthropic_transport
import app.ai.gemini_tools as gemini_transport
import app.ai.generation as generation
import app.ai.openai_tools as openai_transport
import app.expert.context as expert_context
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.contracts import ProviderKind
from app.analytics.nutrition_analysis import read_analysis_nutrition
from app.analytics.provider_selection import NutritionProviderSelection
from app.database import SessionLocal
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.runs import ExpertRunService
from app.models import ExpertRun, User
from app.nutrition.models import NutritionConsumptionEvent, NutritionFieldObservation
from app.services.analysis_demo import seed_analysis_demo
from app.services.apple_health_nutrition_ingestion import apple_health_source_instance_id
from app.source_priority.application import create_policy_with_rules
from app.source_priority.contracts import PriorityRuleSpec
from tests.test_ai_connections import KEY
from tests.test_analysis_nutrition import _apple_meal
from tests.test_expert_evaluation_runs import _persist_weekend_scenario
from tests.test_expert_runs import _queue_for_connection

TODAY = date(2026, 12, 7)


class _FixedContextDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = datetime(2026, 12, 7, 12, tzinfo=UTC)
        return value if tz is None else value.astimezone(tz)


@pytest.fixture
def quality_demo(db: Session, user: User) -> User:
    # Match the existing evaluation fixture: the seeder needs its own synthetic
    # account and writes only to the disposable test database.
    del user
    user_id = seed_analysis_demo(
        db, password="synthetic-native-quality-test-password", today=TODAY,
    )
    owner = db.get(User, user_id)
    assert owner is not None
    return owner


PROTOCOLS = (
    ("openai_api", ProviderKind.OPENAI_API, openai_transport),
    ("anthropic", ProviderKind.ANTHROPIC, anthropic_transport),
    ("gemini", ProviderKind.GEMINI, gemini_transport),
    ("local", ProviderKind.LOCAL, openai_transport),
    ("gateway", ProviderKind.GATEWAY, openai_transport),
)


@pytest.fixture(autouse=True)
def block_unmocked_provider_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_send(*_args, **_kwargs):
        pytest.fail("Provider transport was not scripted for this evaluation")

    for module in (generation, openai_transport, anthropic_transport, gemini_transport):
        monkeypatch.setattr(module, "fetch_provider_json", unexpected_send)


def _call_specs(scenario: str) -> list[tuple[str, dict[str, str]]]:
    if scenario == "weekend":
        return [
            ("compare_periods", {
                "baseline_start": "2026-11-30", "baseline_end": "2026-12-04",
                "comparison_start": "2026-12-05", "comparison_end": "2026-12-06",
            }),
            ("get_weight_history", {"start": "2026-11-30", "end": "2026-12-06"}),
        ]
    if scenario == "micronutrient":
        return [("get_nutrient_coverage", {
            "start": "2026-01-01", "end": TODAY.isoformat(), "metric_key": "vitamin_d_ug",
        })]
    return [("get_nutrition_days", {"start": "2026-12-06", "end": "2026-12-06"})]


def _persist_missing_fiber_data(db: Session, owner: User) -> None:
    day = date(2026, 12, 6)
    # Remove this input metric from the preferred synthetic provider, leaving
    # its complete core day intact. A real lower-priority source still has fiber.
    fields = tuple(db.scalars(select(NutritionFieldObservation).join(
        NutritionConsumptionEvent,
        NutritionConsumptionEvent.source_observation_id == NutritionFieldObservation.source_observation_id,
    ).where(
        NutritionFieldObservation.user_id == owner.id,
        NutritionConsumptionEvent.user_id == owner.id,
        NutritionConsumptionEvent.provider_key == "analysis_demo",
        NutritionConsumptionEvent.local_date == day,
        NutritionFieldObservation.metric_key == "fiber_g",
    )))
    assert fields
    for field in fields:
        db.delete(field)
    create_policy_with_rules(
        db, user_id=owner.id, version=2,
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        rules=(
            PriorityRuleSpec("nutrition", None, "analysis_demo", 1),
            PriorityRuleSpec("nutrition", None, "apple_health", 2),
            PriorityRuleSpec("weight", None, "analysis_demo", 1),
        ),
    )
    _apple_meal(db, owner, day=day, name="Synthetic lower-priority meal")
    source_id = apple_health_source_instance_id(owner.id)
    lower = read_analysis_nutrition(
        db, user_id=owner.id,
        selection=NutritionProviderSelection("apple_health", source_id, (("apple_health", source_id),)),
        start=day, end=day, include_meals=False,
    ).days[0]
    assert lower.fiber_g == Decimal("7")


def _tool_output(protocol: str, payload: dict[str, object], call_index: int) -> dict[str, object]:
    if protocol in {"openai_api", "local", "gateway"}:
        content = payload["messages"][-1]["content"]
        if isinstance(content, str):
            decoded = json.loads(content)
            if decoded.get("call_id") == f"quality-call-{call_index + 1}":
                assert payload["messages"][-1]["tool_call_id"] == f"quality-call-{call_index + 1}"
                return decoded
        matching = next(
            item for item in reversed(payload["messages"])
            if item.get("role") == "tool" and item.get("tool_call_id") == f"quality-call-{call_index + 1}"
        )
        return json.loads(matching["content"])
    if protocol == "anthropic":
        blocks = payload["messages"][-1]["content"]
        matching = next(item for item in blocks if item.get("tool_use_id") == f"quality-call-{call_index + 1}")
        return json.loads(matching["content"])
    parts = payload["contents"][-1]["parts"]
    matching = next(
        item["functionResponse"] for item in parts
        if item.get("functionResponse", {}).get("id") == f"quality-call-{call_index + 1}"
    )
    output = matching["response"]["output"]
    return json.loads(output)


def _native_response(protocol: str, *, calls=None, answer: str | None = None, call_offset: int = 0):
    if protocol in {"openai_api", "local", "gateway"}:
        message = ({
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": f"quality-call-{call_offset + index + 1}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, separators=(",", ":"))},
            } for index, (name, args) in enumerate(calls)],
        } if calls is not None else {
            "role": "assistant", "content": answer, "tool_calls": None,
        })
        return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls is not None else "stop"}]}
    if protocol == "anthropic":
        content = ([{
            "type": "tool_use", "id": f"quality-call-{call_offset + index + 1}", "name": name, "input": args,
        } for index, (name, args) in enumerate(calls)] if calls is not None else [{"type": "text", "text": answer}])
        return {
            "type": "message", "role": "assistant", "model": "synthetic-anthropic-model",
            "content": content, "stop_reason": "tool_use" if calls is not None else "end_turn",
            "usage": {"input_tokens": 12, "output_tokens": 8},
        }
    parts = ([{
        "functionCall": {"id": f"quality-call-{call_offset + index + 1}", "name": name, "args": args},
    } for index, (name, args) in enumerate(calls)] if calls is not None else [{"text": answer}])
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]}


def _response_answer(citations: list[str]) -> str:
    return json.dumps({
        "text": "Synthetic answer grounded in the scripted canonical tool result.",
        "findings": [{
            "kind": "observation", "text": "The recorded values support this observation.",
            "evidence_ids": citations,
        }],
        "limitations": [], "follow_up": [], "conversation_title": None,
    })


def _assert_scenario(scenario: str, outputs: list[dict[str, object]]) -> list[str]:
    citations: list[str] = []
    if scenario == "weekend":
        comparison = outputs[0]["payload"]
        energy = next(item for item in comparison["evidence"] if item["metric"] == "dietary_energy_kcal")
        protein = next(item for item in comparison["evidence"] if item["metric"] == "protein_g")
        assert Decimal(energy["baseline"]["mean"]) == Decimal("1800")
        assert Decimal(energy["comparison"]["mean"]) == Decimal("2400")
        assert Decimal(protein["baseline"]["mean"]) == Decimal("120")
        assert Decimal(protein["comparison"]["mean"]) == Decimal("120")
        assert comparison["baseline"]["nutrition_days_with_data"] == 5
        assert comparison["comparison"]["nutrition_days_with_data"] == 2
        assert all(item["provider_key"] == "apple_health" for item in comparison["baseline"]["providers"])
        assert all(item["provider_key"] == "apple_health" for item in comparison["comparison"]["providers"])
        citations = [energy["id"], protein["id"]]
        if len(outputs) > 1:
            weight = outputs[1]["payload"]
            assert [(item["date"], Decimal(item["value"]), item["provider_key"]) for item in weight["evidence"]] == [
                ("2026-11-30", Decimal("80"), "apple_health"),
                ("2026-12-06", Decimal("79.5"), "apple_health"),
            ]
            citations.extend(item["id"] for item in weight["evidence"])
    elif scenario == "micronutrient":
        page = outputs[0]["payload"]
        vitamin_d = next(item for item in page["evidence"] if item["metric"] == "vitamin_d_ug")
        assert vitamin_d["days_with_data"] > 0
        assert vitamin_d["days_with_data"] < vitamin_d["nutrition_days_with_data"]
        assert Decimal(vitamin_d["total"]) == 0
        assert Decimal(vitamin_d["mean_recorded"]) == 0
        assert Decimal(vitamin_d["coverage_percent"]) < 100
        citations = [vitamin_d["id"]]
    else:
        day = outputs[0]["payload"]["days"][0]
        assert day["date"] == "2026-12-06"
        assert day["provider_key"] == "analysis_demo"
        assert day["values"]["fiber_g"] is None
        evidence = outputs[0]["payload"]["evidence"]
        assert evidence and all(item["date"] == day["date"] for item in evidence)
        assert all(item["provider_key"] == "analysis_demo" for item in evidence)
        assert not any(item["metric"] == "fiber_g" for item in evidence)
        citations = [evidence[0]["id"]]
    assert citations and all(item.startswith("nutrition:tool:") for item in citations)
    return citations


@pytest.mark.parametrize("protocol,provider,transport", PROTOCOLS, ids=[item[0] for item in PROTOCOLS])
@pytest.mark.parametrize("scenario", ["weekend", "micronutrient", "preferred-winner-missing-fiber"])
def test_native_quality_scenarios_use_real_context_tools_and_persist_run_local_evidence(
    db: Session,
    user: User,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    provider: ProviderKind,
    transport,
    scenario: str,
) -> None:
    owner = user if scenario == "weekend" else request.getfixturevalue("quality_demo")
    if scenario == "weekend":
        _persist_weekend_scenario(db, owner)
    if scenario == "preferred-winner-missing-fiber":
        _persist_missing_fiber_data(db, owner)
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)
    model_id = "gemini-3-synthetic-model" if provider == ProviderKind.GEMINI else f"synthetic-{protocol}-model"
    connection_args: dict[str, object] = {
        "label": f"Synthetic {protocol} quality provider", "provider_kind": provider.value,
        "model_id": model_id, "enabled": True, "api_key": KEY,
    }
    if provider in {ProviderKind.LOCAL, ProviderKind.GATEWAY}:
        connection_args.update({
            "base_url": "http://provider.example/v1", "compatible_tools_enabled": True,
        })
    connection, _ = ProviderConnectionService(db, owner=owner).put(uuid4(), ProviderConnectionPut(**connection_args))
    ExpertPreferencesService(db, owner=owner).put(ExpertPreferencesPut(
        data_domains=("nutrition", "weight"), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, owner, connection, mode="analysis")
    calls = _call_specs("fiber" if scenario == "preferred-winner-missing-fiber" else scenario)
    requests: list[dict[str, object]] = []
    outputs: list[dict[str, object]] = []
    citations: list[str] = []

    def fake_fetch(_base_url, _path, **kwargs):
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        if len(requests) == 1:
            assert "CALOGRAPH_CONTEXT" in json.dumps(payload)
            if protocol in {"openai_api", "local", "gateway"}:
                assert payload["response_format"]["json_schema"]["strict"] is True
                offered = {item["function"]["name"] for item in payload["tools"]}
            elif protocol == "anthropic":
                assert "output_config" in payload and payload["tools"]
                offered = {item["name"] for item in payload["tools"]}
            else:
                assert payload["generationConfig"]["responseMimeType"] == "application/json"
                offered = {
                    item["name"] for item in payload["tools"][0]["functionDeclarations"]
                }
            assert {name for name, _ in calls}.issubset(offered)
            return _native_response(
                protocol, calls=[calls[0]] if scenario == "weekend" else calls,
            )
        if protocol in {"openai_api", "local", "gateway"}:
            assert payload["messages"][-1]["role"] == "tool"
        elif protocol == "anthropic":
            assert payload["messages"][-1]["content"][0]["type"] == "tool_result"
        else:
            assert payload["contents"][-1]["role"] == "user"
            assert "functionResponse" in payload["contents"][-1]["parts"][0]
        call_index = len(requests) - 2 if scenario == "weekend" else 0
        output = _tool_output(protocol, payload, call_index)
        assert output["status"] == "success"
        assert output["call_id"] == f"quality-call-{call_index + 1}"
        outputs.append(output)
        if scenario == "weekend" and len(requests) == 2:
            comparison_ids = _assert_scenario("weekend", [outputs[0]])
            citations.extend(comparison_ids)
            return _native_response(
                protocol, calls=[calls[1]], call_offset=1,
            )
        if scenario == "weekend":
            weight = outputs[1]["payload"]
            assert [(item["date"], Decimal(item["value"]), item["provider_key"]) for item in weight["evidence"]] == [
                ("2026-11-30", Decimal("80"), "apple_health"),
                ("2026-12-06", Decimal("79.5"), "apple_health"),
            ]
            citations.extend(item["id"] for item in weight["evidence"])
        else:
            citations[:] = _assert_scenario("micronutrient" if scenario == "micronutrient" else "fiber", outputs)
        return _native_response(protocol, answer=_response_answer(citations))

    monkeypatch.setattr(transport, "fetch_provider_json", fake_fetch)
    runs.execute_run(owner.id, run_id)
    outcome = runs.ExpertRunService(db, owner=owner).get_run(run_id)
    assert len(requests) == (3 if scenario == "weekend" else 2), (outcome.error_code, outputs, citations)
    assert outcome.state == "succeeded", (outcome.error_code, outputs, citations)
    assert outcome.provider_kind == provider
    stored = db.get(ExpertRun, (owner.id, run_id))
    assert stored is not None
    snapshots = stored.context["tool_reads"]
    assert len(snapshots) == len(calls)
    persisted_ids = {
        evidence["id"]
        for snapshot in snapshots
        for evidence in snapshot.get("evidence", [])
    }
    assert set(citations).issubset(persisted_ids)
    assert all(
        any(f"tool:{index}:" in evidence_id for index in range(1, len(calls) + 1))
        for evidence_id in persisted_ids
    )
    with SessionLocal() as reload_db:
        reloaded_owner = reload_db.get(User, owner.id)
        assert reloaded_owner is not None
        reloaded = ExpertRunService(reload_db, owner=reloaded_owner).get_run(run_id)
        assert reloaded.state == "succeeded"
        assert reloaded.answer is not None
        assert set(reloaded.answer.findings[0].evidence_ids) == set(citations)


@pytest.mark.parametrize("protocol,provider,transport", PROTOCOLS[:3], ids=[item[0] for item in PROTOCOLS[:3]])
def test_native_quality_runs_reject_forged_evidence_after_real_tool_read(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    provider: ProviderKind,
    transport,
) -> None:
    owner = user
    _persist_weekend_scenario(db, owner)
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)
    connection, _ = ProviderConnectionService(db, owner=owner).put(uuid4(), ProviderConnectionPut(
        label=f"Synthetic {protocol} forged evidence provider", provider_kind=provider.value,
        model_id="gemini-3-synthetic-model" if provider == ProviderKind.GEMINI else f"synthetic-{protocol}-model",
        enabled=True, api_key=KEY,
    ))
    ExpertPreferencesService(db, owner=owner).put(ExpertPreferencesPut(
        data_domains=("nutrition", "weight"), include_meal_names=False,
    ))
    run_id = _queue_for_connection(db, owner, connection, mode="analysis")
    calls = _call_specs("weekend")[:1]
    requests: list[dict[str, object]] = []
    actual_id: str | None = None

    def fake_fetch(_base_url, _path, **kwargs):
        nonlocal actual_id
        payload = json.loads(kwargs["request_body"])
        requests.append(payload)
        if len(requests) == 1:
            return _native_response(protocol, calls=calls)
        output = _tool_output(protocol, payload, 0)
        assert output["status"] == "success" and output["call_id"] == "quality-call-1"
        comparison = output["payload"]
        actual_id = next(item["id"] for item in comparison["evidence"] if item["metric"] == "dietary_energy_kcal")
        forged = actual_id.replace("tool:1:", "tool:99:")
        return _native_response(protocol, answer=_response_answer([forged]))

    monkeypatch.setattr(transport, "fetch_provider_json", fake_fetch)
    runs.execute_run(owner.id, run_id)
    assert len(requests) == 2 and actual_id is not None
    outcome = ExpertRunService(db, owner=owner).get_run(run_id)
    assert outcome.state == "failed" and outcome.error_code == "invalid_evidence"
    assert outcome.answer is None
    stored = db.get(ExpertRun, (owner.id, run_id))
    assert stored is not None
    assert len(stored.context["tool_reads"]) == 1
    assert stored.context["tool_reads"][0]["evidence"][0]["id"] == actual_id
