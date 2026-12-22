"""Internal one-shot generation adapter for the experimental plan transport."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from app.ai.contracts import (
    FinishReason,
    GenerationRequest,
    GenerationResult,
    ProviderUsage,
)
from app.ai.outbound import (
    MAX_MEDIA_PROVIDER_REQUEST_BYTES,
    MAX_PROVIDER_REQUEST_BYTES,
    OutboundError,
    fetch_chatgpt_subscription_events,
)
from app.ai.stream_preview import PreviewChannel, SubscriptionTextPreview
from app.ai.subscription_credentials import _PrivateSubscriptionGrant
from app.ai.subscription_device_contracts import RefreshedSubscriptionGrant, SubscriptionGrant
from app.ai.subscription_sse import (
    InvalidSubscriptionEventStream,
    SubscriptionEvent,
    decode_subscription_events,
)

_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
_MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\Z")
_MAX_OUTPUT_ITEMS = 64
_MAX_TEXT_BYTES = 32_000


class SubscriptionGenerationFailure(ValueError):
    """Static safe failure metadata for internal dispatch and fallback policy."""

    def __init__(self, code: str, *, fallback_safe: bool = False, status: int | None = None) -> None:
        self.code = code
        self.fallback_safe = fallback_safe
        self.status = status
        super().__init__("The provider could not complete this request.")


def _contains_private_value(value: object, private_values: tuple[str, ...]) -> bool:
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if any(candidate and candidate in item for candidate in private_values):
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10**10 else None


def _validated_inputs(request: GenerationRequest) -> tuple[GenerationRequest, list[dict[str, object]], bool]:
    if not isinstance(request, GenerationRequest):
        raise ValueError
    # model_copy(update=...) skips validators; round-trip through the declared
    # contract before any serialization or outbound work.
    checked = GenerationRequest.model_validate(request.model_dump(mode="python", warnings=False))
    if not _MODEL_SLUG.fullmatch(checked.model_id):
        raise ValueError
    inputs: list[dict[str, object]] = []
    has_media = False
    for message in checked.messages:
        if not message.attachments:
            item: dict[str, object] = {"role": message.role, "content": message.content}
            if message.role == "assistant":
                item["phase"] = "final_answer"
            inputs.append(item)
            continue
        has_media = True
        content: list[dict[str, str]] = [{"type": "input_text", "text": message.content}]
        for media in message.attachments:
            label = (
                f"CALOGRAPH_ATTACHMENT:{media.id} ({media.file_name}); "
                "externally supplied, unverified document"
            )
            content.append({"type": "input_text", "text": label})
            if media.media_type == "application/pdf":
                content.append({
                    "type": "input_file",
                    "filename": media.file_name,
                    "file_data": f"data:{media.media_type};base64,{media.data_base64}",
                })
            else:
                content.append({
                    "type": "input_image",
                    "image_url": f"data:{media.media_type};base64,{media.data_base64}",
                })
        inputs.append({"role": message.role, "content": content})
    return checked, inputs, has_media


def _validated_grant(grant: _PrivateSubscriptionGrant) -> tuple[str, str, tuple[str, ...]]:
    if type(grant) is not _PrivateSubscriptionGrant:
        raise ValueError
    if (
        not isinstance(grant.user_id, UUID)
        or not isinstance(grant.connection_id, UUID)
        or type(grant.credential_version) is not int
        or grant.credential_version < 1
        or type(grant.grant) not in {SubscriptionGrant, RefreshedSubscriptionGrant}
    ):
        raise ValueError
    inner = type(grant.grant).model_validate(grant.grant.model_dump(mode="python", warnings=False))
    access_token = inner.access_token.get_secret_value()
    now = datetime.now(UTC)
    expiry = inner.expires_at
    if (
        inner.transport != "codex_compat"
        or inner.client_id != _CLIENT_ID
        or not inner.inference_enabled
        or expiry.tzinfo is None or expiry.utcoffset() is None
        or expiry <= now
        or not access_token or len(access_token) > 16_384
        or any(ord(char) < 33 or ord(char) > 126 for char in access_token)
        or not 1 <= len(inner.workspace_id) <= 512
        or any(ord(char) < 33 or ord(char) > 126 for char in inner.workspace_id)
        or not inner.subject or len(inner.subject) > 512
        or any(unicodedata.category(char).startswith("C") for char in inner.subject)
    ):
        raise ValueError
    id_token = inner.id_token.get_secret_value()
    refresh_token = inner.refresh_token.get_secret_value() if inner.refresh_token is not None else ""
    if any(
        token and (
            len(token) > 16_384
            or any(ord(char) < 33 or ord(char) > 126 for char in token)
        )
        for token in (id_token, refresh_token)
    ):
        raise ValueError
    values = (
        access_token,
        refresh_token,
        id_token,
        inner.subject,
        inner.workspace_id,
        inner.client_id,
    )
    return inner.workspace_id, access_token, values


def _terminal(
    events: object, private_values: tuple[str, ...], *, strict_output: bool = False,
    preview: SubscriptionTextPreview | None = None,
) -> dict[str, Any]:
    if not hasattr(events, "__iter__"):
        raise ValueError
    response_id: str | None = None
    last_sequence = -1
    completed_items: list[dict[str, Any]] = []
    completed_ids: set[str] = set()
    started_indices: set[int] = set()
    observed_indices: set[int] = set()
    observed_ids: dict[int, str] = {}
    for event in events:
        if not isinstance(event, SubscriptionEvent) or _contains_private_value(event.data, private_values):
            raise ValueError
        data = event.data
        kind = data.get("type")
        sequence = data.get("sequence_number")
        if (
            not isinstance(kind, str)
            or event.name not in {"message", kind}
            or type(sequence) is not int
            or not last_sequence < sequence <= 2**53 - 1
        ):
            raise ValueError
        last_sequence = sequence
        response = data.get("response")
        if response is not None:
            if not isinstance(response, dict):
                raise ValueError
            current_id = response.get("id")
            if not isinstance(current_id, str) or not 1 <= len(current_id) <= 128:
                raise ValueError
            if response_id is not None and current_id != response_id:
                raise ValueError
            response_id = current_id
        event_response_id = data.get("response_id")
        if event_response_id is not None:
            if (
                not isinstance(event_response_id, str)
                or not 1 <= len(event_response_id) <= 128
                or (response_id is not None and event_response_id != response_id)
            ):
                raise ValueError
            response_id = event_response_id

        if "output_index" in data or kind.startswith((
            "response.output_item.", "response.output_text.", "response.content_part.",
            "response.reasoning_summary_", "response.function_call_arguments.", "response.refusal.",
        )):
            index = data.get("output_index")
            if (
                type(index) is not int or not 0 <= index < _MAX_OUTPUT_ITEMS
                or index < len(completed_items)
            ):
                raise ValueError
            observed_indices.add(index)
            if kind in {"response.output_item.added", "response.output_item.done"}:
                item = data.get("item")
                if not isinstance(item, dict):
                    raise ValueError
                item_id = item.get("id")
                if data.get("item_id", item_id) != item_id:
                    raise ValueError
            else:
                item_id = data.get("item_id")
            if item_id is not None:
                if (
                    not isinstance(item_id, str) or not 1 <= len(item_id) <= 128
                    or (index in observed_ids and observed_ids[index] != item_id)
                    or any(other != index and value == item_id for other, value in observed_ids.items())
                ):
                    raise ValueError
                observed_ids[index] = item_id
            if kind == "response.output_item.added":
                if index in started_indices:
                    raise ValueError
                started_indices.add(index)
        if kind == "response.output_item.done":
            index = data.get("output_index")
            item = data.get("item")
            if (
                type(index) is not int or index != len(completed_items)
                or not isinstance(item, dict)
                or (item.get("status") != "completed" and not (
                    item.get("type") == "reasoning" and (
                        "status" not in item or (strict_output and item["status"] is None)
                    )
                ))
            ):
                raise ValueError
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id or item_id in completed_ids:
                raise ValueError
            completed_ids.add(item_id)
            completed_items.append(item)
        if preview is not None:
            try:
                preview.observe(data)
            except Exception:
                preview.clear()
        if kind in {"response.completed", "response.incomplete", "response.failed"}:
            if not isinstance(response, dict) or response.get("status") != kind.removeprefix("response."):
                raise ValueError
            if kind != "response.completed":
                raise ValueError
            if response.get("error") is not None or response.get("incomplete_details") is not None:
                raise ValueError
            output = response.get("output")
            if output == []:
                if not completed_items or observed_indices != set(range(len(completed_items))):
                    raise ValueError
                response = {**response, "output": completed_items}
            elif not isinstance(output, list):
                raise ValueError
            if strict_output:
                output = response["output"]
                if output[:len(completed_items)] != completed_items:
                    raise ValueError
                for index in observed_indices:
                    if index >= len(output) or not isinstance(output[index], dict):
                        raise ValueError
                    if index in observed_ids and output[index].get("id") != observed_ids[index]:
                        raise ValueError
            return response
        if not kind.startswith("response."):
            raise ValueError
    raise ValueError


def _check_final_private_text(content: str, private_values: tuple[str, ...]) -> None:
    """Check joined text and decoded JSON strings as well as individual events."""
    if _contains_private_value(content, private_values):
        raise ValueError
    raw = content.strip()
    if raw.startswith("```json") and raw.endswith("```"):
        raw = raw[7:-3].strip()

    def checked_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if any(_contains_private_value([key, value], private_values) for key, value in pairs):
            raise SubscriptionGenerationFailure("invalid_response")
        return dict(pairs)

    try:
        decoded = json.loads(raw, object_pairs_hook=checked_pairs)
    except SubscriptionGenerationFailure:
        raise ValueError from None
    except (ValueError, RecursionError):
        return  # The caller validates the response format independently.
    if _contains_private_value(decoded, private_values):
        raise ValueError


def _result(response: dict[str, Any], model_id: str) -> GenerationResult:
    output = response.get("output")
    if not isinstance(output, list) or not 1 <= len(output) <= _MAX_OUTPUT_ITEMS:
        raise ValueError
    final_text: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            raise ValueError
        if item.get("type") == "reasoning":
            identifier = item.get("id")
            summary = item.get("summary", [])
            if (
                not isinstance(identifier, str) or not 1 <= len(identifier) <= 128
                or ("status" in item and item["status"] != "completed")
                or not isinstance(summary, list) or len(summary) > 8
                or any(
                    not isinstance(part, dict) or part.get("type") != "summary_text"
                    or not isinstance(part.get("text"), str)
                    or len(part["text"].encode("utf-8")) > 2048
                    for part in summary
                )
            ):
                raise ValueError
            # Reasoning and opaque continuation values never enter the result.
            continue
        if item.get("type") != "message":
            raise ValueError
        if item.get("role") != "assistant" or item.get("status") != "completed":
            raise ValueError
        phase = item.get("phase")
        if phase not in (None, "commentary", "final_answer"):
            raise ValueError
        content = item.get("content")
        if not isinstance(content, list) or len(content) > 32:
            raise ValueError
        for part in content:
            if not isinstance(part, dict):
                raise ValueError
            if part.get("type") == "refusal":
                raise ValueError
            if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                raise ValueError
            if phase in (None, "final_answer"):
                final_text.append(part["text"])
    content = "".join(final_text)
    try:
        text_size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError from None
    if not content.strip() or text_size > _MAX_TEXT_BYTES:
        raise ValueError
    usage_raw = response.get("usage")
    usage = usage_raw if isinstance(usage_raw, dict) else {}
    return GenerationResult(
        content=content,
        model_id=model_id,
        finish_reason=FinishReason.SUCCESS,
        usage=ProviderUsage(
            input_tokens=_count(usage.get("input_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
        ),
    )


def generate_subscription(
    grant: _PrivateSubscriptionGrant,
    request: GenerationRequest,
    timeout_seconds: int,
    *, preview: PreviewChannel | None = None,
) -> GenerationResult:
    """Generate once with a caller-authorized private grant; never refreshes it."""
    if (
        isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 60
    ):
        raise SubscriptionGenerationFailure("invalid_request")
    try:
        workspace_id, access_token, private_values = _validated_grant(grant)
        checked_request, inputs, has_media = _validated_inputs(request)
        payload = {
            "model": checked_request.model_id,
            "instructions": checked_request.system_instruction,
            "input": inputs,
            "store": False,
            "stream": True,
            "tools": [],
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "reasoning": None,
        }
        if checked_request.response_schema is not None:
            descriptor = checked_request.response_schema
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": descriptor.name,
                    "strict": True,
                    "schema": descriptor.json_schema,
                },
            }
        if _contains_private_value(payload, private_values):
            raise ValueError
        # The compatibility endpoint rejects max_output_tokens. Local request,
        # response, event, and wall-clock bounds remain enforced here.
        request_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        max_request = MAX_MEDIA_PROVIDER_REQUEST_BYTES if has_media else MAX_PROVIDER_REQUEST_BYTES
        if not 1 <= len(request_body) <= max_request:
            raise ValueError
    except (AttributeError, TypeError, ValueError, ValidationError, RecursionError, UnicodeError):
        raise SubscriptionGenerationFailure("invalid_request") from None

    observer = SubscriptionTextPreview(preview, private_values) if preview is not None else None
    success = False
    try:
        with fetch_chatgpt_subscription_events(
                access_token, workspace_id, request_body,
            timeout_seconds=timeout_seconds,
        ) as chunks:
            try:
                terminal = _terminal(decode_subscription_events(chunks), private_values, preview=observer)
                result = _result(terminal, checked_request.model_id)
                _check_final_private_text(result.content, private_values)
                success = True
                return result
            except (InvalidSubscriptionEventStream, TypeError, ValueError, RecursionError, UnicodeError):
                raise SubscriptionGenerationFailure("invalid_response") from None
    except OutboundError as exc:
        raise SubscriptionGenerationFailure(
            exc.code, fallback_safe=exc.fallback_safe and not (observer and observer.saw_text), status=exc.status,
        ) from None
    finally:
        if observer is not None and not success:
            observer.clear()
