"""Explicit metadata-only connection checks, reusable by trusted adapters."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.ai.connections import ConnectionProblem, ProviderConnectionService, _aware
from app.ai.contracts import ProviderKind
from app.ai.outbound import OutboundError, fetch_provider_json
from app.ai.probes_contracts import (
    CONNECTION_PRIVACY_VERSION,
    CheckStatus,
    ConnectionCheckPut,
    ConnectionCheckView,
    DiscoveredModelChoice,
    ProviderCatalog,
    ProviderDescriptor,
)
from app.ai.subscription_credentials import (
    SubscriptionCredentialProblem,
    SubscriptionCredentialStore,
)
from app.ai.subscription_models import discover_subscription_models
from app.models import AIProviderCheck, AIProviderCredential, SubscriptionCredential, User
from app.services.credential_crypto import CredentialEncryptionError, decrypt_credential
from app.services.rate_limit import check_rate_limit
from app.services.user_operation_lock import exclusive_user_lifecycle_operation


def provider_catalog() -> ProviderCatalog:
    return ProviderCatalog(
        providers=tuple(ProviderDescriptor(
            kind=kind, availability="planned" if kind == ProviderKind.CHATGPT_PLAN else "available",
            authentication=("chatgpt_oauth" if kind == ProviderKind.CHATGPT_PLAN else
                            "optional_api_key" if kind in {ProviderKind.LOCAL, ProviderKind.GATEWAY} else "api_key"),
            custom_endpoint=kind in {ProviderKind.LOCAL, ProviderKind.GATEWAY},
            model_discovery=True,
            manual_model=kind != ProviderKind.CHATGPT_PLAN,
        ) for kind in ProviderKind),
        privacy_version=CONNECTION_PRIVACY_VERSION,
    )


def _model_ids(data: object, kind: ProviderKind, secret: str | None) -> tuple[tuple[str, ...], bool]:
    if not isinstance(data, dict):
        raise ValueError("invalid model list")
    values = data.get("models" if kind == ProviderKind.GEMINI else "data")
    if not isinstance(values, list) or len(values) > 2000:
        raise ValueError("invalid model list")
    identifiers: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("invalid model")
        identifier = value.get("name" if kind == ProviderKind.GEMINI else "id")
        if not isinstance(identifier, str):
            raise ValueError("invalid model ID")
        if kind == ProviderKind.GEMINI:
            identifier = identifier.removeprefix("models/")
        if (not 1 <= len(identifier) <= 200 or identifier != identifier.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in identifier)
            or (secret and secret in identifier)):
            raise ValueError("invalid model ID")
        identifiers.add(identifier)
    return tuple(sorted(identifiers)), bool(data.get("has_more") or data.get("nextPageToken"))


class ProviderCheckService:
    def __init__(self, db: Session, *, owner: User) -> None:
        self._db, self._owner = db, owner
        self._connections = ProviderConnectionService(db, owner=owner)

    def _view(self, row: AIProviderCheck) -> ConnectionCheckView:
        if row.result is not None:
            return ConnectionCheckView.model_validate(row.result)
        return ConnectionCheckView(
            id=row.id, connection_id=row.connection_id, configuration_version=row.configuration_version,
            privacy_version=row.privacy_version, started_at=_aware(row.started_at), completed_at=None,
            status="interrupted" if _aware(row.started_at) < datetime.now(UTC) - timedelta(minutes=5) else "checking",
            models=(), models_truncated=False, selected_model_available=None,
        )

    def latest(self, connection_id: UUID) -> ConnectionCheckView | None:
        connection = self._connections.get(connection_id)
        row = self._db.scalar(select(AIProviderCheck).where(
            AIProviderCheck.user_id == self._owner.id, AIProviderCheck.connection_id == connection_id,
            AIProviderCheck.configuration_version == connection.configuration_version,
        ).order_by(AIProviderCheck.started_at.desc(), AIProviderCheck.id.desc()).limit(1).execution_options(populate_existing=True))
        if row is None:
            return None
        result = self._view(row)
        if connection.provider_kind == ProviderKind.CHATGPT_PLAN:
            credential = self._db.get(
                SubscriptionCredential, (self._owner.id, connection_id), populate_existing=True,
            )
            if (
                credential is None or credential.state != "ready" or credential.encrypted_tokens is None
                or credential.expires_at is None or _aware(credential.expires_at) <= datetime.now(UTC)
            ) and result.status in {"available", "model_not_listed"}:
                return result.model_copy(update={
                    "status": "credential_unavailable", "models": (), "model_choices": (),
                    "models_truncated": False, "selected_model_available": None,
                })
        return result

    def put(
        self, connection_id: UUID, check_id: UUID, payload: ConnectionCheckPut, *, _operation_locked: bool = False,
    ) -> ConnectionCheckView:
        context = nullcontext() if _operation_locked else exclusive_user_lifecycle_operation(self._db, self._owner.id)
        with context:
            connection = self._connections.get(connection_id)
            previous = self._db.get(AIProviderCheck, (self._owner.id, check_id), populate_existing=True)
            if previous is not None:
                if (previous.connection_id != connection_id
                    or previous.configuration_version != payload.configuration_version
                    or previous.privacy_version != payload.privacy_version):
                    raise ConnectionProblem("ai-check-conflict", 409, "Test-ID wurde bereits für eine andere Anfrage verwendet.")
                return self._view(previous)
            if connection.configuration_version != payload.configuration_version:
                raise ConnectionProblem("ai-configuration-changed", 409, "Die Verbindung wurde geändert. Bitte neu laden.")
            now = datetime.now(UTC)
            # Replay guarantees last 24h; bounded account-local retention prevents
            # unbounded probe history. Replays do not consume rate-limit capacity.
            self._db.execute(delete(AIProviderCheck).where(
                AIProviderCheck.user_id == self._owner.id, AIProviderCheck.started_at < now - timedelta(hours=24),
            ))
            count = self._db.scalar(select(func.count()).select_from(AIProviderCheck).where(AIProviderCheck.user_id == self._owner.id)) or 0
            if count >= 100:
                raise ConnectionProblem("ai-check-limit", 409, "Das tägliche Verbindungstest-Limit ist erreicht.")
            check_rate_limit(self._db, "ai-connection-check", f"user:{self._owner.id}", 10, 60)
            row = AIProviderCheck(
                user_id=self._owner.id, id=check_id, connection_id=connection_id,
                configuration_version=payload.configuration_version, privacy_version=payload.privacy_version,
                started_at=now,
            )
            self._db.add(row)
            self._db.commit()  # Persist the claim before any external operation.
            status: CheckStatus = "unsupported"
            models: tuple[str, ...] = ()
            model_choices: tuple[DiscoveredModelChoice, ...] = ()
            truncated, available = False, None
            kind = connection.provider_kind
            credential = self._db.get(AIProviderCredential, (self._owner.id, connection_id), populate_existing=True)
            try:
                secret = (
                    decrypt_credential(credential.encrypted_api_key)
                    if credential is not None and kind != ProviderKind.CHATGPT_PLAN else None
                )
                native = kind in {ProviderKind.OPENAI_API, ProviderKind.ANTHROPIC, ProviderKind.GEMINI}
                if native and secret is None:
                    status = "authentication"
                elif kind == ProviderKind.CHATGPT_PLAN:
                    store = SubscriptionCredentialStore(self._db, owner=self._owner)
                    try:
                        private_grant = store.get_grant(connection_id, _operation_locked=True)
                    except SubscriptionCredentialProblem as exc:
                        status = "authentication" if exc.code == "reauthentication_required" else "credential_unavailable"
                    else:
                        self._db.commit()
                        catalog = discover_subscription_models(
                            private_grant, selected_model_id=connection.model_id,
                            timeout_seconds=min(connection.timeout_seconds, 30),
                        )
                        # A disconnect, refresh or configuration mutation must never
                        # leave a newly successful result attached to stale state.
                        current_connection = self._connections.get(connection_id)
                        current_credential = self._db.get(
                            SubscriptionCredential, (self._owner.id, connection_id), populate_existing=True,
                        )
                        if (
                            current_connection.configuration_version != payload.configuration_version
                            or current_credential is None or current_credential.state != "ready"
                            or current_credential.credential_version != private_grant.credential_version
                        ):
                            status = "credential_unavailable"
                        else:
                            models = tuple(choice.id for choice in catalog.choices)
                            model_choices = catalog.choices
                            truncated, available = catalog.truncated, catalog.selected_available
                            status = "model_not_listed" if available is False else "available"
                else:
                    base = {
                        ProviderKind.OPENAI_API: "https://api.openai.com/v1",
                        ProviderKind.ANTHROPIC: "https://api.anthropic.com/v1",
                        ProviderKind.GEMINI: "https://generativelanguage.googleapis.com/v1beta",
                    }.get(kind, str(connection.base_url))
                    headers = {}
                    if secret is not None:
                        if kind == ProviderKind.ANTHROPIC:
                            headers = {"x-api-key": secret, "anthropic-version": "2023-06-01"}
                        elif kind == ProviderKind.GEMINI:
                            headers = {"x-goog-api-key": secret}
                        else:
                            headers = {"Authorization": f"Bearer {secret}"}
                    data = fetch_provider_json(base, "/models", headers=headers, timeout_seconds=min(connection.timeout_seconds, 30), native=native)
                    all_models, partial = _model_ids(data, kind, secret)
                    available = (
                        None if connection.model_id is None else
                        True if connection.model_id in all_models else None if partial else False
                    )
                    models = all_models[:100]
                    if available and connection.model_id is not None and connection.model_id not in models:
                        models = (*models[:99], connection.model_id)
                    truncated = partial or len(all_models) > 100
                    status = "available" if available is True or connection.model_id is None else "model_not_listed"
            except CredentialEncryptionError:
                status = "credential_unavailable"
            except OutboundError as exc:
                if exc.code == "http_error":
                    status = "manual_selection" if kind in {ProviderKind.LOCAL, ProviderKind.GATEWAY} and exc.status in {404, 405} else "unavailable"
                else:
                    status = exc.code
            except ValueError:
                status = "invalid_response"
            result = ConnectionCheckView(
                id=check_id, connection_id=connection_id, configuration_version=payload.configuration_version,
                privacy_version=payload.privacy_version, started_at=now, completed_at=datetime.now(UTC),
                status=status, models=models, models_truncated=truncated, selected_model_available=available,
                model_choices=model_choices,
            )
            row.result = result.model_dump(mode="json")
            self._db.commit()
            return result
