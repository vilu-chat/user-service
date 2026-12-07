import uuid
from datetime import datetime, timedelta, timezone

from app.events import envelope
from app.models import OutboxEvent


def test_envelope_follows_the_contract():
    event_id = uuid.uuid4()
    data = {"user_id": str(uuid.uuid4()), "deleted_at": "2026-12-03T11:52:00+00:00"}
    # The database returns timestamps in its own time zone, for example Europe/Stockholm in Kubernetes.
    created_at = datetime(2026, 12, 3, 12, 52, tzinfo=timezone(timedelta(hours=1)))
    event = OutboxEvent(event_id=event_id, event_type="user.deleted", payload=data, created_at=created_at)

    assert envelope.build(event, 1) == {
        "id": str(event_id),
        "type": "user.deleted",
        "version": 1,
        "occurred_at": "2026-12-03T11:52:00+00:00",
        "data": data,
    }
