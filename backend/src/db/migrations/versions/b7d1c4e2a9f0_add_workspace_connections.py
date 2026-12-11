"""add_workspace_connections

Remote workspace connections + per-user encrypted SSH credentials (Issue #692).

Revision ID: b7d1c4e2a9f0
Revises: f3a4b5c6d7e8
Create Date: 2026-12-11 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import CHAR


revision: str = "b7d1c4e2a9f0"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workspace_connections",
        sa.Column("id", CHAR(36), nullable=False),
        sa.Column("tenant_id", CHAR(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_user_id", CHAR(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("host", sa.String(255), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False, server_default="22"),
        sa.Column("ssh_user", sa.String(255), nullable=False),
        sa.Column("root_path", sa.String(1024), nullable=False),
        sa.Column("host_key_fingerprint", sa.String(255), nullable=True),
        sa.Column("tool_id", CHAR(36), sa.ForeignKey("tools.id", ondelete="SET NULL"), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(1000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tool_id", name="uq_workspace_connections_tool_id"),
    )
    op.create_index(
        "ix_workspace_connections_tenant_owner",
        "workspace_connections",
        ["tenant_id", "owner_user_id"],
    )
    op.create_index(
        "ix_workspace_connections_tenant_enabled",
        "workspace_connections",
        ["tenant_id", "enabled"],
    )

    op.create_table(
        "workspace_connection_credentials",
        sa.Column("id", CHAR(36), nullable=False),
        sa.Column("tenant_id", CHAR(36), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("connection_id", CHAR(36), sa.ForeignKey("workspace_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", CHAR(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("private_key", sa.Text(), nullable=False),
        sa.Column("passphrase", sa.Text(), nullable=True),
        sa.Column("key_type", sa.String(32), nullable=False),
        sa.Column("public_key_fingerprint", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("connection_id", "user_id", name="uq_workspace_credentials_connection_user"),
    )
    op.create_index(
        "ix_workspace_credentials_tenant_user",
        "workspace_connection_credentials",
        ["tenant_id", "user_id"],
    )
    op.create_index(
        "ix_workspace_credentials_connection",
        "workspace_connection_credentials",
        ["connection_id"],
    )

    op.add_column(
        "sessions",
        sa.Column("workspace_connection_id", CHAR(36), nullable=True),
    )
    op.create_index(
        "ix_sessions_workspace_connection_id",
        "sessions",
        ["workspace_connection_id"],
    )
    op.create_foreign_key(
        "fk_sessions_workspace_connection_id",
        "sessions",
        "workspace_connections",
        ["workspace_connection_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_sessions_workspace_connection_id", "sessions", type_="foreignkey"
    )
    op.drop_index("ix_sessions_workspace_connection_id", table_name="sessions")
    op.drop_column("sessions", "workspace_connection_id")
    op.drop_table("workspace_connection_credentials")
    op.drop_table("workspace_connections")
