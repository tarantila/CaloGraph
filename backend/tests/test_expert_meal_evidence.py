from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

from app.ai.contracts import AIToolCall
from app.analytics.nutrition_analysis import read_analysis_nutrition
from app.analytics.provider_selection import resolve_nutrition_provider
from app.auth.security import hash_password
from app.expert.contracts import MealEvidenceQuery
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import (
    MealEvidenceCursorInvalid,
    MealEvidenceReadInvalid,
    NutritionExpertReader,
)
from app.expert.tools import NutritionExpertToolExecutor, ToolFailure, ToolSuccess, tool_catalog
from app.models import User
from app.services.analysis_demo import seed_analysis_demo

TODAY = date(2026, 11, 12)


def _named_row(identifier: UUID, *, day: date = TODAY, provider: str = "apple_health"):
    from app.schemas import AnalysisNutritionMealResponse

    return AnalysisNutritionMealResponse(
        event_id=identifier, local_date=day, provider_key=provider,
        display_name=f"Synthetic food {identifier.hex[:5]}", meal_type="lunch",
        local_time="12:30", serving_amount=Decimal("1.250"), serving_unit="portion",
        dietary_energy_kcal=Decimal("123.450"), protein_g=Decimal("0"),
        carbohydrates_g=None, fat_g=None, fiber_g=None, sugar_g=None, saturated_fat_g=None,
    )


def _canonical_day(
    rows, *, day: date = TODAY, winner: str | None = "apple_health",
    selected_provider: str = "apple_health",
):
    from app.schemas import (
        AnalysisNutritionDayResponse,
        AnalysisNutritionResponse,
        AnalysisSelectedProviderResponse,
    )

    return AnalysisNutritionResponse(
        start_date=day, end_date=day,
        selected_provider=AnalysisSelectedProviderResponse(provider_key=selected_provider),
        period_days=1,
        days=[AnalysisNutritionDayResponse(
            date=day, provider_key=winner,
            dietary_energy_kcal=Decimal("123.450") if winner else None,
            protein_g=Decimal("0") if winner else None,
            carbohydrates_g=None, fat_g=None, fiber_g=None, sugar_g=None,
            saturated_fat_g=None, meals=list(rows),
        )],
    )


def _stub_reader(monkeypatch, response) -> None:
    import app.expert.service as service

    selection = SimpleNamespace(
        provider_key="apple_health", source_instance_id=uuid4(),
        provider_sources=(("apple_health", uuid4()),),
    )
    monkeypatch.setattr(service, "resolve_nutrition_provider", lambda *_a, **_kw: selection)
    monkeypatch.setattr(service, "read_analysis_nutrition", lambda *_a, **_kw: response)


def test_meal_reader_matches_real_canonical_day_and_winner(db: Session, user: User) -> None:
    owner_id = seed_analysis_demo(
        db, password="synthetic-meal-evidence-test-password", today=TODAY,
    )
    owner = db.get(User, owner_id)
    assert owner is not None
    assert owner.id != user.id
    day = TODAY - timedelta(days=10)
    selection = resolve_nutrition_provider(db, user_id=owner.id, include_analysis_demo=True)
    assert selection is not None
    canonical = read_analysis_nutrition(
        db, user_id=owner.id, selection=selection, start=day, end=day, include_meals=True,
    ).days[0]
    page = NutritionExpertReader(db, owner=owner).get_meal_evidence(MealEvidenceQuery(date=day))
    assert page.provider_key == canonical.provider_key
    assert [meal.display_name for meal in page.meals] == [meal.display_name for meal in sorted(
        canonical.meals, key=lambda row: row.event_id.int,
    )][:10]
    assert all(meal.provider_key == canonical.provider_key for meal in page.meals)
    assert all(meal.id == f"nutrition:meal:{day}:{meal.event_id}" for meal in page.meals)
    serialized = page.model_dump(mode="json")
    assert set(serialized) == {"date", "timezone", "provider_key", "meals", "next_after"}
    assert all("source_instance_id" not in meal and "metadata" not in meal for meal in serialized["meals"])

    non_admin = User(
        username="meal-reader-non-admin", password_hash=hash_password("synthetic-meal-reader-password"),
        timezone="Europe/Berlin", is_admin=False,
    )
    administrator = User(
        username="meal-reader-admin", password_hash=hash_password("synthetic-meal-admin-password"),
        timezone="Europe/Berlin", is_admin=True,
    )
    db.add_all((non_admin, administrator))
    db.commit()
    request = AIToolCall(
        call_id="isolation", name="get_meal_evidence",
        arguments_json=json.dumps({"date": day.isoformat()}),
    )
    for other_owner in (non_admin, administrator):
        ExpertPreferencesService(db, owner=other_owner).put(ExpertPreferencesPut(
            data_domains=("nutrition",), include_meal_names=True,
        ))
        isolated = NutritionExpertToolExecutor(
            db, owner=other_owner, include_meal_names=True,
        ).execute(request)
        if isinstance(isolated, ToolSuccess):
            assert isolated.payload.meals == ()
            assert isolated.payload.provider_key is None
        else:
            assert isolated.error_code == "provider_unavailable"


def test_meal_reader_has_stable_uuid_paging_precision_and_stale_cursor_rejection(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_named_row(UUID(int=value)) for value in (8, 2, 5)]
    _stub_reader(monkeypatch, _canonical_day(rows))
    reader = NutritionExpertReader(db, owner=user)
    first = reader.get_meal_evidence(MealEvidenceQuery(date=TODAY, page_size=2))
    assert [item.event_id.int for item in first.meals] == [2, 5]
    assert first.next_after == UUID(int=5)
    assert first.meals[0].serving_amount == Decimal("1.250")
    assert first.meals[0].dietary_energy_kcal == Decimal("123.450")
    encoded = json.loads(first.model_dump_json())
    assert encoded["meals"][0]["serving_amount"] == "1.250"
    assert encoded["meals"][0]["dietary_energy_kcal"] == "123.450"
    second = reader.get_meal_evidence(MealEvidenceQuery(date=TODAY, after=first.next_after))
    assert [item.event_id.int for item in second.meals] == [8]
    assert second.next_after is None
    with pytest.raises(MealEvidenceCursorInvalid):
        reader.get_meal_evidence(MealEvidenceQuery(date=TODAY, after=UUID(int=99)))


@pytest.mark.parametrize("response", [
    _canonical_day([], winner=None),
    _canonical_day([], winner="apple_health"),
])
def test_meal_reader_preserves_no_winner_and_winner_without_safe_names(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, response,
) -> None:
    _stub_reader(monkeypatch, response)
    page = NutritionExpertReader(db, owner=user).get_meal_evidence(MealEvidenceQuery(date=TODAY))
    assert page.provider_key == response.days[0].provider_key
    assert page.meals == () and page.next_after is None


def test_meal_reader_fails_closed_on_duplicate_or_wrong_provider_event(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _named_row(UUID(int=4))
    for rows in ([row, row], [_named_row(UUID(int=6), provider="yazio")]):
        _stub_reader(monkeypatch, _canonical_day(rows))
        with pytest.raises(MealEvidenceReadInvalid):
            NutritionExpertReader(db, owner=user).get_meal_evidence(MealEvidenceQuery(date=TODAY))


def test_meal_tool_is_catalogued_and_name_gate_prevents_any_reader_call(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "get_meal_evidence" not in {tool.name for tool in tool_catalog()}
    assert "get_meal_evidence" in {
        tool.name for tool in tool_catalog(("nutrition",), include_meal_names=True)
    }
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=True,
    ))
    import app.expert.service as service
    monkeypatch.setattr(service, "resolve_nutrition_provider", lambda *_a, **_kw: pytest.fail("reader called"))
    result = NutritionExpertToolExecutor(db, owner=user, include_meal_names=False).execute(
        AIToolCall(
            call_id="meal-1", name="get_meal_evidence",
            arguments_json=json.dumps({"date": TODAY.isoformat()}),
        ),
    )
    assert isinstance(result, ToolFailure) and result.error_code == "meal_names_disabled"


@pytest.mark.parametrize("arguments", [
    '{"date":"2026-11-12","page_size":21}',
    '{"date":"2026-11-12","date":"2026-11-13"}',
    '{"date":"2026-11-12","unexpected":true}',
])
def test_meal_tool_malformed_arguments_fail_static(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, arguments: str,
) -> None:
    result = NutritionExpertToolExecutor(db, owner=user, include_meal_names=True).execute(
        AIToolCall(call_id="bad-meal", name="get_meal_evidence", arguments_json=arguments),
    )
    assert isinstance(result, ToolFailure) and result.error_code == "invalid_arguments"


def test_meal_cursor_missing_from_live_day_fails_static(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_reader(monkeypatch, _canonical_day([]))
    reader = NutritionExpertReader(db, owner=user)
    with pytest.raises(MealEvidenceCursorInvalid):
        reader.get_meal_evidence(MealEvidenceQuery(date=TODAY, after=UUID(int=8)))


def test_meal_reader_rejects_wrong_canonical_day(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_reader(monkeypatch, _canonical_day([], day=TODAY + timedelta(days=1)))
    with pytest.raises(MealEvidenceReadInvalid):
        NutritionExpertReader(db, owner=user).get_meal_evidence(MealEvidenceQuery(date=TODAY))
