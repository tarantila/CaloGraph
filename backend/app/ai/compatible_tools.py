"""Private one-turn Chat Completions transport for configured compatible endpoints."""

from __future__ import annotations

from uuid import UUID

from pydantic import SecretStr

from app.ai.contracts import ProviderKind, ToolTurnRequest, ToolTurnResult
from app.ai.generation import GenerationFailure
from app.ai.openai_tools import _generate_tool_turn, validate_compatible_tool_continuation
from app.ai.stream_preview import PreviewChannel


def generate_compatible_tool_turn(
    owner_id: UUID,
    connection_id: UUID,
    invocation_id: UUID,
    configuration_version: int,
    provider: ProviderKind,
    base_url: str,
    api_key: SecretStr | None,
    request: ToolTurnRequest,
    timeout_seconds: int,
    *, preview: PreviewChannel | None = None,
) -> ToolTurnResult:
    """Send one local/gateway tool turn through the bounded outbound transport."""
    if type(provider) is not ProviderKind or provider not in {ProviderKind.LOCAL, ProviderKind.GATEWAY}:
        raise GenerationFailure("invalid_request")
    return _generate_tool_turn(
        owner_id,
        connection_id,
        invocation_id,
        configuration_version,
        api_key,
        request,
        timeout_seconds,
        provider=provider,
        base_url=base_url,
        native=False,
        token_limit_field="max_tokens",
        preview=preview,
    )


__all__ = ["generate_compatible_tool_turn", "validate_compatible_tool_continuation"]
