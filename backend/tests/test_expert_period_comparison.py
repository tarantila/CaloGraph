from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

import app.expert.service as expert_service
from app.ai.contracts import AIToolCall
from app.expert.contracts import (
    NUTRITION_METRICS,
    ComparePeriodsPage,
    ComparePeriodsQuery,
    PeriodSummaryQuery,
)
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import NutritionExpertReader, PeriodSummaryReadInvalid
from app.expert.tools import NutritionExpertToolExecutor, ToolFailure, ToolSuccess, tool_catalog
from app.models import User

BASE = date(2026, 11, 1)


def _query(**values: date) -> dict[str, str]:
    defaults = {
        "baseline_start": BASE,
        "baseline_end": BASE,
        "comparison_start": BASE + timedelta(days=2),
        "comparison_end": BASE + timedelta(days=2),
    }
    defaults.update(values)
    return {key: value.isoformat() for key, value in defaults.items()}


def _canonical(
    start: date, energy: Decimal | None, protein: Decimal | None = None, **extra: Decimal | None,
):
    values = {metric: None for metric in NUTRITION_METRICS}
    values["dietary_energy_kcal"] = energy
    values["protein_g"] = protein
    values.update(extra)
    day = SimpleNamespace(date=start, provider_key="provider-a", **values)
    return SimpleNamespace(
        start_date=start, end_date=start, period_days=1,
        selected_provider=SimpleNamespace(provider_key="provider-a"), days=[day],
    )


def _prepare(db: Session, user: User, monkeypatch: pytest.MonkeyPatch, responses):
    selection = SimpleNamespace(
        provider_key="provider-a", source_instance_id=user.id,
        provider_sources=(("provider-a", user.id),),
    )
    calls = []
    monkeypatch.setattr(expert_service, "resolve_nutrition_provider", lambda *_a, **_kw: selection)

    def read(_db, **kwargs):
        calls.append(kwargs)
        result = responses[(kwargs["start"], kwargs["end"])]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(expert_service, "read_analysis_nutrition", read)
    return calls


def test_query_requires_two_ordered_bounded_inclusive_periods() -> None:
    assert ComparePeriodsQuery.model_validate(_query())
    assert ComparePeriodsQuery(
        baseline_start=date.max - timedelta(days=1), baseline_end=date.max - timedelta(days=1),
        comparison_start=date.max, comparison_end=date.max,
    )
    assert ComparePeriodsQuery(
        baseline_start=BASE, baseline_end=BASE + timedelta(days=364),
        comparison_start=BASE + timedelta(days=366), comparison_end=BASE + timedelta(days=366),
    )
    for data in (
        _query(baseline_end=BASE + timedelta(days=365)),
        _query(comparison_end=BASE + timedelta(days=367)),
        _query(baseline_start=BASE + timedelta(days=1)),
        _query(comparison_start=BASE),
        _query(comparison_start=BASE - timedelta(days=1), comparison_end=BASE - timedelta(days=1)),
        _query() | {"extra": "unexpected"},
    ):
        with pytest.raises(ValueError):
            ComparePeriodsQuery.model_validate(data)


def test_reader_compares_recorded_means_and_keeps_each_period_facts(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline_start, comparison_start = BASE, BASE + timedelta(days=3)
    # The baseline has two days and a mean different from its total.
    baseline = SimpleNamespace(
        start_date=baseline_start, end_date=baseline_start + timedelta(days=1), period_days=2,
        selected_provider=SimpleNamespace(provider_key="provider-a"),
        days=[
            SimpleNamespace(date=baseline_start, provider_key="provider-a", **{
                **{metric: None for metric in NUTRITION_METRICS}, "dietary_energy_kcal": Decimal("10"),
                "protein_g": Decimal("0"), "fat_g": Decimal("4"),
            }),
            SimpleNamespace(date=baseline_start + timedelta(days=1), provider_key="provider-a", **{
                **{metric: None for metric in NUTRITION_METRICS}, "dietary_energy_kcal": Decimal("0"),
            }),
        ],
    )
    calls = _prepare(db, user, monkeypatch, {
        (baseline_start, baseline_start + timedelta(days=1)): baseline,
        (comparison_start, comparison_start): _canonical(
            comparison_start, Decimal("20"), Decimal("0"), fat_g=Decimal("1"),
        ),
    })
    page = NutritionExpertReader(db, owner=user).compare_periods(ComparePeriodsQuery(
        baseline_start=baseline_start, baseline_end=baseline_start + timedelta(days=1),
        comparison_start=comparison_start, comparison_end=comparison_start,
    ))
    assert [(item["start"], item["end"]) for item in calls] == [
        (baseline_start, baseline_start + timedelta(days=1)), (comparison_start, comparison_start),
    ]
    assert (page.start, page.end, page.comparison_basis) == (
        baseline_start, comparison_start, "recorded_day_mean",
    )
    energy = page.evidence[0]
    assert (energy.baseline.count, energy.baseline.total, energy.baseline.mean) == (
        2, Decimal("10"), Decimal("5"),
    )
    assert (energy.comparison.count, energy.comparison.total, energy.comparison.mean) == (
        1, Decimal("20"), Decimal("20"),
    )
    assert energy.mean_difference == Decimal("15")
    assert page.evidence[1].mean_difference == Decimal("0")
    assert page.evidence[3].mean_difference == Decimal("-3")
    assert page.evidence[4].mean_difference is None
    assert page.evidence[0].id == f"nutrition:compare:{BASE}:{BASE + timedelta(days=1)}:{comparison_start}:{comparison_start}:dietary_energy_kcal"
    assert page.baseline.calendar_days == 2 and page.comparison.calendar_days == 1
    assert page.model_dump(mode="json")["evidence"][0]["mean_difference"] == "15"


def test_comparison_tool_catalog_executor_and_strict_json_arguments(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert [item.name for item in tool_catalog()] == [
        "get_nutrition_days", "get_period_summary", "compare_periods", "get_nutrient_coverage",
    ]
    assert "compare_periods" not in {item.name for item in tool_catalog(("weight",))}
    assert "compare_periods" in {item.name for item in tool_catalog(("nutrition",), include_meal_names=False)}
    bad = (
        '{"baseline_start":"2026-11-01","baseline_start":"2026-11-01"}',
        json.dumps(_query() | {"user_id": str(user.id)}),
        json.dumps(_query() | {"provider": "provider-a"}),
    )
    executor = NutritionExpertToolExecutor(db, owner=user)
    for arguments in bad:
        result = executor.execute(AIToolCall(
            call_id="invalid-compare", name="compare_periods", arguments_json=arguments,
        ))
        assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("weight",), include_meal_names=False,
    ))
    monkeypatch.setattr(expert_service, "read_analysis_nutrition", lambda *_a, **_kw: pytest.fail("disabled"))
    disabled = executor.execute(AIToolCall(
        call_id="disabled-compare", name="compare_periods", arguments_json=json.dumps(_query()),
    ))
    assert isinstance(disabled, ToolFailure) and disabled.error_code == "nutrition_disabled"


def test_second_period_failure_fails_closed_and_inactive_owner_is_not_read(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = BASE, BASE + timedelta(days=2)
    calls = _prepare(db, user, monkeypatch, {
        (first, first): _canonical(first, Decimal("1")),
        (second, second): PeriodSummaryReadInvalid("synthetic read failure"),
    })
    result = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="failed-second", name="compare_periods", arguments_json=json.dumps(_query()),
    ))
    assert isinstance(result, ToolFailure) and result.error_code == "provider_not_ready"
    assert [call["start"] for call in calls] == [first, second]

    user.is_active = False
    user.deactivated_at = datetime.now(UTC)
    db.commit()
    monkeypatch.setattr(expert_service, "read_analysis_nutrition", lambda *_a, **_kw: pytest.fail("inactive"))
    inactive = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="inactive-compare", name="compare_periods", arguments_json=json.dumps(_query()),
    ))
    assert isinstance(inactive, ToolFailure) and inactive.error_code == "account_inactive"


def test_comparison_contract_revalidates_derived_direction_and_period_facts(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = BASE, BASE + timedelta(days=2)
    _prepare(db, user, monkeypatch, {
        (first, first): _canonical(first, Decimal("1")),
        (second, second): _canonical(second, Decimal("3")),
    })
    page = NutritionExpertReader(db, owner=user).compare_periods(ComparePeriodsQuery(
        baseline_start=first, baseline_end=first,
        comparison_start=second, comparison_end=second,
    ))
    valid = page.model_dump(mode="python")
    for mutate in (
        lambda value: value["evidence"][0].update(mean_difference=Decimal("-2")),
        lambda value: value["evidence"][0].update(id="forged"),
        lambda value: value["comparison"].update(calendar_days=2),
        lambda value: value["evidence"][0]["comparison"].update(count=2),
    ):
        invalid = json.loads(json.dumps(valid, default=str), parse_float=Decimal)
        mutate(invalid)
        with pytest.raises(ValueError):
            ComparePeriodsPage.model_validate(invalid)
    forged = page.model_construct(evidence=(page.evidence[0].model_copy(update={"mean_difference": Decimal("-2")}), *page.evidence[1:]))
    with pytest.raises(ValueError):
        ComparePeriodsPage.model_validate(forged.model_dump(mode="python"))


def test_real_canonical_comparison_uses_whole_day_provider_and_preserves_zero(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import select

    from app.analytics.provider_selection import NutritionProviderSelection
    from app.importers.apple_xml import AppleFoodCorrelation, AppleFoodNutrient
    from app.nutrition.enums import CoverageState
    from app.nutrition.models import NutritionFieldObservation, NutritionSourceObservation
    from app.services.analysis_demo import demo_source_instance_id, seed_analysis_demo
    from app.services.apple_health_nutrition_ingestion import (
        apple_health_source_instance_id,
        create_apple_health_nutrition_run,
        persist_apple_food_correlation,
    )

    owner_id = seed_analysis_demo(db, password="synthetic-expert-test-password", today=BASE + timedelta(days=89))
    owner = db.get(User, owner_id)
    assert owner is not None
    real_query = ComparePeriodsQuery(
        baseline_start=BASE, baseline_end=BASE,
        comparison_start=BASE + timedelta(days=1), comparison_end=BASE + timedelta(days=1),
    )
    direct = NutritionExpertReader(db, owner=owner).compare_periods(real_query)
    real_call = AIToolCall(
        call_id="comparison-real-owner", name="compare_periods",
        arguments_json=real_query.model_dump_json(),
    )
    owned = NutritionExpertToolExecutor(db, owner=owner).execute(real_call)
    assert isinstance(owned, ToolSuccess) and owned.payload == direct
    for administrator in (False, True):
        user.is_admin = administrator
        db.commit()
        other = NutritionExpertToolExecutor(db, owner=user).execute(real_call)
        assert isinstance(other, ToolFailure) and other.error_code == "provider_unavailable"
    before = NutritionExpertReader(db, owner=owner).get_period_summary(
        PeriodSummaryQuery(start=BASE, end=BASE),
    )
    assert next(item for item in before.metrics if item.metric == "fiber_g").count == 1

    day = BASE + timedelta(days=1)
    instant = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
    run = create_apple_health_nutrition_run(db, user_id=owner.id)
    event = persist_apple_food_correlation(
        db, user_id=owner.id, run=run, timezone=owner.timezone,
        correlation=AppleFoodCorrelation(
            source_name="Synthetic Apple", source_version="1", device=None,
            start_at=instant, end_at=instant, creation_at=instant,
            food_name="synthetic comparison meal", external_uuid="period-comparison-fixture",
            metadata=(), nutrients=tuple(
                AppleFoodNutrient(
                    raw_type=raw, raw_value=value, value=Decimal(value), unit=unit,
                    start_at=instant, end_at=instant, source_name="Synthetic Apple", source_version="1",
                )
                for raw, value, unit in (
                    ("HKQuantityTypeIdentifierDietaryEnergyConsumed", "20", "kcal"),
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
    monkeypatch.setattr(expert_service, "resolve_nutrition_provider", lambda *_a, **_kw: selection)
    page = NutritionExpertReader(db, owner=owner).compare_periods(ComparePeriodsQuery(
        baseline_start=BASE, baseline_end=BASE,
        comparison_start=day, comparison_end=day,
    ))
    evidence = {item.metric: item for item in page.evidence}
    assert evidence["dietary_energy_kcal"].baseline.mean is not None
    assert evidence["dietary_energy_kcal"].comparison.mean == Decimal("20")
    assert evidence["dietary_energy_kcal"].mean_difference == Decimal("20") - evidence["dietary_energy_kcal"].baseline.mean
    assert evidence["protein_g"].comparison.mean == Decimal("0")
    assert evidence["fiber_g"].comparison.count == 0
    assert evidence["fiber_g"].comparison.mean is None and evidence["fiber_g"].mean_difference is None
    assert page.comparison.providers[0].provider_key == "apple_health"
    assert "synthetic comparison meal" not in page.model_dump_json()
