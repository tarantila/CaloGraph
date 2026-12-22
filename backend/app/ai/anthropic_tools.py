"""Private, stateless Anthropic native tool-use transport."""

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
    fetch_provider_json,
)
from app.ai.provider_stream import anthropic_response, fetch_stream_response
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


def _fingerprint(request: GenerationRequest, tools: tuple[AIToolDefinition, ...]) -> str:
    data = {"request": request.model_dump(mode="json"), "tools": [tool.model_dump(mode="json") for tool in tools]}
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _wire_tool(tool: AIToolDefinition) -> dict[str, object]:
    return {"name": tool.name, "description": tool.description, "input_schema": tool.parameters}


def _text_block(block: object) -> bool:
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and set(block) in ({"type", "text"}, {"type", "text", "citations"})
        and isinstance(block.get("text"), str)
        and ("citations" not in block or block["citations"] in (None, []))
    )


def _state_exchange(
    exchange: AIToolExchange, *, owner_id: UUID, connection_id: UUID,
    invocation_id: UUID, configuration_version: int, model_id: str,
    fingerprint: str, round_index: int, offered: set[str], secret: str,
) -> list[dict[str, object]]:
    state = exchange.state
    if state.provider != ProviderKind.ANTHROPIC or state.model_id != model_id:
        raise ValueError
    envelope = _json_object(state.payload_json)
    expected = {"version", "owner", "connection", "invocation", "configuration_version", "model", "fingerprint", "round", "content"}
    if set(envelope) != expected or type(envelope.get("version")) is not int or envelope["version"] != 1:
        raise ValueError
    if (envelope.get("owner") != str(owner_id) or envelope.get("connection") != str(connection_id)
        or envelope.get("invocation") != str(invocation_id)
        or type(envelope.get("configuration_version")) is not int or envelope["configuration_version"] != configuration_version
        or type(envelope.get("round")) is not int or envelope["round"] != round_index
        or envelope.get("model") != model_id or envelope.get("fingerprint") != fingerprint):
        raise ValueError
    content = envelope.get("content")
    if not isinstance(content, list) or not 1 <= len(content) <= 64:
        raise ValueError
    calls: list[AIToolCall] = []
    ids: set[str] = set()
    for block in content:
        if not isinstance(block, dict):
            raise ValueError
        if _text_block(block):
            if len(block["text"].encode()) > 32_000:
                raise ValueError
        elif block.get("type") == "tool_use" and set(block) in ({"type", "id", "name", "input"}, {"type", "id", "name", "input", "caller"}):
            if "caller" in block and block["caller"] != {"type": "direct"}:
                raise ValueError
            call = AIToolCall(call_id=block["id"], name=block["name"], arguments_json=json.dumps(block["input"], ensure_ascii=False, separators=(",", ":"), allow_nan=False))
            _json_object(call.arguments_json)
            if call.name not in offered or call.call_id in ids:
                raise ValueError
            ids.add(call.call_id)
            calls.append(call)
        else:
            raise ValueError
    if not calls or len(calls) > _CALL_LIMIT or tuple(calls) != exchange.calls or _contains(envelope, secret):
        raise ValueError
    if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()) > _STATE_LIMIT:
        raise ValueError
    return content


def validate_anthropic_tool_continuation(
    owner_id: UUID, connection_id: UUID, invocation_id: UUID,
    configuration_version: int, key: SecretStr, request: ToolTurnRequest,
    continuation: ToolTurnResult,
) -> None:
    """Validate API-native continuation before a caller executes any tool read."""
    try:
        if not isinstance(key, SecretStr) or type(continuation) is not ToolTurnResult:
            raise ValueError
        secret = key.get_secret_value()
        if not secret:
            raise ValueError
        checked = _checked(request)
        result = ToolTurnResult.model_validate(continuation.model_dump(mode="python", warnings=False), strict=True)
        generation = checked.request
        if result.final is not None or result.model_id != generation.model_id or result.provider_state is None:
            raise ValueError
        fingerprint = _fingerprint(generation, checked.tools)
        offered = {tool.name for tool in checked.tools}
        seen: set[str] = set()
        for round_index, exchange in enumerate(checked.exchanges):
            _state_exchange(exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, model_id=generation.model_id, fingerprint=fingerprint, round_index=round_index, offered=offered, secret=secret)
            ids = {call.call_id for call in exchange.calls}
            if seen & ids:
                raise ValueError
            seen.update(ids)
        if result.provider_state.provider != ProviderKind.ANTHROPIC:
            raise ValueError
        current = AIToolExchange(calls=result.calls, outputs=tuple(AIToolOutput(call_id=c.call_id, content="") for c in result.calls), state=result.provider_state)
        _state_exchange(current, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, model_id=generation.model_id, fingerprint=fingerprint, round_index=len(checked.exchanges), offered=offered, secret=secret)
        if seen & {call.call_id for call in result.calls}:
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        raise GenerationFailure("invalid_response") from None


def _response(response: object, *, owner_id: UUID, connection_id: UUID, invocation_id: UUID, configuration_version: int, request: GenerationRequest, tools: tuple[AIToolDefinition, ...], fingerprint: str, round_index: int, secret: str) -> ToolTurnResult:
    if (not isinstance(response, dict)
        or set(response) - {"id", "type", "role", "model", "content", "stop_reason", "stop_sequence", "usage", "container", "context_management"}
        or response.get("type") != "message" or response.get("role") != "assistant"
        or not isinstance(response.get("model"), str) or not response["model"]
        or response.get("container") is not None or response.get("context_management") is not None):
        raise ValueError
    content = response.get("content")
    if not isinstance(content, list) or not 1 <= len(content) <= 64 or _contains(content, secret):
        raise ValueError
    usage_data = response.get("usage") or {}
    if not isinstance(usage_data, dict):
        raise ValueError
    usage = ProviderUsage(input_tokens=_count(usage_data.get("input_tokens")), output_tokens=_count(usage_data.get("output_tokens")))
    reason = response.get("stop_reason")
    if reason == "tool_use":
        ids: set[str] = set()
        calls: list[AIToolCall] = []
        for block in content:
            if not isinstance(block, dict):
                raise ValueError
            if _text_block(block):
                if len(block["text"].encode()) > 32_000:
                    raise ValueError
            elif block.get("type") == "tool_use" and set(block) in ({"type", "id", "name", "input"}, {"type", "id", "name", "input", "caller"}):
                if "caller" in block and block["caller"] != {"type": "direct"}:
                    raise ValueError
                if block["name"] not in {t.name for t in tools}:
                    raise ValueError
                args = json.dumps(block["input"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                _json_object(args)
                call = AIToolCall(call_id=block["id"], name=block["name"], arguments_json=args)
                if call.call_id in ids:
                    raise ValueError
                ids.add(call.call_id)
                calls.append(call)
            else:
                raise ValueError
        if not calls or len(calls) > _CALL_LIMIT:
            raise ValueError
        envelope = {"version": 1, "owner": str(owner_id), "connection": str(connection_id), "invocation": str(invocation_id), "configuration_version": configuration_version, "model": request.model_id, "fingerprint": fingerprint, "round": round_index, "content": content}
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode()) > _STATE_LIMIT or _contains(envelope, secret) or any(_contains(c.model_dump(mode="python", warnings=False), secret) for c in calls):
            raise ValueError
        state = AIProviderState(provider=ProviderKind.ANTHROPIC, model_id=request.model_id, payload_json=encoded)
        return ToolTurnResult(model_id=request.model_id, usage=usage, calls=tuple(calls), provider_state=state)
    if any(not _text_block(block) for block in content):
        raise ValueError
    text = "".join(block["text"] for block in content)
    if reason not in {"end_turn", "max_tokens", "refusal"} or not text.strip() or _contains(text, secret):
        raise ValueError
    finish = FinishReason.SUCCESS if reason == "end_turn" else FinishReason.LENGTH if reason == "max_tokens" else FinishReason.REFUSAL
    final = GenerationResult(content=text, model_id=request.model_id, usage=usage, finish_reason=finish)
    return ToolTurnResult(model_id=request.model_id, usage=usage, final=final)


def generate_anthropic_tool_turn(owner_id: UUID, connection_id: UUID, invocation_id: UUID, configuration_version: int, key: SecretStr, request: ToolTurnRequest, timeout_seconds: int, *, preview: PreviewChannel | None = None) -> ToolTurnResult:
    """Send one Anthropic Messages API tool turn. Authorization remains with the caller."""
    try:
        if not isinstance(owner_id, UUID) or not isinstance(connection_id, UUID) or not isinstance(invocation_id, UUID) or type(configuration_version) is not int or configuration_version < 1:
            raise ValueError
        if not isinstance(key, SecretStr) or type(timeout_seconds) is not int or timeout_seconds < 1:
            raise ValueError
        secret = key.get_secret_value()
        if not secret:
            raise ValueError
        checked = _checked(request)
        generation = checked.request
        fingerprint = _fingerprint(generation, checked.tools)
        if _contains(generation.model_dump(mode="python", warnings=False), secret) or any(_contains(x.model_dump(mode="python", warnings=False), secret) for x in (*checked.tools, *checked.exchanges)):
            raise ValueError
        messages: list[dict[str, object]] = []
        has_media = False
        for message in generation.messages:
            messages.append({"role": message.role, "content": _message_content(message, ProviderKind.ANTHROPIC)})
            has_media = has_media or bool(message.attachments)
        seen: set[str] = set()
        offered = {tool.name for tool in checked.tools}
        for index, exchange in enumerate(checked.exchanges):
            blocks = _state_exchange(exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, model_id=generation.model_id, fingerprint=fingerprint, round_index=index, offered=offered, secret=secret)
            ids = {call.call_id for call in exchange.calls}
            if seen & ids:
                raise ValueError
            seen.update(ids)
            if tuple(output.call_id for output in exchange.outputs) != tuple(call.call_id for call in exchange.calls) or _contains(exchange.outputs, secret):
                raise ValueError
            messages.append({"role": "assistant", "content": blocks})
            messages.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": output.call_id, "content": output.content, **({"is_error": True} if output.is_error else {})} for output in exchange.outputs]})
        payload: dict[str, object] = {"model": generation.model_id, "system": generation.system_instruction, "messages": messages, "max_tokens": generation.max_output_tokens, "tools": [_wire_tool(tool) for tool in checked.tools], "stream": preview is not None}
        if generation.response_schema is not None:
            payload["output_config"] = {"format": {"type": "json_schema", "schema": generation.response_schema.json_schema}}
        if _contains(payload, secret):
            raise ValueError
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if not 1 <= len(body) <= (MAX_MEDIA_PROVIDER_REQUEST_BYTES if has_media else MAX_PROVIDER_REQUEST_BYTES):
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        raise GenerationFailure("invalid_request") from None
    observer: TextDeltaPreview | None = None
    response: object
    try:
        headers = {"x-api-key": secret, "anthropic-version": "2023-06-01"}
        media = {"max_request_bytes": MAX_MEDIA_PROVIDER_REQUEST_BYTES} if has_media else {}
        if preview is not None:
            response, observer = fetch_stream_response(
                "https://api.anthropic.com/v1", "/messages", headers=headers,
                timeout_seconds=min(timeout_seconds, 60), native=True, request_body=body,
                decoder=anthropic_response, preview=preview, private_values=(secret,), **media,
            )
        else:
            response = fetch_provider_json("https://api.anthropic.com/v1", "/messages", headers=headers, timeout_seconds=min(timeout_seconds, 60), native=True, request_body=body, **media)
    except OutboundError as exc:
        raise GenerationFailure(exc.code, fallback_safe=exc.fallback_safe, status=exc.status) from None
    except ValueError:
        # A JSON decoder can reject oversized integer literals with ValueError.
        raise GenerationFailure("invalid_response") from None
    try:
        result = _response(response, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id, configuration_version=configuration_version, request=generation, tools=checked.tools, fingerprint=fingerprint, round_index=len(checked.exchanges), secret=secret)
        if {call.call_id for call in result.calls} & {call.call_id for exchange in checked.exchanges for call in exchange.calls}:
            raise ValueError
        if observer is not None:
            if result.final is None or result.final.finish_reason != FinishReason.SUCCESS:
                observer.clear()
            else:
                _check_final_private_text(result.final.content, (secret,))
        return result
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        if observer is not None:
            observer.clear()
        raise GenerationFailure("invalid_response") from None
