"""Bounded application reads shared by REST and future curated tool adapters.

No HTTP, model SDK, SQL supplied by callers, or alternate provider resolution.
This capability deliberately excludes meal names, profile data and AI egress.
"""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from app.analytics.nutrition_analysis import read_analysis_nutrition
from app.analytics.provider_selection import (
    NutritionProviderUnavailable,
    resolve_nutrition_provider,
)
from app.analytics.weight_history import read_weight_history
from app.expert.contracts import (
    NUTRITION_METRICS,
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
