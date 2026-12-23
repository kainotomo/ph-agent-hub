"""notification dedupe key

Issue #793 — a finished chat run was reported by two independent writers
(the server's unattended catch-up and the browser's
``POST /api/notifications/run-finished``), so the bell showed every
"Response ready" notification twice.

Adds ``notifications.dedupe_key`` (VARCHAR(64), nullable) with a unique
index on ``(user_id, dedupe_key)``.  The key is ``chat_run:<run_id>`` for
run-outcome records; MariaDB allows many NULLs in a unique index, so the
``TASK_*`` records created without a key are unaffected and no backfill is
needed.

Revision ID: i4j5k6l7m8n9
Revises: h3i4j5k6l7m8
Create Date: 2026-12-21 06:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "i4j5k6l7m8n9"
down_revision: Union[str, None] = "h3i4j5k6l7m8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("dedupe_key", sa.String(64), nullable=True),
    )
    op.create_unique_constraint(
        "uq_notifications_user_dedupe",
        "notifications",
        ["user_id", "dedupe_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_notifications_user_dedupe", "notifications", type_="unique"
    )
    op.drop_column("notifications", "dedupe_key")
