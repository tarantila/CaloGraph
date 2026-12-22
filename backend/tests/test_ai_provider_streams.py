"""Provider streams publish only provisional answer text and reconstruct tool turns."""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.provider_stream as transport
import app.ai.stream_preview as projection
from app.ai import anthropic_tools, compatible_tools, gemini_tools, generation, openai_tools
from app.ai.contracts import AIToolExchange, AIToolOutput, FinishReason, ProviderKind
from app.ai.outbound import OutboundError
from tests.test_ai_openai_tools import _request

KEY = "synthetic-provider-private"
KINDS = [ProviderKind.OPENAI_API, ProviderKind.ANTHROPIC, ProviderKind.GEMINI, ProviderKind.LOCAL, ProviderKind.GATEWAY]
RAW = '{"nested":{"text":"hidden"},"text":"Hello \\uD83C\\uDF4E \\"quote\\" \\\\ end\\n","findings":[]}'
PREFIX = '{"nested":{"text":"hidden"},"text":"Hello '


class Channel:
    def __init__(self):
        self.values = []
        self.cleared = False
        self.rounds = 0

    def begin(self):
        self.rounds += 1
        self.cleared = False
        return self

    def publish(self, value):
        self.values.append(value)

    def clear(self):
        self.cleared = True


@pytest.fixture
def clock(monkeypatch):
    ticks = iter(range(100000))
    monkeypatch.setattr(projection, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 2))


def frame(data, name=None):
    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ((f"event: {name}\n" if name else "") + f"data: {data}\n\n").encode()


def frames(kind, *, tool=False, raw=RAW):
    first = '{"text":"Checking' if tool else PREFIX
    rest = "" if tool else raw[len(PREFIX):]
    if kind in (ProviderKind.OPENAI_API, ProviderKind.LOCAL, ProviderKind.GATEWAY):
        def chunk(delta, reason=None):
            return frame({"id": "synthetic-response", "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]})
        result = [chunk({"role": "assistant", "content": first})]
        if tool:
            result.extend([
                chunk({"tool_calls": [{"index": 0, "id": "call-1", "type": "function",
                                       "function": {"name": "tool_0", "arguments": '{"date":'}}]}),
                chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"2026-01-01"}'}}]}),
            ])
        else:
            result.append(chunk({"content": rest}))
        result.extend([chunk({}, "tool_calls" if tool else "stop"),
                       frame({"id": "synthetic-response", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 3}}),
                       frame("[DONE]")])
        return result
    if kind == ProviderKind.ANTHROPIC:
        def ev(name, **fields):
            return frame({"type": name, **fields}, name)
        result = [
            ev("message_start", message={"type": "message", "role": "assistant", "model": "claude-test", "content": [],
                                         "stop_reason": None, "usage": {"input_tokens": 9}}),
            ev("content_block_start", index=0, content_block={"type": "text", "text": ""}),
            ev("content_block_delta", index=0, delta={"type": "text_delta", "text": first}),
        ]
        if not tool:
            result.append(ev("content_block_delta", index=0, delta={"type": "text_delta", "text": rest}))
        result.append(ev("content_block_stop", index=0))
        if tool:
            result.extend([
                ev("content_block_start", index=1, content_block={"type": "tool_use", "id": "call-1", "name": "tool_0", "input": {}}),
                ev("content_block_delta", index=1, delta={"type": "input_json_delta", "partial_json": '{"date":"2026-01-01"}'}),
                ev("content_block_stop", index=1),
            ])
        result.extend([ev("message_delta", delta={"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
                          usage={"output_tokens": 3}), ev("message_stop")])
        return result
    def candidate(parts=None, finish=None):
        value = {}
        if parts is not None:
            value["content"] = {"role": "model", "parts": parts}
        if finish:
            value["finishReason"] = finish
        return frame({"candidates": [value], "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 3}})
    result = [candidate([{"text": first}])]
    if tool:
        result.append(candidate([{"functionCall": {"id": "call-1", "name": "tool_0", "args": {"date": "2026-01-01"}},
                                  "thoughtSignature": "synthetic-signature"}]))
    else:
        result.append(candidate([{"text": rest}]))
    result.append(candidate(finish="STOP"))
    return result


def install_stream(monkeypatch, kind, channel, *, tool=False, raw=RAW, check=True, calls=None):
    @contextmanager
    def fake(base, path, **kwargs):
        if calls is not None:
            calls.append((base, path, json.loads(kwargs["request_body"])))
        records = frames(kind, tool=tool, raw=raw)
        def chunks():
            published = False
            previous = len(channel.values)
            for record in records:
                if check and len(channel.values) > previous and not published:
                    assert channel.values[-1] == "Hello " if not tool else channel.values[-1] == "Checking"
                    published = True
                # Exercise CRLF, UTF-8 and JSON/SSE boundaries independently.
                record = record.replace(b"\n", b"\r\n")
                for index in range(len(record)):
                    yield record[index:index + 1]
            if check:
                assert published
        yield chunks()
    monkeypatch.setattr(transport, "fetch_provider_events", fake)


def invoke(kind, request, channel):
    key = SecretStr(KEY)
    if kind == ProviderKind.OPENAI_API:
        return openai_tools.generate_openai_tool_turn(*IDS, 1, key, request, 10, preview=channel)
    if kind == ProviderKind.ANTHROPIC:
        return anthropic_tools.generate_anthropic_tool_turn(*IDS, 1, key, request, 10, preview=channel)
    if kind == ProviderKind.GEMINI:
        return gemini_tools.generate_gemini_tool_turn(*IDS, 1, key, request, 10, preview=channel)
    return compatible_tools.generate_compatible_tool_turn(
        *IDS, 1, kind, "https://local.example/v1", key, request, 10, preview=channel,
    )


IDS = (uuid4(), uuid4(), uuid4())


@pytest.mark.parametrize("block_reason", ["SAFETY", "OTHER", "IMAGE_SAFETY"])
@pytest.mark.parametrize("empty_candidates", [False, True])
def test_gemini_prompt_block_preserves_existing_static_refusal(monkeypatch, clock, block_reason, empty_candidates):
    channel = Channel()
    response = {"promptFeedback": {"blockReason": block_reason}}
    if empty_candidates:
        response["candidates"] = []

    @contextmanager
    def blocked(*_args, **_kwargs):
        yield iter([frame(response)])

    monkeypatch.setattr(transport, "fetch_provider_events", blocked)
    result = invoke(ProviderKind.GEMINI, _request(), channel)
    assert result.final is not None
    assert result.final.finish_reason == FinishReason.REFUSAL
    assert result.final.content == "The model declined to provide a response."
    assert channel.cleared and not channel.values


def test_gemini_prompt_block_discards_any_provisional_text(monkeypatch, clock):
    channel = Channel()

    @contextmanager
    def blocked(*_args, **_kwargs):
        yield iter([
            frame({"candidates": [{"content": {"role": "model", "parts": [{"text": PREFIX}]}}]}),
            frame({"promptFeedback": {"blockReason": "SAFETY"}}),
        ])

    monkeypatch.setattr(transport, "fetch_provider_events", blocked)
    result = invoke(ProviderKind.GEMINI, _request(), channel)
    assert result.final is not None and result.final.finish_reason == FinishReason.REFUSAL
    assert channel.values == ["Hello "] and channel.cleared


def test_gemini_prompt_block_cannot_be_followed_by_success(monkeypatch, clock):
    channel = Channel()

    @contextmanager
    def blocked_then_success(*_args, **_kwargs):
        yield iter([
            frame({"promptFeedback": {"blockReason": "SAFETY"}}),
            frame({"candidates": [{"content": {"role": "model", "parts": [{"text": RAW}]}, "finishReason": "STOP"}]}),
        ])

    monkeypatch.setattr(transport, "fetch_provider_events", blocked_then_success)
    with pytest.raises(generation.GenerationFailure) as failure:
        invoke(ProviderKind.GEMINI, _request(), channel)
    assert failure.value.code == "invalid_response"
    assert channel.cleared and not channel.values


def test_gemini_missing_candidates_without_prompt_block_is_not_a_terminal(monkeypatch, clock):
    channel = Channel()

    @contextmanager
    def no_terminal(*_args, **_kwargs):
        yield iter([frame({"promptFeedback": {}, "usageMetadata": {"promptTokenCount": 3}})])

    monkeypatch.setattr(transport, "fetch_provider_events", no_terminal)
    with pytest.raises(generation.GenerationFailure) as failure:
        invoke(ProviderKind.GEMINI, _request(), channel)
    assert failure.value.code == "invalid_response"
    assert channel.cleared and not channel.values


@pytest.mark.parametrize("kind", KINDS)
def test_one_shot_stream_is_lazy_and_projects_only_decoded_public_text(monkeypatch, clock, kind):
    channel, calls = Channel(), []
    install_stream(monkeypatch, kind, channel, calls=calls)
    result = generation.generate(
        kind, base_url="https://local.example/v1", key=SecretStr(KEY), request=_request().request,
        timeout_seconds=10, preview=channel,
    )
    assert result.content == RAW
    assert channel.values[-1] == 'Hello 🍎 "quote" \\ end\n'
    assert all("hidden" not in value and "findings" not in value for value in channel.values)
    assert not channel.cleared
    _, path, payload = calls[0]
    if kind == ProviderKind.GEMINI:
        assert path.endswith(":streamGenerateContent")
    else:
        assert payload["stream"] is True


@pytest.mark.parametrize("kind", KINDS)
def test_tool_round_clears_then_final_round_reconstructs_and_publishes(monkeypatch, clock, kind):
    channel = Channel()
    install_stream(monkeypatch, kind, channel, tool=True)
    first = invoke(kind, _request(), channel)
    assert first.final is None and len(first.calls) == 1
    assert first.calls[0].name == "tool_0"
    assert json.loads(first.calls[0].arguments_json) == {"date": "2026-01-01"}
    assert first.usage.input_tokens == 9 and first.usage.output_tokens == 3
    assert channel.values == ["Checking"] and channel.cleared
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),),
                              state=first.provider_state)
    install_stream(monkeypatch, kind, channel)
    final = invoke(kind, _request(exchanges=(exchange,)), channel)
    assert final.final.content == RAW and final.usage.output_tokens == 3
    assert not channel.cleared and channel.rounds == 2
    assert channel.values[-1] == 'Hello 🍎 "quote" \\ end\n'
    if kind == ProviderKind.GEMINI:
        assert "synthetic-signature" in first.provider_state.payload_json


@pytest.mark.parametrize("kind", KINDS)
def test_malformed_preview_does_not_break_complete_provider_response(monkeypatch, clock, kind):
    channel = Channel()
    raw = PREFIX + "world"  # deliberately incomplete JSON, still a valid provider envelope
    install_stream(monkeypatch, kind, channel, raw=raw, check=False)
    result = generation.generate(kind, base_url="https://local.example/v1", key=SecretStr(KEY),
                                 request=_request().request, timeout_seconds=10, preview=channel)
    assert result.content == raw


@pytest.mark.parametrize("suffix", [b"", b"data: [DONE]\n\ndata: {}\n\n", b"data: [DONE]\n\ntrailing"])
def test_openai_truncation_or_data_after_done_fails_and_clears(monkeypatch, clock, suffix):
    channel = Channel()
    @contextmanager
    def fake(*_args, **_kwargs):
        yield iter([*frames(ProviderKind.OPENAI_API)[:-1], suffix])
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    with pytest.raises(generation.GenerationFailure) as error:
        generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY), request=_request().request,
                            timeout_seconds=10, preview=channel)
    assert not error.value.fallback_safe and channel.cleared


def test_private_value_split_and_json_escaped_never_published(monkeypatch, clock):
    channel = Channel()
    raw = '{"text":"Safe \\u0073ynthetic-provider-private"}'
    records = []
    for delta in ('{"text":"Safe ', '\\u0073ynthetic-', 'provider-private"}'):
        records.append(frame({"choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}]}))
    records.extend([frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}), frame("[DONE]")])
    @contextmanager
    def fake(*_args, **_kwargs):
        yield iter(records)
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    with pytest.raises(generation.GenerationFailure):
        generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY), request=_request().request,
                            timeout_seconds=10, preview=channel)
    assert channel.cleared and all(KEY not in value and not value.endswith("synthetic-") for value in channel.values)
    assert raw  # the provider's JSON-escaped value must also be checked after decoding


def test_ambiguous_stream_failure_cannot_enable_fallback(monkeypatch, clock):
    channel = Channel()
    @contextmanager
    def fake(*_args, **_kwargs):
        def chunks():
            yield frames(ProviderKind.OPENAI_API)[0]
            raise OutboundError("unavailable", fallback_safe=True)
        yield chunks()
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    with pytest.raises(generation.GenerationFailure) as error:
        generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY), request=_request().request,
                            timeout_seconds=10, preview=channel)
    assert not error.value.fallback_safe and channel.cleared


def test_openai_refusal_with_stop_is_never_a_success(monkeypatch, clock):
    channel = Channel()
    records = [
        frame({"choices": [{"index": 0, "delta": {"content": '{"text":"Partial'}, "finish_reason": None}]}),
        frame({"choices": [{"index": 0, "delta": {"refusal": "Declined"}, "finish_reason": "stop"}]}),
        frame("[DONE]"),
    ]
    @contextmanager
    def fake(*_args, **_kwargs):
        yield iter(records)
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    result = generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY),
                                 request=_request().request, timeout_seconds=10, preview=channel)
    assert result.finish_reason == generation.FinishReason.REFUSAL and channel.cleared


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("failure", ["truncated", "after_terminal"])
def test_stream_requires_complete_terminal_and_rejects_late_events(monkeypatch, clock, kind, failure):
    channel = Channel()
    records = frames(kind)
    records = records[:-1] if failure == "truncated" else [*records, records[0]]
    @contextmanager
    def fake(*_args, **_kwargs):
        yield iter(records)
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    with pytest.raises(generation.GenerationFailure) as error:
        generation.generate(kind, base_url="https://local.example/v1", key=SecretStr(KEY),
                            request=_request().request, timeout_seconds=10, preview=channel)
    assert not error.value.fallback_safe and channel.cleared


@pytest.mark.parametrize("failure", ["begin", "publish", "clear"])
def test_preview_storage_failure_never_changes_generation_result(monkeypatch, clock, failure):
    class Busy(Channel):
        def begin(self):
            if failure == "begin":
                raise RuntimeError("synthetic busy")
            return super().begin()
        def publish(self, value):
            if failure == "publish":
                raise RuntimeError("synthetic busy")
            super().publish(value)
        def clear(self):
            if failure == "clear":
                raise RuntimeError("synthetic busy")
            super().clear()
    channel = Busy()
    raw = PREFIX + '\",\"text\":\"Final\",\"findings\":[]}' if failure == "clear" else RAW
    install_stream(monkeypatch, ProviderKind.OPENAI_API, channel, raw=raw, check=False)
    result = generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY),
                                 request=_request().request, timeout_seconds=10, preview=channel)
    assert result.content == raw


def test_preview_grammar_failure_does_not_invalidate_provider_result(monkeypatch, clock):
    channel = Channel()
    raw = '{"text":"First","text":"Last","findings":[]}'
    records = [
        frame({"choices": [{"index": 0, "delta": {"content": raw}, "finish_reason": None}]}),
        frame({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        frame("[DONE]"),
    ]
    @contextmanager
    def fake(*_args, **_kwargs):
        yield iter(records)
    monkeypatch.setattr(transport, "fetch_provider_events", fake)
    result = generation.generate(ProviderKind.OPENAI_API, base_url=None, key=SecretStr(KEY),
                                 request=_request().request, timeout_seconds=10, preview=channel)
    assert json.loads(result.content)["text"] == "Last"
    assert channel.cleared and not channel.values
