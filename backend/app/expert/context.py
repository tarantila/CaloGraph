"""Build a bounded, whole-history account context from canonical readers.

This module performs database reads only. It has no provider client, HTTP, or
model dependency; callers must close the read transaction before dispatch.
"""

from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.activity import ACTIVE_ENERGY_METRIC, ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS
from app.analytics.nutrition_analysis import AnalysisNutritionReadError, read_analysis_nutrition
from app.analytics.nutrition_micronutrients import (
    AnalysisMicronutrientReadError,
    read_analysis_micronutrients,
)
from app.analytics.provider_selection import (
    NutritionProviderSelectionError,
    resolve_nutrition_provider,
)
from app.analytics.scalar_selection import ScalarProviderSelectionError, resolve_scalar_provider
from app.analytics.verification import read_activity_verification
from app.analytics.weight_history import read_weight_history, weight_history_bounds
from app.expert.context_contracts import (
    DailyNutritionDetail,
    ExpertContext,
    ExpertHealthContext,
    ExpertProfileContext,
    HistoryAggregate,
    MetricAggregate,
    MicronutrientCoverage,
    NutritionCheckInWindow,
    NutritionWindowId,
    NutritionWindowStatus,
    ProviderCoverage,
    ScalarCheckInWindow,
    ScalarDailyPoint,
    ScalarHistoryAggregate,
    TargetPeriod,
)
from app.expert.contracts import NUTRITION_METRICS, NutritionValues
from app.expert.preferences_contracts import ExpertPreferencesView
from app.micronutrients import MICRONUTRIENTS
from app.models import (
    GoogleHealthConnection,
    HealthSample,
    NutritionTarget,
    User,
    UserProfile,
    WithingsConnection,
    YazioConnection,
)
from app.nutrition.models import NutritionConsumptionEvent, NutritionSourceObservation
from app.provider_preferences import ACTIVITY_ENERGY_DATA_AREA
from app.services.analysis_demo import demo_source_instance_id

MAX_CONTEXT_HISTORY_DAYS = 36_525
READ_CHUNK_DAYS = 365
RECENT_DETAIL_DAYS = 31
MONTHLY_HISTORY_YEARS = 10


@dataclass(frozen=True, slots=True)
class _Target:
    valid_from: date
    valid_to: date | None
    calories_kcal: Decimal
    maintenance_kcal: Decimal | None
    protein_g: Decimal
    carbs_g: Decimal | None
    fat_g: Decimal | None
    fiber_g: Decimal | None


@dataclass(frozen=True, slots=True)
class _CheckInWindowPlan:
    window_id: NutritionWindowId
    requested_start: date | None
    requested_end: date | None
    unavailable_status: NutritionWindowStatus | None = None


class ExpertContextProblem(RuntimeError):
    """A requested account context cannot be represented completely and safely."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ContextBuilder:
    def __init__(
        self, db: Session, owner: User, *, include_check_in_windows: bool = False,
        previous_check_in_coverage_end: date | None = None,
    ) -> None:
        self._db = db
        self._owner = owner
        self._include_check_in_windows = include_check_in_windows
        self._previous_check_in_coverage_end = previous_check_in_coverage_end

    def build(self, preferences: ExpertPreferencesView) -> ExpertContext:
        try:
            return self._build(preferences)
        except ExpertContextProblem:
            raise
        except Exception:
            raise ExpertContextProblem("context_unavailable") from None

    def _build(self, preferences: ExpertPreferencesView) -> ExpertContext:
        if not self._owner.is_active:
            raise ExpertContextProblem("account_inactive") from None
        try:
            today = datetime.now(UTC).astimezone(ZoneInfo(self._owner.timezone)).date()
        except (KeyError, ValueError):
            raise ExpertContextProblem("account_timezone_invalid") from None

        enabled = set(preferences.data_domains)
        coverage_starts: list[date] = []
        nutrition_status: str = "disabled"
        provider_coverage: tuple[ProviderCoverage, ...] = ()
        aggregates: tuple[HistoryAggregate, ...] = ()
        check_in_windows: tuple[NutritionCheckInWindow, ...] = ()
        daily: tuple[DailyNutritionDetail, ...] = ()
        micronutrients: tuple[MicronutrientCoverage, ...] = ()
        targets_status = "disabled"
        targets: tuple[TargetPeriod, ...] = ()
        target_rows: list[_Target] = []
        if "targets" in enabled:
            target_start, targets_status, targets, target_rows = self._target_history(today)
            if target_start is not None:
                coverage_starts.append(target_start)

        if "nutrition" in enabled:
            (nutrition_start, nutrition_status, provider_coverage, aggregates, daily,
             micronutrients, check_in_windows) = (
                self._nutrition_history(today, preferences, target_rows)
            )
            if nutrition_start is not None:
                coverage_starts.append(nutrition_start)

        weight_status = "disabled"
        weight_points: tuple[tuple[date, Decimal], ...] = ()
        weight_daily: tuple[ScalarDailyPoint, ...] = ()
        weight_aggregates: tuple[ScalarHistoryAggregate, ...] = ()
        weight_check_in_windows: tuple[ScalarCheckInWindow, ...] = ()
        if "weight" in enabled:
            weight_start, weight_points, weight_providers = self._weight_history(today)
            weight_status = "available" if weight_points else "no_records"
            if weight_start is not None:
                coverage_starts.append(weight_start)
                weight_map = {day: value for day, value in weight_points}
                weight_daily = _recent_scalar(weight_map, today, domain="weight", provider_by_day=weight_providers)
                weight_aggregates = _aggregate_scalar_history(
                    weight_map, weight_start, today, domain="weight", provider_by_day=weight_providers,
                )
                if self._include_check_in_windows and weight_status == "available":
                    weight_check_in_windows = _scalar_check_in_windows(
                        weight_map, weight_start, today, domain="weight", unit="kg",
                        provider_by_day=weight_providers, anchor=self._previous_check_in_coverage_end,
                    )

        activity_status = "disabled"
        activity_daily: tuple[tuple[date, Decimal | None], ...] = ()
        activity_detail: tuple[ScalarDailyPoint, ...] = ()
        activity_aggregates: tuple[ScalarHistoryAggregate, ...] = ()
        activity_check_in_windows: tuple[ScalarCheckInWindow, ...] = ()
        if "activity" in enabled:
            activity_start, activity_daily, activity_providers = self._activity_history(today)
            activity_status = "available" if any(value is not None for _, value in activity_daily) else "no_records"
            if activity_start is not None:
                coverage_starts.append(activity_start)
                activity_map = {day: value for day, value in activity_daily}
                activity_detail = _recent_scalar(activity_map, today, domain="activity", provider_by_day=activity_providers)
                activity_aggregates = _aggregate_scalar_history(
                    activity_map, activity_start, today, domain="activity", provider_by_day=activity_providers,
                )
                if self._include_check_in_windows and activity_status == "available":
                    activity_check_in_windows = _scalar_check_in_windows(
                        activity_map, activity_start, today, domain="activity", unit="kcal",
                        provider_by_day=activity_providers, anchor=self._previous_check_in_coverage_end,
                    )

        profile = None
        health_context = None
        if "profile" in enabled or "health_context" in enabled:
            profile_row = self._profile(
                include_profile="profile" in enabled,
                include_health_context="health_context" in enabled,
            )
            if profile_row is not None and "profile" in enabled:
                birth = cast(date | None, profile_row.get("birth_date"))
                age = (
                    today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
                    if birth is not None and birth <= today else None
                )
                profile = ExpertProfileContext(
                    evidence_id="profile:current",
                    gender=profile_row.get("gender"),
                    age_years=age,
                    height_cm=profile_row.get("height_cm"),
                    diet_type=profile_row.get("diet_type"),
                )
            if profile_row is not None and "health_context" in enabled:
                health_context = ExpertHealthContext(
                    evidence_id="health_context:current",
                    notes=profile_row.get("health_notes"),
                    intolerances=profile_row.get("intolerances"),
                )

        return ExpertContext(
            timezone=self._owner.timezone,
            coverage_start=min(coverage_starts) if coverage_starts else today,
            coverage_end=today,
            coverage_complete=True,
            older_history_resolution="year",
            recent_detail_start=today - timedelta(days=RECENT_DETAIL_DAYS - 1),
            daily_nutrition=daily,
            aggregates=aggregates,
            nutrition_check_in_windows=check_in_windows,
            weight_check_in_windows=weight_check_in_windows,
            activity_check_in_windows=activity_check_in_windows,
            micronutrients=micronutrients,
            nutrition_status=nutrition_status,
            provider_coverage=provider_coverage,
            targets_status=targets_status,
            weight_status=weight_status,
            activity_status=activity_status,
            weight_daily=weight_daily,
            weight_aggregates=weight_aggregates,
            activity_daily=activity_detail,
            activity_aggregates=activity_aggregates,
            target_periods=targets,
            profile=profile,
            health_context=health_context,
            limitations=(
                "Historical nutrition is grouped by calendar year before the most recent ten years."
                " Meal names are included only for the recent 31-day detail when enabled.",
                "Target comparisons use base targets without historical activity credits. They are not effective budget or energy-deficit calculations.",
                "Activity follows the currently selected canonical provider only; other provider histories are not included. Scalar provider changes are annotated and may explain apparent trends.",
            ),
        )

    def _nutrition_history(
        self, today: date, preferences: ExpertPreferencesView, target_rows: list[_Target],
    ) -> tuple[
        date | None, str, tuple[ProviderCoverage, ...], tuple[HistoryAggregate, ...],
        tuple[DailyNutritionDetail, ...], tuple[MicronutrientCoverage, ...],
        tuple[NutritionCheckInWindow, ...],
    ]:
        try:
            selection = resolve_nutrition_provider(
                self._db, user_id=self._owner.id, include_analysis_demo=True,
            )
        except NutritionProviderSelectionError:
            raise ExpertContextProblem("nutrition_provider_unavailable") from None
        if selection is None:
            return None, "no_records", (), (), (), (), ()

        sources = selection.provider_sources or ((selection.provider_key, selection.source_instance_id),)
        bounds: list[tuple[date | None, date | None]] = []
        for table in (NutritionConsumptionEvent, NutritionSourceObservation):
            bounds_row = self._db.execute(
                select(func.min(table.local_date), func.max(table.local_date)).where(
                    or_(*[
                        and_(
                            table.user_id == self._owner.id,
                            table.provider_key == provider_key,
                            table.source_instance_id == source_instance,
                            table.local_date.is_not(None),
                            table.local_date <= today,
                        )
                        for provider_key, source_instance in sources
                    ])
                )
            ).one()
            bounds.append((bounds_row[0], bounds_row[1]))
        candidates = [bound for pair in bounds for bound in pair if bound is not None]
        if not candidates:
            return None, "no_records", (), (), (), (), ()
        start, candidate_end = min(candidates), max(candidates)
        if candidate_end > today:
            raise ExpertContextProblem("nutrition_history_incomplete")
        self._check_span(start, today)
        # The selected source candidates determine the complete start boundary;
        # the context period ends at account-local today even when recent days are empty.
        raw_days: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]] = {}
        nutrient_totals: dict[str, Decimal] = defaultdict(Decimal)
        nutrient_counts: dict[str, int] = defaultdict(int)
        nutrient_contributors: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        nutrition_days_with_data = 0
        nutrient_units = {item.metric_type: item.unit for item in MICRONUTRIENTS}
        selected_provider_keys = {provider_key for provider_key, _ in sources}
        for chunk_start, chunk_end in _chunks(start, today):
            try:
                canonical = read_analysis_nutrition(
                    self._db, user_id=self._owner.id, selection=selection,
                    start=chunk_start, end=chunk_end, include_meals=False,
                )
                expected = (chunk_end - chunk_start).days + 1
                expected_dates = tuple(
                    chunk_start + timedelta(days=offset) for offset in range(expected)
                )
                if tuple(row.date for row in canonical.days) != expected_dates:
                    raise AnalysisNutritionReadError("incomplete canonical period")
                canonical_provider_counts: dict[str, int] = defaultdict(int)
                for row in canonical.days:
                    if row.provider_key is not None:
                        if row.provider_key not in selected_provider_keys:
                            raise AnalysisNutritionReadError("unselected canonical provider")
                        nutrition_days_with_data += 1
                        canonical_provider_counts[row.provider_key] += 1
                    raw_days[row.date] = (
                        row.provider_key,
                        {metric: getattr(row, metric) for metric in NUTRITION_METRICS},
                        (),
                    )
                micronutrient_result = read_analysis_micronutrients(
                    self._db, user_id=self._owner.id, selection=selection,
                    start=chunk_start, end=chunk_end, metric_key=None,
                )
                validated_metrics = _validate_micronutrient_chunk(
                    micronutrient_result.metrics,
                    expected_units=nutrient_units,
                    canonical_provider_counts=canonical_provider_counts,
                    selected_provider_keys=selected_provider_keys,
                )
                for metric, (total, count, contributors) in validated_metrics.items():
                    if total is not None:
                        nutrient_totals[metric] += total
                    nutrient_counts[metric] += count
                    for provider_key, contributor_count in contributors.items():
                        nutrient_contributors[metric][provider_key] += contributor_count
            except (AnalysisNutritionReadError, AnalysisMicronutrientReadError, ValueError, TypeError, KeyError):
                raise ExpertContextProblem("nutrition_history_incomplete") from None

        recent_start = today - timedelta(days=RECENT_DETAIL_DAYS - 1)
        meal_names: dict[date, tuple[str, ...]] = {}
        if preferences.include_meal_names:
            try:
                recent = read_analysis_nutrition(
                    self._db, user_id=self._owner.id, selection=selection,
                    start=recent_start, end=today, include_meals=True,
                )
                if len(recent.days) != RECENT_DETAIL_DAYS:
                    raise AnalysisNutritionReadError("incomplete recent canonical period")
                for row in recent.days:
                    names = tuple(meal.display_name for meal in row.meals)
                    meal_names[row.date] = names
                    raw_days[row.date] = (
                        row.provider_key,
                        {metric: getattr(row, metric) for metric in NUTRITION_METRICS},
                        names,
                    )
            except (AnalysisNutritionReadError, ValueError, TypeError, KeyError):
                raise ExpertContextProblem("nutrition_recent_detail_incomplete") from None

        return (
            start,
            "available",
            _provider_coverage(raw_days),
            _aggregate_history(raw_days, start, today, target_rows),
            self._recent_detail(raw_days, today, target_rows=target_rows),
            tuple(
                MicronutrientCoverage(
                    evidence_id=f"nutrition:micronutrient:{metric}:all-available",
                    metric=metric, unit=nutrient_units[metric],
                    total=nutrient_totals.get(metric) if nutrient_counts.get(metric, 0) else None,
                    days_with_data=nutrient_counts.get(metric, 0),
                    nutrition_start=start,
                    nutrition_end=today,
                    calendar_days=(today - start).days + 1,
                    nutrition_days_with_data=nutrition_days_with_data,
                    coverage_percent=(
                        Decimal(nutrient_counts.get(metric, 0)) * Decimal(100)
                        / Decimal(nutrition_days_with_data)
                        if nutrition_days_with_data else None
                    ),
                    mean_recorded=(
                        nutrient_totals[metric] / nutrient_counts[metric]
                        if nutrient_counts.get(metric, 0) else None
                    ),
                    contributors=tuple(
                        ProviderCoverage(provider_key=provider_key, days_with_data=count)
                        for provider_key, count in sorted(nutrient_contributors[metric].items())
                    ),
                )
                for metric in nutrient_units
            ),
            (
                _nutrition_check_in_windows(
                    raw_days, start, today, target_rows, self._previous_check_in_coverage_end,
                )
                if self._include_check_in_windows else ()
            ),
        )

    def _target_history(
        self, today: date,
    ) -> tuple[date | None, str, tuple[TargetPeriod, ...], list[_Target]]:
        # Activity configuration columns are deliberately not selected: this
        # reader only needs nutrition targets and never derives effective budgets.
        rows = list(self._db.execute(select(
            NutritionTarget.valid_from,
            NutritionTarget.valid_to,
            NutritionTarget.calories_kcal,
            NutritionTarget.maintenance_kcal,
            NutritionTarget.protein_g,
            NutritionTarget.carbs_g,
            NutritionTarget.fat_g,
            NutritionTarget.fiber_g,
        ).where(
            NutritionTarget.user_id == self._owner.id,
            NutritionTarget.valid_from <= today,
        ).order_by(NutritionTarget.valid_from)))
        if not rows:
            return None, "no_records", (), []
        periods = tuple(
            TargetPeriod(
                evidence_id=(
                    f"targets:{row.valid_from.isoformat()}:{row.valid_to.isoformat() if row.valid_to else 'open'}"
                ),
                valid_from=row.valid_from,
                valid_to=row.valid_to,
                calories_kcal=row.calories_kcal,
                maintenance_kcal=row.maintenance_kcal,
                protein_g=row.protein_g,
                carbs_g=row.carbs_g,
                fat_g=row.fat_g,
                fiber_g=row.fiber_g,
            )
            for row in rows
        )
        targets = [_Target(*row) for row in rows]
        return rows[0].valid_from, "available", periods, targets

    def _weight_history(self, today: date) -> tuple[date | None, tuple[tuple[date, Decimal], ...], dict[date, str]]:
        try:
            bounds = weight_history_bounds(self._db, user_id=self._owner.id)
            if bounds is None:
                return None, (), {}
            start, latest = bounds
            latest = min(latest, today)
            self._check_span(start, today)
            history = read_weight_history(self._db, user_id=self._owner.id, start=start, end=today)
            return start, tuple((day, value) for day, value in history.points if day <= latest), dict(history.providers)
        except ScalarProviderSelectionError:
            raise ExpertContextProblem("weight_provider_unavailable") from None
        except (ValueError, TypeError, KeyError, RuntimeError):
            raise ExpertContextProblem("weight_history_unavailable") from None

    def _activity_history(self, today: date) -> tuple[date | None, tuple[tuple[date, Decimal | None], ...], dict[date, str]]:
        try:
            selection = resolve_scalar_provider(
                self._db, user_id=self._owner.id, data_area=ACTIVITY_ENERGY_DATA_AREA,
                source_types=ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS,
            )
        except ScalarProviderSelectionError:
            raise ExpertContextProblem("activity_provider_unavailable") from None
        if selection is None:
            return None, (), {}
        try:
            filters, source_identifier = _activity_candidate_filters(self._db, self._owner.id, selection.provider_key, selection.source_type)
            bounds = self._db.execute(select(
                func.min(HealthSample.local_date), func.max(HealthSample.local_date),
            ).where(
                HealthSample.user_id == self._owner.id,
                HealthSample.metric_type == ACTIVE_ENERGY_METRIC,
                HealthSample.local_date <= today,
                *filters,
            )).one()
            if bounds[0] is None:
                return None, (), {}
            start = bounds[0]
            self._check_span(start, today)
            values: list[tuple[date, Decimal | None]] = []
            for chunk_start, chunk_end in _chunks(start, today):
                response = read_activity_verification(
                    self._db, user_id=self._owner.id, start=chunk_start,
                    end=chunk_end, view="canonical", canonical_source_identifier=source_identifier,
                )
                if len(response.days) != (chunk_end - chunk_start).days + 1:
                    raise ExpertContextProblem("activity_history_incomplete")
                for row in response.days:
                    record = row.canonical
                    if record is None or record.status == "unavailable":
                        raise ExpertContextProblem("activity_history_unavailable")
                    value = record.active_energy_kcal
                    values.append((row.date, value))
            return start, tuple(values), {day: selection.provider_key for day, value in values if value is not None}
        except ExpertContextProblem:
            raise
        except (ValueError, TypeError, KeyError, RuntimeError):
            raise ExpertContextProblem("activity_history_unavailable") from None

    def _profile(
        self, *, include_profile: bool, include_health_context: bool,
    ) -> dict[str, object] | None:
        cols: list[Any] = []
        names: list[str] = []
        if include_profile:
            cols.extend((UserProfile.gender, UserProfile.birth_date, UserProfile.height_cm, UserProfile.diet_type))
            names.extend(("gender", "birth_date", "height_cm", "diet_type"))
        if include_health_context:
            cols.extend((UserProfile.health_notes, UserProfile.intolerances))
            names.extend(("health_notes", "intolerances"))
        row = self._db.execute(select(*cols).where(UserProfile.user_id == self._owner.id)).one_or_none()
        if row is None:
            return None
        return dict(zip(names, row, strict=True))

    def _recent_detail(
        self, rows: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]],
        today: date, *, target_rows: list[_Target],
    ) -> tuple[DailyNutritionDetail, ...]:
        start = today - timedelta(days=RECENT_DETAIL_DAYS - 1)
        result = []
        for offset in range(RECENT_DETAIL_DAYS):
            day = start + timedelta(days=offset)
            provider, metrics, names = rows.get(day, (None, {key: None for key in NUTRITION_METRICS}, ()))
            target = _target_for(target_rows, day)
            target_calories = target.calories_kcal if target is not None else None
            calories = metrics["dietary_energy_kcal"]
            result.append(DailyNutritionDetail(
                evidence_id=f"nutrition:day:{day.isoformat()}",
                date=day,
                provider_key=provider,
                values=NutritionValues(**metrics),
                meal_names=names,
                target_calories_kcal=target_calories,
                calories_vs_target_kcal=(
                    calories - target_calories
                    if calories is not None and target_calories is not None else None
                ),
            ))
        return tuple(result)

    @staticmethod
    def _check_span(start: date, end: date) -> None:
        if start > end or (end - start).days > MAX_CONTEXT_HISTORY_DAYS:
            raise ExpertContextProblem("history_exceeds_supported_span")


def _chunks(start: date, end: date) -> Iterator[tuple[date, date]]:
    cursor = start
    while cursor <= end:
        chunk_end = min(cursor + timedelta(days=READ_CHUNK_DAYS - 1), end)
        yield cursor, chunk_end
        cursor = chunk_end + timedelta(days=1)


def _validate_micronutrient_chunk(
    metrics: object,
    *,
    expected_units: Mapping[str, str],
    canonical_provider_counts: Mapping[str, int],
    selected_provider_keys: set[str],
) -> dict[str, tuple[Decimal | None, int, dict[str, int]]]:
    """Validate reader aggregates against the already-read canonical day matrix."""
    if not isinstance(metrics, (list, tuple)):
        raise AnalysisMicronutrientReadError("invalid canonical nutrient catalog")
    metric_keys = [getattr(metric, "metric_key", None) for metric in metrics]
    if (
        len(metric_keys) != len(expected_units)
        or len(set(metric_keys)) != len(metric_keys)
        or set(metric_keys) != set(expected_units)
    ):
        raise AnalysisMicronutrientReadError("invalid canonical nutrient catalog")

    result: dict[str, tuple[Decimal | None, int, dict[str, int]]] = {}
    for metric_result in metrics:
        metric = metric_result.metric_key
        if getattr(metric_result, "unit", None) != expected_units[metric]:
            raise AnalysisMicronutrientReadError("invalid canonical nutrient unit")
        count = getattr(metric_result, "days_with_data", None)
        total = getattr(metric_result, "total", None)
        contributors = getattr(metric_result, "contributors", None)
        if (
            type(count) is not int
            or count < 0
            or (
                total is not None
                and (not isinstance(total, Decimal) or not total.is_finite())
            )
            or (count == 0) != (total is None)
            or not isinstance(contributors, (list, tuple))
        ):
            raise AnalysisMicronutrientReadError("inconsistent canonical nutrient aggregate")

        provider_counts: dict[str, int] = {}
        for contributor in contributors:
            provider_key = getattr(contributor, "provider_key", None)
            contributor_count = getattr(contributor, "days_with_data", None)
            if (
                not isinstance(provider_key, str)
                or provider_key not in selected_provider_keys
                or provider_key in provider_counts
                or type(contributor_count) is not int
                or contributor_count <= 0
                or contributor_count > canonical_provider_counts.get(provider_key, 0)
            ):
                raise AnalysisMicronutrientReadError("inconsistent canonical nutrient contributors")
            provider_counts[provider_key] = contributor_count
        if sum(provider_counts.values()) != count:
            raise AnalysisMicronutrientReadError("inconsistent canonical nutrient contributors")
        if count > sum(canonical_provider_counts.values()):
            raise AnalysisMicronutrientReadError("canonical nutrient count exceeds nutrition coverage")
        result[metric] = (total, count, provider_counts)
    return result


def _period_start(day: date, granularity: str) -> date:
    return date(day.year, day.month, 1) if granularity == "month" else date(day.year, 1, 1)


def _period_end(start: date, granularity: str) -> date:
    if granularity == "month":
        return (date(start.year + (start.month == 12), 1 if start.month == 12 else start.month + 1, 1)
                - timedelta(days=1))
    return date(start.year, 12, 31)


def _aggregate_history(
    rows: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]],
    coverage_start: date, today: date, target_rows: list[_Target],
) -> tuple[HistoryAggregate, ...]:
    result = []
    for granularity, start, end in _summary_ranges(coverage_start, today):
        summary = _aggregate_range(rows, start, end, target_rows)
        result.append(HistoryAggregate(
            evidence_id=(f"nutrition:{granularity}:{start.isoformat()}:{end.isoformat()}"),
            granularity=granularity, start=start, end=end,
            calendar_days=summary[0], nutrition_days_with_data=summary[1],
            metrics=summary[2], providers=summary[3], target_days=summary[4],
            target_calories_kcal=summary[5], calories_vs_target_kcal=summary[6],
        ))
    return tuple(result)


def _aggregate_range(
    rows: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]],
    start: date, end: date, target_rows: list[_Target],
) -> tuple[int, int, tuple[MetricAggregate, ...], tuple[ProviderCoverage, ...], int, Decimal | None, Decimal | None]:
    """Shared canonical arithmetic for long-history and check-in summaries."""
    keys = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    metrics = []
    for metric in NUTRITION_METRICS:
        values = [rows.get(day, (None, {}, ()))[1].get(metric) for day in keys]
        present = [value for value in values if value is not None]
        total = sum(present, Decimal()) if present else None
        metrics.append(MetricAggregate(
            metric=metric, count=len(present), total=total,
            mean=total / len(present) if total is not None else None,
        ))
    nutrition_days = [day for day in keys if any(
        value is not None for value in rows.get(day, (None, {}, ()))[1].values()
    )]
    provider_counts: dict[str, int] = defaultdict(int)
    for day in keys:
        provider = rows.get(day, (None, {}, ()))[0]
        if provider is not None:
            provider_counts[provider] += 1
    target_values: list[Decimal] = []
    calorie_differences: list[Decimal] = []
    for day in keys:
        target = _target_for(target_rows, day)
        calories = rows.get(day, (None, {}, ()))[1].get("dietary_energy_kcal")
        if target is not None:
            target_values.append(target.calories_kcal)
            if calories is not None:
                calorie_differences.append(calories - target.calories_kcal)
    return (
        len(keys), len(nutrition_days), tuple(metrics),
        tuple(ProviderCoverage(provider_key=key, days_with_data=count)
              for key, count in sorted(provider_counts.items())),
        len(target_values),
        sum(target_values, Decimal()) if target_values else None,
        sum(calorie_differences, Decimal()) if calorie_differences else None,
    )


def _nutrition_check_in_windows(
    rows: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]],
    history_start: date, today: date, targets: list[_Target], anchor: date | None,
) -> tuple[NutritionCheckInWindow, ...]:
    windows: list[NutritionCheckInWindow] = []
    for plan in _check_in_window_plans(today, anchor):
        window_id = plan.window_id
        requested_start = plan.requested_start
        requested_end = plan.requested_end
        status: NutritionWindowStatus
        if plan.unavailable_status is not None or requested_start is None or requested_end is None:
            status = plan.unavailable_status or "unavailable"
            label_day = today
            evidence_id = f"nutrition:window:{window_id}:{label_day.isoformat()}:{label_day.isoformat()}"
            windows.append(NutritionCheckInWindow(
                evidence_id=evidence_id, window_id=window_id, status=status,
                requested_start=requested_start, requested_end=requested_end,
                covered_start=None, covered_end=None, requested_calendar_days=0,
                covered_calendar_days=0, nutrition_days_with_data=0, metrics=(), providers=(),
            ))
            continue
        requested_days = (requested_end - requested_start).days + 1
        if requested_days > MAX_CONTEXT_HISTORY_DAYS or requested_end < history_start:
            status = "unavailable"
            covered_start = covered_end = None
            covered_days = 0
            aggregate = None
        else:
            covered_start = max(requested_start, history_start)
            covered_end = requested_end
            covered_days = (covered_end - covered_start).days + 1
            status = "clipped" if covered_start != requested_start else "available"
            aggregate = _aggregate_range(rows, covered_start, covered_end, targets)
        id_start = covered_start or requested_start
        id_end = covered_end or requested_end
        windows.append(NutritionCheckInWindow(
            evidence_id=f"nutrition:window:{window_id}:{id_start.isoformat()}:{id_end.isoformat()}",
            window_id=window_id, status=status,
            requested_start=requested_start, requested_end=requested_end,
            covered_start=covered_start, covered_end=covered_end,
            requested_calendar_days=requested_days, covered_calendar_days=covered_days,
            nutrition_days_with_data=aggregate[1] if aggregate else 0,
            metrics=aggregate[2] if aggregate else (), providers=aggregate[3] if aggregate else (),
            target_days=aggregate[4] if aggregate else 0,
            target_calories_kcal=aggregate[5] if aggregate else None,
            calories_vs_target_kcal=aggregate[6] if aggregate else None,
        ))
    return tuple(windows)


def _check_in_window_plans(today: date, anchor: date | None) -> tuple[_CheckInWindowPlan, ...]:
    """Plan the shared calendar intervals for nutrition and scalar evidence."""
    plans: list[_CheckInWindowPlan] = []
    window_specs: tuple[tuple[int, NutritionWindowId, NutritionWindowId], ...] = (
        (7, "trailing_7", "previous_7"),
        (30, "trailing_30", "previous_30"),
    )
    for length, current_id, previous_id in window_specs:
        current_start: date | None = None
        previous_start: date | None = None
        previous_end: date | None = None
        try:
            current_start = today - timedelta(days=length - 1)
            previous_end = current_start - timedelta(days=1)
            previous_start = previous_end - timedelta(days=length - 1)
        except OverflowError:
            current_start = previous_start = previous_end = None
        plans.append(_CheckInWindowPlan(current_id, current_start, today))
        plans.append(_CheckInWindowPlan(previous_id, previous_start, previous_end))

    if anchor is None:
        return tuple(plans)
    if anchor > today:
        plans.extend((
            _CheckInWindowPlan("since_previous", None, None, "invalid_anchor"),
            _CheckInWindowPlan("previous_since_previous", None, None, "invalid_anchor"),
        ))
    elif anchor == today:
        plans.extend((
            _CheckInWindowPlan("since_previous", None, None, "no_new_days"),
            _CheckInWindowPlan("previous_since_previous", None, None, "no_new_days"),
        ))
    else:
        current_start = None
        previous_start = None
        previous_end = None
        try:
            current_start = anchor + timedelta(days=1)
            previous_end = anchor
            previous_start = previous_end - timedelta(days=(today - current_start).days)
        except OverflowError:
            current_start = previous_start = previous_end = None
        plans.extend((
            _CheckInWindowPlan("since_previous", current_start, today),
            _CheckInWindowPlan("previous_since_previous", previous_start, previous_end),
        ))
    return tuple(plans)


def _scalar_check_in_windows(
    values: Mapping[date, Decimal | None], history_start: date, today: date, *, domain: Literal["weight", "activity"],
    unit: Literal["kg", "kcal"], provider_by_day: Mapping[date, str], anchor: date | None,
) -> tuple[ScalarCheckInWindow, ...]:
    windows: list[ScalarCheckInWindow] = []
    for plan in _check_in_window_plans(today, anchor):
        requested_start = plan.requested_start
        requested_end = plan.requested_end
        if plan.unavailable_status is not None or requested_start is None or requested_end is None:
            label_day = today
            windows.append(ScalarCheckInWindow(
                evidence_id=f"{domain}:window:{plan.window_id}:{label_day.isoformat()}:{label_day.isoformat()}",
                window_id=plan.window_id, status=plan.unavailable_status or "unavailable",
                requested_start=requested_start, requested_end=requested_end,
                covered_start=None, covered_end=None, requested_calendar_days=0,
                covered_calendar_days=0, measurement_count=0, unit=unit, providers=(),
                total=None, mean=None, minimum=None, maximum=None,
            ))
            continue
        requested_days = (requested_end - requested_start).days + 1
        if requested_days > MAX_CONTEXT_HISTORY_DAYS or requested_end < history_start:
            covered_start = covered_end = None
            covered_days = 0
            status = "unavailable"
            aggregate = None
        else:
            covered_start = max(requested_start, history_start)
            covered_end = requested_end
            covered_days = (covered_end - covered_start).days + 1
            status = "clipped" if covered_start != requested_start else "available"
            aggregate = _aggregate_scalar_range(values, covered_start, covered_end, provider_by_day)
        id_start = covered_start or requested_start
        id_end = covered_end or requested_end
        count, providers, total, mean, minimum, maximum = aggregate or (0, (), None, None, None, None)
        windows.append(ScalarCheckInWindow(
            evidence_id=f"{domain}:window:{plan.window_id}:{id_start.isoformat()}:{id_end.isoformat()}",
            window_id=plan.window_id, status=status,
            requested_start=requested_start, requested_end=requested_end,
            covered_start=covered_start, covered_end=covered_end,
            requested_calendar_days=requested_days, covered_calendar_days=covered_days,
            measurement_count=count, unit=unit, providers=providers,
            total=total, mean=mean, minimum=minimum, maximum=maximum,
        ))
    return tuple(windows)


def _summary_ranges(start: date, today: date) -> tuple[tuple[str, date, date], ...]:
    monthly_start = max(start, date(today.year - MONTHLY_HISTORY_YEARS, today.month, 1))
    groups: list[tuple[str, date, date]] = []
    cursor = start
    while cursor <= today:
        granularity = "month" if cursor >= monthly_start else "year"
        period_start = _period_start(cursor, granularity)
        period_end = min(_period_end(period_start, granularity), today)
        if granularity == "year" and period_end >= monthly_start:
            period_end = monthly_start - timedelta(days=1)
        groups.append((granularity, max(period_start, start), period_end))
        cursor = period_end + timedelta(days=1)
    return tuple(groups)


def _recent_scalar(
    values: Mapping[date, Decimal | None], today: date, *, domain: str, provider_by_day: Mapping[date, str] | None = None,
) -> tuple[ScalarDailyPoint, ...]:
    start = today - timedelta(days=RECENT_DETAIL_DAYS - 1)
    return tuple(
        ScalarDailyPoint(
            evidence_id=f"{domain}:day:{(start + timedelta(days=offset)).isoformat()}",
            date=start + timedelta(days=offset), value=values.get(start + timedelta(days=offset)),
            provider_key=(provider_by_day or {}).get(start + timedelta(days=offset)),
        )
        for offset in range(RECENT_DETAIL_DAYS)
    )


def _aggregate_scalar_history(
    values: Mapping[date, Decimal | None], start: date, today: date, *, domain: str, provider_by_day: Mapping[date, str] | None = None,
) -> tuple[ScalarHistoryAggregate, ...]:
    result = []
    for granularity, period_start, period_end in _summary_ranges(start, today):
        count, providers, total, mean, minimum, maximum = _aggregate_scalar_range(
            values, period_start, period_end, provider_by_day or {},
        )
        result.append(ScalarHistoryAggregate(
            evidence_id=f"{domain}:{granularity}:{period_start.isoformat()}:{period_end.isoformat()}",
            granularity=granularity, start=period_start, end=period_end,
            measurement_count=count, providers=providers,
            total=total, mean=mean, minimum=minimum, maximum=maximum,
        ))
    return tuple(result)


def _aggregate_scalar_range(
    values: Mapping[date, Decimal | None], start: date, end: date,
    provider_by_day: Mapping[date, str],
) -> tuple[int, tuple[ProviderCoverage, ...], Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    current = [values.get(start + timedelta(days=offset)) for offset in range((end - start).days + 1)]
    present = [value for value in current if value is not None]
    provider_counts: dict[str, int] = defaultdict(int)
    for offset, value in enumerate(current):
        provider = provider_by_day.get(start + timedelta(days=offset))
        if value is not None and provider is not None:
            provider_counts[provider] += 1
    total = sum(present, Decimal()) if present else None
    return (
        len(present),
        tuple(ProviderCoverage(provider_key=provider, days_with_data=count)
              for provider, count in sorted(provider_counts.items())),
        total,
        total / len(present) if present and total is not None else None,
        min(present) if present else None,
        max(present) if present else None,
    )


def _provider_coverage(
    rows: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]],
) -> tuple[ProviderCoverage, ...]:
    counts: dict[str, int] = defaultdict(int)
    for provider, values, _ in rows.values():
        if provider is not None and any(value is not None for value in values.values()):
            counts[provider] += 1
    return tuple(ProviderCoverage(provider_key=key, days_with_data=count) for key, count in sorted(counts.items()))


def _target_for(targets: list[_Target], day: date) -> _Target | None:
    return next((target for target in reversed(targets)
                 if target.valid_from <= day and (target.valid_to is None or day < target.valid_to)), None)


def _activity_candidate_filters(
    db: Session, user_id: UUID, provider_key: str, source_type: str,
) -> tuple[list[ColumnElement[bool]], str | None]:
    source_identifier: str | None = None
    filters: list[ColumnElement[bool]] = [HealthSample.source_type == source_type]
    if provider_key == "yazio":
        yazio_connection = db.scalar(select(YazioConnection).where(YazioConnection.user_id == user_id))
        if yazio_connection is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = yazio_connection.source_identifier
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "google_health":
        google_source_id = db.scalar(select(GoogleHealthConnection.id).where(
            GoogleHealthConnection.user_id == user_id,
            GoogleHealthConnection.state == "active",
        ))
        if google_source_id is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = str(google_source_id)
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "withings":
        withings_source_id = db.scalar(select(WithingsConnection.id).where(
            WithingsConnection.user_id == user_id,
            WithingsConnection.state == "active",
        ))
        if withings_source_id is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = str(withings_source_id)
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "analysis_demo":
        source_identifier = str(demo_source_instance_id(user_id))
        filters.append(HealthSample.source_identifier == source_identifier)
    return filters, source_identifier
