"""Provider-neutral, bounded contracts for AI generation."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import Annotated, Literal, Protocol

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


class GenerationRequest(_Contract):
    system_instruction: str = Field(min_length=1, max_length=8_000, repr=False)
    messages: tuple[AIMessage, ...] = Field(min_length=1, max_length=32)
    model_id: str = Field(min_length=1, max_length=200)
    max_output_tokens: int = Field(default=1_024, ge=1, le=16_384)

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
