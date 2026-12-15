# =============================================================================
# PH Agent Hub — Remote Workspace Audit Writer (Issue #694)
# =============================================================================
# Writes exactly one audit row per remote command/tool invocation:
#
#   workspace.exec  — exec / run_start / denied / cancelled / expired / failed
#   workspace.write — write_file
#
# and one row per automatic helper install/update (Issue #697):
#
#   workspace.helper_installed      — installed or updated
#   workspace.helper_install_failed — missing artifact, denied, verify failure
#
# Payload rules (documented in docs/remote-workspaces.md):
#   * never the SSH key, passphrase, environment VALUES, file content or
#     command-output body;
#   * the command is capped at WORKSPACE_AUDIT_COMMAND_MAX_CHARS;
#   * the actor is resolved through audit_service.resolve_audit_actor, the
#     same User table used by every other audit write (no parallel auth path).
#
# Audit failures are logged and never change the tool result.
# =============================================================================

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from ..core.config import settings
from . import audit_service

logger = logging.getLogger(__name__)

ACTION_EXEC = "workspace.exec"
ACTION_WRITE = "workspace.write"
#: Issue #697 — automatic helper install/update outcomes.
ACTION_HELPER_INSTALLED = "workspace.helper_installed"
ACTION_HELPER_INSTALL_FAILED = "workspace.helper_install_failed"
TARGET_TYPE = "workspace_connection"
#: Issue #721 — the free-text failure detail an audit payload may carry.
_ERROR_DETAIL_MAX_CHARS = 300


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connection_snapshot(connection: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return only non-secret connection identity fields."""

    if not connection:
        return None
    snapshot: dict[str, Any] = {
        "id": str(connection.get("id") or ""),
        "name": connection.get("name"),
        "host": connection.get("host"),
        "root_path": connection.get("root_path"),
    }
    # Issue #711 — the session-level authority that allowed the action and the
    # directory it was confined to.
    snapshot["access"] = connection.get("access")
    snapshot["workspace_path"] = connection.get("workspace_path")
    return snapshot


def _cap_command(command: str | None) -> tuple[str | None, bool, str | None]:
    if not command:
        return None, False, None
    text = str(command)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    limit = max(int(settings.WORKSPACE_AUDIT_COMMAND_MAX_CHARS), 1)
    if len(text) <= limit:
        return text, False, digest
    return text[:limit], True, digest


def _approved_by(
    user_id: str | None,
    email: str | None,
    name: str | None,
) -> dict[str, Any] | None:
    if not user_id:
        return None
    return {"user_id": str(user_id), "email": email, "name": name}


async def _write(
    *,
    actor_user_id: str | None,
    tenant_id: str | None,
    action: str,
    target_id: str | None,
    payload: dict[str, Any],
) -> bool:
    if not actor_user_id:
        logger.warning(
            "Skipping %s audit row: no actor user id (target=%s)", action, target_id
        )
        return False
    try:
        from ..db.base import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            actor = await audit_service.resolve_audit_actor(db, actor_user_id)
            if actor is None:
                logger.warning(
                    "Skipping %s audit row: actor %s no longer exists",
                    action,
                    actor_user_id,
                )
                return False
            await audit_service.write_audit_log(
                db,
                actor=actor,
                action=action,
                target_type=TARGET_TYPE,
                target_id=target_id,
                payload=payload,
                tenant_id=tenant_id or actor.tenant_id,
            )
        return True
    except Exception:  # noqa: BLE001 - audit failure must not change tool result
        logger.exception(
            "Failed to write %s audit row (target=%s)", action, target_id
        )
        return False


async def record_command(
    *,
    actor_user_id: str | None,
    tenant_id: str | None,
    session_id: str,
    run_id: str | None,
    connection: dict[str, Any] | None,
    tool_name: str,
    remote_tool: str,
    command: str | None,
    cwd: str | None,
    result: str,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    cancelled: bool = False,
    timed_out: bool = False,
    error_code: str | None = None,
    error_detail: str | None = None,
    output_bytes: int | None = None,
    truncated: bool = False,
    approved_by_user_id: str | None = None,
    approved_by_email: str | None = None,
    approved_by_name: str | None = None,
    approval_id: str | None = None,
    token_id: str | None = None,
) -> bool:
    """Write the one ``workspace.exec`` row for a command outcome."""

    capped, command_truncated, command_sha256 = _cap_command(command)
    payload: dict[str, Any] = {
        "session_id": session_id,
        "run_id": run_id,
        "connection": _connection_snapshot(connection),
        "tool": tool_name,
        "remote_tool": remote_tool,
        "command": capped,
        "cwd": cwd,
        "result": result,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "cancelled": bool(cancelled),
        "timed_out": bool(timed_out),
        "error_code": error_code,
        # Issue #721 — the underlying exception class/message, when a
        # gate failure has one.  Absent (never null) on ordinary rows.
        **({"error_detail": str(error_detail)[:_ERROR_DETAIL_MAX_CHARS]}
           if error_detail else {}),
        "output_bytes": output_bytes,
        "truncated": bool(truncated),
        "approved_by": _approved_by(
            approved_by_user_id, approved_by_email, approved_by_name
        ),
        "approval_id": approval_id,
        "token_id": token_id,
        "command_truncated": command_truncated,
        "command_sha256": command_sha256,
        "recorded_at": _utcnow_iso(),
    }
    return await _write(
        actor_user_id=approved_by_user_id or actor_user_id,
        tenant_id=tenant_id,
        action=ACTION_EXEC,
        target_id=(connection or {}).get("id"),
        payload=payload,
    )


async def record_write(
    *,
    actor_user_id: str | None,
    tenant_id: str | None,
    session_id: str,
    run_id: str | None,
    connection: dict[str, Any] | None,
    path: str | None,
    bytes_written: int | None,
    mode: str | None,
    sha256: str | None,
    result: str,
    error_code: str | None = None,
    error_detail: str | None = None,
    tool: str = "workspace_write_file",
    operation: str | None = None,
    before_sha256: str | None = None,
    after_sha256: str | None = None,
    additions: int | None = None,
    deletions: int | None = None,
    approved_by_user_id: str | None = None,
    approved_by_email: str | None = None,
    approved_by_name: str | None = None,
    approval_id: str | None = None,
    token_id: str | None = None,
) -> bool:
    """Write the one ``workspace.write`` row for a file mutation outcome."""

    payload: dict[str, Any] = {
        "session_id": session_id,
        "run_id": run_id,
        "connection": _connection_snapshot(connection),
        "tool": tool,
        "path": path,
        "operation": operation,
        "bytes_written": bytes_written,
        "mode": mode,
        "sha256": sha256,
        "before_sha256": before_sha256,
        "after_sha256": after_sha256,
        "additions": additions,
        "deletions": deletions,
        "result": result,
        "error_code": error_code,
        # Issue #721 — the underlying exception class/message, when a
        # gate failure has one.  Absent (never null) on ordinary rows.
        **({"error_detail": str(error_detail)[:_ERROR_DETAIL_MAX_CHARS]}
           if error_detail else {}),
        "approved_by": _approved_by(
            approved_by_user_id, approved_by_email, approved_by_name
        ),
        "approval_id": approval_id,
        "token_id": token_id,
        "recorded_at": _utcnow_iso(),
    }
    return await _write(
        actor_user_id=approved_by_user_id or actor_user_id,
        tenant_id=tenant_id,
        action=ACTION_WRITE,
        target_id=(connection or {}).get("id"),
        payload=payload,
    )
