# =============================================================================
# PH Agent Hub — ORM: Subagent Runs (Issue #758)
# =============================================================================
# One row per delegated child: the identity the SSE events already carry
# (``ChildRun.child_id``) plus its persisted transcript, status and usage, so a
# child can be listed, continued (``send_to_subagent``) and interrupted after
# its first answer.
#
# The row is written best-effort by ``_run_child`` on its own short-lived
# session (the parent request session is live inside ``agent.run()``), and is
# removed with its session, mirroring ``chat_run_approvals.delete_for_session``.
# =============================================================================

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, Integer, String, Text, func
from sqlalchemy.dialects.mysql import CHAR
from sqlalchemy.orm import Mapped, mapped_column

from ..base import Base


class SubagentRun(Base):
    __tablename__ = "subagent_runs"
    __table_args__ = (
        Index("ix_subagent_runs_session_status", "session_id", "status"),
        Index("ix_subagent_runs_parent_child", "parent_child_id"),
        Index("ix_subagent_runs_tenant_session", "tenant_id", "session_id"),
    )

    #: Child id (Issue #757's ``ChildRun.child_id``) — also the handle the
    #: model-facing control tools use.
    id: Mapped[str] = mapped_column(CHAR(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    user_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    session_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    run_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)

    #: MAF call id of the delegating tool call in the parent's stream.
    parent_call_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: ``child_id`` of the delegating child, or NULL for a direct child.
    parent_child_id: Mapped[str | None] = mapped_column(CHAR(36), nullable=True)
    persona_tool_id: Mapped[str] = mapped_column(CHAR(36), nullable=False)
    persona_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    #: Delegation hops from the root turn (a direct child is 1).
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: Persona tool-row ids from the root down to this child (cycle guard).
    ancestry: Mapped[list | None] = mapped_column(JSON, nullable=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="hub")

    model_role: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    model_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: running | completed | failed | cancelled | interrupted
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The child's conversation, bounded (see ``subagent_run_service``).
    transcript: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: Names of the tools the child was offered.
    tools: Mapped[list | None] = mapped_column(JSON, nullable=True)

    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
