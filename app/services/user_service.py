import logging
import uuid
from datetime import datetime, timezone

from flask import current_app
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.errors import AccountDeletedError, NotFoundError, ServiceUnavailableError
from app.extensions import db
from app.keycloak_admin import KeycloakError
from app.models import OutboxEvent, User
from app.repositories import outbox_repo, relation_repo, user_repo
from app.schemas import KeycloakDeleteRequestedDataSchema, UserDeletedDataSchema, UserUpdatedDataSchema

logger = logging.getLogger(__name__)

USER_DELETED = "user.deleted"
KEYCLOAK_DELETE_REQUESTED = "keycloak.user_delete_requested"
DEFAULT_DISPLAY_NAME = "User"
DELETED_DISPLAY_NAME = "Deleted user"
DISPLAY_NAME_MAX = 64


def _display_name_from_claim(name) -> str:
    if isinstance(name, str) and name.strip():
        return name.strip()[:DISPLAY_NAME_MAX]
    return DEFAULT_DISPLAY_NAME


def normalise_username(claim) -> str | None:
    """The token's preferred_username, trimmed and lowercased; None when missing or blank."""
    if isinstance(claim, str) and claim.strip():
        return claim.strip().lower()
    return None


def sync_username(user: User, username_claim) -> bool:
    """Copy the token's username onto an existing, non-deleted row. Returns True if the row changed.

    The one shared helper for every /me and relation endpoint. It never raises: if another user
    already has the username, the old value stays and a warning is logged. The caller commits.
    No user.updated event is written for username changes.
    """
    username = normalise_username(username_claim)
    if username is None or user.deleted_at is not None or user.username == username:
        return False
    try:
        if user_repo.username_taken(username, exclude_id=user.id):
            logger.warning("Username %r of user %s is taken by another user; keeping %r", username, user.id, user.username)
            return False
        with db.session.begin_nested():  # a savepoint, so a lost race does not poison the request
            user.username = username
            db.session.flush()
        return True
    except SQLAlchemyError:
        logger.warning("Could not store username %r for user %s", username, user.id, exc_info=True)
        db.session.refresh(user)
        return False


def _new_user(user_id: uuid.UUID, name_claim, username: str | None) -> User:
    return user_repo.add(User(id=user_id, display_name=_display_name_from_claim(name_claim), username=username))


def _provision(user_id: uuid.UUID, name_claim, username_claim=None) -> User:
    """The caller's row, created on first use. Returns deleted rows too; it never revives them."""
    user = user_repo.get_by_id(user_id)
    if user is not None:
        return user

    username = normalise_username(username_claim)
    if username is not None and user_repo.username_taken(username):
        logger.warning("Username %r is taken by another user; creating %s without a username", username, user_id)
        username = None

    try:
        user = _new_user(user_id, name_claim, username)
        db.session.commit()
    except IntegrityError:
        # A concurrent first request created the row (or took the username) between our read and insert.
        db.session.rollback()
        user = user_repo.get_by_id(user_id)
        if user is None:
            user = _new_user(user_id, name_claim, None)
            db.session.commit()
    return user


def get_or_create_me(user_id: uuid.UUID, name_claim=None, username_claim=None) -> User:
    """Lazy provisioning: the first authenticated call creates the user row."""
    user = _provision(user_id, name_claim, username_claim)
    if user.deleted_at is not None:
        raise AccountDeletedError()
    if sync_username(user, username_claim):
        db.session.commit()
    return user


def _rename_in_keycloak(user_id: uuid.UUID, display_name: str) -> None:
    client = current_app.extensions["keycloak_admin"]
    if client is None:
        raise ServiceUnavailableError("Changing your name is not available right now.")
    try:
        client.rename_user(user_id, display_name)
    except KeycloakError:
        logger.warning("Could not rename user %s in Keycloak", user_id, exc_info=True)
        raise ServiceUnavailableError("Your name could not be changed right now. Try again later.") from None


def update_me(user_id: uuid.UUID, name_claim, data: dict, username_claim=None) -> User:
    """Apply only the fields present in `data`. A new display_name goes to Keycloak first, then writes user.updated.

    If the commit fails after Keycloak accepted the name, the next attempt sends the same name again.
    """
    user = get_or_create_me(user_id, name_claim, username_claim)

    display_name_changed = "display_name" in data and data["display_name"] != user.display_name
    if display_name_changed:
        _rename_in_keycloak(user.id, data["display_name"])
    for field, value in data.items():
        setattr(user, field, value)

    if display_name_changed:
        payload = UserUpdatedDataSchema().dump({"user_id": user.id, "display_name": user.display_name})
        outbox_repo.add(OutboxEvent(aggregate_id=user.id, event_type="user.updated", payload=payload))
    db.session.commit()
    return user


def delete_me(user_id: uuid.UUID, name_claim=None, username_claim=None) -> None:
    """Soft delete and erase the profile. Idempotent: deleting an already deleted account changes nothing.

    The row stays (id and deleted_at), so the account cannot be recreated. The erasure, deleted_at and the user.deleted outbox row are committed together, and only once per account.
    """
    # A caller who never used the service gets a row first, so the deletion sticks and
    # lazy provisioning cannot create a fresh profile for them later.
    _provision(user_id, name_claim, username_claim)
    # Concurrent deletes queue up on the row lock; the later one then sees deleted_at.
    user = user_repo.lock(user_id)
    if user.deleted_at is not None:
        db.session.rollback()  # nothing to change; release the lock
        return
    user.deleted_at = datetime.now(timezone.utc)
    _erase_profile(user)
    _add_deleted_event(user)
    _add_keycloak_delete_request(user)
    db.session.commit()


def _erase_profile(user: User) -> None:
    """Remove the personal data from the row and from the outbox rows that copied it (GDPR Article 17)."""
    user.display_name = DELETED_DISPLAY_NAME
    user.username = None
    user.bio = None
    user.status_text = None
    user.avatar_key = None
    user.locale = None
    user.timezone = None
    outbox_repo.delete_with_profile_of(user.id)
    relation_repo.delete_all_for(user.id)


def _add_keycloak_delete_request(user: User) -> None:
    payload = KeycloakDeleteRequestedDataSchema().dump({"user_id": user.id})
    outbox_repo.add(OutboxEvent(aggregate_id=user.id, event_type=KEYCLOAK_DELETE_REQUESTED, payload=payload))


def _add_deleted_event(user: User) -> None:
    deleted_at = user.deleted_at.astimezone(timezone.utc)  # a value read back has the database's time zone
    payload = UserDeletedDataSchema().dump({"user_id": user.id, "deleted_at": deleted_at})
    outbox_repo.add(OutboxEvent(aggregate_id=user.id, event_type=USER_DELETED, payload=payload))


def backfill_deleted_events() -> int:
    """Write user.deleted for deleted accounts that have no such row. Safe to repeat. Returns the number written."""
    written = 0
    for user_id in user_repo.deleted_ids_without_event(USER_DELETED):
        user = user_repo.lock(user_id)  # the same lock as delete_me, so a second run cannot write a duplicate
        if outbox_repo.exists(user_id, USER_DELETED):
            db.session.rollback()
            continue
        _add_deleted_event(user)
        db.session.commit()
        written += 1
    return written


def get_public(user_id: uuid.UUID) -> User:
    user = user_repo.get_by_id(user_id)
    if user is None or user.deleted_at is not None:
        raise NotFoundError("User not found.")
    return user


def lookup(user_ids: list[uuid.UUID]) -> list[User]:
    """Found, non-deleted users; unknown and deleted ids are silently omitted."""
    return user_repo.get_many_active(list(dict.fromkeys(user_ids)))


def search(caller_id: uuid.UUID, q: str, limit: int) -> list[User]:
    """Users whose username starts with q (trimmed, lowercased). Leaves out the caller and deleted users."""
    return user_repo.search_by_username_prefix(q.strip().lower(), caller_id, limit)
