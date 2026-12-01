"""Bounded internal Nutrition Expert read tools, not provider dispatch."""

from __future__ import annotations

import json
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
from app.expert.contracts import NutritionDaysPage, NutritionDaysQuery
from app.expert.preferences import ExpertPreferencesService
from app.expert.service import ExpertAccessDenied, NutritionExpertReader
from app.models import User
from app.services.user_operation_lock import (
    InactiveUserOperation,
    UserOperationBusy,
    shared_user_operation,
)

MAX_TOOL_RESPONSE_BYTES = 64 * 1024
ToolErrorCode = Literal[
    "unknown_tool", "invalid_arguments", "account_inactive", "nutrition_disabled",
    "provider_unavailable", "provider_not_ready", "busy", "response_too_large",
    "internal_error",
]


class _ToolContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ToolSuccess(_ToolContract):
    status: Literal["success"] = "success"
    call_id: str = Field(min_length=1, max_length=128)
    payload: NutritionDaysPage = Field(repr=False)


class ToolFailure(_ToolContract):
    status: Literal["error"] = "error"
    call_id: str = Field(min_length=1, max_length=128)
    error_code: ToolErrorCode


ToolResult = ToolSuccess | ToolFailure


def tool_catalog() -> tuple[AIToolDefinition, ...]:
    """Return the sole allowlisted tool, using the canonical query schema."""
    return (
        AIToolDefinition(
            name="get_nutrition_days",
            description=(
                "Read one bounded page of the authenticated account's canonical nutrition days. "
                "Dates are inclusive and account-local; continue with next_after."
            ),
            parameters=NutritionDaysQuery.model_json_schema(),
        ),
    )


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

    def __init__(self, db: Session, *, owner: User) -> None:
        self._db = db
        self._owner_id: UUID = owner.id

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
        if validated_call.name != "get_nutrition_days":
            return _failure(call_id, "unknown_tool")

        try:
            parsed = json.loads(
                validated_call.arguments_json,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
            if not isinstance(parsed, dict):
                return _failure(call_id, "invalid_arguments")
            query = NutritionDaysQuery.model_validate_json(
                validated_call.arguments_json, strict=True,
            )
        except (json.JSONDecodeError, ValidationError, TypeError, ValueError, RecursionError):
            return _failure(call_id, "invalid_arguments")

        try:
            with shared_user_operation(self._db, self._owner_id) as current_owner:
                preferences = ExpertPreferencesService(
                    self._db, owner=current_owner,
                ).get(_operation_locked=True)
                if "nutrition" not in preferences.data_domains:
                    return _failure(call_id, "nutrition_disabled")
                page = NutritionExpertReader(
                    self._db, owner=current_owner,
                ).get_nutrition_days(query)
        except (InactiveUserOperation, ExpertAccessDenied):
            return _failure(call_id, "account_inactive")
        except UserOperationBusy:
            return _failure(call_id, "busy")
        except NutritionProviderUnavailable:
            return _failure(call_id, "provider_unavailable")
        except NutritionProviderNotReady:
            return _failure(call_id, "provider_not_ready")
        except AnalysisNutritionReadError:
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
