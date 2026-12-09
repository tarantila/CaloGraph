from __future__ import annotations

import json
import socket
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.ai import compatible_tools as adapter
from app.ai.contracts import (
    AIMessage,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    GenerationRequest,
    ProviderKind,
    ResponseSchema,
    ToolTurnRequest,
)
from app.ai.generation import GenerationFailure
from app.ai.outbound import OutboundError

KEY = "synthetic-compatible-key"
BASE = "https://local.example/v1"


def _request(*, exchanges=(), schema=None) -> ToolTurnRequest:
    return ToolTurnRequest(
        request=GenerationRequest(
            system_instruction="Use the supplied functions as needed.",
            messages=(AIMessage(role="user", content="synthetic user question"),),
            model_id="local-test-model", response_schema=schema,
        ),
        tools=(AIToolDefinition(name="read_day", description="Synthetic read.", parameters={"type": "object", "properties": {}}),),
        exchanges=exchanges,
    )


def _response(message, reason="tool_calls"):
    return {"choices": [{"message": message, "finish_reason": reason}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


def _call(call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {"name": "read_day", "arguments": "{}"}}


def _escaped_key_json():
    escaped = "".join(f"\\u{ord(character):04x}" for character in KEY)
    return '{"credential":"' + escaped + '"}'


def _ids():
    return uuid4(), uuid4(), uuid4()


def _send(monkeypatch, response, captured=None):
    def fake(base_url, path, **kwargs):
        if captured is not None:
            captured.append((base_url, path, kwargs))
        return response
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", fake)


@pytest.mark.parametrize("provider", [ProviderKind.LOCAL, ProviderKind.GATEWAY])
@pytest.mark.parametrize("key", [None, SecretStr(KEY)])
def test_one_turn_and_correlated_followup_use_compatible_contract(monkeypatch, provider, key):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response({"role": "assistant", "content": "Reading.", "tool_calls": [_call()]}), captured)
    first = adapter.generate_compatible_tool_turn(owner, connection, invocation, 4, provider, BASE, key, _request(), 90)
    assert first.provider_state.provider == provider
    url, path, kwargs = captured[0]
    payload = json.loads(kwargs["request_body"])
    assert (url, path, kwargs["native"], kwargs["timeout_seconds"]) == (BASE, "/chat/completions", False, 60)
    assert kwargs["headers"] == ({"Authorization": f"Bearer {KEY}"} if key else {})
    assert payload["max_tokens"] == 1024
    assert "max_completion_tokens" not in payload
    assert payload["stream"] is False and payload["store"] is False and payload["tool_choice"] == "auto"
    assert payload["tools"][0]["function"]["name"] == "read_day"

    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content='{"days":[]}'),), state=first.provider_state)
    _send(monkeypatch, _response({"role": "assistant", "content": "Synthetic answer.", "tool_calls": None}, "stop"), captured)
    second = adapter.generate_compatible_tool_turn(owner, connection, invocation, 4, provider, BASE, key, _request(exchanges=(exchange,)), 10)
    assert second.final.content == "Synthetic answer."
    assert json.loads(captured[1][2]["request_body"])["messages"][-2:] == [
        {"role": "assistant", "content": "Reading.", "tool_calls": [_call()]},
        {"role": "tool", "tool_call_id": "call-1", "content": '{"days":[]}'}]
    adapter.validate_compatible_tool_continuation(owner, connection, invocation, 4, provider, BASE, key, _request(), first)


def test_optional_response_schema_is_forwarded_only_when_requested(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response({"role": "assistant", "content": "{}", "tool_calls": None}, "stop"), captured)
    schema = ResponseSchema(name="answer", json_schema={"type": "object", "properties": {}})
    adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, None, _request(schema=schema), 5)
    assert json.loads(captured[0][2]["request_body"])["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema.json_schema}}
    adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, None, _request(), 5)
    assert "response_format" not in json.loads(captured[1][2]["request_body"])


@pytest.mark.parametrize("provider", ["local", ProviderKind.OPENAI_API, ProviderKind.ANTHROPIC])
def test_only_actual_local_or_gateway_enum_is_accepted_before_io(monkeypatch, provider):
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(*_ids(), 1, provider, BASE, None, _request(), 5)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("base_url", ["", "file:///tmp/anything", "https://user@local.example/v1"])
def test_invalid_destination_is_rejected_before_io(monkeypatch, base_url):
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(*_ids(), 1, ProviderKind.LOCAL, base_url, None, _request(), 5)
    assert error.value.code == "invalid_request"


def test_empty_or_wrong_type_key_fails_closed(monkeypatch):
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    for key in (SecretStr(""), "not-a-secret"):
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_compatible_tool_turn(*_ids(), 1, ProviderKind.LOCAL, BASE, key, _request(), 5)
        assert error.value.code == "invalid_request"


def test_continuation_binds_identity_request_catalog_provider_and_destination_before_io(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    first = adapter.generate_compatible_tool_turn(owner, connection, invocation, 2, ProviderKind.LOCAL, BASE, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=first.provider_state)
    request = _request(exchanges=(exchange,))
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    invalid_calls = [
        (uuid4(), connection, invocation, 2, ProviderKind.LOCAL, BASE, request),
        (owner, uuid4(), invocation, 2, ProviderKind.LOCAL, BASE, request),
        (owner, connection, uuid4(), 2, ProviderKind.LOCAL, BASE, request),
        (owner, connection, invocation, 3, ProviderKind.LOCAL, BASE, request),
        (owner, connection, invocation, 2, ProviderKind.GATEWAY, BASE, request),
        (owner, connection, invocation, 2, ProviderKind.LOCAL, "https://other.example/v1", request),
        (owner, connection, invocation, 2, ProviderKind.LOCAL, BASE, _request(exchanges=(exchange,), schema=ResponseSchema(name="other", json_schema={"type": "object"}))),
    ]
    for user, conn, run, version, kind, destination, candidate in invalid_calls:
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_compatible_tool_turn(user, conn, run, version, kind, destination, SecretStr(KEY), candidate, 5)
        assert error.value.code == "invalid_request"
    adapter.validate_compatible_tool_continuation(
        owner, connection, invocation, 2, ProviderKind.LOCAL,
        "https://local.example:443/v1/", SecretStr(KEY), _request(), first,
    )
    with pytest.raises(GenerationFailure):
        adapter.validate_compatible_tool_continuation(
            owner, connection, invocation, 2, ProviderKind.LOCAL,
            "https://other.example/v1", SecretStr(KEY), _request(), first,
        )


def test_native_continuation_cannot_be_used_with_compatible_transport(monkeypatch):
    from app.ai import openai_tools

    owner, connection, invocation = _ids()
    captured = []
    monkeypatch.setattr(openai_tools, "fetch_provider_json", lambda base, path, **kwargs: captured.append((base, path, kwargs)) or _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    native = openai_tools.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    monkeypatch.setattr(openai_tools, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure):
        adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, SecretStr(KEY), _request(exchanges=(AIToolExchange(calls=native.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=native.provider_state),)), 5)
    assert captured[0][0:2] == ("https://api.openai.com/v1", "/chat/completions")
    assert captured[0][2]["native"] is True
    assert json.loads(captured[0][2]["request_body"])["max_completion_tokens"] == 1024


@pytest.mark.parametrize("echo", [json.dumps({"credential": KEY}), _escaped_key_json()])
@pytest.mark.parametrize("location", ["state", "output"])
def test_key_echo_in_compatible_continuation_is_rejected_before_io(monkeypatch, echo, location):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    first = adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, SecretStr(KEY), _request(), 5)
    state = first.provider_state
    output = "{}"
    calls = first.calls
    if location == "state":
        envelope = json.loads(state.payload_json)
        envelope["assistant"]["tool_calls"][0]["function"]["arguments"] = echo
        state = state.model_copy(update={"payload_json": json.dumps(envelope)})
        calls = (calls[0].model_copy(update={"arguments_json": echo}),)
    else:
        output = echo
    exchange = AIToolExchange(calls=calls, outputs=(AIToolOutput(call_id="call-1", content=output),), state=state)
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_request" and KEY not in str(error.value)


@pytest.mark.parametrize("content", [KEY, json.dumps({"escaped": "synthetic-compatible-key"})])
def test_plain_and_json_encoded_key_echo_are_rejected(monkeypatch, content):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": content, "tool_calls": None}, "stop"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(owner, connection, invocation, 1, ProviderKind.LOCAL, BASE, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response" and KEY not in str(error.value)


def test_transport_errors_are_sanitized_without_retry(monkeypatch):
    calls = []
    def fail(*_args, **_kwargs):
        calls.append(True)
        raise OutboundError("unavailable", status=502)
    monkeypatch.setattr("app.ai.openai_tools.fetch_provider_json", fail)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(*_ids(), 1, ProviderKind.GATEWAY, BASE, SecretStr(KEY), _request(), 5)
    assert calls == [True]
    assert error.value.code == "unavailable" and error.value.status == 502 and KEY not in str(error.value)


def test_allowlisted_https_uses_real_pinned_transport(monkeypatch):
    from app.ai import outbound

    calls = []

    class Response:
        status = 200
        def getheader(self, name, default=None):
            return "application/json" if name == "Content-Type" else default
        def read1(self, _size=-1):
            if getattr(self, "read_once", False):
                return b""
            self.read_once = True
            return json.dumps(_response({"role": "assistant", "content": "pinned", "tool_calls": None}, "stop")).encode()
        def close(self):
            pass

    class Connection:
        def __init__(self, endpoint, address, deadline, timeout):
            calls.append((endpoint.host, str(address.ip)))
            self.sock = None
        def putrequest(self, method, path, **_kwargs):
            calls.append((method, path))
        def putheader(self, _name, _value):
            pass
        def endheaders(self, body=None):
            calls.append(("body", len(body or b"")))
        def getresponse(self):
            return Response()
        def close(self):
            pass

    monkeypatch.setattr(outbound.settings, "ai_allowed_endpoints", BASE)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
    ])
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Connection)
    result = adapter.generate_compatible_tool_turn(*_ids(), 1, ProviderKind.LOCAL, BASE, None, _request(), 5)
    assert result.final.content == "pinned"
    assert ("local.example", "93.184.216.34") in calls
    assert ("POST", "/v1/chat/completions") in calls


def test_unallowlisted_destination_is_blocked_before_dns(monkeypatch):
    from app.ai import outbound

    monkeypatch.setattr(outbound.settings, "ai_allowed_endpoints", "https://approved.example/v1")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: pytest.fail("DNS should not run"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_compatible_tool_turn(*_ids(), 1, ProviderKind.GATEWAY, BASE, None, _request(), 5)
    assert error.value.code == "destination_blocked"
