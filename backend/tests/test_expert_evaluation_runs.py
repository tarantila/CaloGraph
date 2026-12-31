"""Exercise synthetic quality evidence through the durable Expert run path.

Generation is scripted so these tests verify context construction, structural
evidence validation and persistence; they do not score natural-language model
reasoning.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

import app.expert.context as expert_context
import app.expert.runs as runs
import app.expert.subscription_tools as subscription_tools
from app.ai.contracts import (
    AIProviderState,
    AIToolCall,
    FinishReason,
    GenerationResult,
    ProviderKind,
    ToolTurnResult,
)
from app.analytics.nutrition_analysis import read_analysis_nutrition
from app.analytics.provider_selection import NutritionProviderSelection
from app.database import SessionLocal
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.runs import ExpertRunService
from app.importers.apple_xml import AppleFoodCorrelation, AppleFoodNutrient
from app.models import HealthSample, ImportBatch, User, UserProfile
from app.nutrition.enums import CoverageState
from app.nutrition.models import NutritionFieldObservation, NutritionSourceObservation
from app.services.analysis_demo import demo_source_instance_id, seed_analysis_demo
from app.services.apple_health_nutrition_ingestion import (
    apple_health_source_instance_id,
    create_apple_health_nutrition_run,
    persist_apple_food_correlation,
)
from tests.expert_answer_quality_cases import ANALYSIS_STARTER_DE, ANSWER_QUALITY_CASES
from tests.expert_quality_scenarios import (
    _persist_synthetic_nutrition_days,
    persist_profile_context,
    persist_target_change,
    quality_facts,
)
from tests.test_expert_runs import _plan_connection, _queue_for_connection, _queued

TODAY = date(2026, 12, 7)
TARGET_DAY = TODAY - timedelta(days=1)


class _FixedContextDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = datetime(2026, 12, 7, 12, tzinfo=UTC)
        return value if tz is None else value.astimezone(tz)


def test_answer_quality_cases_keep_starter_goal_and_reference_facts_aligned() -> None:
    assert {case["id"] for case in ANSWER_QUALITY_CASES} == {
        "weight_goal_and_numeric_followup",
        "muscle_goal_food_implementation",
        "sparse_unknown_context",
    }
    for case in ANSWER_QUALITY_CASES:
        assert case["first_turn_intent"] == "analysis_starter"
        assert case["analysis_prompt_key"] == "analysisPrompt"
        assert case["prompt"] == ANALYSIS_STARTER_DE
        assert len(case["turns"]) == 2
        assert case["turns"][0]["intent"] == "analysis_starter"
        assert case["turns"][0]["prompt"] == case["prompt"]
        assert case["profile"]["nutrition_goal"] == case["goal"]
        context_and_reference = " ".join((
            *case["known_facts"],
            *(turn["reference_answer"] for turn in case["turns"]),
        )).casefold()
        for turn in case["turns"]:
            assert turn["reference_answer"] and turn["rubric"]
            for expected_fact in turn["expected_facts"]:
                assert expected_fact.casefold() in context_and_reference


@pytest.fixture
def analysis_demo(db: Session, user: User) -> User:
    # The supported seeder requires a separate bootstrap account and writes
    # only deterministic synthetic data into the disposable unit-test DB.
    del user
    user_id = seed_analysis_demo(db, password="synthetic-quality-test-password", today=TODAY)
    owner = db.get(User, user_id)
    assert owner is not None
    return owner


def _context_payload(request) -> dict:
    context_chunks = [
        message.content.partition("\n")[2]
        for message in request.messages
        if message.content.startswith("CALOGRAPH_CONTEXT ")
    ]
    return json.loads("".join(context_chunks))


def _records(value: dict) -> list[dict]:
    return [dict(zip(value["columns"], row, strict=True)) for row in value["rows"]]


def _persist_weekend_scenario(db: Session, owner: User) -> tuple[date, date, date, date]:
    """Persist a small Apple Health scenario through the canonical ingestion path."""
    weekday_start = date(2026, 11, 30)
    weekday_end = date(2026, 12, 4)
    weekend_start = date(2026, 12, 5)
    weekend_end = date(2026, 12, 6)
    _persist_synthetic_nutrition_days(db, owner, tuple(
        (weekday_start + timedelta(days=offset), "1800" if offset < 5 else "2400", "120")
        for offset in range(7)
    ), label="weekend-quality")
    batch = ImportBatch(user_id=owner.id, source_type="apple_health_xml", status="completed")
    db.add(batch)
    db.flush()
    for day, kilograms in ((weekday_start, "80"), (weekend_end, "79.5")):
        instant = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
        db.add(HealthSample(
            user_id=owner.id,
            import_batch_id=batch.id,
            external_sample_id=f"weekend-quality-weight-{day.isoformat()}",
            fingerprint=f"weekend-quality-weight-{day.isoformat()}".ljust(64, "0"),
            source_type="apple_health_xml",
            source_name="Synthetic Apple Health",
            source_identifier="synthetic-test-device",
            metric_type="weight_kg",
            value=Decimal(kilograms),
            unit="kg",
            original_value=Decimal(kilograms),
            original_unit="kg",
            start_at=instant,
            end_at=instant,
            local_date=day,
            timezone=owner.timezone,
        ))
    db.commit()
    return weekday_start, weekday_end, weekend_start, weekend_end


@pytest.mark.parametrize("forge_evidence", [False, True], ids=["persisted", "forged-evidence"])
def test_sparse_zero_micronutrient_evidence_runs_through_context_and_persistence(
    db: Session,
    analysis_demo: User,
    monkeypatch: pytest.MonkeyPatch,
    forge_evidence: bool,
) -> None:
    _conversation_id, run_id, payload = _queued(db, analysis_demo, mode="analysis")
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)
    generated_requests = []
    evidence_id = (
        "nutrition:micronutrient:forged:all-available"
        if forge_evidence else "nutrition:micronutrient:vitamin_d_ug:all-available"
    )

    def scripted_generate(_kind, *, request, **_kwargs):
        generated_requests.append(request)
        return GenerationResult(
            content=json.dumps({
                "text": "Synthetic structural-evaluation answer.",
                "findings": [{
                    "kind": "observation",
                    "text": "Recorded vitamin D coverage is sparse; a recorded zero is not a missing value.",
                    "evidence_ids": [evidence_id],
                }],
            }),
            model_id="synthetic-model",
            finish_reason=FinishReason.SUCCESS,
        )

    monkeypatch.setattr(runs, "generate", scripted_generate)
    runs.execute_run(analysis_demo.id, run_id)

    view = ExpertRunService(db, owner=analysis_demo).get_run(run_id)
    assert len(generated_requests) == 1, (view.state, view.error_code)
    context = _context_payload(generated_requests[0])
    vitamin_d = next(
        item for item in _records(context["micronutrients"])
        if item["metric"] == "vitamin_d_ug"
    )
    assert vitamin_d["days_with_data"] > 0
    assert vitamin_d["days_with_data"] < vitamin_d["nutrition_days_with_data"]
    assert Decimal(vitamin_d["total"]) == 0
    assert Decimal(vitamin_d["mean_recorded"]) == 0
    assert Decimal(vitamin_d["coverage_percent"]) < 100

    if forge_evidence:
        assert view.state == "failed"
        assert view.error_code == "invalid_evidence"
        assert view.answer is None
    else:
        assert view.state == "succeeded"
        assert view.preferences_version == payload.preferences_version
        assert view.answer is not None
        finding = view.answer.findings[0]
        assert finding.evidence_ids == ("nutrition:micronutrient:vitamin_d_ug:all-available",)
        assert finding.evidence_ids[0] in {
            item["evidence_id"] for item in _records(context["micronutrients"])
        }


def test_whole_day_winner_missing_value_is_not_filled_from_lower_provider(
    db: Session,
    analysis_demo: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _conversation_id, run_id, _payload = _queued(db, analysis_demo, mode="analysis")
    instant = datetime(TARGET_DAY.year, TARGET_DAY.month, TARGET_DAY.day, 12, tzinfo=UTC)
    ingestion_run = create_apple_health_nutrition_run(db, user_id=analysis_demo.id)
    event = persist_apple_food_correlation(
        db,
        user_id=analysis_demo.id,
        run=ingestion_run,
        timezone=analysis_demo.timezone,
        correlation=AppleFoodCorrelation(
            source_name="Synthetic Apple",
            source_version="1",
            device=None,
            start_at=instant,
            end_at=instant,
            creation_at=instant,
            food_name="Synthetic imported meal",
            external_uuid="quality-evaluation-apple-day",
            metadata=(),
            nutrients=tuple(
                AppleFoodNutrient(
                    raw_type=raw,
                    raw_value=value,
                    value=Decimal(value),
                    unit=unit,
                    start_at=instant,
                    end_at=instant,
                    source_name="Synthetic Apple",
                    source_version="1",
                )
                for raw, value, unit in (
                    ("HKQuantityTypeIdentifierDietaryEnergyConsumed", "612.345679", "kcal"),
                    ("HKQuantityTypeIdentifierDietaryProtein", "20", "g"),
                    ("HKQuantityTypeIdentifierDietaryCarbohydrates", "80", "g"),
                    ("HKQuantityTypeIdentifierDietaryFatTotal", "20", "g"),
                )
            ),
        ),
    )
    event.coverage_state = CoverageState.COMPLETE.value
    source = db.get(NutritionSourceObservation, event.source_observation_id)
    assert source is not None
    source.coverage_state = CoverageState.COMPLETE.value
    for field in db.query(NutritionFieldObservation).filter_by(
        user_id=analysis_demo.id,
        source_observation_id=source.id,
    ):
        field.coverage_state = CoverageState.COMPLETE.value
    ingestion_run.coverage_state = CoverageState.COMPLETE.value
    ingestion_run.status = "completed"
    db.commit()

    apple_source = apple_health_source_instance_id(analysis_demo.id)
    demo_source = demo_source_instance_id(analysis_demo.id)
    selection = NutritionProviderSelection(
        "apple_health",
        apple_source,
        (("apple_health", apple_source), ("analysis_demo", demo_source)),
    )
    monkeypatch.setattr(expert_context, "resolve_nutrition_provider", lambda *_a, **_kw: selection)
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)

    lower_only = NutritionProviderSelection("analysis_demo", demo_source, (("analysis_demo", demo_source),))
    lower_day = read_analysis_nutrition(
        db,
        user_id=analysis_demo.id,
        selection=lower_only,
        start=TARGET_DAY,
        end=TARGET_DAY,
        include_meals=False,
    ).days[0]
    assert lower_day.fiber_g is not None

    generated_requests = []

    def scripted_generate(_kind, *, request, **_kwargs):
        generated_requests.append(request)
        context = _context_payload(request)
        day = next(
            item for item in _records(context["daily_nutrition"])
            if item["date"] == TARGET_DAY.isoformat()
        )
        return GenerationResult(
            content=json.dumps({
                "text": "Synthetic structural-evaluation answer.",
                "findings": [{
                    "kind": "observation",
                    "text": "The selected provider has no recorded fiber for this day.",
                    "evidence_ids": [day["evidence_id"]],
                }],
            }),
            model_id="synthetic-model",
            finish_reason=FinishReason.SUCCESS,
        )

    monkeypatch.setattr(runs, "generate", scripted_generate)
    runs.execute_run(analysis_demo.id, run_id)

    assert len(generated_requests) == 1
    context = _context_payload(generated_requests[0])
    winner = next(
        item for item in _records(context["daily_nutrition"])
        if item["date"] == TARGET_DAY.isoformat()
    )
    assert winner["provider_key"] == "apple_health"
    assert winner["values"]["fiber_g"] is None
    assert lower_day.fiber_g is not None

    view = ExpertRunService(db, owner=analysis_demo).get_run(run_id)
    assert view.state == "succeeded"
    assert view.answer is not None
    assert view.answer.findings[0].evidence_ids == (winner["evidence_id"],)


@pytest.mark.parametrize("forge_evidence", [False, True], ids=["persisted", "forged-evidence"])
def test_weekend_intake_comparison_and_decreasing_weight_use_persisted_tool_evidence(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    forge_evidence: bool,
) -> None:
    weekday_start, weekday_end, weekend_start, weekend_end = _persist_weekend_scenario(db, user)
    plan = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, plan, mode="analysis")
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)

    sent = []
    actual_evidence_ids: list[str] = []
    expected_cited_ids: list[str] = []

    def scripted_plan_turn(grant, turn_request, _timeout_seconds, **_preview):
        assert grant.user_id == user.id and grant.connection_id == plan.id
        sent.append(turn_request)
        assert "compare_periods" in {tool.name for tool in turn_request.tools}
        assert "get_weight_history" in {tool.name for tool in turn_request.tools}
        if len(sent) <= 2:
            name = "compare_periods" if len(sent) == 1 else "get_weight_history"
            arguments = (
                {
                    "baseline_start": weekday_start.isoformat(),
                    "baseline_end": weekday_end.isoformat(),
                    "comparison_start": weekend_start.isoformat(),
                    "comparison_end": weekend_end.isoformat(),
                }
                if name == "compare_periods"
                else {"start": weekday_start.isoformat(), "end": weekend_end.isoformat()}
            )
            call = AIToolCall(
                call_id=f"weekend-call-{len(sent)}",
                name=name,
                arguments_json=json.dumps(arguments, separators=(",", ":")),
            )
            return ToolTurnResult(
                model_id=turn_request.request.model_id,
                calls=(call,),
                provider_state=AIProviderState(
                    provider=ProviderKind.CHATGPT_PLAN,
                    model_id=turn_request.request.model_id,
                    payload_json=json.dumps({
                        "version": 1,
                        "owner": str(user.id),
                        "connection": str(plan.id),
                        "credential_version": grant.credential_version,
                        "model": turn_request.request.model_id,
                        "items": [{
                            "id": f"weekend-item-{len(sent)}",
                            "type": "function_call",
                            "status": "completed",
                            "call_id": call.call_id,
                            "name": name,
                            "arguments": call.arguments_json,
                        }],
                    }),
                ),
            )

        assert len(turn_request.exchanges) == 2
        compare_output = json.loads(turn_request.exchanges[0].outputs[0].content)["payload"]
        weight_output = json.loads(turn_request.exchanges[1].outputs[0].content)["payload"]
        energy = next(item for item in compare_output["evidence"] if item["metric"] == "dietary_energy_kcal")
        protein = next(item for item in compare_output["evidence"] if item["metric"] == "protein_g")
        assert compare_output["baseline"]["start"] == weekday_start.isoformat()
        assert compare_output["baseline"]["end"] == weekday_end.isoformat()
        assert compare_output["comparison"]["start"] == weekend_start.isoformat()
        assert compare_output["comparison"]["end"] == weekend_end.isoformat()
        assert compare_output["baseline"]["nutrition_days_with_data"] == 5
        assert compare_output["comparison"]["nutrition_days_with_data"] == 2
        assert energy["baseline"]["count"] == 5 and Decimal(energy["baseline"]["mean"]) == Decimal("1800")
        assert energy["comparison"]["count"] == 2 and Decimal(energy["comparison"]["mean"]) == Decimal("2400")
        assert Decimal(energy["mean_difference"]) == Decimal("600")
        assert Decimal(protein["baseline"]["mean"]) == Decimal(protein["comparison"]["mean"]) == Decimal("120")
        assert Decimal(protein["mean_difference"]) == Decimal("0")
        assert all(provider["provider_key"] == "apple_health" for provider in compare_output["baseline"]["providers"])
        assert all(provider["provider_key"] == "apple_health" for provider in compare_output["comparison"]["providers"])

        assert weight_output["start"] == weekday_start.isoformat()
        assert weight_output["end"] == weekend_end.isoformat()
        assert weight_output["selected_provider"] == "apple_health"
        assert len(weight_output["days"]) == 7
        assert sum(day["value_kg"] is None for day in weight_output["days"]) == 5
        weight_evidence = weight_output["evidence"]
        assert [(item["date"], Decimal(item["value"]), item["provider_key"]) for item in weight_evidence] == [
            (weekday_start.isoformat(), Decimal("80"), "apple_health"),
            (weekend_end.isoformat(), Decimal("79.5"), "apple_health"),
        ]
        actual_evidence_ids.extend(
            [item["id"] for item in compare_output["evidence"]]
            + [item["id"] for item in weight_evidence]
        )
        expected_cited_ids[:] = [
            energy["id"], protein["id"], weight_evidence[0]["id"], weight_evidence[1]["id"],
        ]
        cited_ids = ["nutrition:tool:99:compare:forged"] if forge_evidence else expected_cited_ids
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "Synthetic scripted observations over the recorded periods.",
                    "findings": [{
                        "kind": "observation",
                        "text": "Weekend recorded calorie mean is higher; protein mean is stable, while recorded weight decreases.",
                        "evidence_ids": cited_ids,
                    }],
                }),
                model_id=turn_request.request.model_id,
                finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(subscription_tools, "generate_subscription_turn", scripted_plan_turn)
    runs.execute_run(user.id, run_id)

    assert len(sent) == 3
    context = _context_payload(sent[0].request)
    assert context["coverage_end"] == TODAY.isoformat()
    stored = db.get(runs.ExpertRun, (user.id, run_id))
    view = ExpertRunService(db, owner=user).get_run(run_id)
    assert stored is not None
    assert len(stored.context["tool_reads"]) == 2
    persisted_ids = {
        evidence["id"]
        for read in stored.context["tool_reads"]
        for evidence in read["evidence"]
    }
    assert persisted_ids == set(actual_evidence_ids)
    if forge_evidence:
        assert view.state == "failed"
        assert view.error_code == "invalid_evidence"
        assert view.answer is None
    else:
        assert view.state == "succeeded"
        assert view.answer is not None
        assert view.answer.findings[0].evidence_ids == tuple(expected_cited_ids)

    # This is structural grounding coverage only: scripted text does not measure
    # model prose, causality, hallucination detection, or semantic plateau rejection.


@pytest.mark.parametrize(("scenario", "nutrition_goal"), [
    ("target-change", None), ("profile-context", None), ("profile-context", "build_muscle"),
], ids=["target-change", "profile-without-goal", "profile-with-goal"])
def test_plan_quality_scenarios_preserve_owned_facts_and_evidence(
    db: Session, monkeypatch: pytest.MonkeyPatch, scenario: str, nutrition_goal: str | None,
) -> None:
    # Share the same assertions used at the public-provider JSON boundary.
    from tests.test_expert_native_evaluations import (
        _assert_profile_context,
        _assert_scenario,
        _assert_target_context,
        _call_specs,
    )

    owner, other = (
        persist_target_change(db) if scenario == "target-change" else persist_profile_context(db)
    )
    if scenario == "profile-context":
        profile = db.get(UserProfile, owner.id)
        assert profile is not None
        profile.nutrition_goal = nutrition_goal
        db.commit()
    facts_before = quality_facts(db, owner, other)
    domains = ("nutrition", "targets") if scenario == "target-change" else ("targets", "profile", "health_context")
    ExpertPreferencesService(db, owner=owner).put(ExpertPreferencesPut(
        data_domains=domains, include_meal_names=False,
    ))
    plan = _plan_connection(db, owner)
    run_id = _queue_for_connection(
        db, owner, plan, mode="analysis",
        message=(
            "Compare recorded energy and protein on December 5 and 6 with the valid base targets."
            if scenario == "target-change"
            else "Summarize my recorded diet, intolerances and health notes for a meal suggestion."
        ),
    )
    monkeypatch.setattr(expert_context, "datetime", _FixedContextDateTime)
    calls = _call_specs("target-change") if scenario == "target-change" else []
    sent = []
    citations: list[str] = []

    def scripted_plan_turn(grant, turn_request, _timeout_seconds, **_preview):
        assert grant.user_id == owner.id and grant.connection_id == plan.id
        sent.append(turn_request)
        context = _context_payload(turn_request.request)
        if scenario == "profile-context":
            assert len(sent) == 1 and not turn_request.exchanges
            citations[:] = _assert_profile_context(context, domains, nutrition_goal=nutrition_goal)
        else:
            index = len(turn_request.exchanges)
            if index < len(calls):
                name, arguments = calls[index]
                assert name in {tool.name for tool in turn_request.tools}
                call = AIToolCall(
                    call_id=f"target-quality-{index + 1}", name=name,
                    arguments_json=json.dumps(arguments, separators=(",", ":")),
                )
                return ToolTurnResult(
                    model_id=turn_request.request.model_id, calls=(call,),
                    provider_state=AIProviderState(
                        provider=ProviderKind.CHATGPT_PLAN, model_id=turn_request.request.model_id,
                        payload_json=json.dumps({
                            "version": 1, "owner": str(owner.id), "connection": str(plan.id),
                            "credential_version": grant.credential_version,
                            "model": turn_request.request.model_id,
                            "items": [{
                                "id": f"target-item-{index + 1}", "type": "function_call",
                                "status": "completed", "call_id": call.call_id, "name": name,
                                "arguments": call.arguments_json,
                            }],
                        }),
                    ),
                )
            outputs = [json.loads(exchange.outputs[0].content) for exchange in turn_request.exchanges]
            assert [output["call_id"] for output in outputs] == ["target-quality-1", "target-quality-2"]
            assert all(output["status"] == "success" for output in outputs)
            citations[:] = _assert_scenario("target-change", outputs)
        return ToolTurnResult(
            model_id=turn_request.request.model_id,
            final=GenerationResult(
                content=json.dumps({
                    "text": "Synthetic structured evidence.",
                    "findings": [{"kind": "observation", "text": "Recorded facts.", "evidence_ids": citations}],
                }),
                model_id=turn_request.request.model_id, finish_reason=FinishReason.SUCCESS,
            ),
        )

    monkeypatch.setattr(subscription_tools, "generate_subscription_turn", scripted_plan_turn)
    runs.execute_run(owner.id, run_id)
    if scenario == "target-change" and sent:
        _assert_target_context(_context_payload(sent[0].request))
    assert len(sent) == (3 if scenario == "target-change" else 1)
    assert quality_facts(db, owner, other) == facts_before
    stored = db.get(runs.ExpertRun, (owner.id, run_id))
    assert stored is not None
    if scenario == "target-change":
        assert len(stored.context["tool_reads"]) == 2
        persisted = {
            item["id"] for read in stored.context["tool_reads"] for item in read["evidence"]
        }
        assert set(citations).issubset(persisted)
    else:
        assert _assert_profile_context(stored.context, domains, nutrition_goal=nutrition_goal) == citations
        assert db.get(UserProfile, owner.id, populate_existing=True).nutrition_goal == nutrition_goal
    with SessionLocal() as reload_db:
        reloaded_owner = reload_db.get(User, owner.id)
        assert reloaded_owner is not None
        view = ExpertRunService(reload_db, owner=reloaded_owner).get_run(run_id)
        assert view.state == "succeeded" and view.answer is not None
        assert set(view.answer.findings[0].evidence_ids) == set(citations)
