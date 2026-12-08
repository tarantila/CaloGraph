from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.anthropic_tools as adapter
from app.ai.contracts import (
    AIMedia,
    AIMessage,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    FinishReason,
    GenerationRequest,
    ResponseSchema,
    ToolTurnRequest,
)
from app.ai.generation import GenerationFailure
from app.ai.outbound import OutboundError

KEY = "synthetic-anthropic-key"


def test_unclassified_decoder_error_is_sanitized_without_retry(monkeypatch):
    calls = []

    def malformed_response(*_args, **_kwargs):
        calls.append(True)
        raise ValueError(f"Upstream numeric decoding failed: {KEY}")

    monkeypatch.setattr(adapter, "fetch_provider_json", malformed_response)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)

    assert error.value.code == "invalid_response"
    assert error.value.fallback_safe is False
    assert calls == [True]
    assert KEY not in str(error.value)
    assert error.value.__suppress_context__ is True


@pytest.fixture(autouse=True)
def block_unmocked_provider_access(monkeypatch):
    def blocked(*_args, **_kwargs):
        raise AssertionError("Anthropic transport was not mocked")
    monkeypatch.setattr(adapter, "fetch_provider_json", blocked)


def _request(*, exchanges=(), schema=None, content="synthetic question", model_id="claude-test"):
    base = GenerationRequest(
        system_instruction="Use the supplied functions as needed.",
        messages=(AIMessage(role="user", content=content),), model_id=model_id,
        response_schema=schema,
    )
    tools = tuple(AIToolDefinition(name=f"tool_{i}", description="Synthetic tool.", parameters={"type": "object", "properties": {}}) for i in range(2))
    return ToolTurnRequest(request=base, tools=tools, exchanges=exchanges)


def _response(content, stop="tool_use"):
    return {"type": "message", "role": "assistant", "model": "claude-test", "content": content, "stop_reason": stop, "usage": {"input_tokens": 9, "output_tokens": 3}}


def _send(monkeypatch, response, captured=None):
    def fake(base_url, path, **kwargs):
        if captured is not None:
            captured.append((base_url, path, kwargs))
        return response
    monkeypatch.setattr(adapter, "fetch_provider_json", fake)


def _ids():
    return uuid4(), uuid4(), uuid4()


def _nested(depth):
    value = "deep"
    for _ in range(depth):
        value = [value]
    return value


def test_initial_parallel_turn_and_followup_replay(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    blocks = [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {"day": "2026-01-01"}, "caller": {"type": "direct"}},
        {"type": "tool_use", "id": "tu-2", "name": "tool_1", "input": {}},
    ]
    _send(monkeypatch, _response(blocks), captured)
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), _request(), 99)
    assert [call.call_id for call in first.calls] == ["tu-1", "tu-2"]
    assert first.usage.input_tokens == 9
    url, path, kwargs = captured[0]
    payload = json.loads(kwargs["request_body"])
    assert (url, path, kwargs["native"], kwargs["timeout_seconds"]) == ("https://api.anthropic.com/v1", "/messages", True, 60)
    assert kwargs["headers"] == {"x-api-key": KEY, "anthropic-version": "2023-06-01"}
    assert payload["stream"] is False
    assert payload["tools"][0] == {"name": "tool_0", "description": "Synthetic tool.", "input_schema": {"type": "object", "properties": {}}}
    assert payload["messages"] == [{"role": "user", "content": "synthetic question"}]
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="tu-1", content='{"days":[]}'), AIToolOutput(call_id="tu-2", content="{}")), state=first.provider_state)

    _send(monkeypatch, _response([{"type": "text", "text": "Done."}], "end_turn"), captured)
    final = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), _request(exchanges=(exchange,)), 20)
    assert final.final.content == "Done."
    assert final.final.finish_reason == FinishReason.SUCCESS
    followup = json.loads(captured[1][2]["request_body"])["messages"]
    assert followup[1] == {"role": "assistant", "content": blocks}
    assert followup[2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "tu-1", "content": '{"days":[]}'},
        {"type": "tool_result", "tool_use_id": "tu-2", "content": "{}"},
    ]}
    adapter.validate_anthropic_tool_continuation(owner, connection, invocation, 7, SecretStr(KEY), _request(), first)


def test_schema_media_and_final_stop_reasons(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response([{"type": "text", "text": "{}"}], "max_tokens"), captured)
    schema = ResponseSchema(name="answer", json_schema={"type": "object", "properties": {}})
    media = AIMedia(id="media-1", file_name="synthetic.png", media_type="image/png", data_base64="YWJj")
    request = ToolTurnRequest(
        request=GenerationRequest(system_instruction="Read it", messages=(AIMessage(role="user", content="synthetic", attachments=(media,)),), model_id="claude-test", response_schema=schema),
        tools=_request().tools,
    )
    result = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    assert result.final.finish_reason == FinishReason.LENGTH
    kwargs = captured[0][2]
    payload = json.loads(kwargs["request_body"])
    assert kwargs["max_request_bytes"] > 256 * 1024
    assert payload["output_config"] == {"format": {"type": "json_schema", "schema": schema.json_schema}}
    assert payload["messages"][0]["content"][2]["type"] == "image"

    _send(monkeypatch, _response([{"type": "text", "text": "No."}], "refusal"))
    refused = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert refused.final.finish_reason == FinishReason.REFUSAL


@pytest.mark.parametrize("blocks", [
    [{"type": "tool_use", "id": "same", "name": "tool_0", "input": {}}, {"type": "tool_use", "id": "same", "name": "tool_1", "input": {}}],
    [{"type": "tool_use", "id": "x", "name": "not_offered", "input": {}}],
    [{"type": "server_tool_use", "id": "x", "name": "search", "input": {}}],
    [{"type": "thinking", "thinking": "hidden"}],
    [{"type": "tool_use", "id": "x", "name": "tool_0", "input": {"credential": KEY}}],
])
def test_invalid_or_sensitive_provider_blocks_fail_closed(monkeypatch, blocks):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response(blocks))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"


def test_untrusted_or_rebound_continuation_and_request_fail_before_network(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response([{"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}}]))
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 2, SecretStr(KEY), _request(), 5)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_args, **_kwargs: pytest.fail("unexpected network call"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(uuid4(), connection, invocation, 2, SecretStr(KEY), _request(exchanges=(AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="tu-1", content="{}"),), state=first.provider_state),)), 5)
    assert error.value.code == "invalid_request"
    bad = first.model_copy(update={"provider_state": first.provider_state.model_copy(update={"payload_json": first.provider_state.payload_json.replace('"owner":"', '"owner":"other')})})
    with pytest.raises(GenerationFailure) as error:
        adapter.validate_anthropic_tool_continuation(owner, connection, invocation, 2, SecretStr(KEY), _request(), bad)
    assert error.value.code == "invalid_response"
    malformed = _request().model_copy(update={"tools": ()})
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 2, SecretStr(KEY), malformed, 5)
    assert error.value.code == "invalid_request"


def test_provider_failure_is_safely_mapped_without_retry(monkeypatch):
    calls = []
    def failed(*_args, **_kwargs):
        calls.append(1)
        raise OutboundError("authentication")
    monkeypatch.setattr(adapter, "fetch_provider_json", failed)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "authentication"
    assert len(calls) == 1
    assert KEY not in str(error.value)


def test_optional_empty_citations_replay_and_null_message_metadata(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    assistant_blocks = [
        {"type": "text", "text": "Checking.", "citations": []},
        {"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}},
    ]
    response = _response(assistant_blocks)
    response.update({"container": None, "context_management": None})
    _send(monkeypatch, response, captured)
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="tu-1", content="{}"),), state=first.provider_state)
    _send(monkeypatch, _response([{"type": "text", "text": "Done.", "citations": None}], "end_turn"), captured)
    final = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert final.final.content == "Done."
    assert json.loads(captured[1][2]["request_body"])["messages"][1]["content"] == assistant_blocks


@pytest.mark.parametrize("blocks", [
    [{"type": "tool_use", "id": "x", "name": "tool_0", "input": []}],
    [{"type": "tool_use", "id": "x", "name": "tool_0", "input": {"nested": {"a": float("nan")}}}],
    [{"type": "tool_use", "id": "x", "name": "tool_0", "input": {"nested": _nested(20)}}],
    [{"type": "tool_use", "id": str(i), "name": "tool_0", "input": {}} for i in range(5)],
    [{"type": "tool_use", "id": "x", "name": "tool_0", "input": {}, "caller": {"type": "server"}}],
])
def test_malformed_inputs_call_bounds_and_unsupported_callers_fail_closed(monkeypatch, blocks):
    _send(monkeypatch, _response(blocks))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"


def test_unknown_stop_reason_and_nonempty_citations_or_metadata_fail_closed(monkeypatch):
    _send(monkeypatch, _response([{"type": "text", "text": "answer"}], "pause_turn"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"
    for update in (
        {"content": [{"type": "text", "text": "answer", "citations": [{"type": "char_location"}]}]},
        {"container": {"id": "server-state"}},
    ):
        response = _response([{"type": "text", "text": "answer"}], "end_turn")
        response.update(update)
        _send(monkeypatch, response)
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
        assert error.value.code == "invalid_response"


def test_credential_echoes_are_rejected_in_response_tool_catalog_outputs_and_media_name(monkeypatch):
    escaped = '{"nested":"synthetic\\u002danthropic-key"}'
    for echoed in (KEY, json.dumps({"nested": json.dumps(KEY)}), escaped):
        _send(monkeypatch, _response([{"type": "text", "text": echoed}], "end_turn"))
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
        assert error.value.code == "invalid_response"

    owner, connection, invocation = _ids()
    unsafe_tools = list(_request().tools)
    unsafe_tools[0] = unsafe_tools[0].model_copy(update={"description": json.dumps({"secret": KEY})})
    unsafe_request = ToolTurnRequest(request=_request().request, tools=tuple(unsafe_tools))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), unsafe_request, 5)
    assert error.value.code == "invalid_request"

    _send(monkeypatch, _response([{"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}}]))
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    unsafe_output = AIToolOutput(call_id="tu-1", content=json.dumps({"nested": json.dumps(KEY)}))
    exchange = AIToolExchange(calls=first.calls, outputs=(unsafe_output,), state=first.provider_state)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_request"

    unsafe_blocks = [
        {"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {"nested": json.dumps(KEY)}},
        {"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {"nested": escaped}},
    ]
    for block in unsafe_blocks:
        _send(monkeypatch, _response([block]))
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
        assert error.value.code == "invalid_response"

    media = AIMedia(id="media-1", file_name=f"{KEY}.png", media_type="image/png", data_base64="YWJj")
    request = ToolTurnRequest(request=GenerationRequest(system_instruction="read", messages=(AIMessage(role="user", content="image", attachments=(media,)),), model_id="claude-test"), tools=_request().tools)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    assert error.value.code == "invalid_request"


def test_continuation_rebinding_and_catalog_mutations_are_rejected_before_read(monkeypatch):
    owner, connection, invocation = _ids()
    response = _response([{"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}}])
    _send(monkeypatch, response)
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 3, SecretStr(KEY), _request(), 5)
    request = _request()
    changed_tools = list(request.tools)
    changed_tools[0] = changed_tools[0].model_copy(update={"description": "Changed catalog."})
    changed_catalog = ToolTurnRequest(request=request.request, tools=tuple(changed_tools))
    changed_request = _request(content="changed synthetic question")
    bad_state = json.loads(first.provider_state.payload_json)
    bad_state["round"] = 1
    changed_round = first.model_copy(update={"provider_state": first.provider_state.model_copy(update={"payload_json": json.dumps(bad_state)})})
    cases = [
        (uuid4(), connection, invocation, 3, request, first),
        (owner, uuid4(), invocation, 3, request, first),
        (owner, connection, uuid4(), 3, request, first),
        (owner, connection, invocation, 4, request, first),
        (owner, connection, invocation, 3, _request(content="changed synthetic question", model_id="claude-other"), first),
        (owner, connection, invocation, 3, changed_request, first),
        (owner, connection, invocation, 3, changed_catalog, first),
        (owner, connection, invocation, 3, request, changed_round),
    ]
    for args in cases:
        with pytest.raises(GenerationFailure) as error:
            adapter.validate_anthropic_tool_continuation(*args[:4], SecretStr(KEY), args[4], args[5])
        assert error.value.code == "invalid_response"

    for echoed in (KEY, json.dumps({"nested": json.dumps(KEY)}), '{"nested":"synthetic\\u002danthropic-key"}'):
        state = json.loads(first.provider_state.payload_json)
        state["content"][0]["input"] = {"echo": echoed}
        unsafe = first.model_copy(update={"provider_state": first.provider_state.model_copy(update={"payload_json": json.dumps(state)})})
        with pytest.raises(GenerationFailure) as error:
            adapter.validate_anthropic_tool_continuation(owner, connection, invocation, 3, SecretStr(KEY), request, unsafe)
        assert error.value.code == "invalid_response"


def test_bad_output_order_state_bounds_and_reused_call_id_fail_before_send(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response([
        {"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}},
        {"type": "tool_use", "id": "tu-2", "name": "tool_1", "input": {}},
    ]))
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    wrong_order = AIToolExchange.model_construct(calls=first.calls, outputs=(AIToolOutput(call_id="tu-2", content="{}"), AIToolOutput(call_id="tu-1", content="{}")), state=first.provider_state)
    bad_request = ToolTurnRequest.model_construct(request=_request().request, tools=_request().tools, exchanges=(wrong_order,))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), bad_request, 5)
    assert error.value.code == "invalid_request"

    oversized_state = first.provider_state.model_copy(update={"payload_json": "{" + " " * 65_536 + "}"})
    oversized_result = first.model_copy(update={"provider_state": oversized_state})
    with pytest.raises(GenerationFailure) as error:
        adapter.validate_anthropic_tool_continuation(owner, connection, invocation, 1, SecretStr(KEY), _request(), oversized_result)
    assert error.value.code == "invalid_response"

    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="tu-1", content="{}"), AIToolOutput(call_id="tu-2", content="{}")), state=first.provider_state)
    _send(monkeypatch, _response([{"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}}]))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_response"


def test_invalid_timeout_model_construct_and_oversized_body_fail_before_io(monkeypatch):
    owner, connection, invocation = _ids()
    for timeout in (0, True):
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), timeout)
        assert error.value.code == "invalid_request"
    malformed = ToolTurnRequest.model_construct(request=_request().request, tools=(), exchanges=())
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), malformed, 5)
    assert error.value.code == "invalid_request"
    messages = tuple(AIMessage(role="user", content="é" * 8_000) for _ in range(32))
    large = ToolTurnRequest(request=GenerationRequest(system_instruction="x", messages=messages, model_id="claude-test"), tools=_request().tools)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), large, 5)
    assert error.value.code == "invalid_request"


def test_pdf_mapping_and_correlated_error_results(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response([{"type": "tool_use", "id": "tu-1", "name": "tool_0", "input": {}}]), captured)
    pdf = AIMedia(id="media-1", file_name="synthetic.pdf", media_type="application/pdf", data_base64="YWJj")
    request = ToolTurnRequest(request=GenerationRequest(system_instruction="read", messages=(AIMessage(role="user", content="pdf", attachments=(pdf,)),), model_id="claude-test"), tools=_request().tools)
    first = adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), request, 5)
    wire = json.loads(captured[0][2]["request_body"])
    assert wire["messages"][0]["content"][2]["type"] == "document"
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="tu-1", content="synthetic failure", is_error=True),), state=first.provider_state)
    _send(monkeypatch, _response([{"type": "text", "text": "handled"}], "end_turn"), captured)
    adapter.generate_anthropic_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), ToolTurnRequest(request=request.request, tools=request.tools, exchanges=(exchange,)), 5)
    replay = json.loads(captured[1][2]["request_body"])["messages"][-1]["content"]
    assert replay == [{"type": "tool_result", "tool_use_id": "tu-1", "content": "synthetic failure", "is_error": True}]


@pytest.mark.parametrize("code,status,fallback", [
    ("authentication", 401, False),
    ("rate_limited", 429, True),
    ("timeout", None, False),
])
def test_outbound_classification_preserves_safe_metadata_without_retry(monkeypatch, code, status, fallback):
    calls = []
    def failed(*_args, **_kwargs):
        calls.append(1)
        raise OutboundError(code, status=status, fallback_safe=fallback)
    monkeypatch.setattr(adapter, "fetch_provider_json", failed)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_anthropic_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert (error.value.code, error.value.status, error.value.fallback_safe) == (code, status, fallback)
    assert len(calls) == 1
    assert KEY not in str(error.value)
