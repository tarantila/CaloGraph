"""ChatGPT-plan adapter for the shared native Nutrition Expert tool loop."""

from __future__ import annotations

import json
import time as time
from collections.abc import Collection

from app.ai.contracts import (
    GenerationRequest,
    GenerationResult,
    ProviderKind,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.ai.stream_preview import PreviewChannel
from app.ai.subscription_credentials import _PrivateSubscriptionGrant
from app.ai.subscription_generation import SubscriptionGenerationFailure
from app.ai.subscription_tools import generate_subscription_turn
from app.expert.tool_loop import (
    MAX_CALL_TIMEOUT_SECONDS as MAX_CALL_TIMEOUT_SECONDS,
)
from app.expert.tool_loop import (
    MAX_STORED_TOOL_READ_BYTES as MAX_STORED_TOOL_READ_BYTES,
)
from app.expert.tool_loop import (
    MAX_TOOL_CALLS as MAX_TOOL_CALLS,
)
from app.expert.tool_loop import (
    MAX_TOOL_OUTPUT_BYTES as MAX_TOOL_OUTPUT_BYTES,
)
from app.expert.tool_loop import (
    MAX_TOOL_ROUNDS as MAX_TOOL_ROUNDS,
)
from app.expert.tool_loop import (
    AuthorizeRead as AuthorizeRead,
)
from app.expert.tool_loop import (
    AuthorizeSend as AuthorizeSend,
)
from app.expert.tool_loop import (
    ExecuteCall as ExecuteCall,
)
from app.expert.tool_loop import ToolLoopFailure as ToolLoopFailure
from app.expert.tool_loop import (
    _encoded as _encoded,
)
from app.expert.tool_loop import (
    _result_output as _result_output,
)
from app.expert.tool_loop import (
    _success_payload as _success_payload,
)
from app.expert.tool_loop import execute_native_tool_turns as execute_native_tool_turns


def _checked_continuation(turn: ToolTurnResult, grant: _PrivateSubscriptionGrant) -> None:
    state = turn.provider_state
    if state is None or state.provider != ProviderKind.CHATGPT_PLAN:
        raise ToolLoopFailure("invalid_response")
    try:
        envelope = json.loads(state.payload_json)
    except (json.JSONDecodeError, TypeError, RecursionError):
        raise ToolLoopFailure("invalid_response") from None
    if (
        not isinstance(envelope, dict)
        or set(envelope) != {"version", "owner", "connection", "credential_version", "model", "items"}
        or type(envelope.get("version")) is not int or envelope["version"] != 1
        or envelope.get("owner") != str(grant.user_id)
        or envelope.get("connection") != str(grant.connection_id)
        or type(envelope.get("credential_version")) is not int
        or envelope.get("credential_version") != grant.credential_version
        or envelope.get("model") != turn.model_id
        or not isinstance(envelope.get("items"), list)
    ):
        raise ToolLoopFailure("invalid_response")
    call_items = [
        item for item in envelope["items"]
        if isinstance(item, dict) and item.get("type") == "function_call"
    ]
    try:
        state_calls = tuple(
            (item["call_id"], item["name"], item["arguments"])
            for item in call_items
        )
        result_calls = tuple((call.call_id, call.name, call.arguments_json) for call in turn.calls)
    except (KeyError, TypeError):
        raise ToolLoopFailure("invalid_response") from None
    if state_calls != result_calls:
        raise ToolLoopFailure("invalid_response")


def execute_subscription_tool_turns(
    grant: _PrivateSubscriptionGrant,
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
    """Keep the established ChatGPT grant and transport seam around the shared loop."""
    def send(turn_request: ToolTurnRequest, timeout: int) -> ToolTurnResult:
        try:
            if preview is not None:
                return generate_subscription_turn(grant, turn_request, timeout, preview=preview)
            return generate_subscription_turn(grant, turn_request, timeout)
        except SubscriptionGenerationFailure as exc:
            raise ToolLoopFailure(exc.code, fallback_safe=exc.fallback_safe) from None

    return execute_native_tool_turns(
        request, timeout_seconds=timeout_seconds, authorize_send=authorize_send,
        authorize_read=authorize_read, execute_call=execute_call,
        data_domains=data_domains, include_meal_names=include_meal_names,
        deadline=deadline, send_turn=send,
        validate_continuation=lambda turn: _checked_continuation(turn, grant),
    )
