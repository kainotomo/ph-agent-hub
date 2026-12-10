"""add_credential_id_to_session_active_tools

Per-session account selection for the personal tools (Issue #687).  A chat
session may pin its Email / Calendar / Tasks tool to one of the user's
connected accounts instead of exposing every connected account to the agent.

The binding lives on the existing activation row, so removing the tool from
the session removes the binding too.  ``ON DELETE SET NULL`` unbinds
automatically when the account is disconnected.

Revision ID: f3a4b5c6d7e8
Revises: e3f4a5b6c7d8
Create Date: 2026-12-10 15:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "f3a4b5c6d7e8"
down_revision: Union[str, None] = "e3f4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "session_active_tools",
        sa.Column("credential_id", sa.CHAR(length=36), nullable=True),
    )
    op.create_index(
        "ix_session_active_tools_credential_id",
        "session_active_tools",
        ["credential_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_session_active_tools_credential_id",
        "session_active_tools",
        "user_tool_credentials",
        ["credential_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_session_active_tools_credential_id",
        "session_active_tools",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_session_active_tools_credential_id",
        table_name="session_active_tools",
    )
    op.drop_column("session_active_tools", "credential_id")
