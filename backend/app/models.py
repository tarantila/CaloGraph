import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.activity import ACTIVITY_MODES, ACTIVITY_SOURCE_TYPES
from app.analysis_registry import DEFAULT_SUMMARY_ORDER
from app.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class SchedulerMaintenanceState(Base):
    __tablename__ = "scheduler_maintenance_state"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("username"),
        CheckConstraint(
            "(is_active AND deactivated_at IS NULL) "
            "OR (NOT is_active AND deactivated_at IS NOT NULL)",
            name="ck_users_active_deactivation_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(190), index=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    language: Mapped[str] = mapped_column(String(16), default="de")
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Berlin")
    week_starts_on: Mapped[int] = mapped_column(Integer, default=0)
    preferred_weight_unit: Mapped[str] = mapped_column(String(8), default="kg")
    raw_payload_retention_days: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    highlight_over_budget: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    active_card_ids: Mapped[list[str] | None] = mapped_column(
        JSON,
        nullable=True,
        default=lambda: ["weight", "nutrition", "micronutrients", "activity"],
        server_default=text("'[\"weight\", \"nutrition\", \"micronutrients\", \"activity\"]'"),
    )
    summary_order: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=lambda: list(DEFAULT_SUMMARY_ORDER),
        server_default=text("'[\"weight\", \"nutrition\", \"micronutrients\", \"activity\"]'"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    targets: Mapped[list[NutritionTarget]] = relationship(back_populates="user")
    yazio_connection: Mapped[YazioConnection | None] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )
    google_health_connection: Mapped[GoogleHealthConnection | None] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )
    google_health_oauth_flows: Mapped[list[GoogleHealthOAuthFlow]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    withings_connection: Mapped[WithingsConnection | None] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )
    withings_oauth_flows: Mapped[list[WithingsOAuthFlow]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    ai_provider_connections: Mapped[list[AIProviderConnection]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    onboarding: Mapped[UserOnboarding | None] = relationship(
        back_populates="user", cascade="all, delete-orphan", uselist=False
    )


class UserProviderPreference(Base):
    __tablename__ = "user_provider_preferences"
    __table_args__ = (
        CheckConstraint("length(data_area) > 0", name="ck_provider_preferences_data_area"),
        CheckConstraint("length(provider_key) > 0", name="ck_provider_preferences_provider_key"),
        {"info": {"skip_autogenerate": True}},
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    data_area: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AIProviderConnection(Base):
    __tablename__ = "ai_provider_connections"
    __table_args__ = (
        CheckConstraint("length(trim(label)) > 0", name="ck_ai_provider_connections_label"),
        CheckConstraint(
            "provider_kind IN ("
            "'openai_api', 'chatgpt_plan', 'anthropic', 'gemini', 'local', 'gateway')",
            name="ck_ai_provider_connections_provider_kind",
        ),
        CheckConstraint("length(trim(model_id)) > 0", name="ck_ai_provider_connections_model_id"),
        CheckConstraint(
            "NOT enabled OR model_id IS NOT NULL",
            name="ck_ai_provider_connections_enabled_model",
        ),
        CheckConstraint(
            "(provider_kind IN ('local', 'gateway') AND base_url IS NOT NULL "
            "AND length(trim(base_url)) > 0) OR "
            "(provider_kind NOT IN ('local', 'gateway') AND base_url IS NULL)",
            name="ck_ai_provider_connections_base_url",
        ),
        CheckConstraint(
            "NOT compatible_tools_enabled OR provider_kind IN ('local', 'gateway')",
            name="ck_ai_provider_connections_compatible_tools_provider",
        ),
        CheckConstraint(
            "timeout_seconds >= 5 AND timeout_seconds <= 300",
            name="ck_ai_provider_connections_timeout",
        ),
        CheckConstraint(
            "configuration_version >= 1",
            name="ck_ai_provider_connections_configuration_version",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    base_url: Mapped[str | None] = mapped_column(String(2048))
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    routing_initialized: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    compatible_tools_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default="60"
    )
    configuration_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="ai_provider_connections")
    credential: Mapped[AIProviderCredential | None] = relationship(
        back_populates="connection", cascade="all, delete-orphan", uselist=False
    )


class AIProviderCredential(Base):
    __tablename__ = "ai_provider_credentials"

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    encrypted_api_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE",
            name="fk_ai_provider_credentials_connection",
        ),
        CheckConstraint(
            "length(encrypted_api_key) > 0",
            name="ck_ai_provider_credentials_encrypted_api_key",
        ),
    )

    connection: Mapped[AIProviderConnection] = relationship(back_populates="credential")


class SubscriptionCredential(Base):
    """Encrypted credentials for the experimental ChatGPT-plan transport."""

    __tablename__ = "ai_subscription_credentials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_subscription_credentials_connection",
        ),
        CheckConstraint(
            "state IN ('ready', 'refresh_claimed', 'refresh_unconfirmed', 'reauth_required', "
            "'revocation_pending', 'revocation_unconfirmed', 'disconnected')",
            name="ck_ai_subscription_credentials_state",
        ),
        CheckConstraint("credential_version >= 1", name="ck_ai_subscription_credentials_version"),
        CheckConstraint("length(encrypted_binding) > 0", name="ck_ai_subscription_credentials_binding"),
        CheckConstraint(
            "(state = 'ready' AND encrypted_tokens IS NOT NULL AND expires_at IS NOT NULL) OR "
            "(state <> 'ready' AND encrypted_tokens IS NULL)",
            name="ck_ai_subscription_credentials_token_state",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    credential_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    encrypted_tokens: Mapped[bytes | None] = mapped_column(LargeBinary)
    encrypted_binding: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    def __repr__(self) -> str:
        return (
            f"SubscriptionCredential(state={self.state!r}, "
            f"credential_version={self.credential_version!r}, expires_at={self.expires_at!r})"
        )


class SubscriptionDeviceAuthorization(Base):
    """Bounded, encrypted one-attempt lifecycle for subscription device auth."""

    __tablename__ = "ai_subscription_device_authorizations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_subscription_device_authorizations_connection",
        ),
        CheckConstraint(
            "state IN ('starting', 'pending', 'polling', 'exchanging', 'completed', "
            "'denied', 'failed', 'cancelled', 'expired', 'interrupted')",
            name="ck_ai_subscription_device_authorizations_state",
        ),
        CheckConstraint("length(request_hash) = 64", name="ck_ai_subscription_device_authorizations_hash"),
        CheckConstraint(
            "configuration_version >= 1 AND credential_generation >= 0",
            name="ck_ai_subscription_device_authorizations_snapshot",
        ),
        CheckConstraint(
            "poll_interval_seconds BETWEEN 1 AND 60",
            name="ck_ai_subscription_device_authorizations_interval",
        ),
        Index(
            "uq_ai_subscription_device_authorizations_active_connection",
            "user_id", "connection_id", unique=True,
            postgresql_where=text("state IN ('starting', 'pending', 'polling', 'exchanging')"),
            sqlite_where=text("state IN ('starting', 'pending', 'polling', 'exchanging')"),
        ),
        Index(
            "ix_ai_subscription_device_authorizations_owner_created",
            "user_id", "created_at",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    configuration_version: Mapped[int] = mapped_column(Integer, nullable=False)
    credential_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    safe_error_code: Mapped[str | None] = mapped_column(String(64))
    oauth_status: Mapped[int | None] = mapped_column(Integer)
    encrypted_device: Mapped[bytes | None] = mapped_column(LargeBinary)
    poll_interval_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    def __repr__(self) -> str:
        return (
            f"SubscriptionDeviceAuthorization(state={self.state!r}, "
            f"configuration_version={self.configuration_version!r}, "
            f"credential_generation={self.credential_generation!r})"
        )


class SubscriptionDeviceAuthorizationReceipt(Base):
    """Minimal consumed-ID tombstone surviving attempt and connection deletion."""

    __tablename__ = "ai_subscription_device_authorization_receipts"
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    authorization_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (
        CheckConstraint("length(request_hash) = 64", name="ck_ai_subscription_device_authorization_receipts_hash"),
        Index(
            "ix_ai_subscription_device_authorization_receipts_owner_created",
            "user_id", "created_at",
        ),
    )

    def __repr__(self) -> str:
        return "SubscriptionDeviceAuthorizationReceipt(<redacted>)"


class AIProviderCheck(Base):
    __tablename__ = "ai_provider_checks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_provider_checks_connection",
        ),
        CheckConstraint("configuration_version >= 1", name="ck_ai_provider_checks_version"),
        Index("ix_ai_provider_checks_owner_connection", "user_id", "connection_id", "started_at"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    configuration_version: Mapped[int] = mapped_column(Integer, nullable=False)
    privacy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AIActiveConnection(Base):
    __tablename__ = "ai_active_connections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_active_connections_connection",
        ),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)


class AIRoutingConfiguration(Base):
    __tablename__ = "ai_routing_configurations"
    __table_args__ = (
        CheckConstraint("configuration_version >= 1", name="ck_ai_routing_configurations_version"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    configuration_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class AIRoutingEntry(Base):
    __tablename__ = "ai_routing_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id"], ["ai_routing_configurations.user_id"],
            ondelete="CASCADE", name="fk_ai_routing_entries_configuration",
        ),
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_routing_entries_connection",
        ),
        CheckConstraint("position >= 0 AND position < 20", name="ck_ai_routing_entries_position"),
        UniqueConstraint("user_id", "position", name="uq_ai_routing_entries_owner_position"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class AIConsent(Base):
    __tablename__ = "ai_consents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "connection_id"],
            ["ai_provider_connections.user_id", "ai_provider_connections.id"],
            ondelete="CASCADE", name="fk_ai_consents_connection",
        ),
        CheckConstraint("configuration_version >= 1", name="ck_ai_consents_configuration_version"),
        CheckConstraint(
            "provider_kind IN ('openai_api', 'chatgpt_plan', 'anthropic', 'gemini', 'local', 'gateway')",
            name="ck_ai_consents_provider_kind",
        ),
        CheckConstraint("length(trim(model_id)) > 0", name="ck_ai_consents_model_id"),
        CheckConstraint(
            "length(policy_version) > 0", name="ck_ai_consents_policy_version",
        ),
        CheckConstraint(
            "purpose IN ('nutrition_chat', 'nutrition_check_in')", name="ck_ai_consents_purpose",
        ),
        CheckConstraint(
            "(history_mode = 'all_available' AND history_start IS NULL AND history_end IS NULL) OR "
            "(history_mode = 'date_range' AND history_start IS NOT NULL AND history_end IS NOT NULL "
            "AND history_start <= history_end)",
            name="ck_ai_consents_history_scope",
        ),
        Index("ix_ai_consents_owner_connection", "user_id", "connection_id", "id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    configuration_version: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(2048))
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    data_domains: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    include_meal_names: Mapped[bool] = mapped_column(Boolean, nullable=False)
    include_attachments: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    history_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    history_start: Mapped[date | None] = mapped_column(Date)
    history_end: Mapped[date | None] = mapped_column(Date)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AIConnectionRetirement(Base):
    __tablename__ = "ai_connection_retirements"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    connection_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AIConsentRevocation(Base):
    __tablename__ = "ai_consent_revocations"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    consent_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExpertConversationIdentity(Base):
    """Retained owner-scoped conversation IDs prevent replay after deletion."""

    __tablename__ = "expert_conversation_identities"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExpertRunIdentity(Base):
    """Retained owner-scoped run IDs prevent once-only request replay."""

    __tablename__ = "expert_run_identities"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    run_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExpertPreferences(Base):
    """Account-local Nutrition Expert data-selection configuration."""

    __tablename__ = "expert_preferences"
    __table_args__ = (
        CheckConstraint("configuration_version >= 1", name="ck_expert_preferences_version"),
        CheckConstraint(
            "json_array_length(data_domains) BETWEEN 1 AND 6",
            name="ck_expert_preferences_domains_count",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    data_domains: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    include_meal_names: Mapped[bool] = mapped_column(Boolean, nullable=False)
    configuration_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExpertConversation(Base):
    __tablename__ = "expert_conversations"
    __table_args__ = (
        CheckConstraint("mode IN ('chat', 'analysis')", name="ck_expert_conversations_mode"),
        CheckConstraint(
            "title_source IS NULL OR title_source = 'generated'",
            name="ck_expert_conversations_title_source",
        ),
        Index("ix_expert_conversations_owner_created", "user_id", "created_at", "id"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    title: Mapped[str | None] = mapped_column(String(120))
    title_source: Mapped[str | None] = mapped_column(String(16))
    uses_attachments: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExpertRun(Base):
    __tablename__ = "expert_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "conversation_id"],
            ["expert_conversations.user_id", "expert_conversations.id"],
            ondelete="CASCADE", name="fk_expert_runs_conversation",
        ),
        CheckConstraint(
            "state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'interrupted')",
            name="ck_expert_runs_state",
        ),
        CheckConstraint("kind IN ('chat', 'analysis')", name="ck_expert_runs_kind"),
        CheckConstraint(
            "connection_version >= 1 AND preferences_version >= 1",
            name="ck_expert_runs_versions",
        ),
        CheckConstraint(
            "preview_version >= 0 AND (preview_text IS NULL OR length(preview_text) <= 4000)",
            name="ck_expert_runs_preview",
        ),
        Index("ix_expert_runs_conversation_created", "user_id", "conversation_id", "created_at", "id"),
        Index(
            "uq_expert_runs_active_owner", "user_id", unique=True,
            postgresql_where=text("state IN ('queued', 'running')"),
            sqlite_where=text("state IN ('queued', 'running')"),
        ),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    attachment_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))
    message: Mapped[str] = mapped_column(Text, nullable=False)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    connection_version: Mapped[int] = mapped_column(Integer, nullable=False)
    routing_version: Mapped[int | None] = mapped_column(Integer)
    routing_snapshot: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    preferences_version: Mapped[int] = mapped_column(Integer, nullable=False)
    consent_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    provider_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    context: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    preview_text: Mapped[str | None] = mapped_column(Text)
    preview_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    preview_epoch: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    coverage_start: Mapped[date | None] = mapped_column(Date)
    coverage_end: Mapped[date | None] = mapped_column(Date)


class ExpertRunProviderAttempt(Base):
    """Durable one-time dispatch state for each consent-bound route candidate."""

    __tablename__ = "expert_run_provider_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "run_id"], ["expert_runs.user_id", "expert_runs.id"],
            ondelete="CASCADE", name="fk_expert_run_provider_attempts_run",
        ),
        CheckConstraint("position >= 0 AND position < 20", name="ck_expert_run_provider_attempts_position"),
        CheckConstraint(
            "state IN ('pending', 'dispatching', 'succeeded', 'failed', 'skipped', 'interrupted')",
            name="ck_expert_run_provider_attempts_state",
        ),
        CheckConstraint("connection_version >= 1", name="ck_expert_run_provider_attempts_version"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    connection_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    connection_version: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str] = mapped_column(String(200), nullable=False)
    consent_id: Mapped[uuid.UUID | None] = mapped_column()
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExpertAttachment(Base):
    """Untrusted user files; no parsing, execution or external file hosting."""

    __tablename__ = "expert_attachments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "conversation_id"],
            ["expert_conversations.user_id", "expert_conversations.id"],
            ondelete="CASCADE", name="fk_expert_attachments_conversation",
        ),
        CheckConstraint("byte_size BETWEEN 1 AND 4194304", name="ck_expert_attachments_size"),
        CheckConstraint(
            "media_type IN ('application/pdf', 'image/png', 'image/jpeg', 'image/webp')",
            name="ck_expert_attachments_media",
        ),
        Index("ix_expert_attachments_conversation", "user_id", "conversation_id", "created_at"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    file_name: Mapped[str] = mapped_column(String(120), nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExpertAttachmentIdentity(Base):
    """Retained owner-scoped attachment IDs prevent upload replay after deletion."""

    __tablename__ = "expert_attachment_identities"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    attachment_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UserProviderPriority(Base):
    __tablename__ = "user_provider_priorities"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "data_area",
            "provider_key",
            name="uq_user_provider_priorities_provider",
        ),
        CheckConstraint("length(data_area) > 0", name="ck_user_provider_priorities_data_area"),
        CheckConstraint(
            "length(provider_key) > 0",
            name="ck_user_provider_priorities_provider_key",
        ),
        CheckConstraint("priority >= 1", name="ck_user_provider_priorities_priority"),
        Index(
            "ix_user_provider_priorities_user_area_priority",
            "user_id",
            "data_area",
            "priority",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    data_area: Mapped[str] = mapped_column(String(64), primary_key=True)
    priority: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

class UserAnalysisPreference(Base):
    __tablename__ = "user_analysis_preferences"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "position",
            name="uq_user_analysis_preferences_position",
        ),
        CheckConstraint(
            "length(analysis_key) > 0",
            name="ck_user_analysis_preferences_key",
        ),
        CheckConstraint(
            "position >= 0",
            name="ck_user_analysis_preferences_position",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    analysis_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class InstanceBootstrap(Base):
    __tablename__ = "instance_bootstrap"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    initialized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    initialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class UserOnboarding(Base):
    __tablename__ = "user_onboarding"
    __table_args__ = (
        CheckConstraint(
            "current_step IN ('personal', 'targets', 'security', 'completed')",
            name="ck_user_onboarding_current_step",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    current_step: Mapped[str] = mapped_column(
        String(16), nullable=False, default="personal", server_default="personal"
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    user: Mapped[User] = relationship(back_populates="onboarding")


class UserProfile(Base):
    __tablename__ = "user_profiles"
    __table_args__ = (
        CheckConstraint(
            "gender IS NULL OR gender IN "
            "('female', 'male', 'non_binary', 'other', 'prefer_not_to_say')",
            name="ck_user_profiles_gender",
        ),
        CheckConstraint(
            "height_cm IS NULL OR (height_cm > 0 AND height_cm <= 300)",
            name="ck_user_profiles_height_cm",
        ),
        CheckConstraint(
            "diet_type IS NULL OR diet_type IN "
            "('no_special_diet', 'vegetarian', 'vegan', 'pescetarian', 'other', "
            "'prefer_not_to_say')",
            name="ck_user_profiles_diet_type",
        ),
        CheckConstraint(
            "nutrition_goal IS NULL OR nutrition_goal IN "
            "('lose_weight', 'maintain_weight', 'gain_weight', 'build_muscle', 'balanced_nutrition')",
            name="ck_user_profiles_nutrition_goal",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    display_name: Mapped[str | None] = mapped_column(String(120))
    gender: Mapped[str | None] = mapped_column(String(32))
    birth_date: Mapped[date | None] = mapped_column(Date)
    height_cm: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    diet_type: Mapped[str | None] = mapped_column(String(32))
    nutrition_goal: Mapped[str | None] = mapped_column(String(32))
    health_notes: Mapped[str | None] = mapped_column(String(4000))
    intolerances: Mapped[str | None] = mapped_column(String(2000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class YazioConnection(Base):
    __tablename__ = "yazio_connections"
    __table_args__ = (
        UniqueConstraint("user_id"),
        CheckConstraint(
            "sync_interval_minutes IS NULL OR sync_interval_minutes BETWEEN 60 AND 10080",
            name="ck_yazio_sync_interval",
        ),
        CheckConstraint(
            "sync_days IS NULL OR sync_days BETWEEN 1 AND 366",
            name="ck_yazio_sync_days",
        ),
        CheckConstraint(
            "historical_sync_state IN ('idle', 'pending', 'running', 'completed', 'failed')",
            name="ck_yazio_historical_sync_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    encrypted_email: Mapped[bytes] = mapped_column(LargeBinary)
    encrypted_password: Mapped[bytes] = mapped_column(LargeBinary)
    source_identifier: Mapped[str] = mapped_column(String(255))
    sync_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Null means inherit the deployment-wide settings values.
    sync_interval_minutes: Mapped[int | None] = mapped_column(Integer)
    sync_days: Mapped[int | None] = mapped_column(Integer)
    historical_sync_state: Mapped[str] = mapped_column(String(16), default="idle")
    historical_sync_start_date: Mapped[date | None] = mapped_column(Date)
    historical_sync_end_date: Mapped[date | None] = mapped_column(Date)
    historical_sync_cursor_date: Mapped[date | None] = mapped_column(Date)
    historical_sync_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    historical_sync_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    historical_sync_last_error: Mapped[str | None] = mapped_column(String(500))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_daily_sync_trigger_date: Mapped[date | None] = mapped_column(Date)
    last_micronutrient_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    next_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="yazio_connection")


class GoogleHealthConnection(Base):
    __tablename__ = "google_health_connections"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_google_health_connections_user_id"),
        CheckConstraint(
            "state IN ('active', 'reauth_required', 'not_connected')",
            name="ck_google_health_connections_state",
        ),
        CheckConstraint(
            "sync_state IN ('idle', 'running', 'completed', 'failed')",
            name="ck_google_health_connections_sync_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    encrypted_client_secret: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    encrypted_refresh_token: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    granted_scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    refresh_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_state: Mapped[str] = mapped_column(String(16), nullable=False, default="idle")
    retry_attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retry_max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_category: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="google_health_connection")


class GoogleHealthOAuthFlow(Base):
    __tablename__ = "google_health_oauth_flows"
    __table_args__ = (
        UniqueConstraint("state_hash", name="uq_google_health_oauth_flows_state_hash"),
        Index("ix_google_health_oauth_flows_state_hash", "state_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_pkce_verifier: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="google_health_oauth_flows")


class WithingsConnection(Base):
    __tablename__ = "withings_connections"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_withings_connections_user_id"),
        CheckConstraint(
            "state IN ('active', 'reauth_required', 'not_connected')",
            name="ck_withings_connections_state",
        ),
        CheckConstraint(
            "sync_state IN ('idle', 'running', 'completed', 'failed')",
            name="ck_withings_connections_sync_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    client_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    encrypted_client_secret: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    withings_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    encrypted_access_token: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    encrypted_refresh_token: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    granted_scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="not_connected")
    access_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_state: Mapped[str] = mapped_column(String(16), nullable=False, default="idle")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_category: Mapped[str | None] = mapped_column(String(32))
    last_activity_error_category: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    user: Mapped[User] = relationship(back_populates="withings_connection")


class WithingsOAuthFlow(Base):
    __tablename__ = "withings_oauth_flows"
    __table_args__ = (
        UniqueConstraint("state_hash", name="uq_withings_oauth_flows_state_hash"),
        Index("ix_withings_oauth_flows_state_hash", "state_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "withings_connections.id",
            ondelete="CASCADE",
            name="fk_withings_oauth_flows_connection_id_withings_connections",
        ),
        index=True,
        nullable=True,
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="withings_oauth_flows")


class UserInvitation(Base):
    __tablename__ = "user_invitations"
    __table_args__ = (UniqueConstraint("token_hash"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), index=True)
    invited_by_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountRecoveryToken(Base):
    __tablename__ = "account_recovery_tokens"
    __table_args__ = (
        Index(
            "ix_account_recovery_tokens_user_open",
            "user_id",
            "used_at",
            "revoked_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    csrf_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))



class UserUsageDay(Base):
    __tablename__ = "user_usage_days"
    __table_args__ = (
        UniqueConstraint("user_id", "activity_date", name="uq_user_usage_day"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    activity_date: Mapped[date] = mapped_column(Date, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class UserTotpCredential(Base):
    __tablename__ = "user_totp_credentials"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    encrypted_secret: Mapped[bytes] = mapped_column(LargeBinary)
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_step: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=utcnow,
        onupdate=utcnow,
    )


class MfaRecoveryCode(Base):
    __tablename__ = "mfa_recovery_codes"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebAuthnUserHandle(Base):
    __tablename__ = "webauthn_user_handles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_handle: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PasskeyCredential(Base):
    __tablename__ = "passkey_credentials"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    label: Mapped[str] = mapped_column(String(100))
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary)
    sign_count: Mapped[int] = mapped_column(BigInteger, default=0)
    transports: Mapped[list[str]] = mapped_column(JSON, default=list)
    device_type: Mapped[str] = mapped_column(String(32))
    backed_up: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebAuthnChallenge(Base):
    __tablename__ = "webauthn_challenges"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    purpose: Mapped[str] = mapped_column(String(32), index=True)
    challenge: Mapped[bytes] = mapped_column(LargeBinary)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("user_sessions.id", ondelete="CASCADE"),
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(100))
    token_prefix: Mapped[str] = mapped_column(String(16), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["import"])
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NutritionTarget(Base):
    __tablename__ = "nutrition_targets"
    __table_args__ = (
        Index("uq_nutrition_targets_id_user", "id", "user_id", unique=True),
        UniqueConstraint("user_id", "valid_from", name="uq_target_user_valid_from"),
        CheckConstraint("valid_to IS NULL OR valid_to > valid_from", name="ck_target_date_range"),
        CheckConstraint(
            "maintenance_kcal IS NULL OR "
            "(maintenance_kcal > 0 AND maintenance_kcal < 'Infinity')",
            name="ck_target_maintenance_positive_finite",
        ),
        CheckConstraint(
            "("
            "target_weight_min_kg IS NULL AND target_weight_max_kg IS NULL"
            ") OR ("
            "target_weight_min_kg IS NOT NULL AND target_weight_max_kg IS NOT NULL "
            "AND target_weight_min_kg > 0 "
            "AND target_weight_min_kg <= target_weight_max_kg "
            "AND target_weight_max_kg <= 1000"
            ")",
            name="ck_target_weight_range",
        ),
        CheckConstraint(
            f"activity_mode IN ({', '.join(repr(mode) for mode in sorted(ACTIVITY_MODES))})",
            name="ck_target_activity_mode",
        ),
        CheckConstraint(
            "("
            "activity_mode = 'off' AND activity_source_type IS NULL"
            ") OR ("
            "activity_mode = 'full' AND activity_source_type IS NOT NULL "
            "AND activity_source_type IN ("
            f"{', '.join(repr(source) for source in sorted(ACTIVITY_SOURCE_TYPES))}"
            "))",
            name="ck_target_activity_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    calories_kcal: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    maintenance_kcal: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    target_weight_min_kg: Mapped[Decimal | None] = mapped_column(Numeric(7, 3))
    target_weight_max_kg: Mapped[Decimal | None] = mapped_column(Numeric(7, 3))
    activity_mode: Mapped[str] = mapped_column(String(16), default="off", server_default="off")
    activity_source_type: Mapped[str | None] = mapped_column(String(64))
    protein_g: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    carbs_g: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    fat_g: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    fiber_g: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    water_ml: Mapped[Decimal | None] = mapped_column(Numeric(12, 3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    user: Mapped[User] = relationship(back_populates="targets")
    activity_sources: Mapped[list[NutritionTargetActivitySource]] = relationship(
        back_populates="target",
        cascade="all, delete-orphan",
        order_by="NutritionTargetActivitySource.priority",
    )


class NutritionTargetActivitySource(Base):
    __tablename__ = "nutrition_target_activity_sources"
    __table_args__ = (
        ForeignKeyConstraint(
            ["target_id", "user_id"],
            ["nutrition_targets.id", "nutrition_targets.user_id"],
            name="fk_nutrition_target_activity_sources_target_user",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "priority >= 1",
            name="ck_nutrition_target_activity_sources_priority",
        ),
        CheckConstraint(
            "provider_key IS NULL OR length(provider_key) > 0",
            name="ck_nutrition_target_activity_sources_provider_key",
        ),
        CheckConstraint(
            "length(source_type) > 0",
            name="ck_nutrition_target_activity_sources_source_type",
        ),
        Index(
            "uq_nutrition_target_activity_sources_target_provider",
            "target_id",
            "provider_key",
            unique=True,
            postgresql_where=text("provider_key IS NOT NULL"),
            sqlite_where=text("provider_key IS NOT NULL"),
        ),
        Index("ix_nutrition_target_activity_sources_user_id", "user_id"),
    )

    target_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    priority: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider_key: Mapped[str | None] = mapped_column(String(64))
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)

    target: Mapped[NutritionTarget] = relationship(back_populates="activity_sources")


class TrackingQualitySettings(Base):
    __tablename__ = "tracking_quality_settings"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    calories_full_ratio: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("0.60"))
    calories_partial_ratio: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("0.35"))
    median_full_ratio: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("0.50"))
    median_partial_ratio: Mapped[Decimal] = mapped_column(Numeric(5, 3), default=Decimal("0.30"))
    complete_score: Mapped[int] = mapped_column(Integer, default=7)
    probably_complete_score: Mapped[int] = mapped_column(Integer, default=5)
    probably_incomplete_score: Mapped[int] = mapped_column(Integer, default=3)


class ImportBatch(Base):
    __tablename__ = "import_batches"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    source_type: Mapped[str] = mapped_column(String(64), index=True)
    client_identifier: Mapped[str | None] = mapped_column(String(190))
    connector_variant: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), default="processing", index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received: Mapped[int] = mapped_column(Integer, default=0)
    inserted: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    unknown_types: Mapped[list[str]] = mapped_column(JSON, default=list)
    payload_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    error_message: Mapped[str | None] = mapped_column(Text)


class RawImportPayload(Base):
    __tablename__ = "raw_import_payloads"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("import_batches.id", ondelete="CASCADE"), unique=True
    )
    content_encoding: Mapped[str] = mapped_column(String(32), default="zstd")
    content_type: Mapped[str] = mapped_column(String(100))
    compressed_payload: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ImportError(Base):
    __tablename__ = "import_errors"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("import_batches.id", ondelete="CASCADE"), index=True
    )
    item_index: Mapped[int | None] = mapped_column(Integer)
    metric_type: Mapped[str | None] = mapped_column(String(128))
    error_code: Mapped[str] = mapped_column(String(64))
    safe_detail: Mapped[str] = mapped_column(String(500))


class HealthSample(Base):
    __tablename__ = "health_samples"
    __table_args__ = (
        UniqueConstraint("user_id", "fingerprint", name="uq_sample_user_fingerprint"),
        UniqueConstraint(
            "user_id",
            "source_type",
            "source_identifier",
            "external_sample_id",
            name="uq_sample_external_identity",
        ),
        CheckConstraint("value >= 0", name="ck_sample_non_negative"),
        Index("ix_samples_user_local_metric", "user_id", "local_date", "metric_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    import_batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("import_batches.id"), index=True)
    external_sample_id: Mapped[str | None] = mapped_column(String(255))
    fingerprint: Mapped[str] = mapped_column(String(64))
    source_type: Mapped[str] = mapped_column(String(64))
    source_name: Mapped[str | None] = mapped_column(String(190))
    source_identifier: Mapped[str] = mapped_column(String(255), default="unknown")
    metric_type: Mapped[str] = mapped_column(String(64), index=True)
    value: Mapped[Decimal] = mapped_column(Numeric(20, 6))
    unit: Mapped[str] = mapped_column(String(32))
    original_value: Mapped[Decimal] = mapped_column(Numeric(24, 12))
    original_unit: Mapped[str] = mapped_column(String(64))
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    local_date: Mapped[date] = mapped_column(Date, index=True)
    timezone: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class UserAchievement(Base):
    __tablename__ = "user_achievements"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "achievement_key",
            name="uq_user_achievement_key",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    achievement_key: Mapped[str] = mapped_column(String(64))
    unlocked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TrackingOverride(Base):
    __tablename__ = "tracking_overrides"
    __table_args__ = (UniqueConstraint("user_id", "local_date", name="uq_tracking_override_day"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    local_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RateLimitBucket(Base):
    __tablename__ = "rate_limit_buckets"
    __table_args__ = (
        UniqueConstraint("key_hash", "action", "window_start", name="uq_rate_bucket"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    key_hash: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    count: Mapped[int] = mapped_column(Integer, default=1)

class SecurityAuditEvent(Base):
    __tablename__ = "security_audit_events"
    __table_args__ = (
        Index("ix_security_audit_events_occurred_at", "occurred_at"),
        Index("ix_security_audit_events_event_outcome", "event", "outcome"),
        Index("ix_security_audit_events_actor_user_id", "actor_user_id"),
        Index("ix_security_audit_events_target_user_id", "target_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    event: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))
    auth_method: Mapped[str | None] = mapped_column(String(32))
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", name="fk_security_audit_events_actor_user_id_users", ondelete="SET NULL")
    )
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", name="fk_security_audit_events_target_user_id_users", ondelete="SET NULL")
    )
    actor_ref: Mapped[str | None] = mapped_column(String(16))
    target_ref: Mapped[str | None] = mapped_column(String(16))
    username_snapshot: Mapped[str | None] = mapped_column(String(190))
    request_id: Mapped[str | None] = mapped_column(String(32))
    client_ip: Mapped[str | None] = mapped_column(String(64))
    client_ref: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64))


JsonDict = dict[str, Any]
from app.nutrition.models import (  # noqa: E402,F401
    NutritionConsumptionEvent,
    NutritionDailyProjection,
    NutritionDailyProjectionFact,
    NutritionDailyProjectionLineage,
    NutritionExternalIdentity,
    NutritionExternalIdentityLink,
    NutritionFieldObservation,
    NutritionFoodProfile,
    NutritionFoodSnapshot,
    NutritionIngestionRun,
    NutritionProjectionHead,
    NutritionProvenance,
    NutritionServingObservation,
    NutritionSourceObservation,
    NutritionSourceTombstone,
)
from app.source_priority.models import (  # noqa: E402,F401
    SourcePriorityPolicy,
    SourcePriorityRule,
)
