"""Anthropic API-key adapter for the shared native Nutrition Expert tool loop."""

from __future__ import annotations

import json
from collections.abc import Collection
from uuid import UUID

from pydantic import SecretStr

from app.ai.anthropic_tools import (
    generate_anthropic_tool_turn,
    validate_anthropic_tool_continuation,
)
from app.ai.contracts import (
    AIToolDefinition,
    AIToolExchange,
    GenerationRequest,
    GenerationResult,
    ResponseSchema,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.ai.generation import GenerationFailure
from app.ai.stream_preview import PreviewChannel
from app.expert.tool_loop import (
    AuthorizeRead,
    AuthorizeSend,
    ExecuteCall,
)
from app.expert.tool_loop import ToolLoopFailure as ToolLoopFailure
from app.expert.tool_loop import execute_native_tool_turns as execute_native_tool_turns
from app.expert.tools import tool_catalog


def _anthropic_schema(request: GenerationRequest) -> GenerationRequest:
    """Project strict answer bounds to Anthropic's supported wire vocabulary.

    The unchanged local ExpertAnswer model remains the final validator. Keep
    omitted length/item limits explicit in the private schema descriptions so
    the model still receives the intended constraints.
    """
    if request.response_schema is None:
        return request
    schema = request.response_schema.json_schema

    def project(value: object) -> None:
        if isinstance(value, dict):
            constraints = (
                ("minLength", "Minimum length: {} characters."),
                ("maxLength", "Maximum length: {} characters."),
                ("maxItems", "Maximum items: {}."),
            )
            notes: list[str] = []
            for name, description in constraints:
                if name in value:
                    notes.append(description.format(value.pop(name)))
            if "minItems" in value and value["minItems"] not in (0, 1):
                notes.append(f"Minimum items: {value.pop('minItems')}.")
            if notes:
                existing = value.get("description")
                value["description"] = " ".join(
                    part for part in (existing, *notes) if isinstance(part, str) and part
                )
            for child in value.values():
                project(child)
        elif isinstance(value, list):
            for child in value:
                project(child)

    # ResponseSchema already owns a JSON-only copied descriptor. Copy again so
    # projecting this private wire form cannot mutate the request contract.
    projected = json.loads(json.dumps(schema, ensure_ascii=False))
    project(projected)
    descriptor = ResponseSchema(name=request.response_schema.name, json_schema=projected)
    return request.model_copy(update={"response_schema": descriptor})


def execute_anthropic_tool_turns(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    key: SecretStr,
    request: GenerationRequest,
    *,
    timeout_seconds: int,
    authorize_send: AuthorizeSend,
    authorize_read: AuthorizeRead,
    execute_call: ExecuteCall,
    data_domains: Collection[str] = ("nutrition",),
    include_meal_names: bool = False,
    deadline: float | None = None,
    preview: PreviewChannel | None = None,
) -> tuple[GenerationResult, frozenset[str]]:
    """Use owner-bound Anthropic continuations with the common bounded executor."""
    request = _anthropic_schema(request)
    def send(turn_request: ToolTurnRequest, timeout: int) -> ToolTurnResult:
        try:
            return generate_anthropic_tool_turn(
                owner_id, connection_id, invocation_id, configuration_version,
                key, turn_request, timeout, **({"preview": preview} if preview is not None else {}),
            )
        except GenerationFailure as exc:
            raise ToolLoopFailure(exc.code, fallback_safe=exc.fallback_safe) from None

    def validate(turn: ToolTurnResult) -> None:
        try:
            validate_anthropic_tool_continuation(
                owner_id, connection_id, invocation_id, configuration_version,
                key, ToolTurnRequest(
                    request=request.model_copy(update={"model_id": turn.model_id}),
                    tools=tools, exchanges=tuple(exchanges),
                ), turn,
            )
        except GenerationFailure as exc:
            raise ToolLoopFailure(exc.code, fallback_safe=False) from None

    tools: tuple[AIToolDefinition, ...] = tool_catalog(
        data_domains, include_meal_names=include_meal_names,
    )
    exchanges: list[AIToolExchange] = []

    def send_and_track(turn_request: ToolTurnRequest, timeout: int) -> ToolTurnResult:
        nonlocal exchanges
        exchanges = list(turn_request.exchanges)
        return send(turn_request, timeout)

    return execute_native_tool_turns(
        request, timeout_seconds=timeout_seconds, authorize_send=authorize_send,
        authorize_read=authorize_read, execute_call=execute_call,
        data_domains=data_domains, include_meal_names=include_meal_names,
        deadline=deadline, send_turn=send_and_track,
        validate_continuation=validate,
    )
