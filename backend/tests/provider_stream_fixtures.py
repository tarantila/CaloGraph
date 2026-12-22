"""Adapt existing synthetic JSON provider mocks to streaming integration tests.

The real transport is never called here. Dedicated stream tests replace this
fixture's transport with protocol-level streams of their own.
"""

import json
from contextlib import contextmanager
from functools import partial

from app.ai import anthropic_tools, gemini_tools, generation, openai_tools
from app.ai.outbound import OutboundError, fetch_provider_json


def _frame(value, name=None):
    raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return ((f"event: {name}\n" if name else "") + f"data: {raw}\n\n").encode()


def _openai(response):
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ValueError
    delta = dict(message)
    calls = delta.get("tool_calls")
    if calls is not None:
        if not isinstance(calls, list) or any(not isinstance(call, dict) for call in calls):
            raise ValueError
        delta["tool_calls"] = [{**call, "index": index} for index, call in enumerate(calls)]
    yield _frame({"choices": [{"index": 0, "delta": delta, "finish_reason": choice.get("finish_reason")}]})
    if response.get("usage"):
        yield _frame({"choices": [], "usage": response["usage"]})
    yield _frame("[DONE]")


def _anthropic(response, *, tool):
    message = dict(response)
    content = message.pop("content", None)
    reason = message.pop("stop_reason", None)
    stop_sequence = message.pop("stop_sequence", None)
    usage = message.pop("usage", {})
    if not isinstance(content, list) or not isinstance(usage, dict):
        raise ValueError
    if not tool:
        message = {"type": "message", "role": "assistant", "model": "synthetic", **message}
    message.update({"content": [], "stop_reason": None, "usage": {}})

    def event(name, **fields):
        return _frame({"type": name, **fields}, name)

    yield event("message_start", message=message)
    for index, raw in enumerate(content):
        if not isinstance(raw, dict):
            raise ValueError
        block = dict(raw)
        kind = block.get("type")
        if kind == "text":
            value = block.get("text")
            block["text"] = ""
            yield event("content_block_start", index=index, content_block=block)
            yield event("content_block_delta", index=index, delta={"type": "text_delta", "text": value})
        elif kind == "tool_use":
            value = block.get("input")
            block["input"] = {}
            yield event("content_block_start", index=index, content_block=block)
            yield event("content_block_delta", index=index, delta={
                "type": "input_json_delta", "partial_json": json.dumps(value, ensure_ascii=False, separators=(",", ":")),
            })
        else:
            yield event("content_block_start", index=index, content_block=block)
        yield event("content_block_stop", index=index)
    yield event("message_delta", delta={"stop_reason": reason, "stop_sequence": stop_sequence}, usage=usage)
    yield event("message_stop")


def _gemini(response):
    yield _frame(response)


@contextmanager
def synthetic_provider_stream(base_url, path, *, headers, timeout_seconds, native, request_body, **kwargs):
    payload = json.loads(request_body)
    tool = bool(payload.get("tools"))
    if base_url == "https://api.anthropic.com/v1":
        module = anthropic_tools if tool else generation
        decoder = partial(_anthropic, tool=tool)
    elif base_url == "https://generativelanguage.googleapis.com/v1beta":
        module = gemini_tools if tool else generation
        decoder = _gemini
        path = path.replace(":streamGenerateContent", ":generateContent")
    else:
        module = openai_tools if tool else generation
        decoder = _openai
    mocked = module.fetch_provider_json
    if mocked is fetch_provider_json:
        raise AssertionError("Unmocked provider stream attempted in a test")
    try:
        response = mocked(
            base_url, path, headers=headers, timeout_seconds=timeout_seconds, native=native,
            request_body=request_body, **kwargs,
        )
    except generation.GenerationFailure as exc:
        if exc.code in {"destination_blocked", "timeout", "unavailable", "invalid_response", "authentication", "rate_limited", "http_error"}:
            raise OutboundError(exc.code, status=exc.status, fallback_safe=exc.fallback_safe) from None
        raise
    if not isinstance(response, dict):
        raise ValueError
    yield iter(decoder(response))
