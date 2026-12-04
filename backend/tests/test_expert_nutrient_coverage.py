from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

import app.expert.tools as expert_tools
from app.analytics.provider_selection import NutritionProviderUnavailable
from app.expert.contracts import (
    NutrientCoveragePage,
    NutrientCoverageQuery,
)
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import (
    NutrientCoverageReadInvalid,
    NutritionExpertReader,
)
from app.expert.tools import (
    NutritionExpertToolExecutor,
    ToolFailure,
    ToolSuccess,
    tool_catalog,
)
from app.models import User
from app.schemas import (
    AnalysisMicronutrientContributorResponse,
    AnalysisMicronutrientDayResponse,
    AnalysisMicronutrientMetricResponse,
    AnalysisMicronutrientResponse,
)
from app.services.analysis_demo import seed_analysis_demo

START = date(2026, 11, 1)
METRIC = "vitamin_c_mg"


def _call(arguments: dict[str, object], *, name: str = "get_nutrient_coverage"):
    from app.ai.contracts import AIToolCall

    return AIToolCall(call_id="coverage-1", name=name, arguments_json=json.dumps(arguments))


def _canonical(
    start: date,
    provider_values: list[tuple[str | None, Decimal | None]],
    *,
    label: str = "Vitamin C",
    unit: str = "mg",
    metric_key: str = METRIC,
    corrupt_total: Decimal | None = None,
    corrupt_count: int | None = None,
    corrupt_contributors: list[tuple[str, int]] | None = None,
):
    values = [value for _provider, value in provider_values if value is not None]
    contributors: dict[str, int] = {}
    for provider, value in provider_values:
        if provider is not None and value is not None:
            contributors[provider] = contributors.get(provider, 0) + 1
    metric = AnalysisMicronutrientMetricResponse(
        metric_key=metric_key, label=label, category="vitamin", unit=unit,
        eu_nrv=Decimal("80"), total=(
            corrupt_total if corrupt_total is not None
            else sum(values, Decimal()) if values else None
        ),
        days_with_data=corrupt_count if corrupt_count is not None else len(values),
        contributors=[
            AnalysisMicronutrientContributorResponse(provider_key=provider, days_with_data=count)
            for provider, count in (corrupt_contributors or list(contributors.items()))
        ],
    )
    return AnalysisMicronutrientResponse(
        start_date=start, end_date=start + timedelta(days=len(provider_values) - 1),
        selected_provider={"provider_key": "provider-a"}, period_days=len(provider_values),
        metrics=[metric], series=[
            AnalysisMicronutrientDayResponse(
                date=start + timedelta(days=index), provider_key=provider, value=value,
            ) for index, (provider, value) in enumerate(provider_values)
        ],
    )


def _reader_with_canonical(db: Session, user: User, monkeypatch, canonical):
    selection = SimpleNamespace(
        provider_key="provider-a", source_instance_id=user.id,
        provider_sources=(("provider-a", user.id), ("provider-b", user.id)),
    )
    calls = []
    monkeypatch.setattr(
        "app.expert.service.resolve_nutrition_provider",
        lambda *_args, **_kwargs: calls.append("resolve") or selection,
    )
    monkeypatch.setattr(
        "app.expert.service.read_analysis_micronutrients",
        lambda *_args, **kwargs: calls.append(kwargs) or canonical,
    )
    return NutritionExpertReader(db, owner=user), calls


def test_query_schema_uses_catalog_and_bounds_inclusive_dates() -> None:
    schema = NutrientCoverageQuery.model_json_schema()
    assert schema["properties"]["metric_key"]["enum"]
    assert METRIC in schema["properties"]["metric_key"]["enum"]
    assert NutrientCoverageQuery(start=date.max, end=date.max, metric_key=METRIC)
    assert NutrientCoverageQuery(start=START, end=START + timedelta(days=364), metric_key=METRIC)
    for start, end, key in (
        (START, START + timedelta(days=365), METRIC),
        (START + timedelta(days=1), START, METRIC),
        (START, START, "unknown_metric"),
    ):
        with pytest.raises(ValueError):
            NutrientCoverageQuery(start=start, end=end, metric_key=key)


def test_coverage_uses_same_nutrition_days_and_recorded_mean(db: Session, user: User, monkeypatch) -> None:
    values = [
        ("provider-a", Decimal("0.000")), ("provider-a", None),
        ("provider-b", Decimal("6.000")), ("provider-b", None),
    ] + [("provider-a", None)] * 6 + [(None, None)] * 4
    canonical = _canonical(START, values)
    reader, calls = _reader_with_canonical(db, user, monkeypatch, canonical)
    page = reader.get_nutrient_coverage(NutrientCoverageQuery(
        start=START, end=START + timedelta(days=13), metric_key=METRIC,
    ))
    record = page.evidence[0]
    assert len(calls) == 2 and calls[0] == "resolve"
    assert calls[1]["metric_key"] == METRIC
    assert record.calendar_days == 14
    assert record.nutrition_days_with_data == 10
    assert record.days_with_data == 2
    assert record.coverage_percent == Decimal("20")
    assert record.total == Decimal("6.000")
    assert record.mean_recorded == Decimal("3.000")
    assert [(item.provider_key, item.days_with_data) for item in record.contributors] == [
        ("provider-a", 1), ("provider-b", 1),
    ]
    assert "series" not in page.model_dump(mode="json")
    assert record.id == f"nutrition:nutrient:{START}:{START + timedelta(days=13)}:{METRIC}"


def test_coverage_preserves_signed_precision_explicit_zero_and_no_denominator(
    db: Session, user: User, monkeypatch,
) -> None:
    signed = _canonical(START, [
        ("provider-a", Decimal("-0.123456")), ("provider-b", Decimal("0.000001")),
    ])
    reader, _ = _reader_with_canonical(db, user, monkeypatch, signed)
    record = reader.get_nutrient_coverage(NutrientCoverageQuery(
        start=START, end=START + timedelta(days=1), metric_key=METRIC,
    )).evidence[0]
    assert record.total == Decimal("-0.123455")
    assert record.mean_recorded == Decimal("-0.0617275")
    assert record.coverage_percent == Decimal("100")

    explicit_zero = _canonical(START, [("provider-a", Decimal("0.000"))])
    reader, _ = _reader_with_canonical(db, user, monkeypatch, explicit_zero)
    zero = reader.get_nutrient_coverage(NutrientCoverageQuery(
        start=START, end=START, metric_key=METRIC,
    )).evidence[0]
    assert zero.days_with_data == 1 and zero.total == Decimal("0.000")
    assert zero.mean_recorded == Decimal("0.000") and zero.coverage_percent == Decimal("100")

    no_provider = _canonical(START, [(None, None)])
    reader, _ = _reader_with_canonical(db, user, monkeypatch, no_provider)
    empty = reader.get_nutrient_coverage(NutrientCoverageQuery(
        start=START, end=START, metric_key=METRIC,
    )).evidence[0]
    assert empty.nutrition_days_with_data == 0 and empty.days_with_data == 0
    assert empty.total is None and empty.mean_recorded is None and empty.coverage_percent is None

    recorded_days_without_nutrient = _canonical(START, [("provider-a", None)] * 3)
    reader, _ = _reader_with_canonical(db, user, monkeypatch, recorded_days_without_nutrient)
    missing = reader.get_nutrient_coverage(NutrientCoverageQuery(
        start=START, end=START + timedelta(days=2), metric_key=METRIC,
    )).evidence[0]
    assert missing.nutrition_days_with_data == 3 and missing.days_with_data == 0
    assert missing.total is None and missing.mean_recorded is None and missing.coverage_percent == 0


@pytest.mark.parametrize("corruption", [
    "label", "unit", "metric", "count", "total", "contributors", "date", "nonfinite", "provider",
])
def test_malformed_canonical_micronutrient_result_fails_closed(
    db: Session, user: User, monkeypatch, corruption: str,
) -> None:
    values = [("provider-a", Decimal("1.25"))]
    kwargs = {}
    if corruption == "label":
        kwargs["label"] = "wrong label"
    elif corruption == "unit":
        kwargs["unit"] = "ug"
    elif corruption == "metric":
        kwargs["metric_key"] = "iron_mg"
    elif corruption == "count":
        kwargs["corrupt_count"] = 2
    elif corruption == "total":
        kwargs["corrupt_total"] = Decimal("9")
    elif corruption == "contributors":
        kwargs["corrupt_contributors"] = [("provider-b", 1)]
    canonical = _canonical(START, values, **kwargs)
    if corruption == "date":
        canonical.series[0].date = START + timedelta(days=1)
    elif corruption == "nonfinite":
        canonical.series[0].value = Decimal("NaN")
    elif corruption == "provider":
        canonical.series[0].provider_key = "not-selected"
    reader, _ = _reader_with_canonical(db, user, monkeypatch, canonical)
    with pytest.raises(NutrientCoverageReadInvalid):
        reader.get_nutrient_coverage(NutrientCoverageQuery(
            start=START, end=START, metric_key=METRIC,
        ))


def test_tool_advertising_execution_and_serialization_are_nutrition_only(
    db: Session, user: User, monkeypatch,
) -> None:
    catalog = tool_catalog(("nutrition",), include_meal_names=False)
    assert "get_nutrient_coverage" in {item.name for item in catalog}
    assert "get_nutrient_coverage" not in {item.name for item in tool_catalog(("weight",))}
    page = NutrientCoveragePage.model_validate({
        "start": START, "end": START, "timezone": user.timezone,
        "evidence": [{
            "id": f"nutrition:nutrient:{START}:{START}:{METRIC}",
            "metric": METRIC, "label": "Vitamin C", "unit": "mg",
            "total": Decimal("0.000"), "days_with_data": 1,
            "nutrition_days_with_data": 1, "calendar_days": 1,
            "coverage_percent": Decimal("100"), "mean_recorded": Decimal("0.000"),
            "contributors": [{"provider_key": "provider-a", "days_with_data": 1}],
        }],
    })
    monkeypatch.setattr(NutritionExpertReader, "get_nutrient_coverage", lambda *_args, **_kwargs: page)
    result = NutritionExpertToolExecutor(db, owner=user).execute(_call({
        "start": START.isoformat(), "end": START.isoformat(), "metric_key": METRIC,
    }))
    assert isinstance(result, ToolSuccess) and result.payload == page
    assert json.loads(result.model_dump_json())["payload"]["evidence"][0]["total"] == "0.000"

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("weight",), include_meal_names=False,
    ))
    result = NutritionExpertToolExecutor(db, owner=user).execute(_call({
        "start": START.isoformat(), "end": START.isoformat(), "metric_key": METRIC,
    }))
    assert isinstance(result, ToolFailure) and result.error_code == "nutrition_disabled"


def test_tool_uses_real_canonical_reader_and_owner_isolation(db: Session, user: User) -> None:
    demo_id = seed_analysis_demo(db, password="synthetic-expert-test-password", today=START)
    owner = db.get(User, demo_id)
    assert owner is not None
    query = NutrientCoverageQuery(start=START - timedelta(days=6), end=START, metric_key=METRIC)
    direct = NutritionExpertReader(db, owner=owner).get_nutrient_coverage(query)
    call = _call({"start": query.start.isoformat(), "end": query.end.isoformat(), "metric_key": METRIC})
    actual = NutritionExpertToolExecutor(db, owner=owner).execute(call)
    assert isinstance(actual, ToolSuccess) and actual.payload == direct
    other_owner = NutritionExpertToolExecutor(db, owner=user).execute(call)
    assert isinstance(other_owner, ToolFailure) and other_owner.error_code == "provider_unavailable"
    user.is_admin = True
    db.commit()
    other_admin = NutritionExpertToolExecutor(db, owner=user).execute(call)
    assert isinstance(other_admin, ToolFailure) and other_admin.error_code == "provider_unavailable"


def test_no_provider_is_a_static_failure(db: Session, user: User, monkeypatch) -> None:
    monkeypatch.setattr("app.expert.service.resolve_nutrition_provider", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "app.expert.service.read_analysis_micronutrients",
        lambda *_args, **_kwargs: pytest.fail("reader called without a selected provider"),
    )
    with pytest.raises(NutritionProviderUnavailable):
        NutritionExpertReader(db, owner=user).get_nutrient_coverage(NutrientCoverageQuery(
            start=START, end=START, metric_key=METRIC,
        ))


@pytest.mark.parametrize("arguments", [
    '{"start":"2026-11-01","start":"2026-11-01","end":"2026-11-01","metric_key":"vitamin_c_mg"}',
    '{"start":"2026-11-01","end":"2026-11-01","metric_key":"vitamin_c_mg","user_id":"other"}',
    '{"start":"2026-11-01","end":"2026-11-01","metric_key":"vitamin_c_mg","metric":"iron_mg"}',
])
def test_duplicate_or_unknown_tool_arguments_never_read(
    db: Session, user: User, monkeypatch, arguments: str,
) -> None:
    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *_args, **_kwargs: pytest.fail("invalid arguments reached the reader"),
    )
    from app.ai.contracts import AIToolCall

    result = NutritionExpertToolExecutor(db, owner=user).execute(AIToolCall(
        call_id="coverage-invalid", name="get_nutrient_coverage", arguments_json=arguments,
    ))
    assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"


def test_native_tool_result_correlates_only_the_aggregate_evidence() -> None:
    from app.expert.subscription_tools import _success_payload

    page = NutrientCoveragePage.model_validate({
        "start": START, "end": START, "timezone": "UTC",
        "evidence": [{
            "id": f"nutrition:nutrient:{START}:{START}:{METRIC}",
            "metric": METRIC, "label": "Vitamin C", "unit": "mg",
            "total": Decimal("1.25"), "days_with_data": 1,
            "nutrition_days_with_data": 1, "calendar_days": 1,
            "coverage_percent": Decimal("100"), "mean_recorded": Decimal("1.25"),
            "contributors": [{"provider_key": "provider-a", "days_with_data": 1}],
        }],
    })
    payload, snapshot = _success_payload(
        ToolSuccess(call_id="coverage-call", payload=page), ordinal=3,
    )
    expected_id = f"nutrition:tool:3:nutrient:{START}:{START}:{METRIC}"
    assert payload["payload"]["evidence"][0]["id"] == expected_id
    assert snapshot["evidence"][0]["id"] == expected_id
    assert "series" not in snapshot
