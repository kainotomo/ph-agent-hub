"""add_workspace_approvals

Remote-workspace command approvals + audit (Issue #694).

Adds the per-connection Ed25519 approval signing key pair and the durable
``chat_run_approvals`` table used to pause a chat run for an explicit approval.
The private key is encrypted at rest by the application ORM type; the public
key is passed to the helper over the authenticated SSH stdio command.

Revision ID: c8d2e3f4a5b6
Revises: b7d1c4e2a9f0
Create Date: 2026-12-11 15:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import CHAR


revision: str = "c8d2e3f4a5b6"
down_revision: Union[str, None] = "b7d1c4e2a9f0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- per-connection approval signing key pair ----------------------
    op.add_column(
        "workspace_connections",
        sa.Column("approval_private_key", sa.Text(), nullable=True),
    )
    op.add_column(
        "workspace_connections",
        sa.Column("approval_public_key", sa.String(64), nullable=True),
    )

    # --- durable chat-run approval requests ---------------------------
    op.create_table(
        "chat_run_approvals",
        sa.Column("id", CHAR(36), nullable=False),
        sa.Column("tenant_id", CHAR(36), nullable=False),
        sa.Column("session_id", CHAR(36), nullable=False),
        sa.Column("run_id", CHAR(36), nullable=False),
        sa.Column("user_id", CHAR(36), nullable=False),
        sa.Column("connection_id", CHAR(36), nullable=False),
        sa.Column("connection_name", sa.String(255), nullable=False),
        sa.Column("connection_host", sa.String(255), nullable=False),
        sa.Column("root_path", sa.String(1024), nullable=False),
        sa.Column("tool_name", sa.String(128), nullable=False),
        sa.Column("remote_tool", sa.String(32), nullable=False),
        sa.Column("tool_call_id", sa.String(64), nullable=False),
        sa.Column("arguments_encrypted", sa.Text(), nullable=False),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column("cwd", sa.String(1024), nullable=True),
        sa.Column("command_hash", CHAR(64), nullable=False),
        sa.Column("policy", sa.JSON(), nullable=True),
        sa.Column("env_keys", sa.JSON(), nullable=True),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("decided_by_user_id", CHAR(36), nullable=True),
        sa.Column("decided_by_email", sa.String(255), nullable=True),
        sa.Column("decided_by_name", sa.String(255), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("token_id", CHAR(36), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resume_run_id", CHAR(36), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("context_excerpt", sa.String(4000), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_chat_run_approvals_session_status",
        "chat_run_approvals",
        ["session_id", "status"],
    )
    op.create_index(
        "ix_chat_run_approvals_status_expires",
        "chat_run_approvals",
        ["status", "expires_at"],
    )
    op.create_index(
        "ix_chat_run_approvals_connection_status",
        "chat_run_approvals",
        ["connection_id", "status"],
    )
    op.create_index(
        "ix_chat_run_approvals_run",
        "chat_run_approvals",
        ["run_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_chat_run_approvals_run", table_name="chat_run_approvals")
    op.drop_index(
        "ix_chat_run_approvals_connection_status",
        table_name="chat_run_approvals",
    )
    op.drop_index(
        "ix_chat_run_approvals_status_expires",
        table_name="chat_run_approvals",
    )
    op.drop_index(
        "ix_chat_run_approvals_session_status",
        table_name="chat_run_approvals",
    )
    op.drop_table("chat_run_approvals")
    op.drop_column("workspace_connections", "approval_public_key")
    op.drop_column("workspace_connections", "approval_private_key")
