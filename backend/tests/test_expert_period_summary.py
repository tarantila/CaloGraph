from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.expert.service as expert_service
from app.ai.contracts import AIToolCall
from app.analytics.provider_selection import NutritionProviderSelection
from app.expert.context import _aggregate_range
from app.expert.contracts import NUTRITION_METRICS, PeriodSummaryPage, PeriodSummaryQuery
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import NutritionExpertReader, PeriodSummaryReadInvalid
from app.expert.tools import NutritionExpertToolExecutor, ToolFailure, ToolSuccess, tool_catalog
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

START = date(2026, 11, 1)


def _canonical(start: date, values: list[tuple[str | None, dict[str, Decimal | None]]]):
    days = [SimpleNamespace(date=start + timedelta(days=index), provider_key=provider, **metrics)
            for index, (provider, metrics) in enumerate(values)]
    return SimpleNamespace(
        start_date=start, end_date=start + timedelta(days=len(days) - 1),
        period_days=len(days), selected_provider=SimpleNamespace(provider_key="provider-a"), days=days,
    )


def _metrics(**values: Decimal | None) -> dict[str, Decimal | None]:
    return {metric: values.get(metric) for metric in NUTRITION_METRICS}


def _prepare(db: Session, user: User, monkeypatch: pytest.MonkeyPatch, canonical):
    selection = SimpleNamespace(
        provider_key="provider-a", source_instance_id=user.id,
        provider_sources=(("provider-a", user.id), ("provider-b", user.id)),
    )
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(expert_service, "resolve_nutrition_provider", lambda *_a, **_kw: selection)

    def read(_db, **kwargs):
        calls.append(kwargs)
        return canonical

    monkeypatch.setattr(expert_service, "read_analysis_nutrition", read)
    return calls


def test_query_is_strict_and_bounds_date_max_and_365_days() -> None:
    assert PeriodSummaryQuery(start=date.max, end=date.max)
    assert PeriodSummaryQuery(start=START, end=START + timedelta(days=364))
    for data in (
        {"start": START, "end": START, "user_id": "other"},
        {"start": START, "end": START, "provider": "provider-b"},
        {"start": START, "end": START, "page_size": 1},
    ):
        with pytest.raises(ValueError):
            PeriodSummaryQuery.model_validate(data)
    with pytest.raises(ValueError):
        PeriodSummaryQuery(start=START, end=START + timedelta(days=365))


def test_period_summary_uses_recorded_denominators_and_shared_arithmetic(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical(START, [
        ("provider-a", _metrics(dietary_energy_kcal=Decimal(0), protein_g=Decimal("2.5"))),
        ("provider-a", _metrics(dietary_energy_kcal=Decimal("10"))),
        ("provider-b", _metrics(carbohydrates_g=Decimal("9"))),
    ])
    calls = _prepare(db, user, monkeypatch, canonical)
    result = NutritionExpertReader(db, owner=user).get_period_summary(
        PeriodSummaryQuery(start=START, end=START + timedelta(days=2)),
    )

    assert calls == [{
        "user_id": user.id, "selection": calls[0]["selection"],
        "start": START, "end": START + timedelta(days=2), "include_meals": False,
    }]
    assert result.calendar_days == 3
    assert result.nutrition_days_with_data == 3
    assert [(item.provider_key, item.days_with_data) for item in result.providers] == [
        ("provider-a", 2), ("provider-b", 1),
    ]
    energy = result.metrics[0]
    assert (energy.count, energy.total, energy.mean, energy.unit) == (2, Decimal("10"), Decimal("5"), "kcal")
    assert result.metrics[1].count == 1 and result.metrics[1].total == Decimal("2.5")
    assert result.metrics[2].count == 1 and result.metrics[2].unit == "g"
    assert result.metrics[3].count == 0
    assert result.metrics[3].total is None and result.metrics[3].mean is None
    assert result.evidence[0].id == f"nutrition:summary:{START}:{START + timedelta(days=2)}:dietary_energy_kcal"
    assert result.model_dump(mode="json")["metrics"][0]["total"] == "10"

    raw_days = {
        day.date: (day.provider_key, {metric: getattr(day, metric) for metric in NUTRITION_METRICS}, ())
        for day in canonical.days
    }
    _calendar, _nutrition_days, expected, _providers, *_ = _aggregate_range(
        raw_days, START, START + timedelta(days=2), [],
    )
    assert [(item.count, item.total, item.mean) for item in result.metrics] == [
        (item.count, item.total, item.mean) for item in expected
    ]


@pytest.mark.parametrize("corruption", [
    "start", "period", "period_type", "selected", "selected_missing", "missing",
    "duplicate", "out_of_range", "day_missing", "provider", "without_provider", "nonfinite",
])
def test_malformed_canonical_period_fails_closed(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, corruption: str,
) -> None:
    canonical = _canonical(START, [
        ("provider-a", _metrics(dietary_energy_kcal=Decimal("1"))),
        (None, _metrics()),
    ])
    if corruption == "start":
        canonical.start_date = START + timedelta(days=1)
    elif corruption == "period":
        canonical.period_days = 99
    elif corruption == "period_type":
        canonical.period_days = True
    elif corruption == "selected":
        canonical.selected_provider.provider_key = "provider-b"
    elif corruption == "selected_missing":
        canonical.selected_provider = None
    elif corruption == "missing":
        canonical.days.pop()
    elif corruption == "duplicate":
        canonical.days[1].date = canonical.days[0].date
    elif corruption == "out_of_range":
        canonical.days[1].date = START + timedelta(days=5)
    elif corruption == "day_missing":
        del canonical.days[0].protein_g
    elif corruption == "provider":
        canonical.days[0].provider_key = "provider-c"
    elif corruption == "without_provider":
        canonical.days[1].dietary_energy_kcal = Decimal("1")
    else:
        canonical.days[0].dietary_energy_kcal = Decimal("NaN")
    _prepare(db, user, monkeypatch, canonical)
    with pytest.raises(PeriodSummaryReadInvalid):
        NutritionExpertReader(db, owner=user).get_period_summary(
            PeriodSummaryQuery(start=START, end=START + timedelta(days=1)),
        )


def test_catalog_is_nutrition_only_and_executor_rechecks_domain(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert {tool.name for tool in tool_catalog()} == {
        "get_nutrition_days", "get_period_summary", "compare_periods", "get_nutrient_coverage",
    }
    assert "get_period_summary" not in {tool.name for tool in tool_catalog(("weight",))}
    assert "compare_periods" not in {tool.name for tool in tool_catalog(("weight",))}
    assert "get_period_summary" in {tool.name for tool in tool_catalog(("nutrition",), include_meal_names=False)}
    assert "compare_periods" in {tool.name for tool in tool_catalog(("nutrition",), include_meal_names=False)}
    ExpertPreferencesService(db, owner=user).put(
        ExpertPreferencesPut(data_domains=("weight",), include_meal_names=False),
    )
    monkeypatch.setattr(
        expert_service, "read_analysis_nutrition",
        lambda *_a, **_kw: pytest.fail("disabled nutrition must not be read"),
    )
    result = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="summary-disabled", name="get_period_summary",
        arguments_json=json.dumps({"start": START.isoformat(), "end": START.isoformat()}),
    ))
    assert isinstance(result, ToolFailure) and result.error_code == "nutrition_disabled"


def test_summary_contract_rejects_impossible_counts_and_duplicate_providers(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = _canonical(START, [("provider-a", _metrics(dietary_energy_kcal=Decimal("1")))])
    _prepare(db, user, monkeypatch, canonical)
    page = NutritionExpertReader(db, owner=user).get_period_summary(
        PeriodSummaryQuery(start=START, end=START),
    )
    invalid = page.model_dump(mode="python")
    invalid["metrics"][0]["count"] = 2
    invalid["evidence"][0]["count"] = 2
    with pytest.raises(ValueError):
        PeriodSummaryPage.model_validate(invalid)
    invalid = page.model_dump(mode="python")
    invalid["providers"] = [*invalid["providers"], invalid["providers"][0]]
    with pytest.raises(ValueError):
        PeriodSummaryPage.model_validate(invalid)


def test_executor_rejects_duplicate_and_injected_arguments(
    db: Session, user: User,
) -> None:
    executor = NutritionExpertToolExecutor(db, owner=user)
    for arguments in (
        '{"start":"2026-11-01","end":"2026-11-01","start":"2026-11-01"}',
        '{"start":"2026-11-01","end":"2026-11-01","user_id":"other"}',
        '{"start":"2026-11-01","end":"2026-11-01","provider":"provider-b"}',
    ):
        result = executor.execute(AIToolCall(
            call_id="summary-invalid", name="get_period_summary", arguments_json=arguments,
        ))
        assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"


def test_summary_executor_remains_owner_bound_and_admin_does_not_read_another_account(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_admin = User(
        username="summary-other-admin", password_hash="synthetic", timezone=user.timezone,
        is_active=True, is_admin=True,
    )
    db.add(other_admin)
    db.flush()
    canonical = _canonical(START, [("provider-a", _metrics(protein_g=Decimal("4")))])
    selection = SimpleNamespace(
        provider_key="provider-a", source_instance_id=user.id,
        provider_sources=(("provider-a", user.id),),
    )
    monkeypatch.setattr(
        expert_service, "resolve_nutrition_provider",
        lambda _db, *, user_id, **_kw: selection if user_id == user.id else None,
    )
    monkeypatch.setattr(expert_service, "read_analysis_nutrition", lambda *_a, **_kw: canonical)
    arguments = json.dumps({"start": START.isoformat(), "end": START.isoformat()})
    own = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="summary-own", name="get_period_summary", arguments_json=arguments,
    ))
    other = NutritionExpertToolExecutor(db, owner=other_admin).execute(AIToolCall(
        call_id="summary-other", name="get_period_summary", arguments_json=arguments,
    ))
    assert isinstance(own, ToolSuccess) and own.payload.metrics[1].total == Decimal("4")
    assert isinstance(other, ToolFailure) and other.error_code == "provider_unavailable"


def test_inactive_account_cannot_read_period_summary(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user.is_active = False
    user.deactivated_at = datetime.now(UTC)
    db.commit()
    monkeypatch.setattr(
        expert_service, "read_analysis_nutrition",
        lambda *_a, **_kw: pytest.fail("inactive account must not reach canonical nutrition reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="summary-inactive", name="get_period_summary",
        arguments_json=json.dumps({"start": START.isoformat(), "end": START.isoformat()}),
    ))
    assert isinstance(result, ToolFailure) and result.error_code == "account_inactive"


def test_real_canonical_summary_preserves_owner_f1_missing_and_zero(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = seed_analysis_demo(
        db, password="synthetic-expert-test-password", today=START + timedelta(days=89),
    )
    owner = db.get(User, owner_id)
    assert owner is not None
    reader = NutritionExpertReader(db, owner=owner)
    query = PeriodSummaryQuery(start=START, end=START)
    baseline = reader.get_period_summary(query)
    baseline_metrics = {item.metric: item for item in baseline.metrics}
    assert baseline_metrics["fiber_g"].count == 1
    assert baseline_metrics["fiber_g"].total is not None
    assert baseline_metrics["fiber_g"].total > 0
    call = AIToolCall(
        call_id="summary-real", name="get_period_summary",
        arguments_json=json.dumps({"start": START.isoformat(), "end": START.isoformat()}),
    )
    own = NutritionExpertToolExecutor(db, owner=owner).execute(call)
    assert isinstance(own, ToolSuccess) and own.payload == baseline
    for administrator in (False, True):
        user.is_admin = administrator
        db.commit()
        other = NutritionExpertToolExecutor(db, owner=user).execute(call)
        assert isinstance(other, ToolFailure) and other.error_code == "provider_unavailable"

    full_bound = reader.get_period_summary(PeriodSummaryQuery(
        start=START - timedelta(days=364), end=START,
    ))
    assert full_bound.calendar_days == 365 and full_bound.nutrition_days_with_data == 1
    empty = reader.get_period_summary(PeriodSummaryQuery(start=date.max, end=date.max))
    assert empty.nutrition_days_with_data == 0 and empty.providers == ()
    assert all(item.count == 0 and item.total is None and item.mean is None for item in empty.metrics)

    instant = datetime(START.year, START.month, START.day, 12, tzinfo=UTC)
    run = create_apple_health_nutrition_run(db, user_id=owner.id)
    event = persist_apple_food_correlation(
        db, user_id=owner.id, run=run, timezone=owner.timezone,
        correlation=AppleFoodCorrelation(
            source_name="Synthetic Apple", source_version="1", device=None,
            start_at=instant, end_at=instant, creation_at=instant,
            food_name="untrusted synthetic meal label", external_uuid="period-summary-fixture",
            metadata=(),
            nutrients=tuple(
                AppleFoodNutrient(
                    raw_type=raw, raw_value=value, value=Decimal(value), unit=unit,
                    start_at=instant, end_at=instant, source_name="Synthetic Apple", source_version="1",
                )
                for raw, value, unit in (
                    ("HKQuantityTypeIdentifierDietaryEnergyConsumed", "612.345679", "kcal"),
                    ("HKQuantityTypeIdentifierDietaryProtein", "0", "g"),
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
    for field in db.scalars(select(NutritionFieldObservation).where(
        NutritionFieldObservation.user_id == owner.id,
        NutritionFieldObservation.source_observation_id == source.id,
    )):
        field.coverage_state = CoverageState.COMPLETE.value
    run.coverage_state = CoverageState.COMPLETE.value
    run.status = "completed"
    db.commit()
    apple = apple_health_source_instance_id(owner.id)
    selection = NutritionProviderSelection(
        "apple_health", apple,
        (("apple_health", apple), ("analysis_demo", demo_source_instance_id(owner.id))),
    )
    monkeypatch.setattr(
        expert_service, "resolve_nutrition_provider",
        lambda _db, *, user_id, **_kw: selection if user_id == owner.id else None,
    )
    monkeypatch.setattr(
        "app.analytics.nutrition_analysis._named_meals",
        lambda *_a, **_kw: pytest.fail("period summary must not read meal names"),
    )
    summary = reader.get_period_summary(query)
    metrics = {item.metric: item for item in summary.metrics}
    assert metrics["dietary_energy_kcal"].total == Decimal("612.345679")
    assert metrics["protein_g"].count == 1 and metrics["protein_g"].total == 0
    assert metrics["protein_g"].mean == 0
    assert metrics["fiber_g"].count == 0
    assert metrics["fiber_g"].total is None and metrics["fiber_g"].mean is None
    assert [(item.provider_key, item.days_with_data) for item in summary.providers] == [("apple_health", 1)]
    assert "untrusted synthetic meal label" not in summary.model_dump_json()
