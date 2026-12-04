"""One-off, repeatable: write user.deleted outbox rows for accounts deleted without one.

`python -m app.events.backfill`; the relay then publishes the rows.
"""
from app import create_app
from app.services import user_service


def main() -> None:
    app = create_app()
    with app.app_context():
        written = user_service.backfill_deleted_events()
    print(f"Wrote {written} user.deleted outbox row(s).")


if __name__ == "__main__":
    main()
