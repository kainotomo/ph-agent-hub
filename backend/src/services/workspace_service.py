# =============================================================================
# PH Agent Hub — Remote Workspace Connection Service (Issue #692)
# =============================================================================
# Owns the connection lifecycle, per-user encrypted SSH keys, the one managed
# Tool row per connection, and the session binding.  No remote execution is
# implemented here: the test probe is the only remote operation.
#
# Access rules (must match docs/remote-workspaces.md):
#   * personal connection (owner_user_id set) — visible/usable by the owner
#     only, including other admins/managers;
#   * admin-shared connection (owner_user_id IS NULL) — visible/usable by every
#     active user in the tenant, managed by tenant admins;
#   * every credential row is per (connection, user); a shared connection never
#     reuses another user's key.
# =============================================================================

from __future__ import annotations

import json
import logging
import posixpath
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import asyncssh
from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from ..core.encryption import generate_ed25519_keypair
from ..core.redis import get_redis, store_temp_session
from ..db.orm.sessions import Session, SessionActiveTool
from ..db.orm.tools import Tool
from ..db.orm.users import User
from ..db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from . import run_registry
from . import tool_service
from . import workspace_folders
from . import workspace_helper
from . import workspace_ssh

logger = logging.getLogger(__name__)

MAX_PRIVATE_KEY_BYTES = 32 * 1024
MAX_PASSPHRASE_BYTES = 1024
TEMP_SESSION_PREFIX = "session:tmp:"
TEMP_SCAN_LIMIT = 5000
#: Distinguishes "argument omitted" from an explicit ``None`` (clear folder).
_UNSET: Any = object()

_SSH_USER_RE = re.compile(r"^[A-Za-z0-9._@\\-]+$")
_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]+$")


# ---------------------------------------------------------------------------
# Small validation helpers
# ---------------------------------------------------------------------------


def _clean_name(value: str) -> str:
    name = (value or "").strip()
    if not name:
        raise ValidationError("Workspace name is required")
    if len(name) > 100:
        raise ValidationError("Workspace name must be at most 100 characters")
    return name


def _clean_host(value: str) -> str:
    host = (value or "").strip()
    if not host or len(host) > 255:
        raise ValidationError("A valid host is required")
    if any(ch.isspace() for ch in host) or not _HOST_RE.match(host):
        raise ValidationError("The host contains invalid characters")
    return host


def _clean_ssh_user(value: str) -> str:
    ssh_user = (value or "").strip()
    if not ssh_user or len(ssh_user) > 64 or not _SSH_USER_RE.match(ssh_user):
        raise ValidationError("A valid SSH user is required")
    return ssh_user


def _clean_root_path(value: str) -> str:
    root_path = (value or "").strip()
    if not root_path or len(root_path) > 1024:
        raise ValidationError("A valid root path is required")
    if "\x00" in root_path or "\n" in root_path or "\r" in root_path:
        raise ValidationError("The root path contains invalid characters")
    if not root_path.startswith("/"):
        raise ValidationError("The root path must be an absolute POSIX path")
    return root_path


def _clean_port(value: int) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValidationError("The port must be an integer")
    if port < 1 or port > 65535:
        raise ValidationError("The port must be between 1 and 65535")
    return port


def _clean_fingerprint(value: str | None) -> str | None:
    try:
        return workspace_ssh.normalize_fingerprint(value)
    except ValueError as exc:
        raise ValidationError(str(exc))


_REVIEW_MODES = {"off", "destructive", "always"}


def _clean_review_mode(value: str | None, *, shared: bool) -> str:
    mode = (value or "destructive").strip().lower()
    if mode not in _REVIEW_MODES:
        raise ValidationError("review_mode must be off, destructive, or always")
    if shared and mode == "off":
        raise ValidationError(
            "A shared workspace cannot turn change review off"
        )
    return mode


# ---------------------------------------------------------------------------
# Issue #711 — session-scoped access level
# ---------------------------------------------------------------------------
# The access level belongs to the session, not the connection.  A session
# picks ``ask`` (default, pre-#711 behaviour: pause per state-changing action),
# ``read_only``, ``workspace`` (write inside the session workspace) or ``full``
# (write anywhere inside the connection root).  The connection carries a
# ceiling (``max_session_access``) that a session can never exceed, so a
# shared connection cannot be widened beyond what its owner granted.

SESSION_ACCESS_ASK = "ask"
SESSION_ACCESS_READ_ONLY = "read_only"
SESSION_ACCESS_WORKSPACE = "workspace"
SESSION_ACCESS_FULL = "full"

#: Levels ordered from most to least restrictive.
_SESSION_ACCESS_ORDER = (
    SESSION_ACCESS_READ_ONLY,
    SESSION_ACCESS_WORKSPACE,
    SESSION_ACCESS_FULL,
)
_SESSION_ACCESS_ALL = (SESSION_ACCESS_ASK, *_SESSION_ACCESS_ORDER)
_ACCESS_LEVELS = set(_SESSION_ACCESS_ALL)
_MAX_LEVELS = set(_SESSION_ACCESS_ORDER)


def normalise_session_access(value: str | None) -> str:
    """Return a known session access value, defaulting to ``ask``."""

    text = (value or SESSION_ACCESS_ASK).strip().lower()
    return text if text in _SESSION_ACCESS_ALL else SESSION_ACCESS_ASK


def clean_session_access(value: str | None) -> str:
    """Validate a session access level picked by a user."""

    text = (value or SESSION_ACCESS_ASK).strip().lower()
    if text not in _SESSION_ACCESS_ALL:
        raise ValidationError(
            "workspace_access must be ask, read_only, workspace, or full"
        )
    return text


def _clean_max_session_access(value: str | None) -> str:
    """Validate the ceiling a connection allows its sessions."""

    text = (value or SESSION_ACCESS_WORKSPACE).strip().lower()
    if text not in _SESSION_ACCESS_ORDER:
        raise ValidationError(
            "max_session_access must be read_only, workspace, or full"
        )
    return text


def effective_session_access(
    chosen: str | None, connection_max: str | None
) -> str:
    """Resolve the access level a session actually runs under.

    ``ask`` (and any unknown value) keeps the pre-#711 pause-per-action
    behaviour, so nothing is silently loosened.  A concrete level is capped by
    the connection ceiling: the effective level is the lower of the two.
    """

    requested = normalise_session_access(chosen)
    if requested == SESSION_ACCESS_ASK:
        return SESSION_ACCESS_ASK
    ceiling = normalise_ceiling(connection_max)
    requested_rank = _SESSION_ACCESS_ORDER.index(requested)
    ceiling_rank = _SESSION_ACCESS_ORDER.index(ceiling)
    return _SESSION_ACCESS_ORDER[min(requested_rank, ceiling_rank)]


def normalise_ceiling(value: str | None) -> str:
    """Return a known connection ceiling, defaulting to ``workspace``."""

    text = (value or SESSION_ACCESS_WORKSPACE).strip().lower()
    return text if text in _SESSION_ACCESS_ORDER else SESSION_ACCESS_WORKSPACE


def clean_workspace_path(value: str | None) -> str | None:
    """Validate the session directory inside the connection root.

    The path is relative to the connection root: absolute paths, ``..``
    components and control characters are refused.  An empty value clears the
    selection (the session works in the connection root itself).
    """

    if value is None:
        return None
    text = str(value).strip()
    if not text or text == ".":
        return None
    if len(text) > 1024:
        raise ValidationError("workspace_path must be at most 1024 characters")
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise ValidationError("The workspace path contains invalid characters")
    if text.startswith("/"):
        raise ValidationError(
            "workspace_path must be relative to the connection root"
        )
    # Refuse traversal even when it would normalise back inside the root:
    # the stored value is passed to the helper and the audit log verbatim.
    if any(part == ".." for part in text.split("/")):
        raise ValidationError("workspace_path must stay inside the connection root")
    normalised = posixpath.normpath(text)
    if normalised == ".":
        return None
    if normalised == ".." or normalised.startswith("../"):
        raise ValidationError("workspace_path must stay inside the connection root")
    return normalised


def assert_access_within_cap(
    session_access: str | None, connection: WorkspaceConnection
) -> None:
    """Refuse a session level above the connection's ceiling.

    ``ask`` is not a level (it keeps the pause-per-action behaviour), so it
    is always allowed.  A stored level above a lowered ceiling is allowed and
    clamped by :func:`effective_session_access`; only an explicit choice above
    the ceiling is a client error.
    """

    chosen = normalise_session_access(session_access)
    if chosen == SESSION_ACCESS_ASK:
        return
    ceiling = normalise_ceiling(
        getattr(connection, "max_session_access", None)
    )
    if chosen != effective_session_access(chosen, ceiling):
        raise ValidationError(
            "This workspace does not allow that session access level",
            extra={
                "code": "access_exceeds_connection",
                "max_session_access": ceiling,
            },
            status_code=400,
        )


#: Names used by the #711 design document; kept as aliases for callers/tests.
_clean_session_access = clean_session_access
_clean_workspace_path = clean_workspace_path


def effective_access(session_access: str | None, connection: Any) -> str:
    """Resolve a session level against a connection (or its ceiling string)."""

    if isinstance(connection, dict):
        ceiling = connection.get("max_session_access")
    elif isinstance(connection, str) or connection is None:
        ceiling = connection
    else:
        ceiling = getattr(connection, "max_session_access", None)
    return effective_session_access(session_access, ceiling)


# ---------------------------------------------------------------------------
# Issue #720 — remote folder validation and browsing
# ---------------------------------------------------------------------------


async def verify_folder_path(
    db: AsyncSession,
    user: User,
    connection: WorkspaceConnection | None,
    path: str | None,
) -> str | None:
    """Refuse a definitively wrong folder; return a warning code otherwise.

    A path that does not exist, is not a directory, contains a symlink or is
    unreadable is a fact about the folder and raises ``ValidationError`` with
    HTTP 400 and a ``folder_*`` code, so nothing is stored.  Every transport,
    host-key or authentication failure is inconclusive: the caller keeps the
    save and receives the code here to show as a warning.
    """

    if connection is None or not path:
        return None
    if not connection.enabled:
        return None

    credential = await get_credential(db, user, connection)
    if credential is None:
        return "credential_missing"

    listing = await workspace_folders.check_folder(
        connection=connection, credential=credential, path=path
    )
    if listing.ok:
        return None
    if listing.code in workspace_folders.DEFINITIVE_CODES:
        raise ValidationError(
            listing.message or "The folder does not exist on the workspace host",
            extra={"code": listing.code, "path": path},
            status_code=400,
        )
    return listing.code


async def list_connection_folders(
    connection: WorkspaceConnection,
    credential: WorkspaceConnectionCredential,
    path: str,
    *,
    refresh: bool = False,
) -> workspace_folders.FolderListing:
    """List one level of directories inside the connection root (Issue #720)."""

    return await workspace_folders.list_folder(
        connection=connection,
        credential=credential,
        path=path,
        refresh=refresh,
    )


def folder_failure(code: str, message: str) -> workspace_folders.FolderListing:
    """Build a structured folder failure for a pre-flight refusal (Issue #720)."""

    return workspace_folders.FolderListing(ok=False, code=code, message=message)


def expected_helper_build() -> tuple[str | None, str | None]:
    """(version, protocol) the hub ships; (None, None) when unknown.

    Issue #732 — a connection whose recorded helper differs from this build is
    stale even when ``last_error`` is empty (the helper check is advisory, so a
    missing or old helper is not an error).  The artifact is process-cached, so
    a missing or invalid artifact directory is the only slow path and yields
    ``None`` instead of raising.
    """

    protocol = (settings.WORKSPACE_HELPER_PROTOCOL or "").strip() or None
    try:
        version = workspace_helper.load_artifact().version
    except Exception:  # noqa: BLE001 - no artifact outside the image is normal
        # Without a shipped artifact the hub has no helper build to compare a
        # connection against, so it claims none at all rather than flagging a
        # stale helper it could never install.
        return None, None
    version = (version or "").strip() or None
    if not version:
        return None, None
    return version, protocol


# ---------------------------------------------------------------------------
# Access queries
# ---------------------------------------------------------------------------


def is_shared(connection: WorkspaceConnection) -> bool:
    return connection.owner_user_id is None


def can_manage(connection: WorkspaceConnection, user: User) -> bool:
    if connection.owner_user_id == user.id:
        return True
    return is_shared(connection) and user.role == "admin"


def _visible_filter(user: User):
    return or_(
        WorkspaceConnection.owner_user_id == user.id,
        WorkspaceConnection.owner_user_id.is_(None),
    )


async def list_accessible_connections(
    db: AsyncSession, user: User
) -> list[tuple[WorkspaceConnection, WorkspaceConnectionCredential | None]]:
    """Return visible connections plus the caller's credential for each."""

    result = await db.execute(
        select(WorkspaceConnection)
        .where(
            WorkspaceConnection.tenant_id == user.tenant_id,
            _visible_filter(user),
        )
        .order_by(WorkspaceConnection.name)
    )
    connections = list(result.scalars().all())
    if not connections:
        return []

    credential_result = await db.execute(
        select(WorkspaceConnectionCredential).where(
            WorkspaceConnectionCredential.user_id == user.id,
            WorkspaceConnectionCredential.connection_id.in_(
                [c.id for c in connections]
            ),
        )
    )
    by_connection = {
        cred.connection_id: cred for cred in credential_result.scalars().all()
    }
    return [(conn, by_connection.get(conn.id)) for conn in connections]


async def get_accessible_connection(
    db: AsyncSession,
    user: User,
    connection_id: str,
    *,
    require_manage: bool = False,
    require_enabled: bool = False,
    require_credential: bool = False,
) -> WorkspaceConnection:
    """Load a connection visible to *user* or raise the appropriate error."""

    result = await db.execute(
        select(WorkspaceConnection).where(
            WorkspaceConnection.id == connection_id,
            WorkspaceConnection.tenant_id == user.tenant_id,
            _visible_filter(user),
        )
    )
    connection = result.scalar_one_or_none()
    if connection is None:
        # Do not reveal whether a personal connection exists.
        raise NotFoundError("Workspace connection not found")

    if require_manage and not can_manage(connection, user):
        raise ForbiddenError("Only the owner or a tenant admin can manage this workspace")

    if require_enabled and not connection.enabled:
        raise ValidationError("This workspace connection is disabled")

    if require_credential:
        credential = await get_credential(db, user, connection)
        if credential is None:
            raise ValidationError(
                "Add your SSH key for this workspace before using it"
            )

    return connection


async def get_credential(
    db: AsyncSession, user: User, connection: WorkspaceConnection
) -> WorkspaceConnectionCredential | None:
    result = await db.execute(
        select(WorkspaceConnectionCredential).where(
            WorkspaceConnectionCredential.connection_id == connection.id,
            WorkspaceConnectionCredential.user_id == user.id,
            WorkspaceConnectionCredential.tenant_id == user.tenant_id,
        )
    )
    return result.scalar_one_or_none()


async def get_credential_for_user(
    db: AsyncSession, user: User, connection_id: str
) -> WorkspaceConnectionCredential | None:
    connection = await get_accessible_connection(db, user, connection_id)
    return await get_credential(db, user, connection)


# ---------------------------------------------------------------------------
# Tool lifecycle
# ---------------------------------------------------------------------------


def _tool_description(connection: WorkspaceConnection) -> str:
    return (
        f"Remote workspace on {connection.ssh_user}@{connection.host} "
        f"({connection.root_path})"
    )


async def _find_tool(
    db: AsyncSession, connection: WorkspaceConnection
) -> Tool | None:
    if not connection.tool_id:
        return None
    return await db.get(Tool, connection.tool_id)


async def ensure_connection_tool(
    db: AsyncSession, connection: WorkspaceConnection
) -> Tool:
    """Return the connection's tool row, creating/replacing it if missing."""

    tool = await _find_tool(db, connection)
    if tool is not None:
        tool.name = connection.name
        tool.description = _tool_description(connection)
        tool.enabled = connection.enabled
        tool.config = {"connection_id": connection.id}
        return tool

    tool = Tool(
        id=str(uuid.uuid4()),
        tenant_id=connection.tenant_id,
        name=connection.name,
        description=_tool_description(connection),
        type="mcp",
        config={"connection_id": connection.id},
        category="system",
        enabled=connection.enabled,
        is_public=False,
    )
    db.add(tool)
    await db.flush()
    connection.tool_id = tool.id
    return tool


async def _sync_tool_enabled(
    db: AsyncSession, connection: WorkspaceConnection
) -> None:
    tool = await ensure_connection_tool(db, connection)
    tool.enabled = connection.enabled


# ---------------------------------------------------------------------------
# Connection CRUD
# ---------------------------------------------------------------------------


async def create_connection(
    db: AsyncSession,
    user: User,
    *,
    name: str,
    host: str,
    port: int = 22,
    ssh_user: str,
    root_path: str,
    host_key_fingerprint: str | None = None,
    review_mode: str = "destructive",
    shared: bool = False,
    max_session_access: str = SESSION_ACCESS_WORKSPACE,
) -> WorkspaceConnection:
    if shared and user.role != "admin":
        raise ForbiddenError("Only administrators can create shared workspaces")
    review_mode = _clean_review_mode(review_mode, shared=shared)
    max_session_access = _clean_max_session_access(max_session_access)

    connection_id = str(uuid.uuid4())
    approval_private_key, approval_public_key = generate_ed25519_keypair()
    tool = Tool(
        id=str(uuid.uuid4()),
        tenant_id=user.tenant_id,
        name=_clean_name(name),
        description="",
        type="mcp",
        config={"connection_id": connection_id},
        category="system",
        enabled=True,
        is_public=False,
    )
    connection = WorkspaceConnection(
        id=connection_id,
        tenant_id=user.tenant_id,
        owner_user_id=None if shared else user.id,
        name=_clean_name(name),
        host=_clean_host(host),
        port=_clean_port(port),
        ssh_user=_clean_ssh_user(ssh_user),
        root_path=_clean_root_path(root_path),
        host_key_fingerprint=_clean_fingerprint(host_key_fingerprint),
        review_mode=review_mode,
        max_session_access=max_session_access,
        approval_private_key=approval_private_key,
        approval_public_key=approval_public_key,
        tool_id=tool.id,
        enabled=True,
    )
    tool.description = _tool_description(connection)

    db.add_all([tool, connection])
    await db.commit()
    await db.refresh(connection)
    return connection


async def update_connection(
    db: AsyncSession,
    user: User,
    connection: WorkspaceConnection,
    fields: dict[str, Any],
) -> WorkspaceConnection:
    if not can_manage(connection, user):
        raise ForbiddenError("Only the owner or a tenant admin can manage this workspace")

    allowed = {
        "name",
        "host",
        "port",
        "ssh_user",
        "root_path",
        "host_key_fingerprint",
        "review_mode",
        "max_session_access",
    }
    updates = {key: value for key, value in fields.items() if key in allowed}
    if not updates:
        return connection

    host_changed = "host" in updates and _clean_host(updates["host"]) != connection.host
    port_changed = "port" in updates and _clean_port(updates["port"]) != connection.port

    if "name" in updates:
        updates["name"] = _clean_name(updates["name"])
    if "host" in updates:
        updates["host"] = _clean_host(updates["host"])
    if "port" in updates:
        updates["port"] = _clean_port(updates["port"])
    if "ssh_user" in updates:
        updates["ssh_user"] = _clean_ssh_user(updates["ssh_user"])
    if "root_path" in updates:
        updates["root_path"] = _clean_root_path(updates["root_path"])
    if "host_key_fingerprint" in updates:
        updates["host_key_fingerprint"] = _clean_fingerprint(
            updates["host_key_fingerprint"]
        )
    if "review_mode" in updates:
        updates["review_mode"] = _clean_review_mode(
            updates["review_mode"], shared=is_shared(connection)
        )
    if "max_session_access" in updates:
        updates["max_session_access"] = _clean_max_session_access(
            updates["max_session_access"]
        )

    # A different machine must never silently keep the old pin.
    if (host_changed or port_changed) and "host_key_fingerprint" not in updates:
        updates["host_key_fingerprint"] = None

    for key, value in updates.items():
        setattr(connection, key, value)

    await _sync_tool_enabled(db, connection)
    await db.commit()
    await db.refresh(connection)
    return connection


async def set_enabled(
    db: AsyncSession, user: User, connection: WorkspaceConnection, enabled: bool
) -> WorkspaceConnection:
    if not can_manage(connection, user):
        raise ForbiddenError("Only the owner or a tenant admin can manage this workspace")

    connection.enabled = enabled
    await _sync_tool_enabled(db, connection)
    await db.commit()
    await db.refresh(connection)

    if not enabled:
        # Access is removed immediately for every bound session (including
        # temporary ones) through the existing run registry.
        await cancel_runs_for_connection(db, connection.id)
        # Issue #694 — a pending command approval must not survive a disable.
        from . import workspace_approvals

        await workspace_approvals.cancel_pending(
            db,
            actor_user_id=user.id,
            tenant_id=user.tenant_id,
            connection_id=connection.id,
            reason="connection_disabled",
        )

    return connection


async def delete_connection(
    db: AsyncSession, user: User, connection: WorkspaceConnection
) -> None:
    if not can_manage(connection, user):
        raise ForbiddenError("Only the owner or a tenant admin can manage this workspace")

    await cancel_runs_for_connection(db, connection.id)
    # Issue #694 — cancel and audit pending command approvals first; the
    # connection row is about to disappear.
    from . import workspace_approvals

    await workspace_approvals.cancel_pending(
        db,
        actor_user_id=user.id,
        tenant_id=user.tenant_id,
        connection_id=connection.id,
        reason="connection_deleted",
    )
    tool_id = await workspace_tool_id(db, connection.id)
    await _clear_temp_bindings_for_connection(connection.id, tool_id=tool_id)
    await _delete_connection_rows(db, connection)


async def _delete_connection_rows(
    db: AsyncSession, connection: WorkspaceConnection
) -> None:
    tool_id = connection.tool_id
    await db.delete(connection)
    await db.flush()

    if tool_id:
        # Reuse the canonical tool cleanup (groups, skills, session
        # activations, preferences) so no FK reference survives.
        try:
            await tool_service.delete_tool(db, tool_id)
        except NotFoundError:
            await db.commit()
    else:
        await db.commit()


async def _clear_temp_bindings_for_connection(
    connection_id: str, tool_id: str | None = None
) -> None:
    """Remove a deleted connection from temporary-session Redis blobs."""

    try:
        redis = await get_redis()
        scanned = 0
        async for key in redis.scan_iter(match=f"{TEMP_SESSION_PREFIX}*", count=200):
            if key.endswith(":messages"):
                continue
            scanned += 1
            if scanned > TEMP_SCAN_LIMIT:
                break
            raw = await redis.get(key)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if data.get("workspace_connection_id") != connection_id:
                continue
            session_id = data.get("id") or key[len(TEMP_SESSION_PREFIX):]
            data["workspace_connection_id"] = None
            data["workspace_name"] = None
            data["workspace_path"] = None
            data["workspace_access"] = SESSION_ACCESS_ASK
            if tool_id:
                data["active_tool_ids"] = [
                    tid
                    for tid in (data.get("active_tool_ids") or [])
                    if tid != tool_id
                ]
            await store_temp_session(session_id, data)
    except Exception:  # noqa: BLE001 - Redis best-effort cleanup
        logger.debug("Failed to clear temporary workspace bindings")


async def remove_owned_connections_for_user(
    db: AsyncSession, user_id: str
) -> int:
    """Delete personal connections (and their tools) before a user row goes away."""

    result = await db.execute(
        select(WorkspaceConnection).where(
            WorkspaceConnection.owner_user_id == user_id
        )
    )
    connections = list(result.scalars().all())
    for connection in connections:
        await cancel_runs_for_connection(db, connection.id)
        tool_id = await workspace_tool_id(db, connection.id)
        await _clear_temp_bindings_for_connection(connection.id, tool_id=tool_id)
        await _delete_connection_rows(db, connection)
    return len(connections)


# ---------------------------------------------------------------------------
# Cancellation (existing run registry, no parallel mechanism)
# ---------------------------------------------------------------------------


async def _temp_session_ids_for_connection(
    connection_id: str, user_id: str | None = None
) -> list[str]:
    """Find temporary sessions bound to *connection_id* with a bounded SCAN.

    Temporary sessions are ephemeral Redis blobs, so there is no index to query.
    Disable/delete/key-removal are rare maintenance operations; scanning with a
    hard cap keeps the operation bounded.
    """

    redis = await get_redis()
    session_ids: list[str] = []
    scanned = 0
    async for key in redis.scan_iter(match=f"{TEMP_SESSION_PREFIX}*", count=200):
        if key.endswith(":messages"):
            continue
        scanned += 1
        if scanned > TEMP_SCAN_LIMIT:
            logger.warning(
                "Workspace temp-session scan hit its %d-key cap; some bindings "
                "may not be cancelled",
                TEMP_SCAN_LIMIT,
            )
            break
        raw = await redis.get(key)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if data.get("workspace_connection_id") != connection_id:
            continue
        if user_id is not None and data.get("user_id") != user_id:
            continue
        session_ids.append(data.get("id") or key[len(TEMP_SESSION_PREFIX):])
    return session_ids


async def cancel_runs_for_connection(
    db: AsyncSession, connection_id: str, user_id: str | None = None
) -> dict[str, int]:
    """Request cancellation of every live run bound to a connection.

    Uses the authoritative per-run cancellation path in ``run_registry``; a
    stale or already-finished run is a no-op.
    """

    stmt = select(Session.id).where(Session.workspace_connection_id == connection_id)
    if user_id is not None:
        stmt = stmt.where(Session.user_id == user_id)
    result = await db.execute(stmt)
    session_ids = [row[0] for row in result.all()]

    try:
        session_ids.extend(
            await _temp_session_ids_for_connection(connection_id, user_id=user_id)
        )

        cancelled = 0
        for session_id in dict.fromkeys(session_ids):
            lease = await run_registry.get_run(session_id)
            if lease is not None and await run_registry.request_run_cancel(
                session_id, lease.run_id
            ):
                cancelled += 1
    except Exception:  # noqa: BLE001 - Redis outage must not block cleanup
        logger.warning(
            "Could not cancel runs for workspace connection %s", connection_id
        )
        return {"sessions": len(session_ids), "cancelled": 0}

    if cancelled:
        logger.info(
            "Requested cancellation of %d run(s) after workspace connection %s changed",
            cancelled,
            connection_id,
        )
    return {"sessions": len(session_ids), "cancelled": cancelled}


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def _public_key_details(key: asyncssh.SSHKey) -> tuple[str, str, str]:
    public_key = key.export_public_key("openssh").decode("utf-8", "replace").strip()
    return public_key, key.get_fingerprint("sha256"), key.get_algorithm()


async def set_credential(
    db: AsyncSession,
    user: User,
    connection: WorkspaceConnection,
    *,
    private_key: str | None = None,
    passphrase: str | None = None,
    generate: bool = False,
    trusted_agent_shell: bool | None = None,
) -> dict[str, Any]:
    """Create or replace the caller's key for *connection*.

    Returns only public metadata: the public key, fingerprint, algorithm and
    whether a passphrase is stored.  The private key and passphrase never leave
    the database through this function.
    """

    if passphrase is not None and len(passphrase.encode("utf-8")) > MAX_PASSPHRASE_BYTES:
        raise ValidationError("The passphrase is too long")

    passphrase_value = passphrase or None

    if generate:
        try:
            key = asyncssh.generate_private_key("ssh-ed25519")
            if passphrase_value:
                exported = key.export_private_key(
                    "openssh", passphrase_value.encode("utf-8")
                )
            else:
                exported = key.export_private_key("openssh")
            private_key_text = exported.decode("utf-8")
        except Exception:  # noqa: BLE001 - generation failure is a 422
            raise ValidationError("The SSH key could not be generated")
    else:
        if not private_key or not private_key.strip():
            raise ValidationError("Provide a private key or request key generation")
        if len(private_key.encode("utf-8")) > MAX_PRIVATE_KEY_BYTES:
            raise ValidationError("The private key is too large")
        private_key_text = private_key.strip()
        try:
            key = asyncssh.import_private_key(
                private_key_text, passphrase=passphrase_value
            )
        except asyncssh.KeyImportError as exc:
            if "Passphrase must be specified" in str(exc):
                raise ValidationError(
                    "The private key is encrypted; provide its passphrase"
                )
            raise ValidationError("The private key could not be parsed")
        except asyncssh.KeyEncryptionError:
            raise ValidationError("The SSH key passphrase is incorrect")
        except Exception:  # noqa: BLE001
            raise ValidationError("The private key could not be parsed")

    public_key, fingerprint, key_type = _public_key_details(key)

    result = await db.execute(
        select(WorkspaceConnectionCredential).where(
            WorkspaceConnectionCredential.connection_id == connection.id,
            WorkspaceConnectionCredential.user_id == user.id,
        )
    )
    credential = result.scalar_one_or_none()
    if credential is None:
        credential = WorkspaceConnectionCredential(
            tenant_id=user.tenant_id,
            connection_id=connection.id,
            user_id=user.id,
            private_key=private_key_text,
            passphrase=passphrase_value,
            key_type=key_type,
            public_key_fingerprint=fingerprint,
            # Issue #770 — the trusted-shell opt-in belongs to the key's
            # owner; it is never switched on implicitly.
            trusted_agent_shell=bool(trusted_agent_shell),
        )
        db.add(credential)
    else:
        credential.private_key = private_key_text
        credential.passphrase = passphrase_value
        credential.key_type = key_type
        credential.public_key_fingerprint = fingerprint
        # Replacing a key keeps the existing choice unless the caller
        # supplied one explicitly.
        if trusted_agent_shell is not None:
            credential.trusted_agent_shell = bool(trusted_agent_shell)

    await db.commit()
    await db.refresh(credential)
    return {
        "key_type": key_type,
        "fingerprint": fingerprint,
        "public_key": public_key,
        "has_passphrase": passphrase_value is not None,
        "trusted_agent_shell": bool(
            getattr(credential, "trusted_agent_shell", False)
        ),
    }


async def set_trusted_agent_shell(
    db: AsyncSession,
    user: User,
    connection: WorkspaceConnection,
    enabled: bool,
) -> WorkspaceConnectionCredential:
    """Turn the trusted agent shell on or off for the caller's key.

    Issue #770 — the permission this grants is the key owner's own, so
    only the owner of the credential can change it, and it is never a
    tenant default.  The credential must already exist.
    """

    credential = await get_credential(db, user, connection)
    if credential is None:
        raise ValidationError(
            "Add your SSH key for this workspace before changing this setting"
        )
    credential.trusted_agent_shell = bool(enabled)
    await db.commit()
    await db.refresh(credential)
    return credential


async def trusted_shell_state(
    db: AsyncSession,
    connection_id: str | None,
    user_id: str | None,
) -> bool:
    """Return whether the user's credential opts in to the trusted shell.

    Best effort: any failure (no connection, no credential, a DB error)
    answers False, so the prompt keeps the confined default.
    """

    if not connection_id or not user_id:
        return False
    try:
        result = await db.execute(
            select(
                WorkspaceConnectionCredential.trusted_agent_shell
            ).where(
                WorkspaceConnectionCredential.connection_id == connection_id,
                WorkspaceConnectionCredential.user_id == user_id,
            )
        )
        value = result.scalar_one_or_none()
        return bool(value)
    except Exception:  # noqa: BLE001 — never break a chat turn
        return False


def credential_public_key(credential: WorkspaceConnectionCredential) -> str:
    """Derive the public half of a stored key for display.

    The private key is decrypted only in memory; it is never returned.  Raises
    ``ValidationError`` if the stored material is unreadable.
    """

    try:
        key = asyncssh.import_private_key(
            credential.private_key, passphrase=credential.passphrase
        )
        return key.export_public_key("openssh").decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001 - never surface parser details
        raise ValidationError("The stored SSH key could not be read")


async def delete_credential(
    db: AsyncSession, user: User, connection: WorkspaceConnection
) -> None:
    credential = await get_credential(db, user, connection)
    if credential is None:
        raise NotFoundError("No SSH key is stored for this workspace")

    # Issue #694 — a pending command approval for this user must not survive
    # removal of the key that would execute it.
    # Issue #755 — cancel_pending() may commit the caller's transaction (it
    # ends an empty lock probe), so it runs before the credential delete is
    # staged, never after.
    from . import workspace_approvals

    await workspace_approvals.cancel_pending(
        db,
        actor_user_id=user.id,
        tenant_id=user.tenant_id,
        connection_id=connection.id,
        user_id=user.id,
        reason="credential_deleted",
    )
    await db.delete(credential)
    await db.flush()
    await unbind_user_sessions_for_connection(db, connection.id, user.id)
    await db.commit()


# ---------------------------------------------------------------------------
# Connection test
# ---------------------------------------------------------------------------


async def test_connection(
    db: AsyncSession,
    user: User,
    connection: WorkspaceConnection,
    *,
    trust_new_host_key: bool = False,
) -> workspace_ssh.WorkspaceProbeResult:
    checks = {name: False for name in workspace_ssh.CHECK_NAMES}

    if not connection.enabled:
        return workspace_ssh.WorkspaceProbeResult(
            ok=False,
            code="connection_disabled",
            message="This workspace connection is disabled.",
            checks=checks,
        )

    credential = await get_credential(db, user, connection)
    if credential is None:
        return workspace_ssh.WorkspaceProbeResult(
            ok=False,
            code="credential_missing",
            message="Add your SSH key for this workspace before testing it.",
            checks=checks,
        )

    result = await workspace_ssh.probe_connection(
        host=connection.host,
        port=connection.port,
        ssh_user=connection.ssh_user,
        root_path=connection.root_path,
        private_key=credential.private_key,
        passphrase=credential.passphrase,
        pinned_fingerprint=connection.host_key_fingerprint,
        trust_new_host_key=trust_new_host_key,
    )

    # Persist only a fingerprint that was explicitly trusted or already pinned.
    if (
        result.pinned_fingerprint
        and result.pinned_fingerprint != connection.host_key_fingerprint
    ):
        connection.host_key_fingerprint = result.pinned_fingerprint

    # Issue #697 — the connection test is user-initiated, so it also installs or
    # updates the helper.  A probe that already reports the shipped build
    # short-circuits below, so the warm path stays one SSH connection.
    ensured: workspace_helper.HelperEnsureResult | None = None
    if result.ok:
        # The probe already tells us whether the helper matches the hub; only a
        # missing or stale helper costs the second connection.
        ensured = workspace_helper.unchanged_verdict(
            result.helper_version, result.helper_protocol
        )
    if result.ok and ensured is None:
        try:
            ensured = await workspace_helper.ensure_remote_helper(
                connection=connection,
                credential=credential,
                host_key=None,
                user_id=user.id,
                # The ensure step runs in its own session; this request already
                # owns the row, so it applies the verdict below and commits once.
                persist=False,
                # A user-initiated test always reflects the machine as it is.
                force=True,
            )
        except Exception:  # noqa: BLE001 - a test must still report its probe
            logger.warning(
                "Helper ensure raised for connection %s", connection.id, exc_info=True
            )
    if ensured is not None:
        result.helper_action = ensured.action
        result.helper_error = None if ensured.ok else ensured.code
        if ensured.action == workspace_helper.ACTION_SKIPPED:
            # Auto-install is disabled: keep the probe's diagnostics and leave
            # the recorded helper state untouched.
            pass
        else:
            workspace_helper.apply_helper_state(connection, ensured)
            if ensured.ok:
                if ensured.version:
                    result.helper_version = ensured.version
                result.helper_present = True
                result.checks["helper"] = True
                result.warnings = [
                    warning
                    for warning in result.warnings
                    if warning not in ("helper_missing", "helper_protocol_mismatch")
                ]
                result.message = (
                    "Connection ready. The remote helper was installed."
                    if ensured.changed
                    else "Connection ready."
                )
            else:
                result.warnings = [
                    warning
                    for warning in result.warnings
                    if warning != "helper_missing"
                ]
                result.message = ensured.message or "Connection ready."

    if result.ok:
        connection.last_used_at = datetime.now(timezone.utc)
        if ensured is not None and not ensured.ok:
            connection.last_error = (
                f"{ensured.code}: {ensured.message}"
            )[:1000]
        else:
            connection.last_error = None
    else:
        safe_message = (result.message or result.code or "connection test failed")[:900]
        connection.last_error = f"{result.code}: {safe_message}"[:1000]

    await db.commit()
    await db.refresh(connection)
    return result


# ---------------------------------------------------------------------------
# Session binding
# ---------------------------------------------------------------------------


async def workspace_tool_id(
    db: AsyncSession, connection_id: str
) -> str | None:
    result = await db.execute(
        select(WorkspaceConnection.tool_id).where(
            WorkspaceConnection.id == connection_id
        )
    )
    return result.scalar_one_or_none()


async def _remove_tool_activation(
    db: AsyncSession, session_id: str, connection_id: str
) -> None:
    tool_id = await workspace_tool_id(db, connection_id)
    if tool_id:
        await db.execute(
            delete(SessionActiveTool).where(
                SessionActiveTool.session_id == session_id,
                SessionActiveTool.tool_id == tool_id,
            )
        )


async def bind_session_workspace(
    db: AsyncSession,
    user: User,
    session_id: str,
    connection: WorkspaceConnection,
    *,
    workspace_path: str | None | Any = _UNSET,
    workspace_access: str | None | Any = _UNSET,
) -> Session:
    """Bind one connection to a permanent session and apply its access level.

    Issue #711 — the access level and directory belong to the session.  A
    switch to a different connection starts from ``ask`` / no directory before
    the supplied values are applied, so a path from the old root or a level
    above the new ceiling cannot carry over.
    """

    result = await db.execute(
        select(Session).where(
            Session.id == session_id,
            Session.user_id == user.id,
            Session.tenant_id == user.tenant_id,
        )
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise NotFoundError("Session not found")
    if session.is_temporary:
        raise ValidationError("Workspace binding is not supported for temporary sessions")

    lease = await run_registry.get_run(session_id)
    if lease is not None:
        raise ConflictError(
            "Cannot change the workspace while this conversation is running",
            extra={"code": "session_running", "run_id": lease.run_id},
        )

    if not connection.enabled:
        raise ValidationError("This workspace connection is disabled")
    if await get_credential(db, user, connection) is None:
        raise ValidationError("Add your SSH key for this workspace before using it")

    access = None
    if workspace_access is not _UNSET:
        access = clean_session_access(workspace_access)
        assert_access_within_cap(access, connection)
    path = None
    if workspace_path is not _UNSET:
        path = clean_workspace_path(workspace_path)

    switching = bool(
        session.workspace_connection_id
        and session.workspace_connection_id != connection.id
    )
    if switching:
        await _remove_tool_activation(
            db, session.id, session.workspace_connection_id
        )

    tool = await ensure_connection_tool(db, connection)
    session.workspace_connection_id = connection.id
    if workspace_path is not _UNSET:
        session.workspace_path = path
    elif switching:
        session.workspace_path = None
    if workspace_access is not _UNSET:
        session.workspace_access = access
    elif switching:
        session.workspace_access = SESSION_ACCESS_ASK

    existing = await db.execute(
        select(SessionActiveTool).where(
            SessionActiveTool.session_id == session.id,
            SessionActiveTool.tool_id == tool.id,
        )
    )
    if existing.scalar_one_or_none() is None:
        db.add(SessionActiveTool(session_id=session.id, tool_id=tool.id))

    await db.commit()
    await db.refresh(session)
    return session


async def unbind_session_workspace(
    db: AsyncSession, user: User, session_id: str
) -> Session:
    result = await db.execute(
        select(Session).where(
            Session.id == session_id,
            Session.user_id == user.id,
            Session.tenant_id == user.tenant_id,
        )
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise NotFoundError("Session not found")
    if session.is_temporary:
        raise ValidationError("Workspace binding is not supported for temporary sessions")

    lease = await run_registry.get_run(session_id)
    if lease is not None:
        raise ConflictError(
            "Cannot change the workspace while this conversation is running",
            extra={"code": "session_running", "run_id": lease.run_id},
        )

    if session.workspace_connection_id:
        await _remove_tool_activation(
            db, session.id, session.workspace_connection_id
        )
    session.workspace_connection_id = None
    # Issue #711 — the directory was relative to the root that just went away
    # and the level was chosen for that connection.
    session.workspace_path = None
    session.workspace_access = SESSION_ACCESS_ASK
    await db.commit()
    await db.refresh(session)
    return session


async def unbind_user_sessions_for_connection(
    db: AsyncSession, connection_id: str, user_id: str
) -> None:
    """Clear this user's bindings to a connection (e.g. key deleted)."""

    result = await db.execute(
        select(Session).where(
            Session.workspace_connection_id == connection_id,
            Session.user_id == user_id,
        )
    )
    sessions = list(result.scalars().all())
    tool_id = await workspace_tool_id(db, connection_id)
    for session in sessions:
        try:
            lease = await run_registry.get_run(session.id)
            if lease is not None:
                await run_registry.request_run_cancel(session.id, lease.run_id)
        except Exception:  # noqa: BLE001 - Redis outage must not block cleanup
            logger.debug(
                "Could not cancel run for session %s during workspace cleanup",
                session.id,
            )
        session.workspace_connection_id = None
        # Issue #711 — the directory and level belonged to the connection.
        session.workspace_path = None
        session.workspace_access = SESSION_ACCESS_ASK
        if tool_id:
            await db.execute(
                delete(SessionActiveTool).where(
                    SessionActiveTool.session_id == session.id,
                    SessionActiveTool.tool_id == tool_id,
                )
            )

    # Temporary sessions live only in Redis; update each bound blob.
    try:
        redis = await get_redis()
        scanned = 0
        async for key in redis.scan_iter(match=f"{TEMP_SESSION_PREFIX}*", count=200):
            if key.endswith(":messages"):
                continue
            scanned += 1
            if scanned > TEMP_SCAN_LIMIT:
                break
            raw = await redis.get(key)
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if (
                data.get("workspace_connection_id") == connection_id
                and data.get("user_id") == user_id
            ):
                session_id = data.get("id") or key[len(TEMP_SESSION_PREFIX):]
                await run_registry.request_run_cancel(session_id)
                data["workspace_connection_id"] = None
                data["workspace_name"] = None
                data["workspace_path"] = None
                data["workspace_access"] = SESSION_ACCESS_ASK
                if tool_id:
                    data["active_tool_ids"] = [
                        tid
                        for tid in (data.get("active_tool_ids") or [])
                        if tid != tool_id
                    ]
                await store_temp_session(session_id, data)
    except Exception:  # noqa: BLE001 - Redis best-effort cleanup
        logger.debug("Failed to clear temporary workspace bindings", exc_info=False)

    await db.commit()
