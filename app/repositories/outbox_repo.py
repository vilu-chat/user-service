import uuid

from sqlalchemy import select

from app.extensions import db
from app.models import OutboxEvent


def add(event: OutboxEvent) -> OutboxEvent:
    db.session.add(event)
    db.session.flush()
    return event


def next_unpublished(event_types: list[str]) -> OutboxEvent | None:
    """The oldest unpublished row of one of these types."""
    return db.session.scalar(
        select(OutboxEvent)
        .where(OutboxEvent.published_at.is_(None), OutboxEvent.event_type.in_(event_types))
        .order_by(OutboxEvent.id)
        .limit(1)
    )


def exists(aggregate_id: uuid.UUID, event_type: str) -> bool:
    query = select(OutboxEvent.id).where(
        OutboxEvent.aggregate_id == aggregate_id, OutboxEvent.event_type == event_type
    )
    return db.session.scalar(query.limit(1)) is not None
