"""Single-round tool transport for the experimental subscription adapter.

This module transports native function-call items only. It never executes a tool
or automatically sends a subsequent round.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from app.ai.contracts import (
    AIProviderState,
    AIToolCall,
    AIToolDefinition,
    AIToolExchange,
    GenerationRequest,
    ProviderKind,
    ProviderUsage,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.ai.outbound import (
    MAX_MEDIA_PROVIDER_REQUEST_BYTES,
    MAX_PROVIDER_REQUEST_BYTES,
    OutboundError,
    fetch_chatgpt_subscription_events,
)
from app.ai.stream_preview import PreviewChannel, SubscriptionTextPreview
from app.ai.subscription_credentials import _PrivateSubscriptionGrant
from app.ai.subscription_generation import (
    _MODEL_SLUG,
    SubscriptionGenerationFailure,
    _check_final_private_text,
    _contains_private_value,
    _count,
    _result,
    _terminal,
    _validated_grant,
    _validated_inputs,
)
from app.ai.subscription_sse import InvalidSubscriptionEventStream, decode_subscription_events

_MAX_CALLS = 4
_MAX_STATE = 65_536


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _json_object(value: str) -> dict[str, Any]:
    decoded = json.loads(
        value, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
    )
    if not isinstance(decoded, dict):
        raise ValueError
    return decoded


def _reject_constant(_value: str) -> None:
    raise ValueError


def _checked_request(request: ToolTurnRequest) -> ToolTurnRequest:
    if type(request) is not ToolTurnRequest:
        raise ValueError
    checked = ToolTurnRequest.model_validate(
        request.model_dump(mode="python", warnings=False), strict=True,
    )
    base = GenerationRequest.model_validate(checked.request.model_dump(mode="python", warnings=False))
    if not _MODEL_SLUG.fullmatch(base.model_id):
        raise ValueError
    if any(not _MODEL_SLUG.fullmatch(exchange.state.model_id) for exchange in checked.exchanges):
        raise ValueError
    return checked


def _call_from_item(item: dict[str, Any], offered: set[str]) -> AIToolCall:
    if (
        set(item) - {"id", "type", "status", "name", "arguments", "call_id"}
        or item.get("type") != "function_call" or item.get("status") != "completed"
        or not isinstance(item.get("id"), str) or not 1 <= len(item["id"]) <= 128
        or not isinstance(item.get("call_id"), str)
        or not isinstance(item.get("name"), str) or item["name"] not in offered
        or not isinstance(item.get("arguments"), str)
    ):
        raise ValueError
    arguments = item["arguments"]
    parsed = _json_object(arguments)
    if len(arguments.encode("utf-8")) > 4_096 or len(json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 4_096:
        raise ValueError
    return AIToolCall(call_id=item["call_id"], name=item["name"], arguments_json=arguments)


def _validate_replay_item(item: object, offered: set[str]) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get("type"), str):
        raise ValueError
    kind = item["type"]
    if kind == "function_call":
        _call_from_item(item, offered)
    elif kind == "reasoning":
        reasoning_content = item.get("content")
        if (
            set(item) - {"id", "type", "status", "summary", "encrypted_content", "content"}
            or not isinstance(item.get("id"), str) or not 1 <= len(item["id"]) <= 128
            or item.get("status") not in {None, "completed"}
            or not isinstance(item.get("encrypted_content"), str)
            or not 1 <= len(item["encrypted_content"].encode("utf-8")) <= 32_768
            or not isinstance(item.get("summary", []), list) or len(item.get("summary", [])) > 8
            or ("content" in item and reasoning_content not in (None, []))
        ):
            raise ValueError
        for part in item.get("summary", []):
            if not isinstance(part, dict) or set(part) != {"type", "text"} or part.get("type") != "summary_text" or not isinstance(part.get("text"), str) or len(part["text"].encode("utf-8")) > 2_048:
                raise ValueError
        return {
            key: value for key, value in item.items()
            if (key != "status" or value is not None) and key != "content"
        }
    elif kind == "message":
        if (
            set(item) - {"id", "type", "role", "status", "phase", "content"}
            or not isinstance(item.get("id"), str) or not 1 <= len(item["id"]) <= 128
            or item.get("role") != "assistant" or item.get("status") != "completed"
            or item.get("phase") not in {None, "commentary"}
            or not isinstance(item.get("content"), list) or len(item["content"]) > 32
        ):
            raise ValueError
        for part in item["content"]:
            if (
                not isinstance(part, dict)
                or set(part) - {"type", "text", "annotations", "logprobs"}
                or part.get("type") != "output_text"
                or not isinstance(part.get("text"), str)
                or len(part["text"].encode("utf-8")) > 2_048
                or part.get("annotations", []) != []
                or part.get("logprobs", []) != []
            ):
                raise ValueError
        # Empty transport metadata adds no conversation content. Normalize it
        # away rather than rejecting ordinary provider commentary.
        return {**item, "content": [
            {"type": "output_text", "text": part["text"]} for part in item["content"]
        ]}
    else:
        raise ValueError
    return item


def _state_payload(exchange: AIToolExchange, *, user_id: str, connection_id: str, credential_version: int, model_id: str, offered: set[str]) -> list[dict[str, Any]]:
    state = exchange.state
    if state.provider != ProviderKind.CHATGPT_PLAN or state.model_id != model_id:
        raise ValueError
    envelope = _json_object(state.payload_json)
    if set(envelope) != {"version", "owner", "connection", "credential_version", "model", "items"}:
        raise ValueError
    if (
        type(envelope.get("version")) is not int or envelope.get("version") != 1
        or envelope.get("owner") != user_id
        or envelope.get("connection") != connection_id
        or type(envelope.get("credential_version")) is not int
        or envelope["credential_version"] != credential_version
        or envelope.get("model") != model_id
        or not isinstance(envelope.get("items"), list) or not 1 <= len(envelope["items"]) <= 64
    ):
        raise ValueError
    items = [_validate_replay_item(item, offered) for item in envelope["items"]]
    replay_calls = [_call_from_item(item, offered) for item in items if item.get("type") == "function_call"]
    if tuple(replay_calls) != exchange.calls or len({item["id"] for item in items}) != len(items):
        raise ValueError
    return items


def _inputs(checked: ToolTurnRequest, grant: _PrivateSubscriptionGrant, *, initial: list[dict[str, object]]) -> list[dict[str, Any]]:
    offered = {tool.name for tool in checked.tools}
    result: list[dict[str, Any]] = list(initial)
    seen_item_ids: set[str] = set()
    for exchange in checked.exchanges:
        items = _state_payload(
            exchange, user_id=str(grant.user_id), connection_id=str(grant.connection_id),
            credential_version=grant.credential_version, model_id=checked.request.model_id,
            offered=offered,
        )
        item_ids = {item["id"] for item in items}
        if item_ids & seen_item_ids:
            raise ValueError
        seen_item_ids.update(item_ids)
        result.extend(items)
        for output in exchange.outputs:
            result.append({"type": "function_call_output", "call_id": output.call_id, "output": output.content})
    return result


def _tools_payload(tools: tuple[AIToolDefinition, ...]) -> list[dict[str, Any]]:
    return [{"type": "function", "name": tool.name, "description": tool.description, "parameters": tool.parameters, "strict": False} for tool in tools]


def _result_turn(response: dict[str, Any], model_id: str, grant: _PrivateSubscriptionGrant, tools: tuple[AIToolDefinition, ...], private_values: tuple[str, ...]) -> ToolTurnResult:
    output = response.get("output")
    if not isinstance(output, list) or not 1 <= len(output) <= 64:
        raise ValueError
    offered = {tool.name for tool in tools}
    has_calls = any(isinstance(item, dict) and item.get("type") == "function_call" for item in output)
    items: list[dict[str, Any]] = []
    calls: list[AIToolCall] = []
    has_final_message = False
    item_ids: set[str] = set()
    for item in output:
        if not isinstance(item, dict):
            raise ValueError
        identifier = item.get("id")
        if not isinstance(identifier, str) or not 1 <= len(identifier) <= 128 or identifier in item_ids:
            raise ValueError
        item_ids.add(identifier)
        if item.get("type") == "function_call":
            call = _call_from_item(item, offered)
            if call.call_id in {previous.call_id for previous in calls}:
                raise ValueError
            calls.append(call)
            items.append(_validate_replay_item(item, offered))
        elif item.get("type") in {"reasoning", "message"}:
            # Validate replayable private reasoning and commentary. Final text is
            # still handled by the existing one-shot result validator.
            if item.get("type") == "reasoning" and not has_calls:
                # Final answers need no resumable reasoning. Preserve the
                # existing final-text validator's behavior, including null
                # status from the Responses wire format.
                if item.get("status") is None:
                    item.pop("status", None)
            elif item.get("type") == "reasoning" or item.get("phase") == "commentary":
                items.append(_validate_replay_item(item, offered))
            else:
                has_final_message = True
        else:
            raise ValueError
    if not calls:
        final = _result(response, model_id)
        return ToolTurnResult(model_id=model_id, final=final, usage=final.usage)
    if has_final_message or len(calls) > _MAX_CALLS or _contains_private_value(output, private_values):
        raise ValueError
    payload = {
        "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
        "credential_version": grant.credential_version, "model": model_id, "items": items,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > _MAX_STATE or len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > _MAX_STATE:
        raise ValueError
    state = AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id=model_id, payload_json=encoded)
    return ToolTurnResult(model_id=model_id, usage=_result_usage(response), calls=tuple(calls), provider_state=state)


def _result_usage(response: dict[str, Any]) -> ProviderUsage:
    usage = response.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    return ProviderUsage(input_tokens=_count(usage.get("input_tokens")), output_tokens=_count(usage.get("output_tokens")))


def generate_subscription_turn(
    grant: _PrivateSubscriptionGrant, request: ToolTurnRequest, timeout_seconds: int,
    *, preview: PreviewChannel | None = None,
) -> ToolTurnResult:
    """Send exactly one bounded native tool turn; tool calls are returned unexecuted."""
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 1 <= timeout_seconds <= 60:
        raise SubscriptionGenerationFailure("invalid_request")
    try:
        workspace_id, access_token, private_values = _validated_grant(grant)
        checked = _checked_request(request)
        generation, initial, has_media = _validated_inputs(checked.request)
        inputs = _inputs(checked, grant, initial=initial)
        existing_ids = {call.call_id for exchange in checked.exchanges for call in exchange.calls}
        payload = {
            "model": generation.model_id, "instructions": generation.system_instruction,
            "input": inputs, "store": False, "stream": True,
            "include": ["reasoning.encrypted_content"], "tools": _tools_payload(checked.tools),
            "tool_choice": "auto", "parallel_tool_calls": False,
        }
        if generation.response_schema is not None:
            descriptor = generation.response_schema
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": descriptor.name,
                    "strict": True,
                    "schema": descriptor.json_schema,
                },
            }
        if _contains_private_value(payload, private_values):
            raise ValueError
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        limit = MAX_MEDIA_PROVIDER_REQUEST_BYTES if has_media else MAX_PROVIDER_REQUEST_BYTES
        if not 1 <= len(body) <= limit:
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError):
        raise SubscriptionGenerationFailure("invalid_request") from None
    observer = SubscriptionTextPreview(preview, private_values) if preview is not None else None
    success = False
    try:
        with fetch_chatgpt_subscription_events(access_token, workspace_id, body, timeout_seconds=timeout_seconds) as chunks:
            try:
                response = _terminal(
                    decode_subscription_events(chunks), private_values, strict_output=True, preview=observer,
                )
                result = _result_turn(response, generation.model_id, grant, checked.tools, private_values)
                if result.final is not None:
                    _check_final_private_text(result.final.content, private_values)
                if any(call.call_id in existing_ids for call in result.calls):
                    raise ValueError
                prior_item_ids = {
                    item["id"]
                    for exchange in checked.exchanges
                    for item in _json_object(exchange.state.payload_json)["items"]
                }
                if any(item["id"] in prior_item_ids for item in response["output"]):
                    raise ValueError
                if result.final is None and observer is not None:
                    observer.clear()
                success = True
                return result
            except (InvalidSubscriptionEventStream, TypeError, ValueError, RecursionError, UnicodeError):
                raise SubscriptionGenerationFailure("invalid_response") from None
    except OutboundError as exc:
        raise SubscriptionGenerationFailure(
            exc.code, fallback_safe=exc.fallback_safe and not (observer and observer.saw_text), status=exc.status,
        ) from None
    finally:
        if observer is not None and not success:
            observer.clear()
