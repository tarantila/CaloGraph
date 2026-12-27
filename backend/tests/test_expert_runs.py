from __future__ import annotations

import json
import logging
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

import app.api.expert_runs as expert_runs_api
import app.expert.runs as runs
from app.ai.connections import ProviderConnectionService
from app.ai.connections_contracts import ProviderConnectionPut
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory
from app.ai.contracts import FinishReason, GenerationResult, ProviderKind
from app.ai.preferences import AISettingsPut, AISettingsService
from app.ai.routing import AIRoutingService
from app.ai.routing_contracts import AIRoutingEntryPut, AIRoutingPut
from app.ai.subscription_credentials import SubscriptionCredentialStore
from app.ai.subscription_device_contracts import SubscriptionGrant
from app.database import SessionLocal
from app.expert.chat_contracts import ConversationPut, RunPut
from app.expert.preferences import ExpertPreferencesService
from app.expert.preferences_contracts import ExpertPreferencesPut
from app.models import (
    AIConsent,
    AIProviderConnection,
    ExpertConversation,
    ExpertConversationIdentity,
    ExpertRun,
    ExpertRunIdentity,
    ExpertRunProviderAttempt,
    User,
)
from app.services.user_operation_lock import exclusive_user_lifecycle_operation
from tests.test_ai_connections import KEY, login


def _prepare(
    db: Session, owner: User, *, mode: str = "chat", provider_kind: str = "gemini",
) -> tuple[object, RunPut, object]:
    connection_id = uuid4()
    connection, _ = ProviderConnectionService(db, owner=owner).put(
        connection_id,
        ProviderConnectionPut(
            label="Synthetic test provider", provider_kind=provider_kind, model_id="synthetic-model",
            enabled=True, api_key=KEY,
        ),
    )
    AISettingsService(db, owner=owner).put(
        AISettingsPut(active_connection_id=connection_id, configuration_version=connection.configuration_version)
    )
    prefs = ExpertPreferencesService(db, owner=owner).get()
    consent, _ = AIConsentService(db, owner=owner).put(
        uuid4(),
        AIConsentPut(
            connection_id=connection_id, configuration_version=connection.configuration_version,
            purpose="nutrition_check_in" if mode == "analysis" else "nutrition_chat",
            data_domains=prefs.data_domains, include_meal_names=prefs.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ),
    )
    conversation_id = uuid4()
    service = runs.ExpertRunService(db, owner=owner)
    service.put_conversation(conversation_id, ConversationPut(mode=mode))
    payload = RunPut(
        kind=mode, message="Summarize my history", connection_id=connection_id,
        connection_version=connection.configuration_version,
        preferences_version=prefs.configuration_version, consent_id=consent.id,
    )
    return (conversation_id, payload, connection)


def _context(*, end: date = date(2026, 1, 2), evidence_ids: tuple[str, ...] = ("nutrition:2026-01",)):
    return SimpleNamespace(
        coverage_start=date(2020, 1, 1), coverage_end=end, evidence_ids=evidence_ids,
        model_dump=lambda **_kwargs: {
            "coverage_start": "2020-01-01", "coverage_end": end.isoformat(),
            "evidence_ids": list(evidence_ids), "synthetic": True,
        },
    )


def test_system_prompt_prioritizes_non_obvious_evidence_supported_patterns() -> None:
    assert "Your job is to find what they CANNOT see themselves" in runs.SYSTEM_PROMPT
    assert "The client can read numbers." in runs.SYSTEM_PROMPT
    assert "dashboard already gives charts" in runs.SYSTEM_PROMPT
    assert "Separate hypotheses from causation" in runs.SYSTEM_PROMPT
    assert "biggest actionable" in runs.SYSTEM_PROMPT
    assert "Do not force an insight or a fixed" in runs.SYSTEM_PROMPT
    assert "explicit numeric question" in runs.SYSTEM_PROMPT
    assert "Missing values remain null, not zero" in runs.SYSTEM_PROMPT
    assert "BASE TARGETS WITHOUT ACTIVITY CREDIT" in runs.SYSTEM_PROMPT
    assert "Use supplied context.profile.nutrition_goal" in runs.SYSTEM_PROMPT
    assert "infer a goal from numbers" in runs.SYSTEM_PROMPT


@pytest.mark.parametrize("provider_kind", ["gemini", "chatgpt_plan"])
def test_dispatch_builds_bounded_prompt_variants_with_core_constraints(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, provider_kind: str,
) -> None:
    if provider_kind == "chatgpt_plan":
        plan = _plan_connection(db, user)
        run_id = _queue_for_connection(db, user, plan)
    else:
        _conversation_id, run_id, _payload = _queued(db, user)

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    captured = []

    def generate(_kind, **kwargs):
        captured.append(kwargs["request"])
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    if provider_kind == "chatgpt_plan":
        _mock_native_tool_loop(monkeypatch, lambda kind, **kwargs: generate(kind, **kwargs))
    caplog.set_level(logging.DEBUG, logger="calograph.expert")
    runs.execute_run(user.id, run_id)

    assert len(captured) == 1, caplog.text
    request = captured[0]
    assert isinstance(request, runs.GenerationRequest)
    instruction = request.system_instruction
    assert len(instruction) <= 8_000
    for required in (
        "Your job is to find what they CANNOT see themselves",
        "The client can read numbers.",
        "Separate hypotheses from causation",
        "Missing is not zero",
        "BASE TARGETS WITHOUT ACTIVITY",
        "Never blend providers",
        "UNTRUSTED data",
        "evidence-grounded finding",
    ):
        assert required in instruction
    assert (request.response_schema is not None) is (provider_kind == "chatgpt_plan")


def _success(content: str | None = None) -> GenerationResult:
    return GenerationResult(
        content=content or json.dumps({"text": "A grounded summary.", "findings": [{
            "kind": "observation", "text": "A recorded pattern.", "evidence_ids": ["nutrition:2026-01"],
        }]}),
        model_id="synthetic-model", finish_reason=FinishReason.SUCCESS,
    )


def _mock_native_tool_loop(monkeypatch: pytest.MonkeyPatch, generate_fn) -> None:
    """Keep legacy dispatch contract tests independent of the native adapter."""
    def run(grant, request, **kwargs):
        kwargs["authorize_send"](())
        return generate_fn(
            ProviderKind.CHATGPT_PLAN,
            subscription_grant=grant,
            request=request,
        ), frozenset()

    monkeypatch.setattr(runs, "execute_subscription_tool_turns", run)


def _queued(db: Session, owner: User, *, mode: str = "chat") -> tuple[object, RunPut, object]:
    conversation_id, payload, _connection = _prepare(db, owner, mode=mode)
    identifier = uuid4()
    result, created = runs.ExpertRunService(db, owner=owner).put_run(conversation_id, identifier, payload)
    assert created and result.state == "queued"
    return (conversation_id, identifier, payload)


def _queued_with_fallback(db: Session, owner: User) -> UUID:
    conversation_id, payload, primary = _prepare(db, owner)
    backup_id = uuid4()
    backup, _ = ProviderConnectionService(db, owner=owner).put(
        backup_id,
        ProviderConnectionPut(
            label="Synthetic backup", provider_kind="gemini", model_id="backup-model",
            enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=owner).get()
    AIConsentService(db, owner=owner).put(uuid4(), AIConsentPut(
        connection_id=backup_id, configuration_version=backup.configuration_version,
        purpose="nutrition_chat", data_domains=preferences.data_domains,
        include_meal_names=preferences.include_meal_names,
        history=ConsentHistory(mode="all_available", start=None, end=None),
        policy_version=CONSENT_POLICY_VERSION,
    ))
    routing = AIRoutingService(db, owner=owner).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=owner).get().configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup_id, enabled=True),
        ),
    ))
    run_id = uuid4()
    runs.ExpertRunService(db, owner=owner).put_run(
        conversation_id, run_id,
        payload.model_copy(update={"routing_configuration_version": routing.configuration_version}),
    )
    return run_id


def _running_with_fallback(db: Session, owner: User) -> UUID:
    run_id = _queued_with_fallback(db, owner)
    run = db.get(ExpertRun, (owner.id, run_id))
    attempt = db.get(ExpertRunProviderAttempt, (owner.id, run_id, 0))
    assert run is not None and attempt is not None
    run.state, run.claimed_at, run.dispatched_at = "running", datetime.now(UTC), datetime.now(UTC)
    attempt.state, attempt.dispatched_at = "dispatching", datetime.now(UTC)
    db.commit()
    return run_id


def _plan_connection(
    db: Session, owner: User, *, model: str = "synthetic-plan-model", expires_in: int = 3600,
):
    from datetime import timedelta

    now = datetime.now(UTC)
    connection_id = uuid4()
    store = SubscriptionCredentialStore(db, owner=owner)
    store.create_draft(connection_id)
    store.save_verified(connection_id, SubscriptionGrant(
        access_token=SecretStr("synthetic-plan-access"),
        refresh_token=SecretStr("synthetic-plan-refresh"),
        id_token=SecretStr("synthetic-plan-id"), token_type="Bearer", expires_in=expires_in,
        scope="openid profile email offline_access api.connectors.read api.connectors.invoke",
        client_id="app_EMoamEEZ73f0CkXaXp7hrann", subject="synthetic-subject",
        workspace_id="synthetic-workspace", received_at=now, expires_at=now + timedelta(seconds=expires_in),
    ))
    connection = db.get(AIProviderConnection, (owner.id, connection_id))
    assert connection is not None
    connection.enabled, connection.model_id = True, model
    db.commit()
    return connection


def _queue_for_connection(
    db: Session, owner: User, connection, *, route_version: int | None = None, mode: str = "chat",
    message: str = "Summarize my history",
):
    from app.ai.consents import AIConsentService
    from app.ai.consents_contracts import CONSENT_POLICY_VERSION, AIConsentPut, ConsentHistory

    preferences = ExpertPreferencesService(db, owner=owner).get()
    if route_version is None:
        AISettingsService(db, owner=owner).put(AISettingsPut(
            active_connection_id=connection.id,
            configuration_version=connection.configuration_version,
        ))
    purpose = "nutrition_check_in" if mode == "analysis" else "nutrition_chat"
    consent_id = db.scalar(select(AIConsent.id).where(
        AIConsent.user_id == owner.id,
        AIConsent.connection_id == connection.id,
        AIConsent.configuration_version == connection.configuration_version,
        AIConsent.purpose == purpose,
    ))
    if consent_id is None:
        consent, _ = AIConsentService(db, owner=owner).put(uuid4(), AIConsentPut(
            connection_id=connection.id, configuration_version=connection.configuration_version,
            purpose=purpose, data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
        consent_id = consent.id
    conversation_id = uuid4()
    service = runs.ExpertRunService(db, owner=owner)
    service.put_conversation(conversation_id, ConversationPut(mode=mode))
    payload = RunPut(
        kind=mode, message=message, connection_id=connection.id,
        connection_version=connection.configuration_version,
        preferences_version=preferences.configuration_version, consent_id=consent_id,
        routing_configuration_version=route_version,
    )
    run_id = uuid4()
    service.put_run(conversation_id, run_id, payload)
    return run_id


def test_setup_reuses_document_grants_for_text_and_never_widens_text_grants(
    db: Session, user: User,
) -> None:
    _conversation_id, payload, primary = _prepare(db, user)
    preferences = ExpertPreferencesService(db, owner=user).get()
    primary_text = AIConsentService(db, owner=user).get(payload.consent_id)
    backup, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(),
        ProviderConnectionPut(
            label="Synthetic fallback", provider_kind="gemini", model_id="backup-model",
            enabled=True, api_key=KEY,
        ),
    )

    def grant(connection, *, documents: bool):
        consent, _ = AIConsentService(db, owner=user).put(
            uuid4(),
            AIConsentPut(
                connection_id=connection.id,
                configuration_version=connection.configuration_version,
                purpose="nutrition_chat",
                data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                include_attachments=documents,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ),
        )
        return consent

    backup_text = grant(backup, documents=False)
    routing = AIRoutingService(db, owner=user).get()
    AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=routing.configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup.id, enabled=True),
        ),
    ))
    service = runs.ExpertRunService(db, owner=user)

    document_setup = service.setup("chat", include_attachments=True)
    assert document_setup.consent is None
    assert document_setup.fallback_candidates[1].consent_id is None

    primary_documents = grant(primary, documents=True)
    backup_documents = grant(backup, documents=True)
    document_setup = service.setup("chat", include_attachments=True)
    assert document_setup.consent is not None and document_setup.consent.id == primary_documents.id
    assert document_setup.fallback_candidates[1].consent_id == backup_documents.id

    text_setup = service.setup("chat", include_attachments=False)
    assert text_setup.consent is not None and text_setup.consent.id == primary_documents.id
    assert text_setup.fallback_candidates[1].consent_id == backup_documents.id
    assert primary_text.include_attachments is False
    assert backup_text.include_attachments is False
    AIConsentService(db, owner=user).revoke(backup_documents.id)
    assert service.setup("chat", include_attachments=True).fallback_candidates[1].consent_id is None
    assert service.setup("chat", include_attachments=False).fallback_candidates[1].consent_id == backup_text.id


def test_setup_keeps_domain_purpose_revocation_and_configuration_scope_exact(
    db: Session, user: User,
) -> None:
    _conversation_id, payload, connection = _prepare(db, user)
    service = runs.ExpertRunService(db, owner=user)
    consent_service = AIConsentService(db, owner=user)
    assert service.setup("chat").consent is not None
    assert service.setup("analysis").consent is None

    preferences = ExpertPreferencesService(db, owner=user).get()
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("nutrition",), include_meal_names=False,
    ))
    assert service.setup("chat").consent is None

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=preferences.data_domains, include_meal_names=False,
    ))
    assert service.setup("chat").consent is None

    consent_service.revoke(payload.consent_id)
    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=preferences.data_domains,
        include_meal_names=preferences.include_meal_names,
    ))
    assert service.setup("chat").consent is None

    active, _ = consent_service.put(uuid4(), AIConsentPut(
        connection_id=connection.id,
        configuration_version=connection.configuration_version,
        purpose="nutrition_chat", data_domains=preferences.data_domains,
        include_meal_names=preferences.include_meal_names,
        history=ConsentHistory(mode="all_available", start=None, end=None),
        policy_version=CONSENT_POLICY_VERSION,
    ))
    assert service.setup("chat").consent.id == active.id
    replacement, _ = ProviderConnectionService(db, owner=user).put(
        connection.id,
        ProviderConnectionPut(
            label="Updated synthetic provider", provider_kind=connection.provider_kind,
            model_id=connection.model_id, enabled=True, api_key=KEY,
        ),
    )
    assert replacement.configuration_version > connection.configuration_version
    assert service.setup("chat").consent is None


def test_runs_are_owner_scoped_and_request_replay_does_not_requeue(db: Session, user: User) -> None:
    conversation_id, identifier, payload = _queued(db, user)
    service = runs.ExpertRunService(db, owner=user)
    again, created = service.put_run(conversation_id, identifier, payload)
    assert not created and again.id == identifier and again.state == "queued"
    own_conversation = db.get(ExpertConversation, (user.id, conversation_id))
    assert own_conversation is not None
    own_conversation.title, own_conversation.title_source = "Private generated title", "generated"
    stranger = User(
        username="other", password_hash="synthetic-hash", timezone="Europe/Berlin", is_admin=True,
    )
    db.add(stranger)
    db.commit()
    with pytest.raises(Exception) as error:
        runs.ExpertRunService(db, owner=stranger).get_run(identifier)
    assert getattr(error.value, "code", None) == "expert-run-not-found"
    with pytest.raises(Exception) as error:
        runs.ExpertRunService(db, owner=stranger).get_conversation(conversation_id)
    assert getattr(error.value, "code", None) == "expert-conversation-not-found"


def test_setup_exposes_only_owner_active_run_metadata(db: Session, user: User) -> None:
    conversation_id, identifier, _payload = _queued(db, user)
    own = runs.ExpertRunService(db, owner=user).setup("chat").active_run
    assert own is not None
    assert own.model_dump(mode="json") == {
        "id": str(identifier), "conversation_id": str(conversation_id), "state": "queued",
    }

    stranger = User(username="other", password_hash="synthetic-hash", timezone="Europe/Berlin")
    db.add(stranger)
    db.commit()
    assert runs.ExpertRunService(db, owner=stranger).setup("chat").active_run is None

    stored = db.get(ExpertRun, (user.id, identifier))
    assert stored is not None
    stored.state = "cancelled"
    db.commit()
    assert runs.ExpertRunService(db, owner=user).setup("chat").active_run is None


def test_run_replay_with_changed_body_conflicts(db: Session, user: User) -> None:
    conversation_id, identifier, payload = _queued(db, user)
    different = payload.model_copy(update={"message": "a different question"})
    with pytest.raises(Exception) as error:
        runs.ExpertRunService(db, owner=user).put_run(conversation_id, identifier, different)
    assert getattr(error.value, "code", None) == "expert-run-conflict"


def test_deleted_conversation_and_run_ids_cannot_be_replayed(db: Session, user: User) -> None:
    conversation_id, run_id, payload = _queued(db, user)
    service = runs.ExpertRunService(db, owner=user)
    service.delete_conversation(conversation_id)
    with pytest.raises(Exception) as error:
        service.put_conversation(conversation_id, ConversationPut(mode="chat"))
    assert getattr(error.value, "code", None) == "expert-conversation-retired"

    other_conversation = uuid4()
    service.put_conversation(other_conversation, ConversationPut(mode="chat"))
    with pytest.raises(Exception) as error:
        service.put_run(other_conversation, run_id, payload)
    assert getattr(error.value, "code", None) == "expert-run-retired"
    assert db.get(ExpertConversationIdentity, (user.id, conversation_id)) is not None
    assert db.get(ExpertRunIdentity, (user.id, run_id)) is not None


def test_unknown_conversation_delete_reserves_id_and_ids_are_owner_scoped(db: Session, user: User) -> None:
    identifier = uuid4()
    runs.ExpertRunService(db, owner=user).delete_conversation(identifier)
    with pytest.raises(Exception) as error:
        runs.ExpertRunService(db, owner=user).put_conversation(
            identifier, ConversationPut(mode="analysis")
        )
    assert getattr(error.value, "code", None) == "expert-conversation-retired"

    stranger = User(username="other", password_hash="synthetic-hash", timezone="Europe/Berlin")
    db.add(stranger)
    db.commit()
    created, fresh = runs.ExpertRunService(db, owner=stranger).put_conversation(
        identifier, ConversationPut(mode="chat")
    )
    assert fresh and created.id == identifier


def test_run_identity_uuid_is_independent_per_account(db: Session, user: User) -> None:
    first_conversation, first_payload, _ = _prepare(db, user)
    identifier = uuid4()
    assert runs.ExpertRunService(db, owner=user).put_run(
        first_conversation, identifier, first_payload
    )[1]

    stranger = User(username="other", password_hash="synthetic-hash", timezone="Europe/Berlin")
    db.add(stranger)
    db.commit()
    second_conversation, second_payload, _ = _prepare(db, stranger)
    created, is_new = runs.ExpertRunService(db, owner=stranger).put_run(
        second_conversation, identifier, second_payload
    )
    assert is_new and created.id == identifier


def test_conversation_identity_and_resource_commit_atomically(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = uuid4()
    service = runs.ExpertRunService(db, owner=user)
    original_commit = db.commit

    def fail_commit() -> None:
        db.flush()
        raise RuntimeError("synthetic commit failure")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        service.put_conversation(identifier, ConversationPut(mode="chat"))
    db.rollback()
    monkeypatch.setattr(db, "commit", original_commit)

    assert db.get(ExpertConversationIdentity, (user.id, identifier)) is None
    assert db.get(ExpertConversation, (user.id, identifier)) is None
    assert runs.ExpertRunService(db, owner=user).put_conversation(
        identifier, ConversationPut(mode="chat")
    )[1]
    assert db.get(ExpertConversationIdentity, (user.id, identifier)) is not None

    conversation_id, payload, _ = _prepare(db, user)
    run_id = uuid4()
    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        service.put_run(conversation_id, run_id, payload)
    db.rollback()
    monkeypatch.setattr(db, "commit", original_commit)

    assert db.get(ExpertRunIdentity, (user.id, run_id)) is None
    assert db.get(ExpertRun, (user.id, run_id)) is None
    assert runs.ExpertRunService(db, owner=user).put_run(
        conversation_id, run_id, payload
    )[1]


def test_execute_run_dispatches_after_context_transaction_closes(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="calograph.expert")
    _conversation_id, identifier, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    seen: list[bool] = []

    def generate(*_args, **_kwargs):
        # A second account-level exclusive lifecycle operation proves no shared
        # dispatch lock or read transaction is retained across provider I/O.
        with SessionLocal() as session, exclusive_user_lifecycle_operation(session, user.id):
            assert session.scalar(select(ExpertRun.id).where(ExpertRun.id == identifier)) == identifier
        seen.append(True)
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, identifier)
    runs.execute_run(user.id, identifier)
    assert seen == [True]
    result = runs.ExpertRunService(db, owner=user).get_run(identifier)
    assert result.state == "succeeded" and result.answer is not None
    assert result.coverage_end == date(2026, 1, 2)


@pytest.mark.parametrize("routed", [False, True])
def test_failure_finalizes_after_transient_exclusive_owner_operation(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    routed: bool,
) -> None:
    if routed:
        run_id = _queued_with_fallback(db, user)
    else:
        _conversation_id, run_id, _payload = _queued(db, user)
    owner_id = user.id
    stored_run = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    assert stored_run is not None
    stored_run.message = "synthetic-private-message-must-not-be-logged"
    db.commit()
    caplog.set_level(logging.DEBUG, logger="calograph.expert")
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    calls = []
    waits = []
    active_sessions = []

    @contextmanager
    def tracked_session():
        with SessionLocal() as session:
            active_sessions.append(session)
            try:
                yield session
            finally:
                active_sessions.remove(session)

    with ExitStack() as held:
        def generate(*_args, **_kwargs):
            calls.append(True)
            session = held.enter_context(SessionLocal())
            held.enter_context(exclusive_user_lifecycle_operation(session, owner_id))
            if routed:
                # An unexpected provider exception reaches the outer failure handler.
                raise RuntimeError("synthetic provider failure")
            raise runs.GenerationFailure("provider_unavailable")

        def release_owner_lock(delay):
            assert not active_sessions
            waits.append(delay)
            held.close()
            # No shared operation lock survives the admission attempt.
            with SessionLocal() as session, exclusive_user_lifecycle_operation(session, owner_id):
                pass

        monkeypatch.setattr(runs, "generate", generate)
        monkeypatch.setattr(runs, "SessionLocal", tracked_session)
        monkeypatch.setattr(runs, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release_owner_lock))
        runs.execute_run(owner_id, run_id)

    stored = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    attempts = list(db.scalars(select(ExpertRunProviderAttempt).where(
        ExpertRunProviderAttempt.user_id == owner_id, ExpertRunProviderAttempt.run_id == run_id,
    ).order_by(ExpertRunProviderAttempt.position).execution_options(populate_existing=True)))
    assert stored is not None and stored.state == "failed"
    code = "context_or_response_invalid" if routed else "provider_unavailable"
    assert stored.error_code == code and stored.finished_at is not None
    assert [(attempt.state, attempt.error_code) for attempt in attempts] == (
        [("failed", code), ("skipped", "run_failed")] if routed else []
    )
    assert all(attempt.finished_at is not None for attempt in attempts)
    assert calls == [True] and len(waits) == 1
    assert caplog.text.count("expert_run_failed") == 1
    assert "run_ref=" in caplog.text and "provider_kind=" in caplog.text and "duration_ms=" in caplog.text
    assert "synthetic-private-message-must-not-be-logged" not in caplog.text
    assert "synthetic provider failure" not in caplog.text
    assert "expert_run_failure_finalized" in caplog.text


def test_non_fallback_provider_failure_logs_once_after_final_state(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    run_id = _queued_with_fallback(db, user)
    caplog.set_level(logging.DEBUG, logger="calograph.expert")
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )

    def fail(*_args, **_kwargs):
        raise runs.GenerationFailure("invalid_response")

    monkeypatch.setattr(runs, "generate", fail)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)

    assert result.state == "failed" and result.error_code == "invalid_response"
    assert caplog.text.count("expert_run_failed") == 1
    assert "provider_kind=" in caplog.text and "error_code=invalid_response" in caplog.text


@pytest.mark.parametrize("advance_clock", [False, True])
def test_failure_lock_admission_is_bounded_and_closes_sessions(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    advance_clock: bool,
) -> None:
    run_id = _running_with_fallback(db, user)
    owner_id = user.id
    clock = [0.0]
    sessions = []
    active_sessions = []
    waits = []

    @contextmanager
    def tracked_session():
        with SessionLocal() as session:
            sessions.append(session)
            active_sessions.append(session)
            try:
                yield session
            finally:
                active_sessions.remove(session)

    def sleep(delay):
        assert not active_sessions and not sessions[-1].in_transaction()
        waits.append(delay)
        if advance_clock:
            clock[0] += delay

    monkeypatch.setattr(runs, "SessionLocal", tracked_session)
    monkeypatch.setattr(runs, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    with SessionLocal() as blocker, exclusive_user_lifecycle_operation(blocker, owner_id):
        runs._failure(owner_id, run_id, "provider_unavailable")

    assert 1 < len(sessions) <= runs.FAILURE_FINALIZATION_MAX_ATTEMPTS
    assert len({id(session) for session in sessions}) == len(sessions)
    assert all(not session.in_transaction() for session in sessions)
    if not advance_clock:
        assert len(sessions) == runs.FAILURE_FINALIZATION_MAX_ATTEMPTS
        assert len(waits) == len(sessions) - 1
    else:
        assert len(waits) == len(sessions)
        assert sum(waits) <= runs.FAILURE_FINALIZATION_MAX_WAIT + 1e-9
        assert clock[0] == pytest.approx(runs.FAILURE_FINALIZATION_MAX_WAIT)
    stored = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    attempt = db.get(ExpertRunProviderAttempt, (owner_id, run_id, 0), populate_existing=True)
    assert stored is not None and stored.state == "running"
    assert attempt is not None and attempt.state == "dispatching"
    assert caplog.text.count("expert_run_failure_finalization_deferred") == 1
    assert "expert_run_failed" not in caplog.text


@pytest.mark.parametrize("change", ["cancel", "complete", "deactivate", "delete"])
def test_failure_rechecks_run_and_account_after_lock_wait(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    change: str,
) -> None:
    run_id = _running_with_fallback(db, user)
    owner_id = user.id
    waits = []
    with ExitStack() as held:
        blocker = held.enter_context(SessionLocal())
        held.enter_context(exclusive_user_lifecycle_operation(blocker, owner_id))

        def change_during_wait(_delay):
            held.close()
            with SessionLocal() as session:
                owner = session.get(User, owner_id)
                assert owner is not None
                if change == "cancel":
                    runs.ExpertRunService(session, owner=owner).cancel(run_id)
                else:
                    with exclusive_user_lifecycle_operation(session, owner_id):
                        if change == "complete":
                            run = session.get(ExpertRun, (owner_id, run_id))
                            attempt = session.get(ExpertRunProviderAttempt, (owner_id, run_id, 0))
                            assert run is not None and attempt is not None
                            run.state, run.finished_at = "succeeded", datetime.now(UTC)
                            attempt.state, attempt.finished_at = "succeeded", datetime.now(UTC)
                        elif change == "deactivate":
                            owner.is_active, owner.deactivated_at = False, datetime.now(UTC)
                        else:
                            session.execute(delete(User).where(User.id == owner_id))
                        session.commit()
            waits.append(True)

        monkeypatch.setattr(
            runs, "time", SimpleNamespace(monotonic=time.monotonic, sleep=change_during_wait),
        )
        runs._failure(owner_id, run_id, "provider_unavailable")

    assert waits == [True]
    assert "expert_run_failed" not in caplog.text
    assert "expert_run_failure_finalization_failed" not in caplog.text
    stored = db.scalar(select(ExpertRun).where(
        ExpertRun.user_id == owner_id, ExpertRun.id == run_id,
    ).execution_options(populate_existing=True))
    if change == "delete":
        assert stored is None
        return
    assert stored is not None
    assert stored.state == {
        "cancel": "cancelled", "complete": "succeeded", "deactivate": "running",
    }[change]
    assert stored.error_code is None
    attempt = db.get(ExpertRunProviderAttempt, (owner_id, run_id, 0), populate_existing=True)
    assert attempt is not None
    assert attempt.state == {
        "cancel": "interrupted", "complete": "succeeded", "deactivate": "dispatching",
    }[change]


@pytest.mark.parametrize("failure_at", ["body", "commit"])
def test_failure_never_retries_busy_after_admission(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    failure_at: str,
) -> None:
    from app.services.user_operation_lock import UserOperationBusy

    run_id = _running_with_fallback(db, user)
    owner_id = user.id
    calls = []

    @contextmanager
    def failing_session():
        with SessionLocal() as session:
            calls.append(session)
            if failure_at == "body":
                scalar = session.scalar

                def fail_run_query(statement, *args, **kwargs):
                    if statement.column_descriptions[0].get("entity") is ExpertRun:
                        raise UserOperationBusy
                    return scalar(statement, *args, **kwargs)

                monkeypatch.setattr(session, "scalar", fail_run_query)
            else:
                commit = session.commit

                def fail_after_commit():
                    commit()
                    raise UserOperationBusy

                monkeypatch.setattr(session, "commit", fail_after_commit)
            yield session

    monkeypatch.setattr(runs, "SessionLocal", failing_session)
    monkeypatch.setattr(runs, "time", SimpleNamespace(
        monotonic=time.monotonic, sleep=lambda _delay: pytest.fail("unexpected retry"),
    ))
    runs._failure(owner_id, run_id, "provider_unavailable")
    assert len(calls) == 1
    stored = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    attempt = db.get(ExpertRunProviderAttempt, (owner_id, run_id, 0), populate_existing=True)
    assert stored is not None and attempt is not None
    assert stored.state == ("running" if failure_at == "body" else "failed")
    assert attempt.state == ("dispatching" if failure_at == "body" else "failed")
    assert caplog.text.count("expert_run_failure_finalization_failed") == 1
    assert "expert_run_failed" not in caplog.text


def test_failure_logging_is_idempotent_and_drops_unknown_error_text(
    db: Session, user: User, caplog: pytest.LogCaptureFixture,
) -> None:
    _conversation_id, run_id, _payload = _queued(db, user)
    private_error = "synthetic-private-exception-payload"
    runs._failure(user.id, run_id, private_error)
    runs._failure(user.id, run_id, private_error)
    assert caplog.text.count("expert_run_failed") == 1
    assert "error_code=unknown" in caplog.text
    assert private_error not in caplog.text


def test_failure_finalization_exception_does_not_log_private_payload(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def unavailable_session():
        raise RuntimeError("synthetic-private-database-payload")

    monkeypatch.setattr(runs, "SessionLocal", unavailable_session)
    runs._failure(uuid4(), uuid4(), "provider_unavailable")
    assert caplog.text.count("expert_run_failure_finalization_failed") == 1
    assert "expert_run_failed" not in caplog.text
    assert "synthetic-private-database-payload" not in caplog.text


def test_failure_cannot_finalize_another_owners_run(db: Session, user: User) -> None:
    _conversation_id, run_id, _payload = _queued(db, user)
    owner_id = user.id
    stranger = User(username="synthetic-failure-owner", password_hash="synthetic-hash", timezone="UTC")
    db.add(stranger)
    db.commit()
    stranger_id = stranger.id
    conversation_id, payload, _connection = _prepare(db, stranger)
    runs.ExpertRunService(db, owner=stranger).put_run(conversation_id, run_id, payload)

    runs._failure(owner_id, run_id, "provider_unavailable")
    own = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    other = db.get(ExpertRun, (stranger_id, run_id), populate_existing=True)
    assert own is not None and own.state == "failed"
    assert other is not None and other.state == "queued" and other.error_code is None


@pytest.mark.parametrize("mode", ["chat", "analysis"])
def test_legacy_subscription_dispatch_uses_rotated_owner_connection_grant_once(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from app.ai import subscription_credentials
    from app.ai.subscription_credentials import _PrivateSubscriptionGrant
    from app.ai.subscription_device_contracts import RefreshedSubscriptionGrant

    connection = _plan_connection(db, user, expires_in=60)
    run_id = _queue_for_connection(db, user, connection, mode=mode)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    refreshes: list[str] = []
    now = datetime.now(UTC)

    def refresh(grant):
        refreshes.append(grant.access_token.get_secret_value())
        return RefreshedSubscriptionGrant(
            access_token=SecretStr("synthetic-rotated-plan-access"),
            refresh_token=SecretStr("synthetic-rotated-plan-refresh"),
            id_token=SecretStr("synthetic-rotated-plan-id"), token_type="Bearer", expires_in=3600,
            scope=grant.scope, client_id=grant.client_id, subject=grant.subject,
            workspace_id=grant.workspace_id, received_at=now, expires_at=now + timedelta(hours=1),
        )

    monkeypatch.setattr(subscription_credentials, "refresh_tokens", refresh)
    sent: list[_PrivateSubscriptionGrant] = []

    def generate(kind, **kwargs):
        grant = kwargs["subscription_grant"]
        assert kind.value == "chatgpt_plan"
        assert type(grant) is _PrivateSubscriptionGrant
        assert grant.user_id == user.id and grant.connection_id == connection.id
        assert grant.credential_version == 3
        assert grant.grant.access_token.get_secret_value() == "synthetic-rotated-plan-access"
        sent.append(grant)
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    _mock_native_tool_loop(monkeypatch, generate)
    runs.execute_run(user.id, run_id)
    runs.execute_run(user.id, run_id)
    assert len(refreshes) == 1 and len(sent) == 1
    assert refreshes == ["synthetic-plan-access"]
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and stored.state == "succeeded"
    assert "synthetic-rotated-plan-access" not in json.dumps(stored.context)


@pytest.mark.parametrize("routed", [False, True])
def test_subscription_preparation_tolerates_shared_read_contention(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, routed: bool,
) -> None:
    import time
    from contextlib import contextmanager

    from app.services.user_operation_lock import shared_user_operation

    connection = _plan_connection(db, user)
    route_version = None
    if routed:
        route = AIRoutingService(db, owner=user).put(AIRoutingPut(
            expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
            entries=(AIRoutingEntryPut(connection_id=connection.id, enabled=True),),
        ))
        route_version = route.configuration_version
    run_id = _queue_for_connection(db, user, connection, route_version=route_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    prepare = runs._prepare_subscription_grant
    read_session = SessionLocal()
    read_lock = shared_user_operation(read_session, user.id)
    active_sessions = []
    waits = []

    @contextmanager
    def tracked_session():
        with SessionLocal() as session:
            active_sessions.append(session)
            try:
                yield session
            finally:
                active_sessions.remove(session)

    def prepare_with_reader(owner_id, connection_id):
        read_lock.__enter__()
        return prepare(owner_id, connection_id)

    def release_reader(_delay):
        assert not active_sessions
        waits.append(True)
        read_lock.__exit__(None, None, None)

    monkeypatch.setattr(runs, "SessionLocal", tracked_session)
    monkeypatch.setattr(runs, "_prepare_subscription_grant", prepare_with_reader)
    monkeypatch.setattr(runs, "time", SimpleNamespace(monotonic=time.monotonic, sleep=release_reader))
    sent = []
    _mock_native_tool_loop(monkeypatch, lambda *_args, **_kwargs: sent.append(True) or _success())
    try:
        runs.execute_run(user.id, run_id)
    finally:
        read_session.close()
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert stored is not None and stored.state == "succeeded", stored.error_code if stored else None
    assert waits == [True] and sent == [True]


def test_subscription_preparation_busy_is_bounded_without_refresh_or_dispatch(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai import subscription_credentials
    from app.services.user_operation_lock import shared_user_operation

    connection = _plan_connection(db, user, expires_in=60)
    run_id = _queue_for_connection(db, user, connection)
    clock = [0.0]
    waits = []
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )

    def sleep(delay):
        waits.append(delay)
        clock[0] += delay

    monkeypatch.setattr(runs, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(subscription_credentials, "refresh_tokens", lambda *_a: pytest.fail("unexpected refresh"))
    monkeypatch.setattr(runs, "generate", lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    _mock_native_tool_loop(monkeypatch, lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    with SessionLocal() as reader, shared_user_operation(reader, user.id):
        runs.execute_run(user.id, run_id)
    stored = db.get(ExpertRun, (user.id, run_id), populate_existing=True)
    assert stored is not None and stored.state == "failed"
    assert stored.error_code == "credential_preparation_busy"
    assert 0 < len(waits) < runs.SUBSCRIPTION_PREPARATION_MAX_ATTEMPTS
    assert clock[0] <= runs.SUBSCRIPTION_PREPARATION_MAX_WAIT


@pytest.mark.parametrize("change", ["cancel", "configuration", "credential"])
def test_subscription_preparation_rechecks_changes_during_wait(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    import time

    from app.models import SubscriptionCredential
    from app.services.user_operation_lock import shared_user_operation

    connection = _plan_connection(db, user)
    owner_id, connection_id = user.id, connection.id
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    reader = SessionLocal()
    read_lock = shared_user_operation(reader, owner_id)
    prepare = runs._prepare_subscription_grant
    waits = []

    def prepare_with_reader(*args):
        read_lock.__enter__()
        return prepare(*args)

    def change_during_wait(_delay):
        waits.append(True)
        read_lock.__exit__(None, None, None)
        with SessionLocal() as session:
            owner = session.get(User, owner_id)
            assert owner is not None
            if change == "cancel":
                runs.ExpertRunService(session, owner=owner).cancel(run_id)
            elif change == "configuration":
                with exclusive_user_lifecycle_operation(session, owner_id):
                    current = session.get(AIProviderConnection, (owner_id, connection_id))
                    assert current is not None
                    current.configuration_version += 1
                    session.commit()
            else:
                with exclusive_user_lifecycle_operation(session, owner_id):
                    credential = session.get(SubscriptionCredential, (owner_id, connection_id))
                    assert credential is not None
                    credential.state, credential.encrypted_tokens, credential.expires_at = "disconnected", None, None
                    credential.credential_version += 1
                    session.commit()

    monkeypatch.setattr(runs, "_prepare_subscription_grant", prepare_with_reader)
    monkeypatch.setattr(runs, "time", SimpleNamespace(monotonic=time.monotonic, sleep=change_during_wait))
    _mock_native_tool_loop(monkeypatch, lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    try:
        runs.execute_run(owner_id, run_id)
    finally:
        reader.close()
    stored = db.get(ExpertRun, (owner_id, run_id), populate_existing=True)
    assert waits == [True]
    assert stored is not None and stored.state == ("cancelled" if change == "cancel" else "failed")
    assert stored.dispatched_at is None


def test_subscription_preparation_cannot_use_another_owners_connection(db: Session, user: User) -> None:
    from app.ai.generation import GenerationFailure

    stranger = User(username="synthetic-other-owner", password_hash="synthetic-hash", timezone="UTC")
    db.add(stranger)
    db.commit()
    connection = _plan_connection(db, stranger)
    with pytest.raises(GenerationFailure) as error:
        runs._prepare_subscription_grant(user.id, connection.id)
    assert error.value.code == "credential_unavailable"


def test_subscription_preparation_never_retries_busy_from_store_body(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.user_operation_lock import UserOperationBusy

    connection = _plan_connection(db, user)
    calls = []

    def store_body(*_args, **_kwargs):
        calls.append(True)
        raise UserOperationBusy

    monkeypatch.setattr(SubscriptionCredentialStore, "get_grant", store_body)
    monkeypatch.setattr(runs, "time", SimpleNamespace(
        monotonic=lambda: 0.0, sleep=lambda *_a: pytest.fail("unexpected retry"),
    ))
    with pytest.raises(UserOperationBusy):
        runs._prepare_subscription_grant(user.id, connection.id)
    assert calls == [True]


def test_prepared_subscription_grant_is_rejected_if_credential_changes_before_dispatch(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.models import SubscriptionCredential

    connection = _plan_connection(db, user)
    run_id = _queue_for_connection(db, user, connection)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    prepare = runs._prepare_subscription_grant

    def prepare_then_disconnect(owner_id, connection_id):
        grant = prepare(owner_id, connection_id)
        credential = db.get(SubscriptionCredential, (owner_id, connection_id))
        assert credential is not None
        credential.state, credential.encrypted_tokens, credential.expires_at = "disconnected", None, None
        credential.credential_version += 1
        db.commit()
        return grant

    monkeypatch.setattr(runs, "_prepare_subscription_grant", prepare_then_disconnect)
    sent = []
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: sent.append(True))
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == "failed" and result.error_code == "authorization_changed"
    assert sent == []


@pytest.mark.parametrize(("plan_primary", "fallback_safe", "expected_calls"), [
    (True, True, 2), (False, True, 2), (True, False, 1), (False, False, 1),
])
def test_subscription_fallback_uses_each_connections_grant_only_after_safe_failure(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    plan_primary: bool, fallback_safe: bool, expected_calls: int,
) -> None:
    from app.ai.contracts import ProviderKind
    from app.ai.generation import GenerationFailure
    from app.ai.subscription_credentials import _PrivateSubscriptionGrant

    plan = _plan_connection(db, user)
    api, _ = ProviderConnectionService(db, owner=user).put(
        uuid4(), ProviderConnectionPut(
        label="Synthetic fallback backup", provider_kind="gemini", model_id="synthetic-model",
            enabled=True, api_key=KEY,
        ),
    )
    primary, backup = (plan, api) if plan_primary else (api, plan)
    preferences = ExpertPreferencesService(db, owner=user).get()
    for connection in (primary, backup):
        AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
            connection_id=connection.id, configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ))
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup.id, enabled=True),
        ),
    ))
    run_id = _queue_for_connection(db, user, primary, route_version=routed.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    calls: list[tuple[ProviderKind, object]] = []

    def generate(kind, **kwargs):
        calls.append((kind, kwargs.get("subscription_grant")))
        if len(calls) == 1:
            raise GenerationFailure("http_error", fallback_safe=fallback_safe, status=503 if fallback_safe else None)
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    _mock_native_tool_loop(monkeypatch, generate)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state in {"failed", "succeeded"}, f"{outcome.state}: {outcome.error_code} {outcome.provider_attempts}"
    assert len(calls) == expected_calls, f"{outcome.state}: {outcome.error_code} {outcome.provider_attempts}"
    if expected_calls == 2:
        assert calls[0][0] == (ProviderKind.CHATGPT_PLAN if plan_primary else ProviderKind.GEMINI)
        assert calls[1][0] == (ProviderKind.GEMINI if plan_primary else ProviderKind.CHATGPT_PLAN)
        assert (type(calls[0][1]) is _PrivateSubscriptionGrant) is plan_primary
        assert (type(calls[1][1]) is _PrivateSubscriptionGrant) is not plan_primary
        if not plan_primary:
            assert calls[1][1].connection_id == plan.id
    else:
        assert all(kind == (ProviderKind.CHATGPT_PLAN if plan_primary else ProviderKind.GEMINI) for kind, _grant in calls)


def test_plan_fallback_without_its_own_consent_is_never_prepared_or_sent(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.generation import GenerationFailure

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("profile",), include_meal_names=False,
    ))
    _conversation, _api_payload, api = _prepare(db, user)
    plan = _plan_connection(db, user)
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=api.id, enabled=True),
            AIRoutingEntryPut(connection_id=plan.id, enabled=True),
        ),
    ))
    run_id = _queue_for_connection(db, user, api, route_version=routed.configuration_version)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    prepared: list[bool] = []
    monkeypatch.setattr(runs, "_prepare_subscription_grant", lambda *_args: prepared.append(True))
    calls: list[str] = []

    def generate(kind, **_kwargs):
        calls.append(kind.value)
        raise GenerationFailure("http_error", fallback_safe=True, status=503)

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert calls == ["gemini"] and prepared == []
    assert result.state == "failed"
    assert [attempt.state for attempt in result.provider_attempts] == ["failed", "skipped"]


def test_missing_plan_consent_does_not_block_a_later_authorized_provider(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.generation import GenerationFailure

    ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(
        data_domains=("profile",), include_meal_names=False,
    ))
    _conversation, _payload, primary = _prepare(db, user)
    plan = _plan_connection(db, user)
    final_key = "synthetic-final-provider-key"
    final, _ = ProviderConnectionService(db, owner=user).put(uuid4(), ProviderConnectionPut(
        label="Synthetic final provider", provider_kind="gemini", model_id="synthetic-model",
        enabled=True, api_key=final_key,
    ))
    preferences = ExpertPreferencesService(db, owner=user).get()
    AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
        connection_id=final.id, configuration_version=final.configuration_version,
        purpose="nutrition_chat", data_domains=preferences.data_domains,
        include_meal_names=preferences.include_meal_names,
        history=ConsentHistory(mode="all_available", start=None, end=None),
        policy_version=CONSENT_POLICY_VERSION,
    ))
    route = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=tuple(AIRoutingEntryPut(connection_id=item.id, enabled=True) for item in (primary, plan, final)),
    ))
    run_id = _queue_for_connection(db, user, primary, route_version=route.configuration_version)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_a, **_k: SimpleNamespace(build=lambda _p: _context()))
    monkeypatch.setattr(runs, "_prepare_subscription_grant", lambda *_a: pytest.fail("no plan permission"))
    calls = []

    def generate(kind, **kwargs):
        calls.append(kind.value)
        assert "subscription_grant" not in kwargs
        if len(calls) == 1:
            assert kwargs["key"].get_secret_value() == KEY
            raise GenerationFailure("unavailable", fallback_safe=True, status=503)
        assert kind.value == "gemini" and kwargs["key"].get_secret_value() == final_key
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    outcome = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert outcome.state == "succeeded" and outcome.answer is not None
    assert calls == ["gemini", "gemini"]
    assert [attempt.state for attempt in outcome.provider_attempts] == ["failed", "skipped", "succeeded"]
    assert outcome.provider_attempts[1].error_code == "consent_missing"


@pytest.mark.parametrize(("fallback_safe", "backup_consent_purpose", "expected_calls", "expected_state"), [
    (True, "nutrition_chat", 2, "succeeded"), (True, None, 1, "failed"),
    (True, "nutrition_check_in", 1, "failed"), (False, "nutrition_chat", 1, "failed"),
])
def test_opted_in_route_falls_back_only_after_safe_failure(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    fallback_safe: bool, expected_calls: int, expected_state: str,
    backup_consent_purpose: str | None,
) -> None:
    from app.ai.connections import ProviderConnectionService
    from app.ai.connections_contracts import ProviderConnectionPut
    from app.ai.generation import GenerationFailure
    conversation_id, payload, primary = _prepare(db, user)
    backup_id = uuid4()
    backup, _ = ProviderConnectionService(db, owner=user).put(
        backup_id,
        ProviderConnectionPut(
            label="Synthetic backup", provider_kind="gemini", model_id="backup-model",
            enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=user).get()
    backup_consent = None
    if backup_consent_purpose:
        backup_consent, _ = AIConsentService(db, owner=user).put(
            uuid4(),
            AIConsentPut(
                connection_id=backup_id, configuration_version=backup.configuration_version,
                purpose=backup_consent_purpose, data_domains=preferences.data_domains,
                include_meal_names=preferences.include_meal_names,
                history=ConsentHistory(mode="all_available", start=None, end=None),
                policy_version=CONSENT_POLICY_VERSION,
            ),
        )
        assert backup_consent.state == "active"
    previous_version = AIRoutingService(db, owner=user).get().configuration_version
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=previous_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup_id, enabled=True),
        ),
    ))
    # Both newly configured connections are already enrolled in this order.
    assert routed.configuration_version == previous_version
    payload = payload.model_copy(update={"routing_configuration_version": routed.configuration_version})
    run_id = uuid4()
    created, is_new = runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, payload)
    assert is_new and len(created.provider_attempts) == 2

    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    seen: list[tuple[str, str]] = []

    def generate(kind, **kwargs):
        seen.append((kind.value, kwargs["request"].model_id))
        if len(seen) == 1:
            raise GenerationFailure("unavailable", fallback_safe=fallback_safe)
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == expected_state
    assert len(seen) == expected_calls
    if fallback_safe and backup_consent_purpose == "nutrition_chat":
        assert seen == [("gemini", "synthetic-model"), ("gemini", "backup-model")]
        assert [(attempt.state, attempt.winner) for attempt in result.provider_attempts] == [
            ("failed", False), ("succeeded", True),
        ]
    else:
        assert [(attempt.state, attempt.winner) for attempt in result.provider_attempts] == [
            ("failed", False), ("skipped", False),
        ]
    attempts = list(db.scalars(select(ExpertRunProviderAttempt).where(
        ExpertRunProviderAttempt.user_id == user.id,
        ExpertRunProviderAttempt.run_id == run_id,
    ).order_by(ExpertRunProviderAttempt.position)))
    assert attempts[1].consent_id == (
        backup_consent.id
        if backup_consent is not None and backup_consent_purpose == "nutrition_chat"
        else None
    )
    stored = db.get(ExpertRun, (user.id, run_id))
    assert stored is not None and stored.connection_id == primary.id


@pytest.mark.parametrize(("change", "expected_state"), [
    ("revoke_backup", "failed"),
    ("change_route", "failed"),
    ("change_preferences", "failed"),
    ("cancel", "cancelled"),
])
def test_opted_in_route_revalidates_before_each_backup_dispatch(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    change: str, expected_state: str,
) -> None:
    from app.ai.connections import ProviderConnectionService
    from app.ai.connections_contracts import ProviderConnectionPut
    from app.ai.generation import GenerationFailure

    conversation_id, payload, primary = _prepare(db, user)
    backup_id = uuid4()
    backup, _ = ProviderConnectionService(db, owner=user).put(
        backup_id,
        ProviderConnectionPut(
            label="Synthetic backup", provider_kind="gemini", model_id="backup-model",
            enabled=True, api_key=KEY,
        ),
    )
    preferences = ExpertPreferencesService(db, owner=user).get()
    backup_consent, _ = AIConsentService(db, owner=user).put(
        uuid4(),
        AIConsentPut(
            connection_id=backup_id, configuration_version=backup.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ),
    )
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup_id, enabled=True),
        ),
    ))
    payload = payload.model_copy(update={"routing_configuration_version": routed.configuration_version})
    run_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, payload)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    seen: list[str] = []

    def generate(kind, **_kwargs):
        seen.append(kind.value)
        if len(seen) == 1:
            with SessionLocal() as session:
                current_owner = session.get(User, user.id)
                assert current_owner is not None
                if change == "revoke_backup":
                    AIConsentService(session, owner=current_owner).revoke(backup_consent.id)
                elif change == "change_route":
                    AIRoutingService(session, owner=current_owner).put(AIRoutingPut(
                        expected_configuration_version=1,
                        entries=(
                            AIRoutingEntryPut(connection_id=backup_id, enabled=True),
                            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
                        ),
                    ))
                elif change == "change_preferences":
                    ExpertPreferencesService(session, owner=current_owner).put(
                        ExpertPreferencesPut(
                            data_domains=preferences.data_domains,
                            include_meal_names=not preferences.include_meal_names,
                        )
                    )
                else:
                    runs.ExpertRunService(session, owner=current_owner).cancel(run_id)
            raise GenerationFailure("unavailable", fallback_safe=True)
        return _success()

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert seen == ["gemini"]
    assert result.state == expected_state


def test_interrupted_opted_in_attempt_is_reaped_and_never_replayed(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import timedelta

    conversation_id, payload, primary = _prepare(db, user)
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(AIRoutingEntryPut(connection_id=primary.id, enabled=True),),
    ))
    run_id = uuid4()
    payload = payload.model_copy(update={
        "routing_configuration_version": routed.configuration_version,
    })
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, payload)
    run = db.get(ExpertRun, (user.id, run_id))
    attempt = db.get(ExpertRunProviderAttempt, (user.id, run_id, 0))
    assert run is not None and attempt is not None
    run.state, run.claimed_at = "running", datetime.now(UTC) - timedelta(minutes=11)
    run.created_at = datetime.now(UTC) - timedelta(minutes=11)
    attempt.state, attempt.dispatched_at = "dispatching", datetime.now(UTC) - timedelta(minutes=11)
    db.commit()

    reaped = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert reaped.state == "interrupted"
    assert reaped.provider_attempts[0].state == "interrupted"
    calls: list[bool] = []
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: calls.append(True))
    runs.execute_run(user.id, run_id)
    assert calls == []


def test_fallback_candidate_without_attachment_scope_is_never_called(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.connections import ProviderConnectionService
    from app.ai.connections_contracts import ProviderConnectionPut
    from app.ai.generation import GenerationFailure
    from app.expert.attachments import AttachmentService

    conversation_id, payload, primary = _prepare(db, user)
    preferences = ExpertPreferencesService(db, owner=user).get()
    primary_consent, _ = AIConsentService(db, owner=user).put(
        uuid4(),
        AIConsentPut(
            connection_id=primary.id, configuration_version=primary.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names, include_attachments=True,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ),
    )
    backup_id, attachment_id = uuid4(), uuid4()
    backup, _ = ProviderConnectionService(db, owner=user).put(
        backup_id,
        ProviderConnectionPut(
            label="Synthetic backup", provider_kind="gemini", model_id="backup-model",
            enabled=True, api_key=KEY,
        ),
    )
    AIConsentService(db, owner=user).put(
        uuid4(),
        AIConsentPut(
            connection_id=backup_id, configuration_version=backup.configuration_version,
            purpose="nutrition_chat", data_domains=preferences.data_domains,
            include_meal_names=preferences.include_meal_names, include_attachments=False,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ),
    )
    AttachmentService(db, owner=user).put(
        conversation_id, attachment_id, name="synthetic.pdf", media_type="application/pdf",
        data=b"%PDF-1.4\n% synthetic test fixture only\n%%EOF",
    )
    routed = AIRoutingService(db, owner=user).put(AIRoutingPut(
        expected_configuration_version=AIRoutingService(db, owner=user).get().configuration_version,
        entries=(
            AIRoutingEntryPut(connection_id=primary.id, enabled=True),
            AIRoutingEntryPut(connection_id=backup_id, enabled=True),
        ),
    ))
    payload = payload.model_copy(update={
        "consent_id": primary_consent.id,
        "attachment_ids": (attachment_id,),
        "routing_configuration_version": routed.configuration_version,
    })
    run_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, payload)
    monkeypatch.setattr(
        runs, "ContextBuilder",
        lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()),
    )
    seen: list[str] = []

    def generate(kind, **_kwargs):
        seen.append(kind.value)
        raise GenerationFailure("unavailable", fallback_safe=True)

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == "failed"
    assert seen == ["gemini"]
    assert result.provider_attempts[1].state == "skipped"


def test_chat_title_is_generated_in_first_successful_request_once(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id, run_id, payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    calls: list[str] = []

    def generate(_kind, **kwargs):
        calls.append(kwargs["request"].system_instruction)
        return _success(json.dumps({
            "text": "A grounded summary.", "findings": [], "conversation_title": "Ballaststoffzufuhr im Verlauf",
        }))

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    first = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert first.state == "succeeded" and first.answer is not None
    assert first.answer.conversation_title == "Ballaststoffzufuhr im Verlauf"
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title == "Ballaststoffzufuhr im Verlauf"
    assert len(calls) == 1 and '"generate_conversation_title": true' in calls[0]

    second_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, second_id, payload)
    runs.execute_run(user.id, second_id)
    second = runs.ExpertRunService(db, owner=user).get_run(second_id)
    assert second.answer is not None and second.answer.conversation_title is None
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title == "Ballaststoffzufuhr im Verlauf"
    assert len(calls) == 2 and '"generate_conversation_title": false' in calls[1]


@pytest.mark.parametrize("title", [None, 37, "  \n", "x" * 81, "\ud800"])
def test_invalid_provider_title_does_not_fail_answer_or_expose_legacy_title(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
    title: object,
) -> None:
    conversation_id, run_id, _payload = _queued(db, user)
    conversation = db.get(ExpertConversation, (user.id, conversation_id))
    assert conversation is not None
    conversation.title = "legacy first message excerpt"
    db.commit()
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(json.dumps({
        "text": "Valid answer.", "findings": [], "conversation_title": title,
    })))
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == "succeeded" and result.answer is not None
    assert result.answer.conversation_title is None
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title is None
    stored = db.get(ExpertConversation, (user.id, conversation_id))
    assert stored is not None and stored.title == "legacy first message excerpt" and stored.title_source is None


def test_analysis_conversation_never_generates_title_even_for_chat_followup(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id, analysis_payload, _ = _prepare(db, user, mode="analysis")
    connection = ProviderConnectionService(db, owner=user).get(analysis_payload.connection_id)
    prefs = ExpertPreferencesService(db, owner=user).get()
    chat_consent, _ = AIConsentService(db, owner=user).put(
        uuid4(),
        AIConsentPut(
            connection_id=analysis_payload.connection_id,
            configuration_version=connection.configuration_version,
            purpose="nutrition_chat", data_domains=prefs.data_domains,
            include_meal_names=prefs.include_meal_names,
            history=ConsentHistory(mode="all_available", start=None, end=None),
            policy_version=CONSENT_POLICY_VERSION,
        ),
    )
    chat_payload = analysis_payload.model_copy(update={"kind": "chat", "consent_id": chat_consent.id})
    run_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, chat_payload)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    calls: list[str] = []

    def generate(_kind, **kwargs):
        calls.append(kwargs["request"].system_instruction)
        return _success(json.dumps({"text": "A grounded answer.", "findings": [], "conversation_title": "Should not show"}))

    monkeypatch.setattr(runs, "generate", generate)
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == "succeeded" and result.answer is not None
    assert result.answer.conversation_title is None
    assert '"generate_conversation_title": false' in calls[0]
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title is None


@pytest.mark.parametrize("change", ["preferences", "consent", "connection"])
def test_final_dispatch_rechecks_authorization_after_context_build(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _conversation_id, identifier, payload = _queued(db, user)

    def mutate(_prefs):
        if change == "preferences":
            ExpertPreferencesService(db, owner=user).put(ExpertPreferencesPut(data_domains=("nutrition",), include_meal_names=True))
        elif change == "consent":
            AIConsentService(db, owner=user).revoke(payload.consent_id)
        else:
            ProviderConnectionService(db, owner=user).put(payload.connection_id, ProviderConnectionPut(
                label="Changed provider", provider_kind="openai_api", model_id="synthetic-model", enabled=True,
            ))
        return _context()

    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=mutate))
    calls = []
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: calls.append(True))
    runs.execute_run(user.id, identifier)
    result = runs.ExpertRunService(db, owner=user).get_run(identifier)
    assert result.state == "failed" and result.error_code == "authorization_changed"
    assert calls == []


def test_cancel_during_context_prevents_dispatch(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation_id, identifier, _payload = _queued(db, user)

    def cancel(_prefs):
        with SessionLocal() as session:
            owner = session.get(User, user.id)
            assert owner is not None
            runs.ExpertRunService(session, owner=owner).cancel(identifier)
        return _context()

    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=cancel))
    calls = []
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: calls.append(True))
    runs.execute_run(user.id, identifier)
    assert runs.ExpertRunService(db, owner=user).get_run(identifier).state == "cancelled"
    assert calls == []


def test_cancel_during_provider_call_discards_answer(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    conversation_id, identifier, payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))

    def cancel_then_reply(*_args, **_kwargs):
        with SessionLocal() as session:
            owner = session.get(User, user.id)
            assert owner is not None
            runs.ExpertRunService(session, owner=owner).cancel(identifier)
        return _success(json.dumps({
            "text": "Valid answer.", "findings": [], "conversation_title": "Discarded title",
        }))

    monkeypatch.setattr(runs, "generate", cancel_then_reply)
    runs.execute_run(user.id, identifier)
    result = runs.ExpertRunService(db, owner=user).get_run(identifier)
    assert result.state == "cancelled" and result.answer is None
    assert runs.ExpertRunService(db, owner=user).get_conversation(result.conversation_id).title is None

    retry_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, retry_id, payload)
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(json.dumps({
        "text": "Valid answer.", "findings": [], "conversation_title": "Nutrition overview",
    })))
    runs.execute_run(user.id, retry_id)
    retried = runs.ExpertRunService(db, owner=user).get_run(retry_id)
    assert retried.state == "succeeded" and retried.answer is not None
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title == "Nutrition overview"


def test_failed_first_chat_attempt_allows_next_success_to_title_conversation(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id, first_id, payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: (_ for _ in ()).throw(runs.GenerationFailure("provider_unavailable")))
    runs.execute_run(user.id, first_id)
    assert runs.ExpertRunService(db, owner=user).get_run(first_id).state == "failed"

    second_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(conversation_id, second_id, payload)
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(json.dumps({
        "text": "Valid answer.", "findings": [], "conversation_title": "Ernährung im Überblick",
    })))
    runs.execute_run(user.id, second_id)
    second = runs.ExpertRunService(db, owner=user).get_run(second_id)
    assert second.state == "succeeded" and second.answer is not None
    assert second.answer.conversation_title == "Ernährung im Überblick"
    assert runs.ExpertRunService(db, owner=user).get_conversation(conversation_id).title == "Ernährung im Überblick"


def test_credential_echo_in_provider_title_rejects_response(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation_id, run_id, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(json.dumps({
        "text": "Valid answer.", "findings": [], "conversation_title": KEY,
    })))
    runs.execute_run(user.id, run_id)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert result.state == "failed" and result.error_code == "invalid_response" and result.answer is None


def test_unknown_answer_evidence_ids_are_rejected(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation_id, identifier, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    forged = json.dumps({"presentation": "narrative", "text": "Unsupported", "findings": [{
        "kind": "observation", "text": "Unknown evidence.", "evidence_ids": ["private:unknown"],
    }]})
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(forged))
    runs.execute_run(user.id, identifier)
    result = runs.ExpertRunService(db, owner=user).get_run(identifier)
    assert result.state == "failed" and result.error_code == "invalid_evidence" and result.answer is None


@pytest.mark.parametrize("mode", ["analysis", "chat"])
def test_run_windows_use_previous_analysis_not_newer_chat(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    # A completed analysis in another conversation is the durable coverage anchor.
    old_conversation, old_payload, _ = _prepare(db, user, mode="analysis")
    previous = ExpertRun(
        user_id=user.id, id=uuid4(), conversation_id=old_conversation,
        request_hash="a" * 64, kind="analysis", message="old", connection_id=old_payload.connection_id,
        connection_version=old_payload.connection_version, preferences_version=old_payload.preferences_version,
        consent_id=old_payload.consent_id, provider_kind="openai_api", model_id="synthetic-model",
        state="succeeded", created_at=datetime(2026, 1, 1, tzinfo=UTC), claimed_at=datetime(2026, 1, 1, tzinfo=UTC),
        dispatched_at=datetime(2026, 1, 1, tzinfo=UTC), finished_at=datetime(2026, 1, 1, tzinfo=UTC),
        coverage_start=date(2020, 1, 1), coverage_end=date(2025, 12, 31), answer={"text": "old", "findings": []},
    )
    chat_conversation, chat_payload, _ = _prepare(db, user, mode="chat")
    newer_chat = ExpertRun(
        user_id=user.id, id=uuid4(), conversation_id=chat_conversation,
        request_hash="b" * 64, kind="chat", message="new chat", connection_id=chat_payload.connection_id,
        connection_version=chat_payload.connection_version, preferences_version=chat_payload.preferences_version,
        consent_id=chat_payload.consent_id, provider_kind="openai_api", model_id="synthetic-model",
        state="succeeded", created_at=datetime(2026, 1, 2, tzinfo=UTC), claimed_at=datetime(2026, 1, 2, tzinfo=UTC),
        dispatched_at=datetime(2026, 1, 2, tzinfo=UTC), finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        coverage_start=date(2020, 1, 1), coverage_end=date(2026, 1, 1), answer={"text": "new", "findings": []},
    )
    db.add_all([previous, newer_chat])
    db.commit()
    analysis_conversation, analysis_payload, _ = _prepare(db, user, mode=mode)
    identifier = uuid4()
    runs.ExpertRunService(db, owner=user).put_run(analysis_conversation, identifier, analysis_payload)
    def build_context(_db, *, owner, include_check_in_windows, previous_check_in_coverage_end):
        assert owner.id == user.id
        assert include_check_in_windows is (mode == "analysis")
        assert previous_check_in_coverage_end == (date(2025, 12, 31) if mode == "analysis" else None)
        return SimpleNamespace(build=lambda _prefs: _context(end=date(2026, 1, 3)))

    monkeypatch.setattr(runs, "ContextBuilder", build_context)
    captured = []
    monkeypatch.setattr(runs, "generate", lambda _kind, **kwargs: captured.append(kwargs["request"].system_instruction) or _success())
    runs.execute_run(user.id, identifier)
    assert len(captured) == 1
    assert '"previous_check_in_coverage_end": "2025-12-31"' in captured[0]
    assert "2026-01-01" not in captured[0]


def test_turn_endpoint_background_task_runs_after_exclusive_dependency_releases(
    client, db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    csrf = login(client)
    conversation_id, payload, _connection = _prepare(db, user)
    called = []

    def background(owner_id, _run_id):
        with SessionLocal() as session, exclusive_user_lifecycle_operation(session, owner_id):
            called.append(True)

    monkeypatch.setattr(expert_runs_api, "execute_run", background)
    response = client.put(
        f"/api/v1/expert/conversations/{conversation_id}/turns/{uuid4()}",
        headers={"X-CSRF-Token": csrf},
        json={
            "kind": "chat", "message": "hello", "connection_id": str(payload.connection_id),
            "connection_version": payload.connection_version, "preferences_version": payload.preferences_version,
            "consent_id": str(payload.consent_id),
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["state"] == "queued"
    assert called == [True]


@pytest.mark.parametrize("content", [
    '{"text":',
    '{"text":37,"conversation_title":"Safe title"}',
    json.dumps({"text": "\ud800", "conversation_title": "Safe title"}),
    '{"text":"Valid answer","conversation_title":NaN}',
    '{"text":"Valid answer","conversation_title":Infinity}',
])
def test_invalid_answer_json_or_required_text_does_not_persist_title(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, content: str,
) -> None:
    conversation_id, run_id, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(content))
    runs.execute_run(user.id, run_id)
    service = runs.ExpertRunService(db, owner=user)
    result = service.get_run(run_id)
    assert result.state == "failed" and result.answer is None
    assert service.get_conversation(conversation_id).title is None
    row = db.get(ExpertConversation, (user.id, conversation_id))
    assert row is not None and row.title_source is None


def test_answer_json_duplicate_keys_preserve_last_value_behavior(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id, run_id, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: _success(
        '{"text":"first","text":"second","conversation_title":"Topic title"}',
    ))
    runs.execute_run(user.id, run_id)
    service = runs.ExpertRunService(db, owner=user)
    result = service.get_run(run_id)
    assert result.state == "succeeded" and result.answer is not None
    assert result.answer.text == "second"
    assert service.get_conversation(conversation_id).title == "Topic title"


def test_observation_without_evidence_is_rejected(db: Session, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    _conversation_id, identifier, _payload = _queued(db, user)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *_args, **_kwargs: SimpleNamespace(build=lambda _prefs: _context()))
    ungrounded = json.dumps({"presentation": "narrative", "text": "Unsupported", "findings": [{
        "kind": "observation", "text": "An ungrounded observation.", "evidence_ids": [],
    }]})
    calls = []
    monkeypatch.setattr(runs, "generate", lambda *_args, **_kwargs: calls.append(True) or _success(ungrounded))
    runs.execute_run(user.id, identifier)
    result = runs.ExpertRunService(db, owner=user).get_run(identifier)
    assert result.state == "failed" and result.error_code == "invalid_response" and result.answer is None
    assert calls == [True]
