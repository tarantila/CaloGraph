"""Private, stateless OpenAI Chat Completions function-call transport."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any
from uuid import UUID

from pydantic import SecretStr, ValidationError

from app.ai.contracts import (
    AIProviderState,
    AIToolCall,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    FinishReason,
    GenerationRequest,
    GenerationResult,
    ProviderKind,
    ProviderUsage,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.ai.generation import GenerationFailure, _count, _message_content
from app.ai.outbound import (
    MAX_MEDIA_PROVIDER_REQUEST_BYTES,
    MAX_PROVIDER_REQUEST_BYTES,
    OutboundError,
    _endpoint,
    fetch_provider_json,
)
from app.ai.provider_stream import fetch_stream_response, openai_response
from app.ai.stream_preview import PreviewChannel, TextDeltaPreview
from app.ai.subscription_generation import _check_final_private_text

_STATE_LIMIT = 65_536
_CALL_LIMIT = 4


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _constant(_value: str) -> None:
    raise ValueError


def _json_object(value: str) -> dict[str, Any]:
    decoded = json.loads(value, object_pairs_hook=_pairs, parse_constant=_constant)
    if not isinstance(decoded, dict):
        raise ValueError
    _bounded_json(decoded)
    return decoded


def _bounded_json(value: object, depth: int = 0) -> None:
    if depth > 16:
        raise ValueError
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError
            _bounded_json(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _bounded_json(child, depth + 1)
    elif value is not None and (type(value) not in {str, int, float, bool} or (isinstance(value, float) and not math.isfinite(value))):
        raise ValueError


def _contains(value: object, secret: str) -> bool:
    # Tool arguments and outputs are JSON carried inside JSON strings. Inspect
    # decoded strings too; preserve duplicate pairs so no value escapes scanning.
    pending = [(value, 0, 0)]
    remaining = 65_536
    while pending:
        item, depth, decoded_layers = pending.pop()
        remaining -= 1
        if remaining < 0 or depth > 96 or decoded_layers > 16:
            raise ValueError
        if isinstance(item, str):
            if secret and secret in item:
                return True
            if item.lstrip().startswith(("{", "[", '"')):
                try:
                    decoded = json.loads(item, object_pairs_hook=list)
                except json.JSONDecodeError:
                    continue
                pending.append((decoded, depth + 1, decoded_layers + 1))
        elif isinstance(item, dict):
            pending.extend((child, depth + 1, decoded_layers) for pair in item.items() for child in pair)
        elif isinstance(item, (list, tuple)):
            pending.extend((child, depth + 1, decoded_layers) for child in item)
    return False


def _checked(request: ToolTurnRequest) -> ToolTurnRequest:
    if type(request) is not ToolTurnRequest:
        raise ValueError
    checked = ToolTurnRequest.model_validate(request.model_dump(mode="python", warnings=False), strict=True)
    base = GenerationRequest.model_validate(checked.request.model_dump(mode="python", warnings=False), strict=True)
    return ToolTurnRequest.model_validate({**checked.model_dump(mode="python", warnings=False), "request": base}, strict=True)


def _fingerprint(
    request: GenerationRequest, tools: tuple[AIToolDefinition, ...], *, transport: dict[str, str] | None = None,
) -> str:
    data: dict[str, object] = {"request": request.model_dump(mode="json"), "tools": [tool.model_dump(mode="json") for tool in tools]}
    if transport is not None:
        data["transport"] = transport
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _openai_tool(tool: AIToolDefinition) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description,
        "parameters": tool.parameters, "strict": False,
    }}


def _state_exchange(
    exchange: AIToolExchange, *, owner_id: UUID, connection_id: UUID, invocation_id: UUID,
    configuration_version: int, model_id: str, fingerprint: str, round_index: int,
    offered: set[str], secret: str, provider: ProviderKind = ProviderKind.OPENAI_API,
) -> dict[str, object]:
    state = exchange.state
    if state.provider != provider or state.model_id != model_id:
        raise ValueError
    envelope = _json_object(state.payload_json)
    if set(envelope) != {"version", "owner", "connection", "invocation", "configuration_version", "model", "fingerprint", "round", "assistant"}:
        raise ValueError
    if (type(envelope.get("version")) is not int or envelope["version"] != 1
        or envelope.get("owner") != str(owner_id) or envelope.get("connection") != str(connection_id)
        or envelope.get("invocation") != str(invocation_id)
        or type(envelope.get("configuration_version")) is not int
        or envelope["configuration_version"] != configuration_version
        or type(envelope.get("round")) is not int or envelope["round"] != round_index
        or envelope.get("model") != model_id or envelope.get("fingerprint") != fingerprint):
        raise ValueError
    assistant = envelope.get("assistant")
    if not isinstance(assistant, dict) or set(assistant) != {"role", "content", "tool_calls"} or assistant.get("role") != "assistant":
        raise ValueError
    assistant_content = assistant.get("content")
    if assistant_content is not None and (
        not isinstance(assistant_content, str) or len(assistant_content.encode("utf-8")) > 32_000
    ):
        raise ValueError
    raw_calls = assistant.get("tool_calls")
    if not isinstance(raw_calls, list) or not 1 <= len(raw_calls) <= _CALL_LIMIT:
        raise ValueError
    calls: list[AIToolCall] = []
    ids: set[str] = set()
    for raw in raw_calls:
        if not isinstance(raw, dict) or set(raw) != {"id", "type", "function"} or raw.get("type") != "function":
            raise ValueError
        fn = raw.get("function")
        if not isinstance(fn, dict) or set(fn) != {"name", "arguments"}:
            raise ValueError
        call = AIToolCall(call_id=raw.get("id"), name=fn.get("name"), arguments_json=fn.get("arguments"))
        _json_object(call.arguments_json)
        if call.name not in offered or call.call_id in ids:
            raise ValueError
        ids.add(call.call_id)
        calls.append(call)
    if tuple(calls) != exchange.calls or _contains(envelope, secret):
        raise ValueError
    if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) > _STATE_LIMIT:
        raise ValueError
    return assistant


def _validate_tool_continuation(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    key: SecretStr | None,
    request: ToolTurnRequest,
    continuation: ToolTurnResult,
    *,
    provider: ProviderKind,
    transport: dict[str, str] | None = None,
) -> None:
    try:
        if (key is not None and not isinstance(key, SecretStr)) or type(continuation) is not ToolTurnResult:
            raise ValueError
        secret = key.get_secret_value() if key is not None else ""
        if provider == ProviderKind.OPENAI_API and not secret:
            raise ValueError
        if key is not None and not secret:
            raise ValueError
        checked = _checked(request)
        result = ToolTurnResult.model_validate(
            continuation.model_dump(mode="python", warnings=False), strict=True,
        )
        generation = checked.request
        if result.final is not None or result.model_id != generation.model_id or result.provider_state is None:
            raise ValueError
        fingerprint = _fingerprint(generation, checked.tools, transport=transport)
        offered = {tool.name for tool in checked.tools}
        seen_ids: set[str] = set()
        for round_index, exchange in enumerate(checked.exchanges):
            _state_exchange(
                exchange, owner_id=owner_id, connection_id=connection_id,
                invocation_id=invocation_id, configuration_version=configuration_version,
                model_id=generation.model_id, fingerprint=fingerprint, round_index=round_index,
                offered=offered, secret=secret, provider=provider,
            )
            current_ids = {call.call_id for call in exchange.calls}
            if seen_ids & current_ids:
                raise ValueError
            seen_ids.update(current_ids)
        if result.provider_state.provider != provider:
            raise ValueError
        current_exchange = AIToolExchange(
            calls=result.calls,
            outputs=tuple(AIToolOutput(call_id=call.call_id, content="") for call in result.calls),
            state=result.provider_state,
        )
        _state_exchange(
            current_exchange, owner_id=owner_id, connection_id=connection_id,
            invocation_id=invocation_id, configuration_version=configuration_version,
            model_id=generation.model_id, fingerprint=fingerprint,
            round_index=len(checked.exchanges), offered=offered, secret=secret, provider=provider,
        )
        current_ids = {call.call_id for call in result.calls}
        if seen_ids & current_ids:
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        raise GenerationFailure("invalid_response") from None


def validate_openai_tool_continuation(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    key: SecretStr,
    request: ToolTurnRequest,
    continuation: ToolTurnResult,
) -> None:
    """Validate API-native continuation before a caller executes any tool read."""
    _validate_tool_continuation(
        owner_id, connection_id, invocation_id, configuration_version, key, request, continuation,
        provider=ProviderKind.OPENAI_API,
    )


def validate_compatible_tool_continuation(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    provider: ProviderKind,
    base_url: str,
    api_key: SecretStr | None,
    request: ToolTurnRequest,
    continuation: ToolTurnResult,
) -> None:
    """Validate a local/gateway continuation before a caller executes any tool read."""
    try:
        if type(provider) is not ProviderKind or provider not in {ProviderKind.LOCAL, ProviderKind.GATEWAY}:
            raise ValueError
        destination = _endpoint(base_url).base_url
    except (AttributeError, TypeError, ValueError, OutboundError):
        raise GenerationFailure("invalid_response") from None
    _validate_tool_continuation(
        owner_id, connection_id, invocation_id, configuration_version, api_key, request, continuation,
        provider=provider, transport={"provider": provider.value, "destination": destination},
    )


def _response(
    response: object, *, model_id: str, owner_id: UUID, connection_id: UUID, invocation_id: UUID,
    configuration_version: int, fingerprint: str, round_index: int,
    tools: tuple[AIToolDefinition, ...], secret: str, provider: ProviderKind = ProviderKind.OPENAI_API,
) -> ToolTurnResult:
    if not isinstance(response, dict):
        raise ValueError
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or set(message) - {"role", "content", "tool_calls", "refusal", "annotations", "function_call", "audio"} or message.get("role") != "assistant" or _contains(message, secret):
        raise ValueError
    if message.get("function_call") is not None or message.get("audio") is not None:
        raise ValueError
    if message.get("annotations", []) not in ([], None):
        raise ValueError
    reason = choice.get("finish_reason")
    usage_data = response.get("usage")
    usage_data = usage_data if isinstance(usage_data, dict) else {}
    usage = ProviderUsage(input_tokens=_count(usage_data.get("prompt_tokens")), output_tokens=_count(usage_data.get("completion_tokens")))
    content = message.get("content")
    raw_calls = message.get("tool_calls")
    if reason == "tool_calls":
        offered = {tool.name for tool in tools}
        if ((content is not None and (not isinstance(content, str) or len(content.encode("utf-8")) > 32_000))
            or message.get("refusal") not in (None, "") or not isinstance(raw_calls, list)
            or not 1 <= len(raw_calls) <= _CALL_LIMIT):
            raise ValueError
        calls: list[AIToolCall] = []
        wire_calls: list[dict[str, object]] = []
        ids: set[str] = set()
        for raw in raw_calls:
            if not isinstance(raw, dict) or set(raw) != {"id", "type", "function"} or raw.get("type") != "function":
                raise ValueError
            fn = raw.get("function")
            if not isinstance(fn, dict) or set(fn) != {"name", "arguments"}:
                raise ValueError
            call = AIToolCall(call_id=raw.get("id"), name=fn.get("name"), arguments_json=fn.get("arguments"))
            _json_object(call.arguments_json)
            if call.name not in offered or call.call_id in ids:
                raise ValueError
            ids.add(call.call_id)
            calls.append(call)
            wire_calls.append({"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments_json}})
        assistant = {"role": "assistant", "content": content, "tool_calls": wire_calls}
        envelope = {"version": 1, "owner": str(owner_id), "connection": str(connection_id), "invocation": str(invocation_id), "configuration_version": configuration_version, "model": model_id, "fingerprint": fingerprint, "round": round_index, "assistant": assistant}
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > _STATE_LIMIT or _contains(envelope, secret):
            raise ValueError
        state = AIProviderState(provider=provider, model_id=model_id, payload_json=encoded)
        if any(_contains(call.model_dump(mode="python", warnings=False), secret) for call in calls):
            raise ValueError
        return ToolTurnResult(model_id=model_id, usage=usage, calls=tuple(calls), provider_state=state)
    if raw_calls not in (None, []) or reason not in {"stop", "length", "content_filter"}:
        raise ValueError
    refusal = message.get("refusal")
    finish = FinishReason.SUCCESS if reason == "stop" else FinishReason.LENGTH if reason == "length" else FinishReason.REFUSAL
    if refusal is not None:
        if not isinstance(refusal, str) or not refusal.strip():
            raise ValueError
        content, finish = refusal, FinishReason.REFUSAL
    elif reason == "content_filter":
        content, finish = "The model declined to provide a response.", FinishReason.REFUSAL
    if not isinstance(content, str) or not content.strip() or _contains(content, secret):
        raise ValueError
    final = GenerationResult(content=content, model_id=model_id, finish_reason=finish, usage=usage)
    return ToolTurnResult(model_id=model_id, usage=usage, final=final)


def _generate_tool_turn(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    key: SecretStr | None,
    request: ToolTurnRequest,
    timeout_seconds: int,
    *,
    provider: ProviderKind,
    base_url: str,
    native: bool,
    token_limit_field: str,
    preview: PreviewChannel | None = None,
) -> ToolTurnResult:
    try:
        if not isinstance(owner_id, UUID) or not isinstance(connection_id, UUID) or not isinstance(invocation_id, UUID) or type(configuration_version) is not int or configuration_version < 1:
            raise ValueError
        if (key is not None and not isinstance(key, SecretStr)) or type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValueError
        secret = key.get_secret_value() if key is not None else ""
        if provider == ProviderKind.OPENAI_API and not secret:
            raise ValueError
        if key is not None and not secret:
            raise ValueError
        if provider == ProviderKind.OPENAI_API:
            if base_url != "https://api.openai.com/v1" or not native or token_limit_field != "max_completion_tokens":
                raise ValueError
            destination = None
        else:
            if type(provider) is not ProviderKind or provider not in {ProviderKind.LOCAL, ProviderKind.GATEWAY} or native or token_limit_field != "max_tokens":
                raise ValueError
            destination = _endpoint(base_url).base_url
        checked = _checked(request)
        generation = checked.request
        transport = None if destination is None else {"provider": provider.value, "destination": destination}
        fingerprint = _fingerprint(generation, checked.tools, transport=transport)
        offered = {tool.name for tool in checked.tools}
        fields = generation.model_dump(mode="python", warnings=False)
        if _contains(fields, secret) or any(_contains(tool.model_dump(mode="python", warnings=False), secret) for tool in checked.tools) or any(_contains(e.model_dump(mode="python", warnings=False), secret) for e in checked.exchanges):
            raise ValueError
        messages: list[dict[str, object]] = [{"role": "system", "content": generation.system_instruction}]
        has_media = False
        for msg in generation.messages:
            content = _message_content(msg, ProviderKind.OPENAI_API)
            messages.append({"role": msg.role, "content": content})
            has_media = has_media or bool(msg.attachments)
        seen_ids: set[str] = set()
        for round_index, exchange in enumerate(checked.exchanges):
            assistant = _state_exchange(exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, model_id=generation.model_id, fingerprint=fingerprint, round_index=round_index, offered=offered, secret=secret, provider=provider)
            current = {call.call_id for call in exchange.calls}
            if current & seen_ids:
                raise ValueError
            seen_ids.update(current)
            messages.append(assistant)
            messages.extend({"role": "tool", "tool_call_id": output.call_id, "content": output.content} for output in exchange.outputs)
        payload: dict[str, object] = {"model": generation.model_id, "messages": messages, "tools": [_openai_tool(tool) for tool in checked.tools], "tool_choice": "auto", "parallel_tool_calls": True, "stream": preview is not None, "store": False, token_limit_field: generation.max_output_tokens}
        if preview is not None and native:
            payload["stream_options"] = {"include_usage": True}
        if generation.response_schema is not None:
            schema = generation.response_schema
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": schema.name, "strict": True, "schema": schema.json_schema}}
        if _contains(payload, secret):
            raise ValueError
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if not 1 <= len(body) <= (MAX_MEDIA_PROVIDER_REQUEST_BYTES if has_media else MAX_PROVIDER_REQUEST_BYTES):
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError, OutboundError):
        raise GenerationFailure("invalid_request") from None
    observer: TextDeltaPreview | None = None
    response: object
    try:
        headers = {"Authorization": f"Bearer {secret}"} if key is not None else {}
        media = {"max_request_bytes": MAX_MEDIA_PROVIDER_REQUEST_BYTES} if has_media else {}
        if preview is not None:
            response, observer = fetch_stream_response(
                base_url, "/chat/completions", headers=headers, timeout_seconds=min(timeout_seconds, 60),
                native=native, request_body=body, decoder=openai_response, preview=preview,
                private_values=(secret,) if secret else (), **media,
            )
        else:
            response = fetch_provider_json(base_url, "/chat/completions", headers=headers, timeout_seconds=min(timeout_seconds, 60), native=native, request_body=body, **media)
    except OutboundError as exc:
        raise GenerationFailure(exc.code, fallback_safe=exc.fallback_safe, status=exc.status) from None
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise GenerationFailure("invalid_response") from None
    try:
        result = _response(response, model_id=generation.model_id, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, fingerprint=fingerprint, round_index=len(checked.exchanges), tools=checked.tools, secret=secret, provider=provider)
        prior_ids = {call.call_id for exchange in checked.exchanges for call in exchange.calls}
        if any(call.call_id in prior_ids for call in result.calls):
            raise ValueError
        if observer is not None:
            if result.final is None or result.final.finish_reason != FinishReason.SUCCESS:
                observer.clear()
            else:
                _check_final_private_text(result.final.content, (secret,) if secret else ())
        return result
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        if observer is not None:
            observer.clear()
        raise GenerationFailure("invalid_response") from None


def generate_openai_tool_turn(
    owner_id: UUID, connection_id: UUID, invocation_id: UUID, configuration_version: int, key: SecretStr,
    request: ToolTurnRequest, timeout_seconds: int,
    *, preview: PreviewChannel | None = None,
) -> ToolTurnResult:
    """Send one OpenAI-native tool turn. Authorization remains with the caller."""
    return _generate_tool_turn(
        owner_id, connection_id, invocation_id, configuration_version, key, request, timeout_seconds,
        provider=ProviderKind.OPENAI_API, base_url="https://api.openai.com/v1", native=True,
        token_limit_field="max_completion_tokens", preview=preview,
    )
