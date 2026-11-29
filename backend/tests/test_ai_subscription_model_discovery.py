from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.ai import probes, subscription_models
from app.ai.connections import ConnectionProblem
from app.ai.probes_contracts import CONNECTION_PRIVACY_VERSION, ConnectionCheckPut
from app.ai.subscription_credentials import SubscriptionCredentialStore
from app.ai.subscription_device_contracts import RefreshedSubscriptionGrant, SubscriptionGrant
from app.models import AIProviderCheck, AIProviderConnection, SubscriptionCredential
from tests.test_ai_connections import PATH, login

CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


def make_grant(*, access: str = "synthetic-access", expires_in: int = 3600) -> SubscriptionGrant:
    now = datetime.now(UTC)
    return SubscriptionGrant(
        access_token=SecretStr(access), refresh_token=SecretStr("synthetic-refresh"),
        id_token=SecretStr("synthetic-id"), token_type="Bearer", expires_in=expires_in,
        scope="openid profile email offline_access api.connectors.read api.connectors.invoke",
        client_id=CLIENT_ID, subject="synthetic-subject", workspace_id="synthetic-workspace",
        received_at=now, expires_at=now + timedelta(seconds=expires_in),
    )


def setup_plan(db, user, *, model_id: str | None = None, connected: bool = True):
    connection_id = uuid4()
    store = SubscriptionCredentialStore(db, owner=user)
    store.create_draft(connection_id)
    connection = db.get(AIProviderConnection, (user.id, connection_id))
    assert connection is not None
    connection.model_id = model_id
    db.commit()
    if connected:
        store.save_verified(connection_id, make_grant())
    return connection_id, ConnectionCheckPut(
        configuration_version=connection.configuration_version,
        privacy_version=CONNECTION_PRIVACY_VERSION,
    )


def test_plan_check_uses_fixed_subscription_catalog_and_returns_friendly_choices(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user, model_id="gpt-next")
    seen = {}

    def fetch(access, workspace, *, timeout_seconds):
        seen.update(access=access, workspace=workspace, timeout=timeout_seconds)
        assert not db.in_transaction()
        return {"models": [
            {"slug": "gpt-next", "display_name": "GPT Next", "visibility": "list"},
            {"slug": "hidden", "display_name": "Hidden", "visibility": "private"},
        ]}

    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", fetch)
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "available"
    assert result.models == ("gpt-next",)
    assert [(item.id, item.display_name) for item in result.model_choices] == [("gpt-next", "GPT Next")]
    assert result.selected_model_available is True and not result.generation_verified
    assert seen == {"access": "synthetic-access", "workspace": "synthetic-workspace", "timeout": 30}
    body = result.model_dump_json()
    assert all(secret not in body for secret in ("synthetic-access", "synthetic-refresh", "synthetic-id", "synthetic-subject", "synthetic-workspace", CLIENT_ID))


def test_catalog_reflection_and_malformed_or_duplicate_visible_models_are_safe(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user)
    service = probes.ProviderCheckService(db, owner=user)
    reflected = [
        {"models": [{"slug": "ok", "display_name": "OK", "visibility": "list", "nested": {"debug": value}}]}
        for value in (
            "synthetic-access", "synthetic-refresh", "synthetic-id", "synthetic-subject",
            "synthetic-workspace", CLIENT_ID,
        )
    ]
    for body in (*reflected,
        {"models": [{"slug": "bad id", "display_name": "Bad", "visibility": "list"}]},
        {"models": [{"slug": "same", "display_name": "One", "visibility": "list"}, {"slug": "same", "display_name": "Two", "visibility": "list"}]},
        {"models": "bad"},
    ):
        monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *args, body=body, **kwargs: body)
        result = service.put(connection_id, uuid4(), request)
        assert result.status == "invalid_response"
        assert not result.models and not result.model_choices
        assert all(value not in result.model_dump_json() for value in (
            "synthetic-access", "synthetic-refresh", "synthetic-id", "synthetic-subject", "synthetic-workspace", CLIENT_ID,
        ))


def test_catalog_truncation_and_selected_availability_are_truthful(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user, model_id="newest")
    body = {"models": [
        {"slug": f"model-{index}", "display_name": f"Model {index}", "visibility": "list"}
        for index in range(101)
    ]}
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *args, **kwargs: body)
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "available" and result.models_truncated
    assert len(result.model_choices) == 100 and result.selected_model_available is None

    connection = db.get(AIProviderConnection, (user.id, connection_id))
    assert connection is not None
    connection.model_id = "model-100"
    connection.configuration_version += 1
    db.commit()
    refreshed_request = ConnectionCheckPut(
        configuration_version=connection.configuration_version,
        privacy_version=CONNECTION_PRIVACY_VERSION,
    )
    visible_later = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), refreshed_request)
    assert visible_later.selected_model_available is True and visible_later.models_truncated
    assert len(visible_later.models) == 100 and "model-100" in visible_later.models
    assert visible_later.model_choices[-1].id == "model-100"


def test_distinct_model_ids_can_share_a_provider_display_name(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user)
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *args, **kwargs: {
        "models": [
            {"slug": "model-latest", "display_name": "Model", "visibility": "list"},
            {"slug": "model-snapshot", "display_name": "Model", "visibility": "list"},
        ],
    })
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "available" and result.models == ("model-latest", "model-snapshot")
    assert [choice.display_name for choice in result.model_choices] == ["Model", "Model"]


@pytest.mark.parametrize("pagination", [{"has_more": True}, {"next_cursor": "synthetic-page-two"}])
def test_provider_pagination_cannot_prove_a_selected_model_is_unavailable(db, user, monkeypatch, pagination):
    connection_id, request = setup_plan(db, user, model_id="not-on-first-page")
    calls = []

    def fetch(*args, **kwargs):
        calls.append(True)
        return {
            "models": [{"slug": "first", "display_name": "First", "visibility": "list"}],
            **pagination,
        }

    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", fetch)
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "available" and result.models_truncated
    assert result.selected_model_available is None and result.models == ("first",)
    assert len(calls) == 1


def test_unready_grant_and_wrong_owner_never_start_catalog_request(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user, connected=False)
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *args, **kwargs: pytest.fail("no grant means no network"))
    assert probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request).status == "credential_unavailable"

    from app.models import User
    other = User(username="other-subscription-discovery", password_hash="synthetic")
    db.add(other)
    db.commit()
    with pytest.raises(ConnectionProblem) as error:
        probes.ProviderCheckService(db, owner=other).put(connection_id, uuid4(), request)
    assert error.value.status == 404


def test_plan_check_rest_requires_session_csrf_and_current_privacy_ack(client: TestClient, db, user, monkeypatch):
    connection_id, request = setup_plan(db, user)
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *_args, **_kwargs: {
        "models": [{"slug": "gpt-next", "display_name": "GPT Next", "visibility": "list"}],
    })
    url = f"{PATH}/{connection_id}/checks/{uuid4()}"
    assert client.put(url, json=request.model_dump()).status_code == 401
    csrf = login(client)
    headers = {"X-CSRF-Token": csrf}
    assert client.put(url, json=request.model_dump()).status_code == 403
    invalid = {**request.model_dump(), "privacy_version": "old"}
    assert client.put(url, headers=headers, json=invalid).status_code == 422
    response = client.put(url, headers=headers, json=request.model_dump())
    assert response.status_code == 200
    assert response.json()["model_choices"] == [{"id": "gpt-next", "display_name": "GPT Next"}]
    assert all(value not in response.text for value in (
        "synthetic-access", "synthetic-refresh", "synthetic-id", "synthetic-subject", "synthetic-workspace", CLIENT_ID,
    ))


@pytest.mark.parametrize("model_id", [None, "missing-model"])
def test_disconnect_makes_latest_check_unusable(db, user, monkeypatch, model_id):
    connection_id, request = setup_plan(db, user, model_id=model_id)
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *args, **kwargs: {"models": []})
    service = probes.ProviderCheckService(db, owner=user)
    result = service.put(connection_id, uuid4(), request)
    assert result.status == ("available" if model_id is None else "model_not_listed")
    store = SubscriptionCredentialStore(db, owner=user)
    store._revoke = lambda _grant: True
    store.disconnect(connection_id)
    latest = service.latest(connection_id)
    assert latest is not None and latest.status == "credential_unavailable" and not latest.model_choices


@pytest.mark.parametrize("stale_component", ["configuration", "credential"])
def test_state_changed_during_catalog_fetch_cannot_publish_available_result(db, user, monkeypatch, stale_component):
    connection_id, request = setup_plan(db, user)
    credential = db.get(SubscriptionCredential, (user.id, connection_id))
    connection = db.get(AIProviderConnection, (user.id, connection_id))
    assert credential is not None and connection is not None

    def change_state(_access, _workspace, *, timeout_seconds):
        if stale_component == "credential":
            credential.state = "disconnected"
            credential.encrypted_tokens = None
        else:
            connection.configuration_version += 1
        db.commit()
        return {"models": [{"slug": "model", "display_name": "Model", "visibility": "list"}]}

    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", change_state)
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "credential_unavailable" and not result.model_choices


def test_near_expiry_refresh_is_single_use_and_check_replay_does_not_repeat_io(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user, connected=False)
    store = SubscriptionCredentialStore(db, owner=user)
    store.save_verified(connection_id, make_grant(expires_in=60))
    refreshed = RefreshedSubscriptionGrant(
        access_token=SecretStr("rotated-access"), refresh_token=SecretStr("rotated-refresh"),
        id_token=SecretStr("rotated-id"), token_type="Bearer", expires_in=3600,
        scope="openid profile email offline_access api.connectors.read api.connectors.invoke",
        client_id=CLIENT_ID, subject="synthetic-subject", workspace_id="synthetic-workspace",
        received_at=datetime.now(UTC), expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    refresh_calls = []
    import app.ai.subscription_credentials as credentials
    monkeypatch.setattr(credentials, "refresh_tokens", lambda previous: refresh_calls.append(previous.access_token.get_secret_value()) or refreshed)
    catalog_calls = []
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda access, *_args, **_kwargs: catalog_calls.append(access) or {"models": []})
    service = probes.ProviderCheckService(db, owner=user)
    check_id = uuid4()
    first = service.put(connection_id, check_id, request)
    replay = service.put(connection_id, check_id, request)
    assert first == replay and first.status == "available"
    assert refresh_calls == ["synthetic-access"] and catalog_calls == ["rotated-access"]
    current = db.get(SubscriptionCredential, (user.id, connection_id), populate_existing=True)
    assert current is not None and current.state == "ready" and current.credential_version == 3


def test_plan_catalog_failure_does_not_leak_exception_or_private_values(db, user, monkeypatch):
    connection_id, request = setup_plan(db, user)
    monkeypatch.setattr(subscription_models, "fetch_chatgpt_subscription_models", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("synthetic-workspace")))
    result = probes.ProviderCheckService(db, owner=user).put(connection_id, uuid4(), request)
    assert result.status == "invalid_response"
    persisted = db.scalar(select(AIProviderCheck).where(AIProviderCheck.connection_id == connection_id))
    assert persisted is not None and "synthetic-workspace" not in str(persisted.result)
