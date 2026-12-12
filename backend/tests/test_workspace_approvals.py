"""Service tests for durable chat-run approvals (Issue #694)."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from src.core.exceptions import ConflictError
from src.db.orm.chat_run_approvals import ChatRunApproval
from src.db.orm.workspace_connections import WorkspaceConnection
from src.services import workspace_approvals

pytestmark = [pytest.mark.integration]


async def _connection(db_session, tenant, user) -> WorkspaceConnection:
    connection = WorkspaceConnection(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        owner_user_id=user.id,
        name="Dev box",
        host="dev.example.com",
        port=2222,
        ssh_user="dev",
        root_path="/srv/app",
        enabled=True,
    )
    db_session.add(connection)
    await db_session.flush()
    return connection


async def _pending(db_session, tenant, user, session, connection, **overrides):
    tool_name = overrides.pop("tool_name", "workspace_exec")
    remote_tool = overrides.pop("remote_tool", "exec")
    approval = await workspace_approvals.create_pending(
        db_session,
        tenant_id=tenant.id,
        session_id=session.id,
        run_id=str(uuid.uuid4()),
        user_id=user.id,
        connection={
            "id": connection.id,
            "name": connection.name,
            "host": connection.host,
            "root_path": connection.root_path,
        },
        tool_name=tool_name,
        remote_tool=remote_tool,
        tool_call_id=str(uuid.uuid4()),
        arguments={"command": "rm -rf build", "cwd": "", "env": {}, "timeout_seconds": 0},
        command="rm -rf build",
        cwd=None,
        command_hash="a" * 64,
        policy=[{"rule": "rm", "match": "rm"}],
        env_keys=[],
        context_excerpt="clean the build",
        **overrides,
    )
    return approval


async def test_create_and_display_never_exposes_arguments(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    display = workspace_approvals.display_payload(approval)
    assert display["request_id"] == approval.id
    assert display["command"] == "rm -rf build"
    assert display["workspace"]["id"] == connection.id
    assert "arguments" not in display
    assert '"env":' not in json.dumps(display)

    stored = json.loads(approval.arguments_encrypted)
    assert stored["command"] == "rm -rf build"


async def test_deny_marks_and_audits(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    with patch.object(
        workspace_approvals.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_approvals.run_record,
        "resolve_paused_run",
        AsyncMock(return_value=True),
    ) as resolve:
        denied = await workspace_approvals.deny(
            db_session, request_id=approval.id, user=test_user, reason="nope"
        )
    assert denied.status == "denied"
    assert denied.decided_by_user_id == test_user.id
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "denied"
    resolve.assert_awaited_once()
    assert resolve.await_args.kwargs["outcome"] == "cancelled"


async def test_double_decision_is_conflict(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    with patch.object(
        workspace_approvals.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ), patch.object(
        workspace_approvals.run_record,
        "resolve_paused_run",
        AsyncMock(return_value=True),
    ):
        await workspace_approvals.deny(
            db_session, request_id=approval.id, user=test_user
        )
        with pytest.raises(ConflictError):
            await workspace_approvals.deny(
                db_session, request_id=approval.id, user=test_user
            )


async def test_approve_binds_resume_run_and_token(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    approved = await workspace_approvals.approve(
        db_session,
        request_id=approval.id,
        user=test_user,
        resume_run_id="resume-run-1",
        token_id="token-1",
        token_expires_at=expires,
    )
    assert approved.status == "approved"
    assert approved.resume_run_id == "resume-run-1"
    assert approved.token_id == "token-1"
    assert approved.decided_by_user_id == test_user.id

    grant = workspace_approvals.to_resume_grant(approved, token="phub1.x.y")
    assert grant["token"] == "phub1.x.y"
    assert grant["arguments"]["command"] == "rm -rf build"
    assert grant["approved_by"]["user_id"] == test_user.id
    assert grant["resume_run_id"] == "resume-run-1"


async def test_cancel_pending_audits_and_cancels(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    with patch.object(
        workspace_approvals.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_approvals.run_record,
        "resolve_paused_run",
        AsyncMock(return_value=True),
    ):
        count = await workspace_approvals.cancel_pending(
            db_session,
            actor_user_id=test_user.id,
            tenant_id=test_tenant.id,
            session_id=test_session.id,
            reason="approval_cancelled",
        )
    assert count == 1
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "cancelled"
    row = await db_session.get(ChatRunApproval, approval.id)
    assert row.status == "cancelled"


async def test_expire_stale_marks_and_audits(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    approval.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await db_session.flush()

    with patch.object(
        workspace_approvals.workspace_audit,
        "record_command",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_approvals.run_record,
        "resolve_paused_run",
        AsyncMock(return_value=True),
    ) as resolve:
        count = await workspace_approvals.expire_stale(db_session)
    assert count == 1
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "expired"
    resolve.assert_awaited_once()
    assert resolve.await_args.kwargs["error_code"] == "approval_expired"
    result = await db_session.execute(
        select(ChatRunApproval).where(ChatRunApproval.id == approval.id)
    )
    assert result.scalar_one().status == "expired"


async def test_deny_write_audits_workspace_write(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await workspace_approvals.create_pending(
        db_session,
        tenant_id=test_tenant.id,
        session_id=test_session.id,
        run_id=str(uuid.uuid4()),
        user_id=test_user.id,
        connection={
            "id": connection.id,
            "name": connection.name,
            "host": connection.host,
            "root_path": connection.root_path,
        },
        tool_name="workspace_write_file",
        remote_tool="write_file",
        tool_call_id=str(uuid.uuid4()),
        arguments={"plan_id": "0" * 32, "path": "src/a.py"},
        command="write_file src/a.py (+1/-1)",
        cwd=None,
        command_hash="b" * 64,
        policy=[{"rule": "review_mode", "match": "destructive"}],
        env_keys=[],
        context_excerpt="edit the file",
        plan_id="0" * 32,
        plan_sha256="c" * 64,
        expected_sha256="d" * 64,
        path="src/a.py",
        operation="update",
        diff_text="--- a/src/a.py\n+++ b/src/a.py\n",
        additions=1,
        deletions=1,
    )
    with patch.object(
        workspace_approvals.workspace_audit,
        "record_write",
        AsyncMock(return_value=True),
    ) as audit, patch.object(
        workspace_approvals.run_record,
        "resolve_paused_run",
        AsyncMock(return_value=True),
    ):
        denied = await workspace_approvals.deny(
            db_session, request_id=approval.id, user=test_user, reason="no"
        )
    assert denied.status == "denied"
    audit.assert_awaited_once()
    kwargs = audit.await_args.kwargs
    assert kwargs["result"] == "rejected"
    assert kwargs["tool"] == "workspace_write_file"
    assert kwargs["operation"] == "update"
    assert kwargs["path"] == "src/a.py"
    assert kwargs["before_sha256"] == "d" * 64
    assert kwargs["approval_id"] == approval.id
