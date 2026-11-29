from __future__ import annotations

import pytest

from app.ai.subscription_sse import (
    InvalidSubscriptionEventStream,
    decode_subscription_events,
)


def test_decoder_accepts_split_crlf_utf8_and_discards_unfinished_event() -> None:
    raw = b"\xef\xbb\xbfevent: response.completed\r\ndata: {\"type\":\"response.completed\",\r\ndata: \"sequence_number\":1}\r\n\r\nevent: ignored\ndata: {\"unfinished\":true}"
    chunks = (raw[index:index + 3] for index in range(0, len(raw), 3))
    events = list(decode_subscription_events(chunks))
    assert len(events) == 1
    assert events[0].name == "response.completed"
    assert events[0].data == {"type": "response.completed", "sequence_number": 1}


@pytest.mark.parametrize("raw", [
    b'data: {"type":"response.completed","type":"response.failed"}\n\n',
    b'data: {"number":NaN}\n\n',
    b'data: {"number":1e999}\n\n',
    b'data: {"broken":"\xff"}\n\n',
])
def test_decoder_rejects_duplicate_nonfinite_or_invalid_utf8_json(raw: bytes) -> None:
    with pytest.raises(InvalidSubscriptionEventStream):
        list(decode_subscription_events([raw]))


def test_decoder_discards_unfinished_event_without_dispatch() -> None:
    assert list(decode_subscription_events([b'data: {"unfinished":true}'])) == []


def test_decoder_enforces_stream_event_and_count_bounds() -> None:
    with pytest.raises(InvalidSubscriptionEventStream):
        list(decode_subscription_events([b":" + b"x" * 256 * 1024 + b"\n\n"]))
    with pytest.raises(InvalidSubscriptionEventStream):
        list(decode_subscription_events([b"\n".join([b"data: {}"] * 8193) + b"\n\n"]))
    with pytest.raises(InvalidSubscriptionEventStream):
        chunk = b":" + b"x" * 250_000 + b"\n"
        list(decode_subscription_events([chunk * 17]))
