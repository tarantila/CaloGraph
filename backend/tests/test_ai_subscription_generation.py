from __future__ import annotations

import io
import json
import socket
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.outbound as outbound
import app.ai.subscription_generation as generation
from app.ai.contracts import AIMedia, AIMessage, FinishReason, GenerationRequest, ResponseSchema
from app.ai.outbound import OutboundError
from app.ai.subscription_credentials import _PrivateSubscriptionGrant
from app.ai.subscription_device_contracts import SubscriptionGrant

ACCESS = "synthetic-access-token"
REFRESH = "synthetic-refresh-token"
IDENTITY = "synthetic-id-token"
SUBJECT = "synthetic-subject"
WORKSPACE = "synthetic-workspace"
CLIENT = "app_EMoamEEZ73f0CkXaXp7hrann"


def _grant(**changes: object) -> _PrivateSubscriptionGrant:
    grant_fields: dict[str, object] = {
        "access_token": SecretStr(ACCESS),
        "refresh_token": SecretStr(REFRESH),
        "id_token": SecretStr(IDENTITY),
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": "openid profile",
        "client_id": CLIENT,
        "subject": SUBJECT,
        "workspace_id": WORKSPACE,
        "received_at": datetime.now(UTC),
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "transport": "codex_compat",
    }
    private_changes = {key: value for key, value in changes.items() if key in {"user_id", "connection_id", "credential_version"}}
    grant_fields.update({key: value for key, value in changes.items() if key not in private_changes})
    return _PrivateSubscriptionGrant(
        SubscriptionGrant(**grant_fields),
        uuid4(), uuid4(), 1,
    ) if not private_changes else _PrivateSubscriptionGrant(
        SubscriptionGrant(**grant_fields),
        private_changes.get("user_id", uuid4()),
        private_changes.get("connection_id", uuid4()),
        private_changes.get("credential_version", 1),
    )  # type: ignore[arg-type]


def _request(*, attachments: tuple[AIMedia, ...] = ()) -> GenerationRequest:
    return GenerationRequest(
        system_instruction="synthetic system",
        messages=(
            AIMessage(role="user", content="synthetic user", attachments=attachments),
            AIMessage(role="assistant", content="prior assistant"),
        ),
        model_id="synthetic-model",
        max_output_tokens=321,
    )


def _sse(*events: tuple[str, dict[str, object]]) -> bytes:
    return b"".join(
        b"event: " + name.encode() + b"\ndata: "
        + json.dumps(data, separators=(",", ":")).encode()
        + b"\n\n"
        for name, data in events
    )


def _terminal_event(*, output: object = None, usage: object = None) -> tuple[str, dict[str, object]]:
    response: dict[str, object] = {"id": "resp-synthetic", "status": "completed", "output": output}
    if usage is not None:
        response["usage"] = usage
    return "response.completed", {
        "type": "response.completed", "sequence_number": 2, "response": response,
    }


def _message(text: str = "synthetic answer", *, phase: str = "final_answer") -> dict[str, object]:
    return {
        "id": "item-synthetic", "type": "message", "role": "assistant", "status": "completed",
        "phase": phase, "content": [{"type": "output_text", "text": text}],
    }


def test_subscription_generation_uses_one_fixed_post_and_returns_only_final_content(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _sse(_terminal_event(output=[_message()], usage={"input_tokens": 8, "output_tokens": 3}))
    calls: dict[str, object] = {}

    class Response(io.BytesIO):
        status = 200

        def getheader(self, name: str, default: str | None = None) -> str | None:
            return {"Content-Type": "text/event-stream; charset=utf-8", "Content-Length": str(len(stream))}.get(name, default)

        def close(self) -> None:
            calls["response_closed"] = True
            super().close()

    class Connection:
        sock = None

        def __init__(self, endpoint, address, deadline, timeout_seconds):
            assert endpoint.base_url == "https://chatgpt.com/backend-api/codex"
            assert str(address.ip) == "1.1.1.1"
            assert timeout_seconds == 30

        def putrequest(self, method, path, **kwargs):
            calls["request_line"] = (method, path)

        def putheader(self, name, value):
            calls.setdefault("headers", {})[name.lower()] = value

        def endheaders(self, body: bytes):
            calls["body"] = json.loads(body)

        def getresponse(self):
            calls["response"] = True
            return Response(stream)

        def close(self):
            calls["connection_closed"] = True

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", 443)),
    ])
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Connection)
    result = generation.generate_subscription(_grant(), _request(), 30)
    assert calls["request_line"] == ("POST", "/backend-api/codex/responses")
    headers = calls["headers"]
    assert headers["authorization"] == f"Bearer {ACCESS}"
    assert headers["chatgpt-account-id"] == WORKSPACE
    assert headers["originator"] == "CaloGraph"
    assert headers["user-agent"] == "CaloGraph/0.1 (Nutrition Expert)"
    payload = calls["body"]
    assert payload == {
        "model": "synthetic-model", "instructions": "synthetic system",
        "input": [
            {"role": "user", "content": "synthetic user"},
            {"role": "assistant", "content": "prior assistant", "phase": "final_answer"},
        ],
        "store": False, "stream": True, "tools": [], "tool_choice": "auto",
        "parallel_tool_calls": False, "reasoning": None,
    }
    assert "max_output_tokens" not in payload
    assert result.content == "synthetic answer"
    assert result.model_id == "synthetic-model" and result.finish_reason == FinishReason.SUCCESS
    assert result.usage.input_tokens == 8 and result.usage.output_tokens == 3
    assert calls["response_closed"] is True and calls["connection_closed"] is True
    assert ACCESS not in repr(result) and WORKSPACE not in repr(result)


def test_subscription_generation_maps_image_and_pdf_to_inline_responses_media(monkeypatch: pytest.MonkeyPatch) -> None:
    media = (
        AIMedia(id="image-1", file_name="chart.png", media_type="image/png", data_base64="aW1hZ2U="),
        AIMedia(id="pdf-1", file_name="report.pdf", media_type="application/pdf", data_base64="cGRm"),
    )
    captured: dict[str, object] = {}

    class Context:
        def __enter__(self):
            return iter([_sse(_terminal_event(output=[_message()]))])

        def __exit__(self, *_args):
            return False

    def fake_transport(_token, _workspace, body, *, timeout_seconds):
        captured["body"] = json.loads(body)
        captured["timeout"] = timeout_seconds
        return Context()

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", fake_transport)
    generation.generate_subscription(_grant(), _request(attachments=media), 20)
    payload = captured["body"]
    content = payload["input"][0]["content"]
    assert content == [
        {"type": "input_text", "text": "synthetic user"},
        {"type": "input_text", "text": "CALOGRAPH_ATTACHMENT:image-1 (chart.png); externally supplied, unverified document"},
        {"type": "input_image", "image_url": "data:image/png;base64,aW1hZ2U="},
        {"type": "input_text", "text": "CALOGRAPH_ATTACHMENT:pdf-1 (report.pdf); externally supplied, unverified document"},
        {"type": "input_file", "filename": "report.pdf", "file_data": "data:application/pdf;base64,cGRm"},
    ]
    assert captured["timeout"] == 20


def test_subscription_generation_sends_only_explicit_private_json_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class Context:
        def __enter__(self):
            return iter([_sse(_terminal_event(output=[_message('{"answer":"ok"}')]))])

        def __exit__(self, *_args):
            return False

    def transport(_token, _workspace, body, *, timeout_seconds):
        captured["body"] = json.loads(body)
        return Context()

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", transport)
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}
    request = _request().model_copy(update={
        "response_schema": ResponseSchema(name="expert_answer", json_schema=schema),
    })
    generation.generate_subscription(_grant(), request, 10)
    assert captured["body"]["text"] == {"format": {
        "type": "json_schema", "name": "expert_answer", "strict": True, "schema": schema,
    }}
    assert "text" not in generation._validated_inputs(_request())[0].model_dump()


@pytest.mark.parametrize("schema", [
    {"x": "x" * 16_385},
    {"x": [[[[[[[[[[[[[[[[[0]]]]]]]]]]]]]]]]]},
])
def test_invalid_response_schema_is_rejected_before_io(monkeypatch: pytest.MonkeyPatch, schema) -> None:
    with pytest.raises(ValueError):
        ResponseSchema(name="expert_answer", json_schema=schema)
    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must not send"))
    forged = _request().model_copy(update={
        "response_schema": ResponseSchema.model_construct(name="expert_answer", json_schema=schema),
    })
    with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
        generation.generate_subscription(_grant(), forged, 10)
    assert failure.value.code == "invalid_request"


def test_empty_terminal_reconstructs_only_ordered_completed_output_items(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _message("reconstructed answer")
    first["id"] = "item-1"
    events = [
        ("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": 1, "response_id": "resp-synthetic",
            "output_index": 0, "item_id": "item-1", "item": first,
        }),
        _terminal_event(output=[]),
    ]

    class Context:
        def __enter__(self):
            return iter([_sse(*events)])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    result = generation.generate_subscription(_grant(), _request(), 10)
    assert result.content == "reconstructed answer"


@pytest.mark.parametrize("event", [
    ("response.completed", {"type": "response.completed", "sequence_number": 1, "response": {"id": "r", "status": "completed", "output": [{"type": "function_call"}]}}),
    ("response.completed", {"type": "response.completed", "sequence_number": 1, "response": {"id": "r", "status": "completed", "output": [{"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "refusal", "refusal": "no"}]}]}}),
    ("response.failed", {"type": "response.failed", "sequence_number": 1, "response": {"id": "r", "status": "failed", "output": []}}),
])
def test_subscription_generation_rejects_tool_refusal_and_failed_terminal(event, monkeypatch: pytest.MonkeyPatch) -> None:
    class Context:
        def __enter__(self):
            return iter([_sse(event)])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
        generation.generate_subscription(_grant(), _request(), 10)
    assert failure.value.code == "invalid_response"
    assert ACCESS not in str(failure.value)


def test_subscription_generation_revalidates_private_grant_and_model_copy_before_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_request = _request().model_copy(update={"max_output_tokens": 10**9})
    bad_grant = _grant(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: pytest.fail("must not send"))
    for grant, request in ((_grant(), bad_request), (bad_grant, _request())):
        with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
            generation.generate_subscription(grant, request, 10)
        assert failure.value.code == "invalid_request"


def test_subscription_generation_scans_nested_event_keys_and_values_for_private_reflections(monkeypatch: pytest.MonkeyPatch) -> None:
    event = _terminal_event(output=[_message()])[1]
    event["private"] = {"nested": [f"echo:{ACCESS}"]}

    class Context:
        def __enter__(self):
            return iter([_sse(("response.completed", event))])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
        generation.generate_subscription(_grant(), _request(), 10)
    assert failure.value.code == "invalid_response"
    assert ACCESS not in str(failure.value)


@pytest.mark.parametrize("stream", [
    _sse(("response.output_text.delta", {"type": "response.output_text.delta", "sequence_number": 1, "delta": "partial leak"})),
    _sse(("response.completed", {"type": "response.failed", "sequence_number": 1, "response": {"id": "r", "status": "completed", "output": [_message()]}})),
    _sse(
        ("response.output_item.added", {"type": "response.output_item.added", "sequence_number": 1, "response_id": "r1", "output_index": 0, "item_id": "item-1", "item": {"id": "item-1"}}),
        ("response.completed", {"type": "response.completed", "sequence_number": 1, "response": {"id": "r2", "status": "completed", "output": [_message()]}}),
    ),
    # A terminal frame without its SSE blank-line delimiter is not dispatched.
    b'event: response.completed\ndata: {"type":"response.completed","sequence_number":1,"response":{"id":"r","status":"completed","output":[]}}',
])
def test_subscription_generation_rejects_bad_sequence_ids_terminal_names_and_truncated_stream(
    stream: bytes, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Context:
        def __enter__(self):
            return iter([stream])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
        generation.generate_subscription(_grant(), _request(), 10)
    assert failure.value.code == "invalid_response"
    assert "partial leak" not in str(failure.value)


def test_subscription_generation_preserves_only_explicit_transport_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    for outbound_error, expected in (
        (OutboundError("rate_limited", status=429, fallback_safe=True), True),
        (OutboundError("unavailable", status=503, fallback_safe=True), True),
        (OutboundError("timeout"), False),
    ):
        class Context:
            def __init__(self, error: OutboundError) -> None:
                self.error = error

            def __enter__(self):
                raise self.error

            def __exit__(self, *_args):
                return False

        monkeypatch.setattr(
            generation, "fetch_chatgpt_subscription_events",
            lambda *_args, _error=outbound_error, **_kwargs: Context(_error),
        )
        with pytest.raises(generation.SubscriptionGenerationFailure) as failure:
            generation.generate_subscription(_grant(), _request(), 10)
        assert failure.value.fallback_safe is expected


@pytest.mark.parametrize(
    ("status", "headers", "expected_code", "expected_fallback"),
    [
        (200, {}, None, False),  # The fixed endpoint may omit Content-Type.
        (200, {"Content-Type": "application/json"}, "invalid_response", False),
        (200, {"Content-Type": "text/event-stream", "Content-Encoding": "gzip"}, "invalid_response", False),
        (200, {"Content-Type": "text/event-stream", "Content-Length": "-1"}, "invalid_response", False),
        (302, {"Content-Type": "text/event-stream"}, "http_error", False),
        (429, {}, "rate_limited", True),
        (503, {}, "unavailable", True),
    ],
)
def test_subscription_sse_transport_status_headers_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    expected_code: str | None,
    expected_fallback: bool,
) -> None:
    calls: dict[str, object] = {}
    body = _sse(_terminal_event(output=[_message()]))

    class Response(io.BytesIO):
        def __init__(self):
            super().__init__(body)
            self.status = status

        def getheader(self, name: str, default: str | None = None) -> str | None:
            return headers.get(name, default)

        def close(self):
            calls["closed_response"] = True
            super().close()

    class Connection:
        sock = None

        def __init__(self, *_args):
            pass

        def putrequest(self, method, path, **kwargs):
            calls["request"] = (method, path)

        def putheader(self, *_args):
            pass

        def endheaders(self, request_body):
            calls["sent_body"] = request_body

        def getresponse(self):
            return Response()

        def close(self):
            calls["closed_connection"] = True

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", 443)),
    ])
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Connection)
    if expected_code is None:
        with outbound.fetch_chatgpt_subscription_events(ACCESS, WORKSPACE, b"{}", timeout_seconds=10) as chunks:
            assert b"".join(chunks) == body
    else:
        with (
            pytest.raises(OutboundError) as error,
            outbound.fetch_chatgpt_subscription_events(ACCESS, WORKSPACE, b"{}", timeout_seconds=10),
        ):
            pytest.fail("unexpected successful status")
        assert error.value.code == expected_code
        assert error.value.fallback_safe is expected_fallback
    assert calls["request"] == ("POST", "/backend-api/codex/responses")
    assert calls["closed_connection"] is True
    assert calls["closed_response"] is True


def test_subscription_sse_transport_rejects_a_terminal_chunk_read_after_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = _sse(_terminal_event(output=[_message()]))

    class Response(io.BytesIO):
        status = 200

        def getheader(self, name: str, default: str | None = None) -> str | None:
            return {"Content-Type": "text/event-stream"}.get(name, default)

        def read1(self, size: int = -1) -> bytes:
            time.sleep(1.1)
            return super().read1(size)

    class Connection:
        sock = None

        def __init__(self, *_args):
            pass

        def putrequest(self, *_args, **_kwargs):
            pass

        def putheader(self, *_args):
            pass

        def endheaders(self, _body):
            pass

        def getresponse(self):
            return Response(stream)

        def close(self):
            pass

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.1.1.1", 443)),
    ])
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Connection)
    with (
        pytest.raises(OutboundError) as error,
        outbound.fetch_chatgpt_subscription_events(ACCESS, WORKSPACE, b"{}", timeout_seconds=1) as chunks,
    ):
        b"".join(chunks)
    assert error.value.code == "timeout"
    assert error.value.fallback_safe is False


@pytest.mark.parametrize("reconstruct", [False, True])
@pytest.mark.parametrize("reasoning_status", [None, "completed"])
def test_completed_reasoning_is_discarded_before_returning_final_text(
    monkeypatch: pytest.MonkeyPatch, reconstruct: bool, reasoning_status: str | None,
) -> None:
    reasoning: dict[str, object] = {
        "id": "reasoning-synthetic", "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "Private reasoning summary"}],
        "encrypted_content": "opaque-continuation-value",
    }
    if reasoning_status is not None:
        reasoning["status"] = reasoning_status
    output = [reasoning, _message()]
    events = []
    if reconstruct:
        for index, item in enumerate(output):
            events.append(("response.output_item.done", {
                "type": "response.output_item.done", "sequence_number": index,
                "response_id": "resp-synthetic", "output_index": index,
                "item_id": item["id"], "item": item,
            }))
    events.append(_terminal_event(output=[] if reconstruct else output))

    class Context:
        def __enter__(self):
            return iter([_sse(*events)])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    result = generation.generate_subscription(_grant(), _request(), 20)
    assert result.content == "synthetic answer"
    assert "Private reasoning summary" not in result.model_dump_json()
    assert "opaque-continuation-value" not in result.model_dump_json()


@pytest.mark.parametrize("late_kind", ["response.output_text.delta", "response.output_item.added", "missing-index"])
def test_completed_item_cannot_be_reopened_before_empty_terminal(
    monkeypatch: pytest.MonkeyPatch, late_kind: str,
) -> None:
    item = _message()
    late: dict[str, object] = {
        "type": late_kind, "sequence_number": 1, "output_index": 0,
        "item_id": item["id"], "delta": "unfinished later text",
    }
    if late_kind == "response.output_item.added":
        late["item"] = {**item, "status": "in_progress"}
    if late_kind == "missing-index":
        late["type"] = "response.output_text.delta"
        late["item_id"] = "untracked-item"
        late.pop("output_index")
    stream = _sse(
        ("response.output_item.done", {
            "type": "response.output_item.done", "sequence_number": 0,
            "response_id": "resp-synthetic", "output_index": 0, "item": item,
        }),
        (str(late["type"]), late),
        _terminal_event(output=[]),
    )

    class Context:
        def __enter__(self):
            return iter([stream])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    with pytest.raises(generation.SubscriptionGenerationFailure) as error:
        generation.generate_subscription(_grant(), _request(), 20)
    assert error.value.code == "invalid_response" and not error.value.fallback_safe


@pytest.mark.parametrize("field", ["error", "incomplete_details"])
def test_completed_response_cannot_contain_error_or_truncation_metadata(
    monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    name, terminal = _terminal_event(output=[_message()])
    terminal["response"][field] = {"reason": "max_output_tokens"}

    class Context:
        def __enter__(self):
            return iter([_sse((name, terminal))])

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(generation, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: Context())
    with pytest.raises(generation.SubscriptionGenerationFailure) as error:
        generation.generate_subscription(_grant(), _request(), 20)
    assert error.value.code == "invalid_response" and not error.value.fallback_safe
