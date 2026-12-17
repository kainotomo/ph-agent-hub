# =============================================================================
# PH Agent Hub — Remote Workspace Command Approvals (Issue #694)
# =============================================================================
# Durable lifecycle for the approval request created when the helper refuses a
# destructive command.  One row per command:
#
#   pending --approve--> approved --execute--> consumed
#      |                    |
#      +--deny--> denied    +--token expiry--> expired
#      +--cancel--> cancelled
#      +--timeout--> expired
#      +--resume failure--> failed
#
# Every terminal decision writes exactly one workspace.exec audit row and
# resolves the paused chat_runs row so a reload cannot show a stale
# "awaiting approval" banner.
# =============================================================================

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..db.orm.chat_run_approvals import ChatRunApproval
from ..db.orm.users import User
from . import run_record, workspace_audit

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_CONSUMED = "consumed"
STATUS_DENIED = "denied"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

_OPEN_STATUSES = (STATUS_PENDING, STATUS_APPROVED)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


#: The encrypted TEXT column must stay below MySQL's 65,535-byte limit after
#: Fernet/base64 expansion; 40,000 plaintext bytes leaves enough headroom.
_MAX_DIFF_BYTES = 40_000


def _cap_diff(text: str | None) -> tuple[str | None, bool]:
    if not text:
        return None, False
    raw = str(text).encode("utf-8")
    if len(raw) <= _MAX_DIFF_BYTES:
        return str(text), False
    # Cut on a rune boundary; a partial UTF-8 sequence must never be stored.
    cut = raw[:_MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
    return cut, True


def connection_snapshot(approval: ChatRunApproval) -> dict[str, Any]:
    return {
        "id": approval.connection_id,
        "name": approval.connection_name,
        "host": approval.connection_host,
        "root_path": approval.root_path,
    }


def _approved_by(approval: ChatRunApproval) -> dict[str, Any] | None:
    if not approval.decided_by_user_id:
        return None
    return {
        "user_id": approval.decided_by_user_id,
        "email": approval.decided_by_email,
        "name": approval.decided_by_name,
    }


def display_payload(approval: ChatRunApproval) -> dict[str, Any]:
    """Sanitised view for the UI/SSE.  Never exposes env values or exact args."""

    return {
        "request_id": approval.id,
        "run_id": approval.run_id,
        "session_id": approval.session_id,
        "tool_name": approval.tool_name,
        "remote_tool": approval.remote_tool,
        "command": approval.command,
        "cwd": approval.cwd,
        "workspace": connection_snapshot(approval),
        "policy": approval.policy or [],
        "env_keys": approval.env_keys or [],
        "created_at": (
            _aware(approval.created_at).isoformat() if approval.created_at else None
        ),
        "expires_at": (
            _aware(approval.expires_at).isoformat() if approval.expires_at else None
        ),
        # Issue #695 — reviewed file change.  The diff is a bounded preview;
        # the exact content stays in the helper's plan file.
        "plan_id": approval.plan_id,
        "path": approval.path,
        "operation": approval.operation,
        "diff": approval.diff,
        "diff_truncated": bool(approval.diff_truncated),
        "additions": approval.additions,
        "deletions": approval.deletions,
    }


# ---------------------------------------------------------------------------
# Create / read
# ---------------------------------------------------------------------------


async def create_pending(
    db: AsyncSession,
    *,
    request_id: str | None = None,
    tenant_id: str,
    session_id: str,
    run_id: str,
    user_id: str,
    connection: dict[str, Any],
    tool_name: str,
    remote_tool: str,
    tool_call_id: str,
    arguments: dict[str, Any],
    command: str,
    cwd: str | None,
    command_hash: str,
    policy: list[dict[str, Any]] | None,
    env_keys: list[str] | None,
    context_excerpt: str | None,
    ttl_seconds: int | None = None,
    plan_id: str | None = None,
    plan_sha256: str | None = None,
    expected_sha256: str | None = None,
    path: str | None = None,
    operation: str | None = None,
    diff_text: str | None = None,
    diff_truncated: bool = False,
    additions: int | None = None,
    deletions: int | None = None,
) -> ChatRunApproval:
    """Persist one pending approval request and return the row."""

    ttl = int(ttl_seconds or settings.WORKSPACE_APPROVAL_TTL_SECONDS)
    if ttl <= 0:
        ttl = 900
    now = _now()
    capped_diff, diff_was_capped = _cap_diff(diff_text)
    approval = ChatRunApproval(
        id=str(request_id) if request_id else str(uuid.uuid4()),
        tenant_id=str(tenant_id),
        session_id=str(session_id),
        run_id=str(run_id),
        user_id=str(user_id),
        connection_id=str(connection.get("id") or ""),
        connection_name=str(connection.get("name") or "")[:255],
        connection_host=str(connection.get("host") or "")[:255],
        root_path=str(connection.get("root_path") or "")[:1024],
        tool_name=str(tool_name)[:128],
        remote_tool=str(remote_tool)[:32],
        tool_call_id=str(tool_call_id)[:64],
        plan_id=(str(plan_id)[:32] if plan_id else None),
        plan_sha256=(str(plan_sha256)[:64] if plan_sha256 else None),
        expected_sha256=(str(expected_sha256)[:64] if expected_sha256 else None),
        path=(str(path)[:1024] if path else None),
        operation=(str(operation)[:16] if operation else None),
        diff=capped_diff,
        diff_truncated=bool(diff_truncated or diff_was_capped),
        additions=additions,
        deletions=deletions,
        arguments_encrypted=json.dumps(
            arguments, separators=(",", ":"), ensure_ascii=False, default=str
        ),
        command=str(command)[: max(int(settings.WORKSPACE_AUDIT_COMMAND_MAX_CHARS), 1)],
        cwd=(str(cwd)[:1024] if cwd else None),
        command_hash=str(command_hash),
        policy=list(policy or []),
        env_keys=list(env_keys or []),
        status=STATUS_PENDING,
        context_excerpt=(str(context_excerpt)[:4000] if context_excerpt else None),
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(approval)
    await db.commit()
    await db.refresh(approval)
    logger.info(
        "Created workspace approval request %s for session %s (run=%s, tool=%s)",
        approval.id,
        session_id,
        run_id,
        remote_tool,
    )
    return approval


async def get_pending_for_session(
    db: AsyncSession,
    *,
    session_id: str,
    user_id: str,
) -> list[ChatRunApproval]:
    result = await db.execute(
        select(ChatRunApproval)
        .where(
            ChatRunApproval.session_id == session_id,
            ChatRunApproval.user_id == user_id,
            ChatRunApproval.status == STATUS_PENDING,
        )
        .order_by(ChatRunApproval.created_at.asc())
    )
    return list(result.scalars().all())


async def get_by_request_id(
    db: AsyncSession,
    request_id: str,
) -> ChatRunApproval | None:
    result = await db.execute(
        select(ChatRunApproval).where(ChatRunApproval.id == request_id)
    )
    return result.scalar_one_or_none()


async def _lock_by_request_id(
    db: AsyncSession,
    request_id: str,
) -> ChatRunApproval | None:
    result = await db.execute(
        select(ChatRunApproval)
        .where(ChatRunApproval.id == request_id)
        .with_for_update()
    )
    return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


def _is_expired(approval: ChatRunApproval, now: datetime | None = None) -> bool:
    expires = _aware(approval.expires_at)
    return bool(expires and expires <= (now or _now()))


async def approve(
    db: AsyncSession,
    *,
    request_id: str,
    user: User,
    resume_run_id: str,
    token_id: str,
    token_expires_at: datetime,
) -> ChatRunApproval:
    """Conditionally mark a pending request approved for *resume_run_id*."""

    from ..core.exceptions import ConflictError, NotFoundError, ValidationError

    approval = await _lock_by_request_id(db, request_id)
    if approval is None:
        raise NotFoundError("Approval request not found")
    if approval.status != STATUS_PENDING:
        raise ConflictError(
            "This approval request has already been decided",
            extra={"code": "approval_already_decided"},
        )
    if _is_expired(approval):
        raise ValidationError("The approval request has expired")
    if approval.user_id != user.id:
        raise NotFoundError("Approval request not found")

    approval.status = STATUS_APPROVED
    approval.decided_by_user_id = user.id
    approval.decided_by_email = getattr(user, "email", None)
    approval.decided_by_name = getattr(user, "display_name", None)
    approval.decided_at = _now()
    approval.token_id = token_id
    approval.token_expires_at = token_expires_at
    approval.resume_run_id = str(resume_run_id)
    await db.commit()
    await db.refresh(approval)
    logger.info(
        "Approved workspace request %s by user %s for run %s",
        request_id,
        user.id,
        resume_run_id,
    )
    return approval


async def _audit_decision(
    approval: ChatRunApproval,
    *,
    actor_user_id: str | None,
    result: str,
    error_code: str | None = None,
    approved_by_user_id: str | None = None,
    approved_by_email: str | None = None,
    approved_by_name: str | None = None,
    token_id: str | None = None,
) -> None:
    """Write the one terminal audit row for a command or reviewed change."""

    if approval.plan_id:
        await workspace_audit.record_write(
            actor_user_id=actor_user_id,
            tenant_id=approval.tenant_id,
            session_id=approval.session_id,
            run_id=approval.run_id,
            connection=connection_snapshot(approval),
            path=approval.path,
            bytes_written=None,
            mode=None,
            sha256=None,
            result=result,
            error_code=error_code,
            tool=approval.tool_name,
            operation=approval.operation,
            before_sha256=approval.expected_sha256,
            after_sha256=None,
            additions=approval.additions,
            deletions=approval.deletions,
            approved_by_user_id=approved_by_user_id,
            approved_by_email=approved_by_email,
            approved_by_name=approved_by_name,
            approval_id=approval.id,
            token_id=token_id,
        )
        return
    await workspace_audit.record_command(
        actor_user_id=actor_user_id,
        tenant_id=approval.tenant_id,
        session_id=approval.session_id,
        run_id=approval.run_id,
        connection=connection_snapshot(approval),
        tool_name=approval.tool_name,
        remote_tool=approval.remote_tool,
        command=approval.command,
        cwd=approval.cwd,
        result=result,
        error_code=error_code,
        approved_by_user_id=approved_by_user_id,
        approved_by_email=approved_by_email,
        approved_by_name=approved_by_name,
        approval_id=approval.id,
        token_id=token_id,
    )


async def deny(
    db: AsyncSession,
    *,
    request_id: str,
    user: User,
    reason: str | None = None,
) -> ChatRunApproval:
    """Conditionally deny a pending request, audit it and settle the run."""

    from ..core.exceptions import ConflictError, NotFoundError, ValidationError

    approval = await _lock_by_request_id(db, request_id)
    if approval is None:
        raise NotFoundError("Approval request not found")
    if approval.status != STATUS_PENDING:
        raise ConflictError(
            "This approval request has already been decided",
            extra={"code": "approval_already_decided"},
        )
    if _is_expired(approval):
        raise ValidationError("The approval request has expired")
    if approval.user_id != user.id:
        raise NotFoundError("Approval request not found")

    approval.status = STATUS_DENIED
    approval.decided_by_user_id = user.id
    approval.decided_by_email = getattr(user, "email", None)
    approval.decided_by_name = getattr(user, "display_name", None)
    approval.decided_at = _now()
    approval.error_code = "approval_denied"
    await db.commit()
    await db.refresh(approval)

    await _audit_decision(
        approval,
        actor_user_id=user.id,
        result="rejected" if approval.plan_id else "denied",
        error_code="approval_denied",
        approved_by_user_id=user.id,
        approved_by_email=getattr(user, "email", None),
        approved_by_name=getattr(user, "display_name", None),
    )
    await run_record.resolve_paused_run(
        run_id=approval.run_id,
        outcome="cancelled",
        error_code="approval_denied",
        error_message=reason or "The command was denied by the user.",
    )
    logger.info(
        "Denied workspace request %s by user %s (reason=%s)",
        request_id,
        user.id,
        (reason or "")[:120],
    )
    return approval


async def _end_lock_probe(db: AsyncSession) -> None:
    """End the caller's transaction after a lock probe matched nothing.

    Issue #755 — a ``SELECT ... FOR UPDATE`` that matches no row leaves InnoDB
    gap locks on the table until the transaction ends.  The caller is often a
    request session held open for a whole SSE stream, which made the workspace
    gate's ``INSERT`` (separate session) wait ``innodb_lock_wait_timeout`` and
    fail with 1205.  Committing drops those locks immediately.
    """

    if db.in_transaction():
        await db.commit()


async def cancel_pending(
    db: AsyncSession,
    *,
    actor_user_id: str,
    tenant_id: str | None = None,
    session_id: str | None = None,
    connection_id: str | None = None,
    user_id: str | None = None,
    reason: str = "approval_cancelled",
) -> int:
    """Cancel every matching pending request; audit each one.

    Used when the user cancels a paused run, sends a new message, or disables/
    deletes a connection or key.  Returns the number cancelled.

    Issue #755 — the candidate probe runs **without** ``FOR UPDATE`` and only
    the matching rows are locked.  A no-match ``SELECT ... FOR UPDATE`` still
    leaves InnoDB gap locks on ``chat_run_approvals`` until the transaction
    ends, and the caller is typically the request session, which stays open
    for the whole SSE stream: the workspace gate's own ``INSERT`` from a
    separate session then blocked for ``innodb_lock_wait_timeout`` and failed
    with 1205.  This function may therefore commit the caller's transaction
    when the probe (or the locked re-select) matched nothing.
    """

    conditions = [ChatRunApproval.status == STATUS_PENDING]
    if session_id is not None:
        conditions.append(ChatRunApproval.session_id == session_id)
    if connection_id is not None:
        conditions.append(ChatRunApproval.connection_id == connection_id)
    if user_id is not None:
        conditions.append(ChatRunApproval.user_id == user_id)
    if tenant_id is not None:
        conditions.append(ChatRunApproval.tenant_id == tenant_id)

    probe = await db.execute(select(ChatRunApproval.id).where(*conditions))
    candidate_ids = list(probe.scalars().all())
    if not candidate_ids:
        await _end_lock_probe(db)
        return 0

    result = await db.execute(
        select(ChatRunApproval)
        .where(*conditions, ChatRunApproval.id.in_(candidate_ids))
        .with_for_update()
        # The probe loaded these rows into the identity map; refresh them so a
        # concurrently decided row is seen as it is now.
        .execution_options(populate_existing=True)
    )
    approvals = list(result.scalars().all())
    if not approvals:
        await _end_lock_probe(db)
        return 0

    now = _now()
    for approval in approvals:
        approval.status = STATUS_CANCELLED
        approval.decided_by_user_id = actor_user_id
        approval.decided_at = now
        approval.error_code = reason
    await db.commit()

    for approval in approvals:
        await _audit_decision(
            approval,
            actor_user_id=actor_user_id,
            result="cancelled",
            error_code=reason,
        )
        await run_record.resolve_paused_run(
            run_id=approval.run_id,
            outcome="cancelled",
            error_code=reason,
            error_message="The approval request was cancelled before a decision.",
        )
    logger.info("Cancelled %d workspace approval request(s)", len(approvals))
    return len(approvals)


def _should_expire(approval: ChatRunApproval, now: datetime) -> bool:
    if approval.status == STATUS_PENDING:
        expires = _aware(approval.expires_at)
        return not (expires is None or expires > now)
    if approval.status == STATUS_APPROVED:
        token_expires = _aware(approval.token_expires_at)
        if approval.consumed_at is not None:
            return False
        return not (token_expires is None or token_expires > now)
    return False  # pragma: no cover - defensive


async def expire_stale(db: AsyncSession) -> int:
    """Expire pending requests and unused approved tokens; audit each.

    Issue #755 — the probe is lock-free; only the rows that actually expire
    are locked, so an empty sweep leaves no InnoDB gap lock behind.
    """

    now = _now()
    result = await db.execute(
        select(ChatRunApproval).where(ChatRunApproval.status.in_(_OPEN_STATUSES))
    )
    expiring_ids = [
        approval.id
        for approval in result.scalars().all()
        if _should_expire(approval, now)
    ]
    if not expiring_ids:
        await _end_lock_probe(db)
        return 0

    locked = await db.execute(
        select(ChatRunApproval)
        .where(
            ChatRunApproval.id.in_(expiring_ids),
            ChatRunApproval.status.in_(_OPEN_STATUSES),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    expired: list[ChatRunApproval] = []
    for approval in locked.scalars().all():
        if not _should_expire(approval, now):
            continue
        approval.status = STATUS_EXPIRED
        approval.error_code = "approval_expired"
        approval.decided_at = now
        expired.append(approval)

    if not expired:
        await _end_lock_probe(db)
        return 0
    await db.commit()

    for approval in expired:
        await _audit_decision(
            approval,
            actor_user_id=approval.user_id,
            result="expired",
            error_code="approval_expired",
            approved_by_user_id=approval.decided_by_user_id,
            approved_by_email=approval.decided_by_email,
            approved_by_name=approval.decided_by_name,
            token_id=approval.token_id,
        )
        await run_record.resolve_paused_run(
            run_id=approval.run_id,
            outcome="failed",
            error_code="approval_expired",
            error_message=(
                "The approval request expired before a decision."
                if approval.token_id is None
                else "The approval token expired before the command ran."
            ),
        )
    logger.info("Expired %d workspace approval request(s)", len(expired))
    return len(expired)


async def mark_consumed(
    db: AsyncSession,
    *,
    request_id: str,
) -> None:
    approval = await _lock_by_request_id(db, request_id)
    if approval is None:
        await _end_lock_probe(db)
        return
    approval.status = STATUS_CONSUMED
    approval.consumed_at = _now()
    await db.commit()


async def mark_failed(
    db: AsyncSession,
    *,
    request_id: str,
    error_code: str,
) -> None:
    approval = await _lock_by_request_id(db, request_id)
    if approval is None:
        await _end_lock_probe(db)
        return
    approval.status = STATUS_FAILED
    approval.error_code = str(error_code)[:64]
    approval.consumed_at = _now()
    await db.commit()


# ---------------------------------------------------------------------------
# Resume grant
# ---------------------------------------------------------------------------


def to_resume_grant(
    approval: ChatRunApproval,
    *,
    token: str,
) -> dict[str, Any]:
    """Build the plain dict handed to the resume background task."""

    try:
        arguments = json.loads(approval.arguments_encrypted or "{}")
    except (TypeError, ValueError):
        arguments = {}
    return {
        "request_id": approval.id,
        "tenant_id": approval.tenant_id,
        "session_id": approval.session_id,
        "paused_run_id": approval.run_id,
        "resume_run_id": approval.resume_run_id,
        "user_id": approval.user_id,
        "connection": connection_snapshot(approval),
        "tool_name": approval.tool_name,
        "remote_tool": approval.remote_tool,
        "resume_tool": "apply_plan" if approval.plan_id else approval.remote_tool,
        "tool_call_id": approval.tool_call_id,
        "arguments": arguments,
        "plan_id": approval.plan_id,
        "plan_sha256": approval.plan_sha256,
        "expected_sha256": approval.expected_sha256,
        "path": approval.path,
        "operation": approval.operation,
        "additions": approval.additions,
        "deletions": approval.deletions,
        "command": approval.command,
        "cwd": approval.cwd,
        "command_hash": approval.command_hash,
        "token": token,
        "token_id": approval.token_id,
        "approved_by": _approved_by(approval),
        "context_excerpt": approval.context_excerpt,
    }


async def delete_for_session(db: AsyncSession, session_id: str) -> int:
    """Remove any remaining approval rows for a deleted session.

    A pending request is cancelled/audited by the caller first; this is the
    final cleanup so a deleted conversation leaves no orphaned approval row.
    """

    result = await db.execute(
        delete(ChatRunApproval).where(ChatRunApproval.session_id == session_id)
    )
    await db.commit()
    return int(getattr(result, "rowcount", 0) or 0)
