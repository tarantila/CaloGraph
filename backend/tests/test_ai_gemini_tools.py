from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.gemini_tools as adapter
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

KEY = "synthetic-gemini-key"


@pytest.fixture(autouse=True)
def block_unmocked_provider_access(monkeypatch):
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_a, **_kw: pytest.fail("Gemini transport was not mocked"))


def _request(*, exchanges=(), schema=None, messages=None, model_id="gemini-test"):
    request = GenerationRequest(
        system_instruction="Use the supplied functions as needed.",
        messages=tuple(messages or (AIMessage(role="user", content="synthetic user question"),)),
        model_id=model_id, max_output_tokens=444, response_schema=schema,
    )
    tools = tuple(AIToolDefinition(
        name=f"tool_{i}", description="Synthetic tool.",
        parameters={"type": "object", "properties": {"date": {"type": "string"}}},
    ) for i in range(2))
    return ToolTurnRequest(request=request, tools=tools, exchanges=exchanges)


def _ids():
    return uuid4(), uuid4(), uuid4()


def _part(name="tool_0", args=None, call_id="native-1", **extra):
    call = {"name": name, "args": {} if args is None else args}
    if call_id is not None:
        call["id"] = call_id
    call.update(extra.pop("call_extra", {}))
    return {"functionCall": call, **extra}


def _response(parts, reason="STOP", usage=None):
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": reason}],
            "usageMetadata": usage or {}}


def _nested(depth):
    value = 0
    for _ in range(depth):
        value = {"x": value}
    return value


def _send(monkeypatch, response, captured=None):
    def fake(base_url, path, **kwargs):
        if captured is not None:
            captured.append((base_url, path, kwargs))
        return response
    monkeypatch.setattr(adapter, "fetch_provider_json", fake)


def _turn(monkeypatch, response, *, request=None, captured=None):
    _send(monkeypatch, response, captured)
    return adapter.generate_gemini_tool_turn(*_ids(), 7, SecretStr(KEY), request or _request(), 99)


@pytest.mark.parametrize("status", [
    None,
    {"modelStage": "STABLE", "retirementTime": "2030-01-01T00:00:00Z", "message": "Synthetic lifecycle metadata."},
])
def test_documented_model_status_metadata_does_not_change_final_answer(monkeypatch, status):
    response = _response([{"text": "Done."}])
    response["modelStatus"] = status
    _send(monkeypatch, response)
    result = adapter.generate_gemini_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert result.final.content == "Done."
    assert result.final.finish_reason == FinishReason.SUCCESS


@pytest.mark.parametrize("status", ["invalid object", {"modelStage": "STABLE", "message": KEY}])
def test_model_status_metadata_rejects_invalid_shapes_and_credential_echoes(monkeypatch, status):
    response = _response([{"text": "Done."}])
    response["modelStatus"] = status
    _send(monkeypatch, response)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response"
    assert error.value.fallback_safe is False
    assert KEY not in str(error.value)


def test_initial_and_followup_turn_use_gemini_wire_contract_and_replay_exact_parts(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    parts = [{"text": "Checking.", "thought": True, "thoughtSignature": "opaque"},
             _part(args={"date": "2026-01-01"}, call_id="native-1", thoughtSignature="sig-1"),
             {"text": "One more check."}, _part(name="tool_1", args={}, call_id=None, thoughtSignature="sig-2")]
    _send(monkeypatch, _response(parts, usage={"promptTokenCount": 12, "candidatesTokenCount": 4}), captured)
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), _request(), 99)
    assert tuple(c.call_id for c in first.calls) == ("native-1", "gemini-0-3")
    assert first.usage.input_tokens == 12 and first.usage.output_tokens == 4
    base, path, options = captured[0]
    assert (base, path, options["timeout_seconds"], options["native"]) == (
        "https://generativelanguage.googleapis.com/v1beta", "/models/gemini-test:generateContent", 60, True)
    assert options["headers"] == {"x-goog-api-key": KEY}
    payload = json.loads(options["request_body"])
    assert payload["systemInstruction"] == {"parts": [{"text": "Use the supplied functions as needed."}]}
    assert payload["contents"] == [{"role": "user", "parts": [{"text": "synthetic user question"}]}]
    assert payload["generationConfig"] == {"maxOutputTokens": 444, "candidateCount": 1}
    assert payload["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == _request().tools[0].parameters
    assert payload["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}

    outputs = (AIToolOutput(call_id="native-1", content='{"days":[]}'),
               AIToolOutput(call_id="gemini-0-3", content="partial", is_error=True))
    exchange = AIToolExchange(calls=first.calls, outputs=outputs, state=first.provider_state)
    followup_request = _request(exchanges=(exchange,))
    _send(monkeypatch, _response([{"text": "The answer."}], "STOP"), captured)
    second = adapter.generate_gemini_tool_turn(owner, connection, invocation, 7, SecretStr(KEY), followup_request, 10)
    assert second.final.content == "The answer."
    contents = json.loads(captured[1][2]["request_body"])["contents"]
    assert contents[1] == {"role": "model", "parts": parts}
    assert contents[2] == {"role": "user", "parts": [
        {"functionResponse": {"name": "tool_0", "id": "native-1", "response": {"output": '{"days":[]}'}}},
        {"functionResponse": {"name": "tool_1", "response": {"error": "partial"}}},
    ]}
    adapter.validate_gemini_tool_continuation(owner, connection, invocation, 7, SecretStr(KEY), _request(), first)


def test_optional_model_content_role_is_replayed_as_model(monkeypatch):
    owner, connection, invocation = _ids()
    response = {"candidates": [{"content": {"parts": [_part()]}, "finishReason": "STOP"}]}
    _send(monkeypatch, response)
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(
        calls=first.calls,
        outputs=(AIToolOutput(call_id=first.calls[0].call_id, content="{}"),),
        state=first.provider_state,
    )
    captured = []
    _send(monkeypatch, _response([{"text": "done"}]), captured)
    adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert json.loads(captured[0][2]["request_body"])["contents"][1] == {
        "role": "model", "parts": [_part()],
    }


def test_large_opaque_thought_signature_is_preserved_when_state_fits_bound(monkeypatch):
    owner, connection, invocation = _ids()
    signature = "opaque-signature-" * 600
    parts = [_part(thoughtSignature=signature)]
    captured = []
    _send(monkeypatch, _response(parts), captured)
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    assert len(first.provider_state.payload_json.encode("utf-8")) < 65_536
    exchange = AIToolExchange(
        calls=first.calls,
        outputs=(AIToolOutput(call_id=first.calls[0].call_id, content="{}"),),
        state=first.provider_state,
    )
    _send(monkeypatch, _response([{"text": "done"}]), captured)
    adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    replayed = json.loads(captured[1][2]["request_body"])["contents"][1]["parts"]
    assert replayed == parts


def test_response_schema_media_caps_and_media_wire_mapping(monkeypatch):
    pdf = AIMedia(id="pdf-1", file_name="synthetic.pdf", media_type="application/pdf", data_base64="JVBERi0=")
    image = AIMedia(id="image-1", file_name="synthetic.png", media_type="image/png", data_base64="aGVsbG8=")
    schema = ResponseSchema(name="answer", json_schema={"type": "object", "properties": {}})
    request = _request(schema=schema, messages=(AIMessage(role="user", content="inspect", attachments=(pdf, image)),))
    captured = []
    result = _turn(monkeypatch, _response([{"text": "{}"}]), request=request, captured=captured)
    assert result.final.finish_reason == FinishReason.SUCCESS
    kwargs = captured[0][2]
    assert kwargs["max_request_bytes"] == adapter.MAX_MEDIA_PROVIDER_REQUEST_BYTES
    payload = json.loads(kwargs["request_body"])
    assert payload["generationConfig"]["responseMimeType"] == "application/json"
    assert payload["generationConfig"]["responseJsonSchema"] == schema.json_schema
    parts = payload["contents"][0]["parts"]
    assert parts[0] == {"text": "inspect"}
    assert {part["inlineData"]["mimeType"] for part in parts if "inlineData" in part} == {"application/pdf", "image/png"}


def test_idless_calls_get_internal_round_ids_but_never_native_response_ids(monkeypatch):
    owner, connection, invocation = _ids()
    captured = []
    _send(monkeypatch, _response([_part(call_id=None), _part(call_id=None, args={"date": "2026-01-02"})]), captured)
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 2, SecretStr(KEY), _request(), 5)
    assert tuple(call.call_id for call in first.calls) == ("gemini-0-0", "gemini-0-1")
    first_exchange = AIToolExchange(
        calls=first.calls,
        outputs=tuple(AIToolOutput(call_id=call.call_id, content="{}") for call in first.calls),
        state=first.provider_state,
    )
    _send(monkeypatch, _response([_part(call_id=None)]), captured)
    second_request = _request(exchanges=(first_exchange,))
    second = adapter.generate_gemini_tool_turn(owner, connection, invocation, 2, SecretStr(KEY), second_request, 5)
    assert second.calls[0].call_id == "gemini-1-0"
    replay = json.loads(captured[1][2]["request_body"])["contents"]
    assert replay[-2] == {"role": "model", "parts": json.loads(first.provider_state.payload_json)["parts"]}
    assert replay[-1]["parts"] == [
        {"functionResponse": {"name": "tool_0", "response": {"output": "{}"}}},
        {"functionResponse": {"name": "tool_0", "response": {"output": "{}"}}},
    ]
    adapter.validate_gemini_tool_continuation(owner, connection, invocation, 2, SecretStr(KEY), second_request, second)


def test_secret_scanner_rejects_escaped_json_echoes_and_media_filenames_before_io(monkeypatch):
    escaped = json.dumps({"nested": KEY}, separators=(",", ":"))
    with pytest.raises(GenerationFailure) as error:
        _turn(monkeypatch, _response([_part(args={"opaque": escaped})]))
    assert error.value.code == "invalid_response" and KEY not in str(error.value)

    owner, connection, invocation = _ids()
    _send(monkeypatch, _response([_part()]))
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 3, SecretStr(KEY), _request(), 5)
    output = AIToolOutput(call_id=first.calls[0].call_id, content=json.dumps(KEY))
    exchange = AIToolExchange(calls=first.calls, outputs=(output,), state=first.provider_state)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_a, **_kw: pytest.fail("escaped output must fail before IO"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(owner, connection, invocation, 3, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_request" and KEY not in str(error.value)

    media = AIMedia(id="media-1", file_name=KEY, media_type="image/png", data_base64="aGVsbG8=")
    bad_request = _request(messages=(AIMessage(role="user", content="inspect", attachments=(media,)),))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(owner, connection, invocation, 3, SecretStr(KEY), bad_request, 5)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("parts", [
    [_part(name="unoffered")],
    [_part(), _part()],
    [_part(call_id="x"), _part(name="tool_1", call_id="x")],
    [_part(args=[1])], [_part(args={"x": float("nan")})],
    [_part(args=_nested(17))], [_part(args={"text": "x" * 4_100})],
    [_part(args={"x": 1}, call_extra={"unexpected": 1})],
    [{"executableCode": {"code": "x", "language": "PYTHON"}}],
    [{"videoMetadata": {}}],
    [_part() for _ in range(5)],
    [{"text": "x"} for _ in range(65)],
])
def test_rejects_malformed_unsupported_unoffered_duplicate_or_excessive_parts(monkeypatch, parts):
    with pytest.raises(GenerationFailure) as error:
        _turn(monkeypatch, _response(parts))
    assert error.value.code == "invalid_response"


@pytest.mark.parametrize("reason", ["FUNCTION_CALL", "OTHER", "MAX_TOKENS"])
def test_incomplete_or_unknown_function_stop_is_not_executed(monkeypatch, reason):
    with pytest.raises(GenerationFailure) as error:
        _turn(monkeypatch, _response([_part()], reason))
    assert error.value.code == "invalid_response"


@pytest.mark.parametrize("reason", ["SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION"])
def test_blocked_finish_returns_only_static_refusal(monkeypatch, reason):
    response = {"promptFeedback": {"blockReason": reason}} if reason == "SAFETY" else {"candidates": [{"finishReason": reason}]}
    result = _turn(monkeypatch, response)
    assert result.final.finish_reason == FinishReason.REFUSAL
    assert result.final.content == "The model declined to provide a response."


@pytest.mark.parametrize("block_reason", ["OTHER", "IMAGE_SAFETY"])
def test_known_prompt_block_reasons_without_candidates_are_static_refusals(monkeypatch, block_reason):
    result = _turn(monkeypatch, {"promptFeedback": {"blockReason": block_reason}})
    assert result.final.finish_reason == FinishReason.REFUSAL
    assert result.final.content == "The model declined to provide a response."


def test_unknown_candidate_finish_other_is_rejected(monkeypatch):
    with pytest.raises(GenerationFailure) as error:
        _turn(monkeypatch, _response([{"text": "maybe"}], "OTHER"))
    assert error.value.code == "invalid_response"


def test_thought_text_is_never_returned_as_answer_and_usage_unknown_stays_unknown(monkeypatch):
    result = _turn(monkeypatch, _response([
        {"text": "private reasoning", "thought": True, "thoughtSignature": "private-sig"},
        {"text": "User answer."},
    ]))
    assert result.final.content == "User answer."
    assert result.usage.input_tokens is None and result.usage.output_tokens is None


def test_max_tokens_plain_text_is_length_result(monkeypatch):
    result = _turn(monkeypatch, _response([{"text": "partial answer"}], "MAX_TOKENS"))
    assert result.final.finish_reason == FinishReason.LENGTH


def test_oversized_private_continuation_is_rejected(monkeypatch):
    parts = [{"text": "x" * 32_000}, {"text": "y" * 32_000}, {"text": "z" * 32_000}, _part()]
    with pytest.raises(GenerationFailure) as error:
        _turn(monkeypatch, _response(parts))
    assert error.value.code == "invalid_response"


@pytest.mark.parametrize("mutation", ["owner", "connection", "invocation", "configuration", "model", "request", "tool_catalog", "round"])
def test_continuation_binding_mutations_fail_before_transport(monkeypatch, mutation):
    owner, connection, invocation = _ids()
    first = _turn(monkeypatch, _response([_part()]))
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id=first.calls[0].call_id, content="{}"),), state=first.provider_state)
    request = _request(exchanges=(exchange,))
    kwargs = {}
    if mutation == "owner":
        kwargs["owner_id"] = uuid4()
    if mutation == "connection":
        kwargs["connection_id"] = uuid4()
    if mutation == "invocation":
        kwargs["invocation_id"] = uuid4()
    if mutation == "configuration":
        kwargs["configuration_version"] = 8
    if mutation == "model":
        request = _request(exchanges=(exchange,), model_id="gemini-other")
    if mutation == "request":
        request = _request(exchanges=(exchange,), messages=(AIMessage(role="user", content="changed"),))
    if mutation == "tool_catalog":
        changed = _request().model_dump(mode="python")
        changed["tools"] = (changed["tools"][0], AIToolDefinition(name="tool_1", description="changed", parameters={"type": "object"}))
        request = ToolTurnRequest.model_validate({**changed, "exchanges": (exchange,)})
    if mutation == "round":
        invalid_state = first.provider_state.model_copy(update={"payload_json": first.provider_state.payload_json.replace('"round":0', '"round":1')})
        exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id=first.calls[0].call_id, content="{}"),), state=invalid_state)
        request = _request(exchanges=(exchange,))
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_a, **_kw: pytest.fail("must reject before IO"))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(kwargs.get("owner_id", owner), kwargs.get("connection_id", connection), kwargs.get("invocation_id", invocation), kwargs.get("configuration_version", 7), SecretStr(KEY), request, 10)
    assert error.value.code == "invalid_request"


def test_continuation_rejects_reordered_parts_unmatched_outputs_and_bypassed_invalid_state(monkeypatch):
    owner, connection, invocation = _ids()
    # Create valid state for two calls, then tamper only with the opaque state or output correlation.
    _send(monkeypatch, _response([_part(call_id="a"), _part(name="tool_1", call_id="b")]))
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    parts = json.loads(first.provider_state.payload_json)["parts"]
    altered_parts = [parts[1], parts[0]]
    envelope = json.loads(first.provider_state.payload_json)
    envelope["parts"] = altered_parts
    bad_state = first.provider_state.model_copy(update={"payload_json": json.dumps(envelope)})
    calls = first.calls
    outputs = tuple(AIToolOutput(call_id=c.call_id, content="{}") for c in calls)
    bad_exchange = AIToolExchange.model_construct(calls=calls, outputs=outputs, state=bad_state)
    request = _request(exchanges=(bad_exchange,))
    with pytest.raises(GenerationFailure):
        adapter.validate_gemini_tool_continuation(owner, connection, invocation, 1, SecretStr(KEY), request, first)

    misordered = AIToolExchange.model_construct(calls=calls, outputs=tuple(reversed(outputs)), state=first.provider_state)
    with pytest.raises(GenerationFailure):
        invalid_request = ToolTurnRequest.model_construct(request=_request().request, tools=_request().tools, exchanges=(misordered,))
        adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), invalid_request, 5)


@pytest.mark.parametrize("location", ["args", "model_parts", "output", "state"])
def test_secret_echoes_are_rejected_from_arguments_state_and_outputs(monkeypatch, location):
    if location == "args":
        with pytest.raises(GenerationFailure):
            _turn(monkeypatch, _response([_part(args={"nested": KEY})]))
        return
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response([_part()]))
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    state = first.provider_state
    if location == "model_parts":
        env = json.loads(state.payload_json)
        env["parts"][0]["thoughtSignature"] = KEY
        state = state.model_copy(update={"payload_json": json.dumps(env)})
    if location == "state":
        env = json.loads(state.payload_json)
        env["opaque"] = KEY
        state = state.model_copy(update={"payload_json": json.dumps(env)})
    content = KEY if location == "output" else "{}"
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id=first.calls[0].call_id, content=content),), state=state)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_a, **_kw: pytest.fail("secret must fail before IO"))
    with pytest.raises(GenerationFailure):
        adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)


def test_model_timeout_and_configuration_bounds_reject_before_io(monkeypatch):
    for model, timeout, configuration in [("bad/model", 3, 1), ("gemini-test", True, 1), ("gemini-test", 3, 0)]:
        with pytest.raises(GenerationFailure) as error:
            adapter.generate_gemini_tool_turn(*_ids(), configuration, SecretStr(KEY), _request(model_id=model), timeout)
        assert error.value.code == "invalid_request"


def test_reused_native_tool_call_id_from_prior_round_is_rejected(monkeypatch):
    owner, connection, invocation = _ids()
    _send(monkeypatch, _response([_part(call_id="reused-id")]))
    first = adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(), 5)
    exchange = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="reused-id", content="{}"),), state=first.provider_state)
    monkeypatch.setattr(adapter, "fetch_provider_json", lambda *_a, **_kw: _response([_part(call_id="reused-id")]))
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(owner, connection, invocation, 1, SecretStr(KEY), _request(exchanges=(exchange,)), 5)
    assert error.value.code == "invalid_response"


@pytest.mark.parametrize("code,status,fallback_safe", [("rate_limited", 429, True), ("invalid_response", 502, False)])
def test_safe_transport_errors_are_preserved_without_raw_details(monkeypatch, code, status, fallback_safe):
    def fail(*_args, **_kwargs):
        raise OutboundError(code, fallback_safe=fallback_safe, status=status)
    monkeypatch.setattr(adapter, "fetch_provider_json", fail)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert (error.value.code, error.value.status, error.value.fallback_safe) == (code, status, fallback_safe)
    assert KEY not in str(error.value)


def test_unclassified_common_decoder_value_error_is_safely_mapped_without_retry(monkeypatch):
    calls = []
    def fail(*_args, **_kwargs):
        calls.append(True)
        raise ValueError(KEY)
    monkeypatch.setattr(adapter, "fetch_provider_json", fail)
    with pytest.raises(GenerationFailure) as error:
        adapter.generate_gemini_tool_turn(*_ids(), 1, SecretStr(KEY), _request(), 5)
    assert error.value.code == "invalid_response" and error.value.__suppress_context__
    assert calls == [True] and KEY not in str(error.value)
