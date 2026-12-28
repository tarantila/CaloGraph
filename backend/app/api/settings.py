from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.activity import (
    ACTIVE_ENERGY_METRIC,
    ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS,
    ACTIVITY_PROVIDER_SOURCE_TYPES,
    ACTIVITY_SOURCE_TYPES,
    GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
)
from app.analysis_registry import ANALYSIS_REGISTRY, DEFAULT_SUMMARY_ORDER
from app.auth.dependencies import current_user, require_csrf
from app.auth.security import (
    create_api_token,
    hash_session_token,
    revoke_other_user_sessions,
    session_cookie_name,
    verify_password,
)
from app.config import settings
from app.database import get_db
from app.google_health.constants import GOOGLE_HEALTH_REQUIRED_SCOPES
from app.google_health.credentials import resolve_google_health_credentials
from app.models import (
    ApiToken,
    GoogleHealthConnection,
    HealthSample,
    NutritionTarget,
    PasskeyCredential,
    TrackingOverride,
    TrackingQualitySettings,
    User,
    UserAnalysisPreference,
    UserOnboarding,
    UserProfile,
    UserSession,
    UserTotpCredential,
)
from app.problem_types import (
    ACTIVITY_SOURCE_UNAVAILABLE,
    DATA_EXPORT_BUSY,
    INVALID_MFA,
    INVALID_TIMEZONE,
    LAST_TARGET_REQUIRED,
    PROVIDER_SELECTION_NOT_READY,
    TARGET_VERSION_NOT_FOUND,
    VALIDATION_ERROR,
    ProblemHTTPException,
)
from app.provider_preferences import (
    ACTIVITY_ENERGY_DATA_AREA,
    effective_provider_order,
    normalize_data_area,
    validate_provider_preference,
)
from app.schemas import (
    ActivitySourceResponse,
    AnalysisPreferencesResponse,
    AnalysisPreferencesUpdate,
    MfaCodeRequest,
    MfaManagementRequest,
    MfaStatusResponse,
    OnboardingAdvanceRequest,
    OnboardingStatusResponse,
    PasskeyDeleteRequest,
    PasskeyRegistrationCompleteRequest,
    PasskeyRegistrationOptionsRequest,
    PasskeyResponse,
    PersonalProfilePayload,
    PersonalProfileResponse,
    ProfileUpdate,
    ProviderAvailabilityListResponse,
    ProviderPreferenceEntry,
    ProviderPreferenceListResponse,
    ProviderPreferenceResponse,
    ProviderPreferenceUpdate,
    RecoveryCodesResponse,
    TargetInput,
    TargetResponse,
    TokenCreatedResponse,
    TokenCreateRequest,
    TokenResponse,
    TotpSetupRequest,
    TotpSetupResponse,
    TrackingOverrideInput,
    TrackingQualityInput,
    TrackingQualityResponse,
    UserResponse,
    WebAuthnOptionsResponse,
)
from app.security_events import log_security_event, security_context_references, security_reference
from app.services.achievements import unlock_achievement_keys
from app.services.analysis_demo import is_owned_analysis_demo_account
from app.services.data_export import (
    ExportBusy,
    ExportStream,
    export_status_cookie,
    open_user_csv_export,
    open_user_export,
)
from app.services.mfa import (
    MfaSetupError,
    begin_totp_setup,
    confirm_totp_setup,
    consume_mfa_factor,
    disable_totp,
    regenerate_recovery_codes,
    totp_status,
)
from app.services.mfa_crypto import MfaEncryptionError
from app.services.passkeys import (
    PasskeyRegistrationError,
    begin_passkey_registration,
    complete_passkey_registration,
    delete_passkey,
    list_passkeys,
)
from app.services.provider_preferences import (
    apply_activity_provider_to_current_target,
    provider_availability,
    replace_activity_target_sources,
    resolve_provider_source_type,
)
from app.services.rate_limit import (
    check_rate_limit,
    clear_rate_limit,
    ensure_rate_limit_available,
)
from app.source_priority.compatibility import (
    ProviderPreferenceSnapshot,
    list_provider_preferences,
    replace_provider_preferences,
)
from app.source_priority.compatibility import (
    delete_provider_preference as delete_source_priority_preference,
)

router = APIRouter(prefix="/settings", tags=["Einstellungen"])

@router.get(
    "/analysis-preferences",
    response_model=AnalysisPreferencesResponse,
)
def get_analysis_preferences(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> AnalysisPreferencesResponse:
    active_ids = user.active_card_ids if user.active_card_ids is not None else _legacy_active_card_ids(db, user)
    _validate_stored_active_cards(active_ids, user.id)
    return _analysis_preferences_response(active_ids)


_BUILTIN_CARD_IDS = {"weight", "nutrition", "micronutrients", "activity", "meals_today"}
_LEGACY_CARD_ALIASES = {"weight_kg": "weight", "active_energy_kcal": "activity"}


def _legacy_active_card_ids(db: Session, user: User) -> list[str]:
    if (
        not isinstance(user.summary_order, list)
        or len(user.summary_order) != 4
        or not all(isinstance(key, str) for key in user.summary_order)
        or len(set(user.summary_order)) != 4
        or set(user.summary_order) != set(DEFAULT_SUMMARY_ORDER)
    ):
        raise RuntimeError(f"Invalid stored summary_order for user {user.id}")
    result = list(user.summary_order)
    rows = db.scalars(
        select(UserAnalysisPreference)
        .where(UserAnalysisPreference.user_id == user.id)
        .order_by(UserAnalysisPreference.position, UserAnalysisPreference.analysis_key)
    ).all()
    for row in rows:
        key = row.analysis_key
        if key not in _LEGACY_CARD_ALIASES:
            definition = ANALYSIS_REGISTRY.get(key)
            if definition is None or definition["status"] != "available" or not definition["card_capable"]:
                raise RuntimeError(f"Invalid stored analysis preference {key!r} for user {user.id}")
        card_id = _LEGACY_CARD_ALIASES.get(key, key)
        if card_id not in result:
            result.append(card_id)
    return result


def _validate_stored_active_cards(active_ids: object, user_id: UUID) -> None:
    if not isinstance(active_ids, list) or not all(isinstance(key, str) for key in active_ids):
        raise RuntimeError(f"Invalid stored active_card_ids for user {user_id}")
    if len(active_ids) != len(set(active_ids)):
        raise RuntimeError(f"Duplicate stored active_card_ids for user {user_id}")
    for key in active_ids:
        if key in _LEGACY_CARD_ALIASES:
            raise RuntimeError(f"Noncanonical stored active_card_id {key!r} for user {user_id}")
        if key in _BUILTIN_CARD_IDS:
            continue
        definition = ANALYSIS_REGISTRY.get(key)
        if definition is None or definition["status"] != "available" or not definition["card_capable"]:
            raise RuntimeError(f"Invalid stored active_card_id {key!r} for user {user_id}")


def _analysis_preferences_response(active_ids: list[str]) -> AnalysisPreferencesResponse:
    analysis_keys = [
        key for key in active_ids
        if key not in _BUILTIN_CARD_IDS and key not in _LEGACY_CARD_ALIASES
    ]
    builtin_order = [key for key in active_ids if key in {"weight", "nutrition", "micronutrients", "activity"}]
    summary_order = builtin_order + [key for key in DEFAULT_SUMMARY_ORDER if key not in builtin_order]
    return AnalysisPreferencesResponse(
        active_card_ids=active_ids,
        analysis_keys=analysis_keys,
        summary_order=summary_order,
    )


@router.put(
    "/analysis-preferences",
    response_model=AnalysisPreferencesResponse,
)
def put_analysis_preferences(
    payload: AnalysisPreferencesUpdate,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> AnalysisPreferencesResponse:
    canonical = "active_card_ids" in payload.model_fields_set
    if canonical:
        active_ids = payload.active_card_ids
        assert active_ids is not None
        if len(active_ids) != len(set(active_ids)):
            raise HTTPException(status_code=422, detail="Karten-IDs dürfen nicht doppelt sein")
        if sum(key in ANALYSIS_REGISTRY and key not in _LEGACY_CARD_ALIASES for key in active_ids) > 64:
            raise HTTPException(status_code=422, detail="Zu viele Analyse-Schlüssel")
        for key in active_ids:
            if key in _LEGACY_CARD_ALIASES:
                raise HTTPException(status_code=422, detail="Legacy-Analyse-Schlüssel sind nicht kanonisch")
            if key in _BUILTIN_CARD_IDS:
                continue
            definition = ANALYSIS_REGISTRY.get(key)
            if definition is None or definition["status"] != "available" or not definition["card_capable"]:
                raise HTTPException(status_code=422, detail="Analyse ist nicht verfügbar")
    else:
        requested = payload.analysis_keys or []
        if len(requested) != len(set(requested)):
            raise HTTPException(status_code=422, detail="Analyse-Schlüssel dürfen nicht doppelt sein")
        for key in requested:
            definition = ANALYSIS_REGISTRY.get(key)
            if definition is None or definition["status"] != "available" or not definition["card_capable"]:
                raise HTTPException(status_code=422, detail="Analyse ist nicht verfügbar")

    if canonical:
        assert active_ids is not None
        response_projection = _analysis_preferences_response(active_ids)
        if "analysis_keys" in payload.model_fields_set and payload.analysis_keys != response_projection.analysis_keys:
            raise HTTPException(status_code=422, detail="Analyse-Schlüssel stimmen nicht mit active_card_ids überein")
        if "summary_order" in payload.model_fields_set and payload.summary_order != response_projection.summary_order:
            raise HTTPException(status_code=422, detail="Summary-Reihenfolge stimmt nicht mit active_card_ids überein")

    locked_user = db.scalar(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    )
    assert locked_user is not None
    if not canonical:
        active_ids = list(locked_user.active_card_ids) if locked_user.active_card_ids is not None else _legacy_active_card_ids(db, locked_user)
        _validate_stored_active_cards(active_ids, locked_user.id)
        if "analysis_keys" in payload.model_fields_set:
            incoming_metrics = [key for key in (payload.analysis_keys or []) if key not in _LEGACY_CARD_ALIASES]
            metric_slots = [index for index, key in enumerate(active_ids) if key not in _BUILTIN_CARD_IDS]
            rewritten = list(active_ids)
            for index, key in zip(metric_slots, incoming_metrics, strict=False):
                rewritten[index] = key
            rewritten = [key for index, key in enumerate(rewritten) if index not in metric_slots[len(incoming_metrics):]]
            rewritten.extend(incoming_metrics[len(metric_slots):])
            active_ids = rewritten
        if "summary_order" in payload.model_fields_set and payload.summary_order is not None:
            active_slots = [index for index, key in enumerate(active_ids) if key in {"weight", "nutrition", "micronutrients", "activity"}]
            selected = [key for key in payload.summary_order if key in active_ids]
            for index, key in zip(active_slots, selected, strict=False):
                active_ids[index] = key
    assert active_ids is not None
    projection = _analysis_preferences_response(active_ids)
    locked_user.active_card_ids = list(active_ids)
    locked_user.summary_order = list(projection.summary_order)
    db.execute(delete(UserAnalysisPreference).where(UserAnalysisPreference.user_id == user.id))
    db.add_all(
        UserAnalysisPreference(user_id=user.id, analysis_key=key, position=position)
        for position, key in enumerate(projection.analysis_keys)
    )
    db.commit()
    return projection

class ExportStreamingResponse(StreamingResponse):
    def __init__(self, export: ExportStream, **kwargs: Any) -> None:
        self._export = export
        super().__init__(content=export, **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await run_in_threadpool(self._export.close)



def _mfa_management_key(user: User) -> str:
    return f"user:{user.id}"


def _mfa_log_user_key(user: User) -> str:
    return security_reference("user", user.id)


def _verify_management_password(
    db: Session,
    user: User,
    password: str,
) -> None:
    key = _mfa_management_key(user)
    ensure_rate_limit_available(
        db,
        "mfa-management-password",
        key,
        settings.password_change_rate_limit,
        settings.password_change_rate_limit_window_seconds,
    )
    if verify_password(user.password_hash, password):
        clear_rate_limit(db, "mfa-management-password", key)
        return
    check_rate_limit(
        db,
        "mfa-management-password",
        key,
        settings.password_change_rate_limit,
        settings.password_change_rate_limit_window_seconds,
    )
    raise HTTPException(status_code=400, detail="Aktuelles Passwort ist falsch")


def _record_mfa_management_failure(db: Session, user: User) -> None:
    check_rate_limit(
        db,
        "mfa-management-factor",
        _mfa_management_key(user),
        settings.password_change_rate_limit,
        settings.password_change_rate_limit_window_seconds,
    )


def _ensure_mfa_management_factor_available(db: Session, user: User) -> None:
    ensure_rate_limit_available(
        db,
        "mfa-management-factor",
        _mfa_management_key(user),
        settings.password_change_rate_limit,
        settings.password_change_rate_limit_window_seconds,
    )


def _clear_mfa_management_factor_limit(db: Session, user: User) -> None:
    clear_rate_limit(db, "mfa-management-factor", _mfa_management_key(user))


def _preserve_only_current_session(
    request: Request,
    db: Session,
    user: User,
) -> None:
    raw_session = request.cookies.get(session_cookie_name(), "")
    revoke_other_user_sessions(
        db,
        user.id,
        hash_session_token(raw_session),
    )


def _current_session_id(request: Request, db: Session) -> UUID:
    raw_session = request.cookies.get(session_cookie_name(), "")
    session_id = db.scalar(
        select(UserSession.id).where(UserSession.token_hash == hash_session_token(raw_session))
    )
    if session_id is None:
        raise HTTPException(status_code=401, detail="Sitzung ungültig")
    return session_id


def _verify_management_second_factor_if_enabled(
    db: Session,
    user: User,
    code: str | None,
) -> None:
    credential = db.scalar(
        select(UserTotpCredential)
        .where(
            UserTotpCredential.user_id == user.id,
            UserTotpCredential.enabled_at.is_not(None),
        )
        .with_for_update()
    )
    if credential is None:
        return
    _ensure_mfa_management_factor_available(db, user)
    if not code or not consume_mfa_factor(db, credential, code):
        _record_mfa_management_failure(db, user)
        db.rollback()
        raise ProblemHTTPException(
            status_code=400,
            detail="MFA-Code ist ungültig",
            problem_type=INVALID_MFA,
        )
    db.commit()
    _clear_mfa_management_factor_limit(db, user)


@router.get("/export")
def export_user_data(
    download_id: UUID | None = Query(default=None),
    user: User = Depends(current_user),
) -> StreamingResponse:
    request_id, client_ref = security_context_references()
    try:
        export = open_user_export(
            user.id,
            request_id=request_id,
            client_ref=client_ref,
        )
    except ExportBusy as exc:
        headers = {"Retry-After": "30"}
        if download_id is not None:
            headers["Set-Cookie"] = export_status_cookie(
                download_id,
                "busy",
                secure=settings.cookie_secure,
            )
        raise ProblemHTTPException(
            status_code=429,
            detail="Ein anderer Datenexport läuft bereits. Bitte versuche es in Kürze erneut.",
            problem_type=DATA_EXPORT_BUSY,
            headers=headers,
        ) from exc
    filename = f"calograph-data-export-{datetime.now(UTC).date().isoformat()}.zip"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Accel-Buffering": "no",
    }
    if download_id is not None:
        headers["Set-Cookie"] = export_status_cookie(
            download_id,
            "accepted",
            secure=settings.cookie_secure,
        )
    try:
        return ExportStreamingResponse(export, media_type="application/zip", headers=headers)
    except BaseException:
        export.close()
        raise

@router.get("/csv-export")
def export_user_csv(
    download_id: UUID | None = Query(default=None),
    user: User = Depends(current_user),
) -> StreamingResponse:
    request_id, client_ref = security_context_references()
    try:
        export = open_user_csv_export(
            user.id,
            request_id=request_id,
            client_ref=client_ref,
        )
    except ExportBusy as exc:
        headers = {"Retry-After": "30"}
        if download_id is not None:
            headers["Set-Cookie"] = export_status_cookie(
                download_id,
                "busy",
                secure=settings.cookie_secure,
            )
        raise ProblemHTTPException(
            status_code=429,
            detail="Ein anderer Datenexport läuft bereits. Bitte versuche es in Kürze erneut.",
            problem_type=DATA_EXPORT_BUSY,
            headers=headers,
        ) from exc
    filename = f"calograph-csv-export-{datetime.now(UTC).date().isoformat()}.zip"
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Accel-Buffering": "no",
    }
    if download_id is not None:
        headers["Set-Cookie"] = export_status_cookie(
            download_id,
            "accepted",
            secure=settings.cookie_secure,
        )
    try:
        return ExportStreamingResponse(export, media_type="application/zip", headers=headers)
    except BaseException:
        export.close()
        raise


_ONBOARDING_STEPS = ("personal", "targets", "security", "completed")
_ONBOARDING_NEXT_STEP = {
    "personal": "targets",
    "targets": "security",
    "security": "completed",
}


def _onboarding_status(db: Session, user_id: UUID) -> OnboardingStatusResponse:
    onboarding = db.get(UserOnboarding, user_id)
    has_target = db.scalar(
        select(NutritionTarget.id).where(NutritionTarget.user_id == user_id).limit(1)
    ) is not None
    if onboarding is None:
        return OnboardingStatusResponse(
            mode="legacy",
            required=not has_target,
            completed=has_target,
            current_step="completed" if has_target else "targets",
        )
    current_step = onboarding.current_step
    return OnboardingStatusResponse(
        mode="full",
        required=current_step != "completed",
        completed=current_step == "completed",
        current_step=current_step,
    )


@router.get("/onboarding", response_model=OnboardingStatusResponse)
def onboarding_status(
    user: User = Depends(current_user), db: Session = Depends(get_db)
) -> OnboardingStatusResponse:
    return _onboarding_status(db, user.id)


@router.post("/onboarding/advance", response_model=OnboardingStatusResponse)
def advance_onboarding(
    payload: OnboardingAdvanceRequest,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> OnboardingStatusResponse:
    onboarding = db.scalar(
        select(UserOnboarding)
        .where(UserOnboarding.user_id == user.id)
        .with_for_update()
    )
    if onboarding is None:
        status = _onboarding_status(db, user.id)
        if payload.expected_step == "targets" and status.completed:
            return status
        raise HTTPException(
            status_code=409,
            detail="Für dieses Legacy-Konto ist kein Onboarding-Schritt verfügbar",
        )

    current = onboarding.current_step
    if current == "completed":
        if payload.expected_step == "security":
            return _onboarding_status(db, user.id)
        if payload.expected_step != "completed":
            raise HTTPException(status_code=409, detail="Onboarding-Schritt ist veraltet")
        return _onboarding_status(db, user.id)

    next_step = _ONBOARDING_NEXT_STEP[current]
    # A retry of a request that committed immediately before a lost response is
    # safe: the row is already at the adjacent step.
    if payload.expected_step == current:
        if current == "targets":
            has_target = db.scalar(
                select(NutritionTarget.id)
                .where(NutritionTarget.user_id == user.id)
                .limit(1)
            ) is not None
            if not has_target:
                raise HTTPException(status_code=422, detail="Ziel muss zuerst angelegt werden")
        onboarding.current_step = next_step
        if next_step == "completed":
            onboarding.completed_at = datetime.now(UTC)
        db.commit()
        return _onboarding_status(db, user.id)
    previous_step = (
        _ONBOARDING_STEPS[_ONBOARDING_STEPS.index(current) - 1]
        if current != "personal"
        else None
    )
    if payload.expected_step == previous_step:
        return _onboarding_status(db, user.id)
    raise HTTPException(status_code=409, detail="Onboarding-Schritt ist ungültig oder wurde übersprungen")


@router.get("/personal-profile", response_model=PersonalProfileResponse)
def personal_profile(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> PersonalProfileResponse | UserProfile:
    stored_profile = db.get(UserProfile, user.id)
    if stored_profile is None:
        return PersonalProfileResponse()
    return stored_profile


@router.put("/personal-profile", response_model=PersonalProfileResponse)
def update_personal_profile(
    payload: PersonalProfilePayload,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> UserProfile:
    if (
        payload.birth_date is not None
        and payload.birth_date > datetime.now(ZoneInfo(user.timezone)).date()
    ):
        raise ProblemHTTPException(
            status_code=422,
            detail="Geburtsdatum darf nicht in der Zukunft liegen",
            problem_type=VALIDATION_ERROR,
        )
    stored_profile = db.get(UserProfile, user.id)
    if stored_profile is None:
        stored_profile = UserProfile(user_id=user.id)
        db.add(stored_profile)
    values = payload.model_dump()
    if "nutrition_goal" not in payload.model_fields_set:
        values.pop("nutrition_goal")
    for field, value in values.items():
        setattr(stored_profile, field, value)
    db.commit()
    db.refresh(stored_profile)
    return stored_profile


@router.get("/profile", response_model=UserResponse)
def profile(user: User = Depends(current_user)) -> User:
    return user


@router.put("/profile", response_model=UserResponse)
def update_profile(
    payload: ProfileUpdate,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> User:
    if payload.timezone is not None:
        try:
            ZoneInfo(payload.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ProblemHTTPException(
                status_code=422,
                detail="Unbekannte IANA-Zeitzone",
                problem_type=INVALID_TIMEZONE,
            ) from exc
        user.timezone = payload.timezone
    if payload.language is not None:
        user.language = payload.language
    if payload.week_starts_on is not None:
        user.week_starts_on = payload.week_starts_on
    if payload.preferred_weight_unit is not None:
        user.preferred_weight_unit = payload.preferred_weight_unit
    if payload.raw_payload_retention_days is not None:
        user.raw_payload_retention_days = payload.raw_payload_retention_days
    if payload.highlight_over_budget is not None:
        user.highlight_over_budget = payload.highlight_over_budget
    db.commit()
    db.refresh(user)
    return user


def _normalized_provider_preference_list(
    data_area: str,
    payload: ProviderPreferenceUpdate,
) -> tuple[str, tuple[str, ...]]:
    normalized_area = normalize_data_area(data_area)
    raw_provider_keys: tuple[str, ...]
    if payload.provider_key is not None:
        raw_provider_keys = (payload.provider_key,)
    elif payload.providers is not None:
        provider_entries = tuple(payload.providers)
        if provider_entries and all(
            isinstance(item, ProviderPreferenceEntry) and item.priority_rank is not None
            for item in provider_entries
        ):
            provider_entries = tuple(
                sorted(
                    provider_entries,
                    key=lambda item: (
                        item.priority_rank or 0
                        if isinstance(item, ProviderPreferenceEntry)
                        else 0
                    )
                )
            )
        raw_provider_keys = tuple(
            item.provider_key if isinstance(item, ProviderPreferenceEntry) else item
            for item in provider_entries
        )
    else:
        raw_provider_keys = tuple(payload.provider_keys or ())

    normalized_provider_keys = tuple(
        validate_provider_preference(normalized_area, provider_key)[1]
        for provider_key in raw_provider_keys
    )
    if len(normalized_provider_keys) != len(set(normalized_provider_keys)):
        raise ValueError("provider list must not contain duplicates")
    return normalized_area, normalized_provider_keys


@router.get(
    "/provider-preferences",
    response_model=ProviderPreferenceListResponse,
)
def provider_preferences(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> ProviderPreferenceListResponse:
    preferences = list_provider_preferences(db, user.id)
    return ProviderPreferenceListResponse(
        preferences=[ProviderPreferenceResponse.model_validate(item) for item in preferences]
    )


@router.get(
    "/provider-availability/{data_area}",
    response_model=ProviderAvailabilityListResponse,
)
def provider_availability_route(
    data_area: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> ProviderAvailabilityListResponse:
    try:
        availability = provider_availability(db, user_id=user.id, data_area=data_area)
    except ValueError as exc:
        raise ProblemHTTPException(
            status_code=422,
            detail="Unbekannter fachlicher Datenbereich",
            problem_type=VALIDATION_ERROR,
        ) from exc
    return ProviderAvailabilityListResponse(
        data_area=data_area.strip().lower(),
        providers=[
            {
                "provider_key": item.provider_key,
                "available": item.available,
                "status": item.status,
            }
            for item in availability
        ],
    )


@router.put(
    "/provider-preferences/{data_area}",
    response_model=ProviderPreferenceResponse,
)
def update_provider_preference(
    data_area: str,
    payload: ProviderPreferenceUpdate,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> ProviderPreferenceSnapshot:
    try:
        normalized_area, normalized_providers = _normalized_provider_preference_list(
            data_area, payload
        )
    except ValueError as exc:
        raise ProblemHTTPException(
            status_code=422,
            detail="Provider ist für diesen fachlichen Datenbereich nicht zulässig",
            problem_type=VALIDATION_ERROR,
        ) from exc
    preferences = replace_provider_preferences(
        db,
        user_id=user.id,
        data_area=normalized_area,
        provider_keys=normalized_providers,
    )
    if normalized_area == ACTIVITY_ENERGY_DATA_AREA:
        activity_provider_keys = effective_provider_order(
            normalized_area,
            normalized_providers,
            include_missing=False,
        )
        apply_activity_provider_to_current_target(
            db,
            user=user,
            source_types=_activity_priority_chain(
                db,
                user.id,
                ACTIVITY_PROVIDER_SOURCE_TYPES[activity_provider_keys[0]],
                provider_keys=activity_provider_keys,
            ),
        )
    db.commit()
    return preferences[0]


@router.delete("/provider-preferences/{data_area}", status_code=204)
def delete_provider_preference(
    data_area: str,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    try:
        normalized_area = normalize_data_area(data_area)
    except ValueError as exc:
        raise ProblemHTTPException(
            status_code=422,
            detail="Unbekannter fachlicher Datenbereich",
            problem_type=VALIDATION_ERROR,
        ) from exc
    delete_source_priority_preference(db, user_id=user.id, data_area=normalized_area)
    db.commit()


@router.get("/mfa", response_model=MfaStatusResponse)
def mfa_status(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> MfaStatusResponse:
    enabled, pending, remaining = totp_status(db, user.id)
    return MfaStatusResponse(
        totp_enabled=enabled,
        totp_setup_pending=pending,
        recovery_codes_remaining=remaining,
    )


@router.post("/mfa/totp/setup", response_model=TotpSetupResponse)
def setup_totp(
    payload: TotpSetupRequest,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> TotpSetupResponse:
    _verify_management_password(db, user, payload.current_password)
    try:
        setup = begin_totp_setup(db, user)
    except MfaSetupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except MfaEncryptionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    log_security_event(
        "auth.mfa.totp_setup_started",
        actor_ref=_mfa_log_user_key(user),
    )
    return TotpSetupResponse(
        secret=setup.secret,
        provisioning_uri=setup.provisioning_uri,
        qr_svg_data_url=setup.qr_svg_data_url,
    )


@router.post("/mfa/totp/confirm", response_model=RecoveryCodesResponse)
def confirm_totp(
    payload: MfaCodeRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> RecoveryCodesResponse:
    _ensure_mfa_management_factor_available(db, user)
    try:
        recovery_codes = confirm_totp_setup(db, user.id, payload.code)
    except MfaSetupError as exc:
        _record_mfa_management_failure(db, user)
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _clear_mfa_management_factor_limit(db, user)
    _preserve_only_current_session(request, db, user)
    log_security_event(
        "auth.mfa.totp_enabled",
        actor_ref=_mfa_log_user_key(user),
    )
    unlock_achievement_keys(db, user.id, ("double_locked",))
    return RecoveryCodesResponse(recovery_codes=recovery_codes)


@router.post("/mfa/totp/recovery-codes", response_model=RecoveryCodesResponse)
def replace_totp_recovery_codes(
    payload: MfaManagementRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> RecoveryCodesResponse:
    _verify_management_password(db, user, payload.current_password)
    _ensure_mfa_management_factor_available(db, user)
    credential = db.scalar(
        select(UserTotpCredential)
        .where(
            UserTotpCredential.user_id == user.id,
            UserTotpCredential.enabled_at.is_not(None),
        )
        .with_for_update()
    )
    if credential is None or not consume_mfa_factor(db, credential, payload.code):
        db.rollback()
        _record_mfa_management_failure(db, user)
        raise HTTPException(status_code=400, detail="MFA-Code ist ungültig")
    recovery_codes = regenerate_recovery_codes(db, user.id)
    _clear_mfa_management_factor_limit(db, user)
    _preserve_only_current_session(request, db, user)
    log_security_event(
        "auth.mfa.recovery_codes_replaced",
        actor_ref=_mfa_log_user_key(user),
    )
    return RecoveryCodesResponse(recovery_codes=recovery_codes)


@router.delete("/mfa/totp", status_code=204)
def remove_totp(
    payload: MfaManagementRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    _verify_management_password(db, user, payload.current_password)
    _ensure_mfa_management_factor_available(db, user)
    credential = db.scalar(
        select(UserTotpCredential)
        .where(
            UserTotpCredential.user_id == user.id,
            UserTotpCredential.enabled_at.is_not(None),
        )
        .with_for_update()
    )
    if credential is None or not consume_mfa_factor(db, credential, payload.code):
        db.rollback()
        _record_mfa_management_failure(db, user)
        raise HTTPException(status_code=400, detail="MFA-Code ist ungültig")
    disable_totp(db, user.id)
    _clear_mfa_management_factor_limit(db, user)
    _preserve_only_current_session(request, db, user)
    log_security_event(
        "auth.mfa.totp_disabled",
        actor_ref=_mfa_log_user_key(user),
    )


@router.get("/passkeys", response_model=list[PasskeyResponse])
def passkeys(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> list[PasskeyCredential]:
    return list_passkeys(db, user.id)


@router.post("/passkeys/options", response_model=WebAuthnOptionsResponse)
def passkey_registration_options(
    payload: PasskeyRegistrationOptionsRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> WebAuthnOptionsResponse:
    _verify_management_password(db, user, payload.current_password)
    _verify_management_second_factor_if_enabled(db, user, payload.code)
    challenge_id, public_key = begin_passkey_registration(
        db,
        user,
        _current_session_id(request, db),
    )
    log_security_event(
        "auth.passkey.registration_started",
        actor_ref=_mfa_log_user_key(user),
    )
    return WebAuthnOptionsResponse(
        challenge_id=challenge_id,
        public_key=public_key,
    )


@router.post("/passkeys", response_model=PasskeyResponse, status_code=201)
def register_passkey(
    payload: PasskeyRegistrationCompleteRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> PasskeyCredential:
    try:
        passkey = complete_passkey_registration(
            db,
            user,
            _current_session_id(request, db),
            payload.challenge_id,
            payload.label,
            payload.credential,
        )
    except PasskeyRegistrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    _preserve_only_current_session(request, db, user)
    log_security_event(
        "auth.passkey.registered",
        actor_ref=_mfa_log_user_key(user),
        target_ref=security_reference("passkey", passkey.id),
    )
    unlock_achievement_keys(db, user.id, ("password_what_password",))
    return passkey


@router.delete("/passkeys/{passkey_id}", status_code=204)
def remove_passkey(
    passkey_id: UUID,
    payload: PasskeyDeleteRequest,
    request: Request,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    _verify_management_password(db, user, payload.current_password)
    _verify_management_second_factor_if_enabled(db, user, payload.code)
    if not delete_passkey(db, user.id, passkey_id):
        raise HTTPException(status_code=404, detail="Passkey nicht gefunden")
    _preserve_only_current_session(request, db, user)
    log_security_event(
        "auth.passkey.removed",
        actor_ref=_mfa_log_user_key(user),
        target_ref=security_reference("passkey", passkey_id),
    )


@router.get("/targets", response_model=list[TargetResponse])
def targets(
    user: User = Depends(current_user), db: Session = Depends(get_db)
) -> list[NutritionTarget]:
    return list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from.desc())
        )
    )


@router.get("/activity-sources", response_model=list[ActivitySourceResponse])
def activity_sources(
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
) -> list[ActivitySourceResponse]:
    return [
        ActivitySourceResponse(source_type=source_type)
        for source_type in _available_activity_sources(db, user.id)
    ]


def _lock_target_owner(db: Session, user_id: UUID) -> None:
    db.scalar(select(User).where(User.id == user_id).with_for_update())

def _available_activity_sources(db: Session, user_id: UUID) -> list[str]:
    connection = db.scalar(
        select(GoogleHealthConnection).where(GoogleHealthConnection.user_id == user_id)
    )
    try:
        credentials_configured = connection is not None and bool(
            resolve_google_health_credentials(connection)
        )
    except Exception:
        credentials_configured = False
    google_selectable = bool(
        settings.google_health_enabled
        and credentials_configured
        and connection is not None
        and connection.encrypted_refresh_token
        and connection.state == "active"
        and GOOGLE_HEALTH_REQUIRED_SCOPES.issubset(set(connection.granted_scopes or ()))
    )
    statement = select(HealthSample.source_type).where(
        HealthSample.user_id == user_id,
        HealthSample.metric_type == ACTIVE_ENERGY_METRIC,
        HealthSample.source_type.in_(ACTIVITY_SOURCE_TYPES),
    )
    if not google_selectable:
        statement = statement.where(
            HealthSample.source_type != GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
        )
    else:
        assert connection is not None
        statement = statement.where(
            or_(
                HealthSample.source_type != GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
                HealthSample.source_identifier == str(connection.id),
            )
        )
    return list(db.scalars(statement.distinct().order_by(HealthSample.source_type)))


def _activity_provider_source_type(
    db: Session,
    user_id: UUID,
    provider_key: str,
    *,
    fallback: str,
) -> str:
    try:
        return resolve_provider_source_type(
            db,
            user_id=user_id,
            data_area=ACTIVITY_ENERGY_DATA_AREA,
            provider_key=provider_key,
            configured=ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS[provider_key],
            fallback=fallback,
        )
    except ValueError as exc:
        raise ProblemHTTPException(
            status_code=503,
            detail="Aktivitätsprovider ist nicht eindeutig lesbar konfiguriert",
            problem_type=PROVIDER_SELECTION_NOT_READY,
        ) from exc


def _activity_priority_chain(
    db: Session,
    user_id: UUID,
    projection_source_type: str,
    *,
    provider_keys: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    activity_preferences = (
        tuple(
            preference
            for preference in list_provider_preferences(db, user_id)
            if preference.data_area == ACTIVITY_ENERGY_DATA_AREA
        )
        if provider_keys is None
        else ()
    )
    if provider_keys is None and not activity_preferences:
        projection_provider = next(
            (
                provider_key
                for provider_key, source_types in ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS.items()
                if projection_source_type in source_types
            ),
            None,
        )
        fallback_provider_keys = tuple(
            provider_key
            for provider_key in effective_provider_order(ACTIVITY_ENERGY_DATA_AREA, ())
            if provider_key != projection_provider
            and (
                provider_key != "analysis_demo"
                or is_owned_analysis_demo_account(db, user_id)
            )
        )
        if projection_provider is not None:
            _activity_provider_source_type(
                db,
                user_id,
                projection_provider,
                fallback=projection_source_type,
            )
        return (
            projection_source_type,
            *(
                _activity_provider_source_type(
                    db,
                    user_id,
                    fallback_provider_key,
                    fallback=ACTIVITY_PROVIDER_SOURCE_TYPES[fallback_provider_key],
                )
                for fallback_provider_key in fallback_provider_keys
            ),
        )
    effective_provider_keys = effective_provider_order(
        ACTIVITY_ENERGY_DATA_AREA,
        provider_keys
        if provider_keys is not None
        else tuple(preference.provider_key for preference in activity_preferences),
        include_missing=False,
    )
    return tuple(
        _activity_provider_source_type(
            db,
            user_id,
            provider_key,
            fallback=ACTIVITY_PROVIDER_SOURCE_TYPES[provider_key],
        )
        for provider_key in effective_provider_keys
    )


def _validate_activity_source(
    db: Session,
    user: User,
    payload: TargetInput,
    *,
    existing_source: str | None = None,
) -> None:
    if payload.activity_mode != "full":
        return
    source_type = payload.activity_source_type
    if source_type == existing_source:
        return
    if source_type not in _available_activity_sources(db, user.id):
        raise ProblemHTTPException(
            status_code=422,
            detail="Aktivitätsquelle ist nicht verfügbar",
            problem_type=ACTIVITY_SOURCE_UNAVAILABLE,
        )


def _log_activity_target_change(target: NutritionTarget, user: User) -> None:
    details: dict[str, str] = {"activity_mode": target.activity_mode}
    if target.activity_source_type is not None:
        details["activity_source_type"] = target.activity_source_type
    log_security_event(
        "settings.target.activity_configured",
        actor_ref=security_reference("user", user.id),
        target_ref=security_reference("nutrition_target", target.id),
        details=details,
    )


@router.post("/targets", response_model=TargetResponse, status_code=201)
def create_target(
    payload: TargetInput,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> NutritionTarget:
    _lock_target_owner(db, user.id)
    _validate_activity_source(db, user, payload)
    existing = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
        )
    )
    if any(item.valid_from == payload.valid_from for item in existing):
        raise HTTPException(status_code=409, detail="Für dieses Datum besteht bereits ein Ziel")
    later = next((item for item in existing if item.valid_from > payload.valid_from), None)
    previous = next(
        (item for item in reversed(existing) if item.valid_from < payload.valid_from), None
    )
    if previous:
        previous.valid_to = payload.valid_from
    target_values = payload.model_dump()
    activity_sources: tuple[str, ...] = ()
    if payload.activity_mode == "full" and payload.activity_source_type is not None:
        activity_sources = _activity_priority_chain(
            db,
            user.id,
            payload.activity_source_type,
        )
        target_values["activity_source_type"] = activity_sources[0]
    target = NutritionTarget(
        user_id=user.id,
        valid_to=later.valid_from if later else None,
        **target_values,
    )
    db.add(target)
    db.flush()
    if activity_sources:
        replace_activity_target_sources(db, target, activity_sources)
    db.commit()
    db.refresh(target)
    _log_activity_target_change(target, user)
    if len(existing) + 1 >= 2:
        unlock_achievement_keys(db, user.id, ("change_of_plans",))
    return target


@router.put("/targets/{valid_from}", response_model=TargetResponse)
def update_target(
    valid_from: date,
    payload: TargetInput,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> NutritionTarget:
    if payload.valid_from != valid_from:
        raise HTTPException(status_code=422, detail="Datum im Pfad und Inhalt stimmt nicht überein")
    _lock_target_owner(db, user.id)
    target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from == valid_from,
        )
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Budget- und Zielversion nicht gefunden")
    _validate_activity_source(
        db,
        user,
        payload,
        existing_source=target.activity_source_type,
    )
    today = datetime.now(ZoneInfo(user.timezone)).date()
    target_fields = (
        "calories_kcal",
        "maintenance_kcal",
        "target_weight_min_kg",
        "target_weight_max_kg",
        "activity_mode",
        "activity_source_type",
        "protein_g",
        "carbs_g",
        "fat_g",
        "fiber_g",
        "water_ml",
    )
    changes = payload.model_dump(exclude={"valid_from"}, exclude_unset=True)
    activity_changed = (
        changes.get("activity_mode", target.activity_mode) != target.activity_mode
        or changes.get("activity_source_type", target.activity_source_type)
        != target.activity_source_type
    )
    if activity_changed and target.valid_from < today:
        if target.valid_to is not None and today >= target.valid_to:
            raise ProblemHTTPException(
                status_code=409,
                detail="Historische Budgetversionen dürfen nicht nachträglich geändert werden",
                problem_type=VALIDATION_ERROR,
            )
        later = db.scalar(
            select(NutritionTarget.valid_from)
            .where(
                NutritionTarget.user_id == user.id,
                NutritionTarget.valid_from > today,
            )
            .order_by(NutritionTarget.valid_from)
        )
        values = {field: getattr(target, field) for field in target_fields}
        values.update(changes)
        version_activity_sources: tuple[str, ...] = ()
        if values["activity_mode"] == "full" and values["activity_source_type"] is not None:
            version_activity_sources = _activity_priority_chain(
                db,
                user.id,
                values["activity_source_type"],
            )
            values["activity_source_type"] = version_activity_sources[0]
        target.valid_to = today
        version = NutritionTarget(
            user_id=user.id,
            valid_from=today,
            valid_to=later,
            **values,
        )
        db.add(version)
        db.flush()
        replace_activity_target_sources(db, version, version_activity_sources)
        db.commit()
        db.refresh(version)
        _log_activity_target_change(version, user)
        return version
    for field, value in changes.items():
        setattr(target, field, value)
    if activity_changed:
        activity_sources = (
            _activity_priority_chain(db, user.id, target.activity_source_type)
            if target.activity_mode == "full" and target.activity_source_type is not None
            else ()
        )
        replace_activity_target_sources(db, target, activity_sources)
    db.commit()
    db.refresh(target)
    _log_activity_target_change(target, user)
    return target


@router.delete("/targets/{valid_from}", status_code=204)
def delete_target(
    valid_from: date,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    _lock_target_owner(db, user.id)
    targets = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
            .with_for_update()
        )
    )
    target_index = next(
        (index for index, item in enumerate(targets) if item.valid_from == valid_from),
        None,
    )
    if target_index is None:
        raise ProblemHTTPException(
            status_code=404,
            detail="Budget- und Zielversion nicht gefunden",
            problem_type=TARGET_VERSION_NOT_FOUND,
        )
    if len(targets) == 1:
        raise ProblemHTTPException(
            status_code=409,
            detail="Mindestens eine Budget- und Zielversion muss bestehen bleiben",
            problem_type=LAST_TARGET_REQUIRED,
        )
    previous = targets[target_index - 1] if target_index > 0 else None
    successor = targets[target_index + 1] if target_index + 1 < len(targets) else None
    if previous is not None:
        previous.valid_to = successor.valid_from if successor is not None else None
    db.delete(targets[target_index])
    db.commit()


@router.get("/tracking-quality", response_model=TrackingQualityResponse)
def tracking_quality(
    user: User = Depends(current_user), db: Session = Depends(get_db)
) -> TrackingQualitySettings:
    quality = db.get(TrackingQualitySettings, user.id)
    if quality is None:
        quality = TrackingQualitySettings(user_id=user.id)
        db.add(quality)
        db.commit()
        db.refresh(quality)
    return quality


@router.put("/tracking-quality", response_model=TrackingQualityResponse)
def update_tracking_quality(
    payload: TrackingQualityInput,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> TrackingQualitySettings:
    if payload.calories_partial_ratio > payload.calories_full_ratio:
        raise HTTPException(
            status_code=422, detail="Teil-Schwelle darf Voll-Schwelle nicht übersteigen"
        )
    if payload.median_partial_ratio > payload.median_full_ratio:
        raise HTTPException(status_code=422, detail="Median-Teil-Schwelle ist zu hoch")
    if not (
        payload.complete_score > payload.probably_complete_score > payload.probably_incomplete_score
    ):
        raise HTTPException(status_code=422, detail="Status-Punktgrenzen müssen streng absteigen")
    quality = db.get(TrackingQualitySettings, user.id)
    if quality is None:
        quality = TrackingQualitySettings(user_id=user.id)
        db.add(quality)
    for field, value in payload.model_dump().items():
        setattr(quality, field, value)
    db.commit()
    db.refresh(quality)
    return quality


@router.get("/tokens", response_model=list[TokenResponse])
def tokens(user: User = Depends(current_user), db: Session = Depends(get_db)) -> list[ApiToken]:
    return list(
        db.scalars(
            select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at.desc())
        )
    )


@router.post("/tokens", response_model=TokenCreatedResponse, status_code=201)
def new_token(
    payload: TokenCreateRequest,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> TokenCreatedResponse:
    token, raw = create_api_token(db, user, payload.label, payload.expires_at)
    log_security_event(
        "auth.api_token.created",
        actor_ref=security_reference("user", user.id),
        target_ref=security_reference("api_token", token.id),
    )
    return TokenCreatedResponse(
        id=token.id, label=token.label, token=raw, expires_at=token.expires_at
    )


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(
    token_id: UUID, user: User = Depends(require_csrf), db: Session = Depends(get_db)
) -> None:
    token = db.scalar(select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user.id))
    if not token:
        raise HTTPException(status_code=404, detail="Token nicht gefunden")

    token.revoked_at = datetime.now(UTC)
    db.commit()
    log_security_event(
        "auth.api_token.revoked",
        actor_ref=security_reference("user", user.id),
        target_ref=security_reference("api_token", token.id),
    )


@router.put("/tracking/{day}", status_code=204)
def set_tracking_override(
    day: str,
    payload: TrackingOverrideInput,
    user: User = Depends(require_csrf),
    db: Session = Depends(get_db),
) -> None:
    from datetime import date

    try:
        local_day = date.fromisoformat(day)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Ungültiges Datum") from exc
    item = db.scalar(
        select(TrackingOverride).where(
            TrackingOverride.user_id == user.id, TrackingOverride.local_date == local_day
        )
    )
    if item:
        item.status = payload.status
        item.note = payload.note
    else:
        db.add(
            TrackingOverride(
                user_id=user.id, local_date=local_day, status=payload.status, note=payload.note
            )
        )
    db.commit()
