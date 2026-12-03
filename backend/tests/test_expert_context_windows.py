from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

import app.expert.context as context_module
from app.expert.context import _nutrition_check_in_windows, _Target
from app.expert.context_contracts import ExpertContext
from app.expert.preferences_contracts import ExpertPreferencesView
from app.models import User


def _rows(start: date, count: int):
    rows = {}
    for offset in range(count):
        day = start + timedelta(days=offset)
        value = Decimal("0") if offset == 0 else Decimal("100")
        rows[day] = ("winner-a" if offset < count // 2 else "winner-b", {
            "dietary_energy_kcal": value,
            "protein_g": None if offset == 1 else Decimal("10"),
        }, ())
    return rows


def _window(windows, key):
    return next(window for window in windows if window.window_id == key)


def test_initial_analysis_has_trailing_periods_and_calendar_comparisons() -> None:
    today = date(2024, 3, 1)
    start = today - timedelta(days=39)
    windows = _nutrition_check_in_windows(_rows(start, 40), start, today, [], None)

    assert len(windows) == 4
    assert (_window(windows, "trailing_7").requested_start, _window(windows, "trailing_7").requested_end) == (
        date(2024, 2, 24), today,
    )
    assert (_window(windows, "previous_7").requested_start, _window(windows, "previous_7").requested_end) == (
        date(2024, 2, 17), date(2024, 2, 23),
    )
    assert (_window(windows, "trailing_30").requested_start, _window(windows, "trailing_30").requested_end) == (
        date(2024, 2, 1), today,
    )
    assert _window(windows, "trailing_7").covered_calendar_days == 7
    assert not any(window.window_id == "since_previous" for window in windows)


def test_eight_and_forty_day_checkins_and_same_day_future_anchor() -> None:
    today = date(2025, 1, 8)
    start = today - timedelta(days=39)
    rows = _rows(start, 40)

    eight_day = _nutrition_check_in_windows(rows, start, today, [], today - timedelta(days=8))
    since = _window(eight_day, "since_previous")
    prior = _window(eight_day, "previous_since_previous")
    assert (since.requested_start, since.requested_end, since.requested_calendar_days) == (
        today - timedelta(days=7), today, 8,
    )
    assert (prior.requested_start, prior.requested_end, prior.requested_calendar_days) == (
        today - timedelta(days=15), today - timedelta(days=8), 8,
    )

    forty_day = _nutrition_check_in_windows(rows, start, today, [], today - timedelta(days=40))
    assert _window(forty_day, "since_previous").requested_calendar_days == 40
    assert len(forty_day) == 6

    same_day = _nutrition_check_in_windows(rows, start, today, [], today)
    assert _window(same_day, "since_previous").status == "no_new_days"
    assert _window(same_day, "previous_since_previous").status == "no_new_days"
    assert _window(same_day, "since_previous").covered_calendar_days == 0

    future = _nutrition_check_in_windows(rows, start, today, [], today + timedelta(days=1))
    assert _window(future, "since_previous").status == "invalid_anchor"


def test_short_history_clips_and_unavailable_comparison_is_not_zero() -> None:
    today = date(2026, 1, 1)
    history_start = today - timedelta(days=2)
    windows = _nutrition_check_in_windows(_rows(history_start, 3), history_start, today, [], None)
    trailing = _window(windows, "trailing_7")
    comparison = _window(windows, "previous_7")
    assert trailing.status == "clipped"
    assert trailing.requested_calendar_days == 7 and trailing.covered_calendar_days == 3
    assert trailing.covered_start == history_start and trailing.covered_end == today
    assert trailing.nutrition_days_with_data == 3
    assert comparison.status == "unavailable"
    assert comparison.covered_start is None and comparison.metrics == ()


def test_window_metrics_preserve_zero_null_targets_and_whole_day_provenance() -> None:
    today = date(2024, 1, 1)
    start = today - timedelta(days=6)
    rows = _rows(start, 7)
    targets = [
        _Target(start, start + timedelta(days=3), Decimal("1000"), None, Decimal("50"), None, None, None),
        _Target(start + timedelta(days=3), None, Decimal("2000"), None, Decimal("70"), None, None, None),
    ]
    windows = _nutrition_check_in_windows(rows, start, today, targets, None)
    window = _window(windows, "trailing_7")
    calories = next(metric for metric in window.metrics if metric.metric == "dietary_energy_kcal")
    protein = next(metric for metric in window.metrics if metric.metric == "protein_g")
    assert calories.count == 7 and calories.total == Decimal("600")
    assert protein.count == 6 and protein.total == Decimal("60")
    assert window.target_days == 7 and window.target_calories_kcal == Decimal("11000")
    assert window.calories_vs_target_kcal == Decimal("-10400")
    assert {provider.provider_key for provider in window.providers} == {"winner-a", "winner-b"}
    assert all(provider.days_with_data > 0 for provider in window.providers)


def test_context_admits_window_evidence_ids_without_changing_explicit_null_values() -> None:
    evidence_id = "nutrition:window:trailing_7:2026-01-01:2026-01-07"
    window = _window(_nutrition_check_in_windows({}, date(2026, 1, 1), date(2026, 1, 7), [], None), "trailing_7")
    context = ExpertContext(
        timezone="Europe/Berlin", coverage_start=date(2025, 1, 1), coverage_end=date(2026, 1, 7),
        coverage_complete=True, older_history_resolution="year", recent_detail_start=date(2025, 12, 8),
        daily_nutrition=(), aggregates=(), nutrition_check_in_windows=(window,), micronutrients=(),
        nutrition_status="available", provider_coverage=(), targets_status="disabled",
        weight_status="disabled", activity_status="disabled", weight_daily=(), weight_aggregates=(),
        activity_daily=(), activity_aggregates=(), target_periods=(),
    )
    assert evidence_id == window.evidence_id
    # Window evidence is included by the context contract; absent metric values remain null.
    assert window.evidence_id in context.evidence_ids
    assert window.metrics[0].mean is None


def test_window_today_uses_account_local_date_and_disabled_nutrition_skips_reads(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixedDateTime:
        @staticmethod
        def now(tz=None):
            value = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
            return value.astimezone(tz) if tz else value

    monkeypatch.setattr(context_module, "datetime", FixedDateTime)
    user.timezone = "Europe/Berlin"
    db.commit()
    builder = context_module.ContextBuilder(db, user, include_check_in_windows=True)
    monkeypatch.setattr(builder, "_nutrition_history", lambda *a, **k: pytest.fail("nutrition switch off"))
    context = builder.build(ExpertPreferencesView(
        data_domains=("targets",), include_meal_names=False, configuration_version=1,
    ))
    assert context.coverage_end == date(2027, 1, 1)
    assert context.nutrition_check_in_windows == ()
