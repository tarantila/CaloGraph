"""Provider-neutral, bounded contracts for AI generation."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Annotated, Literal, Protocol, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None


class ProviderKind(StrEnum):
    OPENAI_API = "openai_api"
    CHATGPT_PLAN = "chatgpt_plan"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    LOCAL = "local"
    GATEWAY = "gateway"


class SchemaMode(StrEnum):
    UNKNOWN = "unknown"
    NONE = "none"
    JSON_SCHEMA = "json_schema"
    JSON_OBJECT = "json_object"


class FinishReason(StrEnum):
    SUCCESS = "success"
    LENGTH = "length"
    REFUSAL = "refusal"


class ProviderErrorCode(StrEnum):
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    INVALID_REQUEST = "invalid_request"
    MODEL_UNAVAILABLE = "model_unavailable"
    UPSTREAM_FAILURE = "upstream_failure"


_PUBLIC_ERROR_MESSAGES = {
    ProviderErrorCode.UNAVAILABLE: "The AI provider is unavailable.",
    ProviderErrorCode.RATE_LIMITED: "The AI provider is temporarily rate limited.",
    ProviderErrorCode.INVALID_REQUEST: "The AI request could not be processed.",
    ProviderErrorCode.MODEL_UNAVAILABLE: "The requested AI model is unavailable.",
    ProviderErrorCode.UPSTREAM_FAILURE: "The AI provider could not complete the request.",
}


class ProviderError(Exception):
    """Safe public error classification; never stores an upstream error body."""

    def __init__(self, code: ProviderErrorCode) -> None:
        self.code = code
        self.public_message = _PUBLIC_ERROR_MESSAGES[code]
        super().__init__(self.public_message)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ModelCapabilities(_Contract):
    """Explicit supported flags and nullable limits where provider data is unknown."""

    streaming: bool
    tool_calls: bool
    model_discovery: bool
    schema_mode: SchemaMode
    context_window: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)


class ModelInfo(_Contract):
    provider: ProviderKind
    model_id: str = Field(min_length=1, max_length=200)
    capabilities: ModelCapabilities


class AIMedia(_Contract):
    id: str = Field(min_length=1, max_length=36)
    file_name: str = Field(min_length=1, max_length=120, repr=False)
    media_type: Literal["application/pdf", "image/png", "image/jpeg", "image/webp"]
    data_base64: str = Field(min_length=1, max_length=5_592_408, repr=False)


class AIMessage(_Contract):
    attachments: tuple[AIMedia, ...] = Field(default=(), max_length=20, repr=False)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8_000, repr=False)

    @model_validator(mode="after")
    def user_media(self) -> AIMessage:
        if self.attachments and self.role != "user":
            raise ValueError("only user messages may carry media")
        return self


class ResponseSchema(_Contract):
    """Private bounded schema request for adapters that explicitly support it."""

    name: Annotated[str, StringConstraints(
        min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$",
    )]
    json_schema: dict[str, JsonValue] = Field(repr=False)

    @field_validator("json_schema")
    @classmethod
    def bounded_schema(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        try:
            encoded = json.dumps(
                value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            ).encode("utf-8")
            copied = json.loads(encoded)
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ValueError("response schema must be bounded JSON metadata") from exc
        def depth(item: JsonValue) -> int:
            if isinstance(item, dict):
                return 1 + max((depth(child) for child in item.values()), default=0)
            if isinstance(item, list):
                return 1 + max((depth(child) for child in item), default=0)
            return 0
        if len(encoded) > 16_384 or depth(copied) > 16:
            raise ValueError("response schema exceeds its bounds")
        return cast(dict[str, JsonValue], copied)


class GenerationRequest(_Contract):
    system_instruction: str = Field(min_length=1, max_length=8_000, repr=False)
    messages: tuple[AIMessage, ...] = Field(min_length=1, max_length=32)
    model_id: str = Field(min_length=1, max_length=200)
    max_output_tokens: int = Field(default=1_024, ge=1, le=16_384)
    response_schema: ResponseSchema | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def bounded_media(self) -> GenerationRequest:
        items = [item for message in self.messages for item in message.attachments]
        if len(items) > 20 or sum(len(item.data_base64) for item in items) > 11_184_816:
            raise ValueError("generation media limit exceeded")
        return self


class ProviderUsage(_Contract):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)


class GenerationResult(_Contract):
    content: str = Field(min_length=1, max_length=32_000, repr=False)
    model_id: str = Field(min_length=1, max_length=200)
    usage: ProviderUsage | None = None
    finish_reason: FinishReason


class AIToolDefinition(_Contract):
    """Provider-neutral description of a bounded internal tool."""

    name: Annotated[str, StringConstraints(
        min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$",
    )]
    description: str = Field(min_length=1, max_length=512)
    parameters: dict[str, JsonValue] = Field(repr=False)

    @field_validator("parameters")
    @classmethod
    def bounded_parameters(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        try:
            encoded = json.dumps(
                value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ValueError("tool parameters must be bounded JSON metadata") from exc
        if len(encoded) > 8_192 or _json_depth(value) > 16:
            raise ValueError("tool parameters exceed the bounded schema limit")
        return value


class AIToolCall(_Contract):
    """Untrusted provider tool-call envelope; arguments are never shown in repr."""

    call_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    name: Annotated[str, StringConstraints(
        min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$",
    )]
    arguments_json: str = Field(repr=False)

    @field_validator("arguments_json")
    @classmethod
    def bounded_arguments(cls, value: str) -> str:
        try:
            encoded_size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("tool arguments must be valid UTF-8") from exc
        if encoded_size > 4_096:
            raise ValueError("tool arguments exceed the byte limit")
        if _json_depth(value) > 16:
            raise ValueError("tool arguments exceed the nesting limit")
        return value


class AIToolOutput(_Contract):
    """One bounded result correlated to a preceding model tool call."""

    call_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    content: str = Field(max_length=65_536, repr=False)
    is_error: bool = False

    @field_validator("content")
    @classmethod
    def bounded_content(cls, value: str) -> str:
        try:
            if len(value.encode("utf-8")) > 65_536:
                raise ValueError("tool output exceeds the byte limit")
        except UnicodeEncodeError as exc:
            raise ValueError("tool output must be valid UTF-8") from exc
        return value


class AIProviderState(_Contract):
    """Private opaque adapter continuation; never suitable for user display."""

    provider: ProviderKind
    model_id: str = Field(min_length=1, max_length=200)
    payload_json: str = Field(min_length=1, max_length=65_536, repr=False)

    @field_validator("payload_json")
    @classmethod
    def bounded_payload(cls, value: str) -> str:
        try:
            if len(value.encode("utf-8")) > 65_536 or _json_depth(value) > 16:
                raise ValueError("provider state exceeds its bounds")
        except UnicodeEncodeError as exc:
            raise ValueError("provider state must be valid UTF-8") from exc
        return value


class AIToolExchange(_Contract):
    """A completed tool-call round, with results in call order."""

    calls: tuple[AIToolCall, ...] = Field(min_length=1, max_length=4)
    outputs: tuple[AIToolOutput, ...] = Field(min_length=1, max_length=4)
    state: AIProviderState

    @model_validator(mode="after")
    def correlated_outputs(self) -> AIToolExchange:
        call_ids = tuple(call.call_id for call in self.calls)
        output_ids = tuple(output.call_id for output in self.outputs)
        if len(set(call_ids)) != len(call_ids) or output_ids != call_ids:
            raise ValueError("tool outputs must match the ordered call IDs")
        return self


class ToolTurnRequest(_Contract):
    """One provider send with zero or more completed prior rounds."""

    request: GenerationRequest
    tools: tuple[AIToolDefinition, ...] = Field(min_length=1, max_length=8)
    exchanges: tuple[AIToolExchange, ...] = Field(default=(), max_length=4)

    @model_validator(mode="after")
    def bounded_tool_rounds(self) -> ToolTurnRequest:
        names = tuple(tool.name for tool in self.tools)
        if len(set(names)) != len(names):
            raise ValueError("tool names must be unique")
        call_ids = [call.call_id for exchange in self.exchanges for call in exchange.calls]
        if len(set(call_ids)) != len(call_ids):
            raise ValueError("tool call IDs must be unique across rounds")
        output_bytes = sum(len(output.content.encode("utf-8")) for e in self.exchanges for output in e.outputs)
        state_bytes = sum(len(e.state.payload_json.encode("utf-8")) for e in self.exchanges)
        if output_bytes > 131_072 or state_bytes > 131_072:
            raise ValueError("tool-turn aggregate limit exceeded")
        allowed = set(names)
        for exchange in self.exchanges:
            if any(call.name not in allowed for call in exchange.calls):
                raise ValueError("tool call name was not offered")
        return self


class ToolTurnResult(_Contract):
    """Exactly one completed answer or one bounded batch of provider calls."""

    model_id: str = Field(min_length=1, max_length=200)
    usage: ProviderUsage | None = None
    final: GenerationResult | None = None
    calls: tuple[AIToolCall, ...] = Field(default=(), max_length=4)
    provider_state: AIProviderState | None = None

    @model_validator(mode="after")
    def exclusive_outcome(self) -> ToolTurnResult:
        if self.final is not None:
            if self.calls or self.provider_state is not None:
                raise ValueError("a final answer cannot include tool continuation")
        elif not self.calls or self.provider_state is None:
            raise ValueError("tool turn must contain exactly one outcome")
        if self.final is not None and self.final.model_id != self.model_id:
            raise ValueError("final model does not match the turn")
        if self.provider_state is not None and self.provider_state.model_id != self.model_id:
            raise ValueError("continuation model does not match the turn")
        if len({call.call_id for call in self.calls}) != len(self.calls):
            raise ValueError("tool call IDs must be unique")
        return self


def _json_depth(value: object) -> int:
    """Return structural nesting without recursing over untrusted input."""
    if isinstance(value, str):
        depth = maximum = 0
        in_string = escaped = False
        for character in value:
            if in_string:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    in_string = False
                continue
            if character == '"':
                in_string = True
            elif character in "[{":
                depth += 1
                maximum = max(maximum, depth)
            elif character in "]}":
                depth -= 1
        return maximum
    if isinstance(value, dict):
        return max((1 + _json_depth(item) for item in value.values()), default=1)
    if isinstance(value, list):
        return max((1 + _json_depth(item) for item in value), default=1)
    return 0


class AIProvider(Protocol):
    """Adapter contract. Implementations own transport and provider-specific policy."""

    kind: ProviderKind

    async def discover_models(self) -> tuple[ModelInfo, ...]: ...

    async def generate(self, request: GenerationRequest) -> GenerationResult: ...
