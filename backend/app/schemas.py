import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from app.analysis_registry import DEFAULT_SUMMARY_ORDER


class ProblemDetail(BaseModel):
    type: str = "about:blank"
    title: str
    status: int
    detail: str
    request_id: str | None = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=190)
    password: str = Field(min_length=8, max_length=1024)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=8, max_length=1024)
    new_password: str = Field(min_length=1, max_length=1024)


class AdminReauthenticationRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)
    code: str | None = Field(default=None, max_length=64)


class HardDeleteRequest(AdminReauthenticationRequest):
    confirm_username: str = Field(min_length=1, max_length=190)


class AccountRecoveryCompleteRequest(BaseModel):
    recovery_token: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=1, max_length=1024)


class AccountRecoveryIssuedResponse(BaseModel):
    recovery_token: str
    expires_at: datetime


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    language: str
    timezone: str
    week_starts_on: int
    preferred_weight_unit: Literal["kg", "lb"]
    raw_payload_retention_days: int
    highlight_over_budget: bool
    is_admin: bool
    is_active: bool
    deactivated_at: datetime | None



class ProviderPreferenceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_key: str = Field(min_length=1, max_length=64)
    priority_rank: int | None = Field(default=None, ge=1)


class ProviderPreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_key: str | None = Field(default=None, min_length=1, max_length=64)
    providers: list[ProviderPreferenceEntry | str] | None = None
    provider_keys: list[str] | None = None

    @model_validator(mode="after")
    def validate_preference_list(self) -> ProviderPreferenceUpdate:
        forms = sum(
            value is not None
            for value in (self.provider_key, self.providers, self.provider_keys)
        )
        if forms != 1:
            raise ValueError("exactly one provider preference representation is required")
        if self.providers is not None:
            if not self.providers:
                raise ValueError("providers must not be empty")
            entries = [
                item if isinstance(item, ProviderPreferenceEntry) else ProviderPreferenceEntry(provider_key=item)
                for item in self.providers
            ]
            keys = [item.provider_key for item in entries]
            ranks = [item.priority_rank for item in entries]
            if len(keys) != len(set(keys)):
                raise ValueError("provider list must not contain duplicates")
            if any(rank is not None for rank in ranks):
                if any(rank is None for rank in ranks):
                    raise ValueError("all providers must include priority_rank")
                if set(ranks) != set(range(1, len(ranks) + 1)):
                    raise ValueError("priority_rank values must be contiguous")
        elif self.provider_keys is not None:
            if not self.provider_keys:
                raise ValueError("provider_keys must not be empty")
            if len(self.provider_keys) != len(set(self.provider_keys)):
                raise ValueError("provider list must not contain duplicates")
        return self

class ProviderPreferenceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    data_area: str
    provider_key: str


class ProviderPreferenceListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preferences: list[ProviderPreferenceResponse]


class ProviderAvailabilityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_key: str
    available: bool
    status: Literal[
        "available", "disabled", "not_configured", "reauth_required", "no_data", "error"
    ]

class ProviderAvailabilityListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_area: str
    providers: list[ProviderAvailabilityResponse]

class BootstrapStatusResponse(BaseModel):
    setup_required: bool


class BootstrapRequest(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=190,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,189}$",
    )
    password: str = Field(min_length=1, max_length=1024)

class CsrfResponse(BaseModel):
    csrf_token: str


class MfaCodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=64)


class MfaManagementRequest(MfaCodeRequest):
    current_password: str = Field(min_length=8, max_length=1024)


class TotpSetupRequest(BaseModel):
    current_password: str = Field(min_length=8, max_length=1024)


class TotpSetupResponse(BaseModel):
    secret: str
    provisioning_uri: str
    qr_svg_data_url: str


class MfaStatusResponse(BaseModel):
    totp_enabled: bool
    totp_setup_pending: bool
    recovery_codes_remaining: int


class RecoveryCodesResponse(BaseModel):
    recovery_codes: list[str]


WebAuthnTransport = Literal["usb", "nfc", "ble", "smart-card", "hybrid", "internal"]


class WebAuthnAttestationResponseInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    client_data_json: str = Field(alias="clientDataJSON", min_length=1, max_length=16_384)
    attestation_object: str = Field(
        alias="attestationObject",
        min_length=1,
        max_length=2 * 1024 * 1024,
    )
    transports: list[WebAuthnTransport] = Field(default_factory=list, max_length=10)


class WebAuthnAssertionResponseInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    client_data_json: str = Field(alias="clientDataJSON", min_length=1, max_length=16_384)
    authenticator_data: str = Field(
        alias="authenticatorData",
        min_length=1,
        max_length=16_384,
    )
    signature: str = Field(min_length=1, max_length=16_384)
    user_handle: str | None = Field(
        default=None,
        alias="userHandle",
        max_length=2_048,
    )


class WebAuthnRegistrationCredentialInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=2_048, pattern=r"^[A-Za-z0-9_-]+$")
    raw_id: str = Field(
        alias="rawId",
        min_length=1,
        max_length=2_048,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    response: WebAuthnAttestationResponseInput
    authenticator_attachment: Literal["platform", "cross-platform"] | None = Field(
        default=None,
        alias="authenticatorAttachment",
    )
    client_extension_results: dict[str, object] = Field(
        default_factory=dict,
        alias="clientExtensionResults",
        max_length=20,
    )
    type: Literal["public-key"]


class WebAuthnAuthenticationCredentialInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=2_048, pattern=r"^[A-Za-z0-9_-]+$")
    raw_id: str = Field(
        alias="rawId",
        min_length=1,
        max_length=2_048,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    response: WebAuthnAssertionResponseInput
    authenticator_attachment: Literal["platform", "cross-platform"] | None = Field(
        default=None,
        alias="authenticatorAttachment",
    )
    client_extension_results: dict[str, object] = Field(
        default_factory=dict,
        alias="clientExtensionResults",
        max_length=20,
    )
    type: Literal["public-key"]


class PasskeyRegistrationOptionsRequest(BaseModel):
    current_password: str = Field(min_length=8, max_length=1024)
    code: str | None = Field(default=None, min_length=6, max_length=64)


class PasskeyRegistrationCompleteRequest(BaseModel):
    challenge_id: uuid.UUID
    label: str = Field(min_length=1, max_length=100)
    credential: WebAuthnRegistrationCredentialInput


class PasskeyAuthenticationCompleteRequest(BaseModel):
    challenge_id: uuid.UUID
    credential: WebAuthnAuthenticationCredentialInput


class PasskeyDeleteRequest(BaseModel):
    current_password: str = Field(min_length=8, max_length=1024)
    code: str | None = Field(default=None, min_length=6, max_length=64)


class WebAuthnOptionsResponse(BaseModel):
    challenge_id: uuid.UUID
    public_key: dict[str, Any]


class PasskeyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str
    device_type: str
    backed_up: bool
    created_at: datetime
    last_used_at: datetime | None


class RegistrationRequest(BaseModel):
    username: str = Field(
        min_length=1,
        max_length=190,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,189}$",
    )
    password: str = Field(min_length=1, max_length=1024)

class InvitationExchangeRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)


class InvitationStateResponse(BaseModel):
    valid: bool


class InvitationCreateRequest(BaseModel):
    expires_in_days: int = Field(default=7, ge=1, le=7)


class InvitationCreatedResponse(BaseModel):
    id: uuid.UUID
    invitation_url: str
    expires_at: datetime


class InvitationResponse(BaseModel):
    id: uuid.UUID
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None
    revoked_at: datetime | None


class ImportSummary(BaseModel):
    batch_id: uuid.UUID | None = None
    status: str
    received: int
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    unknown_types: list[str] = Field(default_factory=list)


class ImportBatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_type: str
    client_identifier: str | None
    status: str
    started_at: datetime
    finished_at: datetime | None
    received: int
    inserted: int
    updated: int
    skipped: int
    failed: int
    unknown_types: list[str]
    error_message: str | None


class ImportErrorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    item_index: int | None
    metric_type: str | None
    error_code: str
    safe_detail: str


class ImportBatchDetailResponse(ImportBatchResponse):
    errors: list[ImportErrorResponse] = Field(default_factory=list)


class YazioHistoricalSyncResponse(BaseModel):
    state: Literal["idle", "pending", "running", "completed", "failed"]
    start_date: date | None = None
    end_date: date | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    last_error: str | None = None


class YazioStatusResponse(BaseModel):
    available: bool = True
    configured: bool
    scheduler_enabled: bool
    sync_enabled: bool
    sync_interval_minutes: int | None = None
    sync_days: int | None = None
    sync_interval_override_minutes: int | None = None
    sync_days_override: int | None = None
    historical_sync: YazioHistoricalSyncResponse | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    next_sync_at: datetime | None = None
    last_error: str | None = None


class YazioConnectionInput(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    interval_hours: int | None = Field(default=None, ge=1, le=168)
    sync_days: int | None = Field(default=None, ge=1, le=366)
    from_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def date_range_is_complete(self) -> YazioConnectionInput:
        if (self.from_date is None) != (self.end_date is None):
            raise ValueError("Von- und Bis-Datum müssen zusammen angegeben werden.")
        if (
            self.from_date is not None
            and self.end_date is not None
            and self.from_date > self.end_date
        ):
            raise ValueError("Das Von-Datum darf nicht nach dem Bis-Datum liegen.")
        return self


class YazioHistoricalRangeInput(BaseModel):
    from_date: date
    end_date: date

    @model_validator(mode="after")
    def dates_are_ordered(self) -> YazioHistoricalRangeInput:
        if self.from_date > self.end_date:
            raise ValueError("Das Von-Datum darf nicht nach dem Bis-Datum liegen.")
        return self


class TokenCreateRequest(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    expires_at: datetime | None = None


class TokenCreatedResponse(BaseModel):
    id: uuid.UUID
    label: str
    token: str
    expires_at: datetime | None


class TokenResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str
    token_prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class TargetInput(BaseModel):
    valid_from: date
    calories_kcal: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    maintenance_kcal: Decimal | None = Field(
        default=None, gt=0, max_digits=12, decimal_places=3
    )
    target_weight_min_kg: Decimal | None = Field(
        default=None, gt=0, le=1000, max_digits=7, decimal_places=3
    )
    target_weight_max_kg: Decimal | None = Field(
        default=None, gt=0, le=1000, max_digits=7, decimal_places=3
    )
    activity_mode: Literal["off", "full"] = "off"
    activity_source_type: Literal[
        "google_health_activity_v4",
        "yazio_export_v1",
        "apple_health_xml",
        "health_auto_export_v2",
    ] | None = None
    protein_g: Decimal = Field(ge=0, max_digits=12, decimal_places=3)
    carbs_g: Decimal | None = Field(default=None, ge=0)
    fat_g: Decimal | None = Field(default=None, ge=0)
    fiber_g: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def target_weight_range_is_valid(self) -> TargetInput:
        minimum = self.target_weight_min_kg
        maximum = self.target_weight_max_kg
        if (minimum is None) != (maximum is None):
            raise ValueError("Das Zielgewicht muss als vollständiger Bereich angegeben werden")
        if minimum is not None and maximum is not None:
            if not minimum.is_finite() or not maximum.is_finite():
                raise ValueError("Das Zielgewicht muss endlich sein")
            if minimum <= 0 or maximum <= 0:
                raise ValueError("Das Zielgewicht muss positiv sein")
            if minimum > maximum:
                raise ValueError("Das minimale Zielgewicht darf nicht über dem maximalen liegen")
            if maximum > 1000:
                raise ValueError("Das Zielgewicht darf höchstens 1000 kg betragen")
        if self.activity_mode == "off" and self.activity_source_type is not None:
            raise ValueError("Im deaktivierten Modus darf keine Aktivitätsquelle gesetzt sein")
        if self.activity_mode == "full" and self.activity_source_type is None:
            raise ValueError("Für Aktivitätskalorien muss eine Quelle ausgewählt werden")
        return self


class TargetResponse(TargetInput):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    valid_to: date | None


Gender = Literal["female", "male", "non_binary", "other", "prefer_not_to_say"]
DietType = Literal[
    "no_special_diet",
    "vegetarian",
    "vegan",
    "pescetarian",
    "other",
    "prefer_not_to_say",
]
NutritionGoal = Literal[
    "lose_weight", "maintain_weight", "gain_weight", "build_muscle", "balanced_nutrition",
]


class PersonalProfilePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=120)
    gender: Gender | None = None
    birth_date: date | None = None
    height_cm: Decimal | None = Field(
        default=None, gt=0, le=300, max_digits=5, decimal_places=2
    )
    diet_type: DietType | None = None
    nutrition_goal: NutritionGoal | None = None
    health_notes: str | None = Field(default=None, max_length=4000)
    intolerances: str | None = Field(default=None, max_length=2000)

    @field_validator("display_name", "health_notes", "intolerances", mode="before")
    @classmethod
    def normalize_optional_text(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            normalized = value.strip()
            return normalized or None
        return value


class PersonalProfileResponse(PersonalProfilePayload):
    model_config = ConfigDict(from_attributes=True)


class ProfileUpdate(BaseModel):
    language: Literal["de", "en"] | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    week_starts_on: int | None = Field(default=None, ge=0, le=6)
    preferred_weight_unit: Literal["kg", "lb"] | None = None
    raw_payload_retention_days: int | None = Field(default=None, ge=0, le=3650)
    highlight_over_budget: bool | None = None


OnboardingStep = Literal["personal", "targets", "security", "completed"]


class OnboardingAdvanceRequest(BaseModel):
    expected_step: OnboardingStep = Field(
        validation_alias=AliasChoices("expected_step", "current_step", "step")
    )

class OnboardingStatusResponse(BaseModel):
    mode: Literal["legacy", "full"]
    required: bool
    completed: bool
    current_step: OnboardingStep


class TrackingQualityInput(BaseModel):
    calories_full_ratio: Decimal = Field(gt=0, le=2)
    calories_partial_ratio: Decimal = Field(gt=0, le=2)
    median_full_ratio: Decimal = Field(gt=0, le=2)
    median_partial_ratio: Decimal = Field(gt=0, le=2)
    complete_score: int = Field(ge=1, le=8)
    probably_complete_score: int = Field(ge=1, le=8)
    probably_incomplete_score: int = Field(ge=1, le=8)


class TrackingQualityResponse(TrackingQualityInput):
    model_config = ConfigDict(from_attributes=True)


TrackingStatus = Literal[
    "complete", "probably_complete", "probably_incomplete", "incomplete", "no_data"
]


class TrackingOverrideInput(BaseModel):
    status: TrackingStatus
    note: str | None = Field(default=None, max_length=500)


ActivityDataStatus = Literal["disabled", "disabled_with_data", "missing", "credited"]


class DailyPoint(BaseModel):
    date: date
    calories_kcal: Decimal | None
    target_kcal: Decimal | None
    maintenance_kcal: Decimal | None
    deviation_kcal: Decimal | None
    activity_mode: Literal["off", "full"] | None
    activity_source_type: str | None
    active_energy_kcal: Decimal | None
    activity_credit_kcal: Decimal
    activity_data_status: ActivityDataStatus
    effective_budget_kcal: Decimal | None
    effective_maintenance_kcal: Decimal | None
    effective_deviation_kcal: Decimal | None
    protein_g: Decimal | None
    carbs_g: Decimal | None
    fat_g: Decimal | None
    tracking_status: TrackingStatus
    tracking_score: int
    tracking_reasons: list[str]
class WeightPoint(BaseModel):
    date: date
    weight_kg: float


class WeightSelectedProviderResponse(BaseModel):
    provider_key: str


class WeightSummaryResponse(BaseModel):
    measurement_count: int
    latest: WeightPoint | None
    change_kg: float | None
    average_kg: float | None
    minimum_kg: float | None
    maximum_kg: float | None


class ReaderPeriodCapabilities(BaseModel):
    supports_all_data: bool
    all_data_start_date: date | None = None


class WeightResponse(BaseModel):
    start_date: date
    end_date: date
    selected_provider: WeightSelectedProviderResponse | None
    points: list[WeightPoint]
    summary: WeightSummaryResponse
    period_capabilities: ReaderPeriodCapabilities = Field(
        default_factory=lambda: ReaderPeriodCapabilities(supports_all_data=False),
    )


class MicronutrientSelectedProviderResponse(BaseModel):
    provider_key: str
    latest_evidence_observed_at: datetime | None


class MicronutrientProviderMetadataResponse(BaseModel):
    provider_key: str
    latest_evidence_observed_at: datetime


class MicronutrientAvailableSourceResponse(BaseModel):
    source_type: str
    last_updated_at: datetime | None


class MicronutrientNutrientResponse(BaseModel):
    id: str
    metric_type: str
    label: str
    category: Literal["vitamin", "mineral"]
    unit: Literal["mg", "ug"]
    eu_nrv: float | None
    total: float | None
    average_daily: float | None
    days_with_value: int
    coverage_ratio: float
    percent_of_nrv: float | None
    status: Literal["no_data", "insufficient_data", "below_orientation", "covered"]


class MicronutrientDefinitionResponse(BaseModel):
    reference: str
    average: str
    coverage_threshold: float
    orientation_threshold_percent: int


class MicronutrientResponse(BaseModel):
    start_date: date
    end_date: date
    source: str | None
    recorded_days: int
    nutrients: list[MicronutrientNutrientResponse]
    last_updated_at: datetime | None
    available_sources: list[MicronutrientAvailableSourceResponse]
    definition: MicronutrientDefinitionResponse
    selected_provider: MicronutrientSelectedProviderResponse | None = None
    providers: list[MicronutrientProviderMetadataResponse] | None = None
    period_capabilities: ReaderPeriodCapabilities = Field(
        default_factory=lambda: ReaderPeriodCapabilities(supports_all_data=False),
    )


class AnalysisSelectedProviderResponse(BaseModel):
    provider_key: str


class AnalysisMicronutrientContributorResponse(BaseModel):
    provider_key: str
    days_with_data: int


class AnalysisMicronutrientMetricResponse(BaseModel):
    metric_key: str
    label: str
    category: Literal["vitamin", "mineral"]
    unit: Literal["mg", "ug"]
    eu_nrv: Decimal | None
    total: Decimal | None
    days_with_data: int
    contributors: list[AnalysisMicronutrientContributorResponse]

    @field_serializer("eu_nrv", "total", when_used="json")
    def serialize_measurement(self, value: Decimal | None) -> float | None:
        return float(value) if value is not None else None


class AnalysisMicronutrientDayResponse(BaseModel):
    date: date
    provider_key: str | None
    value: Decimal | None

    @field_serializer("value", when_used="json")
    def serialize_measurement(self, value: Decimal | None) -> float | None:
        return float(value) if value is not None else None


class AnalysisMicronutrientResponse(BaseModel):
    start_date: date
    end_date: date
    selected_provider: AnalysisSelectedProviderResponse
    period_days: int
    metrics: list[AnalysisMicronutrientMetricResponse]
    series: list[AnalysisMicronutrientDayResponse]
    period_capabilities: ReaderPeriodCapabilities = Field(
        default_factory=lambda: ReaderPeriodCapabilities(supports_all_data=False),
    )


class AnalysisNutritionMealResponse(BaseModel):
    event_id: uuid.UUID
    local_date: date
    serving_amount: Decimal | None
    serving_unit: str | None
    provider_key: str
    local_time: str | None
    meal_type: str | None
    display_name: str
    dietary_energy_kcal: Decimal | None
    protein_g: Decimal | None
    carbohydrates_g: Decimal | None
    fat_g: Decimal | None
    fiber_g: Decimal | None
    sugar_g: Decimal | None
    saturated_fat_g: Decimal | None

    @field_serializer(
        "serving_amount", "dietary_energy_kcal", "protein_g", "carbohydrates_g", "fat_g",
        "fiber_g", "sugar_g", "saturated_fat_g", when_used="json"
    )
    def serialize_measurement(self, value: Decimal | None) -> float | None:
        return float(value) if value is not None else None


class AnalysisNutritionDayResponse(BaseModel):
    date: date
    provider_key: str | None
    dietary_energy_kcal: Decimal | None
    protein_g: Decimal | None
    carbohydrates_g: Decimal | None
    fat_g: Decimal | None
    fiber_g: Decimal | None
    sugar_g: Decimal | None
    saturated_fat_g: Decimal | None
    meals: list[AnalysisNutritionMealResponse]

    @field_serializer(
        "dietary_energy_kcal", "protein_g", "carbohydrates_g", "fat_g",
        "fiber_g", "sugar_g", "saturated_fat_g", when_used="json"
    )
    def serialize_measurement(self, value: Decimal | None) -> float | None:
        return float(value) if value is not None else None


class AnalysisNutritionResponse(BaseModel):
    start_date: date
    end_date: date
    selected_provider: AnalysisSelectedProviderResponse
    period_days: int
    days: list[AnalysisNutritionDayResponse]
    period_capabilities: ReaderPeriodCapabilities = Field(
        default_factory=lambda: ReaderPeriodCapabilities(supports_all_data=False),
    )


class AnalysisPeriodCapability(BaseModel):
    min_days: int
    max_days: int
    custom_range: bool


class AnalysisRegistryEntryResponse(BaseModel):
    analysis_key: str
    category_key: str
    domain_key: str
    status: Literal["available", "coming_soon"]
    card_capable: bool
    detail_capable: bool
    reader_key: str | None
    period_capability: AnalysisPeriodCapability | None


class AnalysisRegistryResponse(BaseModel):
    analyses: list[AnalysisRegistryEntryResponse]


class AnalysisPreferencesUpdate(BaseModel):
    active_card_ids: list[str] | None = Field(default=None, max_length=69)
    analysis_keys: list[str] | None = Field(default=None, max_length=64)
    summary_order: list[str] | None = Field(default=None, min_length=4, max_length=4)

    @field_validator("analysis_keys", "summary_order", mode="before")
    @classmethod
    def reject_null_legacy_fields(cls, value: object) -> object:
        if value is None:
            raise ValueError("Präferenzfeld darf nicht null sein")
        return value

    @field_validator("summary_order")
    @classmethod
    def validate_summary_order(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and set(value) != set(DEFAULT_SUMMARY_ORDER):
            raise ValueError("Summary-Reihenfolge muss alle vier Zusammenfassungen enthalten")
        return value

    @model_validator(mode="after")
    def validate_preference_fields(self) -> AnalysisPreferencesUpdate:
        if "active_card_ids" in self.model_fields_set:
            if self.active_card_ids is None:
                raise ValueError("active_card_ids darf nicht null sein")
        elif not ({"analysis_keys", "summary_order"} & self.model_fields_set):
            raise ValueError("Mindestens ein Präferenzfeld muss angegeben werden")
        return self


class AnalysisPreferencesResponse(BaseModel):
    active_card_ids: list[str]
    analysis_keys: list[str]
    summary_order: list[str]


class TargetSettingsResponse(BaseModel):
    targets: list[TargetResponse]




VerificationView = Literal["canonical", "all"]
VerificationProviderKey = Literal["google_health", "yazio", "apple_health", "analysis_demo"]
VerificationActivityProviderKey = Literal["google_health", "yazio", "apple_health", "withings", "analysis_demo"]
VerificationRecordStatus = Literal["available", "no_data", "unavailable"]
VerificationActivitySourceType = Literal[
    "google_health_activity_v4",
    "yazio_export_v1",
    "apple_health_xml",
    "health_auto_export_v2",
    "withings_activity_v2",
    "analysis_demo_offline",
]


class VerificationActivityProviderRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_key: VerificationActivityProviderKey
    status: VerificationRecordStatus
    active_energy_kcal: Decimal | None
    record_count: int = Field(ge=0)
    source_types: list[VerificationActivitySourceType]

    @field_serializer("active_energy_kcal", when_used="json")
    def serialize_active_energy(self, value: Decimal | None) -> float | None:
        return float(value) if value is not None else None


class VerificationActivityDayResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    canonical: VerificationActivityProviderRecord | None
    providers: list[VerificationActivityProviderRecord]


class VerificationActivityResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: date
    end_date: date
    view: VerificationView
    days: list[VerificationActivityDayResponse]
    period_capabilities: ReaderPeriodCapabilities = Field(
        default_factory=lambda: ReaderPeriodCapabilities(supports_all_data=False),
    )


class VerificationNutritionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calories_kcal: float | None
    protein_g: float | None
    carbohydrates_g: float | None
    fat_g: float | None


class VerificationNutritionEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: uuid.UUID
    detail_available: bool

    provider_key: VerificationProviderKey
    local_time: str | None
    meal_type: str | None
    display_name: str
    calories_kcal: float | None
    protein_g: float | None
    carbohydrates_g: float | None
    fat_g: float | None
    serving_amount: float | None
    serving_unit: str | None


class VerificationNutritionProviderGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_key: VerificationProviderKey
    status: VerificationRecordStatus
    record_count: int = Field(ge=0)
    summary: VerificationNutritionSummary
    events: list[VerificationNutritionEvent]


class VerificationNutritionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: date
    view: VerificationView
    canonical: VerificationNutritionProviderGroup | None
    providers: list[VerificationNutritionProviderGroup]


class ActivitySourceResponse(BaseModel):
    source_type: Literal[
        "google_health_activity_v4",
        "yazio_export_v1",
        "apple_health_xml",
        "health_auto_export_v2",
        "withings_activity_v2",
    ]
class AchievementResponse(BaseModel):
    key: str | None = None
    category: str
    kind: str | None = None
    icon: str | None = None
    hidden: bool
    placeholder: bool
    unlocked: bool
    unlocked_at: datetime | None
    progress: int | None
    target: int | None
    sort_order: int


class AchievementListResponse(BaseModel):
    achievements: list[AchievementResponse]


class AchievementReconcileResponse(AchievementListResponse):
    newly_unlocked: list[AchievementResponse]
