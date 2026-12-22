"""Bounded projection of provisional expert text from validated response events.

The completed response is independently validated by the normal generation path.
Only the top-level JSON text string is eligible for publication.
"""

from __future__ import annotations

import re
import time
from contextlib import suppress
from typing import Protocol

_MAX_JSON_BYTES = 32_000
_MAX_TEXT = 4000
_MAX_DEPTH = 32
_INTERVAL = 0.25
_HEX = frozenset("0123456789abcdefABCDEF")
_ESCAPE = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_SCALAR = re.compile(r"(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\Z")


class PreviewWriter(Protocol):
    def publish(self, value: str) -> None: ...
    def clear(self) -> None: ...


class PreviewChannel(Protocol):
    """A private, run-bound destination. Each round invalidates the previous one."""

    def begin(self) -> PreviewWriter | None: ...


class _PrivateText:
    """Hold suffixes that could become a private value in a later delta."""

    def __init__(self, values: tuple[str, ...]) -> None:
        self.patterns: list[tuple[str, list[int]]] = []
        self.positions: list[int] = []
        self.value = ""
        for value in dict.fromkeys(filter(None, values)):
            table = [0] * len(value)
            matched = 0
            for index in range(1, len(value)):
                while matched and value[index] != value[matched]:
                    matched = table[matched - 1]
                if value[index] == value[matched]:
                    matched += 1
                table[index] = matched
            self.patterns.append((value, table))
            self.positions.append(0)

    def append(self, char: str) -> None:
        if len(self.value) >= _MAX_TEXT or (ord(char) < 32 and char not in "\n\r\t"):
            raise ValueError
        self.value += char
        for index, (pattern, table) in enumerate(self.patterns):
            matched = self.positions[index]
            while matched and char != pattern[matched]:
                matched = table[matched - 1]
            if char == pattern[matched]:
                matched += 1
            if matched == len(pattern):
                raise ValueError
            self.positions[index] = matched

    def safe(self, *, complete: bool) -> str:
        pending = 0 if complete else max(self.positions, default=0)
        return self.value[:-pending] if pending else self.value


class _Frame:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.state = "key_or_end" if kind == "object" else "value_or_end"
        self.keys: set[str] = set()
        self.key: str | None = None


class _JsonText:
    """Incremental JSON grammar with strict strings and duplicate-key rejection."""

    def __init__(self, private_values: tuple[str, ...]) -> None:
        self.text = _PrivateText(private_values)
        self.stack: list[_Frame] = []
        self.prefix = ""
        self.started = False
        self.finished = False
        self.fenced = False
        self.tail = ""
        self.token: str | None = None
        self.scalar = ""
        self.string = ""
        self.string_key = False
        self.project = False
        self.text_complete = False
        self.escape = ""
        self.high: int | None = None
        self.bytes = 0

    def _value_done(self) -> None:
        if not self.stack:
            self.finished = True
            return
        frame = self.stack[-1]
        if frame.state not in ("value", "value_or_end"):
            raise ValueError
        frame.state = "comma_or_end"

    def _char(self, char: str) -> None:
        if self.project:
            self.text.append(char)
        elif self.string_key:
            self.string += char

    def _string_char(self, char: str) -> None:
        if self.escape.startswith("u"):
            digits = self.escape[1:]
            if char not in _HEX:
                raise ValueError
            digits += char
            if len(digits) < 4:
                self.escape = "u" + digits
                return
            code = int(digits, 16)
            self.escape = ""
            if self.high is not None:
                if not 0xDC00 <= code <= 0xDFFF:
                    raise ValueError
                self._char(chr(0x10000 + ((self.high - 0xD800) << 10) + code - 0xDC00))
                self.high = None
            elif 0xD800 <= code <= 0xDBFF:
                self.high = code
            elif 0xDC00 <= code <= 0xDFFF:
                raise ValueError
            else:
                self._char(chr(code))
            return
        if self.escape == "\\":
            if char == "u":
                self.escape = "u"
            elif self.high is None and char in _ESCAPE:
                self._char(_ESCAPE[char])
                self.escape = ""
            else:
                raise ValueError
            return
        if self.high is not None and char != "\\":
            raise ValueError
        if char == "\\":
            self.escape = "\\"
        elif char == '"':
            self.token = None
            frame = self.stack[-1]
            if self.string_key:
                if self.string in frame.keys:
                    raise ValueError
                frame.keys.add(self.string)
                frame.key, frame.state = self.string, "colon"
            else:
                if self.project:
                    self.text_complete = True
                self.project = False
                self._value_done()
        elif ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF:
            raise ValueError
        else:
            self._char(char)

    def _syntax(self, char: str) -> None:
        if self.token == "string":
            self._string_char(char)
            return
        if self.token == "scalar":
            if char not in " \t\r\n,]}":
                self.scalar += char
                return
            if not _SCALAR.fullmatch(self.scalar):
                raise ValueError
            self.token, self.scalar = None, ""
            self._value_done()
        if char in " \t\r\n":
            return
        if self.finished:
            self.tail += char
            if not self.fenced or not "```".startswith(self.tail):
                raise ValueError
            return
        if not self.stack:
            if char != "{" or self.started:
                raise ValueError
            self.started = True
            self.stack.append(_Frame("object"))
            return
        frame = self.stack[-1]
        if frame.state == "colon":
            if char != ":":
                raise ValueError
            frame.state = "value"
            return
        if frame.state == "comma_or_end":
            if char == ",":
                frame.state = "key" if frame.kind == "object" else "value"
                return
            if char != ("}" if frame.kind == "object" else "]"):
                raise ValueError
            self.stack.pop()
            self._value_done()
            return
        if frame.state in ("key_or_end", "key"):
            if char == "}" and frame.state == "key_or_end":
                self.stack.pop()
                self._value_done()
                return
            if char != '"':
                raise ValueError
            self.token, self.string_key, self.string = "string", True, ""
            return
        if frame.state == "value_or_end" and char == "]":
            self.stack.pop()
            self._value_done()
            return
        if frame.state not in ("value", "value_or_end"):
            raise ValueError
        if char in "{[":
            if len(self.stack) >= _MAX_DEPTH:
                raise ValueError
            self.stack.append(_Frame("object" if char == "{" else "array"))
        elif char == '"':
            self.token, self.string_key, self.string = "string", False, ""
            self.project = len(self.stack) == 1 and frame.kind == "object" and frame.key == "text"
        elif char in "-0123456789tfn":
            self.token, self.scalar = "scalar", char
        else:
            raise ValueError

    def feed(self, delta: str) -> str:
        self.bytes += len(delta.encode("utf-8"))
        if self.bytes > _MAX_JSON_BYTES:
            raise ValueError
        for char in delta:
            if not self.started:
                if self.prefix == "fence":
                    if char in " \t\r\n":
                        continue
                    if char != "{":
                        raise ValueError
                    self._syntax(char)
                    continue
                if not self.prefix and char in " \t\r\n":
                    continue
                if char == "{" and not self.prefix:
                    self._syntax(char)
                    continue
                self.prefix += char
                if self.prefix == "```json\n":
                    self.fenced, self.started = True, False
                    # A space sentinel marks an accepted fence before the object.
                    self.prefix = "fence"
                elif not "```json\n".startswith(self.prefix):
                    raise ValueError
                continue
            self._syntax(char)
        return self.text.safe(complete=self.text_complete)


class TextDeltaPreview:
    """Project only provider-classified assistant text, with best-effort writes."""

    def __init__(self, channel: PreviewChannel, private_values: tuple[str, ...]) -> None:
        self.parser = _JsonText(private_values)
        self.writer: PreviewWriter | None = None
        with suppress(Exception):
            self.writer = channel.begin()
        self.disabled = False
        self.last_text = ""
        self.last_sent = float("-inf")

    def clear(self) -> None:
        if self.disabled:
            return
        self.disabled = True
        with suppress(Exception):
            if self.writer is not None:
                self.writer.clear()

    def observe(self, delta: str) -> None:
        if self.disabled:
            return
        try:
            value = self.parser.feed(delta)
            if value and value != self.last_text and time.monotonic() - self.last_sent >= _INTERVAL:
                self.last_sent, self.last_text = time.monotonic(), value
                if self.writer is not None:
                    with suppress(Exception):
                        self.writer.publish(value)
        except (ValueError, UnicodeError, RecursionError):
            self.clear()


class SubscriptionTextPreview:
    """Observe validated SSE metadata and project only bound assistant text deltas."""

    def __init__(self, channel: PreviewChannel, private_values: tuple[str, ...]) -> None:
        self.channel = channel
        self.parser = _JsonText(private_values)
        self.writer: PreviewWriter | None = None
        with suppress(Exception):
            self.writer = channel.begin()
        self.disabled = False
        self.saw_text = False
        self.response_id: str | None = None
        self.item: tuple[int, str] | None = None
        self.items: dict[int, tuple[str, bool]] = {}
        self.item_types: dict[int, str] = {}
        self.item_phases: dict[int, object] = {}
        self.finished_items: set[int] = set()
        self.part: int | None = None
        self.text_done = False
        self.part_done = False
        self.last_text = ""
        self.last_sent = float("-inf")
        self.raw = ""

    def clear(self) -> None:
        self.disabled = True
        with suppress(Exception):
            if self.writer is not None:
                self.writer.clear()

    def observe(self, data: dict[str, object]) -> None:
        kind = data.get("type")
        if kind == "response.output_text.delta" and isinstance(data.get("delta"), str) and data["delta"]:
            self.saw_text = True
        if self.disabled:
            return
        try:
            if not isinstance(kind, str) or not (
                kind in {"response.created", "response.in_progress", "response.completed",
                         "response.failed", "response.incomplete", "response.output_item.added",
                         "response.output_item.done", "response.content_part.added", "response.content_part.done",
                         "response.output_text.delta", "response.output_text.done", "response.refusal.delta",
                         "response.refusal.done"}
                or kind.startswith(("response.reasoning_summary_", "response.reasoning_text.",
                                    "response.function_call_arguments."))
            ):
                raise ValueError
            response = data.get("response")
            if kind in ("response.created", "response.in_progress") and isinstance(response, dict) and isinstance(response.get("id"), str):
                if self.response_id is not None and self.response_id != response["id"]:
                    raise ValueError
                self.response_id = response["id"]
            response_id = data.get("response_id")
            if response_id is not None and response_id != self.response_id:
                raise ValueError
            if kind.startswith(("response.content_part.", "response.output_text.", "response.refusal.",
                                "response.reasoning_summary_", "response.reasoning_text.")):
                index, item_id = data.get("output_index"), data.get("item_id")
                if (type(index) is not int or index not in self.items or index in self.finished_items
                    or self.items[index][0] != item_id):
                    raise ValueError
            if kind.startswith("response.function_call_arguments."):
                raise ValueError
            if kind == "response.output_item.added":
                item = data.get("item")
                if not isinstance(item, dict):
                    raise ValueError
                index, item_id = data.get("output_index"), item.get("id")
                item_type = item.get("type")
                if (self.response_id is None or type(index) is not int or not isinstance(item_id, str)
                    or not isinstance(item_type, str) or index in self.items
                    or item_type not in ("message", "reasoning", "function_call")
                    or (item_type == "message" and (item.get("role") != "assistant"
                        or item.get("phase") not in (None, "commentary", "final_answer")))):
                    raise ValueError
                eligible = item.get("type") == "message" and item.get("role") == "assistant" and item.get("phase") in (None, "final_answer")
                self.items[index] = (item_id, eligible)
                self.item_types[index] = item_type
                self.item_phases[index] = item.get("phase")
                if item.get("type") == "function_call":
                    raise ValueError
                if eligible:
                    if self.item is not None or item.get("status") not in (None, "in_progress") or item.get("content", []) != []:
                        raise ValueError
                    self.item = (index, item_id)
            if kind == "response.output_item.done":
                index, item = data.get("output_index"), data.get("item")
                if (type(index) is not int or index not in self.items or index in self.finished_items
                    or not isinstance(item, dict) or item.get("id") != self.items[index][0]
                    or item.get("type") != self.item_types[index]
                    or (item.get("type") == "message" and (item.get("role") != "assistant"
                        or item.get("phase") != self.item_phases[index]))):
                    raise ValueError
                self.finished_items.add(index)
            bound = self.item is not None and (data.get("output_index"), data.get("item_id")) == self.item
            if kind == "response.content_part.added" and bound:
                part, index = data.get("part"), data.get("content_index")
                if not isinstance(part, dict) or part.get("type") != "output_text" or type(index) is not int or index != 0 or self.part is not None or part.get("text", "") != "":
                    raise ValueError
                self.part = index
            if kind == "response.output_text.delta":
                index, item_id = data.get("output_index"), data.get("item_id")
                if type(index) is not int or index not in self.items or self.items[index][0] != item_id:
                    raise ValueError
                if not self.items[index][1]:
                    return
                if self.item != (index, item_id):
                    raise ValueError
                if self.text_done or self.part_done:
                    raise ValueError
                if self.part is None or type(data.get("content_index")) is not int or data.get("content_index") != self.part:
                    raise ValueError
                delta = data.get("delta")
                if not isinstance(delta, str):
                    raise ValueError
                value = self.parser.feed(delta)
                self.raw += delta
                if value and value != self.last_text and time.monotonic() - self.last_sent >= _INTERVAL:
                    self.last_sent = time.monotonic()
                    self.last_text = value
                    if self.writer is not None:
                        with suppress(Exception):
                            self.writer.publish(value)
            if kind in ("response.refusal.delta", "response.refusal.done") and bound:
                raise ValueError
            if kind == "response.output_text.done" and bound:
                if (self.text_done or self.part_done or data.get("content_index") != self.part
                    or data.get("text") != self.raw):
                    raise ValueError
                self.text_done = True
            if kind == "response.content_part.done" and bound:
                part = data.get("part")
                if self.part_done or data.get("content_index") != self.part or not isinstance(part, dict) or part.get("type") != "output_text" or part.get("text") != self.raw:
                    raise ValueError
                self.part_done = True
            if kind == "response.output_item.done" and self.item is not None:
                item = data.get("item")
                if isinstance(item, dict) and (data.get("output_index"), item.get("id")) == self.item:
                    content = item.get("content")
                    if (item.get("type") != "message" or item.get("role") != "assistant"
                        or item.get("phase") not in (None, "final_answer")
                        or not isinstance(content, list) or len(content) != 1
                        or not isinstance(content[0], dict) or content[0].get("type") != "output_text"
                        or content[0].get("text") != self.raw):
                        raise ValueError
            if kind == "response.completed" and self.item is not None and isinstance(response, dict):
                output = response.get("output")
                if isinstance(output, list) and output:
                    index, item_id = self.item
                    if index >= len(output) or not isinstance(output[index], dict):
                        raise ValueError
                    item = output[index]
                    content = item.get("content")
                    if (item.get("id") != item_id or item.get("type") != "message" or item.get("role") != "assistant"
                        or item.get("phase") not in (None, "final_answer") or not isinstance(content, list)
                        or len(content) != 1 or not isinstance(content[0], dict)
                        or content[0].get("type") != "output_text" or content[0].get("text") != self.raw):
                        raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            self.clear()
