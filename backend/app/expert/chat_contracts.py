"""Closed public contracts for conversations, generation runs and setup."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.ai.connections_contracts import ProviderConnectionView
from app.ai.consents_contracts import AIConsentView
from app.expert.contracts import ExpertContract
from app.expert.preferences_contracts import ExpertPreferencesView

ExpertMode = Literal["chat", "analysis"]
RunState = Literal["queued", "running", "succeeded", "failed", "cancelled", "interrupted"]


class ExpertSetupQuery(ExpertContract):
    mode: ExpertMode = "chat"
    include_attachments: bool = False


class ExpertActiveRun(ExpertContract):
    id: UUID
    conversation_id: UUID
    state: Literal["queued", "running"]


class ExpertSetup(ExpertContract):
    connection: ProviderConnectionView | None
    preferences: ExpertPreferencesView
    consent: AIConsentView | None
    generation_available: bool
    attachments_available: bool = False
    routing_configuration_version: int = Field(default=0, ge=0)
    fallback_candidates: tuple[ExpertFallbackCandidate, ...] = Field(default=(), max_length=20)
    active_run: ExpertActiveRun | None = None


class ExpertFallbackCandidate(ExpertContract):
    connection_id: UUID
    connection_version: int = Field(ge=1)
    provider_kind: str
    model_id: str
    position: int = Field(ge=0, lt=20)
    enabled: bool
    ready: bool
    consent_id: UUID | None


class ConversationPut(ExpertContract):
    mode: ExpertMode


class ConversationView(ExpertContract):
    id: UUID
    mode: ExpertMode
    title: str | None = Field(default=None, max_length=80, repr=False)
    created_at: datetime
    updated_at: datetime


class AttachmentView(ExpertContract):
    id: UUID
    file_name: str
    media_type: Literal["application/pdf", "image/png", "image/jpeg", "image/webp"]
    byte_size: int = Field(ge=1, le=4 * 1024 * 1024)
    created_at: datetime


class ListQuery(ExpertContract):
    limit: int = Field(default=20, ge=1, le=50)
    before_created_at: datetime | None = None
    before_id: UUID | None = None

    @model_validator(mode="after")
    def paired_cursor(self) -> ListQuery:
        if (self.before_created_at is None) != (self.before_id is None):
            raise ValueError("cursor fields must be supplied together")
        if self.before_created_at is not None and self.before_created_at.tzinfo is None:
            raise ValueError("cursor timestamp must include timezone")
        return self


class ListCursor(ExpertContract):
    created_at: datetime
    id: UUID


class ConversationPage(ExpertContract):
    items: tuple[ConversationView, ...] = Field(max_length=50)
    next_before: ListCursor | None


class RunPut(ExpertContract):
    attachment_ids: tuple[UUID, ...] = Field(default=(), max_length=20)
    kind: ExpertMode
    message: str = Field(min_length=1, max_length=8000, repr=False)
    connection_id: UUID
    connection_version: int = Field(ge=1)
    preferences_version: int = Field(ge=1)
    consent_id: UUID
    routing_configuration_version: int | None = Field(default=None, ge=0)

    @field_validator("attachment_ids")
    @classmethod
    def unique_attachments(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        if len(set(value)) != len(value):
            raise ValueError("attachments must be unique")
        return value

    @field_validator("message")
    @classmethod
    def readable_message(cls, value: str) -> str:
        if not value.strip() or any(ord(char) < 32 and char not in "\n\r\t" for char in value):
            raise ValueError("message must contain readable text")
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise ValueError("message must be valid UTF-8") from None
        return value


class AnswerFinding(ExpertContract):
    kind: Literal["observation", "interpretation", "guidance"]
    text: str = Field(min_length=1, max_length=2500, repr=False)
    evidence_ids: tuple[str, ...] = Field(
        max_length=8,
        description=(
            "Use only IDs supplied in CALOGRAPH_CONTEXT evidence_ids or in a "
            "CALOGRAPH_ATTACHMENT:<id> label. Cite an uploaded file as "
            "attachment:<id>. Observations and interpretations require at least "
            "one known evidence ID; never invent or guess IDs."
        ),
    )

    @model_validator(mode="after")
    def grounded_finding(self) -> AnswerFinding:
        if self.kind != "guidance" and not self.evidence_ids:
            raise ValueError("observations and interpretations require evidence")
        return self


class ExpertAnswer(ExpertContract):
    presentation: Literal["sections", "narrative"] = Field(
        default="sections",
        description=(
            "Use narrative for new answers with complete user-facing text. "
            "Sections retains the legacy display of findings."
        ),
    )
    text: str = Field(min_length=1, max_length=4000, repr=False)
    findings: tuple[AnswerFinding, ...] = Field(default=(), max_length=8, repr=False)
    limitations: tuple[str, ...] = Field(default=(), max_length=8)
    follow_up: tuple[str, ...] = Field(
        default=(), max_length=4,
        description="Legacy assistant text retained for historical compatibility; new responses must use an empty list.",
    )
    suggested_messages: tuple[Annotated[str, Field(min_length=1, max_length=500)], ...] = Field(
        default=(), max_length=4,
        description=(
            "Optional user-worded reply choices or questions for the user to edit and send. "
            "Return an empty list when none help; never echo an assistant question verbatim "
            "or invent personal details, unknown values, or health claims."
        ),
    )
    conversation_title: str | None = Field(default=None, max_length=80, repr=False)

    @field_validator("suggested_messages")
    @classmethod
    def readable_suggested_messages(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(value.strip() for value in values)
        if any(
            not value or len(value) > 500
            or any(ord(char) < 32 and char not in "\n\r\t" for char in value)
            for value in normalized
        ):
            raise ValueError("suggested messages must contain readable text")
        return normalized

    @field_validator("conversation_title", mode="before")
    @classmethod
    def normalize_conversation_title(cls, value: object) -> str | None:
        from app.expert.titles import generated_conversation_title

        return generated_conversation_title(value)


class RunView(ExpertContract):
    attachments: tuple[AttachmentView, ...] = Field(default=(), max_length=20, repr=False)
    id: UUID
    conversation_id: UUID
    kind: ExpertMode
    message: str = Field(repr=False)
    state: RunState
    error_code: str | None
    provider_kind: str
    model_id: str
    connection_id: UUID
    connection_version: int
    preferences_version: int
    created_at: datetime
    dispatched_at: datetime | None
    finished_at: datetime | None
    coverage_start: date | None
    coverage_end: date | None
    answer: ExpertAnswer | None = Field(repr=False)
    preview_text: str | None = Field(default=None, max_length=4000, repr=False, description="Provisional response text while the run is active.")
    preview_version: int = Field(default=0, ge=0, description="Monotonic version of the provisional response.")
    provider_attempts: tuple[ExpertProviderAttemptView, ...] = Field(default=(), max_length=20)


class ExpertProviderAttemptView(ExpertContract):
    position: int = Field(ge=0, lt=20)
    connection_id: UUID
    provider_kind: str
    model_id: str
    state: Literal["pending", "dispatching", "succeeded", "failed", "skipped", "interrupted"]
    error_code: str | None
    dispatched_at: datetime | None
    finished_at: datetime | None
    winner: bool


class RunPage(ExpertContract):
    items: tuple[RunView, ...] = Field(max_length=50, repr=False)
    next_before: ListCursor | None


class RunEvent(ExpertContract):
    sequence: int = Field(ge=1, le=3)
    state: RunState
    at: datetime


class RunEvents(ExpertContract):
    run_id: UUID
    events: tuple[RunEvent, ...] = Field(max_length=3)
