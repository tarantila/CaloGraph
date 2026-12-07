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
from app.ai.contracts import FinishReason, GenerationResult
from app.analytics.nutrition_analysis import read_analysis_nutrition
from app.analytics.provider_selection import NutritionProviderSelection
from app.expert.runs import ExpertRunService
from app.importers.apple_xml import AppleFoodCorrelation, AppleFoodNutrient
from app.models import User
from app.nutrition.enums import CoverageState
from app.nutrition.models import NutritionFieldObservation, NutritionSourceObservation
from app.services.analysis_demo import demo_source_instance_id, seed_analysis_demo
from app.services.apple_health_nutrition_ingestion import (
    apple_health_source_instance_id,
    create_apple_health_nutrition_run,
    persist_apple_food_correlation,
)
from tests.test_expert_runs import _queued

TODAY = date(2026, 12, 7)
TARGET_DAY = TODAY - timedelta(days=1)


class _FixedContextDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = datetime(2026, 12, 7, 12, tzinfo=UTC)
        return value if tz is None else value.astimezone(tz)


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
