"""Bound initial Expert requests before choosing optional conversation history."""

import json

from app.ai.contracts import AIMessage, AIToolDefinition, GenerationRequest
from app.ai.outbound import MAX_MEDIA_PROVIDER_REQUEST_BYTES, MAX_PROVIDER_REQUEST_BYTES

# The neutral representation includes every content string, schema and tool
# parameter once, plus duplicate attachment filenames. This reserve covers
# provider-specific JSON wrappers, labels and flags for at most 32 messages,
# 20 attachments and the eight allowlisted tools. Adapter wire tests exercise
# this bound with escaped text and media names.
_WIRE_FRAMING_BYTES = 4096


def _json_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())


def message_json_bytes(message: AIMessage) -> int:
    return _json_bytes(message.model_dump(mode="json"))


def request_headroom(request: GenerationRequest, tools: tuple[AIToolDefinition, ...]) -> int:
    """Return bytes available for additional messages after mandatory content."""
    attachments = [item for message in request.messages for item in message.attachments]
    neutral = {
        "request": request.model_dump(mode="json", warnings=False),
        "tools": [tool.model_dump(mode="json") for tool in tools],
        "attachment_names": [item.file_name for item in attachments],
    }
    limit = MAX_MEDIA_PROVIDER_REQUEST_BYTES if attachments else MAX_PROVIDER_REQUEST_BYTES
    return limit - _WIRE_FRAMING_BYTES - _json_bytes(neutral)
