from collections.abc import Callable
from datetime import datetime, timezone

from app.events import envelope
from app.extensions import db
from app.repositories import outbox_repo
from app.services import user_service

# The event types that are published, with the version of their payload (docs/events.md). Rows of
# other types stay in the outbox: nothing consumes them yet.
PUBLISHED_VERSIONS = {user_service.USER_DELETED: 1}


def publish_next(publish: Callable[[dict], None]) -> bool:
    """Publish the oldest waiting event and mark it published. Returns False when nothing is waiting.

    `publish` must raise unless the broker confirmed the message; the row then stays unpublished.
    Delivery is at-least-once: a crash between the confirm and the commit publishes the event again,
    with the same id.
    """
    event = outbox_repo.next_unpublished(list(PUBLISHED_VERSIONS))
    if event is None:
        return False
    publish(envelope.build(event, PUBLISHED_VERSIONS[event.event_type]))
    event.published_at = datetime.now(timezone.utc)
    db.session.commit()
    return True
