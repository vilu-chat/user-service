import uuid

from sqlalchemy import and_, delete, or_, select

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


def delete_with_profile_of(user_id: uuid.UUID) -> None:
    """Delete the rows whose payload copied this user's display name or username, published or not."""
    db.session.execute(
        delete(OutboxEvent).where(
            or_(
                and_(OutboxEvent.event_type == "user.updated", OutboxEvent.aggregate_id == user_id),
                and_(
                    OutboxEvent.event_type == "relation.requested",
                    OutboxEvent.payload["from_user_id"].astext == str(user_id),
                ),
                and_(
                    OutboxEvent.event_type == "relation.accepted",
                    OutboxEvent.payload["by_user_id"].astext == str(user_id),
                ),
            )
        )
    )
