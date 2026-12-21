"""Provisional text is projected from the live, validated event stream."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import app.ai.stream_preview as preview
import app.ai.subscription_generation as generation
import app.ai.subscription_tools as tools
from app.ai.outbound import OutboundError
from tests.test_ai_subscription_generation import (
    ACCESS,
    WORKSPACE,
    _grant,
    _message,
    _request,
    _sse,
    _terminal_event,
)
from tests.test_ai_subscription_tools import _request as _tool_request


class Channel:
    def __init__(self) -> None:
        self.values: list[str] = []
        self.cleared = False

    def begin(self):
        return self

    def publish(self, value: str) -> None:
        self.values.append(value)

    def clear(self) -> None:
        self.cleared = True


def event(kind: str, sequence: int, **data: object) -> tuple[str, dict[str, object]]:
    return kind, {"type": kind, "sequence_number": sequence, **data}


def beginning(*, phase: str = "final_answer") -> list[tuple[str, dict[str, object]]]:
    return [
        event("response.created", 0, response={"id": "resp-synthetic", "status": "in_progress"}),
        event("response.output_item.added", 1, output_index=0, item={
            "id": "item-synthetic", "type": "message", "role": "assistant",
            "status": "in_progress", "phase": phase, "content": [],
        }),
        event("response.content_part.added", 2, output_index=0, item_id="item-synthetic",
              content_index=0, part={"type": "output_text", "text": ""}),
    ]


def delta(sequence: int, value: str, **changes: object) -> tuple[str, dict[str, object]]:
    return event("response.output_text.delta", sequence, output_index=0, item_id="item-synthetic",
                 content_index=0, delta=value, **changes)


@pytest.fixture
def clock(monkeypatch):
    ticks = iter(range(0, 100000))
    monkeypatch.setattr(preview, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 2))


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("part_completion", [False, True])
def test_live_delta_is_published_before_the_terminal_chunk(monkeypatch, clock, native, part_completion):
    channel = Channel()
    raw = '{"presentation":"narrative","text":"Hello \\uD83C\\uDF4E world","findings":[]}'
    events = [*beginning(), delta(3, raw[:39]), delta(4, raw[39:52]), delta(5, raw[52:])]
    if part_completion:
        events.extend([
            event("response.output_text.done", 6, output_index=0, item_id="item-synthetic",
                  content_index=0, text=raw),
            event("response.content_part.done", 7, output_index=0, item_id="item-synthetic",
                  content_index=0, part={"type": "output_text", "text": raw}),
            event("response.output_item.done", 8, output_index=0, item=_message(raw)),
        ])
    terminal = _terminal_event(output=[_message(raw)])
    terminal[1]["sequence_number"] = 9

    def chunks():
        for item in events:
            yield _sse(item)
        assert channel.values and channel.values[-1] == "Hello 🍎 world"
        yield _sse(terminal)

    @contextmanager
    def transport(*_args, **_kwargs):
        yield chunks()

    adapter = tools if native else generation
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", transport)
    if native:
        result = tools.generate_subscription_turn(_grant(), _tool_request(), 15, preview=channel).final
    else:
        result = generation.generate_subscription(_grant(), _request(), 15, preview=channel)
    assert result is not None and result.content == raw
    assert not channel.cleared
    assert all("findings" not in value and "presentation" not in value for value in channel.values)


def test_incremental_json_decodes_only_top_level_text_and_handles_fences():
    parser = preview._JsonText(("secret-token",))
    fence = chr(96) * 3
    raw = (fence + 'json\n{"nested":{"text":"hidden"},"title":"hidden",'
           '"text":"A\\n\\u00e4\\uD83C\\uDF4E \\"quote\\" \\\\ end","other":[1,true,null]}'
           + "\n" + fence)
    values = [parser.feed(char) for char in raw]
    assert values[-1] == 'A\nä🍎 "quote" \\ end'
    assert all("hidden" not in value for value in values)


@pytest.mark.parametrize("raw", [
    '{"text":"one","text":"two"}', '{"text":"\\uD800x"}', '{"text":"\\uDC00"}',
    '{"text":"\\u0000"}', '{"text":"x","nested": [1,]}',
    '{"text":"x","a":01}', 'unexpected {"text":"x"}',
    '{"text":"' + "x" * 4001 + '"}',
])
def test_invalid_or_oversized_projection_fails_closed(raw):
    parser = preview._JsonText(())
    with pytest.raises(ValueError):
        for char in raw:
            parser.feed(char)


@pytest.mark.parametrize("field", ["text", "conversation_title", "nested"])
@pytest.mark.parametrize("private", [ACCESS, WORKSPACE])
@pytest.mark.parametrize("native", [False, True])
def test_terminal_only_decoded_private_values_are_rejected(monkeypatch, field, private, native):
    escaped = f"\\u{ord(private[0]):04x}" + private[1:]
    raw = '{"' + field + '":"' + escaped + '"}'
    fence = chr(96) * 3
    raw = fence + "json\n" + raw + "\n" + fence

    @contextmanager
    def transport(*_args, **_kwargs):
        yield iter([_sse(_terminal_event(output=[_message(raw)]))])

    monkeypatch.setattr(tools if native else generation, "fetch_chatgpt_subscription_events", transport)
    with pytest.raises(generation.SubscriptionGenerationFailure, match="provider"):
        if native:
            tools.generate_subscription_turn(_grant(), _tool_request(), 15)
        else:
            generation.generate_subscription(_grant(), _request(), 15)


@pytest.mark.parametrize("native", [False, True])
def test_split_escaped_private_text_never_reaches_a_snapshot(monkeypatch, clock, native):
    channel = Channel()
    raw_chunks = ['{"text":"Safe synthetic ', '\\u0073ynthetic-', 'access-token', '"}']
    events = beginning() + [delta(i + 3, value) for i, value in enumerate(raw_chunks)]
    terminal = _terminal_event(output=[_message(''.join(raw_chunks))])
    terminal[1]["sequence_number"] = 8

    @contextmanager
    def transport(*_args, **_kwargs):
        yield iter(_sse(item) for item in [*events, terminal])

    monkeypatch.setattr(tools if native else generation, "fetch_chatgpt_subscription_events", transport)
    with pytest.raises(generation.SubscriptionGenerationFailure):
        if native:
            tools.generate_subscription_turn(_grant(), _tool_request(), 15, preview=channel)
        else:
            generation.generate_subscription(_grant(), _request(), 15, preview=channel)
    assert channel.cleared
    assert channel.values
    assert all("synthetic-access-token" not in value for value in channel.values)
    assert all(not value.endswith("synthetic-access-token"[:n]) for value in channel.values for n in range(1, len(ACCESS)))


@pytest.mark.parametrize("change", ["commentary", "reasoning", "tool", "wrong_item", "wrong_part", "refusal"])
def test_nonfinal_or_unbound_events_never_publish(monkeypatch, clock, change):
    channel = Channel()
    observer = preview.SubscriptionTextPreview(channel, ())
    events = beginning(phase="commentary" if change == "commentary" else "final_answer")
    if change in ("reasoning", "tool"):
        kind = "reasoning" if change == "reasoning" else "function_call"
        events = [events[0], event("response.output_item.added", 1, output_index=0,
                                  item={"id": "item-synthetic", "type": kind})]
    for _, data in events:
        observer.observe(data)
    if change == "wrong_item":
        observer.observe(event("response.output_text.delta", 3, output_index=0, item_id="unknown",
                               content_index=0, delta='{"text":"hidden' )[1])
    elif change == "wrong_part":
        observer.observe(event("response.output_text.delta", 3, output_index=0, item_id="item-synthetic",
                               content_index=1, delta='{"text":"hidden' )[1])
    elif change == "refusal":
        observer.observe(event("response.refusal.delta", 3, output_index=0, item_id="item-synthetic",
                               delta="hidden")[1])
    else:
        observer.observe(delta(3, '{"text":"hidden')[1])
    assert not channel.values
    if change in ("tool", "wrong_item", "wrong_part", "refusal"):
        assert channel.cleared


def test_partial_stream_failure_never_enables_fallback(monkeypatch, clock):
    channel = Channel()

    @contextmanager
    def transport(*_args, **_kwargs):
        def chunks():
            for item in [*beginning(), delta(3, '{"text":"Partial')]:
                yield _sse(item)
            raise OutboundError("unavailable", fallback_safe=True)
        yield chunks()

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", transport)
    with pytest.raises(generation.SubscriptionGenerationFailure) as error:
        generation.generate_subscription(_grant(), _request(), 15, preview=channel)
    assert channel.values and channel.cleared
    assert not error.value.fallback_safe


@pytest.mark.parametrize("kind", ["unknown_part", "unknown_done", "changed_phase", "late_delta", "unknown_event"])
def test_contradictory_metadata_clears_and_disables_preview(clock, kind):
    channel = Channel()
    observer = preview.SubscriptionTextPreview(channel, ())
    for _, data in [*beginning(), delta(3, '{"text":"First')]:
        observer.observe(data)
    assert channel.values == ["First"]
    if kind == "unknown_part":
        bad = event("response.content_part.added", 4, output_index=1, item_id="unknown",
                    content_index=0, part={"type": "output_text", "text": ""})
    elif kind == "unknown_done":
        bad = event("response.output_item.done", 4, output_index=1,
                    item={"id": "unknown", "type": "reasoning"})
    elif kind in ("changed_phase", "late_delta"):
        bad = event("response.output_item.done", 4, output_index=0, item={
            "id": "item-synthetic", "type": "message", "role": "assistant",
            "phase": "commentary" if kind == "changed_phase" else "final_answer",
            "content": [{"type": "output_text", "text": '{"text":"First'}],
        })
    else:
        bad = event("response.unrecognized", 4)
    observer.observe(bad[1])
    if kind == "late_delta":
        observer.observe(delta(5, " late")[1])
    observer.observe(delta(6, " more")[1])
    assert channel.cleared and channel.values == ["First"]


@pytest.mark.parametrize("done_kind", ["response.output_text.done", "response.content_part.done"])
@pytest.mark.parametrize("late_kind", ["delta", "duplicate", "text_done_after_part"])
def test_completed_text_part_rejects_late_updates(clock, done_kind, late_kind):
    channel = Channel()
    observer = preview.SubscriptionTextPreview(channel, ())
    # Keep the JSON string open so a late delta would otherwise extend it.
    raw = '{"text":"First'
    for _, data in [*beginning(), delta(3, raw)]:
        observer.observe(data)

    def done(kind, sequence):
        fields = {"text": raw} if kind == "response.output_text.done" else {
            "part": {"type": "output_text", "text": raw},
        }
        return event(kind, sequence, output_index=0, item_id="item-synthetic", content_index=0, **fields)

    observer.observe(done(done_kind, 4)[1])
    assert not channel.cleared and channel.values == ["First"]
    if late_kind == "delta":
        observer.observe(delta(5, " late")[1])
    elif late_kind == "duplicate":
        observer.observe(done(done_kind, 5)[1])
    elif done_kind == "response.content_part.done":
        observer.observe(done("response.output_text.done", 5)[1])
    else:
        observer.observe(done("response.content_part.done", 5)[1])
        observer.observe(delta(6, " late")[1])
    assert channel.cleared and channel.values == ["First"]


def test_preview_storage_failure_does_not_change_final_result(monkeypatch, clock):
    class Broken:
        def begin(self):
            raise RuntimeError("synthetic failure")

    raw = '{"text":"Final"}'
    events = [*beginning(), delta(3, raw)]
    terminal = _terminal_event(output=[_message(raw)])
    terminal[1]["sequence_number"] = 4

    @contextmanager
    def transport(*_args, **_kwargs):
        yield iter(_sse(item) for item in [*events, terminal])

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", transport)
    assert generation.generate_subscription(_grant(), _request(), 15, preview=Broken()).content == raw
