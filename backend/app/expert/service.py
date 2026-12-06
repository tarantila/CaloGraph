"""Bounded application reads shared by REST and future curated tool adapters.

No HTTP, model SDK, SQL supplied by callers, or alternate provider resolution.
Meal names are available only through the separately gated meal read. These
capabilities exclude profile data and outbound provider requests.
"""

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.activity import ACTIVE_ENERGY_METRIC, ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS
from app.analytics.activity_sources import activity_candidate_filters
from app.analytics.nutrition_analysis import AnalysisNutritionReadError, read_analysis_nutrition
from app.analytics.nutrition_micronutrients import (
    AnalysisMicronutrientReadError,
    read_analysis_micronutrients,
)
from app.analytics.provider_selection import (
    NutritionProviderUnavailable,
    resolve_nutrition_provider,
)
from app.analytics.scalar_selection import ScalarProviderSelectionError, resolve_scalar_provider
from app.analytics.verification import read_activity_verification
from app.analytics.weight_history import read_weight_history
from app.expert.context import _aggregate_range, _Target, _target_for
from app.expert.contracts import (
    NUTRITION_METRICS,
    ActivityHistoryDay,
    ActivityHistoryEvidence,
    ActivityHistoryPage,
    ActivityHistoryQuery,
    ComparePeriodEvidence,
    ComparePeriodsPage,
    ComparePeriodsQuery,
    MealEvidenceEntry,
    MealEvidencePage,
    MealEvidenceQuery,
    NutrientCoverageContributor,
    NutrientCoverageEvidence,
    NutrientCoveragePage,
    NutrientCoverageQuery,
    NutritionDay,
    NutritionDaysPage,
    NutritionDaysQuery,
    NutritionEvidence,
    NutritionValues,
    PeriodSummaryData,
    PeriodSummaryEvidence,
    PeriodSummaryMetric,
    PeriodSummaryPage,
    PeriodSummaryProvider,
    PeriodSummaryQuery,
    TargetHistoryEvidence,
    TargetHistoryPage,
    TargetHistoryQuery,
    WeightHistoryDay,
    WeightHistoryEvidence,
    WeightHistoryPage,
    WeightHistoryQuery,
)
from app.micronutrients import MICRONUTRIENT_BY_METRIC
from app.models import NutritionTarget, User
from app.provider_preferences import ACTIVITY_ENERGY_DATA_AREA
from app.weight import WEIGHT_PROVIDER_SOURCE_TYPE_GROUPS


class ExpertAccessDenied(PermissionError):
    """The server-bound owner is no longer active."""


class WeightHistoryProviderUnavailable(RuntimeError):
    """No canonical weight provider is selected for this account."""


class WeightHistoryReadInvalid(RuntimeError):
    """The canonical reader returned malformed rows or provenance."""


class ActivityHistoryProviderUnavailable(RuntimeError):
    """No canonical activity provider is selected for this account."""


class ActivityHistoryReadInvalid(RuntimeError):
    """The canonical activity reader returned malformed rows or provenance."""


class MealEvidenceReadInvalid(RuntimeError):
    """The canonical reader returned malformed meal evidence or provenance."""


class NutrientCoverageReadInvalid(RuntimeError):
    """The canonical micronutrient reader returned malformed evidence."""


class PeriodSummaryReadInvalid(RuntimeError):
    """The canonical nutrition reader returned malformed summary evidence."""


class TargetHistoryReadInvalid(RuntimeError):
    """Stored target intervals or target measurements are malformed."""


class MealEvidenceCursorInvalid(ValueError):
    """The exclusive meal cursor is not present in the current live result."""


class NutritionExpertReader:
    """Bind the authenticated owner in the adapter, never in model arguments.

    Each call reads one live page. It is not an all-history snapshot, a
    check-in, a target evaluation, or a promise of cross-page consistency.
    """

    def __init__(self, db: Session, *, owner: User) -> None:
        self._db = db
        self._owner = owner

    def get_nutrition_days(self, query: NutritionDaysQuery) -> NutritionDaysPage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        selection = resolve_nutrition_provider(
            self._db, user_id=self._owner.id, include_analysis_demo=True,
        )
        if selection is None:
            raise NutritionProviderUnavailable("no readable nutrition provider")
        start = query.start if query.after is None else query.after + timedelta(days=1)
        # Subtract before adding so date.max with a short final page is safe.
        end = start + timedelta(days=min(query.page_size - 1, (query.end - start).days))
        canonical = read_analysis_nutrition(
            self._db, user_id=self._owner.id, selection=selection,
            start=start, end=end, include_meals=False,
        )
        days: list[NutritionDay] = []
        evidence: list[NutritionEvidence] = []
        for day in canonical.days:
            values = NutritionValues.model_validate({
                metric: getattr(day, metric) for metric in NUTRITION_METRICS
            })
            days.append(NutritionDay(date=day.date, provider_key=day.provider_key, values=values))
            if day.provider_key is None:
                continue
            for metric in NUTRITION_METRICS:
                value = getattr(values, metric)
                if value is not None:
                    evidence.append(NutritionEvidence(
                        id=f"nutrition:{day.date.isoformat()}:{metric}",
                        date=day.date, provider_key=day.provider_key, metric=metric,
                        value=value, unit="kcal" if metric == "dietary_energy_kcal" else "g",
                    ))
        return NutritionDaysPage(
            start=query.start, end=query.end, timezone=self._owner.timezone,
            days=tuple(days), evidence=tuple(evidence),
            next_after=end if end < query.end else None,
        )

    def get_period_summary(self, query: PeriodSummaryQuery) -> PeriodSummaryPage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        selection = resolve_nutrition_provider(
            self._db, user_id=self._owner.id, include_analysis_demo=True,
        )
        if selection is None:
            raise NutritionProviderUnavailable("no readable nutrition provider")
        try:
            canonical = read_analysis_nutrition(
                self._db, user_id=self._owner.id, selection=selection,
                start=query.start, end=query.end, include_meals=False,
            )
        except AnalysisNutritionReadError as exc:
            raise PeriodSummaryReadInvalid("canonical nutrition summary is invalid") from exc

        calendar_days = (query.end - query.start).days + 1
        canonical_days = getattr(canonical, "days", None)
        selected_provider = getattr(canonical, "selected_provider", None)
        if (
            getattr(canonical, "start_date", None) != query.start
            or getattr(canonical, "end_date", None) != query.end
            or type(getattr(canonical, "period_days", None)) is not int
            or canonical.period_days != calendar_days
            or not isinstance(canonical_days, (tuple, list))
            or len(canonical_days) != calendar_days
            or getattr(selected_provider, "provider_key", None) != selection.provider_key
        ):
            raise PeriodSummaryReadInvalid("canonical nutrition summary period is invalid")
        allowed_providers = {
            provider_key for provider_key, _ in (
                selection.provider_sources or ((selection.provider_key, selection.source_instance_id),)
            )
        }
        expected_dates = tuple(query.start + timedelta(days=offset) for offset in range(calendar_days))
        raw_days: dict[date, tuple[str | None, dict[str, Decimal | None], tuple[str, ...]]] = {}
        for day, expected_date in zip(canonical_days, expected_dates, strict=True):
            if (
                type(getattr(day, "date", None)) is not date
                or getattr(day, "date", None) != expected_date
                or any(not hasattr(day, metric) for metric in NUTRITION_METRICS)
                or (getattr(day, "provider_key", None) is not None and (
                    type(day.provider_key) is not str or day.provider_key not in allowed_providers
                ))
            ):
                raise PeriodSummaryReadInvalid("canonical nutrition summary day is invalid")
            values: dict[str, Decimal | None] = {}
            for metric in NUTRITION_METRICS:
                value = getattr(day, metric)
                if value is not None and (not isinstance(value, Decimal) or not value.is_finite()):
                    raise PeriodSummaryReadInvalid("canonical nutrition summary value is invalid")
                values[metric] = value
            provider_key = getattr(day, "provider_key", None)
            if provider_key is None and any(value is not None for value in values.values()):
                raise PeriodSummaryReadInvalid("canonical nutrition summary has values without a provider")
            raw_days[expected_date] = (provider_key, values, ())

        try:
            _calendar_count, nutrition_days, aggregates, providers, *_ = _aggregate_range(
                raw_days, query.start, query.end, [],
            )
            metric_results = tuple(PeriodSummaryMetric(
                metric=item.metric, count=item.count, total=item.total, mean=item.mean,
                unit="kcal" if item.metric == "dietary_energy_kcal" else "g",
            ) for item in aggregates)
            provider_results = tuple(PeriodSummaryProvider(
                provider_key=item.provider_key, days_with_data=item.days_with_data,
            ) for item in providers if item.days_with_data > 0)
            evidence = tuple(PeriodSummaryEvidence(
                id=f"nutrition:summary:{query.start.isoformat()}:{query.end.isoformat()}:{item.metric}",
                metric=item.metric, count=item.count, total=item.total, mean=item.mean, unit=item.unit,
            ) for item in metric_results)
            return PeriodSummaryPage(
                start=query.start, end=query.end, timezone=self._owner.timezone,
                calendar_days=calendar_days, nutrition_days_with_data=nutrition_days,
                metrics=metric_results, providers=provider_results, evidence=evidence,
            )
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise PeriodSummaryReadInvalid("canonical nutrition summary aggregate is invalid") from exc

    def compare_periods(self, query: ComparePeriodsQuery) -> ComparePeriodsPage:
        """Compare two live bounded summaries using recorded-day means only."""
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        baseline_page = self.get_period_summary(PeriodSummaryQuery(
            start=query.baseline_start, end=query.baseline_end,
        ))
        comparison_page = self.get_period_summary(PeriodSummaryQuery(
            start=query.comparison_start, end=query.comparison_end,
        ))
        try:
            def summary_data(page: PeriodSummaryPage) -> PeriodSummaryData:
                return PeriodSummaryData(
                    start=page.start, end=page.end, timezone=page.timezone,
                    calendar_days=page.calendar_days,
                    nutrition_days_with_data=page.nutrition_days_with_data,
                    metrics=page.metrics, providers=page.providers,
                )

            baseline = summary_data(baseline_page)
            comparison = summary_data(comparison_page)
            evidence = tuple(ComparePeriodEvidence(
                id=(
                    f"nutrition:compare:{query.baseline_start}:{query.baseline_end}:"
                    f"{query.comparison_start}:{query.comparison_end}:{metric}"
                ),
                metric=metric,
                unit=baseline_metric.unit,
                baseline=baseline_metric,
                comparison=comparison_metric,
                mean_difference=(
                    comparison_metric.mean - baseline_metric.mean
                    if comparison_metric.mean is not None and baseline_metric.mean is not None else None
                ),
            ) for metric, baseline_metric, comparison_metric in zip(
                NUTRITION_METRICS, baseline.metrics, comparison.metrics, strict=True,
            ))
            return ComparePeriodsPage(
                start=query.baseline_start, end=query.comparison_end,
                timezone=self._owner.timezone, baseline=baseline, comparison=comparison,
                evidence=evidence,
            )
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise PeriodSummaryReadInvalid("canonical nutrition comparison is invalid") from exc

    def get_meal_evidence(self, query: MealEvidenceQuery) -> MealEvidencePage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        selection = resolve_nutrition_provider(
            self._db, user_id=self._owner.id, include_analysis_demo=True,
        )
        if selection is None:
            raise NutritionProviderUnavailable("no readable nutrition provider")
        try:
            canonical = read_analysis_nutrition(
                self._db, user_id=self._owner.id, selection=selection,
                start=query.date, end=query.date, include_meals=True,
            )
        except AnalysisNutritionReadError as exc:
            raise MealEvidenceReadInvalid("canonical meal read is invalid") from exc
        if (
            canonical.start_date != query.date or canonical.end_date != query.date
            or len(canonical.days) != 1 or canonical.days[0].date != query.date
        ):
            raise MealEvidenceReadInvalid("canonical day shape is invalid")
        day = canonical.days[0]
        allowed_sources = set(selection.provider_sources or ((selection.provider_key, selection.source_instance_id),))
        if day.provider_key is not None and not any(provider == day.provider_key for provider, _ in allowed_sources):
            raise MealEvidenceReadInvalid("canonical day provenance is invalid")
        rows = list(day.meals)
        seen: set[UUID] = set()
        for row in rows:
            if (
                type(row.event_id) is not UUID or row.event_id in seen
                or type(row.local_date) is not date or row.local_date != query.date
                or row.provider_key != day.provider_key or row.provider_key is None
                or not isinstance(row.display_name, str) or not row.display_name.strip()
                or len(row.display_name) > 512
                or len(row.provider_key) > 64
                or (row.meal_type is not None and len(row.meal_type) > 32)
                or (row.local_time is not None and len(row.local_time) != 5)
                or (row.serving_unit is not None and len(row.serving_unit) > 32)
            ):
                raise MealEvidenceReadInvalid("canonical meal row is invalid")
            seen.add(row.event_id)
            for value in (
                row.serving_amount, row.dietary_energy_kcal, row.protein_g,
                row.carbohydrates_g, row.fat_g, row.fiber_g, row.sugar_g,
                row.saturated_fat_g,
            ):
                if value is not None and (not isinstance(value, Decimal) or not value.is_finite()):
                    raise MealEvidenceReadInvalid("canonical meal measurement is invalid")
            if row.serving_amount is not None and row.serving_amount < 0:
                raise MealEvidenceReadInvalid("canonical serving amount is invalid")
        rows.sort(key=lambda item: item.event_id.int)
        if query.after is not None:
            cursor_index = next((index for index, row in enumerate(rows) if row.event_id == query.after), None)
            if cursor_index is None:
                raise MealEvidenceCursorInvalid("meal cursor is not in the live result")
            rows = rows[cursor_index + 1:]
        selected = rows[:query.page_size]
        next_after = selected[-1].event_id if len(rows) > query.page_size else None
        meals = tuple(MealEvidenceEntry(
            id=f"nutrition:meal:{query.date.isoformat()}:{row.event_id}",
            event_id=row.event_id, date=row.local_date, provider_key=row.provider_key,
            display_name=row.display_name, meal_type=row.meal_type, local_time=row.local_time,
            serving_amount=row.serving_amount, serving_unit=row.serving_unit,
            dietary_energy_kcal=row.dietary_energy_kcal, protein_g=row.protein_g,
            carbohydrates_g=row.carbohydrates_g, fat_g=row.fat_g, fiber_g=row.fiber_g,
            sugar_g=row.sugar_g, saturated_fat_g=row.saturated_fat_g,
        ) for row in selected)
        return MealEvidencePage(
            date=query.date, timezone=self._owner.timezone,
            provider_key=day.provider_key, meals=meals, next_after=next_after,
        )

    def get_nutrient_coverage(self, query: NutrientCoverageQuery) -> NutrientCoveragePage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        selection = resolve_nutrition_provider(
            self._db, user_id=self._owner.id, include_analysis_demo=True,
        )
        if selection is None:
            raise NutritionProviderUnavailable("no readable nutrition provider")
        try:
            canonical = read_analysis_micronutrients(
                self._db, user_id=self._owner.id, selection=selection,
                start=query.start, end=query.end, metric_key=query.metric_key,
            )
        except AnalysisMicronutrientReadError as exc:
            raise NutrientCoverageReadInvalid("canonical micronutrient read is invalid") from exc

        definition = MICRONUTRIENT_BY_METRIC[query.metric_key]
        calendar_days = (query.end - query.start).days + 1
        if (
            canonical.start_date != query.start or canonical.end_date != query.end
            or canonical.period_days != calendar_days
            or canonical.selected_provider.provider_key != selection.provider_key
            or len(canonical.metrics) != 1 or len(canonical.series) != calendar_days
        ):
            raise NutrientCoverageReadInvalid("canonical micronutrient period is invalid")
        metric = canonical.metrics[0]
        if (
            metric.metric_key != query.metric_key or metric.unit != definition.unit
            or metric.label != definition.label
        ):
            raise NutrientCoverageReadInvalid("canonical micronutrient metric is invalid")

        allowed_providers = {provider_key for provider_key, _ in (
            selection.provider_sources or ((selection.provider_key, selection.source_instance_id),)
        )}
        expected_dates = tuple(query.start + timedelta(days=offset) for offset in range(calendar_days))
        total = Decimal(0)
        days_with_data = 0
        nutrition_days_with_data = 0
        contributor_days: dict[str, int] = {}
        for day, expected_date in zip(canonical.series, expected_dates, strict=True):
            if (
                type(day.date) is not date or day.date != expected_date
                or (day.provider_key is not None and (
                    type(day.provider_key) is not str or day.provider_key not in allowed_providers
                ))
                or (day.provider_key is None and day.value is not None)
                or (day.value is not None and (not isinstance(day.value, Decimal) or not day.value.is_finite()))
            ):
                raise NutrientCoverageReadInvalid("canonical micronutrient series is invalid")
            if day.provider_key is not None:
                nutrition_days_with_data += 1
            if day.value is not None:
                days_with_data += 1
                total += day.value
                assert day.provider_key is not None
                contributor_days[day.provider_key] = contributor_days.get(day.provider_key, 0) + 1

        canonical_contributors = [
            (item.provider_key, item.days_with_data) for item in metric.contributors
        ]
        if (
            type(metric.days_with_data) is not int
            or metric.days_with_data != days_with_data
            or metric.total != (total if days_with_data else None)
            or (metric.total is not None and (
                not isinstance(metric.total, Decimal) or not metric.total.is_finite()
            ))
            or len(canonical_contributors) != len(contributor_days)
            or dict(canonical_contributors) != contributor_days
            or any(
                type(provider) is not str or provider not in allowed_providers
                or type(count) is not int or count < 1
                for provider, count in canonical_contributors
            )
        ):
            raise NutrientCoverageReadInvalid("canonical micronutrient aggregate is invalid")

        evidence = NutrientCoverageEvidence(
            id=f"nutrition:nutrient:{query.start.isoformat()}:{query.end.isoformat()}:{query.metric_key}",
            metric=query.metric_key, label=definition.label, unit=definition.unit,
            total=total if days_with_data else None,
            days_with_data=days_with_data,
            nutrition_days_with_data=nutrition_days_with_data,
            calendar_days=calendar_days,
            coverage_percent=(
                Decimal(days_with_data) * Decimal(100) / Decimal(nutrition_days_with_data)
                if nutrition_days_with_data else None
            ),
            mean_recorded=total / Decimal(days_with_data) if days_with_data else None,
            contributors=tuple(
                NutrientCoverageContributor(provider_key=provider, days_with_data=count)
                for provider, count in sorted(contributor_days.items())
            ),
        )
        return NutrientCoveragePage(
            start=query.start, end=query.end, timezone=self._owner.timezone, evidence=(evidence,),
        )

    def get_weight_history(self, query: WeightHistoryQuery) -> WeightHistoryPage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        start = query.start if query.after is None else query.after + timedelta(days=1)
        end = start + timedelta(days=min(query.page_size - 1, (query.end - start).days))
        canonical = read_weight_history(
            self._db, user_id=self._owner.id, start=start, end=end,
        )
        if canonical.selected_provider is None:
            raise WeightHistoryProviderUnavailable("no readable weight provider")

        known_providers = set(WEIGHT_PROVIDER_SOURCE_TYPE_GROUPS)
        if canonical.selected_provider not in known_providers:
            raise WeightHistoryReadInvalid("unknown selected weight provider")
        values_by_day: dict[date, Decimal] = {}
        for point_date, point_value in canonical.points:
            if (
                type(point_date) is not date or point_date < start or point_date > end or point_date in values_by_day
                or not isinstance(point_value, Decimal) or not point_value.is_finite()
            ):
                raise WeightHistoryReadInvalid("invalid canonical weight point")
            values_by_day[point_date] = point_value
        providers_by_day: dict[date, str] = {}
        for provider_date, provider_key in canonical.providers:
            if (
                type(provider_date) is not date or provider_date < start or provider_date > end or provider_date in providers_by_day
                or provider_key not in known_providers
            ):
                raise WeightHistoryReadInvalid("invalid canonical weight provenance")
            providers_by_day[provider_date] = provider_key
        if set(values_by_day) != set(providers_by_day):
            raise WeightHistoryReadInvalid("weight points lack matching provenance")

        days: list[WeightHistoryDay] = []
        evidence: list[WeightHistoryEvidence] = []
        for offset in range((end - start).days + 1):
            current_day = start + timedelta(days=offset)
            day_value = values_by_day.get(current_day)
            day_provider = providers_by_day.get(current_day)
            days.append(WeightHistoryDay(
                date=current_day, value_kg=day_value, provider_key=day_provider,
            ))
            if day_value is not None and day_provider is not None:
                evidence.append(WeightHistoryEvidence(
                    id=f"weight:{current_day.isoformat()}:weight_kg", date=current_day,
                    provider_key=day_provider, value=day_value,
                ))
        return WeightHistoryPage(
            start=query.start, end=query.end, timezone=self._owner.timezone,
            selected_provider=canonical.selected_provider, days=tuple(days),
            evidence=tuple(evidence), next_after=end if end < query.end else None,
        )

    def get_activity_history(self, query: ActivityHistoryQuery) -> ActivityHistoryPage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        selection = resolve_scalar_provider(
            self._db, user_id=self._owner.id, data_area=ACTIVITY_ENERGY_DATA_AREA,
            source_types=ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS,
        )
        if selection is None:
            raise ActivityHistoryProviderUnavailable("no readable activity provider")
        try:
            _, source_identifier = activity_candidate_filters(
                self._db, self._owner.id, selection.provider_key, selection.source_type,
            )
        except Exception as exc:
            raise ActivityHistoryReadInvalid("selected activity source is unavailable") from exc

        start = query.start if query.after is None else query.after + timedelta(days=1)
        end = start + timedelta(days=min(query.page_size - 1, (query.end - start).days))
        try:
            canonical = read_activity_verification(
                self._db, user_id=self._owner.id, start=start, end=end, view="canonical",
                canonical_source_identifier=source_identifier,
            )
        except ScalarProviderSelectionError:
            raise
        except Exception as exc:
            raise ActivityHistoryReadInvalid("canonical activity read failed") from exc
        expected_count = (end - start).days + 1
        expected_dates = tuple(start + timedelta(days=offset) for offset in range(expected_count))
        if (
            canonical.start_date != start or canonical.end_date != end or canonical.view != "canonical"
            or len(canonical.days) != expected_count
        ):
            raise ActivityHistoryReadInvalid("canonical activity period is invalid")
        days: list[ActivityHistoryDay] = []
        evidence: list[ActivityHistoryEvidence] = []
        for row, expected_date in zip(canonical.days, expected_dates, strict=True):
            record = row.canonical
            if type(row.date) is not date or row.date != expected_date or row.providers:
                raise ActivityHistoryReadInvalid("canonical activity dates are invalid")
            if record is None:
                raise ActivityHistoryReadInvalid("canonical activity provider is missing")
            if (
                record.provider_key != selection.provider_key
                or not isinstance(record.source_types, list)
            ):
                raise ActivityHistoryReadInvalid("canonical activity provenance changed")
            if record.status == "unavailable":
                raise ActivityHistoryReadInvalid("canonical activity provider is unavailable")
            value = record.active_energy_kcal
            if record.status == "no_data":
                if (
                    value is not None or type(record.record_count) is not int
                    or record.record_count != 0 or record.source_types
                ):
                    raise ActivityHistoryReadInvalid("empty canonical activity record is malformed")
                days.append(ActivityHistoryDay(date=expected_date, active_energy_kcal=None, provider_key=None))
                continue
            if (
                record.status != "available" or not isinstance(value, Decimal) or not value.is_finite()
                or type(record.record_count) is not int or record.record_count <= 0
                or record.source_types != [selection.source_type]
            ):
                raise ActivityHistoryReadInvalid("canonical activity measurement is malformed")
            days.append(ActivityHistoryDay(
                date=expected_date, active_energy_kcal=value, provider_key=selection.provider_key,
            ))
            evidence.append(ActivityHistoryEvidence(
                id=f"activity:{expected_date.isoformat()}:{ACTIVE_ENERGY_METRIC}",
                date=expected_date, provider_key=selection.provider_key, value=value,
            ))
        return ActivityHistoryPage(
            start=query.start, end=query.end, timezone=self._owner.timezone,
            selected_provider=selection.provider_key, days=tuple(days), evidence=tuple(evidence),
            next_after=end if end < query.end else None,
        )

    def get_target_history(self, query: TargetHistoryQuery) -> TargetHistoryPage:
        if not self._owner.is_active:
            raise ExpertAccessDenied("account is inactive")
        start = query.start if query.after is None else query.after + timedelta(days=1)
        end = start + timedelta(days=min(query.page_size - 1, (query.end - start).days))

        # Find at most one canonical winning interval start per requested day.
        # This handles overlapping legacy intervals (an older long interval can
        # become effective again after a newer short interval expires) without
        # loading all account history. No activity, water, or target-weight
        # columns are selected.
        winning_starts = [
            select(func.max(NutritionTarget.valid_from)).where(
                NutritionTarget.user_id == self._owner.id,
                NutritionTarget.valid_from <= start + timedelta(days=offset),
                or_(
                    NutritionTarget.valid_to.is_(None),
                    NutritionTarget.valid_to > start + timedelta(days=offset),
                ),
            ).scalar_subquery()
            for offset in range((end - start).days + 1)
        ]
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
            or_(*(NutritionTarget.valid_from == winner for winner in winning_starts)),
        ).order_by(NutritionTarget.valid_from)))
        targets: list[_Target] = []
        for row in rows:
            if (
                type(row.valid_from) is not date
                or (row.valid_to is not None and type(row.valid_to) is not date)
                or (row.valid_to is not None and row.valid_to <= row.valid_from)
            ):
                raise TargetHistoryReadInvalid("target interval is malformed")
            values = (
                row.calories_kcal, row.maintenance_kcal, row.protein_g,
                row.carbs_g, row.fat_g, row.fiber_g,
            )
            if any(value is not None and (not isinstance(value, Decimal) or not value.is_finite()) for value in values):
                raise TargetHistoryReadInvalid("target measurement is malformed")
            if row.calories_kcal is None or row.protein_g is None:
                raise TargetHistoryReadInvalid("required target measurement is missing")
            if (
                row.calories_kcal <= 0
                or (row.maintenance_kcal is not None and row.maintenance_kcal <= 0)
                or row.protein_g < 0
                or any(value is not None and value < 0 for value in (row.carbs_g, row.fat_g, row.fiber_g))
            ):
                raise TargetHistoryReadInvalid("target measurement is inconsistent")
            targets.append(_Target(row.valid_from, row.valid_to, *values))

        days = []
        evidence = []
        for offset in range((end - start).days + 1):
            current_day = start + timedelta(days=offset)
            target = _target_for(targets, current_day)
            evidence_id = None
            if target is not None:
                evidence_id = f"targets:{current_day.isoformat()}:base"
                evidence.append(TargetHistoryEvidence(
                    id=evidence_id, date=current_day, valid_from=target.valid_from, valid_to=target.valid_to,
                    calories_kcal=target.calories_kcal, maintenance_kcal=target.maintenance_kcal,
                    protein_g=target.protein_g, carbs_g=target.carbs_g,
                    fat_g=target.fat_g, fiber_g=target.fiber_g,
                ))
            days.append({"date": current_day, "evidence_id": evidence_id})
        return TargetHistoryPage(
            start=start, end=end, timezone=self._owner.timezone,
            days=tuple(days), evidence=tuple(evidence),
            next_after=end if end < query.end else None,
        )
