"""Bounded application reads shared by REST and future curated tool adapters.

No HTTP, model SDK, SQL supplied by callers, or alternate provider resolution.
Meal names are available only through the separately gated meal read. These
capabilities exclude profile data and outbound provider requests.
"""

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.analytics.nutrition_analysis import AnalysisNutritionReadError, read_analysis_nutrition
from app.analytics.provider_selection import (
    NutritionProviderUnavailable,
    resolve_nutrition_provider,
)
from app.analytics.weight_history import read_weight_history
from app.expert.contracts import (
    NUTRITION_METRICS,
    MealEvidenceEntry,
    MealEvidencePage,
    MealEvidenceQuery,
    NutritionDay,
    NutritionDaysPage,
    NutritionDaysQuery,
    NutritionEvidence,
    NutritionValues,
    WeightHistoryDay,
    WeightHistoryEvidence,
    WeightHistoryPage,
    WeightHistoryQuery,
)
from app.models import User
from app.weight import WEIGHT_PROVIDER_SOURCE_TYPE_GROUPS


class ExpertAccessDenied(PermissionError):
    """The server-bound owner is no longer active."""


class WeightHistoryProviderUnavailable(RuntimeError):
    """No canonical weight provider is selected for this account."""


class WeightHistoryReadInvalid(RuntimeError):
    """The canonical reader returned malformed rows or provenance."""


class MealEvidenceReadInvalid(RuntimeError):
    """The canonical reader returned malformed meal evidence or provenance."""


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
