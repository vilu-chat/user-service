from datetime import timezone

from app.models import OutboxEvent
from app.schemas import EventEnvelopeSchema


def build(event: OutboxEvent, version: int) -> dict:
    """The message published for an outbox row (docs/events.md)."""
    return EventEnvelopeSchema().dump(
        {
            "id": event.event_id,
            "type": event.event_type,
            "version": version,
            "occurred_at": event.created_at.astimezone(timezone.utc),
            "data": event.payload,
        }
    )
