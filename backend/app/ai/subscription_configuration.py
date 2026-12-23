"""Account-local configuration for an existing ChatGPT-plan connection."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.ai.connections import ConnectionProblem, ProviderConnectionService
from app.ai.connections_contracts import ConnectionContract, ProviderConnectionView
from app.ai.subscription_readiness import subscription_credential_ready
from app.models import AIActiveConnection, AIProviderCheck, AIProviderConnection, User
from app.services.user_operation_lock import exclusive_user_lifecycle_operation


class SubscriptionConfigurationPut(ConnectionContract):
    configuration_version: int = Field(ge=1)
    model_id: str | None = Field(default=None, min_length=1, max_length=200)
    enabled: bool

    @field_validator("model_id")
    @classmethod
    def clean_model(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("model ID is invalid")
        return value.strip() if value is not None else None


class SubscriptionConfigurationService:
    def __init__(self, db: Session, *, owner: User) -> None:
        self.db, self.owner = db, owner

    def put(
        self, connection_id: UUID, payload: SubscriptionConfigurationPut,
        *, _operation_locked: bool = False,
    ) -> ProviderConnectionView:
        context = nullcontext() if _operation_locked else exclusive_user_lifecycle_operation(self.db, self.owner.id)
        with context:
            # Resolve owner and kind before credential or check reads.
            ProviderConnectionService(self.db, owner=self.owner)._active()
            connection = self.db.scalar(select(AIProviderConnection).where(
                AIProviderConnection.user_id == self.owner.id,
                AIProviderConnection.id == connection_id,
            ).with_for_update().execution_options(populate_existing=True))
            if connection is None:
                raise ConnectionProblem("ai-connection-not-found", 404, "Provider-Verbindung nicht gefunden.")
            if connection.provider_kind != "chatgpt_plan":
                raise ConnectionProblem("ai-subscription-connection-kind-invalid", 409, "Diese Verbindung ist keine ChatGPT-Verbindung.")

            current = (connection.model_id, connection.enabled)
            desired = (payload.model_id, payload.enabled)
            if payload.enabled and payload.model_id is None:
                raise ConnectionProblem("ai-subscription-model-required", 422, "Vor dem Aktivieren muss ein Modell ausgewählt werden.")
            unchanged = current == desired
            model_changed = connection.model_id != payload.model_id
            requires_verified_model = payload.model_id is not None and (payload.enabled or model_changed)
            replay = (
                connection.configuration_version == payload.configuration_version + 1
                and unchanged
            )
            if connection.configuration_version != payload.configuration_version and not replay:
                raise ConnectionProblem("ai-subscription-configuration-version-conflict", 409, "Die Verbindung wurde geändert. Bitte neu laden.")

            # Enabling always requires a persisted ready grant, even for an
            # idempotent replay. This reads metadata only and permits expired
            # access tokens that the dispatch path can refresh.
            if requires_verified_model and not subscription_credential_ready(self.db, self.owner.id, connection_id):
                raise ConnectionProblem("ai-subscription-credential-not-ready", 409, "Verbinde zuerst ein ChatGPT-Konto.")

            if requires_verified_model and not unchanged:
                now = datetime.now(UTC)
                checks = self.db.scalars(select(AIProviderCheck).where(
                    AIProviderCheck.user_id == self.owner.id,
                    AIProviderCheck.connection_id == connection_id,
                    AIProviderCheck.configuration_version == connection.configuration_version,
                ).order_by(AIProviderCheck.started_at.desc()))
                listed = False
                for check in checks:
                    result = check.result
                    if not isinstance(result, dict) or result.get("status") not in {"available", "model_not_listed"}:
                        continue
                    completed = result.get("completed_at")
                    try:
                        checked_at = datetime.fromisoformat(completed) if isinstance(completed, str) else None
                    except ValueError:
                        checked_at = None
                    if checked_at is None:
                        continue
                    if checked_at.tzinfo is None:
                        checked_at = checked_at.replace(tzinfo=UTC)
                    if checked_at > now or now - checked_at > timedelta(hours=24):
                        continue
                    models = result.get("models")
                    if isinstance(models, list) and payload.model_id in models:
                        listed = True
                        break
                if not listed:
                    raise ConnectionProblem("ai-subscription-model-not-verified", 409, "Das ausgewählte Modell muss in einer aktuellen erfolgreichen Modellprüfung enthalten sein.")

            if not unchanged:
                connection.model_id, connection.enabled = desired
                connection.configuration_version += 1
                connection.updated_at = datetime.now(UTC)
                if not payload.enabled:
                    self.db.execute(delete(AIActiveConnection).where(
                        AIActiveConnection.user_id == self.owner.id,
                        AIActiveConnection.connection_id == connection_id,
                    ))
            if payload.enabled:
                from app.ai.routing import AIRoutingService

                self.db.flush()
                AIRoutingService(self.db, owner=self.owner).enable_new_ready_connection(connection)
            self.db.commit()
            return ProviderConnectionService(self.db, owner=self.owner)._view(connection)
