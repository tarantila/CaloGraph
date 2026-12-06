import json
import warnings
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

import app.expert.tools as expert_tools
from app.analytics.nutrition_analysis import AnalysisNutritionReadError
from app.analytics.provider_selection import NutritionProviderNotReady, NutritionProviderUnavailable
from app.analytics.scalar_selection import ScalarProviderNotReady, ScalarProviderUnavailable
from app.analytics.weight_history import WeightHistory, read_weight_history
from app.expert.contracts import (
    ActivityHistoryPage,
    ActivityHistoryQuery,
    NutritionDaysPage,
    NutritionDaysQuery,
    WeightHistoryPage,
    WeightHistoryQuery,
)
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import (
    ActivityHistoryReadInvalid,
    NutritionExpertReader,
    WeightHistoryProviderUnavailable,
    WeightHistoryReadInvalid,
)
from app.expert.tools import (
    MAX_TOOL_RESPONSE_BYTES,
    NutritionExpertToolExecutor,
    ToolFailure,
    ToolSuccess,
    tool_catalog,
)
from app.models import User
from app.schemas import VerificationActivityProviderRecord
from app.services.analysis_demo import seed_analysis_demo
from app.services.user_operation_lock import exclusive_user_lifecycle_operation

TODAY = date(2026, 11, 12)


@pytest.fixture
def demo(db: Session, user: User) -> User:
    del user
    owner_id = seed_analysis_demo(db, password="synthetic-expert-test-password", today=TODAY)
    owner = db.get(User, owner_id)
    assert owner is not None
    return owner


def call(arguments: str, *, call_id: str = "call-1", name: str = "get_nutrition_days"):
    from app.ai.contracts import AIToolCall

    return AIToolCall(call_id=call_id, name=name, arguments_json=arguments)


def weight_call(arguments: str, *, call_id: str = "call-weight"):
    return call(arguments, call_id=call_id, name="get_weight_history")


def activity_call(arguments: str, *, call_id: str = "call-activity"):
    return call(arguments, call_id=call_id, name="get_activity_history")


def arguments(**overrides: object) -> str:
    values: dict[str, object] = {
        "start": (TODAY - timedelta(days=1)).isoformat(),
        "end": TODAY.isoformat(),
    }
    values.update(overrides)
    return json.dumps(values, separators=(",", ":"))


def test_catalog_is_derived_from_the_canonical_query_schema() -> None:
    catalog = tool_catalog()
    assert len(catalog) == 4
    assert catalog[0].name == "get_nutrition_days"
    assert catalog[0].parameters == NutritionDaysQuery.model_json_schema()
    assert catalog[1].name == "get_period_summary"
    assert catalog[2].name == "compare_periods"
    assert catalog[3].name == "get_nutrient_coverage"


def test_catalog_advertises_only_enabled_domains() -> None:
    assert tool_catalog(("weight",))[0].name == "get_weight_history"
    assert tool_catalog(("nutrition", "weight")) == (
        tool_catalog()[0], tool_catalog()[1], tool_catalog()[2], tool_catalog()[3],
        tool_catalog(("weight",))[0],
    )
    assert tool_catalog(("activity",))[0].name == "get_activity_history"
    assert tool_catalog(("activity", "weight"))[0].name == "get_weight_history"
    assert {item.name for item in tool_catalog(("activity", "weight"))} == {
        "get_activity_history", "get_weight_history",
    }


def test_executor_returns_the_canonical_reader_page(db: Session, demo: User) -> None:
    query = NutritionDaysQuery(start=TODAY - timedelta(days=91), end=TODAY - timedelta(days=90))
    expected = NutritionExpertReader(db, owner=demo).get_nutrition_days(query)
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments(
        start=query.start.isoformat(), end=query.end.isoformat(),
    )))
    assert isinstance(result, ToolSuccess)
    assert result.payload == expected
    assert result.payload.timezone == demo.timezone
    assert result.payload.days[0].provider_key is None
    assert result.payload.days[0].values.protein_g is None


def test_executor_rechecks_owner_activity_and_timezone(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    stale_owner = User(id=demo.id, username="stale-owner", timezone="UTC", is_active=True)
    executor = NutritionExpertToolExecutor(db, owner=stale_owner)
    page = NutritionExpertReader(db, owner=demo).get_nutrition_days(
        NutritionDaysQuery(start=TODAY - timedelta(days=91), end=TODAY - timedelta(days=90)),
    )
    observed_timezones: list[str] = []

    def read_with_fresh_owner(reader: NutritionExpertReader, query: NutritionDaysQuery):
        observed_timezones.append(reader._owner.timezone)
        return page

    monkeypatch.setattr(NutritionExpertReader, "get_nutrition_days", read_with_fresh_owner)
    demo.timezone = "Pacific/Auckland"
    db.commit()
    result = executor.execute(call(arguments(
        start=(TODAY - timedelta(days=91)).isoformat(),
        end=(TODAY - timedelta(days=90)).isoformat(),
    )))
    assert isinstance(result, ToolSuccess)
    assert observed_timezones == ["Pacific/Auckland"]

    demo.is_active = False
    demo.deactivated_at = datetime(2026, 11, 12, tzinfo=UTC)
    db.commit()
    result = executor.execute(call(arguments(
        start=(TODAY - timedelta(days=91)).isoformat(),
        end=(TODAY - timedelta(days=90)).isoformat(),
    )))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "account_inactive"
    assert observed_timezones == ["Pacific/Auckland"]
    assert stale_owner.is_active is True and stale_owner.timezone == "UTC"


def test_populated_pages_preserve_canonical_values_evidence_and_cursor(db: Session, demo: User) -> None:
    query = NutritionDaysQuery(start=TODAY - timedelta(days=35), end=TODAY)
    executor = NutritionExpertToolExecutor(db, owner=demo)
    reader = NutritionExpertReader(db, owner=demo)
    first = executor.execute(call(query.model_dump_json()))
    assert isinstance(first, ToolSuccess)
    assert first.payload == reader.get_nutrition_days(query)
    assert len(first.payload.days) == 31
    assert first.payload.evidence
    assert any(day.provider_key is not None for day in first.payload.days)
    assert first.payload.next_after is not None
    encoded = json.loads(first.model_dump_json())
    assert all(isinstance(item["value"], str) for item in encoded["payload"]["evidence"])

    following = query.model_copy(update={"after": first.payload.next_after})
    second = executor.execute(call(following.model_dump_json()))
    assert isinstance(second, ToolSuccess)
    assert second.payload == reader.get_nutrition_days(following)
    assert second.payload.next_after is None
    assert set(day.date for day in first.payload.days).isdisjoint(day.date for day in second.payload.days)


def test_weight_tool_matches_canonical_reader_and_pages_sparse_days(db: Session, demo: User) -> None:
    query = WeightHistoryQuery(start=TODAY - timedelta(days=35), end=TODAY, page_size=20)
    expected = read_weight_history(db, user_id=demo.id, start=query.start, end=query.end)
    executor = NutritionExpertToolExecutor(db, owner=demo)
    first = executor.execute(weight_call(query.model_dump_json()))
    assert isinstance(first, ToolSuccess) and isinstance(first.payload, WeightHistoryPage)
    assert first.payload.selected_provider == expected.selected_provider
    assert len(first.payload.days) == 20
    expected_map = dict(expected.points)
    expected_providers = dict(expected.providers)
    for day in first.payload.days:
        assert day.value_kg == expected_map.get(day.date)
        assert day.provider_key == expected_providers.get(day.date)
    assert all(
        item.value_kg is None and item.provider_key is None
        for item in first.payload.days if item.date not in expected_map
    )
    assert first.payload.next_after is not None
    assert all(item.unit == "kg" and item.metric == "weight_kg" for item in first.payload.evidence)
    following = query.model_copy(update={"after": first.payload.next_after})
    second = executor.execute(weight_call(following.model_dump_json()))
    assert isinstance(second, ToolSuccess) and isinstance(second.payload, WeightHistoryPage)
    assert second.payload.next_after is None
    assert first.payload.days[-1].date < second.payload.days[0].date


def test_activity_reader_pins_selection_pages_calendar_days_and_preserves_zero(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selection = SimpleNamespace(provider_key="apple_health", source_type="health_auto_export_v2")
    monkeypatch.setattr("app.expert.service.resolve_scalar_provider", lambda *_args, **_kwargs: selection)
    monkeypatch.setattr(
        "app.expert.service.activity_candidate_filters",
        lambda *_args, **_kwargs: ([], None),
    )
    read_calls = []

    def canonical_read(_db, *, user_id, start, end, view, canonical_source_identifier):
        read_calls.append((user_id, start, end, view, canonical_source_identifier))
        rows = []
        for offset in range((end - start).days + 1):
            day = start + timedelta(days=offset)
            record = (
                VerificationActivityProviderRecord(
                    provider_key="apple_health", status="available",
                    active_energy_kcal=Decimal("0.000"), record_count=1,
                    source_types=["health_auto_export_v2"],
                )
                if day == start else VerificationActivityProviderRecord(
                    provider_key="apple_health", status="no_data",
                    active_energy_kcal=None, record_count=0, source_types=[],
                )
            )
            rows.append(SimpleNamespace(date=day, canonical=record, providers=[]))
        return SimpleNamespace(start_date=start, end_date=end, view=view, days=rows)

    monkeypatch.setattr("app.expert.service.read_activity_verification", canonical_read)
    query = ActivityHistoryQuery(start=TODAY, end=TODAY + timedelta(days=34), page_size=20)
    first = NutritionExpertReader(db, owner=user).get_activity_history(query)
    assert isinstance(first, ActivityHistoryPage)
    assert len(first.days) == 20 and first.days[0].active_energy_kcal == Decimal("0.000")
    assert first.days[0].provider_key == "apple_health"
    assert all(day.active_energy_kcal is None and day.provider_key is None for day in first.days[1:])
    assert len(first.evidence) == 1 and first.evidence[0].value == Decimal("0.000")
    assert json.loads(first.model_dump_json())["evidence"][0]["value"] == "0.000"
    assert first.next_after == TODAY + timedelta(days=19)
    second = NutritionExpertReader(db, owner=user).get_activity_history(
        query.model_copy(update={"after": first.next_after}),
    )
    assert len(second.days) == 15 and second.next_after is None
    assert read_calls == [
        (user.id, TODAY, TODAY + timedelta(days=19), "canonical", None),
        (user.id, TODAY + timedelta(days=20), TODAY + timedelta(days=34), "canonical", None),
    ]


def test_activity_reader_date_max_and_provider_selection_are_safe(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selection = SimpleNamespace(provider_key="yazio", source_type="yazio_export_v1")
    monkeypatch.setattr("app.expert.service.resolve_scalar_provider", lambda *_args, **_kwargs: selection)
    bound = []
    monkeypatch.setattr(
        "app.expert.service.activity_candidate_filters",
        lambda *_args, **_kwargs: ([], "current-yazio-instance"),
    )

    def read(_db, *, start, end, canonical_source_identifier, **kwargs):
        bound.append(canonical_source_identifier)
        record = VerificationActivityProviderRecord(
            provider_key="yazio", status="no_data", active_energy_kcal=None,
            record_count=0, source_types=[],
        )
        return SimpleNamespace(start_date=start, end_date=end, view="canonical", days=[
            SimpleNamespace(date=date.max, canonical=record, providers=[]),
        ])

    monkeypatch.setattr("app.expert.service.read_activity_verification", read)
    page = NutritionExpertReader(db, owner=user).get_activity_history(
        ActivityHistoryQuery(start=date.max, end=date.max, page_size=1),
    )
    assert page.selected_provider == "yazio"
    assert page.days[0].active_energy_kcal is None and page.days[0].provider_key is None
    assert page.evidence == () and page.next_after is None
    assert bound == ["current-yazio-instance"]


@pytest.mark.parametrize("malformation", ["status", "value", "count", "source", "providers", "date"])
def test_activity_reader_fails_closed_on_malformed_canonical_fields(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, malformation: str,
) -> None:
    selection = SimpleNamespace(provider_key="apple_health", source_type="apple_health_xml")
    monkeypatch.setattr("app.expert.service.resolve_scalar_provider", lambda *_args, **_kwargs: selection)
    monkeypatch.setattr(
        "app.expert.service.activity_candidate_filters", lambda *_args, **_kwargs: ([], None),
    )
    record = VerificationActivityProviderRecord(
        provider_key="apple_health", status="available", active_energy_kcal=Decimal("12.5"),
        record_count=1, source_types=["apple_health_xml"],
    )
    if malformation == "status":
        record = record.model_copy(update={"status": "unexpected"})
    elif malformation == "value":
        record = record.model_copy(update={"active_energy_kcal": Decimal("NaN")})
    elif malformation == "count":
        record = record.model_copy(update={"record_count": True})
    elif malformation == "source":
        record = record.model_copy(update={"source_types": ["health_auto_export_v2"]})
    row_date = TODAY + timedelta(days=1) if malformation == "date" else TODAY
    providers = [SimpleNamespace(provider_key="google_health")] if malformation == "providers" else []
    monkeypatch.setattr(
        "app.expert.service.read_activity_verification",
        lambda *_args, **_kwargs: SimpleNamespace(
            start_date=TODAY, end_date=TODAY, view="canonical",
            days=[SimpleNamespace(date=row_date, canonical=record, providers=providers)],
        ),
    )
    with pytest.raises(ActivityHistoryReadInvalid):
        NutritionExpertReader(db, owner=user).get_activity_history(
            ActivityHistoryQuery(start=TODAY, end=TODAY),
        )


@pytest.mark.parametrize("arguments_json", [
    '{"start":"2026-11-12","end":"2026-11-11"}',
    '{"start":"2025-11-12","end":"2026-11-12"}',
    '{"start":"2026-11-11","end":"2026-11-12","page_size":32}',
    '{"start":"2026-11-11","end":"2026-11-12","after":"2026-11-12"}',
    '{"start":"2026-11-11","start":"2026-11-12","end":"2026-11-12"}',
])
def test_activity_query_rejects_bad_bounds_and_duplicate_keys(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, arguments_json: str,
) -> None:
    monkeypatch.setattr(
        expert_tools.NutritionExpertReader, "get_activity_history",
        lambda *_args, **_kwargs: pytest.fail("invalid activity query reached canonical reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=user).execute(activity_call(arguments_json))
    assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"


def test_activity_tool_rechecks_domain_before_read(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    monkeypatch.setattr(
        expert_tools.NutritionExpertReader, "get_activity_history",
        lambda *_args, **_kwargs: pytest.fail("activity-disabled read reached reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=user).execute(activity_call(arguments()))
    assert isinstance(result, ToolFailure) and result.error_code == "activity_disabled"


def test_weight_reader_date_max_and_provider_without_points_are_preserved(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.expert.service.read_weight_history",
        lambda *_args, **_kwargs: WeightHistory("apple_health", ()),
    )
    page = NutritionExpertReader(db, owner=user).get_weight_history(
        WeightHistoryQuery(start=date.max, end=date.max, page_size=1),
    )
    assert page.start == page.end == date.max and page.next_after is None
    assert page.selected_provider == "apple_health"
    assert page.days[0].value_kg is None and page.days[0].provider_key is None
    assert page.evidence == ()


def test_weight_zero_and_precision_remain_present_canonical_evidence(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.expert.service.read_weight_history",
        lambda *_args, **_kwargs: WeightHistory(
            "apple_health", ((TODAY, Decimal("0.000")),), ((TODAY, "apple_health"),),
        ),
    )
    page = NutritionExpertReader(db, owner=user).get_weight_history(
        WeightHistoryQuery(start=TODAY, end=TODAY),
    )
    assert page.days[0].value_kg == Decimal("0.000")
    assert page.days[0].provider_key == "apple_health"
    assert page.evidence[0].value == Decimal("0.000")
    assert json.loads(page.model_dump_json())["evidence"][0]["value"] == "0.000"


def test_weight_without_selected_provider_is_a_static_unavailable_error(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.expert.service.read_weight_history",
        lambda *_args, **_kwargs: WeightHistory(None, ()),
    )
    with pytest.raises(WeightHistoryProviderUnavailable):
        NutritionExpertReader(db, owner=user).get_weight_history(
            WeightHistoryQuery(start=TODAY, end=TODAY),
        )


def test_weight_tool_rechecks_weight_preference_and_never_accepts_account_injection(
    db: Session, demo: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ExpertPreferencesService(db, owner=demo).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    monkeypatch.setattr(
        expert_tools.NutritionExpertReader, "get_weight_history",
        lambda *_args, **_kwargs: pytest.fail("weight-disabled read reached reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=demo).execute(weight_call(
        json.dumps({"start": TODAY.isoformat(), "end": TODAY.isoformat()}),
    ))
    assert isinstance(result, ToolFailure) and result.error_code == "weight_disabled"
    malformed = NutritionExpertToolExecutor(db, owner=demo).execute(weight_call(
        json.dumps({"start": TODAY.isoformat(), "end": TODAY.isoformat(), "user_id": str(demo.id)}),
    ))
    assert isinstance(malformed, ToolFailure) and malformed.error_code == "invalid_arguments"


@pytest.mark.parametrize("arguments_json", [
    '{"start":"2026-11-12","end":"2026-11-11"}',
    '{"start":"2025-11-12","end":"2026-11-12"}',
    '{"start":"2026-11-11","end":"2026-11-12","page_size":32}',
    '{"start":"2026-11-11","end":"2026-11-12","after":"2026-11-12"}',
    '{"start":"2026-11-11","start":"2026-11-12","end":"2026-11-12"}',
])
def test_weight_query_bounds_and_duplicate_json_keys_are_rejected(
    db: Session, demo: User, monkeypatch: pytest.MonkeyPatch, arguments_json: str,
) -> None:
    monkeypatch.setattr(
        expert_tools.NutritionExpertReader, "get_weight_history",
        lambda *_args, **_kwargs: pytest.fail("invalid weight query reached canonical reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=demo).execute(weight_call(arguments_json))
    assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"


@pytest.mark.parametrize("administrator", [False, True])
def test_weight_tool_is_owner_bound_even_for_administrators(
    db: Session, demo: User, user: User, administrator: bool,
) -> None:
    user.is_admin = administrator
    db.commit()
    own = NutritionExpertToolExecutor(db, owner=demo).execute(weight_call(arguments(
        start=(TODAY - timedelta(days=35)).isoformat(), end=TODAY.isoformat(),
    )))
    other = NutritionExpertToolExecutor(db, owner=user).execute(weight_call(arguments(
        start=(TODAY - timedelta(days=35)).isoformat(), end=TODAY.isoformat(),
    )))
    assert isinstance(own, ToolSuccess)
    assert isinstance(other, ToolFailure) and other.error_code == "provider_unavailable"


@pytest.mark.parametrize("malformation", ["nonfinite", "date", "provider", "missing_provenance"])
def test_weight_reader_fails_closed_on_malformed_canonical_rows(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, malformation: str,
) -> None:
    point_day = TODAY + timedelta(days=1) if malformation == "date" else TODAY
    points = ((point_day, Decimal("NaN") if malformation == "nonfinite" else Decimal("70.125")),)
    providers = () if malformation == "missing_provenance" else ((TODAY, "unknown" if malformation == "provider" else "apple_health"),)
    monkeypatch.setattr(
        "app.expert.service.read_weight_history",
        lambda *_args, **_kwargs: WeightHistory("apple_health", points, providers),
    )
    with pytest.raises(WeightHistoryReadInvalid):
        NutritionExpertReader(db, owner=user).get_weight_history(
            WeightHistoryQuery(start=TODAY, end=TODAY),
        )


@pytest.mark.parametrize("administrator", [False, True])
def test_another_owner_or_administrator_cannot_read_the_demo_history(
    db: Session, user: User, demo: User, administrator: bool,
) -> None:
    user.is_admin = administrator
    db.commit()
    own = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments()))
    assert isinstance(own, ToolSuccess) and own.payload.evidence
    other = NutritionExpertToolExecutor(db, owner=user).execute(call(arguments()))
    assert isinstance(other, ToolFailure)
    assert other.error_code == "provider_unavailable"


def test_result_serialization_preserves_zero_null_precision_and_provenance(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A typed reader stub isolates the wrapper's serialization from resolution,
    # which is separately covered by the real-reader parity and canonical tests.
    page = NutritionDaysPage.model_validate({
        "start": TODAY, "end": TODAY, "timezone": user.timezone, "next_after": None,
        "days": [{"date": TODAY, "provider_key": "synthetic-provider", "values": {
            "dietary_energy_kcal": Decimal("612.345679"), "protein_g": Decimal("0.000"),
            "carbohydrates_g": None, "fat_g": None, "fiber_g": None, "sugar_g": None,
            "saturated_fat_g": None,
        }}],
        "evidence": [{
            "id": f"nutrition:{TODAY.isoformat()}:{metric}", "date": TODAY,
            "provider_key": "synthetic-provider", "metric": metric, "value": value, "unit": unit,
        } for metric, value, unit in (
            ("dietary_energy_kcal", Decimal("612.345679"), "kcal"),
            ("protein_g", Decimal("0.000"), "g"),
        )],
    })
    monkeypatch.setattr(NutritionExpertReader, "get_nutrition_days", lambda *_args, **_kwargs: page)
    result = NutritionExpertToolExecutor(db, owner=user).execute(call(arguments(
        start=TODAY.isoformat(), end=TODAY.isoformat(),
    )))
    assert isinstance(result, ToolSuccess) and result.payload == page
    payload = json.loads(result.model_dump_json())["payload"]
    assert payload["days"][0]["provider_key"] == "synthetic-provider"
    assert payload["days"][0]["values"]["protein_g"] == "0.000"
    assert payload["days"][0]["values"]["fiber_g"] is None
    assert payload["days"][0]["values"]["dietary_energy_kcal"] == "612.345679"
    assert {item["metric"]: item["value"] for item in payload["evidence"]} == {
        "protein_g": "0.000", "dietary_energy_kcal": "612.345679",
    }


@pytest.mark.parametrize("field", ["call_id", "name", "arguments_json"])
def test_forged_wrong_type_fields_never_emit_payload_warnings(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    from app.ai.contracts import AIToolCall

    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *args, **kwargs: pytest.fail("invalid envelope reached reader"),
    )
    marker = "synthetic-private-nutrition-marker"
    forged = AIToolCall.model_construct(**{
        "call_id": "call-1", "name": "get_nutrition_days", "arguments_json": arguments(),
        field: {"private": marker},
    })
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        result = NutritionExpertToolExecutor(db, owner=user).execute(forged)
    assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"
    assert not captured
    assert marker not in result.model_dump_json()


@pytest.mark.parametrize("stage", ["construction", "serialization"])
def test_result_encoding_failures_do_not_escape_or_expose_data(
    db: Session, demo: User, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    page = NutritionExpertReader(db, owner=demo).get_nutrition_days(
        NutritionDaysQuery(start=TODAY, end=TODAY),
    )
    marker = "synthetic-private-encoding-marker"
    monkeypatch.setattr(
        NutritionExpertReader, "get_nutrition_days",
        lambda *_args, **_kwargs: page if stage == "serialization" else {"private": marker},
    )
    if stage == "serialization":
        def fail_serialization(*_args, **_kwargs):
            raise RuntimeError(marker)
        monkeypatch.setattr(ToolSuccess, "model_dump_json", fail_serialization)
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments()))
    assert isinstance(result, ToolFailure) and result.error_code == "internal_error"
    assert marker not in result.model_dump_json()


def test_disabled_nutrition_preference_blocks_reader(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    ExpertPreferencesService(db, owner=demo).put(ExpertPreferencesPut(
        data_domains=("weight",), include_meal_names=False,
    ))
    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *args, **kwargs: pytest.fail("disabled nutrition reached reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments(
        start=(TODAY - timedelta(days=91)).isoformat(),
        end=(TODAY - timedelta(days=90)).isoformat(),
    )))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "nutrition_disabled"


def test_busy_account_operation_is_a_static_failure(db: Session, demo: User) -> None:
    with exclusive_user_lifecycle_operation(db, demo.id):
        result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments()))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "busy"


@pytest.mark.parametrize("payload", [
    '{"start":"2026-11-11","start":"2026-11-10","end":"2026-11-12"}',
    '{"start":"2026-11-11","end":"2026-11-12","page_size":true}',
    '{"start":"2026-11-11","end":"2026-11-12","user_id":"other"}',
    '{"start":"2026-11-11","end":"2026-11-12","source":"apple_health"}',
    '{"start":"2026-11-11","end":"2026-11-12","sql":"select *"}',
    '{"start":"2026-11-11","end":"2026-11-12","url":"https://example.test"}',
    '{"start":"2026-11-11","end":"2026-11-12","page_size":"2"}',
    '{"start":"2026-11-11","end":"2026-11-12","unused":null}',
    '["2026-11-11","2026-11-12"]',
    '{"start":NaN,"end":"2026-11-12"}',
    '{"start":"2026-11-11","end":"2026-11-12","nested":' + "[" * 20 + "0" + "]" * 20 + "}",
])
def test_malformed_or_caller_controlled_arguments_never_reach_reader(
    db: Session, demo: User, monkeypatch: pytest.MonkeyPatch, payload: str,
) -> None:
    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *args, **kwargs: pytest.fail("invalid arguments reached reader"),
    )
    from app.ai.contracts import AIToolCall

    forged = AIToolCall.model_construct(call_id="call-1", name="get_nutrition_days", arguments_json=payload)
    result = NutritionExpertToolExecutor(db, owner=demo).execute(forged)
    assert isinstance(result, ToolFailure)
    assert result.error_code == "invalid_arguments"


def test_forged_envelopes_are_revalidated_before_reader(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai.contracts import AIToolCall

    forged = call(arguments()).model_copy(update={"arguments_json": "x" * 4_097})
    constructed = AIToolCall.model_construct(
        call_id="call-2", name="get_nutrition_days", arguments_json=arguments(user_id="other"),
    )
    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *args, **kwargs: pytest.fail("forged envelope reached reader"),
    )
    executor = NutritionExpertToolExecutor(db, owner=demo)
    for envelope in (forged, constructed):
        result = executor.execute(envelope)
        assert isinstance(result, ToolFailure)
        assert result.error_code == "invalid_arguments"


def test_provider_failures_and_unexpected_errors_are_redacted(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("credential=synthetic-secret-provider-payload")

    monkeypatch.setattr(expert_tools.NutritionExpertReader, "get_nutrition_days", fail)
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments()))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "internal_error"
    assert "synthetic-secret-provider-payload" not in repr(result)


@pytest.mark.parametrize(("error", "code"), [
    (ScalarProviderUnavailable, "provider_unavailable"),
    (ScalarProviderNotReady, "provider_not_ready"),
])
def test_weight_selection_failures_map_to_static_codes(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    error: type[Exception], code: str,
) -> None:
    def fail(*args, **kwargs):
        raise error("sensitive scalar source details")

    monkeypatch.setattr("app.analytics.weight_history.resolve_scalar_provider", fail)
    result = NutritionExpertToolExecutor(db, owner=user).execute(weight_call(arguments()))
    assert isinstance(result, ToolFailure) and result.error_code == code
    assert "sensitive scalar source details" not in result.model_dump_json()


@pytest.mark.parametrize(("error", "code"), [
    (NutritionProviderUnavailable, "provider_unavailable"),
    (NutritionProviderNotReady, "provider_not_ready"),
    (AnalysisNutritionReadError, "provider_not_ready"),
])
def test_known_reader_failures_map_to_static_codes(
    db: Session, demo: User, monkeypatch: pytest.MonkeyPatch,
    error: type[Exception], code: str,
) -> None:
    def fail(*args, **kwargs):
        raise error("sensitive source details")

    monkeypatch.setattr(NutritionExpertReader, "get_nutrition_days", fail)
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments()))
    assert isinstance(result, ToolFailure)
    assert result.error_code == code
    assert "sensitive source details" not in repr(result)


def test_oversized_result_returns_no_partial_payload(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    ordinary = NutritionExpertReader(db, owner=demo).get_nutrition_days(
        NutritionDaysQuery(start=TODAY, end=TODAY),
    )
    oversized = ordinary.model_copy(update={"timezone": "x" * MAX_TOOL_RESPONSE_BYTES})
    monkeypatch.setattr(
        expert_tools.NutritionExpertReader, "get_nutrition_days", lambda *args, **kwargs: oversized,
    )
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call(arguments(
        start=TODAY.isoformat(), end=TODAY.isoformat(),
    )))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "response_too_large"
    assert not hasattr(result, "payload")


def test_unknown_tool_fails_without_reading(db: Session, demo: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        expert_tools, "NutritionExpertReader",
        lambda *args, **kwargs: pytest.fail("unknown tool reached reader"),
    )
    result = NutritionExpertToolExecutor(db, owner=demo).execute(call("{}", name="run_sql"))
    assert isinstance(result, ToolFailure)
    assert result.error_code == "unknown_tool"
