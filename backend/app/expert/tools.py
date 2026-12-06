"""Bounded internal Nutrition Expert read tools, not provider dispatch."""

from __future__ import annotations

import json
from collections.abc import Collection
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.ai.connections import ConnectionProblem
from app.ai.contracts import AIToolCall, AIToolDefinition
from app.analytics.nutrition_analysis import AnalysisNutritionReadError
from app.analytics.provider_selection import (
    NutritionProviderNotReady,
    NutritionProviderUnavailable,
)
from app.analytics.scalar_selection import ScalarProviderNotReady, ScalarProviderUnavailable
from app.analytics.weight_history import WeightHistorySourceUnavailable
from app.expert.contracts import (
    ActivityHistoryPage,
    ActivityHistoryQuery,
    ComparePeriodsPage,
    ComparePeriodsQuery,
    MealEvidencePage,
    MealEvidenceQuery,
    NutrientCoveragePage,
    NutrientCoverageQuery,
    NutritionDaysPage,
    NutritionDaysQuery,
    PeriodSummaryPage,
    PeriodSummaryQuery,
    TargetHistoryPage,
    TargetHistoryQuery,
    WeightHistoryPage,
    WeightHistoryQuery,
)
from app.expert.preferences import ExpertPreferencesService
from app.expert.service import (
    ActivityHistoryProviderUnavailable,
    ActivityHistoryReadInvalid,
    ExpertAccessDenied,
    MealEvidenceCursorInvalid,
    MealEvidenceReadInvalid,
    NutrientCoverageReadInvalid,
    NutritionExpertReader,
    PeriodSummaryReadInvalid,
    TargetHistoryReadInvalid,
    WeightHistoryProviderUnavailable,
    WeightHistoryReadInvalid,
)
from app.models import User
from app.services.user_operation_lock import (
    InactiveUserOperation,
    UserOperationBusy,
    shared_user_operation,
)

MAX_TOOL_RESPONSE_BYTES = 64 * 1024
ToolErrorCode = Literal[
    "unknown_tool", "invalid_arguments", "account_inactive", "nutrition_disabled", "weight_disabled",
    "targets_disabled",
    "activity_disabled",
    "meal_names_disabled",
    "provider_unavailable", "provider_not_ready", "busy", "response_too_large",
    "internal_error",
]


class _ToolContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ToolSuccess(_ToolContract):
    status: Literal["success"] = "success"
    call_id: str = Field(min_length=1, max_length=128)
    payload: NutritionDaysPage | WeightHistoryPage | ActivityHistoryPage | MealEvidencePage | NutrientCoveragePage | TargetHistoryPage | PeriodSummaryPage | ComparePeriodsPage = Field(repr=False)


class ToolFailure(_ToolContract):
    status: Literal["error"] = "error"
    call_id: str = Field(min_length=1, max_length=128)
    error_code: ToolErrorCode


ToolResult = ToolSuccess | ToolFailure


def tool_catalog(
    data_domains: Collection[str] = ("nutrition",), *, include_meal_names: bool = False,
) -> tuple[AIToolDefinition, ...]:
    """Return only allowlisted tools enabled for this request's data domains."""
    tools: list[AIToolDefinition] = []
    if "nutrition" in data_domains:
        tools.append(AIToolDefinition(
            name="get_nutrition_days",
            description=(
                "Read one bounded page of the authenticated account's canonical nutrition days. "
                "Dates are inclusive and account-local; continue with next_after."
            ),
            parameters=NutritionDaysQuery.model_json_schema(),
        ))
        tools.append(AIToolDefinition(
            name="get_period_summary",
            description=(
                "Summarize recorded daily totals for seven core nutrition metrics over an inclusive "
                "account-local date range of at most 365 days. Counts include only days with a recorded "
                "metric value; explicit zero is recorded. Provider coverage counts canonical days with "
                "a selected winner. Missing values are not estimates, and this summary does not assess "
                "diary completeness, nutrition targets, adequacy, or deficiency."
            ),
            parameters=PeriodSummaryQuery.model_json_schema(),
        ))
        tools.append(AIToolDefinition(
            name="compare_periods",
            description=(
                "Compare recorded-day means for seven core nutrition metrics across two chronological, "
                "non-overlapping inclusive account-local periods, each at most 365 days. The result is "
                "comparison period minus baseline period; periods may have different lengths and a gap. "
                "Missing metric means produce no difference. This comparison does not assess diary "
                "completeness, targets, adequacy, deficiency, causation, or improvement."
            ),
            parameters=ComparePeriodsQuery.model_json_schema(),
        ))
        tools.append(AIToolDefinition(
            name="get_nutrient_coverage",
            description=(
                "Read recorded-value coverage for one canonical micronutrient over an inclusive "
                "account-local date range of at most 365 days. Coverage reports data presence only; "
                "it does not assess adequacy, deficiency, or supplement need."
            ),
            parameters=NutrientCoverageQuery.model_json_schema(),
        ))
        if include_meal_names:
            tools.append(AIToolDefinition(
                name="get_meal_evidence",
                description=(
                    "Read one bounded page of safely named meals from the authenticated account's "
                    "canonical winning provider for one account-local date. Continue with next_after."
                ),
                parameters=MealEvidenceQuery.model_json_schema(),
            ))
    if "weight" in data_domains:
        tools.append(AIToolDefinition(
            name="get_weight_history",
            description=(
                "Read one bounded page of the authenticated account's canonical weight history. "
                "Dates are inclusive and account-local; continue with next_after."
            ),
            parameters=WeightHistoryQuery.model_json_schema(),
        ))
    if "targets" in data_domains:
        tools.append(AIToolDefinition(
            name="get_target_history",
            description=(
                "Read a bounded page of the authenticated account's historically valid base nutrition targets. "
                "Dates are inclusive and account-local; missing target days remain explicit; continue with next_after. "
                "Values exclude activity credits and do not represent effective budgets."
            ),
            parameters=TargetHistoryQuery.model_json_schema(),
        ))
    if "activity" in data_domains:
        tools.append(AIToolDefinition(
            name="get_activity_history",
            description=(
                "Read one bounded page of the authenticated account's canonical activity history. "
                "Dates are inclusive and account-local; continue with next_after."
            ),
            parameters=ActivityHistoryQuery.model_json_schema(),
        ))
    return tuple(tools)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-standard JSON constant")


def _failure(call_id: str, code: ToolErrorCode) -> ToolFailure:
    return ToolFailure(call_id=call_id, error_code=code)


class NutritionExpertToolExecutor:
    """Execute a fixed, owner-bound read under the shared account lifecycle lock."""

    def __init__(self, db: Session, *, owner: User, include_meal_names: bool = False) -> None:
        self._db = db
        self._owner_id: UUID = owner.id
        self._include_meal_names = include_meal_names

    def execute(self, call: AIToolCall) -> ToolResult:
        try:
            if not isinstance(call, AIToolCall):
                return _failure("invalid", "invalid_arguments")
            # Revalidation closes the model_copy/model_construct escape hatch before
            # any identity or arguments are trusted.
            validated_call = AIToolCall.model_validate(call.model_dump(warnings=False), strict=True)
        except (ValidationError, TypeError, ValueError, AttributeError, RecursionError):
            return _failure("invalid", "invalid_arguments")

        call_id = validated_call.call_id
        if validated_call.name not in {
            "get_nutrition_days", "get_weight_history", "get_activity_history", "get_meal_evidence", "get_nutrient_coverage", "get_target_history",
            "get_period_summary", "compare_periods",
        }:
            return _failure(call_id, "unknown_tool")

        try:
            parsed = json.loads(
                validated_call.arguments_json,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
            if not isinstance(parsed, dict):
                return _failure(call_id, "invalid_arguments")
            query: NutrientCoverageQuery | NutritionDaysQuery | WeightHistoryQuery | ActivityHistoryQuery | MealEvidenceQuery | TargetHistoryQuery | PeriodSummaryQuery | ComparePeriodsQuery
            if validated_call.name == "get_nutrition_days":
                query = NutritionDaysQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "get_period_summary":
                query = PeriodSummaryQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "compare_periods":
                query = ComparePeriodsQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "get_meal_evidence":
                query = MealEvidenceQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "get_nutrient_coverage":
                query = NutrientCoverageQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "get_activity_history":
                query = ActivityHistoryQuery.model_validate_json(validated_call.arguments_json, strict=True)
            elif validated_call.name == "get_target_history":
                query = TargetHistoryQuery.model_validate_json(validated_call.arguments_json, strict=True)
            else:
                query = WeightHistoryQuery.model_validate_json(validated_call.arguments_json, strict=True)
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError, RecursionError):
            return _failure(call_id, "invalid_arguments")

        try:
            with shared_user_operation(self._db, self._owner_id) as current_owner:
                page: NutritionDaysPage | WeightHistoryPage | ActivityHistoryPage | MealEvidencePage | NutrientCoveragePage | TargetHistoryPage | PeriodSummaryPage | ComparePeriodsPage
                preferences = ExpertPreferencesService(
                    self._db, owner=current_owner,
                ).get(_operation_locked=True)
                if validated_call.name in {"get_nutrition_days", "get_period_summary", "compare_periods"}:
                    if "nutrition" not in preferences.data_domains:
                        return _failure(call_id, "nutrition_disabled")
                    reader = NutritionExpertReader(self._db, owner=current_owner)
                    if validated_call.name == "get_period_summary":
                        assert isinstance(query, PeriodSummaryQuery)
                        page = reader.get_period_summary(query)
                    elif validated_call.name == "compare_periods":
                        assert isinstance(query, ComparePeriodsQuery)
                        page = reader.compare_periods(query)
                    else:
                        assert isinstance(query, NutritionDaysQuery)
                        page = reader.get_nutrition_days(query)
                elif validated_call.name == "get_weight_history":
                    if "weight" not in preferences.data_domains:
                        return _failure(call_id, "weight_disabled")
                    assert isinstance(query, WeightHistoryQuery)
                    page = NutritionExpertReader(
                        self._db, owner=current_owner,
                    ).get_weight_history(query)
                elif validated_call.name == "get_activity_history":
                    if "activity" not in preferences.data_domains:
                        return _failure(call_id, "activity_disabled")
                    assert isinstance(query, ActivityHistoryQuery)
                    page = NutritionExpertReader(
                        self._db, owner=current_owner,
                    ).get_activity_history(query)
                elif validated_call.name == "get_nutrient_coverage":
                    if "nutrition" not in preferences.data_domains:
                        return _failure(call_id, "nutrition_disabled")
                    assert isinstance(query, NutrientCoverageQuery)
                    page = NutritionExpertReader(
                        self._db, owner=current_owner,
                    ).get_nutrient_coverage(query)
                elif validated_call.name == "get_target_history":
                    if "targets" not in preferences.data_domains:
                        return _failure(call_id, "targets_disabled")
                    assert isinstance(query, TargetHistoryQuery)
                    page = NutritionExpertReader(
                        self._db, owner=current_owner,
                    ).get_target_history(query)
                else:
                    if "nutrition" not in preferences.data_domains:
                        return _failure(call_id, "nutrition_disabled")
                    if not self._include_meal_names or not preferences.include_meal_names:
                        return _failure(call_id, "meal_names_disabled")
                    assert isinstance(query, MealEvidenceQuery)
                    page = NutritionExpertReader(
                        self._db, owner=current_owner,
                    ).get_meal_evidence(query)
        except (InactiveUserOperation, ExpertAccessDenied):
            return _failure(call_id, "account_inactive")
        except UserOperationBusy:
            return _failure(call_id, "busy")
        except NutritionProviderUnavailable:
            return _failure(call_id, "provider_unavailable")
        except (WeightHistoryProviderUnavailable, ScalarProviderUnavailable):
            return _failure(call_id, "provider_unavailable")
        except ActivityHistoryProviderUnavailable:
            return _failure(call_id, "provider_unavailable")
        except ActivityHistoryReadInvalid:
            return _failure(call_id, "provider_not_ready")
        except (WeightHistorySourceUnavailable, WeightHistoryReadInvalid, ScalarProviderNotReady):
            return _failure(call_id, "provider_not_ready")
        except NutritionProviderNotReady:
            return _failure(call_id, "provider_not_ready")
        except AnalysisNutritionReadError:
            return _failure(call_id, "provider_not_ready")
        except MealEvidenceCursorInvalid:
            return _failure(call_id, "invalid_arguments")
        except MealEvidenceReadInvalid:
            return _failure(call_id, "provider_not_ready")
        except NutrientCoverageReadInvalid:
            return _failure(call_id, "provider_not_ready")
        except PeriodSummaryReadInvalid:
            return _failure(call_id, "provider_not_ready")
        except TargetHistoryReadInvalid:
            return _failure(call_id, "provider_not_ready")
        except ConnectionProblem as exc:
            if exc.code == "account-inactive":
                return _failure(call_id, "account_inactive")
            return _failure(call_id, "internal_error")
        except Exception:
            return _failure(call_id, "internal_error")

        try:
            result = ToolSuccess(call_id=call_id, payload=page)
            encoded = result.model_dump_json().encode("utf-8")
        except Exception:
            return _failure(call_id, "internal_error")
        if len(encoded) > MAX_TOOL_RESPONSE_BYTES:
            return _failure(call_id, "response_too_large")
        return result
