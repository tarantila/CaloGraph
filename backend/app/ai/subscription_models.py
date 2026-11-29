"""Metadata-only discovery for the experimental ChatGPT-plan transport."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime

from app.ai.outbound import fetch_chatgpt_subscription_models
from app.ai.probes_contracts import DiscoveredModelChoice
from app.ai.subscription_credentials import _PrivateSubscriptionGrant

MAX_DISCOVERY_MODELS = 100
MAX_INPUT_MODELS = 2000
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}\Z")


@dataclass(frozen=True, slots=True)
class SubscriptionModelCatalog:
    choices: tuple[DiscoveredModelChoice, ...]
    truncated: bool
    selected_available: bool | None


def _contains_private_value(value: object, private_values: tuple[str, ...], *, depth: int = 0) -> bool:
    if depth > 20:
        raise ValueError("invalid model catalog")
    if isinstance(value, str):
        return any(secret and secret in value for secret in private_values)
    if isinstance(value, dict):
        return any(
            _contains_private_value(key, private_values, depth=depth + 1)
            or _contains_private_value(child, private_values, depth=depth + 1)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(_contains_private_value(child, private_values, depth=depth + 1) for child in value)
    return False


def _display_name(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 200 or value != value.strip():
        raise ValueError("invalid model display name")
    if any(unicodedata.category(char).startswith("C") or (char.isspace() and char != " ") for char in value):
        raise ValueError("invalid model display name")
    if "  " in value:
        raise ValueError("invalid model display name")
    return value


def _model_slug(value: object) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise ValueError("invalid model ID")
    return value


def discover_subscription_models(
    grant: _PrivateSubscriptionGrant, *, selected_model_id: str | None, timeout_seconds: int,
) -> SubscriptionModelCatalog:
    """Fetch and normalize a bounded catalog without exposing provider payloads."""
    private_grant = grant.grant
    access_token = private_grant.access_token.get_secret_value()
    workspace_id = private_grant.workspace_id
    # Reject malformed encrypted state before DNS or socket creation.
    if (
        private_grant.transport != "codex_compat"
        or private_grant.client_id != "app_EMoamEEZ73f0CkXaXp7hrann"
        or private_grant.expires_at.tzinfo is None or private_grant.expires_at.utcoffset() is None
        or private_grant.expires_at <= datetime.now(UTC)
        or not access_token or len(access_token) > 16_384
        or any(ord(char) < 33 or ord(char) > 126 for char in access_token)
        or not 1 <= len(workspace_id) <= 512
        or any(char.isspace() or unicodedata.category(char).startswith("C") for char in workspace_id)
    ):
        raise ValueError("invalid subscription grant")
    data = fetch_chatgpt_subscription_models(access_token, workspace_id, timeout_seconds=min(timeout_seconds, 30))
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ValueError("invalid model catalog")
    inputs = data["models"]
    if len(inputs) > MAX_INPUT_MODELS:
        raise ValueError("invalid model catalog")
    has_more = data.get("has_more", False)
    next_cursor = data.get("next_cursor")
    if not isinstance(has_more, bool) or (
        next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 2048)
    ):
        raise ValueError("invalid model catalog")
    provider_partial = has_more or bool(next_cursor)
    sensitive = (
        access_token,
        private_grant.refresh_token.get_secret_value() if private_grant.refresh_token is not None else "",
        private_grant.id_token.get_secret_value(),
        private_grant.subject,
        private_grant.workspace_id,
        private_grant.client_id,
    )
    if _contains_private_value(data, sensitive):
        raise ValueError("invalid model catalog")

    normalized: list[DiscoveredModelChoice] = []
    seen: set[str] = set()
    for item in inputs:
        if not isinstance(item, dict):
            raise ValueError("invalid model catalog")
        if item.get("visibility") != "list":
            continue
        model_id = _model_slug(item.get("slug"))
        display_name = _display_name(item.get("display_name"))
        if model_id in seen:
            raise ValueError("duplicate model choice")
        seen.add(model_id)
        normalized.append(DiscoveredModelChoice(id=model_id, display_name=display_name))

    selected_available = (
        None if selected_model_id is None else selected_model_id in seen
    )
    truncated = provider_partial or len(normalized) > MAX_DISCOVERY_MODELS
    if selected_available is False and truncated:
        selected_available = None
    choices = tuple(normalized[:MAX_DISCOVERY_MODELS])
    if selected_available and selected_model_id not in {choice.id for choice in choices}:
        selected = next(choice for choice in normalized if choice.id == selected_model_id)
        choices = (*choices[:MAX_DISCOVERY_MODELS - 1], selected)
    return SubscriptionModelCatalog(
        choices=choices, truncated=truncated,
        selected_available=selected_available,
    )
