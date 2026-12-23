from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.ai.connections import ConnectionProblem, ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.subscription_configuration import (
    SubscriptionConfigurationPut,
    SubscriptionConfigurationService,
)
from app.ai.subscription_readiness import subscription_credential_ready
from app.models import (
    AIActiveConnection,
    AIProviderCheck,
    AIProviderConnection,
    SubscriptionCredential,
    User,
)
from tests.test_ai_connections import login


def _plan(
    db: Session, owner: User, *, enabled: bool = False, model_id: str | None = None,
) -> AIProviderConnection:
    connection = AIProviderConnection(
        user_id=owner.id, id=uuid4(), label="ChatGPT", provider_kind="chatgpt_plan",
        model_id=model_id, base_url=None, enabled=enabled, timeout_seconds=60,
        configuration_version=1,
    )
    db.add(connection)
    db.commit()
    return connection


def _ready(db: Session, owner: User, connection: AIProviderConnection) -> None:
    db.add(SubscriptionCredential(
        user_id=owner.id, connection_id=connection.id, state="ready", credential_version=1,
        encrypted_tokens=b"synthetic-ciphertext", encrypted_binding=b"synthetic-binding",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    ))
    db.commit()


def _check(
    db: Session, owner: User, connection: AIProviderConnection, *, model: str = "gpt-next",
    age: timedelta = timedelta(minutes=1), status: str = "available",
) -> None:
    db.add(AIProviderCheck(
        user_id=owner.id, id=uuid4(), connection_id=connection.id,
        configuration_version=connection.configuration_version,
        privacy_version="connection-metadata-2026-11-13",
        started_at=datetime.now(UTC) - age,
        result={
            "id": str(uuid4()), "connection_id": str(connection.id),
            "configuration_version": connection.configuration_version,
            "privacy_version": "connection-metadata-2026-11-13",
            "started_at": (datetime.now(UTC) - age).isoformat(),
            "completed_at": (datetime.now(UTC) - age / 2).isoformat(),
            "status": status, "models": [model], "models_truncated": False,
            "selected_model_available": True, "model_choices": [], "generation_verified": False,
        },
    ))
    db.commit()


def test_enabled_model_requires_current_credentials_and_explicit_fresh_catalog(
    db: Session, user: User,
) -> None:
    connection = _plan(db, user)
    service = SubscriptionConfigurationService(db, owner=user)
    payload = SubscriptionConfigurationPut(configuration_version=1, model_id="gpt-next", enabled=True)
    with pytest.raises(ConnectionProblem, match="ChatGPT"):
        service.put(connection.id, payload)
    _ready(db, user, connection)
    with pytest.raises(ConnectionProblem) as error:
        service.put(connection.id, payload)
    assert error.value.code == "ai-subscription-model-not-verified"
    _check(db, user, connection)
    configured = service.put(connection.id, payload)
    assert configured.enabled and configured.model_id == "gpt-next"
    assert configured.configuration_version == 2 and configured.has_credential
    active = db.get(AIActiveConnection, user.id)
    assert active is not None and active.connection_id == connection.id
    assert subscription_credential_ready(db, user.id, connection.id)


def test_enabled_configuration_replays_without_requiring_a_new_catalog(db: Session, user: User) -> None:
    connection = _plan(db, user)
    _ready(db, user, connection)
    _check(db, user, connection)
    service = SubscriptionConfigurationService(db, owner=user)
    payload = SubscriptionConfigurationPut(configuration_version=1, model_id="gpt-next", enabled=True)
    configured = service.put(connection.id, payload)
    assert configured.configuration_version == 2
    assert service.put(connection.id, payload) == configured
    assert service.put(connection.id, payload.model_copy(update={"configuration_version": 2})) == configured
    credential = db.get(SubscriptionCredential, (user.id, connection.id))
    assert credential is not None
    credential.state, credential.encrypted_tokens = "reauth_required", None
    db.commit()
    with pytest.raises(ConnectionProblem) as error:
        service.put(connection.id, payload)
    assert error.value.code == "ai-subscription-credential-not-ready"


def test_missing_current_model_can_be_replaced_with_a_listed_alternative(db: Session, user: User) -> None:
    connection = _plan(db, user, enabled=True, model_id="removed-model")
    _ready(db, user, connection)
    _check(db, user, connection, model="gpt-next", status="model_not_listed")
    configured = SubscriptionConfigurationService(db, owner=user).put(connection.id, SubscriptionConfigurationPut(
        configuration_version=1, model_id="gpt-next", enabled=True,
    ))
    assert configured.model_id == "gpt-next" and configured.enabled
    assert configured.configuration_version == 2


def test_unknown_truncated_and_expired_catalog_evidence_does_not_verify_unlisted_model(
    db: Session, user: User,
) -> None:
    connection = _plan(db, user)
    _ready(db, user, connection)
    _check(db, user, connection, model="other-model")
    payload = SubscriptionConfigurationPut(configuration_version=1, model_id="gpt-next", enabled=True)
    with pytest.raises(ConnectionProblem) as error:
        SubscriptionConfigurationService(db, owner=user).put(connection.id, payload)
    assert error.value.code == "ai-subscription-model-not-verified"
    connection.configuration_version = 2
    db.add(AIProviderCheck(
        user_id=user.id, id=uuid4(), connection_id=connection.id, configuration_version=2,
        privacy_version="connection-metadata-2026-11-13",
        started_at=datetime.now(UTC) - timedelta(hours=25),
        result={
            "status": "available", "models": ["gpt-next"],
            "completed_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat(),
        },
    ))
    db.commit()
    with pytest.raises(ConnectionProblem) as error:
        SubscriptionConfigurationService(db, owner=user).put(
            connection.id,
            SubscriptionConfigurationPut(configuration_version=2, model_id="gpt-next", enabled=True),
        )
    assert error.value.code == "ai-subscription-model-not-verified"


def test_disable_and_clear_recover_without_credentials_or_catalog_and_stale_replay_is_exact(
    db: Session, user: User,
) -> None:
    connection = _plan(db, user, enabled=True, model_id="old-model")
    db.add(AIActiveConnection(user_id=user.id, connection_id=connection.id))
    db.commit()
    service = SubscriptionConfigurationService(db, owner=user)
    payload = SubscriptionConfigurationPut(configuration_version=1, model_id=None, enabled=False)
    cleared = service.put(connection.id, payload)
    assert cleared.configuration_version == 2 and not cleared.enabled and cleared.model_id is None
    assert db.get(AIActiveConnection, user.id) is None
    assert service.put(connection.id, payload).configuration_version == 2
    connection.configuration_version = 3
    db.commit()
    with pytest.raises(ConnectionProblem) as error:
        service.put(connection.id, SubscriptionConfigurationPut(
            configuration_version=1, model_id=None, enabled=False,
        ))
    assert error.value.code == "ai-subscription-configuration-version-conflict"


def test_configuration_is_owner_scoped_and_provider_kind_is_immutable(
    db: Session, user: User,
) -> None:
    connection = _plan(db, user)
    other = User(username="other-subscription-config-owner", password_hash="synthetic-only")
    db.add(other)
    db.commit()
    payload = SubscriptionConfigurationPut(configuration_version=1, model_id=None, enabled=False)
    with pytest.raises(ConnectionProblem) as error:
        SubscriptionConfigurationService(db, owner=other).put(connection.id, payload)
    assert error.value.status == 404

    api, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
            label="Synthetic API", provider_kind="openai_api", model_id="synthetic-model", enabled=False,
        ),
    )
    with pytest.raises(ConnectionProblem) as error:
        SubscriptionConfigurationService(db, owner=user).put(api.id, payload)
    assert error.value.status == 409 and error.value.code == "ai-subscription-connection-kind-invalid"


def test_subscription_configuration_endpoint_requires_session_csrf_and_owner(
    client: TestClient, db: Session, user: User,
) -> None:
    connection = _plan(db, user)
    path = f"/api/v1/settings/ai/connections/{connection.id}/subscription/configuration"
    body = {"configuration_version": 1, "model_id": None, "enabled": False}
    assert client.put(path, json=body).status_code == 401
    csrf = login(client)
    assert client.put(path, json=body).status_code == 403
    response = client.put(path, json={**body, "user_id": str(user.id)}, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 422
    assert client.put(path, json=body, headers={"X-CSRF-Token": csrf}).status_code == 200


def test_first_verified_plan_enrolls_but_explicit_routing_off_survives_model_changes(
    db: Session, user: User,
) -> None:
    from app.ai.routing import AIRoutingService
    from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut

    connection = _plan(db, user)
    service = SubscriptionConfigurationService(db, owner=user)
    routing = AIRoutingService(db, owner=user)
    assert routing.get().primary_connection_id is None
    _ready(db, user, connection)
    _check(db, user, connection)
    service.put(connection.id, SubscriptionConfigurationPut(
        configuration_version=1, model_id="gpt-next", enabled=True,
    ))
    current = routing.get()
    assert current.primary_connection_id == connection.id
    routing.put(AIRoutingPut(expected_configuration_version=current.configuration_version, entries=(
        AIRoutingEntryPut(connection_id=connection.id, enabled=False),
    )))
    _check(db, user, connection, model="gpt-other")
    service.put(connection.id, SubscriptionConfigurationPut(
        configuration_version=2, model_id="gpt-other", enabled=True,
    ))
    assert routing.get().primary_connection_id is None
    assert not routing.get().entries[0].enabled
