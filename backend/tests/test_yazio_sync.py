import io
import json
import logging
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import security_events
from app.api import yazio as yazio_api
from app.config import YAZIO_SDK_CLIENT_SECRET_DEFAULT, settings
from app.models import HealthSample, ImportBatch, User, YazioConnection
from app.schemas import ImportSummary
from app.security_events import security_reference
from app.services import yazio_sync, yazio_transport
from app.services.credential_crypto import (
    CredentialEncryptionError,
    decrypt_credential,
    encrypt_credential,
)
from app.services.yazio_guard import YazioOperationBusy, yazio_operation_slot
from app.services.yazio_provider import YazioFoodDiary
from app.services.yazio_sync import (
    YazioConnectionDisabled,
    YazioInvalidResponseError,
    YazioSdkNotConfigured,
    YazioSyncError,
    YazioVersionBlockedError,
    due_yazio_connection_ids,
    enqueue_historical_yazio_sync,
    run_due_yazio_syncs,
    run_manual_yazio_sync,
    run_scheduled_yazio_sync,
)
from app.services.yazio_sync import (
    configure_yazio_connection as _configure_yazio_connection,
)


def _configure_key(monkeypatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "credential_encryption_key", key)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "synthetic-sdk-secret")
    return key


def configure_yazio_connection(
    user: User,
    email: str,
    password: str,
    **kwargs,
) -> YazioConnection:
    kwargs.setdefault("start_day", date(2026, 7, 23))
    kwargs.setdefault("end_day", date(2026, 7, 23))
    return _configure_yazio_connection(
        user,
        email,
        password,
        **kwargs,
    )


def _mock_domain_transport(monkeypatch, fetch):
    def transport(email, password, start_day, end_day):
        return fetch(email, password, start_day, end_day), YazioFoodDiary(
            requested_start_day=start_day, requested_end_day=end_day,
            consumed_products=(), consumed_simple_products=(), product_profiles=(),
            daily_summaries=(),
        )

    monkeypatch.setattr(yazio_sync, "fetch_yazio_domain_transport", transport)


def test_credentials_are_authenticated_and_encrypted(monkeypatch) -> None:
    _configure_key(monkeypatch)

    encrypted = encrypt_credential("very-secret")

    assert b"very-secret" not in encrypted
    assert decrypt_credential(encrypted) == "very-secret"


def test_connection_is_per_user_and_due(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)

    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
        sync_interval_minutes=360,
        sync_days=7,
    )

    stored = db.scalar(
        select(YazioConnection).where(YazioConnection.user_id == user.id)
    )
    assert stored is not None
    assert stored.id == connection.id
    assert b"owner@example.com" not in stored.encrypted_email
    assert b"yazio-password" not in stored.encrypted_password
    assert stored.source_identifier == f"yazio:{user.id}"
    assert not hasattr(stored, "account_hash")
    assert stored.sync_days == 7
    assert connection.id in due_yazio_connection_ids()


def test_new_connection_requires_a_complete_initial_range_and_updates_keep_it(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_key(monkeypatch)

    with pytest.raises(ValueError, match="Von- und Bis-Datum"):
        _configure_yazio_connection(user, "owner@example.com", "yazio-password")

    connection = _configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
        start_day=date(2026, 7, 20),
        end_day=date(2026, 7, 23),
    )
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    stored.historical_sync_cursor_date = None
    stored.historical_sync_started_at = datetime(2026, 7, 20, 10, tzinfo=UTC)
    stored.historical_sync_completed_at = datetime(2026, 7, 20, 11, tzinfo=UTC)
    stored.historical_sync_last_error = None
    stored.next_sync_at = datetime(2026, 7, 21, 10, tzinfo=UTC)
    db.commit()

    updated = _configure_yazio_connection(
        user,
        "new-owner@example.com",
        "new-yazio-password",
    )

    assert updated.id == connection.id
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.historical_sync_state == "completed"
    assert stored.historical_sync_start_date == date(2026, 7, 20)
    assert stored.historical_sync_end_date == date(2026, 7, 23)
    assert stored.historical_sync_cursor_date is None
    assert stored.historical_sync_started_at is not None
    assert stored.historical_sync_started_at.replace(tzinfo=UTC) == datetime(
        2026, 7, 20, 10, tzinfo=UTC
    )
    assert stored.historical_sync_completed_at is not None
    assert stored.historical_sync_completed_at.replace(tzinfo=UTC) == datetime(
        2026, 7, 20, 11, tzinfo=UTC
    )
    assert stored.next_sync_at is not None
    assert stored.next_sync_at.replace(tzinfo=UTC) == datetime(
        2026, 7, 21, 10, tzinfo=UTC
    )


def test_empty_historical_range_completes_without_a_processing_failure(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")

    def empty_fetch(_email, _password, _start_day, end_day):
        return {end_day.isoformat(): {"daily_summary": {"meals": {}}}}

    _mock_domain_transport(monkeypatch, empty_fetch)
    summary = run_scheduled_yazio_sync(connection.id)

    assert summary is not None
    assert summary.status == "completed"
    assert summary.failed == 0
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.historical_sync_state == "completed"



def test_historical_range_rejects_reversed_and_future_dates(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    db.commit()

    with pytest.raises(ValueError, match="Von-Datum"):
        enqueue_historical_yazio_sync(
            user.id,
            start_day=date(2026, 7, 23),
            end_day=date(2026, 7, 20),
            now=datetime(2026, 7, 23, 10, tzinfo=UTC),
        )
    with pytest.raises(ValueError, match="Zukunft"):
        enqueue_historical_yazio_sync(
            user.id,
            start_day=date(2026, 7, 20),
            end_day=date(2026, 7, 24),
            now=datetime(2026, 7, 23, 10, tzinfo=UTC),
        )

def test_reconfiguring_yazio_email_keeps_opaque_source_identifier(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    first = configure_yazio_connection(
        user,
        "first-owner@example.com",
        "yazio-password",
    )
    second = configure_yazio_connection(
        user,
        "replacement-owner@example.net",
        "replacement-password",
    )

    db.expire_all()
    stored = db.get(YazioConnection, first.id)
    assert stored is not None
    assert second.id == first.id
    assert stored.source_identifier == f"yazio:{user.id}"
    assert "first-owner" not in stored.source_identifier
    assert "replacement-owner" not in stored.source_identifier


def test_connection_slot_covers_the_complete_sync_and_status_update(
    user: User,
    monkeypatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
    )
    expected = ImportSummary(
        status="completed",
        received=0,
        inserted=0,
        updated=0,
        skipped=0,
    )

    def run_while_locked(connection_id, **_kwargs):
        assert connection_id == connection.id
        with pytest.raises(YazioOperationBusy), yazio_operation_slot(user.id):
            pass
        return expected

    monkeypatch.setattr(
        yazio_sync,
        "_run_yazio_connection_sync_locked",
        run_while_locked,
    )

    assert run_manual_yazio_sync(user.id) == expected


def test_manual_sync_imports_only_for_connection_user(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user, "owner@example.com", "yazio-password",
        sync_interval_minutes=360, sync_days=7,
    )
    stored = db.get(YazioConnection, connection.id)
    stored.last_micronutrient_sync_at = datetime(2025, 1, 1, tzinfo=UTC)
    stored.historical_sync_state = "completed"
    db.commit()
    attempted_at = datetime(2026, 7, 23, 8, tzinfo=UTC)
    ranges = []

    def fake_fetch(email, password, start_day, end_day):
        assert (email, password) == ("owner@example.com", "yazio-password")
        ranges.append((start_day, end_day))
        return {"days": {"2026-07-23": {
            "energy": 1800, "protein": 120, "carb": 190, "fat": 60,
        }}}

    _mock_domain_transport(monkeypatch, fake_fetch)
    summary = run_manual_yazio_sync(user.id, sync_days=60, now=attempted_at)
    assert summary.inserted == 4
    samples = list(db.scalars(select(HealthSample)))
    assert len(samples) == 4
    assert {sample.user_id for sample in samples} == {user.id}
    batch = db.scalar(select(ImportBatch))
    assert batch.connector_variant == "sdk-v22"
    db.expire_all()
    assert stored.last_success_at is not None and stored.last_error is None
    assert stored.last_micronutrient_sync_at.replace(tzinfo=UTC) == datetime(2025, 1, 1, tzinfo=UTC)
    delay = stored.next_sync_at - stored.last_success_at
    assert timedelta(hours=6, minutes=1) <= delay <= timedelta(hours=6, minutes=30)
    scheduled_at = stored.next_sync_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    assert run_scheduled_yazio_sync(connection.id, now=scheduled_at) is not None
    scheduled_end = scheduled_at.astimezone(ZoneInfo(user.timezone)).date()
    assert ranges == [
        (date(2026, 5, 25), date(2026, 7, 23)),
        (scheduled_end - timedelta(days=6), scheduled_end),
    ]
    db.expire_all()
    assert stored.last_micronutrient_sync_at.replace(tzinfo=UTC) == datetime(2025, 1, 1, tzinfo=UTC)


def test_scheduled_sync_records_safe_failure(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
    )

    def failing_fetch(email, password, start_day, end_day):
        raise yazio_sync.YazioProviderUnavailableError()

    _mock_domain_transport(monkeypatch, failing_fetch)
    summary = run_scheduled_yazio_sync(connection.id)

    assert summary is None
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.last_success_at is None
    assert stored.last_error == "YAZIO ist vorübergehend nicht erreichbar."
    assert stored.next_sync_at is not None
    assert stored.last_attempt_at is not None
    retry_delay = stored.next_sync_at - stored.last_attempt_at
    assert timedelta(hours=1, minutes=1) <= retry_delay <= timedelta(hours=1, minutes=30)


def test_version_blocked_fetch_reports_operator_upgrade_message(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user, "owner@example.com", "private-password",
    )

    def blocked_worker(payload, deadline_seconds):
        from app.services.yazio_transport import YazioTransportVersionBlockedError

        assert payload["operation"] == "fetch_domain"
        assert "provider_mode" not in payload
        raise YazioTransportVersionBlockedError("version blocked")

    monkeypatch.setattr(yazio_transport, "_run_worker", blocked_worker)

    with pytest.raises(YazioVersionBlockedError, match="neuere CaloGraph-Version"):
        run_manual_yazio_sync(
            user.id, start_day=date(2026, 8, 1), end_day=date(2026, 8, 1),
        )
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.last_success_at is None
    assert "neuere CaloGraph-Version" in stored.last_error



@pytest.mark.parametrize("mode", ["manual", "scheduled"])
def test_credential_decryption_failure_emits_one_safe_security_event(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _configure_key(monkeypatch)
    email = "sensitive-owner@example.com"
    password = "sensitive-yazio-password"
    raw_error = "sensitive-decryption-exception"
    connection = configure_yazio_connection(user, email, password)
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    encrypted_email = stored.encrypted_email.decode()
    encrypted_password = stored.encrypted_password.decode()
    records: list[tuple[int, str]] = []
    monkeypatch.setattr(
        security_events.logger,
        "log",
        lambda level, message: records.append((level, message)),
    )

    def fail_decryption(_value: bytes) -> str:
        raise CredentialEncryptionError(raw_error)

    monkeypatch.setattr(yazio_sync, "decrypt_credential", fail_decryption)

    if mode == "manual":
        with pytest.raises(
            YazioSyncError,
            match="Gespeicherte YAZIO-Zugangsdaten konnten nicht entschlüsselt werden",
        ):
            run_manual_yazio_sync(user.id)
    else:
        assert run_scheduled_yazio_sync(connection.id) is None

    assert len(records) == 1
    level, serialized = records[0]
    payload = json.loads(serialized)
    assert level == logging.WARNING
    assert set(payload) == {
        "timestamp",
        "event",
        "outcome",
        "actor_ref",
        "target_ref",
        "reason",
        "mode",
    }
    assert payload["event"] == "integration.yazio.sync_failed"
    assert payload["outcome"] == "failure"
    assert payload["actor_ref"] == security_reference("user", user.id)
    assert payload["target_ref"] == security_reference(
        "yazio_connection", connection.id
    )
    assert payload["reason"] == "credential_decryption_error"
    assert payload["mode"] == ("range" if mode == "scheduled" else mode)
    for sensitive_value in (
        email,
        password,
        encrypted_email,
        encrypted_password,
        raw_error,
        str(user.id),
        str(connection.id),
    ):
        assert sensitive_value not in serialized
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.last_success_at is None
    assert stored.last_error == "Gespeicherte YAZIO-Zugangsdaten konnten nicht entschlüsselt werden."
    assert stored.next_sync_at is not None

def test_fully_rejected_payload_is_not_recorded_as_success(
    db: Session, user: User, monkeypatch
) -> None:

    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
    )

    def overprecise_fetch(email, password, start_day, end_day):
        del email, password, start_day, end_day
        return {
            "2026-07-23": {
                "daily_summary": {
                    "meals": {
                        "dinner": {
                            "nutrients": {
                                "energy.energy": "0.1234567890123",
                            }
                        }
                    }
                }
            }
        }

    _mock_domain_transport(monkeypatch, overprecise_fetch)
    with pytest.raises(YazioSyncError, match="konnten nicht verarbeitet"):
        run_scheduled_yazio_sync(connection.id)
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.last_success_at is None
    assert stored.last_error == "YAZIO-Daten konnten nicht verarbeitet werden."
    assert stored.next_sync_at is not None

    with pytest.raises(
        YazioSyncError,
        match="YAZIO-Daten konnten nicht verarbeitet werden",
    ):
        run_manual_yazio_sync(user.id)
def test_manual_sync_worker_context_reaches_security_event(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "test-token-secret-marker",
        sync_interval_minutes=360,
        sync_days=1,
    )
    context = {
        "operation": "consumed_items",
        "endpoint_key": "consumed_items",
        "upstream_status_code": None,
        "response_model": "Response[ConsumedItems]",
        "error_category": "response_validation",
        "validation_location": "products[].some_field",
        "retryable": False,
    }
    output = json.dumps(
        {
            "ok": False,
            "kind": "invalid_response",
            "context": context,
            "message": (
                "test-food-name-secret-marker "
                "test-token-secret-marker "
                "test-weight-value-marker"
            ),
        }
    ).encode()

    class Process:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(output)

        def wait(self, timeout: int | None = None) -> int:
            del timeout
            return 0

        def kill(self) -> None:
            return None

    records: list[str] = []
    monkeypatch.setattr(
        yazio_transport.subprocess,
        "Popen",
        lambda *_args, **_kwargs: Process(),
    )
    monkeypatch.setattr(
        security_events.logger,
        "log",
        lambda _level, message: records.append(message),
    )

    with pytest.raises(YazioInvalidResponseError) as caught:
        run_manual_yazio_sync(user.id)

    assert str(caught.value) == "YAZIO hat eine ungültige Antwort geliefert."
    event = json.loads(records[0])
    assert event["event"] == "integration.yazio.sync_failed"
    assert event["provider_operation"] == "consumed_items"
    assert event["provider_endpoint"] == "consumed_items"
    assert event["provider_model"] == "ResponseConsumedItems"
    assert event["provider_error_category"] == "response_validation"
    assert event["provider_validation_location"] == "products.some_field"
    assert event["provider_retryable"] is False
    for marker in (
        "test-food-name-secret-marker",
        "test-token-secret-marker",
        "test-weight-value-marker",
    ):
        assert marker not in records[0]
        assert marker not in str(caught.value)
    assert connection.last_success_at is None



def test_historical_sync_worker_context_reaches_security_event(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
        sync_interval_minutes=360,
        sync_days=1,
    )
    context = {
        "operation": "product_lookup",
        "endpoint_key": "product",
        "upstream_status_code": None,
        "response_model": "Product",
        "error_category": "response_validation",
        "validation_location": "response",
        "retryable": False,
    }
    output = json.dumps(
        {"ok": False, "kind": "invalid_response", "context": context}
    ).encode()

    class Process:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO(output)

        def wait(self, timeout: int | None = None) -> int:
            del timeout
            return 0

        def kill(self) -> None:
            return None

    records: list[str] = []
    monkeypatch.setattr(
        yazio_transport.subprocess,
        "Popen",
        lambda *_args, **_kwargs: Process(),
    )
    monkeypatch.setattr(
        security_events.logger,
        "log",
        lambda _level, message: records.append(message),
    )

    assert run_scheduled_yazio_sync(connection.id) is None
    event = json.loads(records[0])
    assert event["provider_operation"] == "product_lookup"
    assert event["provider_endpoint"] == "product"
    assert event["provider_model"] == "Product"
    assert event["provider_error_category"] == "response_validation"
    assert event["provider_validation_location"] == "response"
    assert event["provider_retryable"] is False

def test_authentication_failure_disables_automatic_retries(
    db: Session, user: User, monkeypatch
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
    )

    def invalid_credentials(email, password, start_day, end_day):
        raise yazio_sync.YazioProviderAuthenticationError()

    _mock_domain_transport(monkeypatch, invalid_credentials)
    assert run_scheduled_yazio_sync(connection.id) is None

    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.sync_enabled is False
    assert stored.next_sync_at is None
    assert "Zugangsdaten prüfen" in (stored.last_error or "")
    assert connection.id not in due_yazio_connection_ids()


def test_yazio_feature_flag_stops_api_and_scheduler(
    client: TestClient,
    user: User,
    monkeypatch,
) -> None:
    del user
    monkeypatch.setattr(settings, "yazio_enabled", False)
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]

    status = client.get("/api/v1/yazio/status")
    response = client.put(
        "/api/v1/yazio/connection",
        headers={"X-CSRF-Token": csrf},
        json={
            "email": "owner@example.com",
            "password": "yazio-password",
            "interval_hours": 6,
            "sync_days": 7,
        },
    )

    assert status.status_code == 200
    assert status.json()["available"] is False
    assert response.status_code == 503
    assert run_due_yazio_syncs() == (0, 0)


def test_yazio_connection_attempts_are_rate_limited(
    client: TestClient,
    user: User,
    monkeypatch,
) -> None:
    _configure_key(monkeypatch)
    monkeypatch.setattr(settings, "yazio_rate_limit", 2)
    monkeypatch.setattr(settings, "yazio_rate_limit_window_seconds", 600)
    monkeypatch.setattr(
        yazio_api,
        "validate_yazio_credentials",
        lambda *_args, **_kwargs: None,
    )
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]
    payload = {
        "email": "owner@example.com",
        "password": "yazio-password",
        "interval_hours": 6,
        "sync_days": 7,
        "from_date": "2026-07-20",
        "end_date": "2026-07-23",
    }

    responses = [
        client.put(
            "/api/v1/yazio/connection",
            headers={"X-CSRF-Token": csrf},
            json=payload,
        )
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [200, 200, 429]
    assert responses[0].json()["available"] is True
    assert "Retry-After" in responses[-1].headers



def test_yazio_connection_api_rejects_invalid_initial_range(
    client: TestClient, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    del user
    _configure_key(monkeypatch)
    monkeypatch.setattr(
        yazio_api,
        "validate_yazio_credentials",
        lambda *_args, **_kwargs: None,
    )
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]
    response = client.put(
        "/api/v1/yazio/connection",
        headers={"X-CSRF-Token": csrf},
        json={
            "email": "owner@example.com",
            "password": "yazio-password",
            "from_date": "2100-01-01",
            "end_date": "2100-01-02",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Das Bis-Datum darf nicht in der Zukunft liegen."
    )


def test_yazio_api_status_and_manual_sync_are_user_scoped(
    client: TestClient,
    user: User,
    monkeypatch,
) -> None:
    _configure_key(monkeypatch)
    configure_yazio_connection(user, "owner@example.com", "yazio-password")
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]

    status = client.get("/api/v1/yazio/status")
    assert status.status_code == 200
    assert status.json()["configured"] is True
    assert status.json()["sync_interval_minutes"] == 360
    assert status.json()["sync_days"] == 7

    without_csrf = client.post("/api/v1/yazio/sync")
    assert without_csrf.status_code == 403

    called_for = None

    def fake_manual_sync(user_id, *, sync_days=None):
        nonlocal called_for
        called_for = user_id
        assert sync_days == 60
        return ImportSummary(
            status="completed",
            received=7,
            inserted=1,
            updated=2,
            skipped=4,
        )

    monkeypatch.setattr(yazio_api, "run_manual_yazio_sync", fake_manual_sync)
    response = client.post(
        "/api/v1/yazio/sync?days=60",
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 200
    assert response.json()["inserted"] == 1
    assert called_for == user.id



def test_yazio_manual_api_reports_missing_sdk_configuration(
    client: TestClient,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    configure_yazio_connection(user, "owner@example.com", "yazio-password")
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "")
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]

    response = client.post(
        "/api/v1/yazio/sync",
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Der YAZIO-SDK ist nicht konfiguriert."

def test_initial_range_runs_in_bounded_chunks_before_regular_sync(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    monkeypatch.setattr(yazio_sync, "MAX_YAZIO_RANGE_DAYS", 2)
    connection = configure_yazio_connection(
        user,
        "owner@example.com",
        "yazio-password",
        start_day=date(2026, 7, 20),
        end_day=date(2026, 7, 23),
    )
    calls: list[tuple[date, date]] = []

    def fake_fetch(_email, _password, start_day, end_day):
        calls.append((start_day, end_day))
        return {
            end_day.isoformat(): {
                "daily_summary": {
                    "meals": {"dinner": {"nutrients": {"energy.energy": 1800}}}
                }
            }
        }

    _mock_domain_transport(monkeypatch, fake_fetch)
    assert run_scheduled_yazio_sync(
        connection.id,
        now=datetime(2026, 7, 23, 10, tzinfo=UTC),
    ) is not None
    assert run_scheduled_yazio_sync(
        connection.id,
        now=datetime(2026, 7, 23, 11, tzinfo=UTC),
    ) is not None

    assert calls == [
        (date(2026, 7, 22), date(2026, 7, 23)),
        (date(2026, 7, 20), date(2026, 7, 21)),
    ]
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.historical_sync_state == "completed"
    assert stored.next_sync_at is not None
def test_explicit_range_history_is_chunked_and_replaces_prior_values(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    monkeypatch.setattr(yazio_sync, "MAX_YAZIO_RANGE_DAYS", 2)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored_connection = db.get(YazioConnection, connection.id)
    assert stored_connection is not None
    stored_connection.historical_sync_state = "completed"
    db.commit()
    queued = enqueue_historical_yazio_sync(
        user.id,
        start_day=date(2026, 7, 20),
        end_day=date(2026, 7, 23),
    )
    assert queued.id == connection.id
    calls: list[tuple[date, date]] = []

    def fake_fetch(_email, _password, start_day, end_day):
        calls.append((start_day, end_day))
        return {
            end_day.isoformat(): {
                "daily_summary": {
                    "meals": {"dinner": {"nutrients": {"energy.energy": 1800}}}
                }
            }
        }

    _mock_domain_transport(monkeypatch, fake_fetch)
    assert run_scheduled_yazio_sync(connection.id) is not None
    assert run_scheduled_yazio_sync(connection.id) is not None
    assert calls == [
        (date(2026, 7, 22), date(2026, 7, 23)),
        (date(2026, 7, 20), date(2026, 7, 21)),
    ]
    db.expire_all()
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    assert stored.historical_sync_state == "completed"


def test_explicit_history_range_allows_more_than_366_days(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user, "owner@example.com", "yazio-password"
    )
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    db.commit()

    queued = enqueue_historical_yazio_sync(
        user.id,
        start_day=date(2025, 1, 1),
        end_day=date(2026, 7, 2),
    )

    assert queued.historical_sync_cursor_date == date(2026, 7, 2)


def test_history_range_rejects_dates_before_discovery_boundary(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(
        user, "owner@example.com", "yazio-password"
    )
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    db.commit()

    with pytest.raises(ValueError, match="frühestens am 2000-01-01"):
        enqueue_historical_yazio_sync(
            user.id,
            start_day=date.min,
            end_day=date.min,
        )


def test_due_yazio_sync_paces_between_accounts_and_isolates_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection_ids = [uuid4(), uuid4(), uuid4()]
    results = {connection_ids[1]: object(), connection_ids[2]: object()}
    waits: list[int] = []
    completed: list[object] = []
    attempted: list[object] = []
    monkeypatch.setattr(
        yazio_sync,
        "due_yazio_connection_ids",
        lambda _now: connection_ids,
    )

    def schedule(connection_id, **_kwargs):
        attempted.append(connection_id)
        if connection_id == connection_ids[0]:
            raise RuntimeError("synthetic account failure")
        return results[connection_id]

    monkeypatch.setattr(yazio_sync, "run_scheduled_yazio_sync", schedule)

    assert run_due_yazio_syncs(
        between_connections=lambda: waits.append(
            yazio_sync.YAZIO_INTER_ACCOUNT_DELAY_SECONDS
        ),
        after_connection=lambda: completed.append(None),
    ) == (3, 2)
    assert attempted == connection_ids
    assert waits == [90, 90]
    assert completed == [None, None, None]


def test_due_yazio_sync_default_pacing_sleeps_exactly_once_for_two_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection_ids = [uuid4(), uuid4()]
    sleeps: list[int] = []
    monkeypatch.setattr(
        yazio_sync,
        "due_yazio_connection_ids",
        lambda _now: connection_ids,
    )
    monkeypatch.setattr(
        yazio_sync,
        "run_scheduled_yazio_sync",
        lambda _connection_id, **_kwargs: object(),
    )
    monkeypatch.setattr(yazio_sync.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert run_due_yazio_syncs() == (2, 2)
    assert sleeps == [90]


def test_leadership_loss_during_pacing_prevents_next_account(monkeypatch) -> None:
    connection_ids = [uuid4(), uuid4()]
    cancelled = False
    attempted = []
    monkeypatch.setattr(yazio_sync, "due_yazio_connection_ids", lambda _now: connection_ids)

    def run(identifier, **kwargs):
        assert kwargs["should_continue"]()
        attempted.append(identifier)
        return object()

    def pace():
        nonlocal cancelled
        cancelled = True

    monkeypatch.setattr(yazio_sync, "run_scheduled_yazio_sync", run)
    assert run_due_yazio_syncs(should_continue=lambda: not cancelled,
                              between_connections=pace) == (1, 1)
    assert attempted == connection_ids[:1]


def test_lost_leadership_after_account_lock_does_not_update_schedule(db, user, monkeypatch) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "synthetic-password")
    before = connection.next_sync_at

    def unexpected(*_args, **_kwargs):
        pytest.fail("cancelled leader fetched a provider")

    monkeypatch.setattr(yazio_sync, "fetch_yazio_domain_transport", unexpected)
    assert run_scheduled_yazio_sync(connection.id, should_continue=lambda: False) is None
    db.expire_all()
    assert connection.next_sync_at == before


def test_multiple_accounts_keep_intervals_jitter_and_due_times_across_cycles(db, user, monkeypatch) -> None:
    _configure_key(monkeypatch)
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_scheduler_enabled", True)
    monkeypatch.setattr(settings, "yazio_scheduler_jitter_minutes", 30)
    monkeypatch.setattr(yazio_sync.secrets, "randbelow", lambda maximum: maximum - 1)
    second = User(username="synthetic-second", password_hash="synthetic", timezone="America/New_York")
    db.add(second)
    db.commit()
    connections = [configure_yazio_connection(owner, f"owner{index}@example.com", "synthetic-password",
                                              sync_interval_minutes=interval)
                   for index, (owner, interval) in enumerate([(user, 360), (second, 720)])]
    connections = [db.get(YazioConnection, connection.id) for connection in connections]
    for connection in connections:
        connection.historical_sync_state = "completed"
        connection.next_sync_at = datetime.now(UTC) - timedelta(minutes=1)
    db.commit()
    _mock_domain_transport(monkeypatch, lambda _email, _password, _start, end: {
        "days": {end.isoformat(): {"energy": 1800, "protein": 120, "carb": 190, "fat": 60}},
    })
    waits = []
    assert run_due_yazio_syncs(between_connections=lambda: waits.append(
        yazio_sync.YAZIO_INTER_ACCOUNT_DELAY_SECONDS)) == (2, 2)
    assert waits == [90]
    db.expire_all()
    for connection, interval in zip(connections, [360, 720], strict=True):
        assert connection.next_sync_at - connection.last_success_at == timedelta(minutes=interval + 30)
    persisted = [connection.next_sync_at for connection in connections]
    # A fresh cycle/session after a worker restart must not replay accounts.
    assert run_due_yazio_syncs(between_connections=lambda: pytest.fail("unexpected pacing")) == (0, 0)
    db.expire_all()
    assert [connection.next_sync_at for connection in connections] == persisted


def test_scheduled_yazio_sync_rechecks_due_state_after_account_lock(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    now = datetime(2026, 7, 23, 8, tzinfo=UTC)
    stored.next_sync_at = now + timedelta(hours=1)
    stored.last_attempt_at = None
    db.commit()
    monkeypatch.setattr(settings, "yazio_scheduler_enabled", True)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "synthetic-sdk-secret")
    monkeypatch.setattr(
        yazio_sync,
        "fetch_yazio_domain_transport",
        lambda *_args, **_kwargs: pytest.fail("rescheduled connection reached provider"),
    )

    assert run_scheduled_yazio_sync(connection.id, now=now) is None
    db.refresh(stored)
    assert stored.last_attempt_at is None
    assert stored.next_sync_at.replace(tzinfo=UTC) == now + timedelta(hours=1)


def test_history_queue_rejects_disabled_connection(
    client: TestClient,
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.sync_enabled = False
    db.commit()

    with pytest.raises(YazioConnectionDisabled):
        enqueue_historical_yazio_sync(
            user.id,
            start_day=date(2026, 7, 20),
            end_day=date(2026, 7, 23),
        )

    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    response = client.post(
        "/api/v1/yazio/sync/history/range",
        json={"from_date": "2026-07-20", "end_date": "2026-07-23"},
        headers={"X-CSRF-Token": login.json()["csrf_token"]},
    )
    assert response.status_code == 409


def test_history_range_api_requires_csrf_and_rejects_overlapping_jobs(
    client: TestClient,
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    db.commit()
    login = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "correct-horse-battery-staple"},
    )
    csrf = login.json()["csrf_token"]

    assert client.post("/api/v1/yazio/sync/history/range").status_code == 403
    response = client.post(
        "/api/v1/yazio/sync/history/range",
        json={"from_date": "2026-07-20", "end_date": "2026-07-23"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    assert response.json()["historical_sync"] == {
        "state": "pending",
        "start_date": "2026-07-20",
        "end_date": "2026-07-23",
        "started_at": None,
        "completed_at": None,
        "last_error": None,
    }
    response = client.post(
        "/api/v1/yazio/sync/history/range",
        json={"from_date": "2026-07-20", "end_date": "2026-07-23"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 429
    assert "Retry-After" in response.headers


def test_sdk_sync_records_explicit_provenance_and_imports_aggregate_payload(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    configure_yazio_connection(user, "owner@example.com", "yazio-password")
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "test-sdk-secret")

    def sdk_fetch(email, password, start_day, end_day):
        assert (email, password) == ("owner@example.com", "yazio-password")
        assert (start_day, end_day) == (date(2026, 7, 23), date(2026, 7, 23))
        return {
            "days": {
                "2026-07-23": {
                    "energy": 1800,
                    "protein": 120,
                    "carb": 190,
                    "fat": 60,
                    "activity_energy": 300,
                }
            },
            "weight": {
                "provider-record-1": {
                    "id": "provider-record-1",
                    "date": "2026-07-23",
                    "value": 72.5,
                    "unit": "kg",
                }
            },
        }

    monkeypatch.setattr(
        yazio_sync,
        "fetch_yazio_domain_transport",
        lambda email, password, start_day, end_day: (
            sdk_fetch(email, password, start_day, end_day),
            YazioFoodDiary(
                requested_start_day=date(2026, 7, 23),
                requested_end_day=date(2026, 7, 23),
                consumed_products=(),
                consumed_simple_products=(),
                product_profiles=(),
                daily_summaries=(),
            ),
        ),
    )
    summary = run_manual_yazio_sync(
        user.id,
        sync_days=1,
        now=datetime(2026, 7, 23, 8, tzinfo=UTC),
    )

    assert summary.inserted == 6
    samples = db.scalars(
        select(HealthSample)
        .where(HealthSample.user_id == user.id)
        .order_by(HealthSample.metric_type)
    ).all()
    assert {sample.metric_type: sample.value for sample in samples} == {
        "active_energy_kcal": 300,
        "carbohydrates_g": 190,
        "dietary_energy_kcal": 1800,
        "fat_g": 60,
        "protein_g": 120,
        "weight_kg": 72.5,
    }
    batch = db.scalar(
        select(ImportBatch)
        .where(ImportBatch.user_id == user.id)
        .order_by(ImportBatch.started_at.desc())
        .limit(1)
    )
    assert batch is not None
    assert batch.connector_variant == "sdk-v22"
    assert batch.source_type == "yazio_export_v1"
    assert batch.client_identifier == "yazio-sdk"


@pytest.mark.parametrize("secret", ("", "   "))
def test_credential_validation_requires_effective_sdk_configuration(
    monkeypatch: pytest.MonkeyPatch, secret: str,
) -> None:
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", secret)
    monkeypatch.setattr(
        yazio_sync,
        "validate_yazio_credentials_transport",
        lambda *_args, **_kwargs: pytest.fail("validation reached SDK without config"),
    )

    with pytest.raises(YazioSdkNotConfigured, match="SDK"):
        yazio_sync.validate_yazio_credentials("owner@example.com", "yazio-password")


@pytest.mark.parametrize("operation_key", (None, "synthetic-validation-operation"))
def test_credential_validation_uses_mode_free_sdk_transport(
    monkeypatch: pytest.MonkeyPatch, operation_key: object | None,
) -> None:
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", YAZIO_SDK_CLIENT_SECRET_DEFAULT)
    credentials = []

    def validate(email: str, password: str) -> None:
        credentials.append((email, password))

    monkeypatch.setattr(yazio_sync, "validate_yazio_credentials_transport", validate)

    yazio_sync.validate_yazio_credentials(
        "owner@example.com", "yazio-password", operation_key=operation_key,
    )

    assert credentials == [("owner@example.com", "yazio-password")]


def test_manual_sync_uses_versioned_sdk_default_without_env_override(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    configure_yazio_connection(user, "owner@example.com", "yazio-password")
    monkeypatch.setattr(settings, "yazio_enabled", True)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", YAZIO_SDK_CLIENT_SECRET_DEFAULT)

    _mock_domain_transport(
        monkeypatch,
        lambda _email, _password, _start_day, end_day: {
            end_day.isoformat(): {"daily_summary": {"meals": {}}},
        },
    )

    summary = run_manual_yazio_sync(
        user.id,
        sync_days=1,
        now=datetime(2026, 7, 23, 8, tzinfo=UTC),
    )

    assert summary.status == "completed"


def test_manual_sync_rejects_missing_effective_sdk_configuration(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    configure_yazio_connection(user, "owner@example.com", "yazio-password")
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "")
    monkeypatch.setattr(
        yazio_sync,
        "fetch_yazio_domain_transport",
        lambda *_args, **_kwargs: pytest.fail("manual sync reached provider without SDK config"),
    )

    with pytest.raises(YazioSdkNotConfigured, match="SDK"):
        run_manual_yazio_sync(
            user.id,
            sync_days=1,
            now=datetime(2026, 7, 23, 8, tzinfo=UTC),
        )

def test_scheduler_gate_is_separate_from_manual_sync(
    db: Session,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_key(monkeypatch)
    connection = configure_yazio_connection(user, "owner@example.com", "yazio-password")
    stored = db.get(YazioConnection, connection.id)
    assert stored is not None
    stored.historical_sync_state = "completed"
    stored.next_sync_at = datetime(2026, 7, 23, 7, tzinfo=UTC)
    db.commit()
    monkeypatch.setattr(settings, "yazio_scheduler_enabled", False)
    monkeypatch.setattr(settings, "yazio_sdk_client_secret", "sdk-secret")
    _mock_domain_transport(
        monkeypatch,
        lambda _email, _password, _start_day, end_day: {
            end_day.isoformat(): {"daily_summary": {"meals": {}}},
        },
    )

    assert run_due_yazio_syncs(now=datetime(2026, 7, 23, 8, tzinfo=UTC)) == (0, 0)
    assert (
        run_manual_yazio_sync(
            user.id,
            sync_days=1,
            now=datetime(2026, 7, 23, 8, tzinfo=UTC),
        ).status
        == "completed"
    )
