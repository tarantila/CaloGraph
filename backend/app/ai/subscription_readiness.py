"""Trusted, local-only readiness checks for stored subscription credentials."""

from uuid import UUID

from sqlalchemy.orm import Session

from app.models import SubscriptionCredential


def subscription_credential_ready(db: Session, owner_id: UUID, connection_id: UUID) -> bool:
    """Check persisted readiness without decrypting, refreshing, or contacting a provider."""
    row = db.get(SubscriptionCredential, (owner_id, connection_id), populate_existing=True)
    return bool(
        row is not None
        and row.state == "ready"
        and row.encrypted_tokens is not None
        and row.expires_at is not None
    )
