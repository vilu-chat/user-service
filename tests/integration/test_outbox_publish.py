from datetime import datetime

import pytest

from app.services import outbox_service, user_service
from tests.conftest import ANNA, BOB, CECILIA

ME = "/api/v1/users/me"


def publish_all(app, publish):
    with app.app_context():
        count = 0
        while outbox_service.publish_next(publish):
            count += 1
        return count


def test_publishes_user_deleted_in_order_and_skips_other_types(app, client, as_user, outbox):
    client.patch(ME, json={"display_name": "Cecilia C"}, headers=as_user(CECILIA))  # writes user.updated
    client.delete(ME, headers=as_user(BOB))
    client.delete(ME, headers=as_user(ANNA))
    sent = []

    assert publish_all(app, sent.append) == 2

    assert [m["data"]["user_id"] for m in sent] == [str(BOB), str(ANNA)]
    assert [m["id"] for m in sent] == [str(e.event_id) for e in outbox("user.deleted")]
    assert all(e.published_at is not None for e in outbox("user.deleted"))
    assert [e.published_at for e in outbox("user.updated")] == [None]
    assert publish_all(app, sent.append) == 0  # nothing is published twice


def test_a_failed_publish_keeps_the_row_and_its_id(app, client, as_user, outbox):
    client.delete(ME, headers=as_user(ANNA))
    client.delete(ME, headers=as_user(BOB))
    attempts = []

    def refuse(message):
        attempts.append(message["id"])
        raise RuntimeError("not confirmed")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            publish_all(app, refuse)

    assert attempts[0] == attempts[1]  # the same event again; the later one waits its turn
    assert [e.published_at for e in outbox("user.deleted")] == [None, None]


def test_backfill_writes_missing_events_once(app, client, as_user, make_user, db_user, outbox):
    make_user(ANNA, username="anna", deleted=True)  # deleted without an outbox row
    make_user(BOB, username="bob")  # not deleted
    client.delete(ME, headers=as_user(CECILIA))  # already has its row

    with app.app_context():
        assert user_service.backfill_deleted_events() == 1
        assert user_service.backfill_deleted_events() == 0

    events = {e.aggregate_id: e for e in outbox("user.deleted")}
    assert set(events) == {ANNA, CECILIA}
    assert len(outbox("user.deleted")) == 2
    assert events[ANNA].payload["user_id"] == str(ANNA)
    assert datetime.fromisoformat(events[ANNA].payload["deleted_at"]) == db_user(ANNA).deleted_at
    assert events[ANNA].payload["deleted_at"].endswith("+00:00")


def test_relation_events_are_published_in_order_with_user_deleted(app, client, as_user, make_user, outbox):
    make_user(BOB, username="bob")
    client.put(f"/api/v1/users/me/relations/{BOB}", headers=as_user(ANNA))
    client.post(f"/api/v1/users/me/relations/{ANNA}/accept", headers=as_user(BOB))
    client.delete(ME, headers=as_user(CECILIA))
    sent = []

    assert publish_all(app, sent.append) == 3

    assert [m["type"] for m in sent] == ["relation.requested", "relation.accepted", "user.deleted"]
    assert all(m["version"] == 1 for m in sent)
    assert sent[0]["data"]["recipient_user_ids"] == [str(BOB)]
    assert sent[1]["data"]["recipient_user_ids"] == [str(ANNA)]
    published = [e for e in outbox() if e.event_type in outbox_service.PUBLISHED_VERSIONS]  # not the Keycloak row
    assert [m["id"] for m in sent] == [str(e.event_id) for e in published]


def test_only_real_time_events_may_be_dropped_when_unroutable():
    # user.deleted must wait for its consumer; the relation events are only worth something right away.
    assert outbox_service.DROP_WHEN_UNROUTABLE == {"relation.requested", "relation.accepted"}
