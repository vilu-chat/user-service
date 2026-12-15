import uuid

from conftest import ANNA, BOB

ME = "/api/v1/users/me"
RELATIONS = f"{ME}/relations"


def _put(client, as_user, caller, other, **claims):
    return client.put(f"{RELATIONS}/{other}", headers=as_user(caller, **claims))


def _accept(client, as_user, caller, other):
    return client.post(f"{RELATIONS}/{other}/accept", headers=as_user(caller))


def _delete(client, as_user, caller, other):
    return client.delete(f"{RELATIONS}/{other}", headers=as_user(caller))


def test_send_writes_relation_requested_for_the_receiver(client, as_user, make_user, outbox):
    make_user(BOB, username="bob")
    assert _put(client, as_user, ANNA, BOB, name="Anna Andersson").status_code == 201

    (event,) = outbox()
    assert event.event_type == "relation.requested"
    assert event.aggregate_id == BOB  # the user the event is for
    assert event.published_at is None
    assert event.payload == {
        "from_user_id": str(ANNA),
        "from_display_name": "Anna Andersson",
        "from_username": "anna",
        "recipient_user_ids": [str(BOB)],
    }


def test_the_name_comes_from_the_profile_not_from_the_request(client, as_user, make_user, outbox):
    make_user(ANNA, username="anna", display_name="Anna A")
    make_user(BOB, username="bob")
    _put(client, as_user, ANNA, BOB, name="Whatever the token says")

    (event,) = outbox("relation.requested")
    assert event.payload["from_display_name"] == "Anna A"


def test_accept_writes_relation_accepted_for_the_original_sender(client, as_user, make_user, outbox):
    make_user(BOB, username="bob", display_name="Bob B")
    _put(client, as_user, ANNA, BOB)
    assert _accept(client, as_user, BOB, ANNA).status_code == 200

    (event,) = outbox("relation.accepted")
    assert event.aggregate_id == ANNA
    assert event.payload == {
        "by_user_id": str(BOB),
        "by_display_name": "Bob B",
        "by_username": "bob",
        "recipient_user_ids": [str(ANNA)],
    }
    assert [e.event_type for e in outbox()] == ["relation.requested", "relation.accepted"]


def test_accepting_again_writes_no_second_event(client, as_user, make_user, outbox):
    make_user(BOB, username="bob")
    _put(client, as_user, ANNA, BOB)
    _accept(client, as_user, BOB, ANNA)
    assert _accept(client, as_user, BOB, ANNA).status_code == 200  # already contacts: nothing changes
    assert len(outbox("relation.accepted")) == 1


def test_a_username_is_optional(client, as_user, make_user, outbox):
    make_user(BOB, username="bob")
    _put(client, as_user, ANNA, BOB, preferred_username=None)

    (event,) = outbox("relation.requested")
    assert event.payload["from_username"] is None


def test_rejected_requests_write_no_event(client, as_user, make_user, make_relation, outbox):
    make_user(BOB, username="bob")
    make_user(ANNA, username="anna")
    assert _put(client, as_user, ANNA, ANNA).status_code == 400
    assert _put(client, as_user, ANNA, uuid.UUID(int=1)).status_code == 404  # unknown user
    make_relation(ANNA, BOB, "pending")
    assert _put(client, as_user, ANNA, BOB).status_code == 409  # already sent
    assert _put(client, as_user, BOB, ANNA).status_code == 409  # they already sent you one
    assert _accept(client, as_user, ANNA, BOB).status_code == 404  # no request from BOB
    assert outbox() == []


def test_decline_cancel_and_remove_write_no_event(client, as_user, make_user, outbox):
    make_user(BOB, username="bob")
    _put(client, as_user, ANNA, BOB)
    _delete(client, as_user, BOB, ANNA)  # declined: deliberately not notified
    _put(client, as_user, ANNA, BOB)
    _delete(client, as_user, ANNA, BOB)  # cancelled
    _put(client, as_user, ANNA, BOB)
    _accept(client, as_user, BOB, ANNA)
    _delete(client, as_user, ANNA, BOB)  # unfriended

    assert [e.event_type for e in outbox()] == ["relation.requested"] * 3 + ["relation.accepted"]
