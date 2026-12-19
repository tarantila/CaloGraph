"""Synthetic file ownership, consent, replay and bounded dispatch regressions."""

import base64
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import app.expert.runs as runs
from app.ai.connections import ConnectionProblem
from app.ai.consents import AIConsentService
from app.ai.consents_contracts import AIConsentPut
from app.ai.contracts import AIMedia, AIMessage, GenerationRequest, ProviderKind
from app.ai.generation import generate
from app.database import SessionLocal
from app.expert.attachments import MAX_ATTACHMENT_BYTES, AttachmentService, validate_file
from app.expert.chat_contracts import ConversationPut
from app.models import ExpertAttachment, ExpertAttachmentIdentity, User
from tests.test_ai_connections import login
from tests.test_expert_runs import _context, _prepare, _success

PDF = b"%PDF-1.4\n% synthetic test fixture only\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\nsynthetic-test"


def test_file_replay_owner_conversation_limits_and_cascade(db: Session, user: User) -> None:
    service = runs.ExpertRunService(db, owner=user)
    conversation_id = uuid4()
    service.put_conversation(conversation_id, ConversationPut(mode="chat"))
    attachments = AttachmentService(db, owner=user)
    identifier = uuid4()
    saved, created = attachments.put(conversation_id, identifier, name="../synthetic.pdf", media_type="application/pdf", data=PDF)
    assert created and saved.file_name == "synthetic.pdf"
    assert not attachments.put(conversation_id, identifier, name="../synthetic.pdf", media_type="application/pdf", data=PDF)[1]
    with pytest.raises(ValueError):
        attachments.put(conversation_id, identifier, name="different.pdf", media_type="application/pdf", data=PDF)
    other_conversation = uuid4()
    service.put_conversation(other_conversation, ConversationPut(mode="chat"))
    with pytest.raises(ValueError):
        attachments.rows(other_conversation, (identifier,))
    other = User(username="synthetic-attachment-other", password_hash=user.password_hash, timezone="UTC")
    db.add(other)
    db.commit()
    with pytest.raises(ValueError):
        AttachmentService(db, owner=other).rows(conversation_id, (identifier,))
    assert len(attachments.drafts(conversation_id)) == 1
    for index in range(1, 20):
        attachments.put(conversation_id, uuid4(), name=f"synthetic-{index}.pdf", media_type="application/pdf", data=PDF)
    assert len(attachments.drafts(conversation_id)) == 20
    twenty_ids = tuple(item.id for item in attachments.drafts(conversation_id))
    assert len(attachments.rows(conversation_id, twenty_ids)) == 20
    with pytest.raises(ConnectionProblem) as limit_error:
        attachments.put(conversation_id, uuid4(), name="twenty-first.pdf", media_type="application/pdf", data=PDF)
    assert limit_error.value.code == "expert-attachment-limit"
    with pytest.raises(ConnectionProblem) as request_limit_error:
        attachments.rows(conversation_id, (*twenty_ids, uuid4()))
    assert request_limit_error.value.code == "expert-attachment-limit"
    service.delete_conversation(conversation_id)
    assert db.scalar(select(func.count()).select_from(ExpertAttachment)) == 0


@pytest.mark.parametrize("data,media", [(b"<svg>untrusted</svg>", "image/svg+xml"), (PDF, "image/png"), (b"", "application/pdf"), (b"%PDF-" + b"x" * MAX_ATTACHMENT_BYTES, "application/pdf")])
def test_rejects_disallowed_or_oversized_media_without_parsing(data: bytes, media: str) -> None:
    with pytest.raises(ValueError):
        validate_file(data, media)


def test_upload_api_auth_csrf_binary_replay_and_no_external_send(client: TestClient, db: Session, user: User, monkeypatch) -> None:
    conversation_id, identifier = uuid4(), uuid4()
    service = runs.ExpertRunService(db, owner=user)
    service.put_conversation(conversation_id, ConversationPut(mode="chat"))
    path = f"/api/v1/expert/conversations/{conversation_id}/attachments/{identifier}"
    assert client.put(path, content=PDF).status_code == 401
    csrf = login(client)
    assert client.put(path, content=PDF).status_code == 403
    monkeypatch.setattr(runs, "generate", lambda *a, **k: pytest.fail("local file storage must not contact a provider"))
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/pdf", "X-Attachment-Filename": "synthetic-report.pdf"}
    saved = client.put(path, content=PDF, headers=headers)
    assert saved.status_code == 201
    assert saved.json()["byte_size"] == len(PDF)
    assert "data" not in saved.json() and "sha256" not in saved.json() and "user_id" not in saved.json()
    assert client.put(path, content=PDF, headers=headers).status_code == 200
    listed = client.get(f"/api/v1/expert/conversations/{conversation_id}/attachments")
    assert listed.status_code == 200 and len(listed.json()) == 1
    assert client.put(path, content=PDF, headers={**headers, "Content-Length": str(MAX_ATTACHMENT_BYTES + 1)}).status_code == 413
    assert client.delete(path, headers={"X-CSRF-Token": csrf}).status_code == 204

    unknown_id = uuid4()
    unknown_path = f"/api/v1/expert/conversations/{conversation_id}/attachments/{unknown_id}"
    assert client.delete(unknown_path, headers={"X-CSRF-Token": csrf}).status_code == 204
    assert client.put(unknown_path, content=PDF, headers=headers).status_code == 409


def test_delete_api_requires_csrf_ownership_and_revalidates_session(
    client: TestClient, db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from datetime import UTC, datetime

    import app.api.expert_attachments as attachment_api
    from app.models import UserSession

    own_conversation, own_file, other_conversation, other_file = (uuid4() for _ in range(4))
    other = User(username="synthetic-delete-other", password_hash=user.password_hash, timezone="UTC")
    db.add(other)
    db.commit()
    for owner, conversation, identifier in ((user, own_conversation, own_file), (other, other_conversation, other_file)):
        runs.ExpertRunService(db, owner=owner).put_conversation(conversation, ConversationPut(mode="chat"))
        AttachmentService(db, owner=owner).put(
            conversation, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF,
        )
    own_path = f"/api/v1/expert/conversations/{own_conversation}/attachments/{own_file}"
    other_path = f"/api/v1/expert/conversations/{other_conversation}/attachments/{other_file}"
    assert client.delete(own_path).status_code == 401
    csrf = login(client)
    assert client.delete(own_path).status_code == 403
    assert client.delete(other_path, headers={"X-CSRF-Token": csrf}).status_code == 404
    assert db.get(ExpertAttachment, (other.id, other_file)) is not None

    write_operation = attachment_api.attachment_write_operation

    @contextmanager
    def revoke_before_lock(session, owner_id):
        # A logout after the initial CSRF check must be observed under the lock.
        with SessionLocal() as revoker:
            login_session = revoker.scalar(select(UserSession).where(UserSession.user_id == owner_id))
            assert login_session is not None
            login_session.revoked_at = datetime.now(UTC)
            revoker.commit()
        with write_operation(session, owner_id):
            yield

    monkeypatch.setattr(attachment_api, "attachment_write_operation", revoke_before_lock)
    assert client.delete(own_path, headers={"X-CSRF-Token": csrf}).status_code == 401
    assert db.get(ExpertAttachment, (user.id, own_file)) is not None


@pytest.mark.parametrize("method", ["put", "delete"])
def test_postgres_attachment_session_lock_serializes_logout_and_rolls_back(
    client: TestClient, db: Session, user: User, monkeypatch: pytest.MonkeyPatch, method: str,
) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import text, update
    from sqlalchemy.exc import OperationalError

    import app.api.expert_attachments as attachment_api
    from app.models import UserSession

    if db.get_bind().dialect.name != "postgresql":
        pytest.skip("PostgreSQL session row locks require the disposable PostgreSQL test database")
    conversation, identifier = uuid4(), uuid4()
    runs.ExpertRunService(db, owner=user).put_conversation(conversation, ConversationPut(mode="chat"))
    if method == "delete":
        AttachmentService(db, owner=user).put(
            conversation, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF,
        )
    owner_id = user.id
    csrf = login(client)
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/pdf", "X-Attachment-Filename": "synthetic.pdf"}
    path = f"/api/v1/expert/conversations/{conversation}/attachments/{identifier}"

    def perform():
        if method == "put":
            return client.put(path, content=PDF, headers=headers)
        return client.delete(path, headers=headers)

    # A logout or other session writer holding the row first must fail fast.
    with SessionLocal() as blocker:
        assert blocker.scalar(select(UserSession.id).where(UserSession.user_id == owner_id).with_for_update())
        response = perform()
        assert response.status_code == 409
        assert response.json()["type"] == "urn:calograph:problem:user-operation-busy"
        blocker.rollback()

    revalidate = attachment_api._revalidate_locked_session
    protected = []

    def revalidate_and_attempt_logout(request, user_id, session):
        owner = revalidate(request, user_id, session)
        # A concurrent logout's UPDATE cannot revoke this session before the
        # attachment transaction commits. The timeout keeps the test bounded.
        with SessionLocal() as revoker:
            revoker.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError) as failure:
                revoker.execute(update(UserSession).where(UserSession.user_id == user_id).values(revoked_at=datetime.now(UTC)))
            assert getattr(failure.value.orig, "sqlstate", None) == "55P03"
            revoker.rollback()
        protected.append(True)
        return owner

    monkeypatch.setattr(attachment_api, "_revalidate_locked_session", revalidate_and_attempt_logout)
    original = getattr(AttachmentService, method)

    def fail_commit(self, *args, **kwargs):
        def fail():
            self.db.flush()
            raise ConnectionProblem("synthetic-failure", 409, "Synthetic failure")

        with monkeypatch.context() as patch:
            patch.setattr(self.db, "commit", fail)
            return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(AttachmentService, method, fail_commit)
        assert perform().status_code == 409
    with SessionLocal() as verify:
        assert (verify.get(ExpertAttachment, (owner_id, identifier)) is not None) == (method == "delete")
    assert perform().status_code == (201 if method == "put" else 204)
    assert protected == [True, True]
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 204


@pytest.mark.parametrize("deleted_resource", ["conversation", "attachment"])
def test_streamed_upload_cannot_resurrect_deleted_resource(
    client: TestClient, db: Session, user: User, deleted_resource: str,
) -> None:
    conversation_id, attachment_id = uuid4(), uuid4()
    runs.ExpertRunService(db, owner=user).put_conversation(
        conversation_id, ConversationPut(mode="chat"),
    )
    csrf = login(client)
    path = f"/api/v1/expert/conversations/{conversation_id}/attachments/{attachment_id}"
    headers = {
        "X-CSRF-Token": csrf,
        "Content-Type": "application/pdf",
        "X-Attachment-Filename": "synthetic.pdf",
    }

    def delete_during_body():
        # The upload route must not hold a user lock or DB transaction while it
        # waits for this streamed body. The final owner/conversation check wins.
        with SessionLocal() as concurrent_db:
            concurrent_owner = concurrent_db.get(User, user.id)
            assert concurrent_owner is not None
            if deleted_resource == "conversation":
                runs.ExpertRunService(concurrent_db, owner=concurrent_owner).delete_conversation(
                    conversation_id,
                )
            else:
                AttachmentService(concurrent_db, owner=concurrent_owner).delete(
                    conversation_id, attachment_id,
                )
        yield PDF

    response = client.put(path, content=delete_during_body(), headers=headers)
    assert response.status_code == (404 if deleted_resource == "conversation" else 409)
    assert db.get(ExpertAttachment, (user.id, attachment_id)) is None


def test_document_permission_checked_again_at_dispatch_and_kept_for_followups(db: Session, user: User, monkeypatch) -> None:
    conversation_id, payload, _connection = _prepare(db, user)
    identifier = uuid4()
    AttachmentService(db, owner=user).put(conversation_id, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF)
    service = runs.ExpertRunService(db, owner=user)
    with pytest.raises(ValueError):
        service.put_run(conversation_id, uuid4(), payload.model_copy(update={"attachment_ids": (identifier,)}))
    grant = AIConsentService(db, owner=user).get(payload.consent_id)
    put = AIConsentPut(connection_id=grant.connection_id, configuration_version=grant.configuration_version, purpose=grant.purpose, data_domains=grant.data_domains, include_meal_names=grant.include_meal_names, include_attachments=True, history=grant.history, policy_version=grant.policy_version)
    permission, _ = AIConsentService(db, owner=user).put(uuid4(), put)
    document_payload = payload.model_copy(update={"attachment_ids": (identifier,), "consent_id": permission.id})
    run_id = uuid4()
    service.put_run(conversation_id, run_id, document_payload)
    assert not AttachmentService(db, owner=user).drafts(conversation_id)
    with pytest.raises(ValueError):
        AttachmentService(db, owner=user).delete(conversation_id, identifier)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *a, **k: type("Builder", (), {"build": lambda self, _prefs: _context()})())
    calls = []
    def generated(*a, **kwargs):
        calls.append(kwargs["request"])
        return _success(json.dumps({"text": "A synthetic document was supplied.", "findings": [{"kind": "observation", "text": "Unverified uploaded report.", "evidence_ids": ["attachment:" + str(identifier)]}]}))
    monkeypatch.setattr(runs, "generate", generated)
    runs.execute_run(user.id, run_id)
    assert service.get_run(run_id).state == "succeeded"
    assert base64.b64decode(calls[0].messages[-1].attachments[0].data_base64) == PDF
    assert "attachment:<id> in evidence_ids" in calls[0].system_instruction
    assert "valid outside CALOGRAPH_CONTEXT" in calls[0].system_instruction
    assert "CALOGRAPH_ATTACHMENT:<id>" in calls[0].system_instruction
    followup_id = uuid4()
    with pytest.raises(ValueError):
        service.put_run(conversation_id, followup_id, payload)
    service.put_run(conversation_id, followup_id, payload.model_copy(update={"consent_id": permission.id}))
    AIConsentService(db, owner=user).revoke(permission.id)
    runs.execute_run(user.id, followup_id)
    assert service.get_run(followup_id).state == "failed" and len(calls) == 1


def test_followup_can_add_fourth_document_and_retains_prior_successful_files(db: Session, user: User, monkeypatch) -> None:
    conversation_id, payload, _connection = _prepare(db, user)
    attachments = AttachmentService(db, owner=user)
    identifiers = tuple(uuid4() for _ in range(4))
    for index, identifier in enumerate(identifiers[:3]):
        attachments.put(conversation_id, identifier, name=f"synthetic-{index}.pdf", media_type="application/pdf", data=PDF)
    prior = AIConsentService(db, owner=user).get(payload.consent_id)
    permission, _ = AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
        connection_id=prior.connection_id, configuration_version=prior.configuration_version,
        purpose=prior.purpose, data_domains=prior.data_domains, include_meal_names=prior.include_meal_names,
        include_attachments=True, history=prior.history, policy_version=prior.policy_version,
    ))
    service = runs.ExpertRunService(db, owner=user)
    first = payload.model_copy(update={"attachment_ids": identifiers[:3], "consent_id": permission.id})
    first_id = uuid4()
    service.put_run(conversation_id, first_id, first)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *a, **k: type("Builder", (), {"build": lambda self, _prefs: _context()})())
    calls = []
    monkeypatch.setattr(runs, "generate", lambda *a, **kwargs: calls.append(kwargs["request"]) or _success())
    runs.execute_run(user.id, first_id)
    assert service.get_run(first_id).state == "succeeded"
    attachments.put(conversation_id, identifiers[3], name="synthetic-fourth.pdf", media_type="application/pdf", data=PDF)
    second = payload.model_copy(update={"attachment_ids": (identifiers[3],), "consent_id": permission.id})
    second_id = uuid4()
    service.put_run(conversation_id, second_id, second)
    runs.execute_run(user.id, second_id)
    assert service.get_run(second_id).state == "succeeded"
    sent_media = calls[1].messages[-1].attachments
    assert {item.id for item in sent_media} == {str(identifier) for identifier in identifiers}
    assert len(sent_media) == 4


def test_uploads_during_active_run_only_reach_provider_on_explicit_followup(db: Session, user: User, monkeypatch) -> None:
    conversation_id, payload, _connection = _prepare(db, user)
    attachments = AttachmentService(db, owner=user)
    original, queued_draft, running_draft = (uuid4() for _ in range(3))
    attachments.put(conversation_id, original, name="original.pdf", media_type="application/pdf", data=PDF)
    grant = AIConsentService(db, owner=user).get(payload.consent_id)
    permission, _ = AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
        connection_id=grant.connection_id, configuration_version=grant.configuration_version,
        purpose=grant.purpose, data_domains=grant.data_domains, include_meal_names=grant.include_meal_names,
        include_attachments=True, history=grant.history, policy_version=grant.policy_version,
    ))
    service = runs.ExpertRunService(db, owner=user)
    first_id = uuid4()
    service.put_run(conversation_id, first_id, payload.model_copy(update={
        "attachment_ids": (original,), "consent_id": permission.id,
    }))
    assert service.get_run(first_id).state == "queued"
    attachments.put(conversation_id, queued_draft, name="queued.png", media_type="image/png", data=PNG)
    assert {item.id for item in attachments.drafts(conversation_id)} == {queued_draft}
    monkeypatch.setattr(runs, "ContextBuilder", lambda *a, **k: type("Builder", (), {"build": lambda self, _prefs: _context()})())
    requests = []

    def generate_synthetic(*_args, **kwargs):
        requests.append(kwargs["request"])
        if len(requests) == 1:
            assert service.get_run(first_id).state == "running"
            attachments.put(conversation_id, running_draft, name="running.pdf", media_type="application/pdf", data=PDF)
            assert {item.id for item in attachments.drafts(conversation_id)} == {queued_draft, running_draft}
        return _success()

    monkeypatch.setattr(runs, "generate", generate_synthetic)
    runs.execute_run(user.id, first_id)
    first = service.get_run(first_id)
    assert first.state == "succeeded"
    assert [item.id for item in first.attachments] == [original]
    assert [item.id for item in requests[0].messages[-1].attachments] == [str(original)]
    assert len(requests) == 1

    second_id = uuid4()
    service.put_run(conversation_id, second_id, payload.model_copy(update={
        "attachment_ids": (queued_draft, running_draft), "consent_id": permission.id,
    }))
    runs.execute_run(user.id, second_id)
    assert service.get_run(second_id).state == "succeeded"
    assert len(requests) == 2
    media_ids = [item.id for item in requests[1].messages[-1].attachments]
    assert len(media_ids) == 3 and set(media_ids) == {str(original), str(queued_draft), str(running_draft)}


@pytest.mark.parametrize("mutation", ["upload", "delete"])
@pytest.mark.parametrize("routed", [False, True])
def test_attachment_write_allows_run_admission_and_completion(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, mutation: str, routed: bool,
) -> None:
    from app.services.user_operation_lock import (
        UserOperationBusy,
        exclusive_user_lifecycle_operation,
    )
    from tests.test_expert_runs import _queued_with_fallback

    if routed:
        run_id = _queued_with_fallback(db, user)
        conversation_id = runs.ExpertRunService(db, owner=user).get_run(run_id).conversation_id
    else:
        conversation_id, payload, _ = _prepare(db, user, provider_kind="openai_api")
        run_id = uuid4()
        runs.ExpertRunService(db, owner=user).put_run(conversation_id, run_id, payload)
    owner_id = user.id
    attachment_id = uuid4()
    attachments = AttachmentService(db, owner=user)
    if mutation == "delete":
        attachments.put(conversation_id, attachment_id, name="draft.pdf", media_type="application/pdf", data=PDF)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *a, **k: type("Builder", (), {"build": lambda self, _prefs: _context()})())
    provider_calls = []

    def native(*_args, **kwargs):
        kwargs["authorize_send"](())
        provider_calls.append("native")
        return _success(), frozenset()

    def routed_generate(*_args, **_kwargs):
        provider_calls.append("routed")
        if len(provider_calls) == 1:
            raise runs.GenerationFailure("provider_unavailable", fallback_safe=True)
        return _success()

    monkeypatch.setattr(runs, "execute_openai_tool_turns", native)
    monkeypatch.setattr(runs, "generate", routed_generate)
    commit = db.commit
    overlaps = []

    def commit_with_run() -> None:
        # The attachment mutation has acquired both locks but has not committed.
        # Exercise claim, media, native authorization or fallback, and finalization.
        with SessionLocal() as other:
            with pytest.raises(UserOperationBusy), exclusive_user_lifecycle_operation(other, owner_id):
                pass
            other_owner = other.get(User, owner_id)
            assert other_owner is not None
            with pytest.raises(UserOperationBusy):
                AttachmentService(other, owner=other_owner).put(
                    conversation_id, uuid4(), name="concurrent.pdf", media_type="application/pdf", data=PDF,
                )
        runs.execute_run(owner_id, run_id)
        overlaps.append(True)
        commit()

    monkeypatch.setattr(db, "commit", commit_with_run)
    if mutation == "upload":
        attachments.put(conversation_id, attachment_id, name="draft.pdf", media_type="application/pdf", data=PDF)
    else:
        attachments.delete(conversation_id, attachment_id)
    monkeypatch.setattr(db, "commit", commit)
    result = runs.ExpertRunService(db, owner=user).get_run(run_id)
    assert overlaps == [True] and result.state == "succeeded", result.error_code
    assert provider_calls == (["routed", "routed"] if routed else ["native"])
    assert (db.get(ExpertAttachment, (owner_id, attachment_id)) is not None) == (mutation == "upload")


@pytest.mark.parametrize("kind", [ProviderKind.OPENAI_API, ProviderKind.ANTHROPIC, ProviderKind.GEMINI, ProviderKind.LOCAL, ProviderKind.GATEWAY])
def test_media_uses_inline_provider_contracts_without_remote_file_urls(kind: ProviderKind, monkeypatch) -> None:
    from pydantic import SecretStr
    calls = []
    def post(*a, **kwargs):
        calls.append(json.loads(kwargs["request_body"]))
        if kind == ProviderKind.ANTHROPIC:
            return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"}
        if kind == ProviderKind.GEMINI:
            return {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    monkeypatch.setattr("app.ai.generation.fetch_provider_json", post)
    media = tuple(AIMedia(id=str(uuid4()), file_name=name, media_type=mime, data_base64=base64.b64encode(data).decode()) for name, mime, data in [("synthetic.pdf", "application/pdf", PDF), ("synthetic.png", "image/png", PNG)])
    generate(kind, base_url="http://synthetic.invalid/v1", key=SecretStr("synthetic-test-only"), request=GenerationRequest(system_instruction="test", messages=(AIMessage(role="user", content="test", attachments=media),), model_id="synthetic-model"), timeout_seconds=30)
    body = calls[0]
    content = body["contents"][0]["parts"] if kind == ProviderKind.GEMINI else body["messages"][-1]["content"]
    assert len(content) == 5
    assert "CALOGRAPH_ATTACHMENT:" in json.dumps(content)
    if kind == ProviderKind.GEMINI:
        assert content[2]["inlineData"]["mimeType"] == "application/pdf"
    elif kind == ProviderKind.ANTHROPIC:
        assert content[2]["type"] == "document" and content[4]["type"] == "image"
    else:
        assert content[2]["file"]["file_data"].startswith("data:application/pdf;base64,")
        assert content[4]["image_url"]["url"].startswith("data:image/png;base64,")


def test_generation_contract_allows_twenty_media_and_rejects_twenty_one() -> None:
    media = tuple(AIMedia(
        id=str(uuid4()), file_name=f"synthetic-{index}.pdf", media_type="application/pdf",
        data_base64=base64.b64encode(PDF).decode(),
    ) for index in range(20))
    request = GenerationRequest(
        system_instruction="synthetic test", messages=(AIMessage(role="user", content="review these files", attachments=media),),
        model_id="synthetic-model",
    )
    assert len(request.messages[0].attachments) == 20
    with pytest.raises(ValidationError):
        AIMessage(role="user", content="review these files", attachments=(*media, AIMedia(
            id=str(uuid4()), file_name="synthetic-21.pdf", media_type="application/pdf",
            data_base64=base64.b64encode(PDF).decode(),
        )))


def test_upload_slots_are_bounded_and_release_on_errors() -> None:
    from app.ai.connections import ConnectionProblem
    from app.api.expert_attachments import upload_slot
    owner = uuid4()
    with upload_slot(owner):
        with pytest.raises(ConnectionProblem) as error, upload_slot(owner):
            pytest.fail("duplicate upload slot must not be acquired")
        assert error.value.status == 429
        with upload_slot(uuid4()), upload_slot(uuid4()), upload_slot(uuid4()), pytest.raises(ConnectionProblem), upload_slot(uuid4()):
            pytest.fail("global upload cap must be enforced")
    with upload_slot(owner):
        pass


def test_chunked_upload_is_bounded_and_account_deactivation_wins(client: TestClient, db: Session, user: User) -> None:
    from datetime import UTC, datetime
    conversation_id = uuid4()
    runs.ExpertRunService(db, owner=user).put_conversation(conversation_id, ConversationPut(mode="chat"))
    csrf = login(client)
    headers = {"X-CSRF-Token": csrf, "Content-Type": "application/pdf", "X-Attachment-Filename": "synthetic.pdf"}
    path = f"/api/v1/expert/conversations/{conversation_id}/attachments/{uuid4()}"
    def oversized():
        yield PDF
        yield b"x" * MAX_ATTACHMENT_BYTES
    assert client.put(path, content=oversized(), headers=headers).status_code == 413
    def deactivate():
        user.is_active = False
        user.deactivated_at = datetime.now(UTC)
        db.commit()
        yield PDF
    assert client.put(path, content=deactivate(), headers=headers).status_code in (401, 409)
    assert db.scalar(select(func.count()).select_from(ExpertAttachment)) == 0


def test_cancelled_documents_require_explicit_reuse_and_can_be_sent_again_without_reupload(db: Session, user: User, monkeypatch) -> None:
    conversation_id, payload, _ = _prepare(db, user)
    service = AttachmentService(db, owner=user)
    identifiers = tuple(uuid4() for _ in range(3))
    for index, identifier in enumerate(identifiers):
        service.put(conversation_id, identifier, name=f"synthetic-{index}.pdf", media_type="application/pdf", data=PDF)
    previous = AIConsentService(db, owner=user).get(payload.consent_id)
    permission, _ = AIConsentService(db, owner=user).put(uuid4(), AIConsentPut(
        connection_id=previous.connection_id, configuration_version=previous.configuration_version,
        purpose=previous.purpose, data_domains=previous.data_domains, include_meal_names=previous.include_meal_names,
        include_attachments=True, history=previous.history, policy_version=previous.policy_version,
    ))
    request = payload.model_copy(update={"attachment_ids": identifiers, "consent_id": permission.id})
    runs_service = runs.ExpertRunService(db, owner=user)
    original, retried = uuid4(), uuid4()
    runs_service.put_run(conversation_id, original, request)
    runs_service.cancel(original)
    assert service.generation_media(conversation_id, ()) == ()
    assert {item.id for item in service.drafts(conversation_id)} == set(identifiers)
    monkeypatch.setattr(runs, "ContextBuilder", lambda *a, **k: type("Builder", (), {"build": lambda self, _prefs: _context()})())
    calls = []
    def generated(*a, **kwargs):
        calls.append(kwargs["request"])
        return _success()
    monkeypatch.setattr(runs, "generate", generated)
    runs.execute_run(user.id, original)
    assert calls == []
    runs_service.put_run(conversation_id, retried, request)
    runs.execute_run(user.id, retried)
    assert runs_service.get_run(retried).state == "succeeded"
    assert len(calls[0].messages[-1].attachments) == 3
    assert db.scalar(select(func.count()).select_from(ExpertAttachment)) == 3


def test_attachment_delete_reserves_unknown_and_deleted_ids_and_is_account_scoped(db: Session, user: User) -> None:
    service = runs.ExpertRunService(db, owner=user)
    first, second = uuid4(), uuid4()
    service.put_conversation(first, ConversationPut(mode="chat"))
    service.put_conversation(second, ConversationPut(mode="chat"))
    attachments = AttachmentService(db, owner=user)
    unknown = uuid4()
    attachments.delete(first, unknown)
    with pytest.raises(ValueError):
        attachments.put(first, unknown, name="synthetic.pdf", media_type="application/pdf", data=PDF)
    identifier = uuid4()
    attachments.put(first, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF)
    attachments.delete(first, identifier)
    with pytest.raises(ValueError):
        attachments.put(first, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF)
    with pytest.raises(ValueError):
        attachments.put(second, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF)

    stranger = User(username="attachment-receipt-other", password_hash="synthetic-hash", timezone="UTC")
    db.add(stranger)
    db.commit()
    runs.ExpertRunService(db, owner=stranger).put_conversation(first, ConversationPut(mode="chat"))
    created, fresh = AttachmentService(db, owner=stranger).put(
        first, identifier, name="synthetic.pdf", media_type="application/pdf", data=PDF
    )
    assert fresh and created.id == identifier
    assert db.get(ExpertAttachmentIdentity, (user.id, unknown)) is not None


def test_attachment_and_identity_commit_atomically_after_flush(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation = uuid4()
    runs.ExpertRunService(db, owner=user).put_conversation(
        conversation, ConversationPut(mode="chat"),
    )
    identifier = uuid4()
    original_commit = db.commit

    def fail_after_flush() -> None:
        db.flush()
        raise RuntimeError("synthetic commit failure")

    monkeypatch.setattr(db, "commit", fail_after_flush)
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        AttachmentService(db, owner=user).put(
            conversation, identifier, name="synthetic.pdf",
            media_type="application/pdf", data=PDF,
        )
    db.rollback()
    monkeypatch.setattr(db, "commit", original_commit)
    assert db.get(ExpertAttachment, (user.id, identifier)) is None
    assert db.get(ExpertAttachmentIdentity, (user.id, identifier)) is None
    assert AttachmentService(db, owner=user).put(
        conversation, identifier, name="synthetic.pdf",
        media_type="application/pdf", data=PDF,
    )[1]


def test_run_replay_keeps_pre_attachment_empty_payload_hash(db: Session, user: User) -> None:
    conversation_id, payload, _ = _prepare(db, user)
    run_id = uuid4()
    service = runs.ExpertRunService(db, owner=user)
    # Recreate the original wire shape independently of newer optional fields.
    legacy_payload = {
        "kind": payload.kind,
        "message": payload.message,
        "connection_id": str(payload.connection_id),
        "connection_version": payload.connection_version,
        "preferences_version": payload.preferences_version,
        "consent_id": str(payload.consent_id),
    }
    original_hash = __import__("hashlib").sha256(
        json.dumps(legacy_payload, ensure_ascii=False, separators=(",", ":")).encode(),
    ).hexdigest()
    service.put_run(conversation_id, run_id, payload)
    stored = db.get(runs.ExpertRun, (user.id, run_id))
    assert stored is not None and stored.request_hash == original_hash
    assert service.put_run(conversation_id, run_id, payload.model_copy(update={"attachment_ids": ()}))[1] is False


@pytest.mark.parametrize("quota_scope", ["conversation", "account"])
def test_aggregate_byte_quota_rejection_does_not_consume_attachment_id(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, quota_scope: str,
) -> None:
    import app.expert.attachments as attachment_module
    from app.ai.connections import ConnectionProblem

    limit = 2 * len(PDF) - 1
    monkeypatch.setattr(
        attachment_module, "MAX_CONVERSATION_BYTES",
        limit if quota_scope == "conversation" else 4 * len(PDF),
    )
    monkeypatch.setattr(
        attachment_module, "MAX_ACCOUNT_BYTES",
        limit if quota_scope == "account" else 4 * len(PDF),
    )
    conversation_id, target_conversation = uuid4(), uuid4()
    conversations = runs.ExpertRunService(db, owner=user)
    conversations.put_conversation(conversation_id, ConversationPut(mode="chat"))
    if quota_scope == "conversation":
        target_conversation = conversation_id
    else:
        conversations.put_conversation(target_conversation, ConversationPut(mode="chat"))

    other = User(username="synthetic-quota-other", password_hash="synthetic-hash", timezone="UTC")
    db.add(other)
    db.commit()
    other_conversation = uuid4()
    runs.ExpertRunService(db, owner=other).put_conversation(
        other_conversation, ConversationPut(mode="chat"),
    )
    AttachmentService(db, owner=other).put(
        other_conversation, uuid4(), name="other.pdf", media_type="application/pdf", data=PDF,
    )

    service = AttachmentService(db, owner=user)
    first_id, rejected_id = uuid4(), uuid4()
    service.put(conversation_id, first_id, name="first.pdf", media_type="application/pdf", data=PDF)
    with pytest.raises(ConnectionProblem) as error:
        service.put(
            target_conversation, rejected_id, name="next.pdf", media_type="application/pdf", data=PDF,
        )
    assert error.value.code == "expert-attachment-limit"
    db.rollback()
    assert db.get(ExpertAttachmentIdentity, (user.id, rejected_id)) is None
    assert db.get(ExpertAttachment, (user.id, rejected_id)) is None

    service.delete(conversation_id, first_id)
    assert db.get(ExpertAttachmentIdentity, (user.id, first_id)) is not None
    saved, created = service.put(
        target_conversation, rejected_id, name="next.pdf", media_type="application/pdf", data=PDF,
    )
    assert created and saved.id == rejected_id
