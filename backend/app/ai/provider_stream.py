"""Bounded reconstruction of native provider SSE responses.

Only assistant text deltas reach the provisional projection. The reconstructed
response is still passed to the existing complete-response validators.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from app.ai.outbound import MAX_PROVIDER_REQUEST_BYTES, OutboundError, fetch_provider_events
from app.ai.stream_preview import PreviewChannel, TextDeltaPreview
from app.ai.subscription_sse import (
    MAX_EVENT_BYTES,
    MAX_STREAM_EVENTS,
    _finite_float,
    _invalid_constant,
    _lines,
    _object,
)

_MAX_RESPONSE_BYTES = 256 * 1024
_MAX_PARTS = 64
_MAX_CALLS = 4


def _events(chunks: Iterable[bytes]) -> Iterator[tuple[str, dict[str, Any] | str]]:
    """Decode complete SSE records, including the Chat Completions sentinel."""
    name, size, count = "", 0, 0
    data: list[str] = []
    for line in _lines(chunks, require_complete=True):
        if not line:
            if data:
                count += 1
                if count > MAX_STREAM_EVENTS:
                    raise ValueError
                raw = "\n".join(data)
                if raw == "[DONE]":
                    yield name or "message", raw
                else:
                    value = json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_constant,
                                       parse_float=_finite_float)
                    if not isinstance(value, dict):
                        raise ValueError
                    yield name or "message", value
            name, data, size = "", [], 0
            continue
        if line.startswith(":"):
            continue
        key, colon, value = line.partition(":")
        value = value.removeprefix(" ") if colon else ""
        if key == "event":
            if len(value.encode()) > 128:
                raise ValueError
            name = value
        elif key == "data":
            size += len(value.encode()) + 1
            if size > MAX_EVENT_BYTES:
                raise ValueError
            data.append(value)
    if data or name:
        raise ValueError


def _bounded(value: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > _MAX_RESPONSE_BYTES:
        raise ValueError
    return value


def fetch_stream_response(
    base_url: str, path: str, *, headers: dict[str, str], timeout_seconds: int,
    native: bool, request_body: bytes, decoder: Callable[[Iterable[bytes], TextDeltaPreview | None], dict[str, Any]],
    preview: PreviewChannel, private_values: tuple[str, ...], max_request_bytes: int = MAX_PROVIDER_REQUEST_BYTES,
) -> tuple[dict[str, Any], TextDeltaPreview]:
    """Keep the observer alive until the caller validates the complete response."""
    observer = TextDeltaPreview(preview, private_values)
    received = False
    success = False
    try:
        with fetch_provider_events(
            base_url, path, headers=headers, timeout_seconds=timeout_seconds, native=native,
            request_body=request_body, max_request_bytes=max_request_bytes,
        ) as chunks:
            def tracked() -> Iterator[bytes]:
                nonlocal received
                for chunk in chunks:
                    received = received or bool(chunk)
                    yield chunk

            response = decoder(tracked(), observer)
        success = True
        return response, observer
    except OutboundError as exc:
        if received:
            raise OutboundError(exc.code) from None
        raise
    finally:
        if not success:
            observer.clear()


def _text(value: object, preview: TextDeltaPreview | None) -> str:
    if not isinstance(value, str) or len(value.encode()) > _MAX_RESPONSE_BYTES:
        raise ValueError
    if preview is not None:
        preview.observe(value)
    return value


def _clear(preview: TextDeltaPreview | None) -> None:
    if preview is not None:
        preview.clear()


def openai_response(chunks: Iterable[bytes], preview: TextDeltaPreview | None) -> dict[str, Any]:
    content: list[str] = []
    refusal: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    reason: str | None = None
    usage: dict[str, Any] = {}
    done = False
    response_id: str | None = None
    total = 0
    for name, event in _events(chunks):
        if done or name != "message":
            raise ValueError
        if event == "[DONE]":
            if reason is None:
                raise ValueError
            done = True
            continue
        if not isinstance(event, dict) or event.get("error") is not None:
            raise ValueError
        current_id = event.get("id")
        if current_id is not None:
            if not isinstance(current_id, str) or (response_id is not None and current_id != response_id):
                raise ValueError
            response_id = current_id
        choices = event.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError
        if event.get("usage") is not None:
            if not isinstance(event["usage"], dict):
                raise ValueError
            usage = event["usage"]
        if not choices:
            if reason is None or not usage:
                raise ValueError
            continue
        if reason is not None:
            raise ValueError
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise ValueError
        delta = choice.get("delta")
        if not isinstance(delta, dict) or set(delta) - {
            "role", "content", "tool_calls", "refusal", "function_call", "audio",
            "reasoning", "reasoning_content", "annotations",
        }:
            raise ValueError
        if delta.get("role") not in (None, "assistant") or delta.get("function_call") is not None or delta.get("audio") is not None or delta.get("annotations") not in (None, []):
            raise ValueError
        raw_calls = delta.get("tool_calls")
        if raw_calls is not None:
            if not isinstance(raw_calls, list):
                raise ValueError
            if raw_calls:
                _clear(preview)
            for raw in raw_calls:
                if not isinstance(raw, dict) or set(raw) - {"index", "id", "type", "function"}:
                    raise ValueError
                index = raw.get("index")
                if type(index) is not int or not 0 <= index < _MAX_CALLS:
                    raise ValueError
                call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if raw.get("type") not in (None, "function"):
                    raise ValueError
                if raw.get("id") is not None:
                    if not isinstance(raw["id"], str) or call["id"]:
                        raise ValueError
                    call["id"] = raw["id"]
                fn = raw.get("function", {})
                if not isinstance(fn, dict) or set(fn) - {"name", "arguments"}:
                    raise ValueError
                for key in ("name", "arguments"):
                    if fn.get(key) is not None:
                        if not isinstance(fn[key], str):
                            raise ValueError
                        call["function"][key] += fn[key]
                        total += len(fn[key].encode())
        if delta.get("refusal") is not None:
            _clear(preview)
            value = _text(delta["refusal"], None)
            refusal.append(value)
            total += len(value.encode())
        if delta.get("content") is not None:
            value = _text(delta["content"], preview if not calls and not refusal else None)
            content.append(value)
            total += len(value.encode())
        if total > _MAX_RESPONSE_BYTES:
            raise ValueError
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish not in {"stop", "length", "content_filter", "tool_calls"}:
                raise ValueError
            reason = finish
            if finish != "stop":
                _clear(preview)
    if not done or reason is None or set(calls) != set(range(len(calls))):
        raise ValueError
    if (reason == "tool_calls") != bool(calls):
        raise ValueError
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content) if content else None}
    if calls:
        message["tool_calls"] = [calls[i] for i in range(len(calls))]
    if refusal:
        message["refusal"] = "".join(refusal)
    return _bounded({"choices": [{"message": message, "finish_reason": reason}], "usage": usage})


def anthropic_response(chunks: Iterable[bytes], preview: TextDeltaPreview | None) -> dict[str, Any]:
    message: dict[str, Any] | None = None
    blocks: list[dict[str, Any]] = []
    active: int | None = None
    arguments: list[str] = []
    finished = False
    stopped = False
    total = 0
    for name, event in _events(chunks):
        if not isinstance(event, dict) or name not in ("message", event.get("type")):
            raise ValueError
        kind = event.get("type")
        if stopped:
            raise ValueError
        if kind == "ping":
            continue
        if kind == "error":
            raise ValueError
        if kind == "message_start":
            raw = event.get("message")
            if message is not None or not isinstance(raw, dict) or raw.get("content") != [] or raw.get("stop_reason") is not None or raw.get("role") != "assistant" or raw.get("type") != "message":
                raise ValueError
            message = dict(raw)
            message["content"] = blocks
            continue
        if message is None or (finished and kind != "message_stop"):
            raise ValueError
        if kind == "content_block_start":
            index, block = event.get("index"), event.get("content_block")
            if type(index) is not int or index != len(blocks) or index >= _MAX_PARTS or active is not None or not isinstance(block, dict):
                raise ValueError
            block = dict(block)
            block_type = block.get("type")
            if block_type == "text":
                value = _text(block.get("text"), preview)
                total += len(value.encode())
            elif block_type == "tool_use":
                _clear(preview)
                if block.get("input") != {} or not isinstance(block.get("id"), str) or not isinstance(block.get("name"), str):
                    raise ValueError
                arguments = []
            elif block_type == "thinking":
                if not isinstance(block.get("thinking"), str) or not isinstance(block.get("signature", ""), str):
                    raise ValueError
            elif block_type == "redacted_thinking":
                if not isinstance(block.get("data"), str):
                    raise ValueError
            else:
                raise ValueError
            blocks.append(block)
            active = index
        elif kind == "content_block_delta":
            index, delta = event.get("index"), event.get("delta")
            if type(index) is not int or active != index or not isinstance(delta, dict):
                raise ValueError
            block = blocks[index]
            delta_type = delta.get("type")
            if block["type"] == "text" and delta_type == "text_delta" and set(delta) == {"type", "text"}:
                value = _text(delta["text"], preview)
                block["text"] += value
            elif block["type"] == "tool_use" and delta_type == "input_json_delta" and set(delta) == {"type", "partial_json"}:
                value = _text(delta["partial_json"], None)
                arguments.append(value)
            elif block["type"] == "thinking" and delta_type in {"thinking_delta", "signature_delta"}:
                field = "thinking" if delta_type == "thinking_delta" else "signature"
                if set(delta) != {"type", field}:
                    raise ValueError
                value = _text(delta[field], None)
                block[field] = block.get(field, "") + value
            else:
                raise ValueError
            total += len(value.encode())
        elif kind == "content_block_stop":
            index = event.get("index")
            if type(index) is not int or active != index:
                raise ValueError
            block = blocks[index]
            if block["type"] == "tool_use" and arguments:
                value = json.loads("".join(arguments), object_pairs_hook=_object, parse_constant=_invalid_constant, parse_float=_finite_float)
                if not isinstance(value, dict):
                    raise ValueError
                block["input"] = value
            active = None
        elif kind == "message_delta":
            delta, usage = event.get("delta"), event.get("usage")
            if active is not None or not isinstance(delta, dict) or set(delta) - {"stop_reason", "stop_sequence"} or not isinstance(delta.get("stop_reason"), str):
                raise ValueError
            if not isinstance(usage, dict):
                raise ValueError
            message.update(delta)
            previous = message.get("usage") or {}
            if not isinstance(previous, dict):
                raise ValueError
            message["usage"] = {**previous, **usage}
            finished = True
            if delta["stop_reason"] != "end_turn" and delta["stop_reason"] != "stop_sequence":
                _clear(preview)
        elif kind == "message_stop":
            if not finished or active is not None:
                raise ValueError
            stopped = True
        else:
            raise ValueError
        if total > _MAX_RESPONSE_BYTES:
            raise ValueError
    if not stopped or message is None:
        raise ValueError
    return _bounded(message)


def gemini_response(chunks: Iterable[bytes], preview: TextDeltaPreview | None) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    reason: str | None = None
    result: dict[str, Any] = {}
    candidate: dict[str, Any] = {}
    total = 0
    prompt_blocked = False
    for name, event in _events(chunks):
        if name != "message" or not isinstance(event, dict) or event.get("error") is not None or reason is not None or prompt_blocked:
            raise ValueError
        if set(event) - {"candidates", "usageMetadata", "modelVersion", "responseId", "promptFeedback", "modelStatus"}:
            raise ValueError
        for key in ("usageMetadata", "modelVersion", "responseId", "promptFeedback", "modelStatus"):
            if key in event:
                result[key] = event[key]
        candidates = event.get("candidates")
        feedback = event.get("promptFeedback")
        if (candidates is None or candidates == []) and isinstance(feedback, dict) and feedback.get("blockReason"):
            # Prompt blocking is a complete provider response without candidates.
            # Preserve it for the existing caller's refusal classification.
            _clear(preview)
            prompt_blocked = True
            if candidates == []:
                result["candidates"] = []
            continue
        if candidates is None:
            if "usageMetadata" not in event:
                raise ValueError
            continue
        if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
            raise ValueError
        current = candidates[0]
        if set(current) - {"content", "finishReason", "finishMessage", "safetyRatings", "citationMetadata", "tokenCount", "avgLogprobs", "groundingMetadata", "urlContextMetadata", "index"} or current.get("index", 0) != 0:
            raise ValueError
        candidate.update({k: v for k, v in current.items() if k != "content"})
        content = current.get("content")
        if content is not None:
            if not isinstance(content, dict) or set(content) - {"role", "parts"} or content.get("role", "model") != "model" or not isinstance(content.get("parts"), list):
                raise ValueError
            for raw in content["parts"]:
                if not isinstance(raw, dict) or set(raw) - {"text", "functionCall", "thought", "thoughtSignature"}:
                    raise ValueError
                if "thought" in raw and type(raw["thought"]) is not bool:
                    raise ValueError
                if "thoughtSignature" in raw and (not isinstance(raw["thoughtSignature"], str) or len(raw["thoughtSignature"].encode()) > 65_536):
                    raise ValueError
                if ("text" in raw) == ("functionCall" in raw):
                    raise ValueError
                if "functionCall" in raw:
                    _clear(preview)
                    if not isinstance(raw["functionCall"], dict):
                        raise ValueError
                else:
                    value = _text(raw["text"], preview if not raw.get("thought") else None)
                    total += len(value.encode())
                part = dict(raw)
                # Text deltas are fragments of a part. Preserve signatures and
                # function calls as separate parts for exact continuation replay.
                if (parts and "text" in part and "text" in parts[-1]
                    and "thoughtSignature" not in parts[-1]
                    and parts[-1].get("thought") == part.get("thought")):
                    parts[-1]["text"] += part["text"]
                    if "thoughtSignature" in part:
                        parts[-1]["thoughtSignature"] = part["thoughtSignature"]
                else:
                    parts.append(part)
                    if len(parts) > _MAX_PARTS:
                        raise ValueError
        finish = current.get("finishReason")
        if finish is not None:
            if not isinstance(finish, str) or not finish:
                raise ValueError
            reason = finish
            if finish != "STOP":
                _clear(preview)
        if total > _MAX_RESPONSE_BYTES:
            raise ValueError
    if prompt_blocked:
        return _bounded(result)
    if reason is None:
        raise ValueError
    candidate["content"] = {"role": "model", "parts": parts}
    result["candidates"] = [candidate]
    return _bounded(result)
