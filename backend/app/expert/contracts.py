"""Transport-neutral contracts; calendar dates refer to the owner's local days."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.micronutrients import MICRONUTRIENTS

MAX_NUTRITION_RANGE_DAYS = 365
MAX_NUTRITION_PAGE_DAYS = 31
MAX_WEIGHT_RANGE_DAYS = 365
MAX_WEIGHT_PAGE_DAYS = 31
MAX_ACTIVITY_RANGE_DAYS = 365
MAX_ACTIVITY_PAGE_DAYS = 31
MAX_TARGET_RANGE_DAYS = 365
MAX_TARGET_PAGE_DAYS = 31
NutritionMetric = Literal[
    "dietary_energy_kcal", "protein_g", "carbohydrates_g", "fat_g",
    "fiber_g", "sugar_g", "saturated_fat_g",
]
NUTRITION_METRICS: tuple[NutritionMetric, ...] = (
    "dietary_energy_kcal", "protein_g", "carbohydrates_g", "fat_g",
    "fiber_g", "sugar_g", "saturated_fat_g",
)
Measurement = Annotated[Decimal, Field(allow_inf_nan=False)]
CalendarDate = date


class ExpertContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class NutritionDaysQuery(ExpertContract):
    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")
    page_size: int = Field(default=31, ge=1, le=MAX_NUTRITION_PAGE_DAYS)
    after: date | None = Field(
        default=None,
        description="Exclusive calendar-date cursor from next_after; retain start and end.",
    )

    @model_validator(mode="after")
    def bounded_range(self) -> NutritionDaysQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_NUTRITION_RANGE_DAYS:
            raise ValueError("nutrition date range must contain 1 to 365 days")
        if self.after is not None and not self.start <= self.after < self.end:
            raise ValueError("cursor must lie inside the range and precede its end")
        return self


class PeriodSummaryQuery(ExpertContract):
    """One bounded inclusive account-local period summary."""

    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")

    @model_validator(mode="after")
    def bounded_range(self) -> PeriodSummaryQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_NUTRITION_RANGE_DAYS:
            raise ValueError("nutrition date range must contain 1 to 365 days")
        return self


class ComparePeriodsQuery(ExpertContract):
    """Two bounded, chronological, non-overlapping account-local periods."""

    baseline_start: date = Field(description="Inclusive first baseline account-local date.")
    baseline_end: date = Field(description="Inclusive last baseline account-local date.")
    comparison_start: date = Field(description="Inclusive first comparison account-local date.")
    comparison_end: date = Field(description="Inclusive last comparison account-local date.")

    @model_validator(mode="after")
    def bounded_chronological_periods(self) -> ComparePeriodsQuery:
        for start, end in (
            (self.baseline_start, self.baseline_end),
            (self.comparison_start, self.comparison_end),
        ):
            if start > end or (end - start).days >= MAX_NUTRITION_RANGE_DAYS:
                raise ValueError("each nutrition period must contain 1 to 365 days")
        if self.baseline_end >= self.comparison_start:
            raise ValueError("baseline period must precede comparison period")
        return self


class PeriodSummaryMetric(ExpertContract):
    metric: NutritionMetric
    count: int = Field(ge=0)
    total: Measurement | None = Field(repr=False)
    mean: Measurement | None = Field(repr=False)
    unit: Literal["kcal", "g"]

    @model_validator(mode="after")
    def consistent_empty_aggregate(self) -> PeriodSummaryMetric:
        if (self.count == 0) != (self.total is None and self.mean is None):
            raise ValueError("empty summary metrics must have null aggregates")
        if self.count > 0 and (self.total is None or self.mean is None):
            raise ValueError("recorded summary metrics require aggregates")
        if (self.metric == "dietary_energy_kcal") != (self.unit == "kcal"):
            raise ValueError("summary metric unit is invalid")
        return self


class PeriodSummaryEvidence(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this read.")
    metric: NutritionMetric
    count: int = Field(ge=0)
    total: Measurement | None = Field(repr=False)
    mean: Measurement | None = Field(repr=False)
    unit: Literal["kcal", "g"]


class PeriodSummaryProvider(ExpertContract):
    provider_key: str
    days_with_data: int = Field(ge=1)


class PeriodSummaryData(ExpertContract):
    """Validated summary facts shared by standalone and comparison reads."""

    start: date
    end: date
    timezone: str
    calendar_days: int = Field(ge=1, le=MAX_NUTRITION_RANGE_DAYS)
    nutrition_days_with_data: int = Field(ge=0, le=MAX_NUTRITION_RANGE_DAYS)
    metrics: tuple[PeriodSummaryMetric, ...] = Field(min_length=7, max_length=7)
    providers: tuple[PeriodSummaryProvider, ...] = Field(max_length=MAX_NUTRITION_RANGE_DAYS)

    @model_validator(mode="after")
    def bounded_summary_period(self) -> PeriodSummaryData:
        expected_days = (self.end - self.start).days + 1
        if self.calendar_days != expected_days or not 1 <= expected_days <= MAX_NUTRITION_RANGE_DAYS:
            raise ValueError("summary calendar period is invalid")
        provider_keys = tuple(item.provider_key for item in self.providers)
        provider_days = sum(item.days_with_data for item in self.providers)
        if (
            len(set(provider_keys)) != len(provider_keys)
            or not self.nutrition_days_with_data <= provider_days <= self.calendar_days
            or any(item.count > self.nutrition_days_with_data for item in self.metrics)
        ):
            raise ValueError("summary coverage counts are invalid")
        if tuple(item.metric for item in self.metrics) != NUTRITION_METRICS:
            raise ValueError("summary metrics are invalid")
        return self


class PeriodSummaryPage(PeriodSummaryData):
    evidence: tuple[PeriodSummaryEvidence, ...] = Field(min_length=7, max_length=7, repr=False)

    @model_validator(mode="after")
    def matching_evidence(self) -> PeriodSummaryPage:
        if tuple(item.metric for item in self.evidence) != NUTRITION_METRICS:
            raise ValueError("summary evidence is invalid")
        if any(
            evidence.id != f"nutrition:summary:{self.start.isoformat()}:{self.end.isoformat()}:{metric}"
            or (evidence.metric, evidence.count, evidence.total, evidence.mean, evidence.unit)
            != (metric, summary.count, summary.total, summary.mean, summary.unit)
            for metric, summary, evidence in zip(NUTRITION_METRICS, self.metrics, self.evidence, strict=True)
        ):
            raise ValueError("summary evidence does not match its metric")
        return self


class ComparePeriodEvidence(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this comparison read.")
    metric: NutritionMetric
    unit: Literal["kcal", "g"]
    baseline: PeriodSummaryMetric
    comparison: PeriodSummaryMetric
    mean_difference: Measurement | None = Field(repr=False)

    @model_validator(mode="after")
    def matching_metric_and_difference(self) -> ComparePeriodEvidence:
        if (
            self.baseline.metric != self.metric or self.comparison.metric != self.metric
            or self.baseline.unit != self.unit or self.comparison.unit != self.unit
            or ((self.metric == "dietary_energy_kcal") != (self.unit == "kcal"))
        ):
            raise ValueError("comparison evidence metric is inconsistent")
        expected = (
            self.comparison.mean - self.baseline.mean
            if self.comparison.mean is not None and self.baseline.mean is not None else None
        )
        if self.mean_difference != expected:
            raise ValueError("comparison evidence difference is inconsistent")
        return self


class ComparePeriodsPage(ExpertContract):
    start: date
    end: date
    timezone: str
    comparison_basis: Literal["recorded_day_mean"] = "recorded_day_mean"
    baseline: PeriodSummaryData
    comparison: PeriodSummaryData
    evidence: tuple[ComparePeriodEvidence, ...] = Field(min_length=7, max_length=7, repr=False)

    @model_validator(mode="after")
    def bounded_comparison_evidence(self) -> ComparePeriodsPage:
        if (
            self.baseline.start > self.baseline.end
            or self.comparison.start > self.comparison.end
            or (self.baseline.end - self.baseline.start).days >= MAX_NUTRITION_RANGE_DAYS
            or (self.comparison.end - self.comparison.start).days >= MAX_NUTRITION_RANGE_DAYS
            or self.baseline.end >= self.comparison.start
            or self.start != self.baseline.start or self.end != self.comparison.end
            or self.timezone != self.baseline.timezone or self.timezone != self.comparison.timezone
        ):
            raise ValueError("comparison period metadata is invalid")
        if tuple(item.metric for item in self.evidence) != NUTRITION_METRICS:
            raise ValueError("comparison evidence is invalid")
        for metric, baseline, comparison, evidence in zip(
            NUTRITION_METRICS, self.baseline.metrics, self.comparison.metrics, self.evidence, strict=True,
        ):
            expected_id = (
                f"nutrition:compare:{self.baseline.start}:{self.baseline.end}:"
                f"{self.comparison.start}:{self.comparison.end}:{metric}"
            )
            expected_difference = (
                comparison.mean - baseline.mean
                if comparison.mean is not None and baseline.mean is not None else None
            )
            if (
                evidence.id != expected_id or evidence.metric != metric
                or evidence.baseline != baseline or evidence.comparison != comparison
                or evidence.unit != baseline.unit or evidence.unit != comparison.unit
                or evidence.mean_difference != expected_difference
            ):
                raise ValueError("comparison evidence does not match its periods")
        return self


MICRONUTRIENT_METRICS = tuple(item.metric_type for item in MICRONUTRIENTS)


class NutrientCoverageQuery(ExpertContract):
    """One catalogued nutrient over a bounded account-local calendar range."""

    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")
    metric_key: str = Field(
        description="One canonical micronutrient metric key.",
        json_schema_extra={"enum": list(MICRONUTRIENT_METRICS)},
    )

    @field_validator("metric_key")
    @classmethod
    def catalogued_metric(cls, value: str) -> str:
        if value not in MICRONUTRIENT_METRICS:
            raise ValueError("metric_key must name a supported micronutrient")
        return value

    @model_validator(mode="after")
    def bounded_range(self) -> NutrientCoverageQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_NUTRITION_RANGE_DAYS:
            raise ValueError("nutrient date range must contain 1 to 365 days")
        return self


class NutrientCoverageContributor(ExpertContract):
    provider_key: str
    days_with_data: int = Field(ge=1)


class NutrientCoverageEvidence(ExpertContract):
    """Recorded-value coverage; it does not assess nutrient adequacy."""

    id: str = Field(max_length=100, description="Reference scoped to this read.")
    metric: str = Field(min_length=1, max_length=64)
    label: str | None = Field(default=None, max_length=128)
    unit: Literal["mg", "ug"]
    total: Measurement | None = Field(repr=False)
    days_with_data: int = Field(ge=0)
    nutrition_days_with_data: int = Field(ge=0)
    calendar_days: int = Field(ge=1)
    coverage_percent: Measurement | None = Field(repr=False)
    mean_recorded: Measurement | None = Field(repr=False)
    contributors: tuple[NutrientCoverageContributor, ...]


class NutrientCoveragePage(ExpertContract):
    start: date
    end: date
    timezone: str
    evidence: tuple[NutrientCoverageEvidence, ...] = Field(min_length=1, max_length=1, repr=False)

    @model_validator(mode="after")
    def bounded_evidence_period(self) -> NutrientCoveragePage:
        calendar_days = (self.end - self.start).days + 1
        record = self.evidence[0]
        if (
            calendar_days < 1 or calendar_days > MAX_NUTRITION_RANGE_DAYS
            or record.calendar_days != calendar_days
            or record.metric not in MICRONUTRIENT_METRICS
            or record.id != (
                f"nutrition:nutrient:{self.start.isoformat()}:{self.end.isoformat()}:{record.metric}"
            )
        ):
            raise ValueError("nutrient coverage evidence does not match its bounded period")
        return self


class NutritionValues(ExpertContract):
    """Every field is required; null is absent/unusable, never an imputed zero.

    JSON decimals are strings to retain canonical precision. Explicit zero is
    present evidence. Presence is not proof of a complete food diary.
    """

    dietary_energy_kcal: Measurement | None
    protein_g: Measurement | None
    carbohydrates_g: Measurement | None
    fat_g: Measurement | None
    fiber_g: Measurement | None
    sugar_g: Measurement | None
    saturated_fat_g: Measurement | None


class NutritionDay(ExpertContract):
    date: date
    provider_key: str | None = Field(description="Actual whole-day winner, or null.")
    values: NutritionValues = Field(repr=False)


class NutritionEvidence(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this read, not a durable snapshot ID.")
    date: date
    provider_key: str
    metric: NutritionMetric
    value: Measurement = Field(repr=False)
    unit: Literal["kcal", "g"]


class NutritionDaysPage(ExpertContract):
    start: date
    end: date
    timezone: str
    days: tuple[NutritionDay, ...] = Field(min_length=1, max_length=MAX_NUTRITION_PAGE_DAYS, repr=False)
    evidence: tuple[NutritionEvidence, ...] = Field(max_length=MAX_NUTRITION_PAGE_DAYS * 7, repr=False)
    next_after: date | None = Field(
        description="Null on the last page. Pagination is live, not a cross-request snapshot.",
    )


class WeightHistoryQuery(ExpertContract):
    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")
    page_size: int = Field(default=31, ge=1, le=MAX_WEIGHT_PAGE_DAYS)
    after: date | None = Field(
        default=None,
        description="Exclusive calendar-date cursor from next_after; retain start and end.",
    )

    @model_validator(mode="after")
    def bounded_range(self) -> WeightHistoryQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_WEIGHT_RANGE_DAYS:
            raise ValueError("weight date range must contain 1 to 365 days")
        if self.after is not None and not self.start <= self.after < self.end:
            raise ValueError("cursor must lie inside the range and precede its end")
        return self


class WeightHistoryDay(ExpertContract):
    date: date
    value_kg: Measurement | None = Field(repr=False)
    provider_key: str | None = Field(description="Actual daily winner, or null.")


class WeightHistoryEvidence(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this read, not a durable snapshot ID.")
    date: date
    provider_key: str
    metric: Literal["weight_kg"] = "weight_kg"
    value: Measurement = Field(repr=False)
    unit: Literal["kg"] = "kg"


class WeightHistoryPage(ExpertContract):
    start: date
    end: date
    timezone: str
    selected_provider: str | None = Field(description="Canonical selected provider, or null when none is available.")
    days: tuple[WeightHistoryDay, ...] = Field(min_length=1, max_length=MAX_WEIGHT_PAGE_DAYS, repr=False)
    evidence: tuple[WeightHistoryEvidence, ...] = Field(max_length=MAX_WEIGHT_PAGE_DAYS, repr=False)
    next_after: date | None = Field(
        description="Null on the last page. Pagination is live, not a cross-request snapshot.",
    )


class ActivityHistoryQuery(ExpertContract):
    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")
    page_size: int = Field(default=31, ge=1, le=MAX_ACTIVITY_PAGE_DAYS)
    after: date | None = Field(
        default=None,
        description="Exclusive calendar-date cursor from next_after; retain start and end.",
    )

    @model_validator(mode="after")
    def bounded_range(self) -> ActivityHistoryQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_ACTIVITY_RANGE_DAYS:
            raise ValueError("activity date range must contain 1 to 365 days")
        if self.after is not None and not self.start <= self.after < self.end:
            raise ValueError("cursor must lie inside the range and precede its end")
        return self


class ActivityHistoryDay(ExpertContract):
    date: date
    active_energy_kcal: Measurement | None = Field(repr=False)
    provider_key: str | None = Field(description="Actual selected provider for this day, or null.")


class ActivityHistoryEvidence(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this read, not a durable snapshot ID.")
    date: date
    provider_key: str
    metric: Literal["active_energy_kcal"] = "active_energy_kcal"
    value: Measurement = Field(repr=False)
    unit: Literal["kcal"] = "kcal"


class ActivityHistoryPage(ExpertContract):
    start: date
    end: date
    timezone: str
    selected_provider: str | None = Field(description="Canonical selected provider, or null when none is available.")
    days: tuple[ActivityHistoryDay, ...] = Field(min_length=1, max_length=MAX_ACTIVITY_PAGE_DAYS, repr=False)
    evidence: tuple[ActivityHistoryEvidence, ...] = Field(max_length=MAX_ACTIVITY_PAGE_DAYS, repr=False)
    next_after: date | None = Field(
        description="Null on the last page. Pagination is live, not a cross-request snapshot.",
    )


class TargetHistoryQuery(ExpertContract):
    """A bounded inclusive account-local range of historical base targets."""

    start: date = Field(description="Inclusive first account-local calendar date.")
    end: date = Field(description="Inclusive last date; at most 365 calendar days.")
    page_size: int = Field(default=31, ge=1, le=MAX_TARGET_PAGE_DAYS)
    after: date | None = Field(
        default=None,
        description="Exclusive calendar-date cursor from next_after; retain start and end.",
    )

    @model_validator(mode="after")
    def bounded_range(self) -> TargetHistoryQuery:
        if self.start > self.end or (self.end - self.start).days >= MAX_TARGET_RANGE_DAYS:
            raise ValueError("target date range must contain 1 to 365 days")
        if self.after is not None and not self.start <= self.after < self.end:
            raise ValueError("cursor must lie inside the range and precede its end")
        return self


class TargetHistoryEvidence(ExpertContract):
    """One day's effective base target and the interval that supplied it."""

    id: str = Field(max_length=100, description="Reference scoped to this read.")
    date: date
    valid_from: CalendarDate
    valid_to: CalendarDate | None
    calories_kcal: Measurement
    maintenance_kcal: Measurement | None
    protein_g: Measurement
    carbs_g: Measurement | None
    fat_g: Measurement | None
    fiber_g: Measurement | None


class TargetHistoryDay(ExpertContract):
    date: date
    evidence_id: str | None = Field(default=None, max_length=100)


class TargetHistoryPage(ExpertContract):
    start: date
    end: date
    timezone: str
    comparison_basis: Literal["base_target_without_activity_credit"] = "base_target_without_activity_credit"
    days: tuple[TargetHistoryDay, ...] = Field(min_length=1, max_length=MAX_TARGET_PAGE_DAYS, repr=False)
    evidence: tuple[TargetHistoryEvidence, ...] = Field(max_length=MAX_TARGET_PAGE_DAYS, repr=False)
    next_after: date | None = Field(
        description="Null on the last page. Pagination is live, not a cross-request snapshot.",
    )

    @model_validator(mode="after")
    def bounded_evidence_period(self) -> TargetHistoryPage:
        expected_count = (self.end - self.start).days + 1
        if expected_count < 1 or expected_count > MAX_TARGET_PAGE_DAYS or len(self.days) != expected_count:
            raise ValueError("target history page dates are invalid")
        expected_dates = tuple(self.start + timedelta(days=i) for i in range(expected_count))
        if tuple(item.date for item in self.days) != expected_dates:
            raise ValueError("target history days do not match page")
        evidence_by_id = {item.id: item for item in self.evidence}
        if len(evidence_by_id) != len(self.evidence):
            raise ValueError("duplicate target history evidence")
        referenced = set()
        for day in self.days:
            if day.evidence_id is None:
                continue
            evidence = evidence_by_id.get(day.evidence_id)
            if evidence is None or evidence.date != day.date:
                raise ValueError("target history evidence reference is invalid")
            if not (evidence.valid_from <= day.date and (evidence.valid_to is None or day.date < evidence.valid_to)):
                raise ValueError("target history evidence interval is invalid")
            if evidence.id != f"targets:{day.date.isoformat()}:base":
                raise ValueError("target history evidence identifier is invalid")
            referenced.add(day.evidence_id)
        if referenced != set(evidence_by_id):
            raise ValueError("unreferenced target history evidence")
        if self.next_after is not None and self.next_after != self.days[-1].date:
            raise ValueError("target history cursor does not match page")
        return self


class MealEvidenceQuery(ExpertContract):
    date: CalendarDate = Field(description="One account-local calendar date.")
    page_size: int = Field(default=10, ge=1, le=20)
    after: UUID | None = Field(
        default=None,
        description="Exclusive meal UUID from next_after; valid only while it remains in this live day's result.",
    )


class MealEvidenceEntry(ExpertContract):
    id: str = Field(max_length=100, description="Reference scoped to this read, not a durable snapshot ID.")
    event_id: UUID
    date: CalendarDate
    provider_key: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=512, repr=False)
    meal_type: str | None = Field(default=None, max_length=32)
    local_time: str | None = Field(default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    serving_amount: Measurement | None = Field(repr=False)
    serving_unit: str | None = Field(default=None, max_length=32)
    dietary_energy_kcal: Measurement | None = Field(repr=False)
    protein_g: Measurement | None = Field(repr=False)
    carbohydrates_g: Measurement | None = Field(repr=False)
    fat_g: Measurement | None = Field(repr=False)
    fiber_g: Measurement | None = Field(repr=False)
    sugar_g: Measurement | None = Field(repr=False)
    saturated_fat_g: Measurement | None = Field(repr=False)


class MealEvidencePage(ExpertContract):
    date: CalendarDate
    timezone: str
    provider_key: str | None = Field(default=None, max_length=64)
    meals: tuple[MealEvidenceEntry, ...] = Field(max_length=20, repr=False)
    next_after: UUID | None = Field(
        description="Null on the last page. Pagination is live, not a cross-request snapshot.",
    )
