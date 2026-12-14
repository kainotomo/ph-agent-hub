# =============================================================================
# PH Agent Hub — ORM: Sessions & Session Active Tools
# =============================================================================

import uuid
from datetime import datetime, timezone

from sqlalchemy import String, Boolean, DateTime, Float, ForeignKey, func
from sqlalchemy.dialects.mysql import CHAR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..base import Base
from .tenants import Tenant
from .users import User
from .templates import Template
from .skills import Skill
from .tools import Tool
from .tags import Tag
from .folders import Folder
from .workspace_connections import WorkspaceConnection


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(
        CHAR(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    tenant_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("tenants.id"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("users.id"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    is_temporary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Issue #526 — a session belongs to at most one folder; NULL = "Unfiled".
    folder_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("folders.id", ondelete="SET NULL"),
        nullable=True, index=True
    )
    selected_template_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("templates.id"), nullable=True
    )
    selected_skill_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("skills.id"), nullable=True
    )
    selected_model_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("models.id"), nullable=True
    )
    workspace_connection_id: Mapped[str | None] = mapped_column(
        CHAR(36), ForeignKey("workspace_connections.id", ondelete="SET NULL"),
        nullable=True, index=True
    )
    workspace_connection: Mapped[WorkspaceConnection | None] = relationship(
        "WorkspaceConnection", lazy="selectin"
    )
    # Issue #711 — the access level belongs to the session: ask (default,
    # pause per action), read_only, workspace or full.  The connection puts a
    # ceiling on it (workspace_connections.max_session_access).
    workspace_access: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ask", server_default="ask"
    )
    # Issue #711 — optional directory inside the connection root the session
    # works in.  NULL means the connection root itself.
    workspace_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    thinking_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    reasoning_effort: Mapped[str | None] = mapped_column(String(10), nullable=True, default=None)
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)

    auto_route_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # ---- Auto tool selection (Issue #287) -- default ON
    auto_select_tools: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # ---- Cross-session memory (Issue #229) -- tri-state: None=inherit from skill
    cross_session_retrieval_enabled: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @property
    def workspace_name(self) -> str | None:
        """Active workspace name, read without triggering async lazy IO."""
        connection = self.__dict__.get("workspace_connection")
        return connection.name if connection is not None else None

    @property
    def workspace_max_access(self) -> str | None:
        """Issue #711 — the ceiling the bound connection puts on this session."""
        connection = self.__dict__.get("workspace_connection")
        return connection.max_session_access if connection is not None else None

    @property
    def workspace_effective_access(self) -> str:
        """Issue #711 — stored level after the connection ceiling is applied."""
        if not self.workspace_connection_id:
            return "ask"
        connection = self.__dict__.get("workspace_connection")
        if connection is None:
            return self.workspace_access or "ask"
        # Imported lazily: workspace_service imports this ORM module.
        from ...services.workspace_service import effective_session_access

        return effective_session_access(
            self.workspace_access, connection.max_session_access
        )

    # Many-to-many: tags via session_tags join table
    tags: Mapped[list["Tag"]] = relationship(
        "Tag", secondary="session_tags", lazy="selectin"
    )


class SessionActiveTool(Base):
    __tablename__ = "session_active_tools"

    session_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("sessions.id"), primary_key=True
    )
    tool_id: Mapped[str] = mapped_column(
        CHAR(36), ForeignKey("tools.id"), primary_key=True
    )
    # Issue #687 — optional per-session account binding for personal tools
    # (email / calendar / tasks).  When set, only that ``UserToolCredential``
    # is handed to the tool factory for this session; NULL keeps the legacy
    # behaviour of exposing every connected account.
    credential_id: Mapped[str | None] = mapped_column(
        CHAR(36),
        ForeignKey("user_tool_credentials.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
