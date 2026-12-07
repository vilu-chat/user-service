import json
from datetime import datetime, timezone

from flask_migrate import downgrade, upgrade
from sqlalchemy import text

from tests.conftest import ANNA, BOB


def test_0004_fills_in_rows_written_before_it(app):
    from app.extensions import db

    deleted_at = datetime(2026, 11, 20, 9, 30, 15, 123456, tzinfo=timezone.utc)
    with app.app_context():
        downgrade(revision="0003")
        try:
            db.session.execute(
                text("INSERT INTO users (id, display_name, deleted_at) VALUES (:id, 'Anna', :deleted_at)"),
                {"id": ANNA, "deleted_at": deleted_at},
            )
            for user_id, event_type, payload in [
                (ANNA, "user.deleted", {"user_id": str(ANNA)}),
                (BOB, "user.updated", {"user_id": str(BOB), "display_name": "Bob"}),
            ]:
                db.session.execute(
                    text(
                        "INSERT INTO outbox_events (aggregate_id, event_type, payload) "
                        "VALUES (:id, :type, CAST(:payload AS jsonb))"
                    ),
                    {"id": user_id, "type": event_type, "payload": json.dumps(payload)},
                )
            db.session.commit()
        finally:
            db.session.remove()  # the migration needs the table lock
            upgrade()

        rows = db.session.execute(text("SELECT event_id, payload FROM outbox_events ORDER BY id")).all()

    (deleted, updated) = rows
    assert deleted.event_id and updated.event_id and deleted.event_id != updated.event_id
    assert datetime.fromisoformat(deleted.payload["deleted_at"]) == deleted_at
    assert updated.payload == {"user_id": str(BOB), "display_name": "Bob"}  # left alone
