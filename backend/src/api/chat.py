# =============================================================================
# PH Agent Hub — Chat API Router
# =============================================================================
# Session CRUD (permanent via MariaDB + temporary via Redis), message
# sending (agent run), and session-level tool activation.
# =============================================================================

import asyncio
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from typing import Any, AsyncIterator, NamedTuple

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from sqlalchemy.orm import selectinload

from ..agents.runner import (
    _msg_get,
    _extract_message_text,
    run_agent,
    run_agent_stream,
)
from ..agents.stream_bridge import (
    StreamBridge,
    get_bridge,
    register_bridge,
    remove_bridge,
)
from ..core.build_info import get_app_version, get_commit
from ..core.config import settings
from ..core.dependencies import get_current_user, get_db, oauth2_scheme
from ..core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    SessionBusyError,
    UnauthorizedError,
    ValidationError,
)
from ..core.redis import (
    append_temp_message,
    check_stream_cancel,
    clear_stream_cancel,
    delete_temp_session,
    get_live_usage,
    get_temp_messages,
    get_temp_session,
    store_temp_session,
)
from ..services.run_registry import (
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    RunLease,
    acquire_run,
    begin_session_delete,
    clear_run_cancel,
    clear_run_cancel_marker,
    clear_session_run_state,
    end_session_delete,
    get_active_runs_for_user,
    get_run,
    get_run_outcome,
    is_run_cancel_requested,
    release_run,
    request_run_cancel,
)
from ..services.run_heartbeat import (
    start_run_heartbeat,
    stop_run_heartbeat,
)
from ..db.orm.messages import Message, MessageFeedback
from ..db.orm.sessions import Session, SessionActiveTool
from ..db.orm.tools import Tool
from ..db.orm.user_tool_preferences import UserToolPreference
from ..db.orm.users import User as UserORM
from ..db.orm.workspace_connections import WorkspaceConnection
from ..services import (
    audit_service,
    folder_service,
    run_notifications,
    run_record,
    session_runtime,
    session_service,
    upload_service,
    workspace_approvals,
    workspace_service,
    workspace_tokens,
)
from ..storage import s3
from ..core.schemas import UtcDatetime, iso_utc, to_naive_utc

router = APIRouter(prefix="/chat", tags=["chat"])

# =============================================================================
# Pydantic Schemas
# =============================================================================


class SessionCreate(BaseModel):
    # Optional client-chosen session id.  A pending chat has a URL session id
    # already; selecting a workspace materialises that pending chat so the
    # session-scoped workspace API (Files, terminal) can resolve it before the
    # first message.  Without an id the server generates one as before.
    id: str | None = None
    title: str = "New Chat"
    is_temporary: bool = False
    is_pinned: bool = False
    selected_template_id: str | None = None
    selected_skill_id: str | None = None
    selected_model_id: str | None = None
    active_tool_ids: list[str] | None = None
    # Issue #687 — optional ``{tool_id: credential_id}`` account bindings the
    # drawer buffers before the session exists (pending sessions only).
    tool_accounts: dict[str, str] | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    temperature: float | None = None
    auto_route_enabled: bool = False
    auto_select_tools: bool = True
    folder_id: str | None = None
    # Issue #692 — optional remote workspace binding selected before the
    # session exists (pending/lazy sessions).
    workspace_connection_id: str | None = None
    # Issue #711 — the session's workspace access level (ask, read_only,
    # workspace, full) and the directory inside the connection root it works
    # in.  Both are optional: omitting them keeps ``ask`` and the root.
    workspace_access: str | None = None
    workspace_path: str | None = None


class SessionUpdate(BaseModel):
    title: str | None = None
    is_pinned: bool | None = None
    selected_template_id: str | None = None
    selected_skill_id: str | None = None
    selected_model_id: str | None = None
    thinking_enabled: bool | None = None
    reasoning_effort: str | None = None
    temperature: float | None = None
    cross_session_retrieval_enabled: bool | None = None
    auto_route_enabled: bool | None = None
    auto_select_tools: bool | None = None
    folder_id: str | None = None
    # Issue #711 — the session's workspace access level and directory.
    workspace_access: str | None = None
    workspace_path: str | None = None


class BatchDeleteSessionsRequest(BaseModel):
    """Request body for batch-deleting sessions.

    Accepts a list of session IDs.  Max 100 sessions per call.
    """

    ids: list[str]


class BatchMoveSessionsRequest(BaseModel):
    """Request body for moving sessions into a folder.

    Accepts a list of session IDs and a target folder id (or ``None`` for
    "Unfiled").  Max 100 sessions per call.
    """

    ids: list[str]
    folder_id: str | None = None


class TagResponse(BaseModel):
    id: str
    name: str
    color: str | None = None

    model_config = {"from_attributes": True}


class FolderResponse(BaseModel):
    """A user-scoped session folder (Issue #526)."""

    id: str
    tenant_id: str
    user_id: str
    name: str
    color: str | None = None
    sort_order: int = 0
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


class FolderCreate(BaseModel):
    name: str
    color: str | None = None


class FolderUpdate(BaseModel):
    name: str | None = None
    color: str | None = None
    sort_order: int | None = None


class SessionResponse(BaseModel):
    id: str
    tenant_id: str
    user_id: str
    title: str
    is_temporary: bool
    is_pinned: bool
    is_pending: bool = False
    """True when the session does not yet exist on the backend (lazy creation).
    The frontend uses this to know the session is not yet persisted and
    should use localStorage drafts instead of API calls."""
    selected_template_id: str | None
    selected_skill_id: str | None
    selected_model_id: str | None
    thinking_enabled: bool | None
    reasoning_effort: str | None = None
    temperature: float | None
    cross_session_retrieval_enabled: bool | None = None
    auto_route_enabled: bool = False
    auto_select_tools: bool = True
    folder_id: str | None = None
    # Issue #692 — active remote workspace, if the session is bound to one.
    workspace_connection_id: str | None = None
    workspace_name: str | None = None
    # Issue #711 — the session's workspace access level and directory, plus
    # the ceiling the connection puts on them (read-only for the client).
    workspace_access: str = "ask"
    workspace_path: str | None = None
    workspace_max_access: str | None = None
    workspace_effective_access: str = "ask"
    tags: list[TagResponse] = []
    running: bool = False
    """True when an agent run currently holds a live lease for this session
    (Issue #604).  Sourced from the Redis run registry, so it is correct
    for every client and after a reload."""
    run_id: str | None = None
    """The active run's id, when ``running`` is true."""
    runtime_revision: int = 0
    """Monotonic per-session ordering token of the composed runtime view.
    Clients ignore a response whose token is older than the one they already
    applied."""
    last_message: str | None = None
    """Deprecated: no longer populated. Kept so existing clients that read
    the field keep a stable schema. Sidebar previews are fetched through the
    paged sidebar endpoints instead."""
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


class SidebarGroupResponse(BaseModel):
    """One folder group on the sidebar's first page."""

    key: str
    """Folder id, or ``"unfiled"`` for sessions with no folder."""
    folder_id: str | None
    total: int
    """Full number of visible sessions in the group, not just this page."""
    sessions: list[SessionResponse]


class SidebarSummaryResponse(BaseModel):
    """First page of every non-empty folder group plus its total."""

    per_group: int
    groups: list[SidebarGroupResponse]


class SidebarGroupPageResponse(BaseModel):
    """One requested page within a single folder group."""

    key: str
    folder_id: str | None
    total: int
    offset: int
    limit: int
    sessions: list[SessionResponse]


class SearchResultResponse(SessionResponse):
    """A session returned by the search endpoint.

    Extends :class:`SessionResponse` with ``matched_fields`` — the list of
    search scopes (``title``, ``content``, ``tag``) that this session
    matched.  Useful when searching with ``scope=all`` so the caller can
    show *why* a session matched.  A single-field scope always reports
    exactly one entry.
    """
    matched_fields: list[str] = []


class MessageCreate(BaseModel):
    content: str
    file_ids: list[str] | None = None
    temperature: float | None = None
    session_data: SessionCreate | None = None
    autopilot: bool = False
    """When True, runs the agent in autopilot mode — autonomous multi-turn
    execution toward the goal in ``content`` without waiting for user
    prompts between turns.  The agent calls ``task_complete()`` when
    done.  Only supported for permanent (non-temporary) sessions.
    (Issue #446)"""
    background: bool = False
    """When True, runs the task as a persistent background task with
    progress tracking and notification on completion.  Implies
    ``autopilot=True``.  The user can close the browser and come
    back later to see results.  (Issue #449)"""
    plan: bool = False
    """When True, runs this one message in **plan mode** (Issue #762): the
    agent answers with an implementation plan and its write-capable tools are
    removed for the run, so a plan cannot change anything.  Request-scoped —
    it is never stored on the session, and it cannot be combined with
    ``autopilot``/``background``."""


# =============================================================================
# Workflow Resume
# =============================================================================


class WorkflowApprovalDecision(BaseModel):
    """One approval decision for a workflow resume request."""

    request_id: str
    """The ``request_id`` carried by the ``workflow_approval_required`` SSE
    event that the client previously received."""
    approved: bool
    """Whether the user approved the requested tool call."""


class WorkflowResumeRequest(BaseModel):
    """Request body for the workflow resume endpoint."""

    approvals: list[WorkflowApprovalDecision] = Field(
        default_factory=list,
    )


async def _build_approval_responses(
    db, tenant_id, target, checkpoint_storage, approvals
) -> dict[str, Any]:
    """Build the MAF ``responses`` dict from approval decisions.

    Reads ``pending_request_info_events`` from the checkpoint, validates each
    submitted ``request_id`` against known pending function-approval requests,
    and returns real MAF ``Content`` objects.

    Raises ``ValidationError`` when the checkpoint has no pending approval
    requests or when a submitted ``request_id`` is not found.
    """
    from agent_framework import Content

    if not approvals:
        return {}

    checkpoint = await checkpoint_storage.load(target.checkpoint_id)
    pending = getattr(checkpoint, "pending_request_info_events", None) or {}

    if not pending:
        raise ValidationError(
            "Checkpoint has no pending approval requests; nothing to resume."
        )

    # Build a mapping of request_id -> event for function_approval_request events
    approval_map: dict[str, Any] = {}
    for rid, event in pending.items():
        data = getattr(event, "data", None)
        if data is not None and getattr(data, "type", None) == "function_approval_request":
            approval_map[rid] = event

    responses: dict[str, Any] = {}
    for approval in approvals:
        if approval.request_id not in approval_map:
            raise ValidationError(
                f"Unknown approval request id: {approval.request_id}"
            )
        func_event = approval_map[approval.request_id]
        function_call = func_event.data.function_call
        responses[approval.request_id] = Content.from_function_approval_response(
            approved=approval.approved,
            id=approval.request_id,
            function_call=function_call,
        )

    return responses


class MessageResponse(BaseModel):
    id: str
    session_id: str
    sender: str
    content: list | None
    model_id: str | None
    model_name: str | None = None
    model_provider: str | None = None
    tool_calls: list | None
    tokens_in: int | None = None
    tokens_out: int | None = None
    is_deleted: bool
    summarized: bool = False
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


class PaginatedMessagesResponse(BaseModel):
    items: list[MessageResponse]
    has_more: bool


class MessageContentPartSummary(BaseModel):
    """Lightweight metadata for a content part — used in list_messages to avoid
    shipping full reasoning/tool bodies over the wire."""
    type: str
    text: str | None = None
    chars: int | None = None
    summary: str | None = None
    output_chars: int | None = None
    output_summary: str | None = None
    name: str | None = None
    arguments: dict | None = None
    id: str | None = None
    call_id: str | None = None
    batch_id: str | None = None
    is_error: bool | None = None


class StepDetailResponse(BaseModel):
    """Full body for a single step, fetched on-demand via lazy fetch."""
    index: int
    type: str
    full_text: str | None = None
    full_output: str | None = None
    name: str | None = None
    args: dict | None = None
    is_error: bool | None = None
    call_id: str | None = None
    batch_id: str | None = None


class SendMessageResponse(BaseModel):
    message_id: str
    content: str
    model_id: str | None


class ToolResponse(BaseModel):
    id: str
    tenant_id: str
    name: str
    type: str
    category: str
    description: str | None = None
    capabilities: list[str] = []
    config: dict | None
    enabled: bool
    created_at: UtcDatetime
    updated_at: UtcDatetime

    model_config = {"from_attributes": True}


def _tool_response(tool) -> dict:
    """Convert a Tool ORM object to a response dict with capabilities."""
    from ..tools.descriptions import resolve_capabilities

    tool_type = tool.type if hasattr(tool, 'type') else ""
    code = tool.code if hasattr(tool, 'code') else None
    capabilities = resolve_capabilities(tool_type, code)
    return {
        "id": str(tool.id),
        "tenant_id": tool.tenant_id,
        "name": tool.name,
        "type": tool.type,
        "category": tool.category,
        "description": tool.description or None,
        "capabilities": capabilities,
        "config": getattr(tool, 'config', None),
        "enabled": bool(tool.enabled),
        "created_at": tool.created_at,
        "updated_at": tool.updated_at,
    }


class AssistantMessageUpdate(BaseModel):
    """Payload for PATCH editing an assistant message in-place."""
    content: str


class FeedbackCreate(BaseModel):
    rating: str
    comment: str | None = None


class FeedbackResponse(BaseModel):
    id: str
    message_id: str
    user_id: str
    rating: str
    comment: str | None
    created_at: UtcDatetime

    model_config = {"from_attributes": True}


class ExportFormat(str, Enum):
    JSON = "json"
    TXT = "txt"


class ImportResponse(BaseModel):
    session_id: str
    message_count: int


class FileUploadResponse(BaseModel):
    file_id: str
    original_filename: str
    content_type: str
    size_bytes: int
    created_at: UtcDatetime
    embedding_warning: str | None = None
    """If set, the embedding API was unavailable and TF-IDF fallback was used."""

    model_config = {"from_attributes": True}


# =============================================================================
# Lazy session creation (Phase 2 — Issue #329)
# =============================================================================


async def _lazy_create_session(
    db: AsyncSession,
    session_id: str,
    session_data: SessionCreate,
    current_user: UserORM,
) -> dict[str, Any]:
    """Create a permanent session with the given URL *session_id*.

    Called by ``send_message`` when the session doesn't exist yet and the
    request includes ``session_data`` (first message sent from a pending
    / lazy frontend session).
    """
    # Issue #526 — validate the target folder before creating the session.
    folder_id = await _resolve_folder_id(db, session_data.folder_id, current_user)

    # Issue #711 — validate the pending session's workspace access level and
    # directory before the row is created.
    workspace_access = workspace_service.clean_session_access(session_data.workspace_access)
    workspace_path = workspace_service.clean_workspace_path(session_data.workspace_path)

    # Issue #692 — resolve the pending workspace selection before creation so
    # an inaccessible/disabled/keyless connection fails the first send clearly.
    workspace_connection = None
    if session_data.workspace_connection_id:
        workspace_connection = await workspace_service.get_accessible_connection(
            db,
            current_user,
            session_data.workspace_connection_id,
            require_enabled=True,
            require_credential=True,
        )
    _validate_workspace_selection(
        workspace_access, workspace_path, workspace_connection
    )

    # Issue #720 — refuse a folder that definitively does not exist on the
    # workspace host before the session row is created.
    folder_warning = await workspace_service.verify_folder_path(
        db, current_user, workspace_connection, workspace_path
    )
    if folder_warning:
        logger.info(
            "Workspace folder %s could not be verified when creating a session (%s)",
            workspace_path,
            folder_warning,
        )

    # Resolve active tool IDs (mirrors create_session endpoint logic)
    active_tool_ids = session_data.active_tool_ids
    if not active_tool_ids:
        # Auto-activate: user's always-on tools + skill tools
        # Treat None and [] the same — both mean "no explicit tools selected"
        always_on_ids: set[str] = set()
        try:
            pref_result = await db.execute(
                select(UserToolPreference.tool_id).where(
                    UserToolPreference.user_id == current_user.id,
                    UserToolPreference.always_on == True,  # noqa: E712
                )
            )
            always_on_ids = {row[0] for row in pref_result.all()}
        except Exception:
            pass

        skill_tool_ids: set[str] = set()
        if session_data.selected_skill_id:
            from ..db.orm.skills import SkillAllowedTool

            skill_result = await db.execute(
                select(SkillAllowedTool.tool_id).where(
                    SkillAllowedTool.skill_id == session_data.selected_skill_id
                )
            )
            skill_tool_ids = {row[0] for row in skill_result.all()}

        active_tool_ids = list(always_on_ids | skill_tool_ids)

    session = await session_service.create_session(
        db=db,
        id=session_id,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        title=session_data.title or "New Chat",
        is_temporary=False,
        is_pinned=session_data.is_pinned,
        selected_template_id=session_data.selected_template_id,
        selected_skill_id=session_data.selected_skill_id,
        selected_model_id=session_data.selected_model_id,
        thinking_enabled=session_data.thinking_enabled,
        reasoning_effort=session_data.reasoning_effort,
        temperature=session_data.temperature,
        auto_route_enabled=session_data.auto_route_enabled,
        auto_select_tools=session_data.auto_select_tools,
        folder_id=folder_id,
        workspace_connection_id=(
            workspace_connection.id if workspace_connection is not None else None
        ),
        # Issue #711 — the session's workspace access level and directory.
        workspace_access=workspace_access,
        workspace_path=workspace_path,
    )

    # Activate tools for the new session
    for tool_id in active_tool_ids:
        try:
            await session_service.add_session_tool(
                db=db,
                session_id=session.id,
                tool_id=tool_id,
                tenant_id=current_user.tenant_id,
            )
        except Exception:
            pass

    # Issue #692 — bind the workspace and activate its managed tool row.
    if workspace_connection is not None:
        session = await workspace_service.bind_session_workspace(
            db,
            current_user,
            session.id,
            workspace_connection,
            workspace_path=workspace_path,
            workspace_access=workspace_access,
        )
        workspace_tool_id = await workspace_service.workspace_tool_id(
            db, workspace_connection.id
        )
        if workspace_tool_id and workspace_tool_id not in active_tool_ids:
            active_tool_ids.append(workspace_tool_id)

    # Issue #687 — apply any account bindings buffered by the drawer on the
    # pending session (best effort; invalid entries are skipped).  The applied
    # map is returned in the session dict so the first run already honours it.
    applied_accounts = await session_service.apply_session_tool_accounts(
        db, session.id, session_data.tool_accounts, current_user.id
    )

    await db.refresh(session)
    return _session_to_dict(
        session,
        active_tool_ids=active_tool_ids,
        tool_accounts=applied_accounts,
    )


# =============================================================================
# Internal helpers
# =============================================================================


def _session_to_dict(
    session: Session,
    active_tool_ids: list[str] | None = None,
    tool_accounts: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Convert a Session ORM object to a plain dict for runner consumption.

    When *active_tool_ids* is provided, it is included in the output so
    that ``_resolve_tool_callables`` (which reads ``session_data`` for
    temporary sessions) can find the active tool IDs directly without an
    extra DB query.  *tool_accounts* carries the per-session account
    bindings for personal tools (Issue #687).
    """
    result = {
        "id": session.id,
        "tenant_id": session.tenant_id,
        "user_id": session.user_id,
        "title": session.title,
        "is_temporary": session.is_temporary,
        "is_pinned": session.is_pinned,
        "selected_template_id": session.selected_template_id,
        "selected_skill_id": session.selected_skill_id,
        "selected_model_id": session.selected_model_id,
        "thinking_enabled": session.thinking_enabled,
        "reasoning_effort": session.reasoning_effort,
        "temperature": session.temperature,
        "auto_route_enabled": session.auto_route_enabled,
        "auto_select_tools": session.auto_select_tools,
        "cross_session_retrieval_enabled": session.cross_session_retrieval_enabled,
        "folder_id": session.folder_id,
        "workspace_connection_id": session.workspace_connection_id,
        "workspace_name": session.workspace_name,
        # Issue #711 — the session's workspace access level, directory and the
        # ceiling the connection applies (resolved again per run by the tool
        # builder, so a stale value can never widen a connection).
        "workspace_access": getattr(session, "workspace_access", None) or "ask",
        "workspace_path": getattr(session, "workspace_path", None),
        "workspace_max_access": session.workspace_max_access,
        "workspace_effective_access": session.workspace_effective_access,
        "created_at": iso_utc(session.created_at),
        "updated_at": iso_utc(session.updated_at),
    }
    if active_tool_ids is not None:
        result["active_tool_ids"] = active_tool_ids
    if tool_accounts is not None:
        result["tool_accounts"] = tool_accounts
    return result


async def _load_session(
    db: AsyncSession, session_id: str
) -> dict[str, Any]:
    """Load a session from MariaDB or Redis, returning a unified dict.

    Raises NotFoundError if neither source has the session.
    """
    # Try DB first
    session = await session_service.get_session_by_id(db, session_id)
    if session is not None:
        # Also load active tool IDs and account bindings for permanent sessions
        active_tool_ids: list[str] = []
        tool_accounts: dict[str, str] = {}
        try:
            sa_result = await db.execute(
                select(
                    SessionActiveTool.tool_id,
                    SessionActiveTool.credential_id,
                ).where(SessionActiveTool.session_id == session_id)
            )
            for tool_id, credential_id in sa_result.all():
                active_tool_ids.append(tool_id)
                if credential_id:
                    tool_accounts[tool_id] = credential_id
        except Exception:
            pass
        return _session_to_dict(
            session,
            active_tool_ids=active_tool_ids,
            tool_accounts=tool_accounts,
        )

    # Try Redis
    temp = await get_temp_session(session_id)
    if temp is not None:
        temp.update(await _temp_workspace_access_fields(db, temp))
        return temp

    raise NotFoundError("Session not found")


async def _temp_workspace_access_fields(
    db: AsyncSession, data: dict[str, Any]
) -> dict[str, Any]:
    """Resolve a temporary session's workspace ceiling at read time."""

    access = workspace_service.normalise_session_access(
        data.get("workspace_access")
    )
    connection_id = data.get("workspace_connection_id")
    connection = (
        await db.get(WorkspaceConnection, connection_id)
        if connection_id
        else None
    )
    max_access = connection.max_session_access if connection is not None else None
    return {
        "workspace_access": access,
        "workspace_path": data.get("workspace_path"),
        "workspace_max_access": max_access,
        "workspace_effective_access": (
            workspace_service.effective_session_access(access, max_access)
            if connection is not None
            else "ask"
        ),
    }


def _validate_workspace_selection(
    workspace_access: str,
    workspace_path: str | None,
    connection: WorkspaceConnection | None,
) -> None:
    """Issue #711 — a level or folder requires a workspace inside its ceiling."""

    if connection is None:
        if workspace_access != "ask" or workspace_path is not None:
            raise ValidationError(
                "Bind a workspace before choosing its access level or folder",
                extra={"code": "no_workspace_bound"},
                status_code=400,
            )
        return
    workspace_service.assert_access_within_cap(workspace_access, connection)


async def _valid_pending_tool_accounts(
    db: AsyncSession,
    assignments: dict[str, str] | None,
    active_tool_ids: list[str],
    user_id: str,
) -> dict[str, str]:
    """Return the subset of *assignments* that may be stored for a temp session.

    Issue #687 — temporary sessions have no activation rows to update, so the
    drawer's pending map is validated once and kept in the Redis blob.
    Invalid entries are dropped instead of failing session creation.
    """
    if not assignments:
        return {}

    active = set(active_tool_ids)
    valid: dict[str, str] = {}
    for tool_id, credential_id in assignments.items():
        if tool_id not in active or not credential_id:
            continue
        try:
            await session_service.validate_tool_account_binding(
                db, tool_id, credential_id, user_id
            )
        except (NotFoundError, ValidationError):
            continue
        valid[tool_id] = credential_id
    return valid


async def _require_session_owner(
    session_data: dict,
    current_user: UserORM,
) -> None:
    """Raise ForbiddenError if the session doesn't belong to the current user."""
    if session_data.get("user_id") != current_user.id:
        raise ForbiddenError("You do not own this session")
    if session_data.get("tenant_id") != current_user.tenant_id:
        raise ForbiddenError("Session belongs to a different tenant")


async def _resolve_folder_id(
    db: AsyncSession,
    folder_id: str | None,
    current_user: UserORM,
) -> str | None:
    """Validate that *folder_id* belongs to the current user.

    Returns the folder id, or None when no folder was requested.  Lookups are
    scoped to the caller, so a user can never file a session into someone
    else's folder (Issue #526).
    """
    if not folder_id:
        return None

    folder = await folder_service.get_folder(
        db,
        folder_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
    )
    if folder is None:
        raise ValidationError("Folder not found")
    return folder.id


async def _truncate_after_message(
    db: AsyncSession,
    session_id: str,
    message: Message,
) -> int:
    """Hard-delete all messages in the session after *message*.

    Deletes feedback rows, file uploads, and the messages themselves.
    Returns the count of messages deleted (excludes the target).
    Does NOT commit — the caller is responsible for committing.
    """
    result = await db.execute(
        select(Message)
        .where(
            Message.session_id == session_id,
            Message.is_deleted == False,  # noqa: E712
            Message.created_at > message.created_at,
        )
        .order_by(Message.created_at)
    )
    subsequent = list(result.scalars().all())

    for msg in subsequent:
        # Delete feedback rows (FK constraint)
        await db.execute(
            delete(MessageFeedback).where(
                MessageFeedback.message_id == msg.id
            )
        )
        # Delete file uploads (MinIO + DB rows)
        await upload_service.delete_uploads_for_message(db, msg.id)
        # Hard-delete the message
        await db.delete(msg)

    return len(subsequent)


def _first_line(text: str) -> str:
    """Return the first non-empty line of *text*, capped at 200 chars."""
    for line in text.splitlines():
        trimmed = line.strip()
        if trimmed:
            return trimmed[:200]
    return text[:200]


# ---------------------------------------------------------------------------
# Tool-output rendering (Issue #649)
# ---------------------------------------------------------------------------

#: A JSON ``\uXXXX`` escape, as produced by ``json.dumps(..., ensure_ascii=True)``.
_UNICODE_ESCAPE_RE = re.compile(r"\\u[0-9a-fA-F]{4}")


def _render_tool_output(output: Any) -> str | None:
    """Render one ``function_result.output`` value as display text.

    Dict/list outputs are JSON-serialized with non-ASCII characters intact.
    A string output is normally already display text and is returned as-is.

    The exception is the compact JSON document the storage formatter used to
    write for dict/list outputs before Issue #649: it was serialized with
    ``ensure_ascii=True``, so every non-ASCII character is a ``\\uXXXX``
    escape.  Such a payload is re-serialized with the characters intact (the
    default separators make the layout identical).  Line-broken JSON is left
    alone — it did not come from that formatter and re-dumping it would
    collapse the layout.
    """
    if output is None:
        return None
    if not isinstance(output, str):
        return json.dumps(output, ensure_ascii=False, default=str)

    # Issue #654 — a custom/MCP tool envelope was stored verbatim before the
    # boundary unwrap existed: ``{"result": "Response: ...\\r\\n..."}``.  Show
    # the payload the tool returned, not the wrapper and its escapes.
    parsed: Any = None
    stripped = output.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(output)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and len(parsed) == 1:
            key, value = next(iter(parsed.items()))
            if key in ("result", "output") and isinstance(value, str):
                return value

    if "\n" in output or "\r" in output or not _UNICODE_ESCAPE_RE.search(output):
        return output
    try:
        if parsed is None:
            parsed = json.loads(output)
    except (TypeError, ValueError):
        return output
    if isinstance(parsed, (dict, list)):
        return json.dumps(parsed, ensure_ascii=False, default=str)
    return output


def _render_tool_output_parts(content: list | None) -> list | None:
    """Return *content* with every ``function_result`` output rendered.

    Used by the conversation export so both the JSON and the plain-text
    transcript match what the chat UI shows (Issue #649).
    """
    if not isinstance(content, list):
        return content
    return [
        (
            {**part, "output": _render_tool_output(part.get("output"))}
            if isinstance(part, dict) and part.get("type") == "function_result"
            else part
        )
        for part in content
    ]


def _build_content_summary(content: list | None) -> list | None:
    """Transform a full content JSON array into a summary array.

    Only the bulky bodies are replaced — every other field on the part
    (``name``, ``is_error``, ``id``, ``call_id``, ``batch_id``, …) is
    preserved so the collapsed UI stays informative:

    - reasoning → {type, chars, summary=first_line} (no ``text``)
    - text → unchanged ``text`` plus {chars, summary}
    - function_result → {type, output_chars, output_summary=first_line}
      (no ``output``)
    - function_call / metrics → passthrough (usually small)

    This avoids shipping multi-KB reasoning/tool bodies over the wire
    in the list endpoint.
    """
    if content is None:
        return None
    if not isinstance(content, list):
        return None

    summary: list[dict] = []

    for part in content:
        if not isinstance(part, dict):
            continue

        ptype = part.get("type", "")

        if ptype in ("reasoning", "text"):
            projected = {k: v for k, v in part.items() if k != "text"}
            text = part.get("text", "") or ""
            if ptype == "text":
                # Keep full text so answers render without a lazy fetch.
                projected["text"] = text
            projected["chars"] = len(text)
            projected["summary"] = _first_line(text)
            summary.append(projected)
        elif ptype == "function_result":
            projected = {k: v for k, v in part.items() if k != "output"}
            out_str = _render_tool_output(part.get("output")) or ""
            projected["output_chars"] = len(out_str)
            projected["output_summary"] = _first_line(out_str)
            summary.append(projected)
        else:
            # function_call, metrics, or unknown — passthrough
            summary.append(dict(part))

    return summary


async def _inject_file_content(
    db: AsyncSession,
    file_ids: list[str],
    user_message: str,
    session_data: dict,
    current_user: UserORM,
) -> tuple[str, list[str], list[str]]:
    """Validate file attachments.

    Returns ``(user_message, valid_file_ids, image_file_ids)``.

    - Issue #791 — an image attachment is admitted only when the session's
      model has ``supports_vision``; the decision and its 422 live in
      :func:`src.agents.vision.guard_image_attachments`, so the widget, the
      demo and the runner answer exactly the same way.
    - Returns the user message UNCHANGED (no text injection — file
      discovery is handled by the built-in ``list_uploaded_files`` tool)
    - Returns valid_file_ids for persistence / ERPNext upload_file tool, and
      image_file_ids for the modes that cannot carry an image and for
      auto-routing over vision-capable models.
    """
    if not file_ids:
        return user_message, [], []

    # Load FileUpload rows
    from ..db.orm.file_uploads import FileUpload as FileUploadORM

    result = await db.execute(
        select(FileUploadORM).where(
            FileUploadORM.id.in_(file_ids),
            FileUploadORM.user_id == current_user.id,
        )
    )
    uploads = list(result.scalars().all())

    if not uploads:
        return user_message, [], []

    # Resolve the model for the capability check
    model_id = session_data.get("selected_model_id")
    model_orm = None
    if model_id:
        from ..db.orm.models import Model as ModelORM

        model_result = await db.execute(
            select(ModelORM).where(ModelORM.id == model_id)
        )
        model_orm = model_result.scalar_one_or_none()

    from ..agents import vision as _vision

    # Issue #788/#791 — the chat UI shows this `detail` verbatim, so it says
    # what the user can do; `code` lets a client react without parsing prose.
    _vision.guard_image_attachments(model_orm, uploads)

    valid_ids = [upload.id for upload in uploads]
    image_ids = [
        upload.id for upload in uploads
        if _vision.is_image_content_type(upload.content_type)
    ]

    # Return the user message unchanged — file metadata is available
    # to the agent via the built-in list_uploaded_files tool.
    return user_message, valid_ids, image_ids


# =============================================================================
# Session CRUD
# =============================================================================


@router.post("/session", response_model=SessionResponse, status_code=201)
async def create_session(
    body: SessionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Create a permanent (DB) or temporary (Redis) session.

    If ``active_tool_ids`` is not provided, auto-activates tools that the
    user has marked as "always on" in their preferences.
    """
    requested_id = (body.id or "").strip() or None
    if requested_id is not None:
        try:
            requested_id = str(uuid.UUID(requested_id))
        except (ValueError, AttributeError, TypeError):
            raise ValidationError("Invalid session id")

    # Materialising an already-created pending session is idempotent for its
    # owner (e.g. a double click or a race with the first message), and foreign
    # ids keep answering 404 instead of revealing another user's session.
    if requested_id is not None:
        existing = await session_service.get_session_by_id(db, requested_id)
        if existing is not None:
            if (
                existing.user_id != current_user.id
                or existing.tenant_id != current_user.tenant_id
            ):
                raise NotFoundError("Session not found")
            return SessionResponse.model_validate(existing)

    # Issue #526 — folders only apply to permanent sessions.
    folder_id = await _resolve_folder_id(db, body.folder_id, current_user)
    if body.is_temporary and folder_id is not None:
        raise ValidationError(
            "Folders are not supported for temporary sessions"
        )

    # Issue #711 — validate the session's workspace access level and directory
    # before anything is created.  Omitted values keep ``ask`` and the root.
    workspace_access = workspace_service.clean_session_access(body.workspace_access)
    workspace_path = workspace_service.clean_workspace_path(body.workspace_path)

    # Issue #692 — resolve the selected workspace before creating the session.
    workspace_connection = None
    if body.workspace_connection_id:
        workspace_connection = await workspace_service.get_accessible_connection(
            db,
            current_user,
            body.workspace_connection_id,
            require_enabled=True,
            require_credential=True,
        )
    _validate_workspace_selection(
        workspace_access, workspace_path, workspace_connection
    )

    # Issue #720 — refuse a folder that definitively does not exist on the
    # workspace host before anything is created.
    folder_warning = await workspace_service.verify_folder_path(
        db, current_user, workspace_connection, workspace_path
    )
    if folder_warning:
        logger.info(
            "Workspace folder %s could not be verified when creating a session (%s)",
            workspace_path,
            folder_warning,
        )

    # Resolve active tool IDs: explicit list > always-on + skill tools > empty
    active_tool_ids = body.active_tool_ids
    if not active_tool_ids:
        # Auto-activate: user's always-on tools + skill tools
        # Treat None and [] the same — both mean "no explicit tools selected"
        always_on_ids: set[str] = set()
        try:
            pref_result = await db.execute(
                select(UserToolPreference.tool_id).where(
                    UserToolPreference.user_id == current_user.id,
                    UserToolPreference.always_on == True,  # noqa: E712
                )
            )
            always_on_ids = {row[0] for row in pref_result.all()}
        except Exception:
            logger.debug("user_tool_preferences table not available, skipping always-on tools")

        # Include skill's tools if a skill is selected
        skill_tool_ids: set[str] = set()
        if body.selected_skill_id:
            from ..db.orm.skills import SkillAllowedTool

            result = await db.execute(
                select(SkillAllowedTool.tool_id).where(
                    SkillAllowedTool.skill_id == body.selected_skill_id
                )
            )
            skill_tool_ids = {row[0] for row in result.all()}

        active_tool_ids = list(always_on_ids | skill_tool_ids)

    if body.is_temporary:
        # Create in Redis
        session_id = requested_id or str(uuid.uuid4())
        if workspace_connection is not None:
            tool = await workspace_service.ensure_connection_tool(
                db, workspace_connection
            )
            if tool.id not in active_tool_ids:
                active_tool_ids.append(tool.id)
            await db.commit()
        data: dict[str, Any] = {
            "id": session_id,
            "tenant_id": current_user.tenant_id,
            "user_id": current_user.id,
            "title": body.title,
            "is_temporary": True,
            "is_pinned": body.is_pinned,
            "selected_template_id": body.selected_template_id,
            "selected_skill_id": body.selected_skill_id,
            "selected_model_id": body.selected_model_id,
            "auto_route_enabled": body.auto_route_enabled,
            "auto_select_tools": body.auto_select_tools,
            "thinking_enabled": body.thinking_enabled,
            "reasoning_effort": body.reasoning_effort,
            "temperature": body.temperature,
            "active_tool_ids": active_tool_ids,
            "workspace_connection_id": (
                workspace_connection.id if workspace_connection is not None else None
            ),
            "workspace_name": (
                workspace_connection.name if workspace_connection is not None else None
            ),
            # Issue #711 — the session's own workspace access level and the
            # directory inside the connection root it works in.
            "workspace_access": workspace_access,
            "workspace_path": workspace_path,
            # Issue #687 — account bindings for personal tools (email,
            # calendar, tasks) buffered by the drawer before creation.
            "tool_accounts": await _valid_pending_tool_accounts(
                db, body.tool_accounts, active_tool_ids, current_user.id
            ),
            "created_at": iso_utc(datetime.now(timezone.utc)),
            "updated_at": iso_utc(datetime.now(timezone.utc)),
        }
        await store_temp_session(session_id, data)

        # Return a SessionResponse-compatible dict
        return {
            "id": session_id,
            "tenant_id": current_user.tenant_id,
            "user_id": current_user.id,
            "title": body.title,
            "is_temporary": True,
            "is_pinned": body.is_pinned,
            "selected_template_id": body.selected_template_id,
            "selected_skill_id": body.selected_skill_id,
            "selected_model_id": body.selected_model_id,
            "auto_route_enabled": body.auto_route_enabled,
            "auto_select_tools": body.auto_select_tools,
            "thinking_enabled": body.thinking_enabled,
            "reasoning_effort": body.reasoning_effort,
            "temperature": body.temperature,
            "tags": [],
            "folder_id": None,
            "workspace_connection_id": (
                workspace_connection.id if workspace_connection is not None else None
            ),
            "workspace_name": (
                workspace_connection.name if workspace_connection is not None else None
            ),
            # Issue #711 — the session's workspace access level and directory.
            "workspace_access": workspace_access,
            "workspace_path": workspace_path,
            "workspace_max_access": (
                workspace_connection.max_session_access
                if workspace_connection is not None
                else None
            ),
            "workspace_effective_access": (
                workspace_service.effective_session_access(
                    workspace_access, workspace_connection.max_session_access
                )
                if workspace_connection is not None
                else "ask"
            ),
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
    else:
        # Create in MariaDB
        try:
            session = await session_service.create_session(
                db=db,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                title=body.title,
                id=requested_id,
                is_temporary=False,
                is_pinned=body.is_pinned,
                selected_template_id=body.selected_template_id,
                selected_skill_id=body.selected_skill_id,
                selected_model_id=body.selected_model_id,
                auto_route_enabled=body.auto_route_enabled,
                auto_select_tools=body.auto_select_tools,
                thinking_enabled=body.thinking_enabled,
                reasoning_effort=body.reasoning_effort,
                temperature=body.temperature,
                folder_id=folder_id,
                workspace_connection_id=(
                    workspace_connection.id if workspace_connection is not None else None
                ),
                # Issue #711 — the session's workspace access level and directory.
                workspace_access=workspace_access,
                workspace_path=workspace_path,
            )
        except IntegrityError:
            if requested_id is None:
                raise
            await db.rollback()
            existing = await session_service.get_session_by_id(db, requested_id)
            if (
                existing is None
                or existing.user_id != current_user.id
                or existing.tenant_id != current_user.tenant_id
            ):
                raise
            return SessionResponse.model_validate(existing)

        # Auto-activate always-on tools for permanent session
        for tool_id in active_tool_ids:
            try:
                await session_service.add_session_tool(
                    db=db,
                    session_id=session.id,
                    tool_id=tool_id,
                    tenant_id=current_user.tenant_id,
                )
            except Exception:
                logger.debug(
                    "Could not auto-activate always-on tool %s for session %s",
                    tool_id,
                    session.id,
                )

        # Issue #692 — bind the workspace and activate its managed tool row.
        if workspace_connection is not None:
            session = await workspace_service.bind_session_workspace(
                db,
                current_user,
                session.id,
                workspace_connection,
                workspace_path=workspace_path,
                workspace_access=workspace_access,
            )
            # Keep the loaded relationship so the response can expose the name
            # without an async lazy load.
            session.workspace_connection = workspace_connection

        # Issue #687 — account bindings sent with the session creation
        # request (best effort; invalid entries are skipped).
        await session_service.apply_session_tool_accounts(
            db, session.id, body.tool_accounts, current_user.id
        )

        return SessionResponse.model_validate(session)


@router.get("/sessions", response_model=list[SessionResponse])
async def list_sessions(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List the current user's permanent sessions (temp sessions excluded).

    The sidebar uses the paged ``/sessions/sidebar`` endpoints instead; this
    endpoint is kept for clients that still request the full list.
    """
    sessions = await session_service.list_sessions_for_user(
        db=db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
    )
    responses = [SessionResponse.model_validate(s) for s in sessions]
    return await _annotate_run_state(responses, db, current_user.id)


@router.get("/sessions/sidebar", response_model=SidebarSummaryResponse)
async def get_sessions_sidebar(
    per_group: int = Query(
        default=session_service.DEFAULT_SIDEBAR_PER_GROUP,
        ge=1,
        le=session_service.MAX_SIDEBAR_PER_GROUP,
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return the first page of each sidebar folder group, plus totals.

    Only sessions that belong to a group are returned (empty groups are
    omitted).  Clients use ``total`` to render a "Show N more sessions" row.
    """
    sessions, totals = await session_service.list_sidebar_summary(
        db=db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        per_group=per_group,
    )

    by_folder: dict[str | None, list[SessionResponse]] = {}
    responses = [SessionResponse.model_validate(s) for s in sessions]
    await _annotate_run_state(responses, db, current_user.id)
    for response in responses:
        by_folder.setdefault(response.folder_id, []).append(response)

    # Folders first (id order), Unfiled last.  Order is not significant to
    # the client, which renders groups from its folder list.
    groups = [
        SidebarGroupResponse(
            key=folder_id or session_service.SIDEBAR_UNFILED_KEY,
            folder_id=folder_id,
            total=total,
            sessions=by_folder.get(folder_id, []),
        )
        for folder_id, total in sorted(
            totals.items(), key=lambda item: (item[0] is None, item[0] or "")
        )
    ]
    return SidebarSummaryResponse(per_group=per_group, groups=groups)


@router.get("/sessions/sidebar/group", response_model=SidebarGroupPageResponse)
async def get_sessions_sidebar_group(
    group: str = Query(min_length=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(
        default=session_service.DEFAULT_SIDEBAR_PER_GROUP,
        ge=1,
        le=session_service.MAX_SIDEBAR_PER_GROUP,
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return one page of a single sidebar folder group.

    ``group`` is ``"unfiled"`` (sessions with no folder) or a folder id owned
    by the caller.  ``total`` is the group's full visible count, so the client
    can compute how many rows remain.
    """
    if group == session_service.SIDEBAR_UNFILED_KEY:
        folder_id: str | None = None
    else:
        folder_id = await _resolve_folder_id(db, group, current_user)

    sessions, total = await session_service.list_sidebar_group_page(
        db=db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        folder_id=folder_id,
        offset=offset,
        limit=limit,
    )
    responses = [SessionResponse.model_validate(s) for s in sessions]
    await _annotate_run_state(responses, db, current_user.id)
    return SidebarGroupPageResponse(
        key=group,
        folder_id=folder_id,
        total=total,
        offset=offset,
        limit=limit,
        sessions=responses,
    )


@router.get("/session/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Get a session by ID (from DB or Redis).

    If the session does not yet exist (lazy creation), returns a minimal
    pending session instead of 404 so the frontend avoids console errors.
    """
    try:
        data = await _load_session(db, session_id)
        await _require_session_owner(data, current_user)
    except NotFoundError:
        now = datetime.now(timezone.utc)
        return {
            "id": session_id,
            "tenant_id": current_user.tenant_id,
            "user_id": current_user.id,
            "title": "New Chat",
            "is_temporary": False,
            "is_pinned": False,
            "is_pending": True,
            "selected_template_id": None,
            "selected_skill_id": None,
            "selected_model_id": None,
            "thinking_enabled": None,
            "reasoning_effort": None,
            "temperature": None,
            "auto_route_enabled": False,
            "auto_select_tools": True,
            "cross_session_retrieval_enabled": None,
            "tags": [],
            "folder_id": None,
            "workspace_connection_id": None,
            "workspace_name": None,
            "running": False,
            "run_id": None,
            "created_at": now,
            "updated_at": now,
        }

    lease = await get_run(session_id)
    return {
        "id": data["id"],
        "tenant_id": data["tenant_id"],
        "user_id": data["user_id"],
        "title": data["title"],
        "is_temporary": data.get("is_temporary", False),
        "is_pinned": data.get("is_pinned", False),
        "selected_template_id": data.get("selected_template_id"),
        "selected_skill_id": data.get("selected_skill_id"),
        "selected_model_id": data.get("selected_model_id"),
        "thinking_enabled": data.get("thinking_enabled"),
        "reasoning_effort": data.get("reasoning_effort"),
        "temperature": data.get("temperature"),
        "auto_route_enabled": data.get("auto_route_enabled", False),
        "auto_select_tools": data.get("auto_select_tools", True),
        "cross_session_retrieval_enabled": data.get("cross_session_retrieval_enabled"),
        "tags": data.get("tags", []),
        "folder_id": data.get("folder_id"),
        "workspace_connection_id": data.get("workspace_connection_id"),
        "workspace_name": data.get("workspace_name"),
        # Issue #711 — the session's own workspace access level and directory.
        "workspace_access": data.get("workspace_access") or "ask",
        "workspace_path": data.get("workspace_path"),
        "workspace_max_access": data.get("workspace_max_access"),
        "workspace_effective_access": data.get("workspace_effective_access") or "ask",
        "running": lease is not None,
        "run_id": lease.run_id if lease is not None else None,
        "created_at": _parse_datetime(data.get("created_at")),
        "updated_at": _parse_datetime(data.get("updated_at")),
    }


@router.put("/session/{session_id}", response_model=SessionResponse)
async def update_session(
    session_id: str,
    body: SessionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Update a session's fields (DB or Redis)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)
    update_fields = body.model_dump(exclude_unset=True)

    # Issue #526 — moving a session between folders.
    if "folder_id" in update_fields:
        if is_temp:
            raise ValidationError(
                "Folders are not supported for temporary sessions"
            )
        update_fields["folder_id"] = await _resolve_folder_id(
            db, update_fields["folder_id"], current_user
        )

    # Detect skill change
    old_skill_id = data.get("selected_skill_id")
    skill_changed = "selected_skill_id" in update_fields
    new_skill_id = update_fields.get("selected_skill_id") if skill_changed else None

    # Issue #711 — the session's workspace access level and directory.  A
    # change is security-relevant, so the validated fields are audited once the
    # row is actually written.
    if "workspace_access" in update_fields:
        update_fields["workspace_access"] = workspace_service.clean_session_access(
            update_fields["workspace_access"]
        )
    if "workspace_path" in update_fields:
        update_fields["workspace_path"] = workspace_service.clean_workspace_path(
            update_fields["workspace_path"]
        )
    if "workspace_access" in update_fields or "workspace_path" in update_fields:
        connection_id = data.get("workspace_connection_id")
        connection = (
            await db.get(WorkspaceConnection, connection_id)
            if connection_id
            else None
        )
        if connection is None:
            raise ValidationError(
                "Bind a workspace before choosing its access level or folder",
                extra={"code": "no_workspace_bound"},
                status_code=400,
            )
        if "workspace_access" in update_fields:
            workspace_service.assert_access_within_cap(
                update_fields["workspace_access"], connection
            )
        # Issue #720 — the folder must exist on the workspace host.
        if "workspace_path" in update_fields and update_fields["workspace_path"]:
            folder_warning = await workspace_service.verify_folder_path(
                db, current_user, connection, update_fields["workspace_path"]
            )
            if folder_warning:
                logger.info(
                    "Workspace folder %s could not be verified for session %s (%s)",
                    update_fields["workspace_path"],
                    session_id,
                    folder_warning,
                )

    async def _audit_workspace_access_change() -> None:
        changes = {
            field: {
                "old_value": data.get(field),
                "new_value": update_fields[field],
            }
            for field in ("workspace_access", "workspace_path")
            if field in update_fields and update_fields[field] != data.get(field)
        }
        if not changes:
            return
        try:
            await audit_service.write_audit_log(
                db=db,
                actor=current_user,
                action="session.workspace_access_changed",
                target_type="session",
                target_id=session_id,
                payload=changes,
                tenant_id=current_user.tenant_id,
            )
        except Exception:
            logger.warning("Failed to write audit log for workspace access change")

    if is_temp:
        # Capture old values before mutation (for audit)
        old_auto_select_tools = data.get("auto_select_tools", True)

        # Update Redis blob
        data.update(update_fields)
        data["updated_at"] = iso_utc(datetime.now(timezone.utc))

        # Sync skill tools in Redis blob
        if skill_changed:
            always_on_ids: set[str] = set()
            try:
                pref_result = await db.execute(
                    select(UserToolPreference.tool_id).where(
                        UserToolPreference.user_id == current_user.id,
                        UserToolPreference.always_on == True,  # noqa: E712
                    )
                )
                always_on_ids = {row[0] for row in pref_result.all()}
            except Exception:
                logger.debug("user_tool_preferences table not available, skipping always-on tools")

            # Fetch old skill tool IDs
            from ..db.orm.skills import SkillAllowedTool

            old_tool_ids: set[str] = set()
            if old_skill_id:
                result = await db.execute(
                    select(SkillAllowedTool.tool_id).where(
                        SkillAllowedTool.skill_id == old_skill_id
                    )
                )
                old_tool_ids = {row[0] for row in result.all()}

            # Fetch new skill tool IDs
            new_tool_ids: set[str] = set()
            if new_skill_id:
                result = await db.execute(
                    select(SkillAllowedTool.tool_id).where(
                        SkillAllowedTool.skill_id == new_skill_id
                    )
                )
                new_tool_ids = {row[0] for row in result.all()}

            current_active = set(data.get("active_tool_ids") or [])
            to_remove = old_tool_ids - new_tool_ids - always_on_ids
            to_add = new_tool_ids - current_active
            data["active_tool_ids"] = list((current_active - to_remove) | to_add)

        await store_temp_session(session_id, data)
        await _audit_workspace_access_change()

        # Audit: auto_select_tools change
        if "auto_select_tools" in update_fields:
            old_val = old_auto_select_tools
            new_val = update_fields.get("auto_select_tools")
            if old_val != new_val:
                try:
                    await audit_service.write_audit_log(
                        db=db,
                        actor=current_user,
                        action="session.auto_select_tools_changed",
                        target_type="session",
                        target_id=session_id,
                        payload={
                            "old_value": old_val,
                            "new_value": new_val,
                        },
                        tenant_id=current_user.tenant_id,
                    )
                except Exception:
                    logger.warning("Failed to write audit log for auto_select_tools change")

        workspace_fields = await _temp_workspace_access_fields(db, data)
        return {
            "id": data["id"],
            "tenant_id": data["tenant_id"],
            "user_id": data["user_id"],
            "title": data["title"],
            "is_temporary": True,
            "is_pinned": data.get("is_pinned", False),
            "selected_template_id": data.get("selected_template_id"),
            "selected_skill_id": data.get("selected_skill_id"),
            "selected_model_id": data.get("selected_model_id"),
            "thinking_enabled": data.get("thinking_enabled"),
            "reasoning_effort": data.get("reasoning_effort"),
            "temperature": data.get("temperature"),
            "auto_select_tools": data.get("auto_select_tools", True),
            "cross_session_retrieval_enabled": data.get("cross_session_retrieval_enabled"),
            "tags": [],
            "folder_id": data.get("folder_id"),
            "workspace_connection_id": data.get("workspace_connection_id"),
            "workspace_name": data.get("workspace_name"),
            # Issue #711 — the session's own workspace access level and the
            # directory inside the connection root it works in.
            "workspace_access": workspace_fields["workspace_access"],
            "workspace_path": workspace_fields["workspace_path"],
            "workspace_max_access": workspace_fields["workspace_max_access"],
            "workspace_effective_access": workspace_fields[
                "workspace_effective_access"
            ],
            "created_at": _parse_datetime(data.get("created_at")),
            "updated_at": datetime.now(timezone.utc),
        }
    else:
        session = await session_service.update_session(
            db=db,
            session_id=session_id,
            **update_fields,
        )
        await _audit_workspace_access_change()

        if skill_changed:
            always_on_ids: list[str] = []
            try:
                pref_result = await db.execute(
                    select(UserToolPreference.tool_id).where(
                        UserToolPreference.user_id == current_user.id,
                        UserToolPreference.always_on == True,  # noqa: E712
                    )
                )
                always_on_ids = [row[0] for row in pref_result.all()]
            except Exception:
                logger.debug("user_tool_preferences table not available, skipping always-on tools")

            await session_service.sync_session_tools_for_skill(
                db=db,
                session_id=session_id,
                old_skill_id=old_skill_id,
                new_skill_id=new_skill_id,
                tenant_id=current_user.tenant_id,
                always_on_ids=always_on_ids,
            )

        # Audit: auto_select_tools change
        if "auto_select_tools" in update_fields:
            old_val = data.get("auto_select_tools", True)
            new_val = update_fields.get("auto_select_tools")
            if old_val != new_val:
                try:
                    await audit_service.write_audit_log(
                        db=db,
                        actor=current_user,
                        action="session.auto_select_tools_changed",
                        target_type="session",
                        target_id=session_id,
                        payload={
                            "old_value": old_val,
                            "new_value": new_val,
                        },
                        tenant_id=current_user.tenant_id,
                    )
                except Exception:
                    logger.warning("Failed to write audit log for auto_select_tools change")

        return SessionResponse.model_validate(session)


async def _delete_subagent_runs(db: AsyncSession, session_id: str) -> None:
    """Issue #758 — no persisted child run may outlive its parent session.

    Best effort: a failure here must never block deleting the session itself.
    """
    try:
        from ..services import subagent_run_service

        await subagent_run_service.delete_for_session(db, session_id)
    except Exception:
        logger.debug(
            "Subagent run cleanup failed for session %s",
            session_id,
            exc_info=True,
        )


@router.delete("/session/{session_id}", status_code=204)
async def delete_session(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Delete a session (DB or Redis). Cleans up file uploads for temp sessions.

    A live run is cancelled first (waiting briefly for the lease to clear);
    the deletion lock blocks any new run until the session is gone.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    token = await begin_session_delete(session_id)
    if token is None:
        raise SessionBusyError(session_id, None, "delete")
    try:
        await _stop_run_for_session_delete(session_id)
        # Issue #694 — no pending command approval may outlive its session.
        await workspace_approvals.cancel_pending(
            db,
            actor_user_id=current_user.id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            reason="session_deleted",
        )
        await workspace_approvals.delete_for_session(db, session_id)
        # Issue #758 — persisted child runs go with their session.
        await _delete_subagent_runs(db, session_id)

        is_temp = data.get("is_temporary", False)

        if is_temp:
            # Clean up associated file uploads (MinIO + DB) before deleting
            # Redis keys
            uploaded_ids: list[str] = data.get("uploaded_file_ids", [])
            for file_id in uploaded_ids:
                await upload_service._delete_temp_upload_by_id(db, file_id)
            await delete_temp_session(session_id)
            await clear_session_run_state(
                session_id, data.get("user_id") or current_user.id,
            )
        else:
            await session_service.delete_session(db, session_id)
    finally:
        await end_session_delete(session_id, token)


@router.post("/sessions/delete")
async def delete_sessions_batch(
    body: BatchDeleteSessionsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Batch-delete multiple sessions (DB and/or Redis).

    Accepts up to 100 session IDs.  Returns a structured response with
    counts of deleted / skipped / errored sessions.

    Skips (rather than fails) sessions that don't exist or aren't owned
    by the current user, so that a batch of 10 where 1 is unauthorized
    still deletes the other 9.
    """
    ids = body.ids

    if not ids:
        raise ValidationError("ids must be a non-empty list of session IDs")

    if len(ids) > 100:
        raise ValidationError("Cannot delete more than 100 sessions at once")

    # Issue #694 — cancel and clean any pending command approvals first.
    for session_id in ids:
        await workspace_approvals.cancel_pending(
            db,
            actor_user_id=current_user.id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            reason="session_deleted",
        )
        await workspace_approvals.delete_for_session(db, session_id)
        # Issue #758 — persisted child runs go with their session.
        await _delete_subagent_runs(db, session_id)

    result = await session_service.delete_sessions_batch(
        db=db,
        session_ids=ids,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
    )

    return result


@router.post("/sessions/move")
async def move_sessions_batch_endpoint(
    body: BatchMoveSessionsRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Batch-move multiple sessions into a folder (or Unfiled).

    Accepts up to 100 session IDs.  Returns a structured response with
    counts of moved / skipped sessions.

    Skips (rather than fails) sessions that don't exist, aren't owned,
    are temporary, or are already in the target folder.
    """
    ids = body.ids

    if not ids:
        raise ValidationError("ids must be a non-empty list of session IDs")

    if len(ids) > 100:
        raise ValidationError("Cannot move more than 100 sessions at once")

    folder_id = await _resolve_folder_id(db, body.folder_id, current_user)

    result = await session_service.move_sessions_batch(
        db=db,
        session_ids=ids,
        folder_id=folder_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
    )

    return result


@router.post("/session/{session_id}/finalize", response_model=SessionResponse)
async def finalize_temp_session(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Convert a temporary (Redis) session into a permanent (MariaDB) session.

    Migrates messages, tool activations, and file uploads from Redis to
    MariaDB. Returns the new permanent session.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if not data.get("is_temporary", False):
        raise ValidationError("Session is already permanent")

    temp_messages = await get_temp_messages(session_id)
    session = await session_service.finalize_session(db, data, temp_messages)

    # Clean up Redis keys
    await delete_temp_session(session_id)

    logger.info(
        "Finalized temporary session %s — migrated %d messages, %d tools",
        session_id,
        len(temp_messages),
        len(data.get("active_tool_ids") or []),
    )

    return SessionResponse.model_validate(session)


# =============================================================================
# Messages
# =============================================================================


@router.get(
    "/session/{session_id}/messages",
    response_model=PaginatedMessagesResponse,
)
async def list_messages(
    session_id: str,
    before: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List messages for a session (DB or Redis).

    Supports cursor-based pagination with ``before`` (cursor string in
    ``{created_at_iso}|{message_id}`` format) and ``limit`` (default 50,
    max 100).  Omitting ``before`` returns the most recent messages.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)

    if is_temp:
        msgs = await get_temp_messages(session_id)
        # Temporary messages are stored as ISO strings that may be aware
        # (``+00:00``) or naive, so every comparison below happens on a
        # naive-UTC value (Issue #793).
        msgs.sort(key=_temp_created_at, reverse=True)

        # Apply cursor
        if before:
            cursor_ts_str, cursor_id = _parse_cursor(before)
            cursor_ts = to_naive_utc(_parse_datetime(cursor_ts_str))
            filtered = [
                m for m in msgs
                if _temp_created_at(m) < cursor_ts
                or (
                    _temp_created_at(m) == cursor_ts
                    and m.get("id", "") < cursor_id
                )
            ]
        else:
            filtered = msgs

        page = filtered[:limit]
        has_more = len(filtered) > limit

        # Reverse back to chronological order for display
        page.reverse()

        return PaginatedMessagesResponse(
            items=[
                MessageResponse(
                    id=m.get("id", ""),
                    session_id=session_id,
                    sender=m.get("sender", "user"),
                    content=_build_content_summary(m.get("content")),
                    model_id=m.get("model_id"),
                    model_name=m.get("model_name"),
                    model_provider=m.get("model_provider"),
                    tool_calls=m.get("tool_calls"),
                    tokens_in=m.get("tokens_in"),
                    tokens_out=m.get("tokens_out"),
                    is_deleted=m.get("is_deleted", False),
                    summarized=m.get("summarized", False),
                    created_at=_parse_datetime(m.get("created_at")),
                    updated_at=_parse_datetime(m.get("updated_at")),
                )
                for m in page
            ],
            has_more=has_more,
        )

    else:
        # Build base query
        query = (
            select(Message)
            .options(selectinload(Message.model))
            .where(
                Message.session_id == session_id,
                Message.is_deleted == False,  # noqa: E712
            )
        )

        # Apply cursor for pagination (fetch messages OLDER than cursor)
        if before:
            cursor_ts_str, cursor_id = _parse_cursor(before)
            # A MariaDB DATETIME column carries no zone: bind naive UTC.
            cursor_ts = to_naive_utc(_parse_datetime(cursor_ts_str))
            query = query.where(
                or_(
                    Message.created_at < cursor_ts,
                    and_(
                        Message.created_at == cursor_ts,
                        Message.id < cursor_id,
                    ),
                )
            )

        # Fetch one extra row to determine has_more
        fetch_limit = limit + 1
        result = await db.execute(
            query
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(fetch_limit)
        )
        rows = result.scalars().all()

        # Determine if there are more rows
        has_more = len(rows) > limit
        page = rows[:limit]

        # Reverse to chronological order for display
        page.reverse()

        return PaginatedMessagesResponse(
            items=[
                MessageResponse(
                    id=m.id,
                    session_id=m.session_id,
                    sender=m.sender,
                    content=_build_content_summary(m.content),
                    model_id=m.model_id,
                    model_name=m.model.name if m.model else None,
                    model_provider=m.model.provider if m.model else None,
                    tool_calls=m.tool_calls,
                    tokens_in=m.tokens_in,
                    tokens_out=m.tokens_out,
                    is_deleted=m.is_deleted,
                    summarized=m.summarized,
                    created_at=m.created_at,
                    updated_at=m.updated_at,
                )
                for m in page
            ],
            has_more=has_more,
        )


@router.get(
    "/session/{session_id}/message/{message_id}/step/{index:int}",
    response_model=StepDetailResponse,
)
async def get_message_step(
    session_id: str,
    message_id: str,
    index: int,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Fetch the full body of a single step in a message.

    Used by the frontend to lazy-load reasoning and tool-result bodies
    only when the user expands a collapsed step row.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)

    if is_temp:
        msgs = await get_temp_messages(session_id)
        msg = next(
            (m for m in msgs if m.get("id") == message_id),
            None,
        )
    else:
        msg_result = await db.execute(
            select(Message).where(
                Message.id == message_id,
                Message.session_id == session_id,
            )
        )
        msg_orm = msg_result.scalar_one_or_none()
        if msg_orm is None:
            raise NotFoundError("Message not found")
        msg = {
            "id": msg_orm.id,
            "session_id": msg_orm.session_id,
            "content": msg_orm.content,
        }

    if msg is None:
        raise NotFoundError("Message not found")

    content = msg.get("content") or []
    if not isinstance(content, list) or index < 0 or index >= len(content):
        raise NotFoundError("Step index out of bounds")

    part = content[index]
    if not isinstance(part, dict):
        raise NotFoundError("Step is not a JSON object")

    ptype = part.get("type", "")
    response: dict = {
        "index": index,
        "type": ptype,
        "name": part.get("name"),
        "args": part.get("arguments") if ptype == "function_call" else None,
        "is_error": part.get("is_error") if ptype == "function_result" else None,
        "call_id": part.get("call_id"),
        "batch_id": part.get("batch_id"),
    }

    if ptype in ("reasoning", "text"):
        response["full_text"] = part.get("text")
    elif ptype == "function_result":
        rendered = _render_tool_output(part.get("output"))
        if rendered is not None:
            response["full_output"] = rendered

    return StepDetailResponse(**response)


class GoalBasedSkill(NamedTuple):
    """What the send loop needs from a goal-based skill row (Issue #448)."""

    title: str
    goal: str
    max_turns: int | None


async def _resolve_goal_based_skill(
    db: AsyncSession, skill_id: str | None
) -> GoalBasedSkill | None:
    """Return the goal-based skill *skill_id* names, or ``None``.

    Issue #772 — the single reader of a goal-based skill row for the send
    loop.  A goal-based skill is an autonomous objective (Issue #448), so a
    session that selects one must run as autopilot whichever composer mode the
    client sent.  The old inline guard asked
    ``not (body.autopilot is False and body.background is False)``, but both
    request fields are plain ``bool = False`` and a client never sends an
    explicit ``false``, so the guard was always false in Chat mode and the
    automatic autopilot never started.

    ``None`` covers every "nothing to run" case — no skill selected, the skill
    is missing or not goal-based, it carries no goal text, or the lookup
    failed.  A failed lookup is logged and never fails the send: the run then
    continues as an ordinary turn.
    """

    if not skill_id:
        return None
    try:
        from ..db.orm.skills import Skill as SkillORM

        result = await db.execute(select(SkillORM).where(SkillORM.id == skill_id))
        skill = result.scalar_one_or_none()
    except Exception:
        logger.warning("Failed to check goal-based skill", exc_info=True)
        return None
    if skill is None or getattr(skill, "execution_type", None) != "goal_based":
        return None
    goal = str(getattr(skill, "goal", None) or "").strip()
    if not goal:
        return None

    max_turns: int | None = None
    agent_config = getattr(skill, "agent_config", None)
    if isinstance(agent_config, dict):
        raw_turns = agent_config.get("max_turns")
        if raw_turns is not None and not isinstance(raw_turns, bool):
            try:
                parsed = int(raw_turns)
            except (TypeError, ValueError):
                parsed = 0
            if parsed > 0:
                max_turns = parsed

    return GoalBasedSkill(
        title=str(getattr(skill, "title", None) or ""),
        goal=goal,
        max_turns=max_turns,
    )


@router.post(
    "/session/{session_id}/message",
    response_model=SendMessageResponse,
)
async def send_message(
    session_id: str,
    body: MessageCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Send a user message and run the agent.

    When the request includes ``Accept: text/event-stream`` the response
    is a Server-Sent Events stream.  Otherwise a plain JSON response is
    returned (Phase 6 backward-compatible path).
    """
    # ---- Lazy session creation (Phase 2 — Issue #329) ------------------
    # If the session doesn't exist yet and the request includes session
    # creation data, create it now before processing the first message.
    try:
        data = await _load_session(db, session_id)
        await _require_session_owner(data, current_user)
    except NotFoundError:
        if body.session_data is None:
            # Frontend didn't send session creation data (e.g. pendingFlag
            # race).  Create the session with defaults instead of returning
            # 404, which would trigger a fetchEventSource retry loop.
            logger.info(
                "Lazy-creating session %s with defaults (no session_data)",
                session_id,
            )
            body.session_data = SessionCreate(
                title="New Chat",
                auto_route_enabled=True,
            )
        logger.info(
            "Lazy-creating session %s on first message", session_id,
        )
        data = await _lazy_create_session(
            db, session_id, body.session_data, current_user,
        )

    # ---- Temp → permanent promotion (Issue #336) -----------------------
    # If the user uploaded files to a temp session (created by upload_file
    # when the session didn't exist yet) and then sends a message with
    # session_data, promote the session to permanent.
    if data.get("is_temporary") and body.session_data is not None:
        logger.info(
            "Promoting temp session %s to permanent on first message",
            session_id,
        )
        try:
            data = await _lazy_create_session(
                db, session_id, body.session_data, current_user,
            )
        except IntegrityError:
            # Race: upload_file already created the permanent session.
            # Re-fetch the existing session data.
            logger.info(
                "Session %s already promoted to permanent by concurrent request — re-fetching",
                session_id,
            )
            await db.rollback()
            data = await _load_session(db, session_id)
        else:
            # Re-link any files uploaded during the pending phase
            await upload_service.link_pending_uploads_to_session(
                db, session_id, current_user.id,
            )
            # Clean up the stale Redis temp entry
            await delete_temp_session(session_id)

    # ---- Goal-Based Skill implies autopilot (Issue #448, #772) -----------
    # Resolved before the run lease is taken, so the lease is acquired as
    # ``autopilot``, the streaming path starts the autopilot loop and the
    # non-streaming path calls ``run_autopilot`` — all from one decision.
    # Issue #772: the old guard required the request to *not* carry an
    # explicit ``false``; both fields default to ``False`` and a client never
    # sends ``false``, so a goal-based skill sent in Chat mode ran a single
    # ordinary turn whose prompt still demanded ``task_complete``.
    _goal_based = (
        None
        if body.plan
        else await _resolve_goal_based_skill(db, data.get("selected_skill_id"))
    )
    if _goal_based is not None and data.get("is_temporary", False):
        # Autopilot needs a permanent session, so a temporary one keeps its
        # ordinary single turn instead of failing the send.
        logger.warning(
            "Goal-based skill '%s' ignored: temporary sessions cannot run "
            "autopilot",
            _goal_based.title,
        )
        _goal_based = None
    if _goal_based is not None:
        body.autopilot = True
        logger.info(
            "Goal-based skill '%s' auto-enabled autopilot",
            _goal_based.title,
        )
    _goal_based_goal: str | None = _goal_based.goal if _goal_based else None
    _goal_based_max_turns: int | None = (
        _goal_based.max_turns if _goal_based else None
    )
    # Issue #772 — the goal prompt tail is chosen from this flag: only a run
    # that really is an autopilot run is told to call ``task_complete``.
    data["_goal_autopilot"] = _goal_based is not None

    run_kind = "autopilot" if (body.autopilot or body.background) else "chat"
    async with _session_run(session_id, current_user, kind=run_kind) as lease:
        # Issue #694 — a new message supersedes any command approval that was
        # waiting for this session.  Cancel and audit it before the new run.
        await workspace_approvals.cancel_pending(
            db,
            actor_user_id=current_user.id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            reason="superseded_by_new_message",
        )
        # Issue #608 — every accepted send leaves an admission line with the
        # run id.  Rejections (auth/busy/validation) are logged by the
        # middleware in main.py.
        logger.info(
            "PH-RUN-ADMIT run_id=%s session_id=%s kind=%s user_id=%s",
            lease.run_id, session_id, run_kind, current_user.id,
        )
        # ---- Auto-title: if session still has the default title, use the
        #      first user message as the title.  Set a raw truncated title
        #      immediately, then fire a background task that calls a cheap
        #      LLM to generate a proper concise title. -----------------------
        if data.get("title") == "New Chat" and body.content.strip():
            # Defensive: ensure content is a string — Pydantic enforces str, but
            # this belts-and-suspenders against edge cases like raw list content.
            raw_content = body.content if isinstance(body.content, str) else str(body.content)
            logger.info(
                "Auto-title: content type=%s, length=%d, preview=%r",
                type(body.content).__name__,
                len(raw_content),
                raw_content[:80],
            )

            # 1. Immediate fallback title: first 60 chars of the message
            fallback_title = raw_content.strip()[:60]
            logger.info("Auto-title: fallback title=%r", fallback_title)

            if data.get("is_temporary"):
                data["title"] = fallback_title
                await store_temp_session(session_id, data)
            else:
                await session_service.update_session(db, session_id, title=fallback_title)
                await db.flush()
                data["title"] = fallback_title

            # 2. Background task: generate a smarter LLM title
            tenant_id = data.get("tenant_id", current_user.tenant_id)
            _session_id = session_id
            _is_temp = data.get("is_temporary", False)
            _user_msg = raw_content.strip()
            asyncio.ensure_future(
                _generate_title_async(
                    session_id=_session_id,
                    tenant_id=tenant_id,
                    is_temporary=_is_temp,
                    user_message=_user_msg,
                )
            )

        # ---- Auto-routing: if enabled and no model assigned yet, route
        #      the first user message to the best model in one shot. -------
        if data.get("auto_route_enabled") and not data.get("selected_model_id"):
            from ..services.router_service import route_message
            from ..db.orm.models import Model as ModelORM
            from ..agents import vision as _vision

            tenant_id = data.get("tenant_id", current_user.tenant_id)
            user_id = data.get("user_id", current_user.id)

            # Issue #791 — a turn carrying an image may only be routed to a
            # vision-capable model, so the candidates are filtered up front.
            turn_has_image = await _vision.any_image_attachment(
                db, file_ids=body.file_ids or [], tenant_id=tenant_id,
            )

            # 1. Route the message: classifier LLM picks the best model_id
            selected_id = await route_message(
                db, body.content, tenant_id, user_id,
                requires_vision=turn_has_image,
            )

            # 2. Fallback if router returned nothing
            if selected_id is None:
                user_result = await db.execute(
                    select(UserORM).where(UserORM.id == user_id)
                )
                user_row = user_result.scalar_one_or_none()
                if user_row and user_row.default_model_id:
                    selected_id = user_row.default_model_id
                else:
                    from ..services.model_service import list_models

                    models, _ = await list_models(db, tenant_id=tenant_id, user_id=user_id)
                    enabled = [m for m in models if m.enabled]
                    if enabled:
                        selected_id = enabled[0].id

            if turn_has_image and selected_id:
                # The router picked a model, but an image turn may not go to a
                # text-only one — swap to the first enabled vision model, or
                # leave the session unrouted so the guard answers the 422.
                _picked = await db.execute(
                    select(ModelORM).where(ModelORM.id == selected_id)
                )
                _picked_row = _picked.scalar_one_or_none()
                if _picked_row is None or not bool(
                    getattr(_picked_row, "supports_vision", False)
                ):
                    _candidates = await db.execute(
                        select(ModelORM)
                        .where(
                            ModelORM.tenant_id == tenant_id,
                            ModelORM.enabled == True,  # noqa: E712
                            ModelORM.supports_vision == True,  # noqa: E712
                        )
                        .order_by(ModelORM.name)
                    )
                    _vision_rows = list(_candidates.scalars().all())
                    if _vision_rows:
                        selected_id = _vision_rows[0].id
                    else:
                        logger.info(
                            "Auto-route: session %s carries an image but the "
                            "tenant has no vision-capable model (Issue #791)",
                            session_id,
                        )
                        selected_id = None

            # 3. Lock in the model on the session
            if selected_id:
                # Resolve model name for logging
                model_result = await db.execute(
                    select(ModelORM).where(ModelORM.id == selected_id)
                )
                picked_model = model_result.scalar_one_or_none()
                model_label = f"{picked_model.name} ({picked_model.provider})" if picked_model else selected_id
                logger.info(
                    "🧠 Auto-routed session %s to model %s",
                    session_id, model_label,
                )

                data["selected_model_id"] = selected_id
                if data.get("is_temporary"):
                    await store_temp_session(session_id, data)
                else:
                    await session_service.update_session(
                        db, session_id, selected_model_id=selected_id
                    )

        # Detect streaming request via Accept header
        accept = request.headers.get("accept", "")
        is_streaming = "text/event-stream" in accept.lower()

        # ---- Plan mode is one read-only answer, never an autonomous run ----
        # Issue #762: plan mode must not be combined with autopilot/background
        # — the plan-mode flag stays on ``data`` for every turn of an autopilot
        # run, which would silently make each of them read-only.
        if body.plan and (body.autopilot or body.background):
            raise ValidationError(
                "Plan mode cannot be combined with autopilot or a background task"
            )

        # ---- Background task implies autopilot -----------------------------
        if body.background:
            body.autopilot = True
            if data.get("is_temporary", False):
                raise ValidationError(
                    "Background tasks are not supported for temporary sessions"
                )
            # Check concurrent task limit
            from ..services.autopilot_service import count_active_for_user as _count_active

            active_count = await _count_active(db, current_user.id)
            max_concurrent = settings.MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER
            if max_concurrent > 0 and active_count >= max_concurrent:
                raise ValidationError(
                    f"You already have {active_count} background task(s) running. "
                    f"Maximum concurrent tasks is {max_concurrent}. "
                    "Please wait for one to complete or cancel it before starting another."
                )

        # ---- Inject file content into user message --------------------------
        file_ids = body.file_ids or []
        modified_message, valid_file_ids, image_file_ids = await _inject_file_content(
            db=db,
            file_ids=file_ids,
            user_message=body.content,
            session_data=data,
            current_user=current_user,
        )

        # Issue #791 — autopilot/background turns receive a synthetic goal
        # message, so an attached image would be dropped unheard.  Refuse it
        # here, before any turn is persisted or spawned.
        if body.autopilot and image_file_ids:
            from ..agents import vision as _vision

            _vision.refuse_images_for_autopilot(image_file_ids)

        if is_streaming:
            # Inject per-message temperature override into session_data
            if body.temperature is not None:
                data["_message_temperature"] = body.temperature
            # Issue #762 — request-scoped plan mode (one read-only answer).
            if body.plan:
                data["_plan_mode"] = True

            # ---- Autopilot mode (Issue #446) — streaming path ----------------
            if body.autopilot:
                if data.get("is_temporary", False):
                    raise ValidationError(
                        "Autopilot is not supported for temporary sessions"
                    )
                return await _handle_streaming_autopilot(
                    session_id=session_id,
                    body=body,
                    data=data,
                    db=db,
                    current_user=current_user,
                    modified_message=modified_message,
                    goal_override=_goal_based_goal,
                    max_turns_override=_goal_based_max_turns,
                    lease=lease,
                )

            return await _handle_streaming_message(
                session_id=session_id,
                body=body,
                data=data,
                db=db,
                current_user=current_user,
                modified_message=modified_message,
                valid_file_ids=valid_file_ids,
                lease=lease,
            )

        # ---- Non-streaming path (Phase 6 backward compat) --------------------
        # Inject per-message temperature override into session_data
        if body.temperature is not None:
            data["_message_temperature"] = body.temperature
        # Issue #762 — request-scoped plan mode (one read-only answer).
        if body.plan:
            data["_plan_mode"] = True

        # ---- Autopilot mode (Issue #446) --------------------------------------
        if body.autopilot:
            if data.get("is_temporary", False):
                raise ValidationError(
                    "Autopilot is not supported for temporary sessions"
                )
            from ..agents.autopilot import run_autopilot

            autopilot_goal = _goal_based_goal or modified_message
            response_text, assistant_msg_id = await run_autopilot(
                session_data=data,
                goal=autopilot_goal,
                db=db,
                current_user=current_user,
                max_turns=_goal_based_max_turns,
            )
        else:
            response_text, assistant_msg_id = await run_agent(
                session_data=data,
                user_message=modified_message,
                db=db,
                current_user=current_user,
                file_ids=valid_file_ids,
            )

        model_id = data.get("selected_model_id")

        return SendMessageResponse(
            message_id=assistant_msg_id,
            content=response_text,
            model_id=model_id,
        )


# ---------------------------------------------------------------------------
# Workflow Resume (Chunk C1)
# ---------------------------------------------------------------------------


@router.post(
    "/session/{session_id}/workflow/resume",
    dependencies=[Depends(get_current_user)],
)
async def resume_workflow(
    session_id: str,
    body: WorkflowResumeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Resume a paused workflow run by answering pending approvals.

    Returns a Server-Sent Events stream of the resumed workflow execution.

    **Flow**

    1. Load the session and validate ownership.
    2. Resolve the session config (model, skill, tools, execution type).
    3. Validate that the session is configured for workflow execution.
    4. Look up the registered workflow module by ``maf_target_key``.
    5. Load the workflow definition from the module.
    6. Build the MAF ``responses`` dict from the provided
       ``approvals``.
    7. Call ``resume_workflow_with_responses`` which:

       * Locates, validates, and loads the latest checkpoint.
       * Extracts the cross-step state snapshot.
       * Builds a fresh workflow instance seeded with the recovered state.
       * Emits a ``workflow_resumed`` SSE event with ``pending_request_ids``.
       * Streams resumed workflow execution via ``iter_workflow_sse``,
         forwarding approval responses into the workflow engine.
       * Yields ``workflow_step``, ``token``, ``tool_start``,
         ``tool_result``, ``workflow_approval_required``, and
         ``message_complete`` events.

    8. Stream the events back to the client via ``EventSourceResponse``.
    """
    # ------------------------------------------------------------------
    # Load & validate session ownership
    # ------------------------------------------------------------------
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)
    tenant_id = data.get("tenant_id", current_user.tenant_id)
    message_id = str(uuid.uuid4())

    # ------------------------------------------------------------------
    # Resolve session config (model, skill, tools, execution type)
    # ------------------------------------------------------------------
    from ..agents.runner import _resolve_session_config, SessionConfig

    cfg = await _resolve_session_config(
        db, data, tenant_id, user=current_user,
    )

    # ------------------------------------------------------------------
    # Validate: must be a workflow skill with a MAF target key
    # ------------------------------------------------------------------
    if cfg.skill is None or not cfg.skill.maf_target_key:
        raise ValidationError(
            "Workflow resume requires a session with a MAF workflow skill"
        )
    if cfg.execution_type not in ("workflow", "workflow_based"):
        raise ValidationError(
            f"Session execution type '{cfg.execution_type}' is not a workflow"
        )

    # ------------------------------------------------------------------
    # Look up the registered workflow module and load its definition
    # ------------------------------------------------------------------
    from ..services.workflow_definition_resolver import (
        load_definition,
        ensure_definition_enabled,
    )

    resolved = await load_definition(db, tenant_id, cfg.skill.maf_target_key)
    await ensure_definition_enabled(db, tenant_id, cfg.skill.maf_target_key)
    defn = resolved.definition

    # ------------------------------------------------------------------
    # Create checkpoint storage, load target (resolves + loads checkpoint),
    # and build MAF Content responses from the approval decisions.
    # ------------------------------------------------------------------
    from ..agents.workflows.checkpoint_storage import MariaDBCheckpointStorage
    from ..agents.workflows.engine import build_workflow, iter_workflow_sse
    from ..services.workflow_resume_service import (
        load_resume_target,
        resume_workflow_with_responses,
    )

    checkpoint_storage = MariaDBCheckpointStorage(
        tenant_id=tenant_id,
        session_id=session_id,
        message_id=message_id,
    )

    target, _checkpoint = await load_resume_target(
        db, tenant_id, session_id, defn, checkpoint_storage
    )

    responses = await _build_approval_responses(
        db, tenant_id, target, checkpoint_storage, body.approvals
    )

    # Issue #572 — keep the resumed step agents aware of their session.
    from ..agents.runner import _build_session_context_block

    session_context = _build_session_context_block(data)

    # Use the skill's default model as the resume fallback
    default_model_id = getattr(cfg.skill, "default_model_id", None)

    async def _event_generator():
        async for event_dict in resume_workflow_with_responses(
            db=db,
            tenant_id=tenant_id,
            session_id=session_id,
            message_id=message_id,
            defn=defn,
            checkpoint_storage=checkpoint_storage,
            responses=responses,
            base_temperature=cfg.temperature,
            base_reasoning_effort=cfg.reasoning_effort,
            default_model_id=default_model_id,
            session_context=session_context,
        ):
            yield event_dict

    return EventSourceResponse(_event_generator())


# ---------------------------------------------------------------------------
# Chat run approvals — Issue #694
# ---------------------------------------------------------------------------


class ChatApprovalDecision(BaseModel):
    """One approval decision for a paused remote-workspace command."""

    approved: bool


@router.get("/session/{session_id}/approvals")
async def list_session_approvals(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return the caller's pending command approvals for a session.

    Expired requests are resolved (and audited) on read so a reload never
    shows an approval that can no longer be decided.
    """

    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    await workspace_approvals.expire_stale(db)
    items = await workspace_approvals.get_pending_for_session(
        db, session_id=session_id, user_id=current_user.id
    )
    return {
        "items": [workspace_approvals.display_payload(item) for item in items],
        "total": len(items),
    }


@router.post("/session/{session_id}/approvals/{request_id}")
async def decide_session_approval(
    session_id: str,
    request_id: str,
    body: ChatApprovalDecision,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Approve or deny one pending remote-workspace command.

    Deny settles the paused run and audits immediately.  Approve acquires a
    fresh run lease, mints a single-use token bound to that run and starts the
    resume background task; the client attaches them with ``GET /stream``.
    """

    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)
    if data.get("is_temporary"):
        raise ValidationError("Command approvals are not supported for temporary chats")

    approval = await workspace_approvals.get_by_request_id(db, request_id)
    if approval is None or approval.session_id != session_id:
        raise NotFoundError("Approval request not found")
    if approval.user_id != current_user.id:
        raise NotFoundError("Approval request not found")

    if not body.approved:
        decided = await workspace_approvals.deny(
            db, request_id=request_id, user=current_user
        )
        return {
            "request_id": decided.id,
            "status": decided.status,
        }

    async with _session_run(session_id, current_user, kind="chat") as lease:
        connection = await db.get(WorkspaceConnection, approval.connection_id)
        if connection is None:
            raise NotFoundError("Workspace connection not found")
        if not connection.enabled:
            raise ValidationError("This workspace connection is disabled")

        try:
            arguments = json.loads(approval.arguments_encrypted or "{}")
        except (TypeError, ValueError):
            raise ValidationError("The approval request arguments are unreadable")

        private_key, _public = await workspace_tokens.get_or_create_approval_keypair(
            connection
        )
        minted = workspace_tokens.mint_approval_token(
            connection,
            private_key=private_key,
            run_id=lease.run_id,
            tool="apply_plan" if approval.plan_id else approval.remote_tool,
            args=arguments,
            command_hash=approval.command_hash,
        )
        decided = await workspace_approvals.approve(
            db,
            request_id=request_id,
            user=current_user,
            resume_run_id=lease.run_id,
            token_id=minted.token_id,
            token_expires_at=minted.expires_at,
        )
        grant = workspace_approvals.to_resume_grant(decided, token=minted.token)
        grant["connection"] = {
            **(grant.get("connection") or {}),
            "access": data.get("workspace_effective_access")
            or workspace_service.effective_session_access(
                data.get("workspace_access"),
                connection.max_session_access,
            ),
            "workspace_path": data.get("workspace_path"),
        }

        message_id = str(uuid.uuid4())
        bridge = StreamBridge(session_id=session_id, run_id=lease.run_id)
        _spawn_agent_background(
            session_id=session_id,
            data=data,
            user_message=decided.context_excerpt
            or "(resumed after an approved remote command)",
            current_user=current_user,
            message_id=message_id,
            bridge=bridge,
            lease=lease,
            approval_resume=grant,
        )

        return JSONResponse(
            status_code=202,
            content={
                "request_id": decided.id,
                "status": decided.status,
                "run_id": lease.run_id,
                "message_id": message_id,
            },
        )


# ---------------------------------------------------------------------------
# Auto-title helpers
# ---------------------------------------------------------------------------


async def _generate_title_async(
    session_id: str,
    tenant_id: str,
    is_temporary: bool,
    user_message: str,
) -> None:
    """Background task: call a cheap LLM to generate a concise session title.

    Sets a raw fallback title immediately; this function improves it.
    Runs in a background ``asyncio.ensure_future`` so it doesn't block the
    message send response.
    """
    import logging as _logging

    _logger = _logging.getLogger(__name__)
    try:
        from ..db.base import AsyncSessionLocal as _AsyncSessionLocal
        from ..db.orm.models import Model as _ModelORM
        from ..models.base import get_chat_client as _get_chat_client
        from agent_framework import Message as _MafMessage
        from sqlalchemy import select

        # Find a cheap eligible model for title generation
        async with _AsyncSessionLocal() as _title_db:
            result = await _title_db.execute(
                select(_ModelORM).where(
                    _ModelORM.tenant_id == tenant_id,
                    _ModelORM.enabled == True,  # noqa: E712
                    _ModelORM.auto_route_eligible == True,  # noqa: E712
                ).order_by(_ModelORM.input_price_per_1m.asc())
            )
            eligible = list(result.scalars().all())

            if not eligible:
                _logger.info(
                    "Auto-title LLM: no eligible model for tenant %s — keeping fallback title",
                    tenant_id,
                )
                return

            classifier = eligible[0]
            _logger.info(
                "Auto-title LLM: using model=%s for title generation",
                classifier.model_id,
            )

            prompt = (
                "You are a chat title generator. Generate a very concise title "
                "(5 words or fewer) for a conversation that starts with this message. "
                "Respond with ONLY the title, nothing else."
            )
            client = _get_chat_client(classifier, thinking_enabled=False)
            maf_messages = [
                _MafMessage("system", [prompt]),
                _MafMessage("user", [user_message]),
            ]
            response = await client.get_response(
                messages=maf_messages,
                options={"temperature": 0.3, "max_tokens": 32},
            )
            # Safe cleanup — DeepSeekThinkingClient doesn't have aclose()
            if hasattr(client, "aclose"):
                await client.aclose()
            elif hasattr(client, "close"):
                await client.close()

            llm_title = (response.messages[-1].text or "").strip().strip('"').strip("'")
            if not llm_title or len(llm_title) > 100:
                _logger.info(
                    "Auto-title LLM: generated title invalid (%r) — keeping fallback",
                    llm_title,
                )
                return

            _logger.info("Auto-title LLM: generated title=%r", llm_title)

            # Update the session title
            if is_temporary:
                from ..core.redis import get_temp_session, store_temp_session

                temp_data = await get_temp_session(session_id)
                if temp_data is not None:
                    temp_data["title"] = llm_title
                    await store_temp_session(session_id, temp_data)
            else:
                await session_service.update_session(
                    _title_db, session_id, title=llm_title
                )
                await _title_db.commit()

    except Exception:
        _logger.exception(
            "Auto-title LLM: failed to generate title for session %s",
            session_id,
        )


# ---------------------------------------------------------------------------
# Streaming helpers — Issue #455 (detach agent from SSE)
# ---------------------------------------------------------------------------
# The agent now runs as an independent background task
# (``asyncio.create_task``).  The SSE connection is a read-only viewport —
# breaking it does NOT affect the agent.  Events flow through a
# ``StreamBridge`` that supports multiple concurrent subscribers so the
# frontend can reconnect mid-stream after navigation.
# ---------------------------------------------------------------------------


def _synthetic_message_complete(session_id: str, message_id: str) -> dict:
    """Terminal ``message_complete`` event synthesized when the underlying
    stream surfaced a swallowed error after tokens were already delivered.

    Carries the real correlation ids so clients can reconcile the final
    assistant message instead of receiving an empty payload.
    """
    return {
        "event": "message_complete",
        "data": json.dumps({"session_id": session_id, "message_id": message_id}),
    }


# ---------------------------------------------------------------------------
# Authoritative run lifecycle — Issue #604
# ---------------------------------------------------------------------------


async def _annotate_run_state(
    responses: list[SessionResponse],
    db: AsyncSession,
    user_id: str | None = None,
) -> list[SessionResponse]:
    """Attach the composed runtime view to session responses.

    One batched resolve per response set (never per session), so list and
    sidebar endpoints stay N+1-free.  ``running``/``run_id`` keep their old
    meaning; ``runtime_revision`` lets the client ignore an older response
    that raced a newer one.  Mutates and returns *responses*.
    """
    if not responses:
        return responses
    view = await session_runtime.resolve_runtime(
        db, [response.id for response in responses], user_id=user_id,
    )
    for response in responses:
        runtime = view.get(response.id)
        response.running = bool(runtime and runtime.running)
        response.run_id = runtime.run_id if response.running else None
        response.runtime_revision = runtime.revision if runtime else 0
    return responses


async def _release_lease_safely(lease: RunLease, outcome: str) -> None:
    """Release a lease without letting cancellation skip the cleanup."""
    try:
        await asyncio.shield(release_run(lease, outcome=outcome))
    except (asyncio.CancelledError, Exception):
        logger.warning(
            "Failed to release run %s for session %s (outcome=%s)",
            lease.run_id, lease.session_id, outcome,
            exc_info=True,
        )


async def _stop_heartbeat_safely(run_id: str) -> None:
    """Stop a run heartbeat without letting cancellation skip the cleanup."""
    try:
        await asyncio.shield(stop_run_heartbeat(run_id))
    except (asyncio.CancelledError, Exception):
        logger.warning(
            "Failed to stop the run heartbeat for %s", run_id,
            exc_info=True,
        )


async def _stop_run_for_session_delete(
    session_id: str,
    timeout_seconds: float = 5.0,
) -> None:
    """Cancel the session's live run and wait for its lease to clear.

    The caller already holds the deletion lock, so no new run can start
    while this waits.  Raises :class:`SessionBusyError` when the run does
    not release within *timeout_seconds* — deleting then would let the run
    write into a row that no longer exists.
    """
    lease = await get_run(session_id)
    if lease is None:
        return

    await request_run_cancel(session_id, lease.run_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while loop.time() < deadline:
        await asyncio.sleep(0.1)
        current = await get_run(session_id)
        if current is None or current.run_id != lease.run_id:
            return
    raise SessionBusyError(session_id, lease.run_id, lease.kind)


@asynccontextmanager
async def _session_run(
    session_id: str,
    current_user: UserORM,
    kind: str = "chat",
    wait_seconds: float = 0.0,
) -> AsyncIterator[RunLease]:
    """Hold the per-session run lease for the duration of a request.

    Raises :class:`SessionBusyError` (409, ``code=session_busy`` with the
    active ``run_id``) when another run already owns the session.  The
    lease is released when the block exits unless a background task took
    ownership by setting ``lease.handed_off``.
    """
    lease = await acquire_run(
        session_id=session_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        kind=kind,
    )

    # Autopilot resume/steer can race the previous task's release; wait
    # briefly instead of failing immediately.
    if lease is None and wait_seconds > 0:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_seconds
        while lease is None and loop.time() < deadline:
            await asyncio.sleep(0.1)
            lease = await acquire_run(
                session_id=session_id,
                user_id=current_user.id,
                tenant_id=current_user.tenant_id,
                kind=kind,
            )

    if lease is None:
        active = await get_run(session_id)
        raise SessionBusyError(
            session_id=session_id,
            run_id=active.run_id if active is not None else None,
            kind=active.kind if active is not None else None,
        )

    # Issue #632 — heartbeat from admission, not from the moment the
    # background agent task starts.  A slow pre-stream phase (auto-routing,
    # session promotion, attachment validation) used to let the lease expire
    # before the first heartbeat ever ran, orphaning a run that was alive.
    await start_run_heartbeat(lease)

    try:
        yield lease
    except BaseException:
        if not lease.handed_off:
            await _stop_heartbeat_safely(lease.run_id)
            await _release_lease_safely(lease, OUTCOME_FAILED)
        raise
    else:
        if not lease.handed_off:
            await _stop_heartbeat_safely(lease.run_id)
            await _release_lease_safely(lease, OUTCOME_COMPLETED)


def _run_headers(lease: RunLease) -> dict[str, str]:
    """Response headers exposing the run id to the browser client."""
    return {
        "X-Run-Id": lease.run_id,
        "Access-Control-Expose-Headers": "X-Run-Id",
    }


def _resume_cursor(
    request: Request,
    since_seq: int | None,
    since_run: str | None,
    lease: RunLease,
) -> int | None:
    """Resolve the client's last applied sequence for a resumed stream.

    ``?since_seq=`` wins (the browser reconnect sets it explicitly), then
    the standard ``Last-Event-ID`` header (``<run_id>:<seq>``).  A cursor
    from a different run is ignored — sequence numbers are per run, so
    replaying an earlier run's tail into a new one would corrupt the UI.
    """
    if since_seq is not None and since_seq >= 0:
        if since_run and since_run != lease.run_id:
            # Cursor belongs to a previous run of this session; start over.
            return None
        return since_seq

    raw = request.headers.get("last-event-id")
    if not raw:
        return None
    run_id, _, seq_text = raw.rpartition(":")
    if not seq_text.isdigit():
        return None
    if run_id and run_id != lease.run_id:
        return None
    return int(seq_text)


# ---------------------------------------------------------------------------
# Durable run record helpers (Issue #608)
# ---------------------------------------------------------------------------


def _parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse a registry timestamp; naive values are assumed UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return (
        parsed if parsed.tzinfo is not None
        else parsed.replace(tzinfo=timezone.utc)
    )


def _duration_ms(started_at: str | None) -> int:
    """Wall-clock duration of a run in milliseconds (0 when unparseable)."""
    started = _parse_iso_datetime(started_at)
    if started is None:
        return 0
    return max(0, int((datetime.now(timezone.utc) - started).total_seconds() * 1000))


def _decode_event_payload(event_dict: dict[str, Any]) -> dict[str, Any]:
    """Decode the JSON string carried in an SSE event's ``data`` field."""
    raw = event_dict.get("data")
    if isinstance(raw, dict):
        return raw
    try:
        decoded = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


async def _safe_finalize_run(**kwargs: Any) -> bool:
    """Write the terminal run record without letting a DB failure crash the run."""
    try:
        await run_record.finalize_run(**kwargs)
        return True
    except Exception:
        logger.exception(
            "Failed to write run terminal record run_id=%s session_id=%s",
            kwargs.get("run_id"), kwargs.get("session_id"),
        )
        return False


async def _run_agent_background(
    session_id: str,
    data: dict[str, Any],
    user_message: str,
    current_user: UserORM,
    message_id: str,
    bridge: StreamBridge,
    lease: RunLease,
    file_ids: list[str] | None = None,
    approval_resume: dict | None = None,
) -> None:
    """Run the agent in the background, writing events to *bridge*.

    Runs ``run_agent_stream()`` and pushes each event into the bridge
    instead of yielding it.  This lets the agent survive SSE disconnects.

    Cleanup on completion (``finally``):
      - Releases this run's lease (owner-checked, with a completion marker)
      - Clears only this run's cancellation flag
      - Closes and removes the bridge
    """
    from ..db.base import AsyncSessionLocal
    from sqlalchemy import select as _sa_select

    _file_ids = file_ids or []
    # Issue #608 — the outcome is reported by the producer (the single
    # `run_terminal` frame), never inferred from "the generator ended".
    # `None` means "not known yet"; the finally always resolves it, and
    # never to `completed` unless the producer said an answer was persisted.
    outcome: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    persisted = False
    terminal_message_id: str | None = None
    terminal_seen = False
    record_written = False
    tokens_in = 0
    tokens_out = 0

    async with AsyncSessionLocal() as stream_db:
        # Initialise early so finally blocks don't UnboundLocalError if
        # the refresh query below fails (detached current_user).
        local_user = current_user
        try:
            # Durable start row.  A SIGKILL before the terminal frame leaves
            # evidence that the startup sweep turns into `lost` (#608).
            _user_id = data.get("user_id") or current_user.id
            _tenant_id = data.get("tenant_id") or current_user.tenant_id
            try:
                await run_record.start_run(
                    run_id=lease.run_id,
                    session_id=session_id,
                    user_id=_user_id,
                    tenant_id=_tenant_id,
                    kind=lease.kind,
                    started_at=_parse_iso_datetime(lease.started_at),
                )
            except Exception:
                logger.exception(
                    "Failed to write run start record run_id=%s session_id=%s",
                    lease.run_id, session_id,
                )
            logger.info(
                "PH-RUN-START run_id=%s session_id=%s kind=%s user_id=%s",
                lease.run_id, session_id, lease.kind, _user_id,
            )

            # Refresh current_user in this session's context using the
            # user_id from session_data (a plain dict, no ORM access).
            _uid = _user_id
            _user = await stream_db.execute(
                _sa_select(UserORM).where(UserORM.id == _uid)
            )
            _row = _user.scalar_one_or_none()
            if _row is not None:
                local_user = _row

            async for event_dict in run_agent_stream(
                session_data=data,
                user_message=user_message,
                db=stream_db,
                current_user=local_user,
                message_id=message_id,
                file_ids=_file_ids,
                run_id=lease.run_id,
                approval_resume=approval_resume,
            ):
                event_type = event_dict.get("event")
                # Per-token logging is DEBUG (#608): at INFO it drowned the
                # start/finish/admission signals.  Errors stay at INFO and
                # carry the code/message, not `type(data).__name__`.
                if event_type == "error":
                    _err = _decode_event_payload(event_dict)
                    logger.info(
                        "PH-BG-STREAM run_id=%s session_id=%s event=error "
                        "error_code=%s error_message=%s",
                        lease.run_id, session_id,
                        _err.get("code"), str(_err.get("message") or "")[:500],
                    )
                else:
                    logger.debug(
                        "PH-BG-STREAM run_id=%s session_id=%s event=%s",
                        lease.run_id, session_id, event_type,
                    )

                # Swallow httpx ContextVar cleanup errors at stream end.
                if (
                    event_type == "error"
                    and "inner_response_telemetry_captured_fields"
                    in str(event_dict.get("data", ""))
                ):
                    logger.warning(
                        "Swallowing httpx ContextVar error — tokens already delivered"
                    )
                    await bridge.put(
                        _synthetic_message_complete(session_id, message_id)
                    )
                    return

                if event_type == "run_terminal":
                    payload = _decode_event_payload(event_dict)
                    outcome = str(payload.get("outcome") or OUTCOME_FAILED)
                    error_code = payload.get("error_code")
                    error_message = payload.get("message")
                    persisted = bool(payload.get("persisted"))
                    terminal_message_id = payload.get("message_id")
                    tokens_in = int(payload.get("tokens_in") or 0)
                    tokens_out = int(payload.get("tokens_out") or 0)
                    if outcome == OUTCOME_COMPLETED and not persisted:
                        outcome = OUTCOME_FAILED
                        error_code = error_code or "not_persisted"
                    # Write before announcing: subscribers only see this
                    # frame after the durable row is committed.
                    record_written = await _safe_finalize_run(
                        run_id=lease.run_id,
                        session_id=session_id,
                        outcome=outcome,
                        error_code=error_code,
                        error_message=error_message,
                        message_id=terminal_message_id,
                        persisted=persisted,
                        client_attached=bridge.ever_attached,
                        last_event_seq=bridge.last_seq + 1,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                    )
                    terminal_seen = True

                await bridge.put(event_dict)

                # Check cancellation flag (same as before).
                if await check_stream_cancel(session_id):
                    logger.info(
                        "Stream cancelled for session %s — agent will stop",
                        session_id,
                    )
                    outcome = OUTCOME_CANCELLED
                    break

        except asyncio.CancelledError:
            outcome = OUTCOME_CANCELLED
            logger.info(
                "Background agent task cancelled for session %s",
                session_id,
            )
        except Exception as exc:
            outcome = OUTCOME_FAILED
            error_code = "agent_error"
            error_message = str(exc)[:1000]
            logger.exception(
                "Background agent task failed for session %s",
                session_id,
            )
            await bridge.put({
                "event": "error",
                "data": json.dumps({
                    "code": "agent_error",
                    "message": "Agent execution failed",
                    "session_id": session_id,
                    "message_id": message_id,
                }),
            })
        finally:
            # Clean up only this run's cancel flag (a newer run may have
            # started between release and cleanup in theory).
            await clear_stream_cancel(session_id, run_id=lease.run_id)

            # The runner clears the session flag as soon as it notices a
            # cancel, so consult the run-scoped marker for the outcome.
            if await is_run_cancel_requested(lease.run_id):
                outcome = OUTCOME_CANCELLED
            await clear_run_cancel_marker(lease.run_id)

            # Every path must end with a resolved outcome.  A generator that
            # ended without a `run_terminal` frame is a failure, never a
            # silent completion (#607/#608).
            if outcome is None:
                outcome = OUTCOME_FAILED
                error_code = error_code or "missing_terminal"
                error_message = error_message or (
                    "The run ended without reporting a terminal event."
                )

            if not record_written:
                record_written = await _safe_finalize_run(
                    run_id=lease.run_id,
                    session_id=session_id,
                    outcome=outcome,
                    error_code=error_code,
                    error_message=error_message,
                    message_id=terminal_message_id,
                    persisted=persisted,
                    client_attached=bridge.ever_attached,
                    last_event_seq=bridge.last_seq,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                )

            # Snapshot presence while subscribers are still registered:
            # they unregister asynchronously after close(), so a count taken
            # later would report an unwatched run as watched.
            had_subscriber = bridge.subscriber_count > 0

            # Close the bridge — signals all subscribers to stop.
            await bridge.close()

            # Remove from registry.
            remove_bridge(session_id, run_id=lease.run_id)

            # Issue #632 — stop the heartbeat only now: it must keep the
            # lease alive through the record write and bridge teardown, and
            # it must stop before the owner-checked release.
            await _stop_heartbeat_safely(lease.run_id)

            # Release the run lease and record how it ended.
            await _release_lease_safely(lease, outcome)

            # Ensure DB connection is returned to pool.
            try:
                await asyncio.shield(stream_db.rollback())
            except (asyncio.CancelledError, Exception):
                pass
            try:
                await asyncio.shield(stream_db.close())
            except (asyncio.CancelledError, Exception):
                pass

            # Issue #619 — a run that finished while nobody was subscribed
            # to its stream must still be visible when the user comes back.
            # The durable record is the catch-up path for the bell; the
            # client-side notification covers the tab that is still open.
            await run_notifications.record_run_outcome_safe(
                session_id=session_id,
                user_id=lease.user_id,
                tenant_id=lease.tenant_id,
                outcome=outcome,
                duration_s=_duration_ms(lease.started_at) / 1000.0,
                attached=had_subscriber,
                started_at=_parse_iso_datetime(lease.started_at),
                run_id=lease.run_id,
            )

            logger.info(
                "PH-RUN-FINISH run_id=%s session_id=%s outcome=%s "
                "duration_ms=%s message_id=%s persisted=%s "
                "client_attached=%s last_event_seq=%s tokens_in=%s tokens_out=%s",
                lease.run_id, session_id, outcome,
                _duration_ms(lease.started_at),
                terminal_message_id if persisted else None,
                persisted, bridge.ever_attached, bridge.last_seq,
                tokens_in, tokens_out,
            )
            logger.info(
                "Background agent task finished for session %s (run=%s, outcome=%s)",
                session_id, lease.run_id, outcome,
            )


async def _run_autopilot_background(
    session_id: str,
    data: dict[str, Any],
    user_message: str,
    current_user: UserORM,
    bridge: StreamBridge,
    lease: RunLease,
    max_turns: int | None = None,
    resume_from_turn: int | None = None,
    background: bool = False,
) -> None:
    """Run the autopilot in the background, writing events to *bridge*.

    Same pattern as ``_run_agent_background`` but calls
    ``run_autopilot_stream()`` instead of ``run_agent_stream()``.
    The meta-loop handles multiple turns autonomously.

    When *resume_from_turn* is provided, the existing ``AutopilotRun``
    for this session is reused (no new record created) and the loop
    starts from that turn.

    When *background* is True, the ``AutopilotRun`` is created with
    ``background_task=True`` for persistent tracking and notification
    on completion (Issue #449).

    Cleanup on completion (``finally``):
      - Releases this run's lease (owner-checked, with a completion marker)
      - Clears only this run's cancellation flag
      - Closes and removes the bridge
    """
    from ..db.base import AsyncSessionLocal

    outcome = OUTCOME_COMPLETED

    async with AsyncSessionLocal() as agent_db:
        # Initialise early so finally blocks don't UnboundLocalError.
        local_user = current_user
        try:
            # Refresh current_user in this session's context using the
            # user_id from data (a plain dict, no ORM access).
            from sqlalchemy import select as _sa_select
            _uid = data.get("user_id") or current_user.id
            _user = await agent_db.execute(
                _sa_select(UserORM).where(UserORM.id == _uid)
            )
            _row = _user.scalar_one_or_none()
            if _row is not None:
                local_user = _row

            # Create or fetch AutopilotRun using a separate session.
            autopilot_run_id = None
            start_turn = 1
            try:
                if resume_from_turn is not None:
                    # Reuse the existing run.
                    from ..services.autopilot_service import get_run_by_session as _ap_get
                    async with AsyncSessionLocal() as _ap_fetch_db:
                        existing_run = await _ap_get(_ap_fetch_db, session_id)
                        if existing_run:
                            autopilot_run_id = existing_run.id
                            start_turn = resume_from_turn
                            logger.info(
                                "Resuming autopilot %s for session %s from turn %d",
                                autopilot_run_id, session_id, start_turn,
                            )
                else:
                    from ..services.autopilot_service import create_autopilot_run as _ap_create
                    async with AsyncSessionLocal() as _ap_create_db:
                        autopilot_run = await _ap_create(
                            _ap_create_db, session_id, user_message,
                            max_turns or 20, background_task=background,
                        )
                        autopilot_run_id = autopilot_run.id
            except Exception:
                logger.warning("Failed to create/fetch AutopilotRun — continuing without persistence")

            from ..agents.autopilot import run_autopilot_stream

            await run_autopilot_stream(
                session_data=data,
                goal=user_message,
                db=agent_db,
                current_user=local_user,
                bridge=bridge,
                max_turns=max_turns,
                autopilot_run_id=autopilot_run_id,
                start_turn=start_turn,
            )

            if await check_stream_cancel(session_id):
                outcome = OUTCOME_CANCELLED

        except asyncio.CancelledError:
            outcome = OUTCOME_CANCELLED
            logger.info(
                "Background autopilot task cancelled for session %s",
                session_id,
            )
            try:
                from ..services.autopilot_service import set_state as _ap_set_state
                from ..services.notification_service import create_notification as _notify
                from ..db.orm.sessions import Session as _SessionORM
                from sqlalchemy import select as _sa_select
                async with AsyncSessionLocal() as _cancel_db:
                    await _ap_set_state(_cancel_db, autopilot_run_id, "CANCELLED")
                    # Notify background tasks
                    if autopilot_run_id and background:
                        _run_row = await _cancel_db.execute(
                            _sa_select(_SessionORM).where(
                                _SessionORM.id == session_id
                            )
                        )
                        _sess = _run_row.scalar_one_or_none()
                        if _sess:
                            await _notify(
                                _cancel_db,
                                user_id=_sess.user_id,
                                tenant_id=_sess.tenant_id,
                                type="TASK_CANCELLED",
                                title="Task cancelled",
                                body=f"The background task was cancelled by the user.",
                                reference_id=autopilot_run_id,
                                reference_type="autopilot_run",
                            )
                            await _cancel_db.commit()
            except Exception:
                pass
        except Exception:
            outcome = OUTCOME_FAILED
            logger.exception(
                "Background autopilot task failed for session %s",
                session_id,
            )
            try:
                from ..services.autopilot_service import set_state as _ap_set_state
                from ..services.notification_service import create_notification as _notify
                from ..db.orm.sessions import Session as _SessionORM
                from sqlalchemy import select as _sa_select
                async with AsyncSessionLocal() as _err_db:
                    await _ap_set_state(
                        _err_db, autopilot_run_id, "FAILED",
                        error_message="Autopilot execution failed",
                    )
                    # Notify background tasks
                    if autopilot_run_id and background:
                        _run_row = await _err_db.execute(
                            _sa_select(_SessionORM).where(
                                _SessionORM.id == session_id
                            )
                        )
                        _sess = _run_row.scalar_one_or_none()
                        if _sess:
                            await _notify(
                                _err_db,
                                user_id=_sess.user_id,
                                tenant_id=_sess.tenant_id,
                                type="TASK_FAILED",
                                title="Task failed",
                                body="Autopilot execution failed due to an unexpected error. "
                                     "Check the session for details.",
                                reference_id=autopilot_run_id,
                                reference_type="autopilot_run",
                            )
                            await _err_db.commit()
            except Exception:
                pass
            await bridge.put({
                "event": "error",
                "data": json.dumps({
                    "code": "autopilot_error",
                    "message": "Autopilot execution failed",
                    "session_id": session_id,
                }),
            })
        finally:
            # Clean up only this run's cancel flag.
            await clear_stream_cancel(session_id, run_id=lease.run_id)

            # The runner clears the session flag as soon as it notices a
            # cancel, so consult the run-scoped marker for the outcome.
            if await is_run_cancel_requested(lease.run_id):
                outcome = OUTCOME_CANCELLED
            await clear_run_cancel_marker(lease.run_id)

            # Close the bridge — signals all subscribers to stop.
            await bridge.close()

            # Remove from registry.
            remove_bridge(session_id, run_id=lease.run_id)

            # Issue #632 — the heartbeat stays alive through teardown and
            # stops before the owner-checked release.
            await _stop_heartbeat_safely(lease.run_id)

            # Release the run lease and record how it ended.
            await _release_lease_safely(lease, outcome)

            # Close the agent DB session (no rollback needed —
            # run_agent_stream() manages its own transactions).
            try:
                await asyncio.shield(agent_db.close())
            except (asyncio.CancelledError, Exception):
                pass

            logger.info(
                "Background autopilot task finished for session %s (run=%s, outcome=%s)",
                session_id, lease.run_id, outcome,
            )


def _spawn_agent_background(
    session_id: str,
    data: dict,
    user_message: str,
    current_user: UserORM,
    message_id: str,
    bridge: StreamBridge,
    lease: RunLease,
    file_ids: list[str] | None = None,
    approval_resume: dict | None = None,
) -> asyncio.Task:
    """Create and return a background ``asyncio.Task`` for agent execution.

    Registers the bridge (tagged with *lease*'s run id) and hands the
    lease to the background task, which releases it in its ``finally``
    block (the heartbeat itself was started when the run was admitted and
    stops immediately before that release).  Ownership transfer is atomic
    from the event loop's perspective: no ``await`` happens between
    creating the task and setting ``lease.handed_off``.

    *approval_resume* (Issue #694) is the plain-dict grant for a run that
    continues after the user approved a paused remote command.
    """
    # Register the bridge immediately so reconnect subscribers can find it.
    register_bridge(session_id, bridge)

    task = asyncio.create_task(
        _run_agent_background(
            session_id=session_id,
            data=data,
            user_message=user_message,
            current_user=current_user,
            message_id=message_id,
            bridge=bridge,
            lease=lease,
            file_ids=file_ids,
            approval_resume=approval_resume,
        )
    )
    lease.handed_off = True
    return task


def _spawn_autopilot_background(
    session_id: str,
    data: dict,
    user_message: str,
    current_user: UserORM,
    bridge: StreamBridge,
    lease: RunLease,
    max_turns: int | None = None,
    resume_from_turn: int | None = None,
    background: bool = False,
) -> asyncio.Task:
    """Create and return a background ``asyncio.Task`` for autopilot execution.

    Same pattern as ``_spawn_agent_background`` — registers the bridge,
    hands the run lease to the background task, and spawns via
    ``asyncio.create_task``.

    When *resume_from_turn* is provided, the existing ``AutopilotRun``
    is reused (no new record created).

    When *background* is True, the ``AutopilotRun`` is created with
    ``background_task=True`` for persistent tracking (Issue #449).
    """
    register_bridge(session_id, bridge)

    task = asyncio.create_task(
        _run_autopilot_background(
            session_id=session_id,
            data=data,
            user_message=user_message,
            current_user=current_user,
            bridge=bridge,
            lease=lease,
            max_turns=max_turns,
            resume_from_turn=resume_from_turn,
            background=background,
        )
    )
    lease.handed_off = True
    return task


async def _handle_streaming_message(
    session_id: str,
    body: MessageCreate,
    data: dict[str, Any],
    db: AsyncSession,
    current_user: UserORM,
    lease: RunLease,
    modified_message: str = "",
    valid_file_ids: list[str] | None = None,
) -> EventSourceResponse:
    """Send a message and run the agent in the background, returning SSE.

    The agent runs as an ``asyncio.create_task``.  The SSE response reads
    events from a ``StreamBridge`` — if the SSE client disconnects, the
    agent continues uninterrupted.  The response exposes the run id in
    ``X-Run-Id`` so the client can address it for stop/reconnect.
    """
    message_id = str(uuid.uuid4())
    _valid_file_ids = valid_file_ids or []
    _user_message = modified_message or body.content

    # Create the bridge and spawn the background agent.
    bridge = StreamBridge(session_id=session_id, run_id=lease.run_id)
    _spawn_agent_background(
        session_id=session_id,
        data=data,
        user_message=_user_message,
        current_user=current_user,
        message_id=message_id,
        bridge=bridge,
        lease=lease,
        file_ids=_valid_file_ids,
    )

    # Return SSE response that reads from the bridge.
    return EventSourceResponse(
        bridge.subscribe(),
        media_type="text/event-stream",
        headers=_run_headers(lease),
    )


async def _handle_streaming_autopilot(
    session_id: str,
    body: MessageCreate,
    data: dict[str, Any],
    db: AsyncSession,
    current_user: UserORM,
    lease: RunLease,
    modified_message: str = "",
    goal_override: str | None = None,
    max_turns_override: int | None = None,
) -> EventSourceResponse:
    """Send a message in autopilot mode and run the meta-loop in the
    background, returning SSE.

    Same pattern as ``_handle_streaming_message`` — the autopilot runs as
    a background task and the SSE client reads from a ``StreamBridge``.
    If the SSE client disconnects, the autopilot continues uninterrupted
    (same resilience guarantee as normal streaming chat).

    **Important**: The user's original message is persisted to the DB
    **before** the background task starts so it is immediately visible
    in the sidebar and survives page refresh / navigation away.

    When *goal_override* is provided (from a Goal-Based Skill), the
    autopilot goal is set to the skill's goal text while the user's
    original message is preserved as-is in the conversation history.
    """
    _user_message = modified_message or body.content
    _autopilot_goal = goal_override or _user_message

    # Persist the user's original message immediately so it's in the DB
    # before any autopilot turn starts.  This ensures the session title
    # is set (auto-title in ``send_message``) and the message survives
    # page refresh / navigation.
    from ..agents.runner import _persist_user_message

    await _persist_user_message(
        db=db,
        session_id=session_id,
        is_temporary=data.get("is_temporary", False),
        user_message=_user_message,
    )

    bridge = StreamBridge(
        session_id=session_id,
        autopilot=True,
        run_id=lease.run_id,
    )
    _spawn_autopilot_background(
        session_id=session_id,
        data=data,
        user_message=_autopilot_goal,
        current_user=current_user,
        bridge=bridge,
        lease=lease,
        max_turns=max_turns_override,
        background=body.background,
    )

    return EventSourceResponse(
        bridge.subscribe(),
        media_type="text/event-stream",
        headers=_run_headers(lease),
    )


async def _handle_streaming_regenerate(
    session_id: str,
    data: dict[str, Any],
    db: AsyncSession,
    current_user: UserORM,
    user_text: str,
    lease: RunLease,
    file_ids: list[str] | None = None,
) -> EventSourceResponse:
    """Regenerate an assistant response in the background, returning SSE.

    Same pattern as ``_handle_streaming_message`` — the agent runs as a
    background task and the SSE client reads from a ``StreamBridge``.
    """
    message_id = str(uuid.uuid4())
    _file_ids = file_ids or []

    bridge = StreamBridge(session_id=session_id, run_id=lease.run_id)
    _spawn_agent_background(
        session_id=session_id,
        data=data,
        user_message=user_text,
        current_user=current_user,
        message_id=message_id,
        bridge=bridge,
        lease=lease,
        file_ids=_file_ids,
    )

    return EventSourceResponse(
        bridge.subscribe(),
        media_type="text/event-stream",
        headers=_run_headers(lease),
    )


# ---------------------------------------------------------------------------
# Cancel endpoint
# ---------------------------------------------------------------------------


@router.delete("/session/{session_id}/stream", status_code=204)
async def cancel_stream(
    session_id: str,
    run_id: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Cancel an active streaming agent run for *session_id*.

    Sets a cancellation flag in Redis that the streaming agent runner
    checks on each token yield.  The stream will terminate and partial
    output will be persisted.

    ``run_id`` (Issue #604) addresses the cancellation to a specific run:
    a stale id is a no-op instead of cancelling whatever run is current.
    Without it the flag targets the active run (legacy behaviour used by
    widget/demo/background-task callers).
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    lease = await get_run(session_id)
    if lease is None:
        # Issue #694 — a paused run has no lease.  Preserve the legacy cancel
        # flag (callers/tests rely on it) and cancel the pending approval.
        await request_run_cancel(session_id, run_id)
        await workspace_approvals.cancel_pending(
            db,
            actor_user_id=current_user.id,
            tenant_id=current_user.tenant_id,
            session_id=session_id,
            reason="approval_cancelled",
        )
        return Response(status_code=204)

    await request_run_cancel(session_id, run_id)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Reconnect endpoint — Issue #455 / #604
# ---------------------------------------------------------------------------


async def _inactive_stream_response(
    db: AsyncSession,
    session_id: str,
) -> Response:
    """JSON body returned when a reconnect cannot attach to a live run."""
    _autopilot_state = None
    from ..services.autopilot_service import (
        get_run_by_session as _ap_get_run,
    )
    _run = await _ap_get_run(db, session_id)
    if _run is not None:
        _autopilot_state = _run.state
    return Response(
        content=json.dumps({
            "active": False,
            "session_id": session_id,
            "autopilot_state": _autopilot_state,
        }),
        media_type="application/json",
    )


@router.get("/session/{session_id}/stream")
async def reconnect_stream(
    request: Request,
    session_id: str,
    run_id: str | None = Query(default=None),
    since_seq: int | None = Query(default=None, ge=0),
    since_run: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Reconnect to an already-running agent stream.

    If an agent is still running for *session_id*, opens an SSE stream
    that replays buffered events after the client's cursor
    (``since_seq`` / ``Last-Event-ID``) and continues live.  If the agent
    has already finished — or *run_id* names a stale run — returns an
    inactive JSON body.

    Resuming from a cursor makes reconnect idempotent: the browser never
    re-applies tokens it already rendered, and a cursor that fell out of
    the replay buffer yields ``stream_resync`` instead of a silent gap.

    Note: the event buffer lives in this process.  On a multi-replica
    deployment, reconnect only attaches when this replica owns the run;
    status discovery still works everywhere via the registry.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    lease = await get_run(session_id)
    if lease is None:
        return await _inactive_stream_response(db, session_id)
    if run_id is not None and lease.run_id != run_id:
        logger.info(
            "Reconnect for session %s ignored — stale run_id %s (active %s)",
            session_id, run_id, lease.run_id,
        )
        return await _inactive_stream_response(db, session_id)

    bridge = get_bridge(session_id)
    if bridge is None or (
        bridge.run_id is not None and bridge.run_id != lease.run_id
    ):
        # Race: the run is still marked active but this replica has no
        # bridge (just finished, or owned by another replica).
        return await _inactive_stream_response(db, session_id)

    cursor = _resume_cursor(request, since_seq, since_run, lease)
    logger.debug(
        "Reconnect for session %s (run=%s) resuming after seq=%s",
        session_id, lease.run_id, cursor,
    )

    return EventSourceResponse(
        bridge.subscribe(from_seq=cursor),
        media_type="text/event-stream",
        headers=_run_headers(lease),
    )


# ---------------------------------------------------------------------------
# Stream status endpoint — Issue #455 / #604
# ---------------------------------------------------------------------------


@router.get("/session/{session_id}/stream-status")
async def stream_status(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Lightweight check: is a background agent running for *session_id*?

    Reads the authoritative Redis run registry (Issue #604) — no
    ``stream:active`` TTL flag and no DB query for the active state.
    Used by the frontend on mount to decide whether to reconnect.

    Note: Ownership verification is done via a lightweight session load
    to prevent information disclosure (leaking whether arbitrary sessions
    are active).  If the session does not yet exist (lazy creation), the
    response defaults to inactive so the frontend avoids 404 errors.
    """
    try:
        data = await _load_session(db, session_id)
        await _require_session_owner(data, current_user)
    except NotFoundError:
        # Session doesn't exist yet (lazy creation) — no active stream.
        return {
            "active": False,
            "autopilot": False,
            "paused": False,
            "current_turn": None,
            "max_turns": None,
            "run_state": None,
            "run_id": None,
            "run_kind": None,
            "run_started_at": None,
        }

    lease = await get_run(session_id)
    active = lease is not None
    autopilot = False
    paused = False
    current_turn: int | None = None
    max_turns: int | None = None
    if active:
        bridge = get_bridge(session_id)
        autopilot = lease.kind == "autopilot" or (
            bridge is not None and bridge.is_autopilot
        )
    # Fetch autopilot run details for turn info regardless of active state
    # (on reconnect the frontend needs current_turn/max_turns to restore
    # the autopilot panel accurately).
    from ..services.autopilot_service import (
        get_run_by_session as _ap_get_run,
    )
    run = await _ap_get_run(db, session_id)
    if run is not None:
        if run.state == "PAUSED":
            autopilot = True
            paused = True
        elif run.state in ("COMPLETED", "FAILED", "CANCELLED"):
            autopilot = True
        current_turn = run.current_turn
        max_turns = run.max_turns
    return {
        "active": active,
        "autopilot": autopilot,
        "paused": paused,
        "current_turn": current_turn,
        "max_turns": max_turns,
        "run_state": run.state if run is not None else None,
        "run_id": lease.run_id if lease is not None else None,
        "run_kind": lease.kind if lease is not None else None,
        "run_started_at": lease.started_at if lease is not None else None,
    }


# ---------------------------------------------------------------------------
# Durable run state — Issue #608
# ---------------------------------------------------------------------------


@router.get("/session/{session_id}/run-state")
async def get_session_run_state(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return the composed runtime view for *session_id*.

    This is the client's single answer for "what is this conversation
    doing?" on mount, on focus, and after a `stream_resync`.  It merges the
    durable run row (how it ended) with the Redis lease (whether it is alive
    right now) and stamps a monotonic ``revision``.  A stale `running` row
    whose lease is gone is repaired to ``lost`` on read.  Owner-scoped.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    # A stale `running` row (dead process, crashed replica, Redis eviction)
    # is resolved on read instead of waiting for the next startup sweep.
    state = await run_record.repair_unfinished_run(db, session_id)
    runtime = await session_runtime.resolve_one(
        db, session_id, user_id=current_user.id,
    )

    if state is None:
        payload: dict[str, Any] = {
            "run_id": runtime.run_id,
            "session_id": session_id,
            "state": runtime.state,
            "started_at": runtime.started_at,
            "finished_at": None,
            "error_code": None,
            "error_message": None,
            "message_id": None,
            "persisted": False,
            "client_attached": False,
            "last_event_seq": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "kind": None,
            "revision": runtime.revision,
        }
        return payload

    if runtime.running and state.get("run_id") != runtime.run_id:
        # A newer run started after the durable row was written; the old
        # row's tokens/message would describe the previous turn.
        return {
            "run_id": runtime.run_id,
            "session_id": session_id,
            "state": "running",
            "started_at": runtime.started_at,
            "finished_at": None,
            "error_code": None,
            "error_message": None,
            "message_id": None,
            "persisted": False,
            "client_attached": False,
            "last_event_seq": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "kind": None,
            "revision": runtime.revision,
        }

    state["state"] = runtime.state
    state["run_id"] = runtime.run_id or state.get("run_id")
    state["revision"] = runtime.revision
    if runtime.started_at:
        state["started_at"] = runtime.started_at
    if runtime.finished_at:
        state["finished_at"] = runtime.finished_at
    return state


# ---------------------------------------------------------------------------
# Multiplexed run-status stream — Issue #604
# ---------------------------------------------------------------------------


def _lease_event_payload(lease: RunLease) -> dict[str, Any]:
    return {
        "session_id": lease.session_id,
        "run_id": lease.run_id,
        "kind": lease.kind,
        "started_at": lease.started_at,
        "state": "running",
        "revision": session_runtime.revision_of(lease.started_at),
    }


def _runtime_running_payload(
    runtime: session_runtime.SessionRuntime,
) -> dict[str, Any]:
    """Status payload for a run that is alive by durable heartbeat only.

    Issue #632 — after an event-loop stall or a Redis blip the lease may not
    be back yet while the durable ``chat_runs`` heartbeat proves the run is
    alive.  Reporting it here keeps the client from inferring "finished" just
    because the session is absent from the lease list.
    """
    return {
        "session_id": runtime.session_id,
        "run_id": runtime.run_id,
        "kind": runtime.kind,
        "started_at": runtime.started_at,
        "state": "running",
        "revision": runtime.revision,
    }


async def _iter_session_status_events(
    user_id: str,
    is_disconnected,
    poll_interval: float = 1.0,
) -> AsyncIterator[dict[str, str]]:
    """Yield status snapshots/deltas for one user's running sessions.

    The first event is a ``status_snapshot`` (seed), followed by
    ``run_status`` events for starts and finishes.  Polling the registry
    once per interval keeps the stream replica-safe and gives every tab
    the same view within about *poll_interval* seconds.

    A fresh snapshot is also re-emitted every 15 ticks so a client that
    drifted (missed event, stale list seed) self-heals without a reload.
    """
    previous: dict[str, dict[str, Any]] = {}
    first = True
    tick = 0
    snapshot_every = 15

    while not await is_disconnected():
        leases = await get_active_runs_for_user(user_id)
        current = {lease.session_id: lease for lease in leases}

        if first:
            yield {
                "event": "status_snapshot",
                "data": json.dumps({
                    "runs": [_lease_event_payload(l) for l in current.values()],
                }),
            }
            first = False
        else:
            for session_id, lease in current.items():
                prior = previous.get(session_id)
                if prior is None or prior.get("run_id") != lease.run_id:
                    yield {
                        "event": "run_status",
                        "data": json.dumps(_lease_event_payload(lease)),
                    }
            for session_id, prior in previous.items():
                if session_id in current:
                    continue
                outcome = await get_run_outcome(
                    session_id, str(prior.get("run_id") or ""),
                )
                yield {
                    "event": "run_status",
                    "data": json.dumps({
                        "session_id": session_id,
                        "run_id": prior.get("run_id"),
                        "kind": prior.get("kind"),
                        "started_at": prior.get("started_at"),
                        "state": "finished",
                        "outcome": outcome,
                    }),
                }

        previous = {
            session_id: _lease_event_payload(lease)
            for session_id, lease in current.items()
        }

        tick += 1
        if not first and tick % snapshot_every == 0:
            yield {
                "event": "status_snapshot",
                "data": json.dumps({
                    "runs": list(previous.values()),
                }),
            }

        await asyncio.sleep(poll_interval)


def _parse_known_runs(raw: str | None, limit: int = 50) -> list[tuple[str, str]]:
    """Parse ``?sessions=<id>[:<run_id>],...`` into ``(session_id, run_id)``.

    Malformed entries are ignored; duplicate session ids keep the first
    entry.  The list is capped so a client cannot make the endpoint fan out
    over an unbounded number of Redis lookups.
    """
    if not raw:
        return []
    seen: set[str] = set()
    parsed: list[tuple[str, str]] = []
    for chunk in raw.split(","):
        entry = chunk.strip()
        if not entry:
            continue
        session_id, _, run_id = entry.partition(":")
        session_id = session_id.strip()
        if not session_id or session_id in seen:
            continue
        seen.add(session_id)
        parsed.append((session_id, run_id.strip()))
        if len(parsed) >= limit:
            break
    return parsed


@router.get("/runs")
async def list_active_runs(
    sessions: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Authoritative run snapshot for lightweight polling clients.

    Replaces the long-lived ``GET /chat/streams`` SSE connection for the
    browser: one short request per poll instead of a socket that competes
    for the browser's per-origin connection budget (six under HTTP/1.1).

    *sessions* names the runs the caller already knows about as
    ``session_id:run_id`` pairs.  Any that are no longer active are
    reported in ``finished`` together with the recorded outcome, so the
    client can clear its spinner and invalidate cached messages in the
    same round trip.  Ownership is enforced per session: another user's
    completion marker is never echoed back.
    """
    leases = await get_active_runs_for_user(current_user.id)
    active = {lease.session_id: lease for lease in leases}
    known = _parse_known_runs(sessions)

    # One composed view for every session either side of the wire knows
    # about: the live leases plus the runs the caller is asking about.
    view = await session_runtime.resolve_runtime(
        db,
        list(active) + [session_id for session_id, _ in known],
        user_id=current_user.id,
    )

    runs: list[dict[str, Any]] = []
    for session_id, runtime in view.items():
        if not runtime.running:
            continue
        lease = active.get(session_id)
        runs.append(
            _lease_event_payload(lease)
            if lease is not None
            else _runtime_running_payload(runtime)
        )

    finished: list[dict[str, Any]] = []
    reported: set[str] = set()
    for session_id, known_run_id in known:
        if session_id in active or session_id in reported:
            continue
        runtime = view.get(session_id)
        if runtime is None or runtime.running or runtime.outcome is None:
            continue
        reported.add(session_id)
        finished.append({
            "session_id": session_id,
            "run_id": runtime.run_id or known_run_id or None,
            "state": "finished",
            "outcome": runtime.outcome,
            "started_at": runtime.started_at,
            "revision": runtime.revision,
        })

    return {
        "runs": runs,
        "finished": finished,
    }


@router.get("/streams")
async def stream_session_statuses(
    request: Request,
    token: str = Depends(oauth2_scheme),
):
    """Multiplexed SSE stream of this user's session run status.

    Every authenticated client receives a ``status_snapshot`` first, then
    ``run_status`` events when runs start or finish.  This is how a tab
    that did not start the run (or a reloaded one) shows the sidebar
    spinner (Issue #604).

    Auth is resolved in a short-lived DB session: this response can stay
    open for hours, so it must not pin a pooled connection (unlike normal
    request/response endpoints).
    """
    from ..core.jwt import decode_token
    from ..db.base import AsyncSessionLocal
    from ..services.user_service import get_user_by_id

    try:
        payload = decode_token(token)
    except Exception:
        raise UnauthorizedError("Invalid or expired token")
    user_id: str | None = payload.get("sub")
    if not user_id:
        raise UnauthorizedError("Token missing subject claim")

    async with AsyncSessionLocal() as auth_db:
        user = await get_user_by_id(auth_db, user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError("User not found or inactive")

    async def _event_generator():
        async for event in _iter_session_status_events(
            user_id=user_id,
            is_disconnected=request.is_disconnected,
            poll_interval=settings.RUN_STATUS_POLL_INTERVAL_SECONDS,
        ):
            yield event

    return EventSourceResponse(
        _event_generator(),
        media_type="text/event-stream",
    )


# ---------------------------------------------------------------------------
# Autopilot steer endpoint — Issue #446 Phase 3
# ---------------------------------------------------------------------------


class SteerRequest(BaseModel):
    instruction: str


@router.post("/session/{session_id}/autopilot/pause")
async def autopilot_pause(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Pause a running autopilot.

    Sets the ``AutopilotRun.state`` to ``PAUSED``.  The running
    autopilot loop detects this between turns and stops.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    from ..services.autopilot_service import (
        get_run_by_session as _ap_get_run,
        set_state as _ap_set_state,
    )

    run = await _ap_get_run(db, session_id)
    if run is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="No autopilot run found for this session")

    await _ap_set_state(db, run.id, "PAUSED")
    return {"status": "paused", "run_id": run.id}


@router.post("/session/{session_id}/autopilot/steer")
async def autopilot_steer(
    session_id: str,
    body: SteerRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Provide a steering instruction to a paused autopilot and resume it.

    The instruction is stored in the ``AutopilotRun`` record and
    a new background task is spawned to continue execution from
    the current turn.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    from ..services.autopilot_service import (
        get_run_by_session as _ap_get_run,
        set_state as _ap_set_state,
        set_steering_instruction as _ap_set_steer,
    )

    run = await _ap_get_run(db, session_id)
    if run is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="No autopilot run found for this session")

    async with _session_run(
        session_id, current_user, kind="autopilot", wait_seconds=5.0,
    ) as lease:
        await _ap_set_steer(db, run.id, body.instruction)
        # After storing the instruction, set back to EXECUTING so the
        # controller's next poll sees it should continue.
        await _ap_set_state(db, run.id, "EXECUTING")

        # Spawn a new background task with a new bridge to continue execution.
        resumed_bridge = StreamBridge(
            session_id=session_id,
            autopilot=True,
            run_id=lease.run_id,
        )
        _spawn_autopilot_background(
            session_id=session_id,
            data=data,
            user_message=run.goal,
            current_user=current_user,
            bridge=resumed_bridge,
            lease=lease,
            resume_from_turn=run.current_turn + 1,
        )

    return {"status": "resumed", "run_id": run.id}


# =============================================================================
# Message Branching (Edit / Regenerate / Soft-Delete) — Phase 8
# =============================================================================


@router.put(
    "/session/{session_id}/message/{message_id}",
    response_model=SendMessageResponse,
)
async def edit_user_message(
    session_id: str,
    message_id: str,
    body: MessageCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Edit a user message and re-run the agent.

    Hard-deletes the original user message and its assistant response
    (if any), then runs the agent with the new text.  No branching —
    the conversation stays linear.

    When the request includes ``Accept: text/event-stream`` the response
    is a Server-Sent Events stream (same events as send_message).
    Otherwise a plain JSON response is returned.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    # Reject temporary sessions
    if data.get("is_temporary", False):
        raise ValidationError("Message editing is not supported for temporary sessions")

    # Load the original user message
    msg_result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
        )
    )
    original_msg = msg_result.scalar_one_or_none()
    if original_msg is None:
        raise NotFoundError("Message not found")
    if original_msg.sender != "user":
        raise ValidationError("Only user messages can be edited")

    # Serialize the destructive edit + re-run against other runs on this
    # session.  Acquire before deleting messages so a rejected second
    # client cannot truncate history under a live run.
    async with _session_run(session_id, current_user, kind="edit") as lease:
        # Truncate all messages after this user message, then hard-delete
        # the original user message itself.
        await _truncate_after_message(db, session_id, original_msg)
        await upload_service.delete_uploads_for_message(db, message_id)
        await db.delete(original_msg)
        await db.commit()

        # Detect streaming request via Accept header
        accept = request.headers.get("accept", "")
        is_streaming = "text/event-stream" in accept.lower()

        if is_streaming:
            # Inject per-message temperature override into session_data
            if body.temperature is not None:
                data["_message_temperature"] = body.temperature
            return await _handle_streaming_message(
                session_id=session_id,
                body=body,
                data=data,
                db=db,
                current_user=current_user,
                modified_message=body.content,
                valid_file_ids=body.file_ids or [],
                lease=lease,
            )

        # ---- Non-streaming path -----------------------------------------
        # Inject per-message temperature override into session_data
        if body.temperature is not None:
            data["_message_temperature"] = body.temperature
        response_text, assistant_msg_id = await run_agent(
            session_data=data,
            user_message=body.content,
            db=db,
            current_user=current_user,
        )

        model_id = data.get("selected_model_id")
        return SendMessageResponse(
            message_id=assistant_msg_id,
            content=response_text,
            model_id=model_id,
        )


@router.delete(
    "/session/{session_id}/message/{message_id}",
    status_code=204,
)
async def delete_message(
    session_id: str,
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Hard-delete a message and its feedback."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        raise ValidationError("Message deletion is not supported for temporary sessions")

    # Deleting truncates every later message; doing that while an agent is
    # still reading/writing the history would corrupt the turn.
    lease = await get_run(session_id)
    if lease is not None:
        raise SessionBusyError(session_id, lease.run_id, lease.kind)

    msg_result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
        )
    )
    msg = msg_result.scalar_one_or_none()
    if msg is None:
        raise NotFoundError("Message not found")

    # Truncate all messages after this one
    await _truncate_after_message(db, session_id, msg)

    # Delete feedback rows first (FK constraint)
    await db.execute(
        delete(MessageFeedback).where(
            MessageFeedback.message_id == message_id
        )
    )

    # Cascade: delete attached file uploads (MinIO objects + DB rows)
    await upload_service.delete_uploads_for_message(db, message_id)

    # Hard-delete the message
    await db.delete(msg)

    await db.commit()
    return Response(status_code=204)


@router.patch(
    "/session/{session_id}/message/{message_id}",
    response_model=MessageResponse,
)
async def update_assistant_message(
    session_id: str,
    message_id: str,
    body: AssistantMessageUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Edit an assistant message in-place (no agent re-run).

    Updates the message content and truncates all subsequent messages.
    Unlike PUT (which edits a user message and re-runs the agent),
    this endpoint only modifies the stored text — no regeneration.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        raise ValidationError(
            "Message editing is not supported for temporary sessions"
        )

    # Load the assistant message
    msg_result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
        )
    )
    msg = msg_result.scalar_one_or_none()
    if msg is None:
        raise NotFoundError("Message not found")
    if msg.sender != "assistant":
        raise ValidationError("Only assistant messages can be edited with PATCH")

    # Truncate all subsequent messages
    deleted_count = await _truncate_after_message(db, session_id, msg)

    # Update content in-place
    msg.content = [{"type": "text", "text": body.content}]
    await db.commit()
    await db.refresh(msg)

    logger.info(
        "Assistant message %s edited in session %s — truncated %d subsequent message(s)",
        message_id,
        session_id,
        deleted_count,
    )

    return MessageResponse.model_validate(msg)


@router.post(
    "/session/{session_id}/message/{message_id}/regenerate",
    response_model=SendMessageResponse,
)
async def regenerate_assistant_message(
    session_id: str,
    message_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Regenerate an assistant response (no branching).

    Hard-deletes the old assistant message, then re-runs the agent
    using the original user message's text.  The conversation stays
    linear — the old response is gone and replaced.

    When the request includes ``Accept: text/event-stream`` the response
    is a Server-Sent Events stream (same events as send_message).
    Otherwise a plain JSON response is returned.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        raise ValidationError("Regeneration is not supported for temporary sessions")

    # Load the assistant message to regenerate
    msg_result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
        )
    )
    assistant_msg = msg_result.scalar_one_or_none()
    if assistant_msg is None:
        raise NotFoundError("Message not found")
    if assistant_msg.sender != "assistant":
        raise ValidationError("Only assistant messages can be regenerated")

    # Restrict regeneration to the last assistant message in the session.
    last_msg_result = await db.execute(
        select(Message)
        .where(
            Message.session_id == session_id,
            Message.is_deleted == False,  # noqa: E712
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )
    last_msg = last_msg_result.scalar_one_or_none()
    if last_msg is None or last_msg.id != message_id:
        raise ValidationError(
            "Only the most recent assistant message can be regenerated. "
            "Use edit (PATCH) to modify earlier responses."
        )

    # Find the user message immediately before this assistant message
    all_msgs_result = await db.execute(
        select(Message)
        .where(
            Message.session_id == session_id,
            Message.is_deleted == False,  # noqa: E712
        )
        .order_by(Message.created_at)
    )
    all_msgs = list(all_msgs_result.scalars().all())

    # Find the index of this assistant message and get the preceding user message
    user_text = ""
    user_msg_to_delete = None
    for i, m in enumerate(all_msgs):
        if m.id == message_id and i > 0:
            prev = all_msgs[i - 1]
            if prev.sender == "user":
                user_msg_to_delete = prev
                if prev.content and isinstance(prev.content, list):
                    for item in prev.content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            user_text = item.get("text", "")
                            break
            break

    if not user_text:
        raise ValidationError(
            "Cannot regenerate: could not find the parent user message text"
        )

    # Collect file IDs from the parent user message before deletion
    user_file_ids: list[str] = []
    if user_msg_to_delete is not None:
        from ..db.orm.file_uploads import FileUpload as FileUploadORM

        fu_result = await db.execute(
            select(FileUploadORM).where(
                FileUploadORM.message_id == user_msg_to_delete.id
            )
        )
        user_file_ids = [fu.id for fu in fu_result.scalars().all()]

    # Serialize the destructive regenerate + re-run against other runs.
    async with _session_run(session_id, current_user, kind="regenerate") as lease:
        # Hard-delete the old assistant message and its uploads.
        # For the user message, preserve the file uploads by unsetting
        # their message_id so they can be re-linked to the new message.
        await upload_service.delete_uploads_for_message(db, message_id)
        await db.delete(assistant_msg)
        if user_msg_to_delete is not None:
            if user_file_ids:
                await db.execute(
                    update(FileUploadORM)
                    .where(FileUploadORM.id.in_(user_file_ids))
                    .values(message_id=None)
                )
            await db.delete(user_msg_to_delete)
        await db.commit()

        # Detect streaming request via Accept header
        accept = request.headers.get("accept", "")
        is_streaming = "text/event-stream" in accept.lower()

        if is_streaming:
            # Reuse the standard streaming path: the user message already exists,
            # we just need a new assistant response.  Streaming regenerate works
            # the same as a normal send — run the agent and stream the response.
            return await _handle_streaming_regenerate(
                session_id=session_id,
                data=data,
                db=db,
                current_user=current_user,
                user_text=user_text,
                file_ids=user_file_ids,
                lease=lease,
            )

        # ---- Non-streaming path -----------------------------------------
        response_text, assistant_msg_id = await run_agent(
            session_data=data,
            user_message=user_text,
            db=db,
            current_user=current_user,
            file_ids=user_file_ids,
        )

        model_id = data.get("selected_model_id")
        return SendMessageResponse(
            message_id=assistant_msg_id,
            content=response_text,
            model_id=model_id,
        )


# =============================================================================
# Message Feedback — Phase 8
# =============================================================================


@router.post(
    "/session/{session_id}/message/{message_id}/feedback",
    response_model=FeedbackResponse,
    status_code=201,
)
async def submit_feedback(
    session_id: str,
    message_id: str,
    body: FeedbackCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Submit feedback (up/down) for an assistant message."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    # Validate rating
    if body.rating not in ("up", "down"):
        raise ValidationError("Rating must be 'up' or 'down'")

    # Load message
    msg_result = await db.execute(
        select(Message).where(
            Message.id == message_id,
            Message.session_id == session_id,
        )
    )
    msg = msg_result.scalar_one_or_none()
    if msg is None:
        raise NotFoundError("Message not found")
    if msg.sender != "assistant":
        raise ValidationError("Feedback can only be submitted for assistant messages")

    feedback = MessageFeedback(
        message_id=message_id,
        user_id=current_user.id,
        rating=body.rating,
        comment=body.comment,
    )
    db.add(feedback)
    await db.commit()
    await db.refresh(feedback)

    return FeedbackResponse.model_validate(feedback)


# =============================================================================
# Follow-up Questions — Issue #126
# =============================================================================


class FollowUpQuestionsResponse(BaseModel):
    questions: list[str]


@router.get(
    "/session/{session_id}/follow-up-questions",
    response_model=FollowUpQuestionsResponse,
)
async def get_follow_up_questions(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Retrieve follow-up questions for a session from Redis.

    Questions are generated asynchronously by a background task after
    the SSE stream closes.  This endpoint is polled once by the frontend
    when the stream finishes.  Returns an empty list if questions haven't
    been generated yet or if the model doesn't support them.
    """
    from ..core.redis import get_follow_up_questions as _redis_get_follow_up

    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    questions = await _redis_get_follow_up(current_user.tenant_id, session_id)
    return FollowUpQuestionsResponse(questions=questions or [])


# =============================================================================
# Session Context Window — Issue #309
# =============================================================================


class SessionContextResponse(BaseModel):
    """Context window usage for a session.

    ``source`` names where ``tokens_used`` came from: the latest provider
    ``last_input_tokens`` (``provider``), a text estimate after compaction or
    when no provider measurement exists (``estimated``), or no usable data
    (``none``).  The cumulative ``tokens_in`` fallback was removed in 3.18.0
    because a long multi-round turn could pin the ring at 100%.
    """
    tokens_used: int = 0
    context_length: int | None = None
    percentage: float | None = None
    """Computed percentage (0.0–100.0), or None if it cannot be derived."""
    # Breakdown from the most recent assistant message's metrics part
    system_prompt_tokens: int | None = None
    tool_definition_tokens: int | None = None
    messages_tokens: int | None = None
    source: str = "none"


@router.get(
    "/session/{session_id}/context",
    response_model=SessionContextResponse,
)
async def get_session_context(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Get context window usage for a session.

    Uses the size of the turn's final prompt (the metrics part's
    ``last_input_tokens``, Issue #627) when it is available and the session
    has not been compacted.  After compaction — or for messages recorded
    before that field existed — returns a text estimate instead of the
    cumulative ``tokens_in``, and reports which source was used.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temporary = data.get("is_temporary", False)

    # Resolve model context_length
    context_length: int | None = None
    model_id = data.get("selected_model_id")
    if model_id:
        try:
            from ..db.orm.models import Model as ModelORM
            model_result = await db.execute(
                select(ModelORM).where(ModelORM.id == model_id)
            )
            model_row = model_result.scalar_one_or_none()
            if model_row is not None:
                context_length = model_row.context_length
        except Exception:
            logger.warning(
                "Failed to resolve context_length for model %s", model_id,
            )

    # Get messages to find the most recent token count
    from ..agents.runner import (
        _get_messages_for_session,
        _estimate_tokens,
        _extract_message_text,
    )

    all_messages = await _get_messages_for_session(db, session_id, is_temporary)

    # Check if any messages have been summarized
    has_summarized = any(
        _msg_get(m, "summarized", False) for m in all_messages
    )

    # Breakdown part of the most recent assistant message (Issues #309/#627).
    # Looked up regardless of summarization so the popover keeps its rows
    # after a compaction.
    metrics_part: dict | None = None
    for msg in reversed(all_messages):
        if _msg_get(msg, "sender", "") != "assistant":
            continue
        content = _msg_get(msg, "content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "metrics":
                    metrics_part = part
                    break
        break

    last_input_tokens = (
        metrics_part.get("last_input_tokens") if metrics_part else None
    )
    source = "none"
    tokens_used = 0

    if (
        not has_summarized
        and isinstance(last_input_tokens, int)
        and last_input_tokens > 0
    ):
        # Provider-reported size of the turn's final prompt.
        tokens_used = last_input_tokens
        source = "provider"
    else:
        # After compaction (or when no provider sample exists) the stored
        # transcript is the only thing we can price.  Include the summary and
        # every non-summarized message; when nothing is summarized this is
        # simply every message.
        for msg in all_messages:
            sender = _msg_get(msg, "sender", "")
            is_summarized = _msg_get(msg, "summarized", False)
            if sender == "system" or not is_summarized:
                text = _extract_message_text(_msg_get(msg, "content"))
                tokens_used += _estimate_tokens(text)
        if tokens_used > 0:
            source = "estimated"

    percentage: float | None = None
    if (
        source != "none"
        and context_length is not None
        and context_length > 0
    ):
        percentage = round(
            min(100.0, tokens_used / context_length * 100), 1
        )

    # Breakdown from the most recent assistant message's metrics part.  The
    # stored system/tools figures are heuristic; the message share is the
    # residual so the rows add up to the displayed total.
    system_prompt_tokens: int | None = None
    tool_definition_tokens: int | None = None
    messages_tokens: int | None = None
    if metrics_part is not None:
        system_prompt_tokens = metrics_part.get("system_prompt_tokens")
        tool_definition_tokens = metrics_part.get("tool_definition_tokens")
        messages_tokens = metrics_part.get("messages_tokens")
        if (
            source == "provider"
            and (
                system_prompt_tokens is not None
                or tool_definition_tokens is not None
            )
        ):
            messages_tokens = max(
                0,
                tokens_used
                - (system_prompt_tokens or 0)
                - (tool_definition_tokens or 0),
            )

    return SessionContextResponse(
        tokens_used=tokens_used,
        context_length=context_length,
        percentage=percentage,
        system_prompt_tokens=system_prompt_tokens,
        tool_definition_tokens=tool_definition_tokens,
        messages_tokens=messages_tokens,
        source=source,
    )


# =============================================================================
# Session Usage — Issue #531
# =============================================================================


def _aggregate_session_usage(
    all_messages: list,
    live: dict | None,
) -> dict[str, Any]:
    """Fold persisted assistant metrics and the in-flight overlay.

    ``turns`` is the number of persisted assistant messages; ``steps`` is the
    sum of model rounds (falling back to tool batches for legacy rows).  Timing
    is summed only when its source is known, so a non-streaming
    (``timing_model="none"``) turn contributes tokens but no fake latency.

    The live overlay is ignored when its ``message_id`` is already persisted
    (the race between the assistant-row commit and the key deletion) or when it
    is older than 15 minutes (a crashed runner's TTL has not expired yet).
    """
    assistant_count = 0
    tool_steps = 0
    round_steps = 0
    rounds_seen = False
    tool_calls = 0
    budget_exceeded_turns = 0
    tokens_in = 0
    tokens_out = 0
    cached_input_tokens = 0
    cache_write_tokens = 0
    legacy_llm_ms = 0
    model_llm_ms = 0
    tool_time_ms = 0
    model_ttft_ms = 0
    model_ttft_steps = 0
    decode_ms = 0
    decode_tokens = 0
    has_timing_data = False
    cache_data_seen = False
    timing_sources: set[str] = set()

    for msg in all_messages:
        sender = _msg_get(msg, "sender", "")
        if sender == "assistant":
            assistant_count += 1

        orm_ti = _msg_get(msg, "tokens_in", None)
        if orm_ti is not None:
            tokens_in += int(orm_ti or 0)
        orm_to = _msg_get(msg, "tokens_out", None)
        if orm_to is not None:
            tokens_out += int(orm_to or 0)

        content = _msg_get(msg, "content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "metrics":
                continue

            step_count = part.get("steps")
            if step_count is not None:
                tool_steps += int(step_count or 0)
            if "rounds" in part and part.get("rounds") is not None:
                rounds_seen = True
                round_steps += int(part.get("rounds") or 0)

            tc = part.get("tool_calls")
            if tc is not None:
                tool_calls += int(tc or 0)
            if part.get("budget_exceeded"):
                budget_exceeded_turns += 1

            cache_read = part.get("cache_hit_tokens")
            if cache_read is not None:
                cached_input_tokens += int(cache_read or 0)
                cache_data_seen = True
            cache_write = part.get("cache_write_tokens")
            if cache_write is not None:
                cache_write_tokens += int(cache_write or 0)

            source = part.get("timing_model") or "turn"
            model_llm = part.get("model_llm_ms")
            if model_llm is not None:
                model_llm_ms += int(model_llm or 0)
                has_timing_data = True
                timing_sources.add("round")
                ttft_total = part.get("model_ttft_ms")
                ttft_steps = part.get("model_ttft_steps")
                if ttft_total is not None and ttft_steps:
                    model_ttft_ms += int(ttft_total or 0)
                    model_ttft_steps += int(ttft_steps or 0)
                part_decode_ms = part.get("decode_ms")
                if part_decode_ms is not None:
                    decode_ms += int(part_decode_ms or 0)
                part_decode_tokens = part.get("decode_tokens")
                if part_decode_tokens is not None:
                    decode_tokens += int(part_decode_tokens or 0)
            elif source != "none":
                legacy_llm = part.get("llm_ms")
                if legacy_llm is not None:
                    legacy_llm_ms += int(legacy_llm or 0)
                    has_timing_data = True
                    timing_sources.add(source)

            tool_ms = part.get("tool_ms")
            if tool_ms is not None:
                tool_time_ms += int(tool_ms or 0)
                if source != "none":
                    has_timing_data = True
                    timing_sources.add(source)

    # Merge the in-flight turn unless the persisted row already exists.
    if isinstance(live, dict):
        live_message_id = live.get("message_id")
        persisted_ids = {_msg_get(m, "id") for m in all_messages}
        try:
            fresh = float(live.get("updated_at") or 0) >= time.time() - 900
        except (TypeError, ValueError):
            fresh = False
        if live_message_id and live_message_id not in persisted_ids and fresh:
            assistant_count += int(live.get("turns") or 1)
            round_steps += int(live.get("steps") or 0)
            rounds_seen = True
            tool_steps += int(live.get("tool_steps") or 0)
            tool_calls += int(live.get("tool_calls") or 0)
            tokens_in += int(live.get("tokens_in") or 0)
            tokens_out += int(live.get("tokens_out") or 0)
            cached_input_tokens += int(live.get("cached_input_tokens") or 0)
            cache_write_tokens += int(live.get("cache_write_tokens") or 0)
            cache_data_seen = True
            model_llm_ms += int(live.get("llm_ms") or 0)
            tool_time_ms += int(live.get("tool_ms") or 0)
            model_ttft_ms += int(live.get("ttft_ms") or 0)
            model_ttft_steps += int(live.get("ttft_steps") or 0)
            decode_ms += int(live.get("decode_ms") or 0)
            decode_tokens += int(live.get("decode_tokens") or 0)
            has_timing_data = True
            timing_sources.add("round")

    # A user message whose run never produced an assistant row is not a turn:
    # DSH counts turns with a closed step, and the assistant row is PH's
    # durable evidence that a turn actually ran.
    turns = assistant_count
    steps = round_steps if rounds_seen else tool_steps
    tokens_total = tokens_in + tokens_out
    uncached_input_tokens = max(
        0, tokens_in - cached_input_tokens - cache_write_tokens
    )

    cache_hit_percent: float | None = None
    if cache_data_seen and tokens_in > 0:
        cache_hit_percent = round(
            cached_input_tokens / tokens_in * 100, 1
        )

    llm_time_ms = model_llm_ms + legacy_llm_ms
    avg_ttft_ms: int | None = None
    if model_ttft_steps > 0:
        avg_ttft_ms = round(model_ttft_ms / model_ttft_steps)

    tps: float | None = None
    if decode_ms > 0:
        tps = round(decode_tokens / (decode_ms / 1000), 1)

    if not timing_sources:
        timing_model = "none"
    elif len(timing_sources) == 1:
        timing_model = next(iter(timing_sources))
    else:
        timing_model = "mixed"

    return {
        "turns": turns,
        "steps": steps,
        "tool_steps": tool_steps,
        "tool_calls": tool_calls,
        "budget_exceeded_turns": budget_exceeded_turns,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_total": tokens_total,
        "cached_input_tokens": cached_input_tokens,
        "uncached_input_tokens": uncached_input_tokens,
        "cache_write_tokens": cache_write_tokens,
        "cache_hit_percent": cache_hit_percent,
        "llm_time_ms": llm_time_ms,
        "tool_time_ms": tool_time_ms,
        "avg_ttft_ms": avg_ttft_ms,
        "tps": tps,
        "has_timing_data": has_timing_data,
        "timing_model": timing_model,
    }


class SessionUsageResponse(BaseModel):
    """Aggregate usage metrics for a session.

    ``turns`` counts persisted assistant messages (one per turn).
    ``steps`` is the DSH-compatible model-round count, with ``tool_steps``
    retaining the old tool-batch count for diagnostics.  ``llm_time_ms`` sums
    measured model-round wall time for streaming turns (legacy turns keep
    their turn-wall-minus-tool value), ``avg_ttft_ms`` is the per-round
    first-token mean, and ``tps`` is decode-only.  ``timing_model`` names the
    source so the UI can avoid comparing legacy and round-based figures.
    """
    turns: int = 0
    steps: int = 0
    tool_steps: int = 0
    tool_calls: int = 0
    budget_exceeded_turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_total: int = 0
    cached_input_tokens: int = 0
    uncached_input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_hit_percent: float | None = None
    llm_time_ms: int = 0
    tool_time_ms: int = 0
    avg_ttft_ms: int | None = None
    tps: float | None = None
    has_timing_data: bool = False
    timing_model: str = "none"


@router.get(
    "/session/{session_id}/usage",
    response_model=SessionUsageResponse,
)
async def get_session_usage(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Aggregate usage metrics for a session.

    Returns turn count, token totals, timing metrics, and cache statistics
    across persisted assistant turns, **including soft-deleted messages** so a
    transcript edit cannot erase lifetime usage.  The in-flight turn is merged
    from the live Redis overlay until its assistant row lands.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temporary = data.get("is_temporary", False)

    from ..agents.runner import _get_messages_for_session

    all_messages = await _get_messages_for_session(
        db, session_id, is_temporary, include_deleted=True
    )
    live: dict | None = None
    if not getattr(settings, "TESTING", False):
        try:
            live = await asyncio.wait_for(
                get_live_usage(session_id), timeout=1.0
            )
        except Exception:
            logger.debug(
                "Live usage read failed for session %s",
                session_id,
                exc_info=True,
            )
            live = None
    return SessionUsageResponse(**_aggregate_session_usage(all_messages, live))


# =============================================================================
# Message Summarization — Issue #29
# =============================================================================


class SummarizeRequest(BaseModel):
    """Optional: number of recent message pairs to keep intact."""
    keep_recent_pairs: int = 3


class SummarizeResponse(BaseModel):
    summary: str
    summarized_message_count: int
    tokens_saved: int


@router.post(
    "/session/{session_id}/summarize",
    response_model=SummarizeResponse,
)
async def summarize_session(
    session_id: str,
    body: SummarizeRequest = SummarizeRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Manually summarize the conversation in a session.

    Compresses older messages into a concise summary, keeping the most
    recent *keep_recent_pairs* user/assistant message pairs intact.
    The summary is stored as a system message in the session.

    This is also triggered automatically when the conversation
    approaches the model's context length limit.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temporary = data.get("is_temporary", False)

    # Resolve the model for the summarization call
    from ..agents.runner import (
        _commit_summary,
        _estimate_tokens,
        _extract_message_text,
        _generate_summary,
        _get_messages_for_session,
        _resolve_session_config,
    )

    cfg = await _resolve_session_config(
        db, data, current_user.tenant_id, current_user
    )

    # Get all messages
    all_messages = await _get_messages_for_session(db, session_id, is_temporary)

    if len(all_messages) < 4:
        raise ValidationError(
            "Need at least a few messages to summarize. "
            "Keep chatting and try again later."
        )

    # Find non-summarized messages
    non_summarized = [
        m for m in all_messages
        if not _msg_get(m, "summarized", False)
    ]

    # Count user+assistant pairs from the end
    keep_pairs = max(1, body.keep_recent_pairs)
    pair_count = 0
    cutoff_idx = len(non_summarized)
    for i in range(len(non_summarized) - 1, -1, -1):
        msg = non_summarized[i]
        sender = _msg_get(msg, "sender", "")
        if sender == "user":
            pair_count += 1
            if pair_count >= keep_pairs:
                cutoff_idx = i
                break

    messages_to_summarize = non_summarized[:cutoff_idx]

    if not messages_to_summarize:
        raise ValidationError(
            "Nothing to summarize — all messages are already within the "
            f"most recent {keep_pairs} exchange(s)."
        )

    # Generate summary in bounded batches (Issue #681).  The previous one-shot
    # request could exceed the model window and fail silently.
    progress: dict = {}
    summary_text = await _generate_summary(
        model=cfg.model,
        model_client=cfg.model_client,
        messages_to_summarize=messages_to_summarize,
        progress_out=progress,
        session_id=session_id,
    )

    if not summary_text:
        if progress.get("context_length_failure"):
            raise ValidationError(
                "The conversation is too large to summarize even in bounded "
                "batches for this model. Use a model with a larger context "
                "window, or start a new chat."
            )
        raise ValidationError(
            "Failed to generate summary. The model may be unavailable."
        )

    processed_ids = progress.get("processed_message_ids")
    if processed_ids is None:
        to_mark = list(messages_to_summarize)
    else:
        processed_set = set(processed_ids)
        to_mark = [
            msg
            for msg in messages_to_summarize
            if str(_msg_get(msg, "id", "")) in processed_set
        ]

    # Marks and summary row commit together: a failure changes nothing.
    committed = await _commit_summary(
        db,
        session_id=session_id,
        is_temporary=is_temporary,
        messages_to_mark=to_mark,
        summary_text=summary_text,
    )
    if not committed:
        raise ValidationError(
            "The summary could not be stored; the conversation was not "
            "changed. Please try again."
        )

    # Calculate tokens saved
    old_tokens = sum(
        _estimate_tokens(_extract_message_text(
            _msg_get(m, "content")
        ))
        for m in to_mark
    )
    new_tokens = _estimate_tokens(summary_text)
    tokens_saved = max(0, old_tokens - new_tokens)

    logger.info(
        "Manual summarization for session %s: %d messages compressed, "
        "~%d tokens saved (%d batch(es) planned)",
        session_id, len(to_mark), tokens_saved, progress.get("batches_planned"),
    )

    return SummarizeResponse(
        summary=summary_text,
        summarized_message_count=len(to_mark),
        tokens_saved=tokens_saved,
    )


# =============================================================================
# Session Search — Phase 8
# =============================================================================


# =============================================================================
# Session Search — Issue #541: literal, case-insensitive substring matching
# =============================================================================


def _like_pattern(term: str) -> str:
    """Case-insensitive substring pattern with LIKE wildcards escaped."""
    escaped = (
        term.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"


@router.get(
    "/sessions/search",
    response_model=list[SearchResultResponse],
)
async def search_sessions(
    q: str,
    scope: str = Query("all"),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Search across session titles, message content, and tags.

    The query ``q`` is matched as a **literal, case-insensitive substring**
    of each selected field (``%`` / ``_`` / ``\\`` are matched literally,
    not as wildcards).  Results are scoped to the authenticated user's
    tenant and user ID; temporary sessions are excluded.

    ``scope`` controls which fields are searched:
      - ``all`` (default): title, content, and tag
      - ``title``: title only
      - ``content``: message content only
      - ``tag``: tag names only

    Each returned session includes a ``matched_fields`` list indicating
    which scopes matched (especially useful with ``scope=all``).
    """
    if not q or not q.strip():
        raise ValidationError("Search query 'q' is required")

    allowed_scopes = {"all", "title", "content", "tag"}
    if scope not in allowed_scopes:
        raise ValidationError(
            f"Invalid scope '{scope}'. Must be one of: all, title, content, tag"
        )

    search_term = _like_pattern(q.strip())

    # Search sessions by message content (LIKE) — title uses LIKE below.
    from sqlalchemy import type_coerce, String as SAString

    # LIKE on sessions.title (literal, case-insensitive substring)
    title_stmt = (
        select(Session)
        .where(
            Session.user_id == current_user.id,
            Session.tenant_id == current_user.tenant_id,
            Session.is_temporary == False,  # noqa: E712
            Session.title.ilike(search_term, escape="\\"),
        )
    )

    # Search sessions via message content (LIKE on JSON column)
    msg_stmt = (
        select(Session)
        .join(Message, Message.session_id == Session.id)
        .where(
            Session.user_id == current_user.id,
            Session.tenant_id == current_user.tenant_id,
            Session.is_temporary == False,  # noqa: E712
            Message.is_deleted == False,  # noqa: E712
            type_coerce(Message.content, SAString).ilike(search_term, escape="\\"),
        )
    )

    # Search sessions via tag names
    from ..db.orm.tags import Tag as TagORM, SessionTag as SessionTagORM
    tag_stmt = (
        select(Session)
        .join(SessionTagORM, SessionTagORM.session_id == Session.id)
        .join(TagORM, TagORM.id == SessionTagORM.tag_id)
        .where(
            Session.user_id == current_user.id,
            Session.tenant_id == current_user.tenant_id,
            Session.is_temporary == False,  # noqa: E712
            TagORM.name.ilike(search_term, escape="\\"),
        )
    )

    # (field_label, statement) pairs in priority order (title first).
    # Only the queries relevant to the selected scope are executed.
    queries: list[tuple[str, Any]] = []
    if scope in ("all", "title"):
        queries.append(("title", title_stmt))
    if scope in ("all", "content"):
        queries.append(("content", msg_stmt))
    if scope in ("all", "tag"):
        queries.append(("tag", tag_stmt))

    # Execute the selected queries, deduplicating by session ID while
    # tracking which fields each session matched.
    matched: dict[str, set[str]] = {}
    seen: set[str] = set()
    sessions: list[Session] = []
    for field_label, stmt in queries:
        result = await db.execute(stmt)
        for s in result.scalars().all():
            matched.setdefault(s.id, set()).add(field_label)
            if s.id not in seen:
                seen.add(s.id)
                sessions.append(s)

    # Order results so title matches come first (already first by query
    # order; make it explicit).
    sessions.sort(
        key=lambda s: 0 if "title" in matched.get(s.id, set()) else 1
    )

    out: list[SearchResultResponse] = []
    for s in sessions:
        base = SessionResponse.model_validate(s).model_dump()
        out.append(
            SearchResultResponse(
                **base,
                matched_fields=sorted(matched.get(s.id, set())),
            )
        )

    await _annotate_run_state(out, db, current_user.id)
    return out


# =============================================================================
# File Uploads — Phase 8
# =============================================================================


@router.post(
    "/session/{session_id}/upload",
    response_model=FileUploadResponse,
    status_code=201,
)
async def upload_file(
    session_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Upload a file to a session (stored in MinIO).

    Supports lazy (pending) sessions: if the session doesn't exist yet
    (e.g. "New Chat" before the first message), a minimal temporary Redis
    session is created on-the-fly.  The session will be promoted to
    permanent when the first message is sent (see ``send_message``).
    """
    try:
        data = await _load_session(db, session_id)
        await _require_session_owner(data, current_user)
    except NotFoundError:
        logger.info(
            "Lazy-creating temp session %s on file upload", session_id,
        )
        now = iso_utc(datetime.now(timezone.utc))
        data = {
            "id": session_id,
            "tenant_id": current_user.tenant_id,
            "user_id": current_user.id,
            "title": "New Chat",
            "is_temporary": True,
            "is_pinned": False,
            "selected_template_id": None,
            "selected_skill_id": None,
            "selected_model_id": None,
            "auto_route_enabled": False,
            "auto_select_tools": True,
            "thinking_enabled": None,
            "reasoning_effort": None,
            "temperature": None,
            "active_tool_ids": [],
            "workspace_connection_id": None,
            "workspace_name": None,
            "created_at": now,
            "updated_at": now,
        }
        await store_temp_session(session_id, data)

    # ---- Temp → permanent promotion (Issue #368) -----------------------
    # If the session is temporary (either newly lazy-created or loaded
    # from Redis as “New Chat”), promote it to permanent before
    # proceeding with the upload.
    if data.get("is_temporary"):
        logger.info(
            "Promoting temp session %s to permanent on file upload",
            session_id,
        )
        # Snapshot existing temp messages BEFORE promotion — must
        # migrate them to MariaDB or they are lost with the Redis keys
        # (Issue #439).
        temp_messages = await get_temp_messages(session_id)

        session_create = SessionCreate(
            title=data.get("title", "New Chat"),
            is_temporary=False,
            is_pinned=data.get("is_pinned", False),
            selected_template_id=data.get("selected_template_id"),
            selected_skill_id=data.get("selected_skill_id"),
            selected_model_id=data.get("selected_model_id"),
            active_tool_ids=data.get("active_tool_ids"),
            thinking_enabled=data.get("thinking_enabled"),
            reasoning_effort=data.get("reasoning_effort"),
            temperature=data.get("temperature"),
            auto_route_enabled=data.get("auto_route_enabled", False),
            auto_select_tools=data.get("auto_select_tools", True),
        )
        data = await _lazy_create_session(
            db, session_id, session_create, current_user,
        )

        # Migrate existing temp messages to the new permanent session
        if temp_messages:
            from datetime import timezone as _tz
            for msg in temp_messages:
                created_at = msg.get("created_at")
                if created_at and isinstance(created_at, str):
                    created_at = datetime.fromisoformat(created_at)
                elif not created_at:
                    created_at = datetime.now(_tz.utc)

                db_msg = Message(
                    id=msg.get("id", str(uuid.uuid4())),
                    session_id=session_id,
                    sender=msg.get("sender", "user"),
                    content=msg.get("content"),
                    model_id=msg.get("model_id"),
                    tool_calls=msg.get("tool_calls"),
                    tokens_in=msg.get("tokens_in"),
                    tokens_out=msg.get("tokens_out"),
                    created_at=created_at,
                )
                db.add(db_msg)
            await db.flush()
            logger.info(
                "Migrated %d temp messages to permanent session %s during upload promotion",
                len(temp_messages), session_id,
            )

        # Re-link any files uploaded during the pending phase
        await upload_service.link_pending_uploads_to_session(
            db, session_id, current_user.id,
        )
        await delete_temp_session(session_id)

    if not file.filename:
        raise ValidationError("File must have a filename")

    file_bytes = await file.read()
    content_type = file.content_type or "application/octet-stream"

    from sqlalchemy.exc import OperationalError as _OperationalError

    try:
        upload = await upload_service.create_upload(
            db=db,
            session_data=data,
            current_user=current_user,
            file_bytes=file_bytes,
            original_filename=file.filename,
            content_type=content_type,
        )
    except _OperationalError as exc:
        if "1213" in str(exc):
            logger.warning(
                "Deadlock on file upload (session=%s). "
                "Returning 503 so client can retry.",
                session_id,
            )
            from fastapi.responses import JSONResponse
            return JSONResponse(
                status_code=503,
                content={
                    "detail": "Upload temporarily unavailable due to a database "
                              "conflict. Please retry.",
                },
            )
        raise

    # Check whether the embedding API has credentials configured
    from ..tools.rag_search import _check_embedding_available

    embed_ok, embed_reason = _check_embedding_available()

    return FileUploadResponse(
        file_id=upload.id,
        original_filename=upload.original_filename,
        content_type=upload.content_type,
        size_bytes=upload.size_bytes,
        created_at=upload.created_at,
        embedding_warning=embed_reason if not embed_ok else None,
    )


@router.get(
    "/session/{session_id}/uploads",
    response_model=list[FileUploadResponse],
)
async def list_uploads(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List all file uploads for a session."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    uploads = await upload_service.list_uploads(
        db=db,
        session_id=session_id,
        user_id=current_user.id,
        is_temporary=data.get("is_temporary", False),
        file_ids=data.get("uploaded_file_ids"),
    )
    return [
        FileUploadResponse(
            file_id=u.id,
            original_filename=u.original_filename,
            content_type=u.content_type,
            size_bytes=u.size_bytes,
            created_at=u.created_at,
        )
        for u in uploads
    ]


@router.get(
    "/session/{session_id}/upload/{file_id}/url",
)
async def get_upload_url(
    session_id: str,
    file_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Generate a presigned download URL for an uploaded file."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    url = await upload_service.generate_presigned_url(
        db=db,
        file_id=file_id,
        user_id=current_user.id,
    )
    return {"url": url}


@router.get(
    "/session/{session_id}/upload/{file_id}/download",
)
async def download_upload(
    session_id: str,
    file_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Download a file upload through the backend (same domain)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    upload = await upload_service.get_upload_by_id(
        db=db,
        file_id=file_id,
        user_id=current_user.id,
    )
    file_bytes = await s3.download_object(
        bucket=upload.bucket,
        key=upload.storage_key,
    )
    return StreamingResponse(
        content=iter([file_bytes]),
        media_type=upload.content_type,
        headers={
            "Content-Disposition": (
                upload_service._encode_content_disposition_filename(
                    upload.original_filename
                )
            ),
            "Content-Length": str(upload.size_bytes),
        },
    )


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------


def _sanitize_filename(title: str) -> str:
    """Remove unsafe characters from a session title for use as a filename."""
    safe = re.sub(r'[\\/:*?"<>|]', "_", title)
    safe = safe.strip().replace(" ", "_") or "conversation"
    return safe[:200]


def _build_export_dict(
    session_data: dict,
    messages: list,
) -> dict:
    """Build the versioned JSON export payload.

    Designed for round-trip compatibility with a future import feature.
    Instance-specific IDs (message id, session_id) are deliberately omitted.
    """
    now = iso_utc(datetime.now(timezone.utc))

    return {
        "version": 1,
        # Issue #659 — ``version`` above is the export *schema*; these name
        # the build that produced the export (additive, so older exports and
        # import consumers are unaffected).
        "app_version": get_app_version(),
        "commit": get_commit(),
        "exported_at": now,
        "application": "ph-agent-hub",
        "session": {
            "title": session_data.get("title", ""),
            "created_at": _fmt_dt(session_data.get("created_at")),
            "updated_at": _fmt_dt(session_data.get("updated_at")),
            "is_temporary": session_data.get("is_temporary", False),
        },
        "messages": [
            {
                "sender": m.get("sender"),
                "content": m.get("content"),
                "model_name": m.get("model_name"),
                "model_provider": m.get("model_provider"),
                "tool_calls": m.get("tool_calls"),
                "tokens_in": m.get("tokens_in"),
                "tokens_out": m.get("tokens_out"),
                "summarized": m.get("summarized", False),
                "created_at": _fmt_dt(m.get("created_at")),
            }
            for m in messages
        ],
    }


def _build_export_txt(
    session_data: dict,
    messages: list,
) -> str:
    """Build a human-readable plain-text conversation transcript."""
    sep = "=" * 60
    lines: list[str] = [
        sep,
        f"Conversation: {session_data.get('title', 'Untitled')}",
        f"Exported: {iso_utc(datetime.now(timezone.utc))}",
        sep,
        "",
    ]

    for m in messages:
        sender = m.get("sender", "unknown")
        summarized = m.get("summarized", False)
        created = _fmt_dt(m.get("created_at"))
        model_name = m.get("model_name")
        model_provider = m.get("model_provider")

        # Build header
        header = f"[{sender.capitalize()}]"
        if created:
            header += f" \u2014 {created}"
        if sender == "assistant" and model_name:
            provider = f" ({model_provider})" if model_provider else ""
            header += f" \u00b7 {model_name}{provider}"
        lines.append(header)

        if summarized:
            lines.append("[Summarized \u2014 content compressed into summary]")
        else:
            text = _extract_message_text(m.get("content"))
            if text:
                lines.append(text)

        # Tool calls rendered inline
        tool_calls = m.get("tool_calls")
        if tool_calls and isinstance(tool_calls, list):
            for tc in tool_calls:
                if isinstance(tc, dict):
                    name = tc.get("name") or (
                        tc.get("function", {}).get("name", "unknown")
                    )
                    lines.append(f"[Tool call: {name}]")

        lines.append("")

    return "\n".join(lines)


def _fmt_dt(dt_val: Any) -> str | None:
    """Format a datetime-like value to ISO string or None."""
    if dt_val is None:
        return None
    if isinstance(dt_val, datetime):
        return iso_utc(dt_val)
    if isinstance(dt_val, str):
        return dt_val
    return str(dt_val)


# ---------------------------------------------------------------------------
# Import helpers
# ---------------------------------------------------------------------------


def _validate_import_payload(payload: dict) -> tuple[str, list[dict]]:
    """Validate an import JSON payload and extract (title, messages).

    Raises ValidationError on any structural issue.
    """
    if not isinstance(payload, dict):
        raise ValidationError("Import payload must be a JSON object")

    version = payload.get("version")
    if version != 1:
        raise ValidationError(
            f"Unsupported export version {version}. Only version 1 is supported."
        )

    session = payload.get("session")
    if not isinstance(session, dict):
        raise ValidationError("Missing or invalid 'session' block")

    title = session.get("title", "Imported Chat")
    if not isinstance(title, str) or not title.strip():
        title = "Imported Chat"

    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise ValidationError("Missing or invalid 'messages' array")

    if not messages:
        raise ValidationError("No messages to import")

    allowed_senders = {"user", "assistant", "system"}
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise ValidationError(f"Message at index {i} is not an object")
        sender = msg.get("sender")
        if sender not in allowed_senders:
            raise ValidationError(
                f"Message at index {i}: invalid sender '{sender}'"
            )

    return title.strip(), messages


def _parse_import_datetime(dt_val: Any) -> datetime:
    """Parse a datetime value from import payload to a datetime object."""
    if dt_val is None:
        return datetime.now(timezone.utc)
    if isinstance(dt_val, datetime):
        return dt_val
    if isinstance(dt_val, str):
        try:
            return datetime.fromisoformat(dt_val)
        except (ValueError, TypeError):
            logger.warning(
                "Could not parse datetime '%s', using current time", dt_val
            )
            return datetime.now(timezone.utc)
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Export endpoint
# ---------------------------------------------------------------------------


@router.get(
    "/session/{session_id}/export",
)
async def export_session(
    session_id: str,
    format: ExportFormat = ExportFormat.JSON,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Export a conversation session as JSON or plain text.

    Supported formats: json (default), txt.
    The JSON export is versioned for future round-trip import support.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)

    # Load messages — dual path (DB / Redis) matching list_messages
    if is_temp:
        msgs = await get_temp_messages(session_id)
    else:
        result = await db.execute(
            select(Message)
            .options(selectinload(Message.model))
            .where(
                Message.session_id == session_id,
                Message.is_deleted == False,  # noqa: E712
            )
            .order_by(Message.created_at)
        )
        orm_messages = result.scalars().all()
        msgs = [
            {
                "id": m.id,
                "session_id": m.session_id,
                "sender": m.sender,
                "content": m.content,
                "model_name": m.model.name if m.model else None,
                "model_provider": m.model.provider if m.model else None,
                "tool_calls": m.tool_calls,
                "tokens_in": m.tokens_in,
                "tokens_out": m.tokens_out,
                "summarized": m.summarized,
                "created_at": m.created_at,
                "updated_at": m.updated_at,
            }
            for m in orm_messages
        ]

    # Issue #649 — render tool outputs exactly as the chat does, so a legacy
    # ASCII-escaped payload does not read back as ``\uXXXX`` text in the export.
    msgs = [
        {**m, "content": _render_tool_output_parts(m.get("content"))}
        for m in msgs
    ]

    # Build filename from session title
    title = data.get("title", "conversation")
    safe_title = _sanitize_filename(title)

    if format == ExportFormat.JSON:
        payload = _build_export_dict(data, msgs)
        content_bytes = json.dumps(
            payload, indent=2, default=str, ensure_ascii=False
        ).encode("utf-8")
        media_type = "application/json"
        filename = f"{safe_title}.json"
    else:
        text = _build_export_txt(data, msgs)
        content_bytes = text.encode("utf-8")
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}.txt"

    return StreamingResponse(
        content=iter([content_bytes]),
        media_type=media_type,
        headers={
            # RFC 5987 — keeps non-ASCII titles (e.g. Greek) out of the raw
            # header value, which Starlette can only latin-1 encode.
            "Content-Disposition": (
                upload_service._encode_content_disposition_filename(filename)
            ),
            "Content-Length": str(len(content_bytes)),
        },
    )


# ---------------------------------------------------------------------------
# Import endpoint
# ---------------------------------------------------------------------------


@router.post(
    "/import",
    status_code=201,
    response_model=ImportResponse,
)
async def import_session(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Import a conversation from a JSON export file.

    Creates a new permanent session and populates it with the imported
    messages. The import format matches the ``GET /session/{id}/export``
    JSON output (version 1). Only ``.json`` files are accepted.
    """
    # Validate file type
    if not file.filename or not file.filename.lower().endswith(".json"):
        raise ValidationError("Only .json files are supported for import")

    # Read and parse
    try:
        raw = await file.read()
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValidationError(f"Invalid JSON: {e}")

    # Validate structure
    title, messages_data = _validate_import_payload(payload)

    # Create a new permanent session
    session = await session_service.create_session(
        db=db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        title=title,
        is_temporary=False,
    )

    # Bulk insert messages with new UUIDs
    msg_count = 0
    for msg_data in messages_data:
        created_at = _parse_import_datetime(msg_data.get("created_at"))
        msg = Message(
            id=str(uuid.uuid4()),
            session_id=session.id,
            sender=msg_data["sender"],
            content=msg_data.get("content"),
            tool_calls=msg_data.get("tool_calls"),
            tokens_in=msg_data.get("tokens_in"),
            tokens_out=msg_data.get("tokens_out"),
            summarized=msg_data.get("summarized", False),
            created_at=created_at,
            updated_at=created_at,
        )
        db.add(msg)
        msg_count += 1

    await db.commit()

    logger.info(
        "User %s imported session %s with %d messages",
        current_user.id,
        session.id,
        msg_count,
    )

    return ImportResponse(
        session_id=session.id,
        message_count=msg_count,
    )


@router.delete(
    "/session/{session_id}/upload/{file_id}",
    status_code=204,
)
async def delete_upload(
    session_id: str,
    file_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Delete a file upload (MinIO object + DB row)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    await upload_service.delete_upload(
        db=db,
        file_id=file_id,
        user_id=current_user.id,
    )
    return Response(status_code=204)


@router.get(
    "/session/{session_id}/message/{message_id}/uploads",
    response_model=list[FileUploadResponse],
)
async def list_message_uploads(
    session_id: str,
    message_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List all file uploads linked to a specific message."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    uploads = await upload_service.list_uploads_for_message(
        db=db,
        message_id=message_id,
    )
    return [
        FileUploadResponse(
            file_id=u.id,
            original_filename=u.original_filename,
            content_type=u.content_type,
            size_bytes=u.size_bytes,
            created_at=u.created_at,
        )
        for u in uploads
    ]


@router.get(
    "/session/tools/available",
    response_model=list[ToolResponse],
)
async def list_available_tools(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List all enabled tools available for the current user.

    Tools are filtered by group access control:
    is_public=True OR tool assigned to a group the user belongs to.
    """
    from ..services.tool_service import is_workspace_tool, list_tools

    tools, _ = await list_tools(
        db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
    )
    enabled = [
        t for t in tools if t.enabled and not is_workspace_tool(t)
    ]
    return [ToolResponse(**_tool_response(t)) for t in enabled]


@router.put("/session/tools/{tool_id}/always-on", status_code=204)
async def set_tool_always_on(
    tool_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Toggle a tool as always-on for the current user.

    Body: {"always_on": true|false}
    When always_on, the tool is automatically activated for new sessions.
    """
    body = await request.json()
    always_on = bool(body.get("always_on", False))

    # Upsert the preference
    existing = await db.execute(
        select(UserToolPreference).where(
            UserToolPreference.user_id == current_user.id,
            UserToolPreference.tool_id == tool_id,
        )
    )
    pref = existing.scalar_one_or_none()

    if pref is None:
        pref = UserToolPreference(
            user_id=current_user.id,
            tool_id=tool_id,
            always_on=always_on,
        )
        db.add(pref)
    else:
        pref.always_on = always_on

    await db.commit()


@router.get("/session/tools/always-on", response_model=list[str])
async def list_always_on_tools(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return the list of tool IDs the user has marked as always-on."""
    result = await db.execute(
        select(UserToolPreference.tool_id).where(
            UserToolPreference.user_id == current_user.id,
            UserToolPreference.always_on == True,  # noqa: E712
        )
    )
    return [row[0] for row in result.all()]


@router.get(
    "/session/{session_id}/tools",
    response_model=list[ToolResponse],
)
async def list_session_tools(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List active tools for a session (DB or Redis)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)

    if is_temp:
        tool_ids = data.get("active_tool_ids") or []
        if not tool_ids:
            return []
        result = await db.execute(
            select(Tool).where(
                Tool.id.in_(tool_ids),
                Tool.tenant_id == current_user.tenant_id,
            )
        )
        tools = result.scalars().all()
        from ..services.tool_service import is_workspace_tool

        return [
            ToolResponse(**_tool_response(t))
            for t in tools
            if not is_workspace_tool(t)
        ]
    else:
        tools = await session_service.get_session_tools(db, session_id)
        from ..services.tool_service import is_workspace_tool

        return [
            ToolResponse(**_tool_response(t))
            for t in tools
            if not is_workspace_tool(t)
        ]


@router.post(
    "/session/{session_id}/tools/{tool_id}",
    status_code=204,
)
async def add_session_tool(
    session_id: str,
    tool_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Activate a tool for a session (DB or Redis)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    # Validate tool exists and is enabled
    result = await db.execute(select(Tool).where(Tool.id == tool_id))
    tool = result.scalar_one_or_none()
    if tool is None:
        raise NotFoundError("Tool not found")
    from ..services.tool_service import is_workspace_tool

    if is_workspace_tool(tool):
        raise ValidationError(
            "Workspace tools are bound through the workspace connection"
        )
    if not tool.enabled:
        raise ValidationError("Tool is disabled")
    if tool.tenant_id != current_user.tenant_id:
        raise ValidationError("Tool does not belong to this tenant")

    is_temp = data.get("is_temporary", False)

    if is_temp:
        tool_ids: list[str] = list(data.get("active_tool_ids") or [])
        if tool_id not in tool_ids:
            tool_ids.append(tool_id)
            data["active_tool_ids"] = tool_ids
            await store_temp_session(session_id, data)
    else:
        await session_service.add_session_tool(
            db=db,
            session_id=session_id,
            tool_id=tool_id,
            tenant_id=current_user.tenant_id,
        )


@router.delete(
    "/session/{session_id}/tools/{tool_id}",
    status_code=204,
)
async def remove_session_tool(
    session_id: str,
    tool_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Deactivate a tool for a session (DB or Redis)."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    is_temp = data.get("is_temporary", False)

    if is_temp:
        tool = await db.get(Tool, tool_id)
        if tool is not None:
            from ..services.tool_service import is_workspace_tool

            if is_workspace_tool(tool):
                raise ValidationError(
                    "Workspace tools are bound through the workspace connection"
                )
        tool_ids: list[str] = list(data.get("active_tool_ids") or [])
        if tool_id in tool_ids:
            tool_ids.remove(tool_id)
            data["active_tool_ids"] = tool_ids
            # Issue #687 — the binding lives with the activation.
            accounts = dict(data.get("tool_accounts") or {})
            accounts.pop(tool_id, None)
            data["tool_accounts"] = accounts
            await store_temp_session(session_id, data)
    else:
        await session_service.remove_session_tool(
            db=db,
            session_id=session_id,
            tool_id=tool_id,
        )


# =============================================================================
# Per-session workspace binding (Issue #692)
# =============================================================================


class SessionWorkspaceUpdate(BaseModel):
    workspace_connection_id: str | None = None
    workspace_path: str | None = None
    workspace_access: str | None = None


class SessionWorkspaceResponse(BaseModel):
    workspace_connection_id: str | None
    workspace_name: str | None
    workspace_path: str | None = None
    workspace_access: str = "ask"
    workspace_effective_access: str = "ask"
    workspace_max_access: str | None = None
    # Issue #720 — the folder was saved but could not be checked on the host.
    workspace_path_warning: str | None = None


async def _audit_session_workspace(
    db: AsyncSession,
    current_user: UserORM,
    session_id: str,
    action: str,
    connection_id: str | None,
    connection_name: str | None,
    workspace_path: str | None = None,
    workspace_access: str | None = None,
    request: Request | None = None,
) -> None:
    try:
        await audit_service.write_audit_log(
            db=db,
            actor=current_user,
            action=action,
            target_type="session",
            target_id=session_id,
            tenant_id=current_user.tenant_id,
            payload={
                "workspace_connection_id": connection_id,
                "workspace_name": connection_name,
                "workspace_path": workspace_path,
                "workspace_access": workspace_access,
            },
            ip_address=(
                request.client.host
                if request is not None and request.client is not None
                else None
            ),
        )
    except Exception:
        logger.warning("Failed to write session workspace audit log")


@router.put(
    "/session/{session_id}/workspace",
    response_model=SessionWorkspaceResponse,
)
async def set_session_workspace(
    session_id: str,
    body: SessionWorkspaceUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Bind or clear the single remote workspace of a session.

    ``{"workspace_connection_id": null}`` clears the binding.  A live run
    blocks the change (409); the user must stop the run first.  Temporary
    sessions keep the binding in their Redis blob.  The body is partial:
    omitting ``workspace_connection_id`` updates only the access level and/or
    folder of the existing binding.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)
    is_temp = data.get("is_temporary", False)
    fields = body.model_fields_set
    if not fields:
        raise ValidationError("No workspace change was supplied")
    old_id = data.get("workspace_connection_id")
    old_name = data.get("workspace_name")
    old_path = data.get("workspace_path")
    old_access = data.get("workspace_access") or "ask"

    lease = await get_run(session_id)
    if lease is not None:
        raise ConflictError(
            "Cannot change the workspace while this conversation is running",
            extra={"code": "session_running", "run_id": lease.run_id},
        )

    # ---- Clear the binding ------------------------------------------------
    if (
        "workspace_connection_id" in fields
        and body.workspace_connection_id is None
    ):
        if is_temp:
            old_tool_id = (
                await workspace_service.workspace_tool_id(db, old_id)
                if old_id
                else None
            )
            data["workspace_connection_id"] = None
            data["workspace_name"] = None
            data["workspace_path"] = None
            data["workspace_access"] = "ask"
            if old_tool_id:
                data["active_tool_ids"] = [
                    tid
                    for tid in (data.get("active_tool_ids") or [])
                    if tid != old_tool_id
                ]
            await store_temp_session(session_id, data)
        else:
            await workspace_service.unbind_session_workspace(
                db, current_user, session_id
            )
        await _audit_session_workspace(
            db,
            current_user,
            session_id,
            "workspace.session_unbound",
            old_id,
            old_name,
            workspace_path=None,
            workspace_access="ask",
            request=request,
        )
        return SessionWorkspaceResponse(
            workspace_connection_id=None,
            workspace_name=None,
            workspace_path=None,
            workspace_access="ask",
            workspace_effective_access="ask",
            workspace_max_access=None,
        )

    # ---- Set/replace the binding, or update the existing one --------------
    if "workspace_connection_id" in fields:
        connection = await workspace_service.get_accessible_connection(
            db,
            current_user,
            body.workspace_connection_id,
            require_enabled=True,
            require_credential=True,
        )
        same_connection = old_id == connection.id
        base_path = old_path if same_connection else None
        base_access = old_access if same_connection else "ask"
        final_path = (
            body.workspace_path if "workspace_path" in fields else base_path
        )
        final_access = (
            body.workspace_access if "workspace_access" in fields else base_access
        )
        action = "workspace.session_bound"
    else:
        if not old_id:
            raise ValidationError(
                "Bind a workspace before choosing its access level or folder",
                extra={"code": "no_workspace_bound"},
                status_code=400,
            )
        connection = await workspace_service.get_accessible_connection(
            db, current_user, old_id
        )
        final_path = (
            body.workspace_path if "workspace_path" in fields else old_path
        )
        final_access = (
            body.workspace_access if "workspace_access" in fields else old_access
        )
        action = "workspace.session_access_updated"

    access = workspace_service.clean_session_access(final_access)
    path = workspace_service.clean_workspace_path(final_path)
    if "workspace_access" in fields:
        workspace_service.assert_access_within_cap(access, connection)

    # Issue #720 — verify the folder on the workspace host before any write.  A
    # definitively wrong folder raises (400, folder_*); an inconclusive check
    # returns the warning code that the response carries to the UI.
    folder_warning: str | None = None
    if "workspace_path" in fields and path is not None:
        folder_warning = await workspace_service.verify_folder_path(
            db, current_user, connection, path
        )

    if is_temp:
        old_id_now = data.get("workspace_connection_id")
        if old_id_now and old_id_now != connection.id:
            old_tool_id = await workspace_service.workspace_tool_id(
                db, old_id_now
            )
            if old_tool_id:
                data["active_tool_ids"] = [
                    tid
                    for tid in (data.get("active_tool_ids") or [])
                    if tid != old_tool_id
                ]
        tool = await workspace_service.ensure_connection_tool(db, connection)
        active_tool_ids = list(data.get("active_tool_ids") or [])
        if tool.id not in active_tool_ids:
            active_tool_ids.append(tool.id)
        data["active_tool_ids"] = active_tool_ids
        data["workspace_connection_id"] = connection.id
        data["workspace_name"] = connection.name
        data["workspace_path"] = path
        data["workspace_access"] = access
        await store_temp_session(session_id, data)
        await db.commit()
    else:
        bind_kwargs: dict[str, Any] = {}
        if "workspace_path" in fields:
            bind_kwargs["workspace_path"] = path
        if "workspace_access" in fields:
            bind_kwargs["workspace_access"] = access
        await workspace_service.bind_session_workspace(
            db,
            current_user,
            session_id,
            connection,
            **bind_kwargs,
        )

    await _audit_session_workspace(
        db,
        current_user,
        session_id,
        action,
        connection.id,
        connection.name,
        workspace_path=path,
        workspace_access=access,
        request=request,
    )
    return SessionWorkspaceResponse(
        workspace_connection_id=connection.id,
        workspace_name=connection.name,
        workspace_path=path,
        workspace_access=access,
        workspace_effective_access=workspace_service.effective_session_access(
            access, connection.max_session_access
        ),
        workspace_max_access=connection.max_session_access,
        workspace_path_warning=folder_warning,
    )


# =============================================================================
# Per-session account binding (Issue #687)
# =============================================================================


class SessionToolAccountsResponse(BaseModel):
    assignments: dict[str, str] = {}


class SessionToolAccountUpdate(BaseModel):
    credential_id: str | None = None


@router.get(
    "/session/{session_id}/tool-accounts",
    response_model=SessionToolAccountsResponse,
)
async def get_session_tool_accounts(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return ``{tool_id: credential_id}`` account bindings for a session.

    Empty for sessions that expose every connected account (the default).
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        assignments = dict(data.get("tool_accounts") or {})
    else:
        assignments = await session_service.get_session_tool_accounts(
            db, session_id
        )

    return SessionToolAccountsResponse(assignments=assignments)


@router.put(
    "/session/{session_id}/tools/{tool_id}/account",
    status_code=204,
)
async def set_session_tool_account(
    session_id: str,
    tool_id: str,
    body: SessionToolAccountUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Bind (or unbind, with ``credential_id: null``) one account to a tool.

    Only tools of a personal-account type
    (``session_service.PERSONAL_ACCOUNT_TOOL_TYPES``) support account selection.
    """
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        active_ids = list(data.get("active_tool_ids") or [])
        if tool_id not in active_ids:
            raise NotFoundError("Tool is not active for this session")
        if body.credential_id is not None:
            await session_service.validate_tool_account_binding(
                db, tool_id, body.credential_id, current_user.id
            )
        accounts = dict(data.get("tool_accounts") or {})
        if body.credential_id is None:
            accounts.pop(tool_id, None)
        else:
            accounts[tool_id] = body.credential_id
        data["tool_accounts"] = accounts
        await store_temp_session(session_id, data)
    else:
        await session_service.set_session_tool_account(
            db=db,
            session_id=session_id,
            tool_id=tool_id,
            credential_id=body.credential_id,
            user_id=current_user.id,
        )


# =============================================================================
# Session Tags
# =============================================================================


@router.get("/session/tags", response_model=list[TagResponse])
async def list_tenant_tags(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Return all tags for the current user's tenant."""
    tags = await session_service.list_tenant_tags(
        db=db, tenant_id=current_user.tenant_id
    )
    return [TagResponse.model_validate(t) for t in tags]


@router.post(
    "/session/{session_id}/tags",
    response_model=SessionResponse,
    status_code=201,
)
async def add_tag(
    session_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Add a tag to a session by tag name. Creates the tag if needed."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        raise ValidationError("Tags are not supported for temporary sessions")

    tag_name = (body.get("name") or "").strip()
    if not tag_name:
        raise ValidationError("Tag name is required")

    tag = await session_service.get_or_create_tag(
        db=db,
        tenant_id=current_user.tenant_id,
        name=tag_name,
    )
    await session_service.add_tag_to_session(
        db=db,
        session_id=session_id,
        tag_id=tag.id,
    )

    # Reload the session to get updated tags
    session = await session_service.get_session_by_id(db, session_id)
    return SessionResponse.model_validate(session)


@router.delete(
    "/session/{session_id}/tags/{tag_id}",
    status_code=204,
)
async def remove_tag(
    session_id: str,
    tag_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Remove a tag from a session."""
    data = await _load_session(db, session_id)
    await _require_session_owner(data, current_user)

    if data.get("is_temporary", False):
        raise ValidationError("Tags are not supported for temporary sessions")

    await session_service.remove_tag_from_session(
        db=db,
        session_id=session_id,
        tag_id=tag_id,
    )


@router.get(
    "/sessions/by-tag",
    response_model=list[SessionResponse],
)
async def list_sessions_by_tag(
    tag: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List user's sessions that have a specific tag."""
    sessions = await session_service.list_sessions_by_tag(
        db=db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        tag_name=tag,
    )
    return [SessionResponse.model_validate(s) for s in sessions]


# =============================================================================
# Session Folders (Issue #526)
# =============================================================================


@router.get("/folders", response_model=list[FolderResponse])
async def list_folders(
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """List the current user's folders, ordered by sort_order then name."""
    folders = await folder_service.list_folders(db, user_id=current_user.id)
    return [FolderResponse.model_validate(f) for f in folders]


@router.post("/folders", response_model=FolderResponse, status_code=201)
async def create_folder(
    body: FolderCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Create a folder owned by the current user."""
    folder = await folder_service.create_folder(
        db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        name=body.name,
        color=body.color,
    )
    return FolderResponse.model_validate(folder)


@router.put("/folders/{folder_id}", response_model=FolderResponse)
async def update_folder(
    folder_id: str,
    body: FolderUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Rename, recolour, or reorder one of the current user's folders."""
    folder = await folder_service.update_folder(
        db,
        folder_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        **body.model_dump(exclude_unset=True),
    )
    return FolderResponse.model_validate(folder)


@router.delete("/folders/{folder_id}", status_code=204)
async def delete_folder(
    folder_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserORM = Depends(get_current_user),
):
    """Delete a folder. Its sessions are kept and moved to Unfiled."""
    await folder_service.delete_folder(
        db,
        folder_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
    )


# =============================================================================
# Utility
# =============================================================================


def _parse_cursor(cursor: str) -> tuple[str, str]:
    """Parse a cursor string ``{created_at_iso}|{message_id}`` into its parts.

    Returns ``(created_at_iso, message_id)``.  Raises ``ValidationError``
    if the format is invalid.
    """
    parts = cursor.split("|", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValidationError(
            "Invalid cursor format. Expected '{created_at_iso}|{message_id}'."
        )
    return parts[0], parts[1]


def _temp_created_at(msg: dict) -> datetime:
    """Naive-UTC ``created_at`` of a temp (Redis) message dict."""
    return to_naive_utc(_parse_datetime(msg.get("created_at")))


def _parse_datetime(val: Any) -> datetime:
    """Parse a datetime value that may be a string or datetime object."""
    if val is None:
        logger.debug("_parse_datetime received None, using current time")
        return datetime.now(timezone.utc)
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val))
    except (ValueError, TypeError):
        logger.warning("_parse_datetime failed to parse '%s', using current time", val)
        return datetime.now(timezone.utc)
