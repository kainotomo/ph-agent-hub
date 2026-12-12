# =============================================================================
# PH Agent Hub — ORM: Chat Run Approvals (Issue #694)
# =============================================================================
# Durable approval request for one destructive remote-workspace command.
#
# A paused chat run emits an approval event and stores one row here.  The row
# survives a page reload and is the source of truth for the resume decision.
# The exact tool arguments are encrypted at rest because they may contain
# environment values; only the command/cwd/policy are exposed to the UI and
# audit payload.
#
# There are deliberately no foreign keys: temporary sessions have no
# `sessions` row, and a pending request must survive a connection or session
# cleanup long enough to be cancelled/audited.  The expiry sweep and the
# session/connection cleanup paths are the lifecycle owners.
# =============================================================================

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, JSON, DateTime, Index, Integer, String, Text, func
from sqlalchemy.dialects.mysql import CHAR
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base
from ...core.encryption import EncryptedText


class ChatRunApproval(Base):
    __tablename__ = "chat_run_approvals"
    __table_args__ = (
        Index("ix_chat_run_approvals_session_status", "session_id", "status"),
        Index("ix_chat_run_approvals_status_expires", "status", "expires_at"),
        Index("ix_chat_run_approvals_connection_status", "connection_id", "status"),
        Index("ix_chat_run_approvals_run", "run_id"),
    )

    #: Public request id used by the SSE event and the decision endpoint.
    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    session_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    #: The paused run that produced this request.
    run_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    #: The requester / session owner (the only user allowed to decide).
    user_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)

    connection_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    connection_name: Mapped[str] = mapped_column(String(255), nullable=False)
    connection_host: Mapped[str] = mapped_column(String(255), nullable=False)
    root_path: Mapped[str] = mapped_column(String(1024), nullable=False)

    #: Local MCP tool name (e.g. workspace_exec) and the remote helper tool.
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    remote_tool: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Fabricated call id used for the resume message pair.
    tool_call_id: Mapped[str] = mapped_column(String(64), nullable=False)

    # Issue #695 — a reviewed file change stores plan metadata, not file
    # content. The helper keeps the exact plan in a 0600 file; the hub needs
    # only the id/hashes plus a bounded, encrypted diff preview.
    plan_id: Mapped[str | None] = mapped_column(CHAR(32), nullable=True)
    plan_sha256: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    expected_sha256: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    operation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    diff: Mapped[str | None] = mapped_column(EncryptedText(), nullable=True)
    diff_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    additions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deletions: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: Exact arguments (including env values) for re-execution; encrypted.
    arguments_encrypted: Mapped[str] = mapped_column(EncryptedText(), nullable=False)
    #: Display/audit fields.  Never contains env values or file content.
    command: Mapped[str] = mapped_column(Text, nullable=False)
    cwd: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    command_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    policy: Mapped[list | None] = mapped_column(JSON, nullable=True)
    env_keys: Mapped[list | None] = mapped_column(JSON, nullable=True)

    #: pending | approved | consumed | denied | cancelled | expired | failed
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )

    decided_by_user_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    decided_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    token_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The run created to execute the approved command and continue the model.
    resume_run_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    #: Truncated original user message, used to re-orient the model on resume.
    context_excerpt: Mapped[str | None] = mapped_column(String(4000), nullable=True)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
