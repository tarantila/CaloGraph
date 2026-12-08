"""Shared bounded in-memory tool loop for native Nutrition Expert providers."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Collection

from pydantic import ValidationError

from app.ai.contracts import (
    AIToolCall,
    AIToolExchange,
    AIToolOutput,
    GenerationRequest,
    GenerationResult,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.expert.contracts import (
    ActivityHistoryPage,
    ComparePeriodsPage,
    MealEvidencePage,
    NutrientCoveragePage,
    NutritionDaysPage,
    PeriodSummaryPage,
    TargetHistoryPage,
    WeightHistoryPage,
)
from app.expert.tools import ToolFailure, ToolResult, ToolSuccess, tool_catalog

MAX_TOOL_ROUNDS = 3
MAX_TOOL_CALLS = 12
MAX_TOOL_OUTPUT_BYTES = 128 * 1024
MAX_STORED_TOOL_READ_BYTES = 128 * 1024
MAX_CALL_TIMEOUT_SECONDS = 60

type AuthorizeSend = Callable[[tuple[dict[str, object], ...]], None]
type AuthorizeRead = Callable[[], None]
type ExecuteCall = Callable[[AIToolCall], ToolResult]
type SendTurn = Callable[[ToolTurnRequest, int], ToolTurnResult]
type ValidateContinuation = Callable[[ToolTurnResult], None]


class ToolLoopFailure(ValueError):
    """Safe tool-loop failure, including whether fallback can still be safe."""

    def __init__(self, code: str, *, fallback_safe: bool = False) -> None:
        self.code = code
        self.fallback_safe = fallback_safe
        super().__init__("The provider could not complete this request.")


def _encoded(value: object) -> tuple[str, int]:
    try:
        content = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        return content, len(content.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ToolLoopFailure("invalid_response") from None


def _success_payload(result: ToolSuccess, ordinal: int) -> tuple[dict[str, object], dict[str, object]]:
    checked = ToolSuccess.model_validate(result.model_dump(mode="python", warnings=False), strict=True)
    if checked.status != "success":
        raise ValueError
    page_type: (
        type[NutritionDaysPage] | type[WeightHistoryPage] | type[ActivityHistoryPage] | type[MealEvidencePage]
        | type[NutrientCoveragePage] | type[TargetHistoryPage] | type[PeriodSummaryPage] | type[ComparePeriodsPage]
    ) = (
        NutritionDaysPage if isinstance(checked.payload, NutritionDaysPage)
        else WeightHistoryPage if isinstance(checked.payload, WeightHistoryPage)
        else ActivityHistoryPage if isinstance(checked.payload, ActivityHistoryPage)
        else MealEvidencePage if isinstance(checked.payload, MealEvidencePage)
        else TargetHistoryPage if isinstance(checked.payload, TargetHistoryPage)
        else ComparePeriodsPage if isinstance(checked.payload, ComparePeriodsPage)
        else PeriodSummaryPage if isinstance(checked.payload, PeriodSummaryPage)
        else NutrientCoveragePage
    )
    page = page_type.model_validate(checked.payload.model_dump(mode="python", warnings=False), strict=True)
    names: dict[str, str] = {}
    evidence: list[dict[str, object]] = []
    if isinstance(page, MealEvidencePage):
        for meal_item in page.meals:
            if meal_item.id in names or not meal_item.id.startswith("nutrition:meal:"):
                raise ValueError
            names[meal_item.id] = f"nutrition:tool:{ordinal}:meal:{meal_item.id.removeprefix('nutrition:meal:')}"
            evidence.append({**meal_item.model_dump(mode="json"), "id": names[meal_item.id]})
    else:
        for metric_item in page.evidence:
            if metric_item.id in names:
                raise ValueError
            prefix = (
                "weight:" if isinstance(page, WeightHistoryPage)
                else "activity:" if isinstance(page, ActivityHistoryPage)
                else "targets:" if isinstance(page, TargetHistoryPage) else "nutrition:"
            )
            if not metric_item.id.startswith(prefix):
                raise ValueError
            names[metric_item.id] = f"{prefix}tool:{ordinal}:{metric_item.id.removeprefix(prefix)}"
            evidence.append({**metric_item.model_dump(mode="json"), "id": names[metric_item.id]})
    serialized_page = page.model_dump(mode="json")
    if isinstance(page, TargetHistoryPage):
        for day in serialized_page["days"]:
            if day["evidence_id"] is not None:
                day["evidence_id"] = names[day["evidence_id"]]
    snapshot: dict[str, object] = {**serialized_page}
    if isinstance(page, MealEvidencePage):
        snapshot["meals"] = evidence
    else:
        snapshot["evidence"] = evidence
    provider_payload: dict[str, object] = {
        "status": "success",
        "call_id": checked.call_id,
        "payload": snapshot,
    }
    return provider_payload, snapshot


def _result_output(
    result: ToolResult, ordinal: int, expected_tool: str,
) -> tuple[str, dict[str, object] | None]:
    if isinstance(result, ToolFailure):
        checked = ToolFailure.model_validate(result.model_dump(mode="python", warnings=False), strict=True)
        payload: dict[str, object] = {
            "status": "error", "call_id": checked.call_id, "error_code": checked.error_code,
        }
        return _encoded(payload)[0], None
    if not isinstance(result, ToolSuccess):
        raise ToolLoopFailure("invalid_response")
    try:
        expected_page: (
            type[NutritionDaysPage] | type[WeightHistoryPage] | type[ActivityHistoryPage] | type[MealEvidencePage]
            | type[NutrientCoveragePage] | type[TargetHistoryPage] | type[PeriodSummaryPage] | type[ComparePeriodsPage]
        )
        if expected_tool == "get_nutrition_days":
            expected_page = NutritionDaysPage
        elif expected_tool == "get_meal_evidence":
            expected_page = MealEvidencePage
        elif expected_tool == "get_weight_history":
            expected_page = WeightHistoryPage
        elif expected_tool == "get_activity_history":
            expected_page = ActivityHistoryPage
        elif expected_tool == "get_nutrient_coverage":
            expected_page = NutrientCoveragePage
        elif expected_tool == "get_target_history":
            expected_page = TargetHistoryPage
        elif expected_tool == "get_period_summary":
            expected_page = PeriodSummaryPage
        elif expected_tool == "compare_periods":
            expected_page = ComparePeriodsPage
        else:
            raise ValueError
        if not isinstance(result.payload, expected_page):
            raise ValueError
        payload, snapshot = _success_payload(result, ordinal)
        return _encoded(payload)[0], snapshot
    except (ValidationError, TypeError, ValueError, AttributeError, RecursionError):
        raise ToolLoopFailure("invalid_response") from None


def execute_native_tool_turns(
    request: GenerationRequest,
    *,
    timeout_seconds: int,
    authorize_send: AuthorizeSend,
    authorize_read: AuthorizeRead,
    execute_call: ExecuteCall,
    data_domains: Collection[str] = ("nutrition",),
    include_meal_names: bool = False,
    deadline: float | None = None,
    send_turn: SendTurn,
    validate_continuation: ValidateContinuation,
) -> tuple[GenerationResult, frozenset[str]]:
    """Run at most three native tool rounds; private state stays in memory.

    ``authorize_send`` is called before every provider request and receives the
    successful reads that will be committed to the run if authorization holds.
    """
    exchanges: list[AIToolExchange] = []
    pending_reads: list[dict[str, object]] = []
    evidence_ids: set[str] = set()
    total_output_bytes = 0
    call_ordinal = 0
    advanced = False
    started = time.monotonic()
    absolute_deadline = deadline if deadline is not None else started + 150

    def check_deadline() -> int:
        remaining_seconds = int(absolute_deadline - time.monotonic())
        if remaining_seconds <= 0:
            raise ToolLoopFailure("provider_deadline", fallback_safe=not advanced)
        return remaining_seconds
    tools = tool_catalog(data_domains, include_meal_names=include_meal_names)
    try:
        for turn_number in range(MAX_TOOL_ROUNDS + 1):
            authorize_send(tuple(pending_reads))
            pending_reads.clear()
            remaining = check_deadline()
            try:
                turn = send_turn(
                    ToolTurnRequest(request=request, tools=tools, exchanges=tuple(exchanges)),
                    min(timeout_seconds, MAX_CALL_TIMEOUT_SECONDS, remaining),
                )
            except ToolLoopFailure as exc:
                raise ToolLoopFailure(exc.code, fallback_safe=exc.fallback_safe and not advanced) from None
            checked = ToolTurnResult.model_validate(
                turn.model_dump(mode="python", warnings=False), strict=True,
            )
            if checked.model_id != request.model_id:
                raise ToolLoopFailure("invalid_response")
            if checked.final is not None:
                return checked.final, frozenset(evidence_ids)
            if turn_number >= MAX_TOOL_ROUNDS:
                raise ToolLoopFailure("tool_limit", fallback_safe=False)
            calls = checked.calls
            if not 1 <= len(calls) <= 4 or call_ordinal + len(calls) > MAX_TOOL_CALLS:
                raise ToolLoopFailure("tool_limit", fallback_safe=False)
            validate_continuation(checked)
            advanced = True
            outputs: list[AIToolOutput] = []
            for call in calls:
                call_ordinal += 1
                check_deadline()
                authorize_read()
                result = execute_call(call)
                if result.call_id != call.call_id:
                    raise ToolLoopFailure("invalid_response", fallback_safe=False)
                content, snapshot = _result_output(result, call_ordinal, call.name)
                size = len(content.encode("utf-8"))
                total_output_bytes += size
                if total_output_bytes > MAX_TOOL_OUTPUT_BYTES:
                    raise ToolLoopFailure("tool_output_too_large", fallback_safe=False)
                outputs.append(AIToolOutput(call_id=call.call_id, content=content, is_error=isinstance(result, ToolFailure)))
                if snapshot is not None:
                    _, snapshot_size = _encoded(snapshot)
                    existing_size = sum(_encoded(item)[1] for item in pending_reads)
                    if existing_size + snapshot_size > MAX_STORED_TOOL_READ_BYTES:
                        raise ToolLoopFailure("tool_output_too_large", fallback_safe=False)
                    pending_reads.append(snapshot)
                    snapshot_evidence = snapshot.get("meals", snapshot.get("evidence"))
                    if isinstance(snapshot_evidence, list):
                        for evidence in snapshot_evidence:
                            if isinstance(evidence, dict) and isinstance(evidence.get("id"), str):
                                evidence_ids.add(evidence["id"])
            exchanges.append(AIToolExchange(
                calls=calls, outputs=tuple(outputs), state=checked.provider_state,
            ))
        raise ToolLoopFailure("tool_limit", fallback_safe=False)
    except ToolLoopFailure:
        raise
    except (ValidationError, TypeError, ValueError, AttributeError, RecursionError, UnicodeError):
        raise ToolLoopFailure("invalid_response") from None
