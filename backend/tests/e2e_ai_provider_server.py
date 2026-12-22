"""Isolated model-list and fixed-answer fixture for the disposable E2E stack."""

import json
import re
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Condition
from time import sleep

STREAM_TEXT = "Synthetische Antwort: Äpfel 🍎 und **Protein** werden schrittweise angezeigt."
_STREAM_ID = re.compile(r"synthetic-stream(?:-invalid)?:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")
_CONTROL_PATH = re.compile(r"/__stream-test/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(/advance)?")
_condition = Condition()
_streams: dict[str, dict[str, int | bool]] = {}


class Handler(BaseHTTPRequestHandler):
    def control(self) -> bool:
        """Only synthetic counters and gates; never retain requests or context."""
        matched = _CONTROL_PATH.fullmatch(self.path)
        if matched is None:
            return False
        stream_id, advance = matched.groups()
        if (self.command == "POST") != bool(advance):
            self.send_error(405)
            return True
        with _condition:
            state = _streams.get(stream_id)
            if state is None:
                self.send_error(404)
                return True
            if advance:
                state["release"] = int(state["release"]) + 1
                _condition.notify_all()
            body = json.dumps(state).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def do_GET(self) -> None:
        if self.control():
            return
        if self.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        elif self.path == "/v1/models":
            if self.headers.get("Authorization") not in {
                "Bearer synthetic-e2e-provider-key",
                "Bearer synthetic-replacement-key",
                "Bearer synthetic-unavailable-primary-key",
            }:
                body = b'{"error":{"message":"synthetic authentication failure"}}'
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b'{"data":[{"id":"synthetic-nutrition-model","object":"model"},{"id":"synthetic-slow-model","object":"model"}]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        else:
            body = b"{}"
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def do_POST(self) -> None:
        if self.control():
            return
        if self.path != "/v1/chat/completions":
            self.send_error(405)
            return
        authorization = self.headers.get("Authorization")
        if authorization not in {
            "Bearer synthetic-e2e-provider-key",
            "Bearer synthetic-unavailable-primary-key",
        }:
            self.send_error(401)
            return
        self.connection.settimeout(5)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16 * 1024 * 1024:
                raise ValueError
            request = json.loads(self.rfile.read(size))
            messages = request["messages"]
            if (
                request["model"] not in {"synthetic-nutrition-model", "synthetic-slow-model"}
                or not isinstance(messages, list)
                or not all(isinstance(item, dict) for item in messages)
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, OSError):
            self.send_error(400)
            return
        if authorization == "Bearer synthetic-unavailable-primary-key":
            body = b'{"error":{"message":"Synthetic provider unavailable."}}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # Fixed synthetic output only: never reflect or log supplied context.
        if messages and messages[-1].get("content") == "synthetic-cancel":
            sleep(3)
        answer = {
            "presentation": "narrative",
            "text": "Synthetische Testantwort zur Ernährung. Die Tabelle ist lesbar.\n\n| Bereich | Darstellung |\n| --- | --- |\n| Antwort | Lesbare Tabelle |",
            "conversation_title": "Ballaststoffzufuhr",
            "findings": [{
                "kind": "guidance",
                "text": "Der synthetische Tabelleninhalt kann gelesen werden.",
                "evidence_ids": [],
            }],
            "limitations": [],
            "follow_up": [],
            "suggested_messages": ["Ich möchte mein Gewicht halten."],
        }
        if request.get("stream") is True:
            self.stream_answer(request, messages, answer)
            return
        body = json.dumps({"choices": [{
            "message": {"role": "assistant", "content": json.dumps(answer)},
            "finish_reason": "stop",
        }]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(body)

    def stream_answer(self, request: dict, messages: list[dict], answer: dict) -> None:
        current = next((message.get("content") for message in reversed(messages) if message.get("role") == "user"), "")
        marker = _STREAM_ID.fullmatch(current) if isinstance(current, str) else None
        stream_id = marker.group(1) if marker else None
        slow = stream_id is not None or request["model"] == "synthetic-slow-model"
        if stream_id is not None:
            with _condition:
                if stream_id not in _streams and len(_streams) >= 128:
                    expired = next((key for key, value in _streams.items() if value["finished"]), None)
                    if expired is None:
                        self.send_error(503)
                        return
                    del _streams[expired]
                state = _streams.setdefault(stream_id, {"requests": 0, "release": 0, "chunks": 0, "finished": False})
                state["requests"] = int(state["requests"]) + 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def emit(delta: dict, finish: str | None = None) -> None:
            payload = {"id": "chatcmpl-synthetic", "object": "chat.completion.chunk", "created": 0,
                       "model": request["model"], "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            wire = ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode()
            # Deliberately split SSE lines and multi-byte text independently.
            for start in range(0, len(wire), 7):
                self.wfile.write(wire[start:start + 7])
            self.wfile.flush()

        def wait_for(phase: int) -> None:
            if stream_id is None:
                sleep(2)
                return
            with _condition:
                if not _condition.wait_for(lambda: int(_streams[stream_id]["release"]) >= phase, timeout=25):
                    raise TimeoutError

        try:
            emit({"role": "assistant", "content": ""})
            if slow:
                chunks = ['{"presentation":"narrative","text":"Synthetische Antwort: Äpfel 🍎',
                          ' und **Protein** werden schrittweise angezeigt.',
                          '","findings":[],"limitations":[],"suggested_messages":[]}']
                if isinstance(current, str) and current.startswith("synthetic-stream-invalid:"):
                    chunks[-1] = '" malformed final JSON'
                for phase, content in enumerate(chunks, 1):
                    wait_for(phase)
                    emit({"content": content})
                    if stream_id is not None:
                        with _condition:
                            _streams[stream_id]["chunks"] = phase
            else:
                emit({"content": json.dumps(answer, ensure_ascii=False)})
            emit({}, "stop")
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        finally:
            if stream_id is not None:
                with _condition:
                    _streams[stream_id]["finished"] = True


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
