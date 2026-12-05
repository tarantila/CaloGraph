"""Canonical activity source-instance binding helpers."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.models import GoogleHealthConnection, HealthSample, WithingsConnection, YazioConnection
from app.services.analysis_demo import demo_source_instance_id


def activity_candidate_filters(
    db: Session, user_id: UUID, provider_key: str, source_type: str,
) -> tuple[list[ColumnElement[bool]], str | None]:
    source_identifier: str | None = None
    filters: list[ColumnElement[bool]] = [HealthSample.source_type == source_type]
    if provider_key == "yazio":
        yazio_connection = db.scalar(select(YazioConnection).where(YazioConnection.user_id == user_id))
        if yazio_connection is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = yazio_connection.source_identifier
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "google_health":
        google_source_id = db.scalar(select(GoogleHealthConnection.id).where(
            GoogleHealthConnection.user_id == user_id,
            GoogleHealthConnection.state == "active",
        ))
        if google_source_id is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = str(google_source_id)
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "withings":
        withings_source_id = db.scalar(select(WithingsConnection.id).where(
            WithingsConnection.user_id == user_id,
            WithingsConnection.state == "active",
        ))
        if withings_source_id is None:
            raise RuntimeError("selected activity source is unavailable")
        source_identifier = str(withings_source_id)
        filters.append(HealthSample.source_identifier == source_identifier)
    elif provider_key == "analysis_demo":
        source_identifier = str(demo_source_instance_id(user_id))
        filters.append(HealthSample.source_identifier == source_identifier)
    return filters, source_identifier
