"""Short, owner-scoped transactions for provisional run text."""

from uuid import UUID, uuid4

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from app.ai.stream_preview import PreviewWriter
from app.database import SessionLocal
from app.models import ExpertRun
from app.services.user_operation_lock import (
    InactiveUserOperation,
    UserOperationBusy,
    shared_user_operation,
)


def clear_run_preview(row: ExpertRun, *, force_version: bool = False) -> None:
    """Invalidate every outstanding writer as part of the terminal transition."""
    if force_version or row.preview_text is not None or row.preview_epoch is not None:
        row.preview_text = None
        row.preview_epoch = None
        row.preview_version = (row.preview_version or 0) + 1


class RunPreview:
    """A private writer for a single claimed run, shared across its tool rounds."""

    def __init__(self, owner_id: UUID, run_id: UUID) -> None:
        self.owner_id = owner_id
        self.run_id = run_id
        self.epoch: UUID | None = None

    def _replace(self, expected: UUID | None, epoch: UUID, value: str | None) -> bool:
        try:
            with SessionLocal() as db, shared_user_operation(db, self.owner_id):
                result = db.execute(
                    update(ExpertRun)
                    .where(
                        ExpertRun.user_id == self.owner_id,
                        ExpertRun.id == self.run_id,
                        ExpertRun.state == "running",
                        ExpertRun.preview_epoch == expected,
                    )
                    .values(
                        preview_epoch=epoch, preview_text=value,
                        preview_version=ExpertRun.preview_version + 1,
                    )
                    .returning(ExpertRun.id)
                    .execution_options(synchronize_session=False)
                )
                updated = result.scalar_one_or_none() is not None
                db.commit()
                return updated
        except (UserOperationBusy, InactiveUserOperation, SQLAlchemyError):
            return False

    def begin(self) -> PreviewWriter | None:
        epoch = uuid4()
        if not self._replace(self.epoch, epoch, None):
            return None
        self.epoch = epoch

        return _RoundPreview(self, epoch)


class _RoundPreview:
    def __init__(self, run: RunPreview, epoch: UUID) -> None:
        self.run = run
        self.epoch = epoch

    def publish(self, value: str) -> None:
        if not isinstance(value, str) or not 1 <= len(value) <= 4000 or "\x00" in value:
            return
        try:
            with SessionLocal() as db, shared_user_operation(db, self.run.owner_id):
                db.execute(
                    update(ExpertRun)
                    .where(
                        ExpertRun.user_id == self.run.owner_id,
                        ExpertRun.id == self.run.run_id,
                        ExpertRun.state == "running",
                        ExpertRun.preview_epoch == self.epoch,
                    )
                    .values(preview_text=value, preview_version=ExpertRun.preview_version + 1)
                    .execution_options(synchronize_session=False)
                )
                db.commit()
        except (UserOperationBusy, InactiveUserOperation, SQLAlchemyError):
            return

    def clear(self) -> None:
        epoch = uuid4()
        if self.run._replace(self.epoch, epoch, None) and self.run.epoch == self.epoch:
            self.run.epoch = epoch
