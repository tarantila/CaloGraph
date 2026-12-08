from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.activity import (
    ACTIVE_ENERGY_METRIC,
    ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS,
    ACTIVITY_PROVIDER_SOURCE_TYPES,
    GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
)
from app.api import settings as settings_api
from app.config import settings
from app.google_health.constants import GOOGLE_HEALTH_REQUIRED_SCOPES
from app.models import (
    GoogleHealthConnection,
    HealthSample,
    ImportBatch,
    NutritionTarget,
    NutritionTargetActivitySource,
    User,
    UserProviderPreference,
    UserProviderPriority,
    WithingsConnection,
    YazioConnection,
)
from app.nutrition.enums import (
    CoverageState,
    LineageState,
    ObservationKind,
    ObservationRole,
    PresenceState,
    ResolutionState,
)
from app.nutrition.models import (
    NutritionConsumptionEvent,
    NutritionFieldObservation,
    NutritionIngestionRun,
    NutritionSourceObservation,
)
from app.nutrition.resolution.metrics import canonical_unit
from app.provider_preferences import (
    ACTIVITY_ENERGY_DATA_AREA,
    NUTRITION_DATA_AREA,
    SUPPORTED_PROVIDER_KEYS,
    WEIGHT_DATA_AREA,
    effective_provider_order,
    normalize_provider_key,
    validate_provider_preference,
)
from app.services import provider_preferences as provider_preferences_service
from app.services.credential_crypto import encrypt_credential
from app.source_priority import compatibility as source_priority_compatibility
from app.source_priority.contracts import PriorityRuleSpec
from app.weight import (
    GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
    WEIGHT_METRIC,
    WEIGHT_PROVIDER_SOURCE_TYPE_GROUPS,
    WEIGHT_PROVIDER_SOURCE_TYPES,
)
from app.withings.constants import WITHINGS_REQUIRED_SCOPES

PATH = "/api/v1/settings/provider-preferences"
WEIGHT_PATH = "/api/v1/analytics/weight"
AVAILABILITY_PATH = "/api/v1/settings/provider-availability/nutrition"
PASSWORD = "correct-horse-battery-staple"


def _login(client: TestClient) -> str:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": PASSWORD},
    )
    assert response.status_code == 200
    return response.json()["csrf_token"]
def _add_google(db, user, *, state: str = "active") -> GoogleHealthConnection:
    connection = GoogleHealthConnection(
        user_id=user.id,
        client_id="client-id",
        encrypted_client_secret=encrypt_credential("client-secret"),
        encrypted_refresh_token=encrypt_credential("refresh-token"),
        granted_scopes=sorted(GOOGLE_HEALTH_REQUIRED_SCOPES),
        state=state,
    )
    db.add(connection)
    db.commit()
    db.refresh(connection)
    return connection

def _add_withings_connection(db, user) -> WithingsConnection:
    connection = WithingsConnection(
        user_id=user.id,
        client_id="withings-client-id",
        encrypted_client_secret=encrypt_credential("withings-client-secret"),
        withings_user_id="synthetic-user",
        encrypted_access_token=encrypt_credential("withings-access-token"),
        encrypted_refresh_token=encrypt_credential("withings-refresh-token"),
        granted_scopes=sorted(WITHINGS_REQUIRED_SCOPES),
        state="active",
    )
    db.add(connection)
    db.flush()
    return connection


def _add_google_nutrition_evidence(db, user, connection: GoogleHealthConnection) -> None:
    run = NutritionIngestionRun(
        user_id=user.id,
        provider_key="google_health",
        source_instance_id=connection.id,
        connector_variant="availability-test",
        status="completed",
        coverage_state=CoverageState.COMPLETE.value,
    )
    db.add(run)
    db.flush()
    source = NutritionSourceObservation(
        user_id=user.id,
        ingestion_run_id=run.id,
        provider_key="google_health",
        source_instance_id=connection.id,
        connector_variant="availability-test",
        observation_kind=ObservationKind.CONSUMPTION_EVENT.value,
        source_namespace="google_health.nutrition_log",
        source_record_id="availability-test",
        source_revision=1,
        observation_fingerprint=sha256(b"availability-test").hexdigest(),
        local_date=date(2026, 9, 20),
        timezone_source="provider",
        time_confidence="exact",
        presence_state=PresenceState.SUPPLIED.value,
        coverage_state=CoverageState.COMPLETE.value,
        resolution_state=ResolutionState.RESOLVED.value,
        lineage_state=LineageState.CONFIRMED.value,
    )
    db.add(source)
    db.flush()
    db.add(
        NutritionFieldObservation(
            user_id=user.id,
            source_observation_id=source.id,
            provider_field_path="nutrition.iron_mg",
            provider_raw_value_decimal=Decimal("7"),
            provider_raw_unit=canonical_unit("iron_mg"),
            metric_key="iron_mg",
            canonical_value=Decimal("7"),
            canonical_unit=canonical_unit("iron_mg"),
            observation_role=ObservationRole.CANONICAL.value,
            presence_state=PresenceState.SUPPLIED.value,
            coverage_state=CoverageState.COMPLETE.value,
            resolution_state=ResolutionState.RESOLVED.value,
            lineage_state=LineageState.CONFIRMED.value,
        )
    )
    db.add(
        NutritionConsumptionEvent(
            user_id=user.id,
            source_observation_id=source.id,
            provider_key="google_health",
            source_instance_id=connection.id,
            event_kind="simple_product",
            logical_event_key="availability-test",
            revision=1,
            local_date=date(2026, 9, 20),
            amount=Decimal("1"),
            amount_unit="serving",
            presence_state=PresenceState.SUPPLIED.value,
            coverage_state=CoverageState.COMPLETE.value,
            resolution_state=ResolutionState.RESOLVED.value,
            lineage_state=LineageState.CONFIRMED.value,
        )
    )
    db.commit()


def _add_yazio(db, user) -> None:
    db.add(
        YazioConnection(
            user_id=user.id,
            encrypted_email=b"encrypted-email",
            encrypted_password=b"encrypted-password",
            source_identifier="yazio-account",
        )
    )
    db.commit()


def _add_priority_policy(db, user, *rules: PriorityRuleSpec):
    grouped = {}
    for rule in rules:
        grouped.setdefault(rule.data_area, []).append(rule)
    for data_area, area_rules in grouped.items():
        for rule in sorted(area_rules, key=lambda item: item.priority_rank):
            db.add(
                UserProviderPriority(
                    user_id=user.id,
                    data_area=data_area,
                    priority=rule.priority_rank,
                    provider_key=rule.provider_key,
                )
            )
    db.commit()
    return tuple(
        (rule.data_area, rule.provider_key, rule.priority_rank)
        for rule in rules
    )


def _add_sample(
    db,
    user,
    *,
    metric_type: str,
    source_type: str,
    value: Decimal,
    local_date: date,
    source_identifier: str = "test-source",
    start_at: datetime | None = None,
    sample_key: str | None = None,
) -> None:
    batch = ImportBatch(user_id=user.id, source_type=source_type, status="completed")
    db.add(batch)
    db.flush()
    timestamp = start_at or datetime.combine(local_date, datetime.min.time(), tzinfo=UTC)
    sample_suffix = f"-{sample_key}" if sample_key is not None else ""
    db.add(
        HealthSample(
            user_id=user.id,
            import_batch_id=batch.id,
            external_sample_id=f"{source_type}-{metric_type}-{local_date}{sample_suffix}",
            fingerprint=sha256(
                f"{source_type}:{metric_type}:{local_date}:{user.id}:{sample_key or ''}".encode()
            ).hexdigest(),
            source_type=source_type,
            source_identifier=source_identifier,
            metric_type=metric_type,
            value=value,
            unit="kg" if metric_type == "weight_kg" else "kcal",
            original_value=value,
            original_unit="kg" if metric_type == "weight_kg" else "kcal",
            start_at=timestamp,
            end_at=timestamp,
            local_date=local_date,
            timezone="UTC",
        )
    )


def _add_weight_sample(
    db,
    user,
    *,
    source_type: str,
    value: Decimal,
    local_date: date,
    start_at: datetime,
    source_identifier: str,
) -> None:
    batch = ImportBatch(user_id=user.id, source_type=source_type, status="completed")
    db.add(batch)
    db.flush()
    external_id = f"{source_type}-{start_at.isoformat()}"
    db.add(
        HealthSample(
            user_id=user.id,
            import_batch_id=batch.id,
            external_sample_id=external_id,
            fingerprint=f"{external_id}-{user.id}".replace("-", "")[:64],
            source_type=source_type,
            source_identifier=source_identifier,
            metric_type="weight_kg",
            value=value,
            unit="kg",
            original_value=value,
            original_unit="kg",
            start_at=start_at,
            end_at=start_at,
            local_date=local_date,
            timezone="UTC",
        )
    )


def test_provider_preference_domain_accepts_canonical_nutrition_provider() -> None:
    assert NUTRITION_DATA_AREA == "nutrition"
    assert "google_health" in SUPPORTED_PROVIDER_KEYS[NUTRITION_DATA_AREA]
    assert normalize_provider_key(" Google_Health ") == "google_health"

def test_legacy_health_auto_export_preference_canonicalizes_to_apple_health() -> None:
    assert effective_provider_order(
        WEIGHT_DATA_AREA, ("health_auto_export",), include_missing=False
    ) == ("apple_health",)
    assert validate_provider_preference(
        ACTIVITY_ENERGY_DATA_AREA, "health_auto_export"
    ) == (ACTIVITY_ENERGY_DATA_AREA, "apple_health")
    validate_provider_preference(NUTRITION_DATA_AREA, "apple_health")


def test_provider_preference_domain_rejects_unknown_area_or_provider() -> None:
    import pytest

    with pytest.raises(ValueError, match="data area"):
        validate_provider_preference("body_weight", "yazio")
    with pytest.raises(ValueError, match="provider"):
        validate_provider_preference(NUTRITION_DATA_AREA, "withings")


def test_provider_preference_api_requires_authentication(client: TestClient) -> None:
    assert client.get(PATH).status_code == 401
    assert client.get(AVAILABILITY_PATH).status_code == 401


def test_provider_preference_api_reads_writes_and_deletes_user_scoped_value(
    client: TestClient,
    user,
    db,
) -> None:
    _add_yazio(db, user)
    csrf = _login(client)
    assert client.get(PATH).json() == {"preferences": []}

    other = User(username="other", password_hash="not-used", timezone="Europe/Berlin")
    db.add(other)
    db.flush()
    db.add(
        UserProviderPreference(user_id=other.id, data_area="nutrition", provider_key="apple_health")
    )
    db.commit()

    created = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={"provider_key": "yazio"},
    )
    assert created.status_code == 200
    assert created.json() == {"data_area": "nutrition", "provider_key": "yazio"}

    stored = db.scalar(
        select(UserProviderPriority).where(
            UserProviderPriority.user_id == user.id,
            UserProviderPriority.data_area == "nutrition",
        )
    )
    assert stored is not None
    assert (stored.provider_key, stored.priority) == ("yazio", 1)

    listed = client.get(PATH)
    assert listed.status_code == 200
    assert listed.json() == {
        "preferences": [{"data_area": "nutrition", "provider_key": "yazio"}]
    }

    client.delete(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
    )
    db.expire_all()
    assert db.scalar(
        select(UserProviderPriority).where(
            UserProviderPriority.user_id == user.id,
            UserProviderPriority.data_area == "nutrition",
        )
    ) is None
    assert db.get(UserProviderPreference, (other.id, "nutrition")) is not None


def test_provider_preference_write_uses_generic_priority_storage_only(
    db,
    user,
    monkeypatch,
) -> None:
    _add_yazio(db, user)
    original_add = db.add

    def add_without_legacy_mirror(instance, *args, **kwargs):
        if isinstance(instance, UserProviderPreference):
            pytest.fail("provider preference writes must not add legacy rows")
        return original_add(instance, *args, **kwargs)

    monkeypatch.setattr(db, "add", add_without_legacy_mirror)

    snapshot = source_priority_compatibility.set_provider_preference(
        db,
        user_id=user.id,
        data_area="nutrition",
        provider_key="yazio",
    )
    db.commit()

    assert snapshot.provider_key == "yazio"
    assert db.scalar(
        select(UserProviderPriority).where(
            UserProviderPriority.user_id == user.id,
            UserProviderPriority.data_area == "nutrition",
        )
    ) is not None


def test_provider_preference_api_deletes_legacy_only_value(
    client: TestClient,
    user,
    db,
) -> None:
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    csrf = _login(client)

    assert client.get(PATH).json() == {
        "preferences": [{"data_area": "nutrition", "provider_key": "yazio"}]
    }

    deleted = client.delete(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
    )
    assert deleted.status_code == 204
    db.expire_all()
    assert db.get(UserProviderPreference, (user.id, "nutrition")) is None
    assert client.get(PATH).json() == {"preferences": []}


def test_provider_preferences_get_is_grouped_and_keeps_unavailable_persisted_entries(
    client: TestClient,
    user,
    db,
) -> None:
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec("nutrition", None, "yazio", 2),
        PriorityRuleSpec("weight", None, "yazio", 1),
        PriorityRuleSpec("nutrition", None, "google_health", 1),
    )
    _login(client)

    response = client.get(PATH)

    assert response.status_code == 200
    assert response.json() == {
        "preferences": [
            {"data_area": "nutrition", "provider_key": "google_health"},
            {"data_area": "nutrition", "provider_key": "yazio"},
            {"data_area": "weight", "provider_key": "yazio"},
        ]
    }


def test_provider_preference_put_replaces_complete_list_atomically(
    client: TestClient,
    user,
    db,
    monkeypatch,
) -> None:
    _add_yazio(db, user)
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec("nutrition", None, "google_health", 1),
        PriorityRuleSpec("nutrition", None, "yazio", 2),
    )
    other = User(username="other", password_hash="not-used", timezone="Europe/Berlin")
    db.add(other)
    db.flush()
    _add_priority_policy(
        db,
        other,
        PriorityRuleSpec("nutrition", None, "yazio", 1),
    )
    csrf = _login(client)

    missing_csrf = client.put(
        f"{PATH}/nutrition",
        json={
            "providers": [
                {"provider_key": "google_health", "priority_rank": 2},
                {"provider_key": "yazio", "priority_rank": 1},
            ]
        },
    )
    assert missing_csrf.status_code == 403

    replaced = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={
            "providers": [
                {"provider_key": "google_health", "priority_rank": 2},
                {"provider_key": "yazio", "priority_rank": 1},
            ]
        },
    )
    assert replaced.status_code == 200
    assert client.get(PATH).json() == {
        "preferences": [
            {"data_area": "nutrition", "provider_key": "yazio"},
            {"data_area": "nutrition", "provider_key": "google_health"},
        ]
    }
    assert [
        (row.provider_key, row.priority)
        for row in db.scalars(
            select(UserProviderPriority)
            .where(
                UserProviderPriority.user_id == user.id,
                UserProviderPriority.data_area == "nutrition",
            )
            .order_by(UserProviderPriority.priority)
        )
    ] == [("yazio", 1), ("google_health", 2)]

    invalid = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={
            "providers": [
                {"provider_key": "yazio", "priority_rank": 1},
                {"provider_key": "yazio", "priority_rank": 2},
            ]
        },
    )
    assert invalid.status_code == 422
    assert [
        (row.provider_key, row.priority)
        for row in db.scalars(
            select(UserProviderPriority)
            .where(
                UserProviderPriority.user_id == user.id,
                UserProviderPriority.data_area == "nutrition",
            )
            .order_by(UserProviderPriority.priority)
        )
    ] == [("yazio", 1), ("google_health", 2)]
    assert [
        (row.provider_key, row.priority)
        for row in db.scalars(
            select(UserProviderPriority)
            .where(
                UserProviderPriority.user_id == other.id,
                UserProviderPriority.data_area == "nutrition",
            )
        )
    ] == [("yazio", 1)]


def test_provider_priority_replacement_locks_user_row(db, user, monkeypatch) -> None:
    statements = []
    original_scalar = db.scalar

    def scalar(statement, *args, **kwargs):
        statements.append(statement)
        return original_scalar(statement, *args, **kwargs)

    monkeypatch.setattr(db, "scalar", scalar)
    source_priority_compatibility.replace_provider_preferences(
        db,
        user_id=user.id,
        data_area="nutrition",
        provider_keys=("yazio",),
    )
    db.commit()

    assert any(getattr(statement, "_for_update_arg", None) is not None for statement in statements)


def test_provider_preference_delete_removes_all_entries_for_area(
    client: TestClient,
    user,
    db,
) -> None:
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec("nutrition", None, "google_health", 1),
        PriorityRuleSpec("nutrition", None, "yazio", 2),
        PriorityRuleSpec("weight", None, "yazio", 1),
    )
    csrf = _login(client)

    deleted = client.delete(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
    )

    assert deleted.status_code == 204
    assert client.get(PATH).json() == {
        "preferences": [{"data_area": "weight", "provider_key": "yazio"}]
    }


def test_provider_preference_put_rejects_invalid_rank_without_mutation(
    client: TestClient,
    user,
    db,
    monkeypatch,
) -> None:
    _add_yazio(db, user)
    _add_priority_policy(db, user, PriorityRuleSpec("nutrition", None, "yazio", 1))
    csrf = _login(client)

    response = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={
            "providers": [
                {"provider_key": "yazio", "priority_rank": 2},
                {"provider_key": "google_health", "priority_rank": 3},
            ]
        },
    )

    assert response.status_code == 422
    assert client.get(PATH).json() == {
        "preferences": [{"data_area": "nutrition", "provider_key": "yazio"}]
    }


def test_google_availability_is_no_data_for_active_connection_without_evidence(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    _add_google(db, user)
    _login(client)

    response = client.get(AVAILABILITY_PATH)

    assert response.status_code == 200
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": False, "status": "no_data"}


def test_google_availability_is_available_for_active_connection_with_canonical_evidence(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    _add_google_nutrition_evidence(db, user, connection)
    _login(client)

    response = client.get(AVAILABILITY_PATH)

    assert response.status_code == 200
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": True, "status": "available"}


def test_google_availability_accepts_canonical_daily_nutrition_evidence(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    _add_google_nutrition_evidence(db, user, connection)
    source = db.scalar(
        select(NutritionSourceObservation).where(
            NutritionSourceObservation.user_id == user.id,
            NutritionSourceObservation.provider_key == "google_health",
        )
    )
    assert source is not None
    db.execute(
        delete(NutritionFieldObservation).where(
            NutritionFieldObservation.user_id == user.id,
            NutritionFieldObservation.source_observation_id == source.id,
        )
    )
    db.add(
        NutritionFieldObservation(
            user_id=user.id,
            source_observation_id=source.id,
            provider_field_path="nutrition.energy",
            provider_raw_value_decimal=Decimal("500"),
            provider_raw_unit=canonical_unit("dietary_energy_kcal"),
            metric_key="dietary_energy_kcal",
            canonical_value=Decimal("500"),
            canonical_unit=canonical_unit("dietary_energy_kcal"),
            observation_role=ObservationRole.CANONICAL.value,
            presence_state=PresenceState.SUPPLIED.value,
            coverage_state=CoverageState.COMPLETE.value,
            resolution_state=ResolutionState.RESOLVED.value,
            lineage_state=LineageState.CONFIRMED.value,
        )
    )
    db.commit()
    _login(client)

    response = client.get(AVAILABILITY_PATH)

    assert response.status_code == 200
    google = next(
        item
        for item in response.json()["providers"]
        if item["provider_key"] == "google_health"
    )
    assert google == {"provider_key": "google_health", "available": True, "status": "available"}


def test_provider_availability_keeps_stable_status_values(client: TestClient, user, db) -> None:
    _add_yazio(db, user)
    _login(client)

    response = client.get(AVAILABILITY_PATH)

    assert response.status_code == 200
    statuses = {item["provider_key"]: item["status"] for item in response.json()["providers"]}
    assert statuses["yazio"] == "no_data"
    assert set(statuses.values()) <= {
        "available",
        "disabled",
        "not_configured",
        "reauth_required",
        "no_data",
    }


def test_provider_preference_api_persists_unavailable_provider(
    client: TestClient,
    user,
    db,
) -> None:
    csrf = _login(client)
    response = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={"provider_key": "yazio"},
    )
    assert response.status_code == 200
    assert response.json() == {"data_area": "nutrition", "provider_key": "yazio"}
    assert client.get(PATH).json() == {
        "preferences": [{"data_area": "nutrition", "provider_key": "yazio"}]
    }


def test_provider_availability_reports_owned_yazio_without_exposing_source_instance(
    client: TestClient,
    user,
    db,
) -> None:
    _add_yazio(db, user)
    _login(client)

    response = client.get(AVAILABILITY_PATH)

    assert response.status_code == 200
    assert response.json() == {
        "data_area": "nutrition",
        "providers": [
            {
                "provider_key": "google_health",
                "available": False,
                "status": "disabled",
            },
            {
                "provider_key": "yazio",
                "available": False,
                "status": "no_data",
            },
            {
                "provider_key": "apple_health",
                "available": False,
                "status": "no_data",
            },
        ],
    }
    assert "source_instance" not in response.text
    assert str(user.id) not in response.text


def test_provider_availability_uses_registry_order_for_weight(
    client: TestClient, user
) -> None:
    _login(client)

    response = client.get("/api/v1/settings/provider-availability/weight")

    assert [item["provider_key"] for item in response.json()["providers"]] == [
        "google_health",
        "yazio",
        "apple_health",
        "withings",
    ]


def test_weight_availability_consolidates_health_auto_export_under_apple(
    client: TestClient, user, db
) -> None:
    day = date(2026, 9, 15)
    _add_weight_sample(
        db,
        user,
        source_type="health_auto_export_v2",
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="health-device",
    )
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/provider-availability/weight")

    assert [item["provider_key"] for item in response.json()["providers"]] == [
        "google_health",
        "yazio",
        "apple_health",
        "withings",
    ]
    statuses = {item["provider_key"]: item for item in response.json()["providers"]}
    assert statuses["apple_health"]["available"] is True
    assert statuses["apple_health"]["status"] == "available"


def test_weight_selection_uses_health_auto_export_as_apple_provenance(
    client: TestClient, user, db
) -> None:
    day = date(2026, 9, 15)
    _add_weight_sample(
        db,
        user,
        source_type="health_auto_export_v2",
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="health-device",
    )
    db.commit()
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "apple_health"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 72.5}]

def test_persisted_health_auto_export_weight_preference_uses_apple_family(
    client: TestClient, user, db
) -> None:
    day = date(2026, 9, 15)
    _add_weight_sample(
        db,
        user,
        source_type="health_auto_export_v2",
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="health-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "health_auto_export", 1),
    )
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "apple_health"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 72.5}]
    assert client.get(PATH).json()["preferences"] == [
        {"data_area": WEIGHT_DATA_AREA, "provider_key": "apple_health"}
    ]


def test_weight_selection_fails_closed_for_ambiguous_apple_transports(
    client: TestClient, user, db
) -> None:
    day = date(2026, 9, 15)
    _add_weight_sample(
        db,
        user,
        source_type="apple_health_xml",
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="apple-device",
    )
    _add_weight_sample(
        db,
        user,
        source_type="health_auto_export_v2",
        value=Decimal("71.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 9, tzinfo=UTC),
        source_identifier="health-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "apple_health", 1),
    )
    samples = list(
        db.scalars(
            select(HealthSample).where(
                HealthSample.user_id == user.id,
                HealthSample.metric_type == "weight_kg",
            )
        )
    )
    assert len(samples) == 2
    samples[0].external_sample_id = "shared-transport-id"
    samples[1].external_sample_id = "shared-transport-id"
    db.commit()
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 503
    assert response.json()["type"] == "urn:calograph:problem:provider-selection-not-ready"




def test_provider_preference_api_rejects_unsupported_provider_with_422(
    client: TestClient, user
) -> None:
    csrf = _login(client)

    response = client.put(
        f"{PATH}/nutrition",
        headers={"X-CSRF-Token": csrf},
        json={"provider_key": "withings"},
    )

    assert response.status_code == 422

def test_nutrition_preference_resolution_uses_owned_provider_without_source_instance_publication(
    user,
    db,
) -> None:
    from app.analytics.provider_selection import resolve_nutrition_provider

    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    other = User(username="other", password_hash="not-used", timezone="Europe/Berlin")
    db.add(other)
    db.flush()
    _add_yazio(db, other)
    db.add(UserProviderPreference(user_id=other.id, data_area="nutrition", provider_key="yazio"))
    db.commit()

    selection = resolve_nutrition_provider(db, user_id=user.id)

    assert selection is not None
    assert selection.provider_key == "yazio"
    assert selection.source_instance_id is not None
    other_source_id = db.scalar(select(YazioConnection.id).where(YazioConnection.user_id == other.id))
    assert selection.source_instance_id != other_source_id


def test_nutrition_preference_resolution_uses_registry_without_persisted_preference(
    user,
    db,
) -> None:
    from app.analytics.provider_selection import resolve_nutrition_provider

    _add_yazio(db, user)
    selection = resolve_nutrition_provider(db, user_id=user.id)

    assert selection is not None
    assert selection.provider_key == "yazio"


def test_micronutrients_without_source_uses_configured_provider(
    client: TestClient,
    user,
    db,
) -> None:
    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    response = client.get(
        "/api/v1/analytics/micronutrients?start=2026-09-01&end=2026-09-01"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] is None
    assert payload["selected_provider"]["provider_key"] == "yazio"
    assert payload["last_updated_at"] is None
    assert payload["recorded_days"] == 0
    assert all(item["status"] == "no_data" for item in payload["nutrients"])


@pytest.mark.parametrize("days", [1, 30, 31, 32, 90, 180, 365, 366])
def test_micronutrients_preference_accepts_bounded_long_ranges(
    client: TestClient,
    user,
    db,
    days: int,
) -> None:
    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    end = date(2026, 1, 1)
    start = end - timedelta(days=days - 1)
    response = client.get(
        f"/api/v1/analytics/micronutrients?start={start.isoformat()}&end={end.isoformat()}"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["start_date"] == start.isoformat()
    assert payload["end_date"] == end.isoformat()
    assert payload["recorded_days"] == 0
    assert len(payload["nutrients"]) == 26


def test_micronutrients_preference_keeps_period_all_rejected(
    client: TestClient,
    user,
    db,
) -> None:
    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    response = client.get(
        "/api/v1/analytics/micronutrients?start=2026-01-01&end=2026-01-01&period=all"
    )

    assert response.status_code == 422

def test_micronutrients_without_preference_keeps_legacy_yazio_fallback(
    client: TestClient,
    user,
    db,
    monkeypatch,
) -> None:
    from app.analytics.micronutrient_shadow import (
        MicronutrientEvaluation,
        MicronutrientShadowState,
    )

    _login(client)
    monkeypatch.setattr(
        "app.api.analytics.settings.analytics_micronutrients_canonical_read_enabled", True
    )
    canonical_calls = 0

    def observe_canonical(*args, **kwargs):
        nonlocal canonical_calls
        canonical_calls += 1
        return MicronutrientEvaluation(state=MicronutrientShadowState.NOT_COMPARABLE)

    monkeypatch.setattr("app.api.analytics.run_micronutrient_canonical_read", observe_canonical)

    response = client.get(
        "/api/v1/analytics/micronutrients?start=2026-09-01&end=2026-09-01"
    )

    assert response.status_code == 200
    payload = response.json()
    assert canonical_calls == 1
    assert payload["source"] == "yazio_export_v1"
    assert "selected_provider" not in payload
    assert payload["recorded_days"] == 0

def test_micronutrients_preference_path_never_reads_legacy_values(
    client: TestClient,
    user,
    db,
    monkeypatch,
) -> None:
    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    def fail_legacy(*args, **kwargs):
        raise AssertionError("configured provider path must not read legacy values")

    discovery_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        "app.api.analytics.discover_nutrition_provider_metadata",
        lambda *args, **kwargs: discovery_calls.append(kwargs) or None,
    )
    monkeypatch.setattr("app.api.analytics.read_legacy_micronutrient_period", fail_legacy)
    response = client.get(
        "/api/v1/analytics/micronutrients?start=2026-09-01&end=2026-09-01"
    )

    assert response.status_code == 200
    assert discovery_calls[0]["provider_key"] == "yazio"
    payload = response.json()
    assert payload["source"] is None
    assert payload["selected_provider"]["provider_key"] == "yazio"
    assert payload["recorded_days"] == 0
    assert all(item["status"] == "no_data" for item in payload["nutrients"])

def test_micronutrients_explicit_legacy_source_bypasses_provider_preference(
    client: TestClient,
    user,
    db,
) -> None:
    _add_yazio(db, user)
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    response = client.get(
        "/api/v1/analytics/micronutrients"
        "?start=2026-09-01&end=2026-09-01&source=yazio_export_v1"
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "yazio_export_v1"
    assert "selected_provider" not in payload


def test_micronutrients_without_source_rejects_unavailable_saved_provider(
    client: TestClient,
    user,
    db,
) -> None:
    db.add(UserProviderPreference(user_id=user.id, data_area="nutrition", provider_key="yazio"))
    db.commit()
    _login(client)

    response = client.get(
        "/api/v1/analytics/micronutrients?start=2026-09-01&end=2026-09-01"
    )

    assert response.status_code == 503
    assert response.json()["type"] == "urn:calograph:problem:provider-selection-unavailable"
    assert db.get(UserProviderPreference, (user.id, "nutrition")) is not None
def test_weight_priority_prefers_yazio_over_apple(
    client: TestClient,
    user,
    db,
) -> None:
    day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["yazio"],
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="yazio-account",
    )
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["apple_health"],
        value=Decimal("71.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 9, tzinfo=UTC),
        source_identifier="apple-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 1),
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "apple_health", 2),
    )
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "yazio"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 72.5}]
    assert response.json()["summary"] == {
        "measurement_count": 1,
        "latest": {"date": day.isoformat(), "weight_kg": 72.5},
        "change_kg": None,
        "average_kg": 72.5,
        "minimum_kg": 72.5,
        "maximum_kg": 72.5,
    }


def test_weight_priority_prefers_apple_over_yazio(
    client: TestClient,
    user,
    db,
) -> None:
    day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["yazio"],
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="yazio-account",
    )
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["apple_health"],
        value=Decimal("71.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 9, tzinfo=UTC),
        source_identifier="apple-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "apple_health", 1),
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 2),
    )
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "apple_health"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 71.5}]
    assert response.json()["summary"] == {
        "measurement_count": 1,
        "latest": {"date": day.isoformat(), "weight_kg": 71.5},
        "change_kg": None,
        "average_kg": 71.5,
        "minimum_kg": 71.5,
        "maximum_kg": 71.5,
    }


def test_weight_priority_does_not_fallback_to_unlisted_provider(
    client: TestClient,
    user,
    db,
) -> None:
    day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["apple_health"],
        value=Decimal("71.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 9, tzinfo=UTC),
        source_identifier="apple-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 1),
    )
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "yazio"}
    assert response.json()["points"] == []


def test_weight_priority_falls_back_to_health_auto_export_without_forward_fill(
    client: TestClient,
    user,
    db,
) -> None:
    previous_day = date(2026, 9, 14)
    day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["yazio"],
        value=Decimal("72.5"),
        local_date=previous_day,
        start_at=datetime(2026, 9, 14, 8, tzinfo=UTC),
        source_identifier="yazio-account",
    )
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["health_auto_export"],
        value=Decimal("70.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 9, tzinfo=UTC),
        source_identifier="health-device",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 1),
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "apple_health", 2),
    )
    _login(client)

    response = client.get(
        WEIGHT_PATH,
        params={"start": day, "end": day + timedelta(days=1)},
    )

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "yazio"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 70.5}]


def test_weight_priority_uses_latest_actual_sample_within_provider_day(
    client: TestClient,
    user,
    db,
) -> None:
    day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["yazio"],
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier="yazio-account",
    )
    _add_weight_sample(
        db,
        user,
        source_type=WEIGHT_PROVIDER_SOURCE_TYPES["yazio"],
        value=Decimal("71.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 12, tzinfo=UTC),
        source_identifier="yazio-account",
    )
    _add_priority_policy(db, user, PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 1))
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 71.5}]
    assert response.json()["summary"] == {
        "measurement_count": 1,
        "latest": {"date": day.isoformat(), "weight_kg": 71.5},
        "change_kg": None,
        "average_kg": 71.5,
        "minimum_kg": 71.5,
        "maximum_kg": 71.5,
    }


def test_weight_api_uses_effective_registry_without_persisted_preference(
    client: TestClient, user, db
) -> None:
    sample_day = date(2026, 9, 15)
    _add_yazio(db, user)
    _add_sample(
        db,
        user,
        metric_type="weight_kg",
        source_type="yazio_export_v1",
        value=Decimal("72.5"),
        local_date=sample_day,
        source_identifier="yazio-account",
    )
    other = User(username="other-weight", password_hash="not-used", timezone="Europe/Berlin")
    db.add(other)
    db.flush()
    _add_sample(
        db,
        other,
        metric_type="weight_kg",
        source_type="yazio_export_v1",
        value=Decimal("99"),
        local_date=sample_day,
    )
    db.commit()
    _login(client)
    without_preference = client.get(
        "/api/v1/analytics/weight?start=2026-09-15&end=2026-09-15"
    )
    assert without_preference.status_code == 200
    assert without_preference.json()["selected_provider"] == {"provider_key": "yazio"}
    assert without_preference.json()["points"] == [
        {"date": sample_day.isoformat(), "weight_kg": 72.5}
    ]

def test_activity_availability_accepts_explicit_zero_samples(client: TestClient, user, db) -> None:
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="apple_health_xml",
        value=Decimal("0"),
        local_date=date(2026, 9, 15),
    )
    db.commit()
    _login(client)

    response = client.get(f"/api/v1/settings/provider-availability/{ACTIVITY_ENERGY_DATA_AREA}")

    assert [item["provider_key"] for item in response.json()["providers"]] == [
        "google_health",
        "yazio",
        "apple_health",
        "withings",
    ]
    statuses = {item["provider_key"]: item for item in response.json()["providers"]}
    assert statuses["apple_health"] == {
        "provider_key": "apple_health",
        "available": True,
        "status": "available",
    }

def test_activity_health_auto_export_uses_apple_family_in_target_chain(
    client: TestClient, user, db
) -> None:
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="health_auto_export_v2",
        value=Decimal("300"),
        local_date=date(2026, 9, 15),
    )
    db.commit()
    csrf = _login(client)

    response = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["apple_health"]},
    )

    assert response.status_code == 200
    db.expire_all()
    current = db.scalar(
        select(NutritionTarget)
        .where(NutritionTarget.user_id == user.id, NutritionTarget.valid_to.is_(None))
    )
    assert current is not None
    assert current.activity_source_type == "health_auto_export_v2"
    snapshots = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == current.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.provider_key, row.source_type) for row in snapshots] == [
        ("apple_health", "health_auto_export_v2"),
    ]


def test_activity_ambiguous_apple_transports_fail_closed(
    client: TestClient, user, db
) -> None:
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    for source_type, value in (
        ("apple_health_xml", Decimal("300")),
        ("health_auto_export_v2", Decimal("301")),
    ):
        _add_sample(
            db,
            user,
            metric_type="active_energy_kcal",
            source_type=source_type,
            value=value,
            local_date=date(2026, 9, 15),
        )
    db.commit()
    csrf = _login(client)

    response = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["apple_health"]},
    )

    assert response.status_code == 503
    assert response.json()["type"] == "urn:calograph:problem:provider-selection-not-ready"


def test_activity_provider_change_creates_effective_target_version(
    client: TestClient,
    user,
    db,
) -> None:
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="yazio_export_v1",
        value=Decimal("400"),
        local_date=date(2026, 9, 15),
    )
    db.commit()
    csrf = _login(client)

    response = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_key": "yazio"},
    )

    assert response.status_code == 200
    db.expire_all()
    targets = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
        )
    )
    assert len(targets) == 2
    assert targets[0].activity_source_type == "apple_health_xml"
    assert targets[0].valid_to is not None
    assert targets[1].activity_source_type == "yazio_export_v1"
    assert targets[1].valid_from == targets[0].valid_to


def test_activity_provider_priority_snapshots_preserve_history_and_same_day_updates(
    client: TestClient,
    user,
    db,
) -> None:
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="apple_health_xml",
        value=Decimal("300"),
        local_date=date(2026, 9, 15),
    )
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="yazio_export_v1",
        value=Decimal("400"),
        local_date=date(2026, 9, 15),
    )
    db.commit()
    csrf = _login(client)

    first = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["yazio", "apple_health"]},
    )

    assert first.status_code == 200
    db.expire_all()
    targets = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
        )
    )
    assert len(targets) == 2
    historical, current = targets
    first_snapshot_rows = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == current.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.priority, row.provider_key, row.source_type) for row in first_snapshot_rows] == [
        (1, "yazio", "yazio_export_v1"),
        (2, "apple_health", "apple_health_xml"),
    ]

    second = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["apple_health", "yazio"]},
    )

    assert second.status_code == 200
    db.expire_all()
    targets_after_same_day_update = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
        )
    )
    assert len(targets_after_same_day_update) == 2
    historical_after_update, current_after_update = targets_after_same_day_update
    assert historical_after_update.id == historical.id
    assert historical_after_update.activity_source_type == "apple_health_xml"
    assert current_after_update.id == current.id
    assert current_after_update.activity_source_type == "apple_health_xml"
    second_snapshot_rows = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == current.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.priority, row.provider_key, row.source_type) for row in second_snapshot_rows] == [
        (1, "apple_health", "apple_health_xml"),
        (2, "yazio", "yazio_export_v1"),
    ]


def test_current_day_target_put_preserves_complete_activity_policy_chain(
    client: TestClient,
    user,
    db,
    freeze_user_local_day,
) -> None:
    today = freeze_user_local_day(settings_api, provider_preferences_service)
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.valid_from = today
    target.activity_mode = "off"
    target.activity_source_type = None
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="apple_health_xml",
        value=Decimal("300"),
        local_date=today,
    )
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="yazio_export_v1",
        value=Decimal("400"),
        local_date=today,
    )
    db.commit()
    csrf = _login(client)

    preference = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["yazio", "apple_health"]},
    )
    assert preference.status_code == 200
    db.expire_all()
    target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from == today,
        )
    )
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    db.commit()

    response = client.put(
        f"/api/v1/settings/targets/{today.isoformat()}",
        headers={"X-CSRF-Token": csrf},
        json={
            "valid_from": today.isoformat(),
            "calories_kcal": "2000",
            "maintenance_kcal": None,
            "target_weight_min_kg": None,
            "target_weight_max_kg": None,
            "activity_mode": "full",
            "activity_source_type": "yazio_export_v1",
            "protein_g": "120",
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
        },
    )

    assert response.status_code == 200
    db.expire_all()
    target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from == today,
        )
    )
    assert target is not None
    assert target.activity_source_type == "yazio_export_v1"
    snapshots = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == target.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.priority, row.provider_key, row.source_type) for row in snapshots] == [
        (1, "yazio", "yazio_export_v1"),
        (2, "apple_health", "apple_health_xml"),
    ]


def test_historical_activity_mode_change_preserves_target_and_snapshot_chain(
    client: TestClient,
    user,
    db,
) -> None:
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = "apple_health_xml"
    db.flush()
    db.add_all(
        [
            NutritionTargetActivitySource(
                target_id=target.id,
                user_id=user.id,
                priority=1,
                provider_key="apple_health",
                source_type="apple_health_xml",
            ),
            NutritionTargetActivitySource(
                target_id=target.id,
                user_id=user.id,
                priority=2,
                provider_key="yazio",
                source_type="yazio_export_v1",
            ),
        ]
    )
    db.commit()
    csrf = _login(client)

    response = client.put(
        f"{PATH.replace('/provider-preferences', '/targets')}/{target.valid_from.isoformat()}",
        headers={"X-CSRF-Token": csrf},
        json={
            "valid_from": target.valid_from.isoformat(),
            "calories_kcal": "2000",
            "maintenance_kcal": None,
            "target_weight_min_kg": None,
            "target_weight_max_kg": None,
            "activity_mode": "off",
            "activity_source_type": None,
            "protein_g": "120",
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
        },
    )

    assert response.status_code == 200
    db.expire_all()
    targets = list(
        db.scalars(
            select(NutritionTarget)
            .where(NutritionTarget.user_id == user.id)
            .order_by(NutritionTarget.valid_from)
        )
    )
    assert len(targets) == 2
    historical, current = targets
    assert historical.activity_mode == "full"
    assert historical.activity_source_type == "apple_health_xml"
    snapshots = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == historical.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.priority, row.source_type) for row in snapshots] == [
        (1, "apple_health_xml"),
        (2, "yazio_export_v1"),
    ]
    assert current.activity_mode == "off"
    assert current.activity_source_type is None


def test_new_target_captures_complete_activity_provider_priority_chain(
    client: TestClient,
    user,
    db,
) -> None:
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="apple_health_xml",
        value=Decimal("300"),
        local_date=date(2026, 9, 15),
    )
    _add_sample(
        db,
        user,
        metric_type="active_energy_kcal",
        source_type="yazio_export_v1",
        value=Decimal("400"),
        local_date=date(2026, 9, 15),
    )
    db.commit()
    csrf = _login(client)
    preference = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["yazio", "apple_health"]},
    )
    assert preference.status_code == 200

    created = client.post(
        "/api/v1/settings/targets",
        headers={"X-CSRF-Token": csrf},
        json={
            "valid_from": "2026-09-19",
            "calories_kcal": "2000",
            "maintenance_kcal": None,
            "target_weight_min_kg": None,
            "target_weight_max_kg": None,
            "activity_mode": "full",
            "activity_source_type": "yazio_export_v1",
            "protein_g": "120",
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
        },
    )

    assert created.status_code == 201
    new_target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from == date(2026, 9, 19),
        )
    )
    assert new_target is not None
    snapshots = list(
        db.scalars(
            select(NutritionTargetActivitySource)
            .where(NutritionTargetActivitySource.target_id == new_target.id)
            .order_by(NutritionTargetActivitySource.priority)
        )
    )
    assert [(row.priority, row.provider_key, row.source_type) for row in snapshots] == [
        (1, "yazio", "yazio_export_v1"),
        (2, "apple_health", "apple_health_xml"),
    ]
def test_activity_and_weight_provider_families_are_registered_separately() -> None:
    assert SUPPORTED_PROVIDER_KEYS[ACTIVITY_ENERGY_DATA_AREA] == (
        "google_health",
        "yazio",
        "apple_health",
        "withings",
    )
    assert SUPPORTED_PROVIDER_KEYS[WEIGHT_DATA_AREA] == (
        "google_health",
        "yazio",
        "apple_health",
        "withings",
    )
    assert ACTIVITY_PROVIDER_SOURCE_TYPES["google_health"] == GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
    assert ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS["google_health"] == (
        GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
    )
    assert WEIGHT_PROVIDER_SOURCE_TYPES["google_health"] == GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE
    assert WEIGHT_PROVIDER_SOURCE_TYPE_GROUPS["google_health"] == (
        GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
    )


def test_google_activity_availability_requires_full_scope_and_canonical_evidence(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/provider-availability/activity_energy")
    assert response.status_code == 200
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": False, "status": "no_data"}

    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("250"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    response = client.get("/api/v1/settings/provider-availability/activity_energy")
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": True, "status": "available"}


@pytest.mark.parametrize(
    ("case", "expected_status"),
    [
        ("disabled", "disabled"),
        ("not_configured", "not_configured"),
        ("reauth", "reauth_required"),
        ("incomplete_scopes", "reauth_required"),
        ("wrong_user", "no_data"),
        ("wrong_connection", "no_data"),
        ("wrong_metric", "no_data"),
        ("wrong_source", "no_data"),
        ("matching", "available"),
    ],
)
def test_google_activity_availability_matrix(
    client: TestClient, user, db, monkeypatch, case: str, expected_status: str
) -> None:
    if case != "disabled":
        monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = None
    if case not in {"disabled", "not_configured"}:
        connection = _add_google(db, user, state="reauth_required" if case == "reauth" else "active")
        connection.granted_scopes = (
            ["https://www.googleapis.com/auth/googlehealth.nutrition.readonly"]
            if case == "incomplete_scopes"
            else sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
        )
        db.flush()
    if case in {"wrong_user", "wrong_connection", "wrong_metric", "wrong_source", "matching"}:
        sample_user = user
        if case == "wrong_user":
            sample_user = User(username="availability-other-user", password_hash="synthetic-password-hash")
            db.add(sample_user)
            db.flush()
        sample_identifier = (
            f"wrong-{connection.id}" if case == "wrong_connection" else str(connection.id)
        )
        _add_sample(
            db,
            sample_user,
            metric_type=WEIGHT_METRIC if case == "wrong_metric" else ACTIVE_ENERGY_METRIC,
            source_type="wrong-source" if case == "wrong_source" else GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
            source_identifier=sample_identifier,
            value=Decimal("250"),
            local_date=date(2026, 9, 20),
        )
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/provider-availability/activity_energy")

    assert response.status_code == 200
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google["status"] == expected_status
    assert google["available"] is (expected_status == "available")


def test_activity_sources_response_accepts_google_canonical_source(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    db.flush()
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("250"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/activity-sources")
    assert response.status_code == 200
    assert response.json() == [{"source_type": GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE}]


def test_activity_sources_response_accepts_withings_source(
    client: TestClient, user: User, db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "withings_enabled", True)
    connection = _add_withings_connection(db, user)
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=ACTIVITY_PROVIDER_SOURCE_TYPE_GROUPS["withings"][0],
        source_identifier=str(connection.id),
        value=Decimal("0"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/activity-sources")

    assert response.status_code == 200
    assert response.json() == [{"source_type": "withings_activity_v2"}]


def test_google_weight_availability_requires_full_scope_and_canonical_evidence(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/provider-availability/weight")
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": False, "status": "no_data"}

    day = date(2026, 9, 20)
    _add_weight_sample(
        db,
        user,
        source_type=GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 20, 8, tzinfo=UTC),
    )
    db.commit()
    response = client.get("/api/v1/settings/provider-availability/weight")
    google = next(item for item in response.json()["providers"] if item["provider_key"] == "google_health")
    assert google == {"provider_key": "google_health", "available": True, "status": "available"}

def test_activity_sources_hide_google_evidence_from_wrong_connection(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    db.flush()
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        source_identifier=f"wrong-{connection.id}",
        value=Decimal("250"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    _login(client)

    response = client.get("/api/v1/settings/activity-sources")
    assert response.status_code == 200
    assert response.json() == []


def test_google_weight_priority_uses_latest_sample_and_daily_fallback(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    day_one = date(2026, 9, 15)
    day_two = date(2026, 9, 16)
    _add_weight_sample(
        db,
        user,
        source_type=GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("72.5"),
        local_date=day_one,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
    )
    _add_weight_sample(
        db,
        user,
        source_type=GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("72.1"),
        local_date=day_one,
        start_at=datetime(2026, 9, 15, 20, tzinfo=UTC),
    )
    _add_weight_sample(
        db,
        user,
        source_type=GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
        source_identifier="wrong-connection",
        value=Decimal("99.9"),
        local_date=day_one,
        start_at=datetime(2026, 9, 15, 23, tzinfo=UTC),
    )
    _add_weight_sample(
        db,
        user,
        source_type="yazio_export_v1",
        source_identifier="yazio-account",
        value=Decimal("71.8"),
        local_date=day_two,
        start_at=datetime(2026, 9, 16, 8, tzinfo=UTC),
    )
    _add_yazio(db, user)
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "google_health", 1),
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "yazio", 2),
    )
    db.commit()
    _login(client)

    response = client.get(
        WEIGHT_PATH,
        params={"start": date(2026, 9, 14).isoformat(), "end": day_two.isoformat()},
    )

    assert response.status_code == 200
    assert response.json()["points"] == [
        {"date": day_one.isoformat(), "weight_kg": 72.1},
        {"date": day_two.isoformat(), "weight_kg": 71.8},
    ]



def test_google_activity_target_is_serialized_and_snapshots_provider_chain(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("300"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    csrf = _login(client)

    created = client.post(
        "/api/v1/settings/targets",
        headers={"X-CSRF-Token": csrf},
        json={
            "valid_from": "2026-09-20",
            "calories_kcal": "2000",
            "maintenance_kcal": None,
            "target_weight_min_kg": None,
            "target_weight_max_kg": None,
            "activity_mode": "full",
            "activity_source_type": GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
            "protein_g": "120",
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
        },
    )

    assert created.status_code == 201
    assert created.json()["activity_source_type"] == GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
    targets = client.get("/api/v1/settings/targets")
    assert targets.status_code == 200
    assert any(
        item["activity_source_type"] == GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
        for item in targets.json()
    )


    target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from == date(2026, 9, 20),
        )
    )
    assert target is not None
    assert [
        (row.provider_key, row.source_type)
        for row in sorted(target.activity_sources, key=lambda row: row.priority)
    ] == [
        ("google_health", GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE),
        ("yazio", "yazio_export_v1"),
        ("apple_health", "apple_health_xml"),
        ("withings", "withings_activity_v2"),
    ]


def test_google_activity_target_update_serializes_source(
    client: TestClient, user, db, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "google_health_enabled", True)
    connection = _add_google(db, user)
    connection.granted_scopes = sorted(GOOGLE_HEALTH_REQUIRED_SCOPES)
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        source_identifier=str(connection.id),
        value=Decimal("300"),
        local_date=date(2026, 9, 20),
    )
    db.commit()
    csrf = _login(client)

    updated = client.put(
        "/api/v1/settings/targets/2024-01-01",
        headers={"X-CSRF-Token": csrf},
        json={
            "valid_from": "2024-01-01",
            "calories_kcal": "2000",
            "maintenance_kcal": None,
            "target_weight_min_kg": None,
            "target_weight_max_kg": None,
            "activity_mode": "full",
            "activity_source_type": GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
            "protein_g": "120",
            "carbs_g": None,
            "fat_g": None,
            "fiber_g": None,
        },
    )

    assert updated.status_code == 200
    assert updated.json()["activity_source_type"] == GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
    targets = client.get("/api/v1/settings/targets")
    assert any(
        item["activity_source_type"] == GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
        for item in targets.json()
    )


def test_weight_priority_selects_latest_withings_sample_without_blending_google(
    client: TestClient, user: User, db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "google_health_enabled", True)
    withings = _add_withings_connection(db, user)
    google = _add_google(db, user)
    day = date(2026, 9, 15)
    _add_weight_sample(
        db,
        user,
        source_type="withings_measure_v1",
        value=Decimal("81.2"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 8, tzinfo=UTC),
        source_identifier=str(withings.id),
    )
    _add_weight_sample(
        db,
        user,
        source_type="withings_measure_v1",
        value=Decimal("80.8"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 12, tzinfo=UTC),
        source_identifier=str(withings.id),
    )
    _add_weight_sample(
        db,
        user,
        source_type=GOOGLE_HEALTH_WEIGHT_SOURCE_TYPE,
        value=Decimal("72.5"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 13, tzinfo=UTC),
        source_identifier=str(google.id),
    )
    _add_weight_sample(
        db,
        user,
        source_type="withings_measure_v1",
        value=Decimal("0"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 14, tzinfo=UTC),
        source_identifier=str(withings.id),
    )
    _add_weight_sample(
        db,
        user,
        source_type="withings_measure_v1",
        value=Decimal("95.0"),
        local_date=day,
        start_at=datetime(2026, 9, 15, 15, tzinfo=UTC),
        source_identifier="different-withings-connection",
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "withings", 1),
        PriorityRuleSpec(WEIGHT_DATA_AREA, None, "google_health", 2),
    )
    _login(client)

    response = client.get(WEIGHT_PATH, params={"start": day, "end": day})

    assert response.status_code == 200
    assert response.json()["selected_provider"] == {"provider_key": "withings"}
    assert response.json()["points"] == [{"date": day.isoformat(), "weight_kg": 80.8}]


def test_activity_verification_returns_one_withings_value_from_same_day_snapshot(
    client: TestClient, user: User, db, monkeypatch: pytest.MonkeyPatch, freeze_user_local_day,
) -> None:
    day = freeze_user_local_day(provider_preferences_service)
    monkeypatch.setattr(settings, "withings_enabled", True)
    monkeypatch.setattr(settings, "google_health_enabled", True)
    withings = _add_withings_connection(db, user)
    google = _add_google(db, user)
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type="withings_activity_v2",
        value=Decimal("0"),
        local_date=day,
        source_identifier=str(withings.id),
        start_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=12),
    )
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type="withings_activity_v2",
        value=Decimal("500"),
        local_date=day,
        source_identifier=str(withings.id),
        start_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=8),
        sample_key="owned-duplicate",
    )
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type="withings_activity_v2",
        value=Decimal("700"),
        local_date=day,
        source_identifier="different-withings-connection",
        start_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=13),
        sample_key="other-connection",
    )
    _add_sample(
        db,
        user,
        metric_type=ACTIVE_ENERGY_METRIC,
        source_type=GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE,
        value=Decimal("900"),
        local_date=day,
        source_identifier=str(google.id),
    )
    _add_priority_policy(
        db,
        user,
        PriorityRuleSpec(ACTIVITY_ENERGY_DATA_AREA, None, "withings", 1),
        PriorityRuleSpec(ACTIVITY_ENERGY_DATA_AREA, None, "google_health", 2),
    )
    target = db.scalar(select(NutritionTarget).where(NutritionTarget.user_id == user.id))
    assert target is not None
    target.activity_mode = "full"
    target.activity_source_type = GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE
    db.commit()
    csrf = _login(client)
    preference = client.put(
        f"{PATH}/{ACTIVITY_ENERGY_DATA_AREA}",
        headers={"X-CSRF-Token": csrf},
        json={"provider_keys": ["withings", "google_health"]},
    )

    assert preference.status_code == 200
    db.expire_all()
    snapshot_target = db.scalar(
        select(NutritionTarget).where(
            NutritionTarget.user_id == user.id,
            NutritionTarget.valid_from <= day,
            (NutritionTarget.valid_to.is_(None) | (NutritionTarget.valid_to > day)),
        )
    )
    assert snapshot_target is not None
    assert [
        (row.provider_key, row.source_type)
        for row in sorted(snapshot_target.activity_sources, key=lambda row: row.priority)
    ][:2] == [
        ("withings", "withings_activity_v2"),
        ("google_health", GOOGLE_HEALTH_ACTIVITY_SOURCE_TYPE),
    ]

    response = client.get(
        "/api/v1/analytics/verification/activity",
        params={"start": day, "end": day, "view": "canonical"},
    )

    assert response.status_code == 200
    assert response.json()["days"][0]["canonical"] == {
        "provider_key": "withings",
        "status": "available",
        "active_energy_kcal": 0.0,
        "record_count": 1,
        "source_types": ["withings_activity_v2"],
    }