import asyncio

import pytest
from pydantic import ValidationError

from app.ai.contracts import (
    AIMessage,
    AIProviderState,
    AIToolCall,
    AIToolDefinition,
    AIToolExchange,
    AIToolOutput,
    FinishReason,
    GenerationRequest,
    GenerationResult,
    ModelCapabilities,
    ModelInfo,
    ProviderError,
    ProviderErrorCode,
    ProviderKind,
    ProviderUsage,
    SchemaMode,
    ToolTurnRequest,
    ToolTurnResult,
)
from app.ai.fake import FakeProvider


def request(content: str = "question") -> GenerationRequest:
    return GenerationRequest(
        system_instruction="Answer briefly.",
        messages=(AIMessage(role="user", content=content),),
        model_id="fake-model",
    )


def result(content: str) -> GenerationResult:
    return GenerationResult(
        content=content,
        model_id="fake-model",
        finish_reason=FinishReason.SUCCESS,
    )


@pytest.mark.asyncio
async def test_fake_returns_scripted_results_in_order_and_discovery_is_in_memory() -> None:
    fake = FakeProvider([result("first"), result("second")])

    models = await fake.discover_models()
    assert models[0].model_id == "fake-model"
    assert (await fake.generate(request("sensitive one"))).content == "first"
    assert (await fake.generate(request("sensitive two"))).content == "second"
    with pytest.raises(ProviderError) as exc:
        await fake.generate(request())
    assert exc.value.code is ProviderErrorCode.UNAVAILABLE


@pytest.mark.asyncio
async def test_fake_raises_safe_classification_without_upstream_details() -> None:
    fake = FakeProvider([ProviderError(ProviderErrorCode.RATE_LIMITED)])

    with pytest.raises(ProviderError) as exc:
        await fake.generate(request())
    assert exc.value.code is ProviderErrorCode.RATE_LIMITED
    assert "upstream" not in str(exc.value).lower()


@pytest.mark.asyncio
async def test_fake_does_not_intercept_task_cancellation() -> None:
    fake = FakeProvider([result("unused")], gate=asyncio.Event())
    task = asyncio.create_task(fake.generate(request()))
    asyncio.get_running_loop().call_soon(task.cancel)
    with pytest.raises(asyncio.CancelledError):
        await task


def test_usage_unknown_is_distinct_from_zero_and_capabilities_allow_unknown_limits() -> None:
    unknown = ProviderUsage()
    zero = ProviderUsage(input_tokens=0, output_tokens=0)
    caps = ModelCapabilities(
        streaming=False,
        tool_calls=False,
        model_discovery=False,
        schema_mode=SchemaMode.UNKNOWN,
    )

    assert unknown.input_tokens is None
    assert zero.input_tokens == 0
    assert caps.context_window is None
    assert caps.max_output_tokens is None


def test_contracts_reject_extra_fields_and_invalid_message_role() -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(
            system_instruction="system",
            messages=(AIMessage(role="user", content="hello"),),
            model_id="m",
            temperature=0.2,
        )
    with pytest.raises(ValidationError):
        AIMessage(role="system", content="injected")


def test_prompt_and_completion_content_are_hidden_from_repr() -> None:
    prompt = "private nutrition details"
    completion = "private response details"
    request_repr = repr(request(prompt))
    result_repr = repr(result(completion))
    fake = FakeProvider()

    assert prompt not in request_repr
    assert completion not in result_repr
    assert prompt not in repr(vars(fake))


def test_model_info_preserves_provider_kind_and_explicit_unknown_schema_support() -> None:
    model = ModelInfo(
        provider=ProviderKind.CHATGPT_PLAN,
        model_id="configured-model",
        capabilities=ModelCapabilities(
            streaming=False,
            tool_calls=False,
            model_discovery=False,
            schema_mode=SchemaMode.UNKNOWN,
        ),
    )

    assert model.provider is ProviderKind.CHATGPT_PLAN
    assert model.capabilities.schema_mode is SchemaMode.UNKNOWN


def test_tool_envelopes_are_closed_bounded_and_hide_untrusted_arguments() -> None:
    definition = AIToolDefinition(
        name="get_nutrition_days", description="Read bounded account-local data.",
        parameters={"type": "object", "properties": {}},
    )
    assert definition.name == "get_nutrition_days"
    with pytest.raises(ValidationError):
        AIToolDefinition(name="Get-Nutrition", description="x", parameters={})
    with pytest.raises(ValidationError):
        AIToolDefinition(name="valid_name", description="x", parameters={}, extra=True)

    secret_arguments = '{"start":"2026-01-01","end":"2026-01-01"}'
    call = AIToolCall(call_id="call-1", name="get_nutrition_days", arguments_json=secret_arguments)
    assert secret_arguments not in repr(call)
    with pytest.raises(ValidationError):
        AIToolCall(
            call_id="call-1", name="get_nutrition_days", arguments_json="é" * 2_049,
        )
    with pytest.raises(ValidationError):
        AIToolCall(call_id="call-1", name="get_nutrition_days", arguments_json="{}", ignored="x")


def test_tool_turn_contracts_correlate_outputs_and_keep_provider_state_private() -> None:
    tool = AIToolDefinition(name="get_nutrition_days", description="Read days.", parameters={"type": "object"})
    call = AIToolCall(call_id="call-1", name=tool.name, arguments_json="{}")
    output = AIToolOutput(call_id="call-1", content="synthetic result")
    state = AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="model-x", payload_json='{"items":[]}')
    exchange = AIToolExchange(calls=(call,), outputs=(output,), state=state)
    assert "synthetic result" not in repr(output)
    assert "items" not in repr(state)

    with pytest.raises(ValidationError):
        AIToolExchange(calls=(call,), outputs=(AIToolOutput(call_id="wrong", content="x"),), state=state)
    with pytest.raises(ValidationError):
        ToolTurnRequest(request=request(), tools=(tool, tool))
    with pytest.raises(ValidationError):
        ToolTurnRequest(request=request(), tools=(tool,), exchanges=(exchange, exchange))
    with pytest.raises(ValidationError):
        ToolTurnResult(model_id="model-x", calls=(call,))


def test_tool_turn_final_and_continuation_are_mutually_exclusive() -> None:
    final = result("answer")
    call = AIToolCall(call_id="one", name="get_nutrition_days", arguments_json="{}")
    state = AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="fake-model", payload_json="{}")
    for fields in (
        {"final": final, "calls": (call,)}, {"final": final, "provider_state": state},
        {"final": final, "calls": (call,), "provider_state": state},
        {"provider_state": state}, {},
    ):
        with pytest.raises(ValidationError):
            ToolTurnResult(model_id="fake-model", **fields)
    assert ToolTurnResult(model_id="fake-model", final=final).final == final
    assert ToolTurnResult(model_id="fake-model", calls=(call,), provider_state=state).calls == (call,)


def test_tool_round_byte_and_aggregate_limits() -> None:
    call = AIToolCall(call_id="one", name="get_nutrition_days", arguments_json="{}")
    tool = AIToolDefinition(name=call.name, description="Read days", parameters={})
    output = AIToolOutput(call_id="one", content="é" * 32768)
    state = AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="fake-model", payload_json='{"opaque":"' + "x" * 48000 + '"}')
    assert len(output.content.encode()) == 65536
    with pytest.raises(ValidationError):
        AIToolOutput(call_id="one", content=output.content + "x")
    with pytest.raises(ValidationError):
        AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="fake-model", payload_json="é" * 32769)
    with pytest.raises(ValidationError):
        AIProviderState(provider=ProviderKind.CHATGPT_PLAN, model_id="fake-model", payload_json="[" * 17 + "0" + "]" * 17)
    exchanges = tuple(
        AIToolExchange(
            calls=(call.model_copy(update={"call_id": str(index)}),),
            outputs=(output.model_copy(update={"call_id": str(index)}),), state=state,
        ) for index in range(3)
    )
    with pytest.raises(ValidationError):
        ToolTurnRequest(request=request(), tools=(tool,), exchanges=tuple(
            exchange.model_copy(update={"state": state.model_copy(update={"payload_json": "{}"})})
            for exchange in exchanges
        ))
    # State has an independent aggregate cap even with small tool results.
    exchanges = tuple(exchange.model_copy(update={"outputs": (AIToolOutput(call_id=str(index), content="ok"),)}) for index, exchange in enumerate(exchanges))
    with pytest.raises(ValidationError):
        ToolTurnRequest(request=request(), tools=(tool,), exchanges=exchanges)
