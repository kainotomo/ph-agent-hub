# =============================================================================
# PH Agent Hub — ORM: Workspace Connections
# =============================================================================
# A workspace connection is one machine + SSH user + root directory, owned by a
# user (personal) or shared by tenant admins (owner_user_id IS NULL).  SSH keys
# are stored per user in WorkspaceConnectionCredential and encrypted at rest.
# The matching Tool row has type="mcp" and config={"connection_id": <id>}.
# =============================================================================

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Index, Integer, String,
    UniqueConstraint, func,
)
from sqlalchemy.dialects.mysql import CHAR
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from .tenants import Tenant
from .users import User
from .tools import Tool
from ...core.encryption import EncryptedText


class WorkspaceConnection(Base):
    __tablename__ = "workspace_connections"

    __table_args__ = (
        UniqueConstraint("tool_id", name="uq_workspace_connections_tool_id"),
        Index("ix_workspace_connections_tenant_owner", "tenant_id", "owner_user_id"),
        Index("ix_workspace_connections_tenant_enabled", "tenant_id", "enabled"),
    )

    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    owner_user_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False, default=22)
    ssh_user: Mapped[str] = mapped_column(String(255), nullable=False)
    root_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    host_key_fingerprint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Issue #694 — per-connection Ed25519 key pair used to sign approval
    # tokens.  The private key is encrypted at rest and never returned by the
    # API; the public key is passed to the helper over the authenticated SSH
    # stdio command.
    approval_private_key: Mapped[str | None] = mapped_column(
        EncryptedText(), nullable=True
    )
    approval_public_key: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    # Issue #695 — when the helper must pause a file mutation for review:
    # off, destructive (default), or always.  Admin-shared connections may not
    # turn review off.
    review_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="destructive", server_default="destructive"
    )
    # Issue #711 — the highest session access level this connection allows:
    # read_only, workspace (default) or full.  A session picks its own level
    # (sessions.workspace_access) and the effective level is the lower of the
    # two, so a shared connection cannot be widened beyond what its owner
    # granted.
    max_session_access: Mapped[str] = mapped_column(
        String(16), nullable=False, default="workspace", server_default="workspace"
    )
    tool_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("tools.id", ondelete="SET NULL"), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # Issue #697 — state of the auto-installed remote helper.  The helper is
    # installed into the SSH account's ~/.local/bin, and every connection is a
    # single SSH account, so these columns are per connection (not per user).
    helper_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    helper_protocol: Mapped[str | None] = mapped_column(String(64), nullable=True)
    helper_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    helper_installed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    helper_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class WorkspaceConnectionCredential(Base):
    __tablename__ = "workspace_connection_credentials"

    __table_args__ = (
        UniqueConstraint(
            "connection_id", "user_id",
            name="uq_workspace_credentials_connection_user",
        ),
        Index("ix_workspace_credentials_tenant_user", "tenant_id", "user_id"),
        Index("ix_workspace_credentials_connection", "connection_id"),
    )

    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    connection_id: Mapped[str] = mapped_column(
        CHAR(36),
        ForeignKey("workspace_connections.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    private_key: Mapped[str] = mapped_column(EncryptedText(), nullable=False)
    passphrase: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    key_type: Mapped[str] = mapped_column(String(32), nullable=False)
    public_key_fingerprint: Mapped[str] = mapped_column(String(255), nullable=False)
    # Issue #770 — the credential owner may let the agent's confined shell
    # use their SSH permissions (network egress + read access to ~/.ssh and
    # ~/.config/gh) for sessions at "full" access.  Off by default: the
    # confined default is unchanged unless the owner opts in.
    trusted_agent_shell: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
