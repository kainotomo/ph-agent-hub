"""trusted agent shell credential flag

Issue #770 — a workspace connection credential owner may opt in to letting the
agent's confined shell use their SSH permissions (network egress plus read
access to ``~/.ssh`` and ``~/.config/gh``) for sessions at ``full`` access.

Adds ``workspace_connection_credentials.trusted_agent_shell`` (BOOLEAN, not
null, server default 0) so every existing credential stays confined.

Revision ID: h3i4j5k6l7m8
Revises: e2b3c4d5e6f7
Create Date: 2026-12-18 19:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "h3i4j5k6l7m8"
down_revision: Union[str, None] = "e2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "workspace_connection_credentials",
        sa.Column(
            "trusted_agent_shell",
            sa.Boolean(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade() -> None:
    op.drop_column("workspace_connection_credentials", "trusted_agent_shell")
