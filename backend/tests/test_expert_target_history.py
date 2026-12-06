from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.expert.contracts import TargetHistoryPage, TargetHistoryQuery
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.expert.service import ExpertAccessDenied, NutritionExpertReader, TargetHistoryReadInvalid
from app.expert.tools import NutritionExpertToolExecutor, ToolFailure, ToolSuccess, tool_catalog
from app.models import NutritionTarget, User

START = date(2026, 1, 1)


def _target(
    db: Session, owner: User, valid_from: date, valid_to: date | None,
    calories: str, *, protein: str = "0.000", carbs: str | None = None,
    maintenance: str | None = None,
) -> NutritionTarget:
    target = NutritionTarget(
        user_id=owner.id, valid_from=valid_from, valid_to=valid_to,
        calories_kcal=Decimal(calories), maintenance_kcal=Decimal(maintenance) if maintenance else None,
        protein_g=Decimal(protein), carbs_g=Decimal(carbs) if carbs is not None else None,
        fat_g=None, fiber_g=None, target_weight_min_kg=Decimal("61.250"),
        target_weight_max_kg=Decimal("65.000"), water_ml=Decimal("2000"),
        activity_mode="off", activity_source_type=None,
    )
    db.add(target)
    db.flush()
    return target


def _tool_call(arguments: str, *, call_id: str = "target-call"):
    from app.ai.contracts import AIToolCall

    return AIToolCall(call_id=call_id, name="get_target_history", arguments_json=arguments)


def _close_default_target(db: Session, owner: User) -> None:
    default = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == owner.id))
    assert default is not None
    default.valid_to = START
    db.flush()


def test_target_history_resolves_boundaries_gaps_open_end_and_pages(db: Session, user: User) -> None:
    _close_default_target(db, user)
    _target(db, user, START, START + timedelta(days=2), "1800.125", protein="0.000", carbs="210.250")
    _target(db, user, START + timedelta(days=4), None, "1900.500", maintenance="2400.000")
    query = TargetHistoryQuery(start=START, end=START + timedelta(days=5), page_size=3)

    first = NutritionExpertReader(db, owner=user).get_target_history(query)
    assert first.start == START and first.end == START + timedelta(days=2)
    assert [day.evidence_id for day in first.days] == [
        f"targets:{START.isoformat()}:base",
        f"targets:{(START + timedelta(days=1)).isoformat()}:base",
        None,
    ]
    assert len(first.evidence) == 2
    assert first.evidence[0].calories_kcal == Decimal("1800.125")
    assert first.evidence[0].protein_g == Decimal("0.000")
    assert first.evidence[0].carbs_g == Decimal("210.250")
    assert first.evidence[0].fat_g is None and first.evidence[0].fiber_g is None
    assert first.next_after == START + timedelta(days=2)
    assert json.loads(first.model_dump_json())["evidence"][0]["calories_kcal"] == "1800.125"

    second = NutritionExpertReader(db, owner=user).get_target_history(query.model_copy(update={"after": first.next_after}))
    assert [item.evidence_id for item in second.days] == [None, f"targets:{(START + timedelta(days=4)).isoformat()}:base", f"targets:{(START + timedelta(days=5)).isoformat()}:base"]
    assert all(item.valid_from == START + timedelta(days=4) and item.valid_to is None for item in second.evidence)
    assert second.comparison_basis == "base_target_without_activity_credit"
    assert second.next_after is None


def test_target_history_is_date_max_safe_and_rejects_bad_query_arguments(db: Session, user: User) -> None:
    _target(db, user, date.max, None, "1500.000", protein="0.000")
    page = NutritionExpertReader(db, owner=user).get_target_history(
        TargetHistoryQuery(start=date.max, end=date.max, page_size=1),
    )
    assert page.days[0].evidence_id == f"targets:{date.max.isoformat()}:base"
    assert page.evidence[0].calories_kcal == Decimal("1500.000")
    assert page.evidence[0].protein_g == Decimal("0.000")
    assert page.next_after is None
    for args in (
        {"start": START, "end": START - timedelta(days=1)},
        {"start": START, "end": START + timedelta(days=365)},
        {"start": START, "end": START + timedelta(days=1), "page_size": 32},
        {"start": START, "end": START + timedelta(days=1), "after": START + timedelta(days=1)},
    ):
        with pytest.raises(ValueError):
            TargetHistoryQuery(**args)


def test_target_history_matches_canonical_selector_after_nested_overlap(db: Session, user: User) -> None:
    from app.expert.context import _Target, _target_for

    first = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert first is not None
    first.valid_from, first.valid_to, first.calories_kcal = START, None, Decimal("1700.000")
    first.protein_g = Decimal("0.000")
    db.flush()
    second = _target(db, user, START + timedelta(days=1), START + timedelta(days=3), "1800")
    canonical = [
        _Target(item.valid_from, item.valid_to, item.calories_kcal, item.maintenance_kcal,
                item.protein_g, item.carbs_g, item.fat_g, item.fiber_g)
        for item in (first, second)
    ]
    query = TargetHistoryQuery(start=START + timedelta(days=1), end=START + timedelta(days=4))
    page = NutritionExpertReader(db, owner=user).get_target_history(query)
    by_id = {item.id: item for item in page.evidence}
    for day in page.days:
        expected = _target_for(canonical, day.date)
        actual = by_id.get(day.evidence_id) if day.evidence_id else None
        actual_value = (actual.valid_from, actual.calories_kcal) if actual else None
        expected_value = (
            (expected.valid_from, expected.calories_kcal) if expected else None
        )
        assert actual_value == expected_value
    assert [item.calories_kcal for item in page.evidence] == [
        Decimal("1800.000"), Decimal("1800.000"), Decimal("1700.000"), Decimal("1700.000"),
    ]


def test_target_history_selects_only_owned_bounded_nutrition_columns(db: Session, user: User) -> None:
    _target(db, user, START - timedelta(days=30), START + timedelta(days=5), "1700")
    _target(db, user, START + timedelta(days=2), None, "1800")
    statements: list[str] = []

    def before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "nutrition_targets" in statement:
            statements.append(statement.lower())

    event.listen(db.bind, "before_cursor_execute", before_cursor_execute)
    try:
        page = NutritionExpertReader(db, owner=user).get_target_history(
            TargetHistoryQuery(start=START, end=START + timedelta(days=3)),
        )
    finally:
        event.remove(db.bind, "before_cursor_execute", before_cursor_execute)
    assert len(statements) == 1
    sql = statements[0]
    for required in ("valid_from", "valid_to", "calories_kcal", "maintenance_kcal", "protein_g", "carbs_g", "fat_g", "fiber_g", "user_id"):
        assert required in sql
    for excluded in ("target_weight", "water_ml", "activity_mode", "activity_source_type", "nutrition_target_activity_sources"):
        assert excluded not in sql
    assert page.evidence[0].valid_from == START - timedelta(days=30)
    assert page.evidence[-1].valid_from == START + timedelta(days=2)


def test_target_history_executor_is_owner_bound_and_domain_gated(db: Session, user: User) -> None:
    admin = User(
        username="target-admin", password_hash=user.password_hash, timezone="UTC", is_admin=True,
    )
    db.add(admin)
    db.flush()
    _target(db, user, START, None, "1800")
    query_json = json.dumps({"start": START.isoformat(), "end": START.isoformat()})
    # An administrator account receives no access to another owner's target history.
    own = NutritionExpertToolExecutor(db, owner=admin).execute(_tool_call(query_json))
    assert isinstance(own, ToolSuccess) and own.payload.evidence == ()

    forged_owner = NutritionExpertToolExecutor(db, owner=user).execute(_tool_call(json.dumps({
        "start": START.isoformat(), "end": START.isoformat(), "user_id": str(admin.id),
    })))
    assert isinstance(forged_owner, ToolFailure) and forged_owner.error_code == "invalid_arguments"

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(data_domains=("nutrition",), include_meal_names=False))
    disabled = NutritionExpertToolExecutor(db, owner=user).execute(_tool_call(query_json))
    assert isinstance(disabled, ToolFailure) and disabled.error_code == "targets_disabled"
    assert "get_target_history" not in {tool.name for tool in tool_catalog(("nutrition",))}
    assert "get_target_history" in {tool.name for tool in tool_catalog(("targets",))}

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(data_domains=("targets",), include_meal_names=False))
    enabled = NutritionExpertToolExecutor(db, owner=user).execute(_tool_call(query_json))
    assert isinstance(enabled, ToolSuccess) and isinstance(enabled.payload, TargetHistoryPage)
    assert enabled.payload.evidence[0].calories_kcal == Decimal("1800.000")


def test_target_history_reader_and_executor_deny_inactive_account(db: Session, user: User) -> None:
    _target(db, user, START, None, "1800")
    user.is_active = False
    user.deactivated_at = datetime.now(UTC)
    db.flush()
    with pytest.raises(ExpertAccessDenied):
        NutritionExpertReader(db, owner=user).get_target_history(TargetHistoryQuery(start=START, end=START))
    result = NutritionExpertToolExecutor(db, owner=user).execute(
        _tool_call(json.dumps({"start": START.isoformat(), "end": START.isoformat()})),
    )
    assert isinstance(result, ToolFailure) and result.error_code == "account_inactive"


@pytest.mark.parametrize("bad_values", [
    {"calories_kcal": Decimal("NaN")},
    {"calories_kcal": Decimal("-1")},
    {"protein_g": None},
    {"valid_to": START},
])
def test_target_history_fails_closed_for_malformed_selected_values(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, bad_values: dict[str, object],
) -> None:
    row = {
        "valid_from": START, "valid_to": START + timedelta(days=1),
        "calories_kcal": Decimal("1800.000"), "maintenance_kcal": None,
        "protein_g": Decimal("0.000"), "carbs_g": None, "fat_g": None, "fiber_g": None,
    }
    row.update(bad_values)
    monkeypatch.setattr(db, "execute", lambda _statement: [SimpleNamespace(**row)])
    with pytest.raises(TargetHistoryReadInvalid):
        NutritionExpertReader(db, owner=user).get_target_history(TargetHistoryQuery(start=START, end=START))
