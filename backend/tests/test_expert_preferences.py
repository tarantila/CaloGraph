from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.ai.connections import ConnectionProblem
from app.analytics.nutrition_micronutrients import AnalysisMicronutrientReadError
from app.analytics.provider_selection import NutritionProviderSelection
from app.expert.context import (
    ContextBuilder,
    ExpertContextProblem,
    _aggregate_history,
    _chunks,
    _Target,
    _validate_micronutrient_chunk,
)
from app.expert.context_contracts import (
    ExpertProfileContext,
    MicronutrientCoverage,
    ProviderCoverage,
)
from app.expert.preferences import DEFAULT_DATA_DOMAINS, ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut, ExpertPreferencesView
from app.micronutrients import MICRONUTRIENTS
from app.models import User, UserProfile
from app.nutrition.enums import (
    CoverageState,
    LineageState,
    ObservationKind,
    PresenceState,
    ResolutionState,
)
from app.nutrition.models import NutritionIngestionRun, NutritionSourceObservation
from app.services.analysis_demo import demo_source_instance_id
from app.services.apple_health_nutrition_ingestion import apple_health_source_instance_id
from app.services.user_operation_lock import InactiveUserOperation
from tests.test_ai_connections import login

PATH = "/api/v1/settings/expert"


def test_preference_contract_canonicalizes_and_rejects_invalid_scope() -> None:
    value = ExpertPreferencesPut.model_validate({
        "data_domains": ["weight", "nutrition"], "include_meal_names": True,
    })
    assert value.data_domains == ("nutrition", "weight")
    for invalid in (
        {"data_domains": [], "include_meal_names": False},
        {"data_domains": ["nutrition", "nutrition"], "include_meal_names": False},
        {"data_domains": ["unknown"], "include_meal_names": False},
        {"data_domains": ["profile"], "include_meal_names": True},
        {"data_domains": ["nutrition"], "include_meal_names": None},
        {"data_domains": ["nutrition"], "include_meal_names": False, "user_id": str(uuid4())},
    ):
        with pytest.raises(ValidationError):
            ExpertPreferencesPut.model_validate(invalid)


def test_defaults_account_isolation_and_meaningful_versioning(db: Session, user: User) -> None:
    other = User(username="expert-preferences-admin", password_hash="synthetic-only", is_admin=True)
    db.add(other)
    db.commit()
    service = ExpertPreferencesService(db, owner=user)
    initial = service.get()
    assert initial.data_domains == DEFAULT_DATA_DOMAINS
    assert initial.include_meal_names is True and initial.configuration_version == 1
    same = service.put(ExpertPreferencesPut(
        data_domains=DEFAULT_DATA_DOMAINS, include_meal_names=True,
    ))
    assert same == initial
    changed = service.put(ExpertPreferencesPut(
        data_domains=("nutrition", "targets"), include_meal_names=False,
    ))
    assert changed.configuration_version == 2
    assert service.put(ExpertPreferencesPut(
        data_domains=("nutrition", "targets"), include_meal_names=False,
    )) == changed
    other_service = ExpertPreferencesService(db, owner=other)
    assert other_service.get().configuration_version == 1
    other_changed = other_service.put(ExpertPreferencesPut(
        data_domains=("weight",), include_meal_names=False,
    ))
    assert other_changed.data_domains == ("weight",)
    assert service.get() == changed


def test_inactive_account_cannot_read_or_update_preferences(db: Session, user: User) -> None:
    user.is_active = False
    user.deactivated_at = datetime.now(UTC)
    db.commit()
    service = ExpertPreferencesService(db, owner=user)
    with pytest.raises(InactiveUserOperation):
        service.get()
    with pytest.raises(ConnectionProblem):
        service.put(ExpertPreferencesPut(data_domains=("nutrition",), include_meal_names=False))


def test_preferences_api_auth_csrf_and_owner_scope(client: TestClient, user: User) -> None:
    assert client.get(PATH).status_code == 401
    csrf = login(client)
    initial = client.get(PATH)
    assert initial.status_code == 200
    assert initial.json() == {
        "data_domains": list(DEFAULT_DATA_DOMAINS),
        "include_meal_names": True,
        "configuration_version": 1,
    }
    body = {"data_domains": ["nutrition", "weight"], "include_meal_names": True}
    assert client.put(PATH, json=body).status_code == 403
    headers = {"X-CSRF-Token": csrf}
    changed = client.put(PATH, headers=headers, json=body)
    assert changed.status_code == 200
    assert changed.json()["configuration_version"] == 2
    assert changed.json()["data_domains"] == ["nutrition", "weight"]
    assert client.put(PATH, headers=headers, json=body).json()["configuration_version"] == 2
    assert client.put(PATH, headers=headers, json={**body, "owner_id": str(user.id)}).status_code == 422


def test_full_history_chunks_do_not_truncate_and_zero_differs_from_missing() -> None:
    start = date(2023, 1, 1)
    end = start + timedelta(days=900)
    chunks = tuple(_chunks(start, end))
    assert chunks[0][0] == start and chunks[-1][1] == end
    assert all(1 <= (right - left).days + 1 <= 365 for left, right in chunks)

    rows = {
        start: ("first", {"dietary_energy_kcal": Decimal("0"), "protein_g": None}, ()),
        start + timedelta(days=1): (None, {"dietary_energy_kcal": None, "protein_g": None}, ()),
    }
    aggregate = _aggregate_history(rows, start, start + timedelta(days=1), [])
    assert len(aggregate) == 1
    calories, protein = aggregate[0].metrics[:2]
    assert (calories.count, calories.total, calories.mean) == (1, Decimal("0"), Decimal("0"))
    assert (protein.count, protein.total, protein.mean) == (0, None, None)
    with pytest.raises(ExpertContextProblem, match="history_exceeds_supported_span"):
        ContextBuilder._check_span(date(1900, 1, 1), date(2026, 1, 1))
    target = _Target(
        valid_from=start, valid_to=None, calories_kcal=Decimal("2000"),
        maintenance_kcal=None, protein_g=Decimal("100"), carbs_g=None,
        fat_g=None, fiber_g=None,
    )
    historical_comparison = _aggregate_history(
        rows, start, start + timedelta(days=1), [target],
    )[0]
    assert historical_comparison.target_days == 2
    assert historical_comparison.target_calories_kcal == Decimal("4000")
    assert historical_comparison.calories_vs_target_kcal == Decimal("-2000")


def test_context_builder_skips_disabled_categories(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.expert.context import ContextBuilder

    builder = ContextBuilder(db, user)
    monkeypatch.setattr(builder, "_nutrition_history", lambda *a, **k: pytest.fail("nutrition switch off"))
    monkeypatch.setattr(builder, "_target_history", lambda *a, **k: pytest.fail("target switch off"))
    monkeypatch.setattr(builder, "_weight_history", lambda *a, **k: pytest.fail("weight switch off"))
    monkeypatch.setattr(builder, "_activity_history", lambda *a, **k: pytest.fail("activity switch off"))
    seen: list[tuple[bool, bool]] = []

    def read_enabled_profile_fields(*, include_profile: bool, include_health_context: bool):
        seen.append((include_profile, include_health_context))
        return {"health_notes": "synthetic note", "intolerances": "synthetic intolerance"}

    monkeypatch.setattr(builder, "_profile", read_enabled_profile_fields)
    preferences = ExpertPreferencesView(
        data_domains=("health_context",), include_meal_names=False, configuration_version=1,
    )
    result = builder.build(preferences)
    assert result.nutrition_status == "disabled"
    assert result.targets_status == "disabled"
    assert result.weight_status == "disabled"
    assert result.activity_status == "disabled"
    assert result.profile is None
    assert result.health_context is not None
    assert result.health_context.notes == "synthetic note"
    assert seen == [(False, True)]


def test_context_exposes_nutrition_goal_only_with_profile_permission(db: Session, user: User) -> None:
    db.add(UserProfile(user_id=user.id, nutrition_goal="maintain_weight", health_notes="Synthetic note"))
    db.commit()
    builder = ContextBuilder(db, user)

    profile_context = builder.build(ExpertPreferencesView(
        data_domains=("profile",), include_meal_names=False, configuration_version=1,
    ))
    assert profile_context.profile is not None
    assert profile_context.profile.nutrition_goal == "maintain_weight"
    assert profile_context.profile.evidence_id == "profile:current"
    assert "maintain_weight" in profile_context.model_dump_json()

    health_only_context = builder.build(ExpertPreferencesView(
        data_domains=("health_context",), include_meal_names=False, configuration_version=1,
    ))
    assert health_only_context.profile is None
    assert health_only_context.health_context is not None
    assert "maintain_weight" not in health_only_context.model_dump_json()


def test_legacy_profile_context_without_goal_remains_loadable() -> None:
    context = ExpertProfileContext.model_validate({
        "evidence_id": "profile:current", "gender": None, "age_years": None,
        "height_cm": None, "diet_type": None,
    })
    assert context.nutrition_goal is None


def test_targets_enabled_does_not_read_activity_or_expose_activity_budget(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.expert.context import ContextBuilder

    builder = ContextBuilder(db, user)
    monkeypatch.setattr(builder, "_nutrition_history", lambda *a, **k: pytest.fail("nutrition switch off"))
    monkeypatch.setattr(builder, "_weight_history", lambda *a, **k: pytest.fail("weight switch off"))
    monkeypatch.setattr(builder, "_activity_history", lambda *a, **k: pytest.fail("activity switch off"))
    monkeypatch.setattr(builder, "_profile", lambda **k: pytest.fail("profile switches off"))
    result = builder.build(ExpertPreferencesView(
        data_domains=("targets",), include_meal_names=False, configuration_version=1,
    ))
    assert result.targets_status == "available"
    assert result.activity_status == "disabled"
    assert result.activity_daily == () and result.activity_aggregates == ()
    assert result.target_periods[0].calories_kcal == Decimal("2000.000")
    assert result.target_comparison_basis == "base_target_without_activity_credit"
    assert any("not effective budget" in item for item in result.limitations)


def test_context_reads_full_selected_fallback_history_in_bounded_chunks(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, freeze_user_local_day,
) -> None:
    import app.expert.context as context_module

    today = freeze_user_local_day(context_module)
    earliest = today - timedelta(days=800)
    apple_source = apple_health_source_instance_id(user.id)
    fallback_source = demo_source_instance_id(user.id)
    selected = NutritionProviderSelection(
        "apple_health", apple_source,
        (("apple_health", apple_source), ("analysis_demo", fallback_source)),
    )
    for provider, source, local_day in (
        ("analysis_demo", fallback_source, earliest),
        ("apple_health", apple_source, today - timedelta(days=2)),
        ("yazio", uuid4(), date(2010, 1, 1)),  # not in the selected source chain
    ):
        run = NutritionIngestionRun(
            user_id=user.id, provider_key=provider, source_instance_id=source,
            status="completed", coverage_state=CoverageState.COMPLETE.value,
        )
        db.add(run)
        db.flush()
        db.add(NutritionSourceObservation(
            user_id=user.id, ingestion_run_id=run.id, provider_key=provider,
            source_instance_id=source, observation_kind=ObservationKind.DAILY_SUMMARY.value,
            source_namespace="synthetic", source_revision=1, observation_fingerprint=uuid4().hex * 2,
            local_date=local_day, presence_state=PresenceState.SUPPLIED.value,
            coverage_state=CoverageState.COMPLETE.value,
            resolution_state=ResolutionState.RESOLVED.value,
            lineage_state=LineageState.CONFIRMED.value,
        ))
    db.commit()
    monkeypatch.setattr(context_module, "resolve_nutrition_provider", lambda *a, **k: selected)
    nutrition_calls: list[tuple[date, date, bool]] = []

    def fake_nutrition(_db, *, start: date, end: date, include_meals: bool, **kwargs):
        nutrition_calls.append((start, end, include_meals))
        values = {
            "dietary_energy_kcal": Decimal("0") if start <= earliest <= end else None,
            "protein_g": Decimal("0") if start <= earliest <= end else None,
            "carbohydrates_g": None, "fat_g": None, "fiber_g": None,
            "sugar_g": None, "saturated_fat_g": None,
        }
        return SimpleNamespace(days=[
            SimpleNamespace(
                date=start + timedelta(days=offset),
                provider_key=(
                    "analysis_demo" if start + timedelta(days=offset) == earliest
                    else "apple_health" if start + timedelta(days=offset) == today - timedelta(days=2)
                    else None
                ),
                meals=[],
                **(
                    values if start + timedelta(days=offset) == earliest
                    else {**values, "dietary_energy_kcal": Decimal("100")}
                    if start + timedelta(days=offset) == today - timedelta(days=2)
                    else {key: None for key in values}
                ),
            )
            for offset in range((end - start).days + 1)
        ])

    monkeypatch.setattr(context_module, "read_analysis_nutrition", fake_nutrition)
    micronutrient_calls: list[tuple[date, date]] = []

    def fake_micronutrients(_db, *, start: date, end: date, **kwargs):
        micronutrient_calls.append((start, end))
        present = []
        if start <= earliest <= end:
            present.append((Decimal("0"), "analysis_demo"))
        if start <= today - timedelta(days=2) <= end:
            present.append((Decimal("10"), "apple_health"))
        metrics = []
        for item in MICRONUTRIENTS:
            values = present if item.metric_type == "vitamin_a_ug" else []
            contributors = [
                SimpleNamespace(provider_key=provider_key, days_with_data=1)
                for _, provider_key in values
            ]
            metrics.append(SimpleNamespace(
                metric_key=item.metric_type, unit=item.unit,
                total=sum((value for value, _ in values), Decimal()) if values else None,
                days_with_data=len(values), contributors=contributors,
            ))
        return SimpleNamespace(metrics=metrics)

    monkeypatch.setattr(context_module, "read_analysis_micronutrients", fake_micronutrients)
    result = ContextBuilder(
        db, user, include_check_in_windows=True,
        previous_check_in_coverage_end=today - timedelta(days=8),
    ).build(ExpertPreferencesView(
        data_domains=("nutrition",), include_meal_names=False, configuration_version=1,
    ))
    history_calls = [(start, end) for start, end, meals in nutrition_calls if not meals]
    assert result.coverage_start == earliest
    assert result.coverage_end == today
    assert result.coverage_complete is True
    assert len(history_calls) == 3
    assert all((end - start).days + 1 <= 365 for start, end in history_calls)
    assert micronutrient_calls == history_calls
    assert len(result.nutrition_check_in_windows) == 6
    since_previous = next(
        item for item in result.nutrition_check_in_windows if item.window_id == "since_previous"
    )
    assert since_previous.requested_calendar_days == 8
    assert result.provider_coverage == (
        ProviderCoverage(provider_key="analysis_demo", days_with_data=1),
        ProviderCoverage(provider_key="apple_health", days_with_data=1),
    )
    old_period = next(item for item in result.aggregates if item.start <= earliest <= item.end)
    assert old_period.metrics[0].total == Decimal("0")
    assert old_period.metrics[0].count == 1
    assert old_period.metrics[1].total == Decimal("0")
    vitamin_a = next(item for item in result.micronutrients if item.metric == "vitamin_a_ug")
    assert vitamin_a.calendar_days == 801
    assert vitamin_a.nutrition_days_with_data == 2
    assert vitamin_a.total == Decimal("10") and vitamin_a.mean_recorded == Decimal("5")
    assert vitamin_a.coverage_percent == Decimal("100")
    assert [(item.provider_key, item.days_with_data) for item in vitamin_a.contributors or ()] == [
        ("analysis_demo", 1), ("apple_health", 1),
    ]


@pytest.mark.parametrize("valid_days", [10, 0])
@pytest.mark.parametrize("nutrient_total", [Decimal("10"), Decimal("-10")])
def test_micronutrient_presence_uses_canonical_nutrition_day_denominator(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, valid_days: int, nutrient_total: Decimal,
) -> None:
    import app.expert.context as context_module

    start = date(2026, 11, 20)
    today = start + timedelta(days=13)
    earlier = start - timedelta(days=100)
    apple_source = apple_health_source_instance_id(user.id)
    fallback_source = demo_source_instance_id(user.id)
    selection = NutritionProviderSelection(
        "apple_health", apple_source,
        (("apple_health", apple_source), ("analysis_demo", fallback_source)),
    )

    # Selected-source bounds establish the nutrient history. A still earlier
    # target (and mocked weight period) must not change its start boundary.
    for local_day in (start, today):
        run = NutritionIngestionRun(
            user_id=user.id, provider_key="apple_health", source_instance_id=apple_source,
            status="completed", coverage_state=CoverageState.COMPLETE.value,
        )
        db.add(run)
        db.flush()
        db.add(NutritionSourceObservation(
            user_id=user.id, ingestion_run_id=run.id, provider_key="apple_health",
            source_instance_id=apple_source, observation_kind=ObservationKind.DAILY_SUMMARY.value,
            source_namespace="synthetic", source_revision=1,
            observation_fingerprint=uuid4().hex * 2, local_date=local_day,
            presence_state=PresenceState.SUPPLIED.value,
            coverage_state=CoverageState.COMPLETE.value,
            resolution_state=ResolutionState.RESOLVED.value,
            lineage_state=LineageState.CONFIRMED.value,
        ))
    db.commit()
    class FixedDateTime:
        @staticmethod
        def now(tz=None):
            value = datetime(2026, 12, 3, 12, tzinfo=UTC)
            return value.astimezone(tz) if tz else value

    monkeypatch.setattr(context_module, "datetime", FixedDateTime)
    monkeypatch.setattr(context_module, "resolve_nutrition_provider", lambda *a, **k: selection)

    def fake_nutrition(_db, *, start: date, end: date, include_meals: bool, **kwargs):
        assert not include_meals
        return SimpleNamespace(days=[
            SimpleNamespace(
                date=start + timedelta(days=offset),
                provider_key="apple_health" if offset < valid_days else None,
                meals=[],
                **{
                    metric: Decimal("1000")
                    if metric == "dietary_energy_kcal" and offset < valid_days else None
                    for metric in (
                        "dietary_energy_kcal", "protein_g", "carbohydrates_g", "fat_g",
                        "fiber_g", "sugar_g", "saturated_fat_g",
                    )
                },
            )
            for offset in range((end - start).days + 1)
        ])

    monkeypatch.setattr(context_module, "read_analysis_nutrition", fake_nutrition)

    micronutrient_calls: list[tuple[date, date]] = []

    def fake_micronutrients(_db, *, start: date, end: date, **kwargs):
        micronutrient_calls.append((start, end))
        metrics = []
        for item in MICRONUTRIENTS:
            if valid_days and item.metric_type == "iron_mg":
                total, count = nutrient_total, 2
            elif valid_days and item.metric_type == "thiamin_mg":
                total, count = Decimal("0"), 1
            else:
                total, count = None, 0
            metrics.append(SimpleNamespace(
                metric_key=item.metric_type, unit=item.unit, total=total,
                days_with_data=count,
                contributors=(
                    [SimpleNamespace(provider_key="apple_health", days_with_data=count)]
                    if count else []
                ),
            ))
        return SimpleNamespace(metrics=metrics)

    monkeypatch.setattr(context_module, "read_analysis_micronutrients", fake_micronutrients)
    builder = ContextBuilder(db, user)
    monkeypatch.setattr(builder, "_weight_history", lambda _today: (
        earlier, ((earlier, Decimal("70")),), {earlier: "weight-synthetic"},
    ))
    result = builder.build(ExpertPreferencesView(
        data_domains=("nutrition", "targets", "weight"),
        include_meal_names=False, configuration_version=1,
    ))

    iron = next(item for item in result.micronutrients if item.metric == "iron_mg")
    thiamin = next(item for item in result.micronutrients if item.metric == "thiamin_mg")
    missing = next(item for item in result.micronutrients if item.metric == "vitamin_b12_ug")
    assert result.coverage_start is not None and result.coverage_start < start
    assert iron.nutrition_start == start and iron.nutrition_end == today
    assert micronutrient_calls == [(start, today)]
    assert iron.calendar_days == 14
    assert iron.nutrition_days_with_data == valid_days
    if valid_days:
        assert (iron.total, iron.days_with_data) == (nutrient_total, 2)
        assert iron.mean_recorded == nutrient_total / 2
        assert iron.coverage_percent == Decimal("20")
        assert [(item.provider_key, item.days_with_data) for item in iron.contributors or ()] == [
            ("apple_health", 2),
        ]
        assert (thiamin.total, thiamin.mean_recorded, thiamin.coverage_percent) == (
            Decimal("0"), Decimal("0"), Decimal("10"),
        )
    else:
        assert iron.total is None and iron.mean_recorded is None
        assert iron.coverage_percent is None and iron.contributors == ()
    assert missing.total is None and missing.days_with_data == 0


def test_legacy_micronutrient_records_keep_new_coverage_fields_unknown() -> None:
    record = MicronutrientCoverage.model_validate({
        "evidence_id": "nutrition:micronutrient:iron_mg:all-available",
        "metric": "iron_mg", "unit": "mg", "total": "5", "days_with_data": 1,
    })
    assert record.total == Decimal("5") and record.days_with_data == 1
    assert record.nutrition_start is None and record.nutrition_end is None
    assert record.calendar_days is None and record.nutrition_days_with_data is None
    assert record.coverage_percent is None and record.mean_recorded is None
    assert record.contributors is None


def test_micronutrient_chunk_rejects_catalog_and_provider_count_mismatches() -> None:
    expected_units = {item.metric_type: item.unit for item in MICRONUTRIENTS}
    base = [SimpleNamespace(
        metric_key=item.metric_type, unit=item.unit, total=None, days_with_data=0, contributors=[],
    ) for item in MICRONUTRIENTS]
    canonical_providers = {"winner-a": 2, "winner-b": 1}
    selected_providers = set(canonical_providers)

    assert len(_validate_micronutrient_chunk(
        base, expected_units=expected_units, canonical_provider_counts=canonical_providers,
        selected_provider_keys=selected_providers,
    )) == len(MICRONUTRIENTS)

    invalid_catalogs = (
        base[:-1],
        [*base, base[0]],
        [*base[:-1], SimpleNamespace(
            metric_key="unknown_metric", unit="mg", total=None, days_with_data=0, contributors=[],
        )],
    )
    for metrics in invalid_catalogs:
        with pytest.raises(AnalysisMicronutrientReadError):
            _validate_micronutrient_chunk(
                metrics, expected_units=expected_units,
                canonical_provider_counts=canonical_providers,
                selected_provider_keys=selected_providers,
            )

    invalid_aggregate = list(base)
    invalid_aggregate[0] = SimpleNamespace(
        metric_key=base[0].metric_key, unit=base[0].unit, total=Decimal("10"),
        days_with_data=2,
        contributors=[SimpleNamespace(provider_key="winner-b", days_with_data=2)],
    )
    with pytest.raises(AnalysisMicronutrientReadError):
        _validate_micronutrient_chunk(
            invalid_aggregate, expected_units=expected_units,
            canonical_provider_counts=canonical_providers,
            selected_provider_keys=selected_providers,
        )
