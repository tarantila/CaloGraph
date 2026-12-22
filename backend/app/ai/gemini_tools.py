"""Private, stateless Gemini generateContent function-call transport."""

from __future__ import annotations

import hashlib
import json
import math
import re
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
from app.ai.provider_stream import fetch_stream_response, gemini_response
from app.ai.stream_preview import PreviewChannel, TextDeltaPreview
from app.ai.subscription_generation import _check_final_private_text

_STATE_LIMIT = 65_536
_CALL_LIMIT = 4
_PART_LIMIT = 64
_MODEL_ID = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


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
    elif value is not None and (
        type(value) not in {str, int, float, bool}
        or (isinstance(value, float) and not math.isfinite(value))
    ):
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
    if not _MODEL_ID.fullmatch(base.model_id):
        raise ValueError
    return ToolTurnRequest.model_validate(
        {**checked.model_dump(mode="python", warnings=False), "request": base}, strict=True,
    )


def _fingerprint(request: GenerationRequest, tools: tuple[AIToolDefinition, ...]) -> str:
    data = {"request": request.model_dump(mode="json"), "tools": [tool.model_dump(mode="json") for tool in tools]}
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _call_records(parts: object, offered: set[str], round_index: int, *, allow_empty: bool = False) -> list[tuple[AIToolCall, str | None, int]]:
    if not isinstance(parts, list) or (not parts and not allow_empty) or len(parts) > _PART_LIMIT:
        raise ValueError
    calls: list[tuple[AIToolCall, str | None, int]] = []
    ids: set[str] = set()
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            raise ValueError
        annotations = set(part) - {"text", "functionCall", "thought", "thoughtSignature"}
        if annotations or ("thought" in part and type(part["thought"]) is not bool):
            raise ValueError
        if "thoughtSignature" in part and (not isinstance(part["thoughtSignature"], str) or len(part["thoughtSignature"].encode("utf-8")) > _STATE_LIMIT):
            raise ValueError
        has_text, has_call = "text" in part, "functionCall" in part
        if has_text == has_call:
            raise ValueError
        if has_text:
            if not isinstance(part["text"], str) or len(part["text"].encode("utf-8")) > 32_000:
                raise ValueError
            continue
        raw = part["functionCall"]
        if not isinstance(raw, dict) or set(raw) - {"name", "args", "id"} or not {"name"} <= set(raw):
            raise ValueError
        name, args, native_id = raw["name"], raw.get("args", {}), raw.get("id")
        if not isinstance(name, str) or name not in offered:
            raise ValueError
        if native_id is not None and (not isinstance(native_id, str) or not native_id or len(native_id) > 128):
            raise ValueError
        if not isinstance(args, dict):
            raise ValueError
        args_json = json.dumps(args, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        _json_object(args_json)
        call_id = native_id if native_id is not None else f"gemini-{round_index}-{index}"
        call = AIToolCall(call_id=call_id, name=name, arguments_json=args_json)
        if call.call_id in ids:
            raise ValueError
        ids.add(call.call_id)
        calls.append((call, native_id, index))
    return calls


def _state_parts(
    exchange: AIToolExchange, *, owner_id: UUID, connection_id: UUID,
    invocation_id: UUID, configuration_version: int, model_id: str,
    fingerprint: str, round_index: int, offered: set[str], secret: str,
) -> list[dict[str, object]]:
    state = exchange.state
    if state.provider != ProviderKind.GEMINI or state.model_id != model_id:
        raise ValueError
    envelope = _json_object(state.payload_json)
    expected = {"version", "owner", "connection", "invocation", "configuration_version", "model", "fingerprint", "round", "parts"}
    if set(envelope) != expected or type(envelope.get("version")) is not int or envelope["version"] != 1:
        raise ValueError
    if (
        envelope.get("owner") != str(owner_id) or envelope.get("connection") != str(connection_id)
        or envelope.get("invocation") != str(invocation_id)
        or type(envelope.get("configuration_version")) is not int
        or envelope["configuration_version"] != configuration_version
        or envelope.get("model") != model_id or envelope.get("fingerprint") != fingerprint
        or type(envelope.get("round")) is not int or envelope["round"] != round_index
    ):
        raise ValueError
    parts = envelope.get("parts")
    if not isinstance(parts, list):
        raise ValueError
    records = _call_records(parts, offered, round_index)
    if tuple(call for call, _, _ in records) != exchange.calls or _contains(envelope, secret):
        raise ValueError
    if len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")) > _STATE_LIMIT:
        raise ValueError
    return parts  # exact accepted model parts are replayed unchanged


def validate_gemini_tool_continuation(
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
        for index, exchange in enumerate(checked.exchanges):
            _state_parts(exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id,
                         configuration_version=configuration_version, model_id=generation.model_id,
                         fingerprint=fingerprint, round_index=index, offered=offered, secret=secret)
            current = {call.call_id for call in exchange.calls}
            if seen & current:
                raise ValueError
            seen.update(current)
            if _contains(exchange.outputs, secret):
                raise ValueError
        if result.provider_state.provider != ProviderKind.GEMINI:
            raise ValueError
        current_exchange = AIToolExchange(
            calls=result.calls,
            outputs=tuple(AIToolOutput(call_id=call.call_id, content="") for call in result.calls),
            state=result.provider_state,
        )
        _state_parts(current_exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id,
                     configuration_version=configuration_version, model_id=generation.model_id,
                     fingerprint=fingerprint, round_index=len(checked.exchanges), offered=offered, secret=secret)
        if seen & {call.call_id for call in result.calls}:
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        raise GenerationFailure("invalid_response") from None


def _response(
    response: object, *, owner_id: UUID, connection_id: UUID, invocation_id: UUID,
    configuration_version: int, request: GenerationRequest, tools: tuple[AIToolDefinition, ...],
    fingerprint: str, round_index: int, secret: str,
) -> ToolTurnResult:
    if not isinstance(response, dict) or set(response) - {"candidates", "usageMetadata", "modelVersion", "responseId", "promptFeedback", "modelStatus"}:
        raise ValueError
    if response.get("modelStatus") is not None and not isinstance(response["modelStatus"], dict):
        raise ValueError
    if _contains(response, secret):
        raise ValueError
    prompt_feedback = response.get("promptFeedback")
    prompt_blocked_reasons = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "IMAGE_SAFETY", "SPII", "RECITATION", "OTHER"}
    candidate_blocked_reasons = prompt_blocked_reasons - {"OTHER"}
    if isinstance(prompt_feedback, dict) and prompt_feedback.get("blockReason") in prompt_blocked_reasons:
        usage_data = response.get("usageMetadata") or {}
        if not isinstance(usage_data, dict):
            raise ValueError
        usage = ProviderUsage(input_tokens=_count(usage_data.get("promptTokenCount")), output_tokens=_count(usage_data.get("candidatesTokenCount")))
        return ToolTurnResult(
            model_id=request.model_id, usage=usage,
            final=GenerationResult(content="The model declined to provide a response.", model_id=request.model_id,
                                   usage=usage, finish_reason=FinishReason.REFUSAL),
        )
    candidates = response.get("candidates")
    if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
        raise ValueError
    candidate = candidates[0]
    if set(candidate) - {"content", "finishReason", "finishMessage", "safetyRatings", "citationMetadata", "tokenCount", "avgLogprobs", "groundingMetadata", "urlContextMetadata", "index"}:
        raise ValueError
    reason = candidate.get("finishReason")
    if reason in candidate_blocked_reasons:
        usage_data = response.get("usageMetadata") or {}
        if not isinstance(usage_data, dict):
            raise ValueError
        usage = ProviderUsage(input_tokens=_count(usage_data.get("promptTokenCount")), output_tokens=_count(usage_data.get("candidatesTokenCount")))
        return ToolTurnResult(
            model_id=request.model_id, usage=usage,
            final=GenerationResult(content="The model declined to provide a response.", model_id=request.model_id,
                                   usage=usage, finish_reason=FinishReason.REFUSAL),
        )
    content = candidate.get("content")
    if not isinstance(content, dict) or content.get("role", "model") != "model" or set(content) - {"role", "parts"}:
        raise ValueError
    parts = content.get("parts")
    if not isinstance(parts, list):
        raise ValueError
    offered = {tool.name for tool in tools}
    records = _call_records(parts, offered, round_index, allow_empty=True)
    usage_data = response.get("usageMetadata") or {}
    if not isinstance(usage_data, dict):
        raise ValueError
    usage = ProviderUsage(input_tokens=_count(usage_data.get("promptTokenCount")), output_tokens=_count(usage_data.get("candidatesTokenCount")))
    calls = [call for call, _, _ in records]
    if calls:
        if reason != "STOP" or len(calls) > _CALL_LIMIT:
            raise ValueError
        envelope = {"version": 1, "owner": str(owner_id), "connection": str(connection_id), "invocation": str(invocation_id),
                    "configuration_version": configuration_version, "model": request.model_id, "fingerprint": fingerprint,
                    "round": round_index, "parts": parts}
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode("utf-8")) > _STATE_LIMIT or _contains(envelope, secret):
            raise ValueError
        state = AIProviderState(provider=ProviderKind.GEMINI, model_id=request.model_id, payload_json=encoded)
        if any(_contains(call.model_dump(mode="python", warnings=False), secret) for call in calls):
            raise ValueError
        return ToolTurnResult(model_id=request.model_id, usage=usage, calls=tuple(calls), provider_state=state)
    text = "".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
    if reason == "MAX_TOKENS":
        finish = FinishReason.LENGTH
    elif reason == "STOP":
        finish = FinishReason.SUCCESS
    else:
        raise ValueError
    if not isinstance(text, str) or not text.strip() or _contains(text, secret):
        raise ValueError
    return ToolTurnResult(model_id=request.model_id, usage=usage,
                          final=GenerationResult(content=text, model_id=request.model_id, usage=usage, finish_reason=finish))


def generate_gemini_tool_turn(
    owner_id: UUID, connection_id: UUID, invocation_id: UUID, configuration_version: int,
    key: SecretStr, request: ToolTurnRequest, timeout_seconds: int,
    *, preview: PreviewChannel | None = None,
) -> ToolTurnResult:
    """Send one Gemini generateContent function-call turn; authorization remains with the caller."""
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
        fields = generation.model_dump(mode="python", warnings=False)
        if _contains(fields, secret) or any(_contains(tool.model_dump(mode="python", warnings=False), secret) for tool in checked.tools) or any(_contains(exchange.model_dump(mode="python", warnings=False), secret) for exchange in checked.exchanges):
            raise ValueError
        contents: list[dict[str, object]] = []
        has_media = False
        for message in generation.messages:
            message_content = _message_content(message, ProviderKind.GEMINI)
            parts = message_content if isinstance(message_content, list) else [{"text": message_content}]
            contents.append({"role": "model" if message.role == "assistant" else "user", "parts": parts})
            has_media = has_media or bool(message.attachments)
        offered = {tool.name for tool in checked.tools}
        seen_ids: set[str] = set()
        for index, exchange in enumerate(checked.exchanges):
            parts = _state_parts(exchange, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id,
                                 configuration_version=configuration_version, model_id=generation.model_id,
                                 fingerprint=fingerprint, round_index=index, offered=offered, secret=secret)
            records = _call_records(parts, offered, index)
            current = {call.call_id for call, _, _ in records}
            if current & seen_ids:
                raise ValueError
            seen_ids.update(current)
            if tuple(output.call_id for output in exchange.outputs) != tuple(call.call_id for call in exchange.calls) or _contains(exchange.outputs, secret):
                raise ValueError
            contents.append({"role": "model", "parts": parts})
            responses: list[dict[str, object]] = []
            for (call, native_id, _), output in zip(records, exchange.outputs, strict=True):
                response_value = {"error": output.content} if output.is_error else {"output": output.content}
                function_response: dict[str, object] = {"name": call.name, "response": response_value}
                if native_id is not None:
                    function_response["id"] = native_id
                responses.append({"functionResponse": function_response})
            contents.append({"role": "user", "parts": responses})
        generation_config: dict[str, object] = {"maxOutputTokens": generation.max_output_tokens, "candidateCount": 1}
        if generation.response_schema is not None:
            generation_config.update({"responseMimeType": "application/json", "responseJsonSchema": generation.response_schema.json_schema})
        payload: dict[str, object] = {
            "systemInstruction": {"parts": [{"text": generation.system_instruction}]},
            "contents": contents,
            "tools": [{"functionDeclarations": [{"name": tool.name, "description": tool.description, "parametersJsonSchema": tool.parameters} for tool in checked.tools]}],
            "toolConfig": {"functionCallingConfig": {"mode": "AUTO"}},
            "generationConfig": generation_config,
        }
        if _contains(payload, secret):
            raise ValueError
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if not 1 <= len(body) <= (MAX_MEDIA_PROVIDER_REQUEST_BYTES if has_media else MAX_PROVIDER_REQUEST_BYTES):
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError, OverflowError):
        raise GenerationFailure("invalid_request") from None
    observer: TextDeltaPreview | None = None
    response: object
    try:
        media = {"max_request_bytes": MAX_MEDIA_PROVIDER_REQUEST_BYTES} if has_media else {}
        if preview is not None:
            response, observer = fetch_stream_response(
                _BASE_URL, f"/models/{generation.model_id}:streamGenerateContent",
                headers={"x-goog-api-key": secret}, timeout_seconds=min(timeout_seconds, 60), native=True,
                request_body=body, decoder=gemini_response, preview=preview, private_values=(secret,), **media,
            )
        else:
            response = fetch_provider_json(
                _BASE_URL, f"/models/{generation.model_id}:generateContent",
                headers={"x-goog-api-key": secret}, timeout_seconds=min(timeout_seconds, 60), native=True,
                request_body=body, **media,
            )
    except OutboundError as exc:
        raise GenerationFailure(exc.code, fallback_safe=exc.fallback_safe, status=exc.status) from None
    except ValueError:
        # Common response JSON decoding may reject oversized integer literals.
        raise GenerationFailure("invalid_response") from None
    try:
        result = _response(response, owner_id=owner_id, connection_id=connection_id, invocation_id=invocation_id,
                           configuration_version=configuration_version, request=generation, tools=checked.tools,
                           fingerprint=fingerprint, round_index=len(checked.exchanges), secret=secret)
        prior_ids = {call.call_id for exchange in checked.exchanges for call in exchange.calls}
        if any(call.call_id in prior_ids for call in result.calls):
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
