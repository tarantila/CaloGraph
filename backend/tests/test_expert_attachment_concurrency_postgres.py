"""Opt-in PostgreSQL coverage for concurrent attachment mutations."""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import engine
from app.models import User
from tests import test_expert_attachments as attachments

POSTGRES_TESTS_ENABLED = (
    os.environ.get("CALOGRAPH_ALLOW_DESTRUCTIVE_POSTGRES_TESTS") == "1"
    and bool(os.environ.get("CALOGRAPH_POSTGRES_TEST_URL"))
)
pytestmark = pytest.mark.skipif(
    not POSTGRES_TESTS_ENABLED,
    reason="isolated PostgreSQL integration tests are not explicitly enabled",
)


@pytest.mark.parametrize("mutation", ["upload", "delete"])
@pytest.mark.parametrize("routed", [False, True])
def test_attachment_mutation_preserves_running_response(
    db: Session, user: User, monkeypatch: pytest.MonkeyPatch, mutation: str, routed: bool,
) -> None:
    assert engine.dialect.name == "postgresql"
    attachments.test_attachment_write_allows_run_admission_and_completion(
        db, user, monkeypatch, mutation=mutation, routed=routed,
    )


@pytest.mark.parametrize("method", ["put", "delete"])
def test_attachment_session_lock_preserves_logout_ordering(
    client: TestClient, db: Session, user: User, monkeypatch: pytest.MonkeyPatch, method: str,
) -> None:
    assert engine.dialect.name == "postgresql"
    attachments.test_postgres_attachment_session_lock_serializes_logout_and_rolls_back(
        client, db, user, monkeypatch, method=method,
    )
