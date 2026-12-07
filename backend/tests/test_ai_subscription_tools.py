from __future__ import annotations

import json
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr

import app.ai.subscription_tools as adapter
from app.ai.contracts import (
    AIMedia,
    AIMessage,
    AIProviderState,
    AIToolCall,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    GenerationRequest,
    ProviderKind,
    ResponseSchema,
    ToolTurnRequest,
)
from app.ai.outbound import OutboundError
from app.ai.subscription_credentials import _PrivateSubscriptionGrant
from app.ai.subscription_device_contracts import SubscriptionGrant
from app.ai.subscription_generation import SubscriptionGenerationFailure

CLIENT = "app_EMoamEEZ73f0CkXaXp7hrann"


def _grant() -> _PrivateSubscriptionGrant:
    raw = {
        "access_token": SecretStr("synthetic-access"), "refresh_token": SecretStr("synthetic-refresh"),
        "id_token": SecretStr("synthetic-id"), "token_type": "Bearer", "expires_in": 3600,
        "scope": "openid profile", "client_id": CLIENT, "subject": "synthetic-subject",
        "workspace_id": "synthetic-workspace", "received_at": datetime.now(UTC),
        "expires_at": datetime.now(UTC) + timedelta(hours=1), "transport": "codex_compat",
    }
    return _PrivateSubscriptionGrant(SubscriptionGrant(**raw), uuid4(), uuid4(), 3)


def _request(
    exchanges: tuple[AIToolExchange, ...] = (),
    response_schema: ResponseSchema | None = None,
) -> ToolTurnRequest:
    request = GenerationRequest(
        system_instruction="Use the supplied tool when needed.",
        messages=(AIMessage(role="user", content="synthetic question"),), model_id="model-x",
        response_schema=response_schema,
    )
    tools = (AIToolDefinition(
        name="get_nutrition_days", description="Read canonical days.",
        parameters={"type": "object", "properties": {}},
    ),)
    return ToolTurnRequest(request=request, tools=tools, exchanges=exchanges)


def _stream(output: list[dict[str, object]], *, usage: dict[str, int] | None = None) -> list[bytes]:
    response: dict[str, object] = {"id": "resp-test", "status": "completed", "output": output}
    if usage is not None:
        response["usage"] = usage
    event = {"type": "response.completed", "sequence_number": 0, "response": response}
    return [b"event: response.completed\ndata: " + json.dumps(event).encode() + b"\n\n"]


def _install_stream(monkeypatch: pytest.MonkeyPatch, responses: list[list[bytes]], captured: list[dict[str, object]]) -> None:
    @contextmanager
    def fake_fetch(_token: str, _workspace: str, body: bytes, *, timeout_seconds: int) -> Iterator[list[bytes]]:
        captured.append(json.loads(body))
        assert timeout_seconds == 15
        yield responses.pop(0)

    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", fake_fetch)


def test_tool_call_turn_replays_ordered_reasoning_and_correlated_result_then_final(monkeypatch: pytest.MonkeyPatch) -> None:
    call = {
        "id": "fc-item", "type": "function_call", "status": "completed", "call_id": "call-1",
        "name": "get_nutrition_days", "arguments": '{"start":"2026-01-01"}',
    }
    reasoning = {"id": "reason-1", "type": "reasoning", "summary": [], "encrypted_content": "opaque-synthetic"}
    output = [reasoning, call]
    responses = [
        _stream(output, usage={"input_tokens": 9, "output_tokens": 2}),
        _stream([{
            "id": "message-2", "type": "message", "role": "assistant", "status": "completed",
            "phase": "final_answer", "content": [{"type": "output_text", "text": "synthetic answer"}],
        }], usage={"input_tokens": 12, "output_tokens": 4}),
    ]
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, responses, sent)

    grant = _grant()
    first = adapter.generate_subscription_turn(grant, _request(), 15)
    assert first.final is None
    assert first.calls[0].call_id == "call-1"
    assert first.usage is not None and first.usage.input_tokens == 9
    assert "opaque-synthetic" not in repr(first)
    assert sent[0]["tools"][0]["strict"] is False
    assert sent[0]["include"] == ["reasoning.encrypted_content"]
    assert "max_output_tokens" not in sent[0]

    exchange = AIToolExchange(
        calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content='{"days":[]}'),),
        state=first.provider_state,
    )
    second = adapter.generate_subscription_turn(grant, _request((exchange,)), 15)
    assert second.final is not None and second.final.content == "synthetic answer"
    assert sent[1]["input"][-3:] == [reasoning, call, {
        "type": "function_call_output", "call_id": "call-1", "output": '{"days":[]}'}]


@pytest.mark.parametrize("content", [None, []])
@pytest.mark.parametrize("status", [None, "completed"])
def test_empty_reasoning_content_is_normalized_before_private_state_and_replay(monkeypatch, content, status) -> None:
    reasoning = {
        "id": "reason-1", "type": "reasoning", "status": status,
        "summary": [], "encrypted_content": "opaque-synthetic", "content": content,
    }
    call = _call_item()
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, [
        _stream([reasoning, call]),
        _stream([_final_item()]),
    ], sent)

    grant = _grant()
    first = adapter.generate_subscription_turn(grant, _request(), 15)
    private_items = json.loads(first.provider_state.payload_json)["items"]
    normalized_reasoning = {
        key: value for key, value in reasoning.items()
        if key != "content" and (key != "status" or value is not None)
    }
    assert private_items == [normalized_reasoning, call]
    assert "opaque-synthetic" not in repr(first)
    assert "content" not in private_items[0]

    exchange = AIToolExchange(
        calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content='{"days":[]}'),),
        state=first.provider_state,
    )
    final = adapter.generate_subscription_turn(grant, _request((exchange,)), 15)
    assert final.final is not None and final.final.content == "synthetic final"
    assert sent[1]["input"][-3:] == [normalized_reasoning, call, {
        "type": "function_call_output", "call_id": "call-1", "output": '{"days":[]}'}]
    assert "content" not in sent[1]["input"][-3]

def test_turn_rejects_malformed_or_undeclared_calls_before_returning_them(monkeypatch: pytest.MonkeyPatch) -> None:
    malformed = {
        "id": "fc-bad", "type": "function_call", "status": "completed", "call_id": "call-bad",
        "name": "get_nutrition_days", "arguments": '{"x":1,"x":2}',
    }
    _install_stream(monkeypatch, [_stream([malformed])], [])
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert error.value.code == "invalid_response"


def test_turn_revalidates_forged_request_and_never_sends_on_invalid_continuation(monkeypatch: pytest.MonkeyPatch) -> None:
    grant = _grant()
    state = AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="model-x", payload_json="{}")
    call = AIToolCall(call_id="call-1", name="get_nutrition_days", arguments_json="{}")
    exchange = AIToolExchange(calls=(call,), outputs=(AIToolOutput(call_id="call-1", content="ok"),), state=state)
    request = _request((exchange,)).model_copy(update={"request": GenerationRequest.model_construct(
        system_instruction="injected", messages=(), model_id="model-x", max_output_tokens=1,
    )})
    sent: list[dict[str, object]] = []
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: pytest.fail("must reject before I/O"))
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, request, 15)
    assert error.value.code == "invalid_request"
    assert sent == []


def test_continuation_is_bound_to_owner_connection_version_and_model_before_io(monkeypatch: pytest.MonkeyPatch) -> None:
    grant = _grant()
    call = AIToolCall(call_id="call-1", name="get_nutrition_days", arguments_json="{}")
    item = {
        "id": "fc-item", "type": "function_call", "status": "completed",
        "call_id": "call-1", "name": "get_nutrition_days", "arguments": "{}",
    }
    envelope = {
        "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
        "credential_version": grant.credential_version, "model": "model-x", "items": [item],
    }
    state = AIProviderState(
        provider=ProviderKind.CHATGPT_PLAN, model_id="model-x",
        payload_json=json.dumps(envelope, separators=(",", ":")),
    )
    exchange = AIToolExchange(calls=(call,), outputs=(AIToolOutput(call_id="call-1", content="ok"),), state=state)
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_args, **_kwargs: pytest.fail("must reject before I/O"))
    for changed in (
        replace(grant, user_id=uuid4()), replace(grant, connection_id=uuid4()),
        replace(grant, credential_version=grant.credential_version + 1),
    ):
        with pytest.raises(SubscriptionGenerationFailure) as error:
            adapter.generate_subscription_turn(changed, _request((exchange,)), 15)
        assert error.value.code == "invalid_request"
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, _request((exchange,)).model_copy(update={
            "request": GenerationRequest(
                system_instruction="Use tool.", messages=(AIMessage(role="user", content="x"),), model_id="model-y",
            ),
        }), 15)
    assert error.value.code == "invalid_request"


def _call_item(identifier: str = "1", **changes: object) -> dict[str, object]:
    return {
        "id": f"fc-{identifier}", "type": "function_call", "status": "completed",
        "call_id": f"call-{identifier}", "name": "get_nutrition_days", "arguments": "{}",
        **changes,
    }


def _final_item() -> dict[str, object]:
    return {
        "id": "final-message", "type": "message", "role": "assistant", "status": "completed",
        "phase": "final_answer", "content": [{"type": "output_text", "text": "synthetic final"}],
    }


def _exchange(grant: _PrivateSubscriptionGrant, identifier: str = "1", **changes: object) -> AIToolExchange:
    item = _call_item(identifier)
    payload = {
        "version": 1, "owner": str(grant.user_id), "connection": str(grant.connection_id),
        "credential_version": grant.credential_version, "model": "model-x", "items": [item],
        **changes,
    }
    return AIToolExchange(
        calls=(AIToolCall(call_id=f"call-{identifier}", name="get_nutrition_days", arguments_json="{}"),),
        outputs=(AIToolOutput(call_id=f"call-{identifier}", content='{"days":[]}'),),
        state=AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="model-x", payload_json=json.dumps(payload)),
    )


@pytest.mark.parametrize("output", [
    [_call_item(name="run_sql")],
    [_call_item(), _call_item("2", call_id="call-1")],
    [_call_item(), _call_item("2", id="fc-1")],
    [_call_item(str(index)) for index in range(5)],
    [_call_item(arguments="[]")],
    [_call_item(arguments="{")],
    [_call_item(arguments='{"x":NaN}')],
    [_call_item(arguments='{"x":1e9999}')],
    [_call_item(arguments='{"x":' + "[" * 17 + "0" + "]" * 17 + "}")],
    [_call_item(arguments=json.dumps({"x": "é" * 2048}, ensure_ascii=False))],
    [_call_item(status="in_progress")],
    [_call_item(destination="https://untrusted.invalid")],
    [_call_item(), _final_item()],
    [{"id": "unexpected", "type": "web_search_call"}],
    [{"id": "reason-1", "type": "reasoning", "summary": []}, _call_item()],
    [{"id": "reason-1", "type": "reasoning", "summary": [], "encrypted_content": ""}, _call_item()],
    [{"id": "reason-1", "type": "reasoning", "summary": [], "encrypted_content": "x" * 32769}, _call_item()],
    *[
        [{"id": "reason-1", "type": "reasoning", "summary": [], "encrypted_content": "opaque", "content": content}, _call_item()]
        for content in (False, 0, "", {}, [{"type": "reasoning_text", "text": "synthetic plaintext reasoning"}])
    ],
    [{"id": "reason-1", "type": "reasoning", "summary": [], "encrypted_content": "opaque", "unexpected": True}, _call_item()],
    [_call_item(arguments='{"private":"synthetic-access"}')],
    [{**_final_item(), "content": [{"type": "refusal", "refusal": "synthetic refusal"}]}],
])
def test_invalid_provider_rounds_return_no_partial_calls_or_private_values(monkeypatch, output) -> None:
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, [_stream(output)], sent)
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert error.value.code == "invalid_response"
    assert len(sent) == 1
    assert "synthetic-access" not in str(error.value)


@pytest.mark.parametrize("location", ["instructions", "description", "schema", "message", "output"])
def test_entire_outbound_payload_is_checked_for_private_grant_values(monkeypatch, location) -> None:
    grant = _grant()
    request = _request()
    marker = "synthetic-access"
    if location == "instructions":
        request = request.model_copy(update={"request": request.request.model_copy(update={"system_instruction": marker})})
    elif location == "description":
        request = request.model_copy(update={"tools": (request.tools[0].model_copy(update={"description": marker}),)})
    elif location == "schema":
        request = request.model_copy(update={"tools": (request.tools[0].model_copy(update={"parameters": {"title": marker}}),)})
    elif location == "message":
        request = request.model_copy(update={"request": request.request.model_copy(update={"messages": (AIMessage(role="user", content=marker),)})})
    else:
        exchange = _exchange(grant)
        exchange = exchange.model_copy(update={"outputs": (AIToolOutput(call_id="call-1", content=marker),)})
        request = _request((exchange,))
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must reject before I/O"))
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, request, 15)
    assert error.value.code == "invalid_request"
    assert marker not in str(error.value)


def test_ordered_multiple_rounds_normalize_commentary_metadata_and_nullable_reasoning(monkeypatch) -> None:
    reasoning = {"id": "reasoning-1", "type": "reasoning", "status": None, "summary": [], "encrypted_content": "opaque"}
    commentary = {
        "id": "commentary-1", "type": "message", "role": "assistant", "status": "completed", "phase": "commentary",
        "content": [{"type": "output_text", "text": "Checking the supplied data", "annotations": [], "logprobs": []}],
    }
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, [
        _stream([reasoning, commentary, _call_item()]),
        _stream([_call_item("2")]),
        _stream([_final_item()], usage={"input_tokens": 0}),
    ], sent)
    grant = _grant()
    descriptor = ResponseSchema(name="expert_answer", json_schema={
        "type": "object", "properties": {"text": {"type": "string"}},
        "required": ["text"], "additionalProperties": False,
    })
    first = adapter.generate_subscription_turn(grant, _request(response_schema=descriptor), 15)
    one = AIToolExchange(calls=first.calls, outputs=(AIToolOutput(call_id="call-1", content="one"),), state=first.provider_state)
    second = adapter.generate_subscription_turn(grant, _request((one,), descriptor), 15)
    two = AIToolExchange(calls=second.calls, outputs=(AIToolOutput(call_id="call-2", content="two"),), state=second.provider_state)
    final = adapter.generate_subscription_turn(grant, _request((one, two), descriptor), 15)
    assert final.final is not None and final.final.content == "synthetic final"
    assert final.usage.input_tokens == 0 and final.usage.output_tokens is None
    assert sent[2]["input"][1:] == [
        {key: value for key, value in reasoning.items() if key != "status"},
        {**commentary, "content": [{"type": "output_text", "text": "Checking the supplied data"}]},
        _call_item(), {"type": "function_call_output", "call_id": "call-1", "output": "one"},
        _call_item("2"), {"type": "function_call_output", "call_id": "call-2", "output": "two"},
    ]
    assert sent[0]["store"] is False and sent[0]["stream"] is True
    assert sent[0]["parallel_tool_calls"] is False
    expected_format = {
        "type": "json_schema", "name": "expert_answer", "strict": True,
        "schema": descriptor.json_schema,
    }
    assert sent[0]["text"] == sent[1]["text"] == sent[2]["text"] == {"format": expected_format}
    assert "previous_response_id" not in sent[2]


def test_native_schema_private_values_and_forged_schema_fail_before_io(monkeypatch) -> None:
    grant = _grant()
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must reject before I/O"))
    private_schema = ResponseSchema(name="expert_answer", json_schema={
        "type": "object", "description": "synthetic-access",
    })
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, _request(response_schema=private_schema), 15)
    assert error.value.code == "invalid_request"
    forged = ResponseSchema.model_construct(name="expert_answer", json_schema={"x": "x" * 16_385})
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, _request(response_schema=forged), 15)
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize("reasoning", [
    {"id": "r", "type": "reasoning", "summary": []},
    {"id": "r", "type": "reasoning", "summary": [], "status": None},
])
def test_final_answers_need_no_resumable_reasoning(monkeypatch, reasoning) -> None:
    _install_stream(monkeypatch, [_stream([reasoning, _final_item()])], [])
    final = adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert final.final is not None and final.provider_state is None and final.calls == ()


@pytest.mark.parametrize("change", [
    {"version": True}, {"owner": "other"}, {"connection": "other"},
    {"credential_version": 4}, {"model": "different"}, {"items": []},
    {"items": [_call_item(call_id="call-other")]}, {"extra": "unsupported"},
])
def test_invalid_continuation_envelopes_fail_before_io(monkeypatch, change) -> None:
    grant = _grant()
    exchange = _exchange(grant, **change)
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must reject before I/O"))
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, _request((exchange,)), 15)
    assert error.value.code == "invalid_request"


def test_wrong_provider_and_reused_native_item_ids_fail_before_io(monkeypatch) -> None:
    grant = _grant()
    first = _exchange(grant)
    wrong_provider = first.model_copy(update={"state": first.state.model_copy(update={"provider": ProviderKind.ANTHROPIC})})
    reused_item = _exchange(grant, "2", items=[_call_item("2", id="fc-1")])
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must reject before I/O"))
    for exchanges in ((wrong_provider,), (first, reused_item)):
        with pytest.raises(SubscriptionGenerationFailure) as error:
            adapter.generate_subscription_turn(grant, _request(exchanges), 15)
        assert error.value.code == "invalid_request"


@pytest.mark.parametrize("item", [_call_item("1"), _call_item("2", id="fc-1")])
def test_provider_cannot_reuse_previous_call_or_item_identity(monkeypatch, item) -> None:
    grant = _grant()
    _install_stream(monkeypatch, [_stream([item])], [])
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(grant, _request((_exchange(grant),)), 15)
    assert error.value.code == "invalid_response"


def _events(*events: dict[str, object]) -> list[bytes]:
    return [b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)]


@pytest.mark.parametrize("terminal", [[], [_call_item()], [_call_item(arguments='{"changed":true}')]])
def test_completed_item_fallback_and_terminal_output_must_agree(monkeypatch, terminal) -> None:
    stream = _events(
        {"type": "response.output_item.done", "sequence_number": 0, "output_index": 0, "item": _call_item()},
        {"type": "response.completed", "sequence_number": 1,
         "response": {"id": "response-1", "status": "completed", "output": terminal}},
    )
    _install_stream(monkeypatch, [stream], [])
    if terminal == [] or terminal == [_call_item()]:
        assert adapter.generate_subscription_turn(_grant(), _request(), 15).calls[0].call_id == "call-1"
    else:
        with pytest.raises(SubscriptionGenerationFailure) as error:
            adapter.generate_subscription_turn(_grant(), _request(), 15)
        assert error.value.code == "invalid_response"


@pytest.mark.parametrize("index,item_id", [(0, "wrong"), (1, "fc-1")])
def test_observed_stream_item_identity_matches_terminal(monkeypatch, index, item_id) -> None:
    stream = _events(
        {"type": "response.function_call_arguments.delta", "sequence_number": 0,
         "output_index": index, "item_id": item_id, "delta": "{}"},
        {"type": "response.completed", "sequence_number": 1,
         "response": {"id": "response-1", "status": "completed", "output": [_call_item()]}},
    )
    _install_stream(monkeypatch, [stream], [])
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert error.value.code == "invalid_response"


def test_completed_reasoning_with_null_status_supports_stateless_fallback(monkeypatch) -> None:
    reasoning = {"id": "r", "type": "reasoning", "status": None, "summary": [], "encrypted_content": "opaque"}
    stream = _events(
        {"type": "response.output_item.done", "sequence_number": 0, "output_index": 0, "item": reasoning},
        {"type": "response.output_item.done", "sequence_number": 1, "output_index": 1, "item": _call_item()},
        {"type": "response.completed", "sequence_number": 2,
         "response": {"id": "response-1", "status": "completed", "output": []}},
    )
    _install_stream(monkeypatch, [stream], [])
    result = adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert result.calls[0].call_id == "call-1"
    assert json.loads(result.provider_state.payload_json)["items"][0] == {
        key: value for key, value in reasoning.items() if key != "status"
    }


@pytest.mark.parametrize("stream", [
    [], [b"data: {\"type\":\"response.completed\"}"],
    _events({"type": "response.failed", "sequence_number": 0, "response": {"id": "r", "status": "failed"}}),
    _events({"type": "response.incomplete", "sequence_number": 0, "response": {"id": "r", "status": "incomplete"}}),
    _events({"type": "response.output_item.done", "sequence_number": 0, "output_index": 0, "item": _call_item()}),
])
def test_failed_or_partial_streams_never_return_calls_or_retry(monkeypatch, stream) -> None:
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, [stream], sent)
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert error.value.code == "invalid_response" and len(sent) == 1


def test_transport_errors_are_static_and_never_retried(monkeypatch) -> None:
    attempts = []
    def fail(*_args, **_kwargs):
        attempts.append(True)
        raise OutboundError("rate_limited", fallback_safe=True, status=429)
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", fail)
    with pytest.raises(SubscriptionGenerationFailure) as error:
        adapter.generate_subscription_turn(_grant(), _request(), 15)
    assert len(attempts) == 1
    assert error.value.code == "rate_limited" and error.value.status == 429


def test_forged_nested_values_fail_silently_before_io(monkeypatch) -> None:
    grant = _grant()
    exchange = _exchange(grant)
    forged = exchange.model_copy(update={"outputs": (AIToolOutput.model_construct(call_id="call-1", content=123, is_error="yes"),)})
    request = _request((exchange,)).model_copy(update={"exchanges": (forged,)})
    monkeypatch.setattr(adapter, "fetch_chatgpt_subscription_events", lambda *_a, **_kw: pytest.fail("must reject before I/O"))
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        with pytest.raises(SubscriptionGenerationFailure) as error:
            adapter.generate_subscription_turn(grant, request, 15)
    assert error.value.code == "invalid_request" and captured == []


def test_tool_turn_preserves_existing_inline_media_shape(monkeypatch) -> None:
    request = _request()
    media = AIMedia(id="synthetic-image", file_name="synthetic.png", media_type="image/png", data_base64="c3ludGhldGlj")
    request = request.model_copy(update={"request": request.request.model_copy(update={
        "messages": (AIMessage(role="user", content="synthetic question", attachments=(media,)),),
    })})
    sent: list[dict[str, object]] = []
    _install_stream(monkeypatch, [_stream([_final_item()])], sent)
    assert adapter.generate_subscription_turn(_grant(), request, 15).final is not None
    assert sent[0]["input"][0]["content"][-1] == {
        "type": "input_image", "image_url": "data:image/png;base64,c3ludGhldGlj",
    }
