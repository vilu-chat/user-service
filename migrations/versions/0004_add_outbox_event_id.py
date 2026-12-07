"""add outbox_events.event_id and deleted_at to user.deleted payloads

Reviewed by hand. Earlier code already wrote outbox rows (user.updated and user.deleted) that
were never published, so they are filled in here: each gets an event_id, and each user.deleted
payload gets the deleted_at that version 1 of the event requires (see docs/events.md).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('outbox_events', sa.Column('event_id', sa.Uuid(), nullable=True))
    op.execute("UPDATE outbox_events SET event_id = gen_random_uuid()")
    op.execute(
        """
        UPDATE outbox_events AS e
        SET payload = e.payload || jsonb_build_object(
            'deleted_at',
            to_char(u.deleted_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
        )
        FROM users AS u
        WHERE u.id = e.aggregate_id
          AND u.deleted_at IS NOT NULL
          AND e.event_type = 'user.deleted'
          AND NOT e.payload ? 'deleted_at'
        """
    )
    op.alter_column('outbox_events', 'event_id', nullable=False)
    op.create_unique_constraint(op.f('uq_outbox_events_event_id'), 'outbox_events', ['event_id'])


def downgrade():
    # deleted_at stays in the payloads: the older code ignores it.
    op.drop_constraint(op.f('uq_outbox_events_event_id'), 'outbox_events', type_='unique')
    op.drop_column('outbox_events', 'event_id')
