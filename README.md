# user-service

Flask service that owns user profiles (see `../design.md`). Health endpoints, JWT validation,
profiles with lazy provisioning, username search and contacts (friend requests).

Layers: Blueprint (`app/blueprints`) → service (`app/services`, owns the commit) → repository
(`app/repositories`, queries only).

## Run with Docker (from `vilu-chat/`)

```bash
cp .env.example .env                      # once; set passwords (URL-safe)
docker compose up -d --build --wait user-service auth-stub
```

This starts Postgres, the auth stub (port 8081) and this service (port 8001). The container runs
`flask --app app db upgrade` before gunicorn.

```bash
TOKEN=$(curl -s -X POST localhost:8081/realms/chat/protocol/openid-connect/token -d username=anna \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -H "Authorization: Bearer $TOKEN" localhost:8001/api/v1/users/me
```

Swagger UI: <http://localhost:8001/docs> (assets load from a CDN; use "Authorize" with a token).
Health: `/healthz` (liveness), `/readyz` (runs `SELECT 1`).

## Endpoints (`/api/v1/users`, bearer token required)

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/me` | Own profile; creates the row on the first call |
| PATCH | `/me` | `display_name` (trimmed, 1 to 64 characters, at least two words), `bio`, `status_text`, `locale`, `timezone`; only sent fields change. A new `display_name` is written to Keycloak first: 503 if that fails or is not configured |
| DELETE | `/me` | Soft delete and erase the profile (204). Idempotent |
| GET | `/{user_id}` | Public profile; 404 if missing or deleted |
| POST | `/lookup` | `{ids}` (1 to 100); returns the public profiles found, omitting unknown and deleted ids |
| GET | `/search` | `?q=` (trimmed, lowercased, 3 to 64 chars, else 422) and `?limit=` (default and max 20): users whose username starts with `q`, ordered by username, no cursor. Leaves out the caller, deleted users and users without a username |
| GET | `/me/relations` | `?kind=contact\|pending` (default `contact`), `?direction=incoming\|outgoing` (pending only, default `incoming`), `?limit` (default 50, max 100), `?cursor`; returns `{items, next_cursor}`, newest first, each item with the other user's profile nested; deleted users are left out |
| PUT | `/me/relations/{other_user_id}` | Send a contact request (no body): 201; 400 for yourself, 404 unknown/deleted user, 409 already contacts or a request exists in either direction |
| POST | `/me/relations/{other_user_id}/accept` | Accept a received request: 200 with your contact row (also when already contacts); 404 without a request |
| DELETE | `/me/relations/{other_user_id}` | Remove a contact, cancel your own request or decline a received one: always 204 |

The `username` (a lowercase copy of the token's `preferred_username`) is stored when the row is created and filled in or
updated on later `/me` and relation calls; if another user already has it, the old value stays and a warning is logged.
No event is published for username changes. The relation endpoints use the same account rules as `/me` (a deleted caller
gets 403 `account_deleted`; a missing profile row is created) and lock both users rows (`SELECT ... FOR UPDATE`) so
opposite requests cannot both succeed. Blocking is not part of this slice. A request and an accept write
relation events (below); declining, cancelling and removing a contact write none.

A deleted account gets `403` with `"error_code": "account_deleted"` on `GET`/`PATCH /me`, and lazy provisioning never
recreates or revives it. Deleting keeps only the id and `deleted_at`: the display name becomes `Deleted user`, the other
profile fields are cleared, contacts and friend requests are removed, and outbox rows that copied the name or username are removed. Errors use the flask-smorest format (`code`, `status`, `message`); a few also carry a stable
`error_code`.

Outbox rows (same transaction as the change, `aggregate_id` = the user id): `user.updated` with
`{user_id, display_name}` when the display name actually changes, and `user.deleted` with
`{user_id, deleted_at}`, once per account. Relation rows have `aggregate_id` = the user the event is for:
`relation.requested` (a request was sent; for the receiver) and `relation.accepted` (for the original sender), each
with the actor's id, display name and username from their profile row, and `recipient_user_ids`.
Nothing is written when an accept changes nothing (already contacts), and **nothing for a decline**, on purpose.

## Keycloak service account

In the Keycloak admin console, realm `chat`: create a client `user-service` with Client authentication on and Service accounts roles on (nothing else), copy its secret from Credentials, and under Service account roles assign the `realm-management` roles `manage-users` and `view-users`. The secret goes into `keycloak.admin.clientSecret` of the Helm chart.

The display name is the user's first and last name in Keycloak (the token's `name` claim), so a change needs both words. Account deletion works through the outbox: `DELETE /me` writes a `keycloak.user_delete_requested` row, and the relay deletes the user in Keycloak.

## Relay and backfill

The relay publishes waiting `user.deleted`, `relation.requested` and `relation.accepted` rows to the RabbitMQ
exchange `chat.events`; `user.updated` rows are not published. It also deletes the users of waiting
`keycloak.user_delete_requested` rows in Keycloak (when the Keycloak settings are set), retrying while Keycloak is
down. It is a separate process from the same image, and exactly one must run:

```bash
python -m app.events.relay       # compose: the user-service-relay service
```

A `user.deleted` row is marked published only when the broker confirms that a queue took it, so until a consumer has
declared its queue the relay logs a warning and retries. The relation events are real-time: they are published without
`mandatory`, so with no queue bound the broker discards them and they never hold up `user.deleted`. It also retries while RabbitMQ or the database is unavailable. The web
app itself never connects to RabbitMQ.

Accounts deleted before the outbox existed have no row. This writes the missing ones and is safe to repeat:

```bash
docker compose exec user-service python -m app.events.backfill    # from vilu-chat/
```

## Run outside Docker (Python 3.12)

```bash
docker compose up -d --wait postgres auth-stub     # from vilu-chat/
cd user-service
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                               # database on localhost:5432
flask --app app db upgrade
flask --app app run --port 8001
```

## Tests

Needs the Postgres container and the `user_service_test` database (created by the parent init script).
`TEST_DATABASE_URL` comes from `.env`; it must point at a database whose name ends in `_test`, because
data is truncated between tests. Migrations are run (downgrade to base, then upgrade) at session start.
The auth stub is not needed: tests sign tokens with a generated RSA key and the JWKS lookup returns its public key.

```bash
pytest
```

Some relay tests also need RabbitMQ and are skipped unless `TEST_RABBITMQ_URL` is set. They delete the exchange, so
they use their own virtual host. Create it once, from `vilu-chat/`:

```bash
docker compose up -d --wait rabbitmq
docker compose exec rabbitmq rabbitmqctl add_vhost user_service_test
docker compose exec rabbitmq rabbitmqctl set_permissions -p user_service_test vilu_chat '.*' '.*' '.*'
```

### Coverage

Needs `pytest-cov` (`pip install pytest-cov`). Coverage is opt-in so plain `pytest` stays fast; settings are in `.coveragerc`.

```bash
pytest --cov                    # per-file summary with missing lines
pytest --cov --cov-report=html  # browsable report at htmlcov/index.html
```

The report for `main` is published by CI to <https://vilu-chat.github.io/user-service/>.

## Configuration (environment variables)

| Variable | Purpose |
| --- | --- |
| `SQLALCHEMY_DATABASE_URI` | Database URL (role `user_svc`, database `user_service`) |
| `KEYCLOAK_ISSUER` | Compared as a string with the token's `iss` |
| `KEYCLOAK_JWKS_URL` | Where the signing keys are fetched |
| `KEYCLOAK_AUDIENCE` | Expected `aud` |
| `KEYCLOAK_BASE_URL`, `KEYCLOAK_REALM`, `KEYCLOAK_ADMIN_CLIENT_ID`, `KEYCLOAK_ADMIN_CLIENT_SECRET` | Optional, all four or none (startup fails otherwise): the service account that renames and deletes users in Keycloak. `KEYCLOAK_BASE_URL` is the in-cluster address, for example `http://keycloak:8080`. Without them a name change answers 503 and deleted accounts stay in Keycloak (their requests wait in the outbox) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional, per worker; default 3 and 2 |
| `RABBITMQ_URL` | Relay only |
| `RELAY_POLL_INTERVAL_SECONDS` | Optional; default 1 |
| `TEST_DATABASE_URL` | Tests only |
| `TEST_RABBITMQ_URL` | Tests only, optional |

## Migrations

`flask --app app db migrate -m "..."` drafts a migration; review it by hand, then `flask --app app db upgrade`.
