"""session-scoped workspace access

Issue #711 — the workspace access level belongs to the session, not only to
the connection.

Adds the three session columns the gate and the helper read, and the ceiling
a connection puts on the sessions that use it:

  * ``sessions.workspace_access`` — ``ask`` (default, pre-#711 behaviour),
    ``read_only``, ``workspace`` or ``full``;
  * ``sessions.workspace_path`` — an optional directory inside the connection
    root the session works in;
  * ``workspace_connections.max_session_access`` — the highest level a session
    on this connection may pick, default ``workspace``.

Revision ID: c7d4e2f1a9b3
Revises: e9f0a1b2c3d4
Create Date: 2026-12-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c7d4e2f1a9b3"
down_revision: Union[str, None] = "e9f0a1b2c3d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column(
            "workspace_access",
            sa.String(16),
            nullable=False,
            server_default="ask",
        ),
    )
    op.add_column(
        "sessions",
        sa.Column("workspace_path", sa.String(1024), nullable=True),
    )
    op.add_column(
        "workspace_connections",
        sa.Column(
            "max_session_access",
            sa.String(16),
            nullable=False,
            server_default="workspace",
        ),
    )


def downgrade() -> None:
    op.drop_column("workspace_connections", "max_session_access")
    op.drop_column("sessions", "workspace_path")
    op.drop_column("sessions", "workspace_access")
