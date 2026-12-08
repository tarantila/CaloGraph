from __future__ import annotations

import json
import socket
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.openai_tools as adapter
from app.ai.contracts import (
    AIMedia,
    AIMessage,
    AIProviderState,
    AIToolCall,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    FinishReason,
    GenerationRequest,
    ProviderKind,
    ResponseSchema,
    ToolTurnRequest,
)
from app.ai.generation import GenerationFailure
from app.ai.outbound import OutboundError

KEY = "synthetic-openai-key"


def _request(*, exchanges=(), schema=None, content="synthetic user question", model_id="gpt-test") -> ToolTurnRequest:
    request = GenerationRequest(
        system_instruction="Use the supplied functions as needed.",
        messages=(AIMessage(role="user", content=content),), model_id=model_id,
        response_schema=schema,
    )
    tools = tuple(AIToolDefinition(
        name=f"tool_{index}", description="Synthetic tool.",
        parameters={"type": "object", "properties": {"date": {"type": "string"}}},
    ) for index in range(8))
    return ToolTurnRequest(request=request, tools=tools, exchanges=exchanges)


def _ids():
    return uuid4(), uuid4(), uuid4()


def _send(monkeypatch, response, captured=None):
    def fake(base_url, path, **kwargs):
        if captured is not None:
            captured.append((base_url, path, kwargs))
        return response
    monkeypatch.setattr(adapter, "fetch_provider_json", fake)


def _call(call_id="call-1", name="tool_0", arguments='{"date":"2026-01-01"}'):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def _response(message, reason="tool_calls", usage=None):
    return {"choices": [{"message": message, "finish_reason": reason}], "usage": usage or {}}


def test_initial_and_followup_turn_use_chat_completions_wire_contract(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response({"role": "assistant", "content": "Checking the selected source.", "tool_calls": [_call()]}, usage={"prompt_tokens": 9, "completion_tokens": 2}), captured)
    first = adapter.generate_openai_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), _request(), 99)
    assert first.calls[0].name == "tool_0"
    assert first.usage.input_tokens == 9
    url, path, kwargs = captured[0]
    payload = json.loads(kwargs["request_body"])
    assert (url, path, kwargs["native"], kwargs["timeout_seconds"]) == ("https://api.openai.com/v1", "/chat/completions", True, 60)
    assert kwargs["headers"] == {"Authorization": f"Bearer {KEY}"}
    assert payload["store"] is False and payload["stream"] is False and len(payload["tools"]) == 8
    assert payload["tools"][0]["function"]["strict"] is False
    assert first.provider_state.model_id == "gpt-test"
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content='{"days":[]}'),), state=first.provider_state)

    _send(monkeypatch, _response({"role": "assistant", "content": "synthetic answer", "tool_calls": None}, "stop"), captured)
    second = adapter.generate_openai_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), _request(exchanges=(exchange,)), 20)
    assert second.final.content == "synthetic answer"
    followup = json.loads(captured[1][2]["request_body"])["messages"]
    assert followup[-2:] == [
        {"role": "assistant", "content": "Checking the selected source.", "tool_calls": [_call()]},
        {"role": "tool", "tool_call_id": "call-1", "content": '{"days":[]}'}]


def test_response_schema_is_forwarded_only_when_explicit(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response({"role": "assistant", "content": "{}", "tool_calls": None}, "stop"), captured)
    schema = ResponseSchema(name="answer", json_schema={"type": "object", "properties": {}})
    adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(schema=schema), 5)
    assert json.loads(captured[0][2]["request_body"])["response_format"] == {
        "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema.json_schema}}
    adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert "response_format" not in json.loads(captured[1][2]["request_body"])


@pytest.mark.parametrize("timeout", [True, 1.5, 0])
def test_invalid_timeout_is_rejected_before_io(monkeypatch, timeout):
    owner, connection, invocation = _ids()
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), timeout)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("arguments", ['{"a":1,"a":2}', '{"x":NaN}', '[1]', '{', '{"a":' + '[' * 17 + '0' + ']' * 17 + '}'])
def test_rejects_malformed_tool_arguments(arguments, monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call(arguments=arguments)]}))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"


@pytest.mark.parametrize("calls", [
    [_call(name="not_offered")], [_call(), _call()], [_call(arguments="{}") for _ in range(5)],
])
def test_rejects_unoffered_duplicate_or_excessive_calls(calls, monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": calls}))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"


def test_distinct_parallel_calls_for_same_tool_are_returned(monkeypatch):
    owner, connection, invocation = _ids()
    calls = [_call("call-1"), _call("call-2", arguments='{"date":"2026-01-02"}')]
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": calls}))
    result = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert tuple(call.call_id for call in result.calls) == ("call-1", "call-2")


def test_reused_tool_call_id_from_prior_round_is_rejected(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    first = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=first.provider_state)
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_response"


def test_continuation_exchanges_cannot_be_reordered(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call("call-1")] }))
    first = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    exchange_one = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=first.provider_state)

    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call("call-2")] }))
    second = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange_one,)), 5)
    exchange_two = AIToolExchange(calls=second.calls, outputs=(AIToolOutput(call_id="call-2", content="{}"),), state=second.provider_state)

    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange_two, exchange_one)), 5)
    assert error.value.code == "invalid_request"


def test_tool_output_byte_limits_are_enforced():
    with pytest.raises(ValueError):
        AIToolOutput(call_id="call-1", content="x" * 65_537)

    calls = [_call(f"call-{index}") for index in range(3)]
    # Tool output batches have a lower aggregate ceiling than three individually valid outputs.
    exchange = AIToolExchange(
        calls=tuple(AIToolCall(call_id=call["id"], name=call["function"]["name"], arguments_json=call["function"]["arguments"]) for call in calls),
        outputs=tuple(AIToolOutput(call_id=call["id"], content="x" * 50_000) for call in calls),
        state=AIProviderState(provider=ProviderKind.OPENAI_API, model_id="gpt-test", payload_json="{}"),
    )
    with pytest.raises(ValueError):
        _request(exchanges=(exchange,))


def test_continuation_rejects_owner_invocation_config_model_and_request_mutations_before_io(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    first = adapter.generate_openai_tool_turn(owner, connection, invocation, 2, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=first.provider_state)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    invalid = [
        (uuid4(), connection, invocation, 2, _request(exchanges=(exchange,))),
        (owner, uuid4(), invocation, 2, _request(exchanges=(exchange,))),
        (owner, connection, uuid4(), 2, _request(exchanges=(exchange,))),
        (owner, connection, invocation, 3, _request(exchanges=(exchange,))),
        (owner, connection, invocation, 2, _request(exchanges=(exchange,), content="changed question")),
        (owner, connection, invocation, 2, _request(exchanges=(exchange,), model_id="different-model")),
    ]
    changed = _request(exchanges=(exchange,))
    changed_tools = tuple(tool.model_copy(update={"description": "Changed schema offer."}) for tool in changed.tools)
    invalid.append((owner, connection, invocation, 2, ToolTurnRequest(request=changed.request, tools=changed_tools, exchanges=changed.exchanges)))
    for user, conn, run, version, request in invalid:
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_openai_tool_turn(user, conn, run, version, SecretStr(KEY), request, 5)
        assert error.value.code == "invalid_request"


def test_refusal_and_length_are_normalized_and_provider_errors_are_sanitized(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": "I cannot help with that.", "refusal": "I cannot help with that."}, "stop"))
    refusal = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert refusal.final.finish_reason == FinishReason.REFUSAL
    _send(monkeypatch, _response({"role": "assistant", "content": "partial answer", "tool_calls": None}, "length"))
    length = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert length.final.finish_reason == FinishReason.LENGTH
    def failed(*_args, **_kwargs):
        raise OutboundError("authentication")
    monkeypatch.setattr(adapter, "fetch_provider_json", failed)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "authentication" and KEY not in str(error.value)


def test_api_key_echoes_in_input_output_and_continuation_are_rejected(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call(arguments=json.dumps({"key": KEY}))]}))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(content=f"mention {KEY}"), 5)
    assert error.value.code == "invalid_request"

    _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
    first = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    output = AIToolOutput(call_id="call-1", content=KEY)
    exchange = AIToolExchange(calls=first.calls, outputs=(output,), state=first.provider_state)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_request"

    unsafe_payload = json.loads(first.provider_state.payload_json)
    unsafe_payload["assistant"]["tool_calls"][0]["function"]["arguments"] = json.dumps({"key": KEY})
    unsafe_state = first.provider_state.model_copy(update={"payload_json": json.dumps(unsafe_payload)})
    unsafe_call = first.calls[0].model_copy(update={"arguments_json": json.dumps({"key": KEY})})
    unsafe_exchange = AIToolExchange(calls=(unsafe_call,), outputs=(AIToolOutput(call_id="call-1", content="{}"),), state=unsafe_state)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(unsafe_exchange,)), 5)
    assert error.value.code == "invalid_request"


def test_body_bounds_and_attachment_only_media_allowance(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response({"role": "assistant", "content": "ok", "tool_calls": None}, "stop"), captured)
    messages = tuple(AIMessage(role="user", content="é" * 8_000) for _ in range(32))
    request = ToolTurnRequest(request=GenerationRequest(system_instruction="x", messages=messages, model_id="gpt-test"), tools=_request().tools)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    assert error.value.code == "invalid_request"
    assert not captured

    media_request = ToolTurnRequest(
        request=GenerationRequest(system_instruction="x", messages=(AIMessage(
            role="user", content="look", attachments=(AIMedia(
                id="media-1", file_name="synthetic.png", media_type="image/png", data_base64="A" * 400_000,
            ),),
        ),), model_id="gpt-test"), tools=_request().tools,
    )
    adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), media_request, 5)
    assert captured[-1][2]["max_request_bytes"] == adapter.MAX_MEDIA_PROVIDER_REQUEST_BYTES


def test_adapter_uses_real_pinned_transport_with_fake_dns_and_socket(monkeypatch):
    from app.ai import outbound

    calls = []

    class Response:
        status = 200
        def getheader(self, _name, default=None):
            return "application/json" if _name == "Content-Type" else default
        def read1(self, _size=-1):
            if getattr(self, "read_once", False):
                return b""
            self.read_once = True
            return json.dumps(_response({"role": "assistant", "content": "pinned response", "tool_calls": None}, "stop")).encode()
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
            calls.append(("closed", True))

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443)),
    ])
    monkeypatch.setattr(outbound, "_PinnedHTTPSConnection", Connection)
    owner, connection, invocation = _ids()
    result = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert result.final.content == "pinned response"
    assert ("api.openai.com", "93.184.216.34") in calls
    assert ("POST", "/v1/chat/completions") in calls


def test_response_content_key_echo_is_rejected(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": f"leak {KEY}", "tool_calls": None}, "stop"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response" and KEY not in str(error.value)


def _escaped_key_json(*, key_position=False, duplicate=False):
    escaped = "".join(f"\\u{ord(character):04x}" for character in KEY)
    if key_position:
        return '{"' + escaped + '":"value"}'
    suffix = ',"key":"safe"' if duplicate else ""
    return '{"key":"' + escaped + '"' + suffix + '}'


@pytest.mark.parametrize("location", ["arguments", "answer", "commentary", "duplicate-value", "object-key"])
def test_json_escaped_credentials_in_responses_are_rejected(monkeypatch, location):
    encoded = _escaped_key_json(
        key_position=location == "object-key", duplicate=location == "duplicate-value",
    )
    assert KEY not in encoded
    owner, connection, invocation = _ids()
    if location in {"arguments", "object-key"}:
        message = {"role": "assistant", "content": None, "tool_calls": [_call(arguments=encoded)]}
        reason = "tool_calls"
    elif location == "commentary":
        message = {"role": "assistant", "content": encoded, "tool_calls": [_call()]}
        reason = "tool_calls"
    else:
        message = {"role": "assistant", "content": encoded}
        reason = "stop"
    _send(monkeypatch, _response(message, reason))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response" and KEY not in str(error.value)


@pytest.mark.parametrize("location", ["prompt", "output", "continuation"])
def test_json_escaped_credentials_are_blocked_before_outbound_send(monkeypatch, location):
    encoded = _escaped_key_json()
    owner, connection, invocation = _ids()
    if location == "prompt":
        request = _request(content=encoded)
    else:
        _send(monkeypatch, _response({"role": "assistant", "content": None, "tool_calls": [_call()]}))
        first = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
        state, calls = first.provider_state, first.calls
        if location == "continuation":
            envelope = json.loads(state.payload_json)
            envelope["assistant"]["tool_calls"][0]["function"]["arguments"] = encoded
            state = state.model_copy(update={"payload_json": json.dumps(envelope)})
            calls = (calls[0].model_copy(update={"arguments_json": encoded}),)
        exchange = AIToolExchange(
            calls=calls, state=state,
            outputs=(AIToolOutput(call_id="call-1", content=encoded if location == "output" else "{}"),),
        )
        request = _request(exchanges=(exchange,))
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    assert error.value.code == "invalid_request" and KEY not in str(error.value)


def test_excessively_nested_json_text_is_rejected_before_io(monkeypatch):
    owner, connection, invocation = _ids()
    request = _request(content="[" * 150 + "0" + "]" * 150)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("field,value", [
    ("function_call", {"name": "legacy", "arguments": "{}"}),
    ("audio", {"data": "synthetic"}),
    ("annotations", [{"type": "url_citation"}]),
])
def test_unsupported_active_message_fields_are_rejected(monkeypatch, field, value):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({"role": "assistant", "content": "answer", field: value}, "stop"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"


def test_inert_null_message_fields_do_not_prevent_text_answer(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response({
        "role": "assistant", "content": "answer", "function_call": None, "audio": None, "annotations": None,
    }, "stop"))
    result = adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert result.final.content == "answer"


@pytest.mark.parametrize("upstream", [
    OutboundError("unavailable", fallback_safe=True),
    OutboundError("unavailable", status=503),
    OutboundError("unavailable", status=502),
])
def test_transport_failures_preserve_only_safe_retry_metadata(monkeypatch, upstream):
    owner, connection, invocation = _ids()

    def fail(*_args, **_kwargs):
        raise upstream

    monkeypatch.setattr(adapter, "fetch_provider_json", fail)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_openai_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == upstream.code
    assert error.value.status == upstream.status
    assert error.value.fallback_safe == upstream.fallback_safe
    assert KEY not in str(error.value)
