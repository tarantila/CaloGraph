"""Small bounded SSE decoder scoped to the experimental subscription adapter."""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

MAX_STREAM_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 256 * 1024
MAX_STREAM_EVENTS = 8192


class InvalidSubscriptionEventStream(ValueError):
    def __init__(self) -> None:
        super().__init__("The provider returned an invalid event stream.")


@dataclass(frozen=True, slots=True)
class SubscriptionEvent:
    name: str
    data: dict[str, object] = field(repr=False)


def _lines(chunks: Iterable[bytes], *, require_complete: bool = False) -> Iterator[str]:
    line = bytearray()
    total = 0
    skip_lf = False
    first = True
    for chunk in chunks:
        if not isinstance(chunk, bytes):
            raise InvalidSubscriptionEventStream
        total += len(chunk)
        if total > MAX_STREAM_BYTES:
            raise InvalidSubscriptionEventStream
        for byte in chunk:
            if skip_lf:
                skip_lf = False
                if byte == 10:
                    continue
            if byte in (10, 13):
                try:
                    value = line.decode("utf-8")
                except UnicodeDecodeError:
                    raise InvalidSubscriptionEventStream from None
                if first:
                    value = value.removeprefix("\ufeff")
                    first = False
                line.clear()
                skip_lf = byte == 13
                yield value
            else:
                line.append(byte)
                if len(line) > MAX_EVENT_BYTES:
                    raise InvalidSubscriptionEventStream
    try:
        line.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidSubscriptionEventStream from None
    if require_complete and line:
        raise InvalidSubscriptionEventStream


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidSubscriptionEventStream
        result[key] = value
    return result


def _invalid_constant(_value: str) -> object:
    raise InvalidSubscriptionEventStream


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise InvalidSubscriptionEventStream
    return number


def decode_subscription_events(chunks: Iterable[bytes]) -> Iterator[SubscriptionEvent]:
    """Decode bounded JSON-object SSE events; unfinished events never dispatch."""
    name = ""
    data: list[str] = []
    size = 0
    count = 0
    for line in _lines(chunks):
        if not line:
            if data:
                count += 1
                if count > MAX_STREAM_EVENTS:
                    raise InvalidSubscriptionEventStream
                try:
                    payload = json.loads(
                        "\n".join(data), object_pairs_hook=_object,
                        parse_constant=_invalid_constant, parse_float=_finite_float,
                    )
                except (ValueError, RecursionError):
                    raise InvalidSubscriptionEventStream from None
                if not isinstance(payload, dict):
                    raise InvalidSubscriptionEventStream
                yield SubscriptionEvent(name=name or "message", data=payload)
            name, data, size = "", [], 0
            continue
        if line.startswith(":"):
            continue
        key, colon, value = line.partition(":")
        value = value.removeprefix(" ") if colon else ""
        if key == "event":
            if len(value.encode("utf-8")) > 128:
                raise InvalidSubscriptionEventStream
            name = value
        elif key == "data":
            size += len(value.encode("utf-8")) + 1
            if size > MAX_EVENT_BYTES:
                raise InvalidSubscriptionEventStream
            data.append(value)
