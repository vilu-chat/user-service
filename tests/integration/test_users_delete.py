import threading
import uuid
from datetime import datetime

import pytest

from tests.conftest import ANNA, BOB, CECILIA

ME = "/api/v1/users/me"


def make_user(client, as_user, user=ANNA, name="Anna"):
    assert client.get(ME, headers=as_user(user, name=name)).status_code == 200


def assert_account_deleted(response):
    assert response.status_code == 403
    body = response.get_json()
    assert body["code"] == 403
    assert body["status"] == "Forbidden"
    assert body["error_code"] == "account_deleted"
    assert body["message"]


def test_delete_returns_204_and_soft_deletes(client, as_user, db_user):
    make_user(client, as_user)
    response = client.delete(ME, headers=as_user(ANNA))
    assert response.status_code == 204
    assert response.data == b""

    user = db_user(ANNA)
    assert user is not None  # soft delete: the row stays
    assert user.deleted_at is not None


def test_get_and_patch_me_return_403_account_deleted(client, as_user):
    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))
    assert_account_deleted(client.get(ME, headers=as_user(ANNA)))
    assert_account_deleted(client.patch(ME, json={"bio": "back?"}, headers=as_user(ANNA)))


def test_delete_writes_one_user_deleted_row(client, as_user, db_user, outbox):
    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))

    (event,) = outbox("user.deleted")
    assert str(event.aggregate_id) == str(ANNA)
    assert isinstance(event.event_id, uuid.UUID)
    assert set(event.payload) == {"user_id", "deleted_at"}  # no personal data
    assert event.payload["user_id"] == str(ANNA)
    assert datetime.fromisoformat(event.payload["deleted_at"]) == db_user(ANNA).deleted_at
    assert event.published_at is None


def test_second_delete_is_idempotent(client, as_user, db_user, outbox):
    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))
    first_deleted_at = db_user(ANNA).deleted_at

    again = client.delete(ME, headers=as_user(ANNA))
    assert again.status_code == 204
    assert db_user(ANNA).deleted_at == first_deleted_at  # unchanged
    assert len(outbox("user.deleted")) == 1  # no second event


def test_deleted_user_is_not_recreated_or_revived_by_lazy_provisioning(app, client, as_user, db_user):
    from sqlalchemy import func, select

    from app.extensions import db
    from app.models import User

    make_user(client, as_user, name="Anna")
    client.delete(ME, headers=as_user(ANNA))
    deleted_at = db_user(ANNA).deleted_at

    for _ in range(3):
        assert_account_deleted(client.get(ME, headers=as_user(ANNA, name="Anna Again")))
    assert_account_deleted(client.patch(ME, json={"display_name": "New Name"}, headers=as_user(ANNA)))

    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(User)) == 1
    user = db_user(ANNA)
    assert user.deleted_at == deleted_at
    assert user.display_name == "Deleted user"


def test_deleted_user_is_gone_from_get_by_id_and_lookup(client, as_user):
    make_user(client, as_user, BOB, "Bob")
    client.delete(ME, headers=as_user(BOB))
    assert client.get(f"/api/v1/users/{BOB}", headers=as_user(ANNA)).status_code == 404
    found = client.post("/api/v1/users/lookup", json={"ids": [str(BOB)]}, headers=as_user(ANNA))
    assert found.get_json() == []


def test_delete_without_a_profile_creates_a_deleted_row_that_stays_deleted(client, as_user, db_user, outbox):
    assert client.delete(ME, headers=as_user(ANNA)).status_code == 204
    assert db_user(ANNA).deleted_at is not None
    assert len(outbox("user.deleted")) == 1
    assert_account_deleted(client.get(ME, headers=as_user(ANNA)))


def test_delete_requires_auth(client):
    assert client.delete(ME).status_code == 401


@pytest.mark.parametrize("has_profile", [True, False])
def test_concurrent_deletes_write_one_event(app, client, as_user, db_user, outbox, monkeypatch, has_profile):
    from app.repositories import user_repo

    if has_profile:
        make_user(client, as_user)
    # Hold both requests until each has seen a not-yet-deleted account, so only the row lock separates them.
    barrier = threading.Barrier(2, timeout=10)
    real_lock = user_repo.lock

    def lock_together(user_id):
        barrier.wait()
        return real_lock(user_id)

    monkeypatch.setattr(user_repo, "lock", lock_together)
    headers = as_user(ANNA)
    statuses = []

    def delete():
        statuses.append(app.test_client().delete(ME, headers=headers).status_code)

    threads = [threading.Thread(target=delete) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert statuses == [204, 204]
    assert len(outbox("user.deleted")) == 1
    assert db_user(ANNA).deleted_at is not None


def test_failed_delete_leaves_the_account_and_no_outbox_row(client, as_user, db_user, outbox, monkeypatch):
    from app.repositories import outbox_repo

    make_user(client, as_user)
    real_add = outbox_repo.add

    def add_then_fail(event):
        real_add(event)  # the row is flushed, so only the rollback can remove it
        raise RuntimeError("boom")

    monkeypatch.setattr(outbox_repo, "add", add_then_fail)
    assert client.delete(ME, headers=as_user(ANNA)).status_code == 500

    assert db_user(ANNA).deleted_at is None
    assert outbox() == []


def test_every_outbox_row_gets_its_own_event_id(client, as_user, outbox):
    make_user(client, as_user)
    client.patch(ME, json={"display_name": "Anna A"}, headers=as_user(ANNA))
    client.delete(ME, headers=as_user(ANNA))

    events = outbox()
    assert [e.event_type for e in events] == ["user.deleted", "keycloak.user_delete_requested"]
    assert len({e.event_id for e in events}) == 2


def test_delete_writes_one_keycloak_delete_request(client, as_user, outbox):
    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))
    client.delete(ME, headers=as_user(ANNA))

    (request,) = outbox("keycloak.user_delete_requested")
    assert str(request.aggregate_id) == str(ANNA)
    assert request.payload == {"user_id": str(ANNA)}
    assert request.published_at is None


def test_the_request_deletes_the_user_in_keycloak_once(app, client, as_user, keycloak_admin, outbox):
    from app.services import outbox_service

    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))

    with app.app_context():
        assert outbox_service.delete_next_user_in_keycloak(keycloak_admin) is True
        assert outbox_service.delete_next_user_in_keycloak(keycloak_admin) is False

    assert keycloak_admin.deleted == [ANNA]
    assert outbox("keycloak.user_delete_requested")[0].published_at is not None
    assert outbox("user.deleted")[0].published_at is None


def test_a_failed_keycloak_delete_keeps_the_request_for_a_retry(app, client, as_user, keycloak_admin, outbox):
    from app.keycloak_admin import KeycloakError
    from app.services import outbox_service

    make_user(client, as_user)
    client.delete(ME, headers=as_user(ANNA))
    keycloak_admin.failure = KeycloakError("down")

    with app.app_context(), pytest.raises(KeycloakError):
        outbox_service.delete_next_user_in_keycloak(keycloak_admin)
    assert outbox("keycloak.user_delete_requested")[0].published_at is None

    keycloak_admin.failure = None
    with app.app_context():
        assert outbox_service.delete_next_user_in_keycloak(keycloak_admin) is True


def test_delete_erases_the_profile(client, as_user, db_user):
    make_user(client, as_user)
    client.patch(ME, json={"bio": "Hi, I am Anna"}, headers=as_user(ANNA))
    client.delete(ME, headers=as_user(ANNA))

    user = db_user(ANNA)
    assert user.display_name == "Deleted user"
    assert user.username is None
    assert user.bio is None


def test_delete_removes_outbox_rows_that_copied_the_profile(client, as_user, outbox):
    make_user(client, as_user)
    client.get(ME, headers=as_user(BOB, name="Bob B", preferred_username="bob"))
    assert client.put(f"{ME}/relations/{BOB}", headers=as_user(ANNA)).status_code == 201
    client.patch(ME, json={"display_name": "Anna A"}, headers=as_user(ANNA))

    client.delete(ME, headers=as_user(ANNA))

    assert [e.event_type for e in outbox()] == ["user.deleted", "keycloak.user_delete_requested"]


def test_delete_removes_contacts_and_requests_in_both_directions(app, client, as_user):
    from sqlalchemy import select

    from app.extensions import db
    from app.models import UserRelation

    anna = as_user(ANNA)
    bob = as_user(BOB, name="Bob B", preferred_username="bob")
    cecilia = as_user(CECILIA, name="Cecilia C", preferred_username="cecilia")
    for headers in (anna, bob, cecilia):
        assert client.get(ME, headers=headers).status_code == 200
    client.put(f"{ME}/relations/{BOB}", headers=anna)
    assert client.post(f"{ME}/relations/{ANNA}/accept", headers=bob).status_code == 200  # contacts
    assert client.put(f"{ME}/relations/{ANNA}", headers=cecilia).status_code == 201  # incoming request
    assert client.put(f"{ME}/relations/{CECILIA}", headers=bob).status_code == 201  # not Anna's

    client.delete(ME, headers=anna)

    with app.app_context():
        rows = db.session.scalars(select(UserRelation)).all()
        assert [(row.user_id, row.other_user_id) for row in rows] == [(BOB, CECILIA)]
