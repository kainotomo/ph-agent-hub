"""Service tests for durable chat-run approvals (Issue #694)."""

import json
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, event, select, text

from src.core.exceptions import ConflictError
from src.db.base import AsyncSessionLocal, async_engine
from src.db.orm.chat_run_approvals import ChatRunApproval
from src.db.orm.workspace_connections import WorkspaceConnection
from src.services import workspace_approvals

pytestmark = [pytest.mark.integration]

_IS_MYSQL = async_engine.dialect.name == "mysql"


@contextmanager
def _capture_sql():
    """Collect every statement sent to the database inside the block."""

    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(async_engine.sync_engine, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", _listener)


def _locks_a_range(statements: list[str]) -> bool:
    return any("FOR UPDATE" in s.upper() for s in statements)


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


# ---------------------------------------------------------------------------
# Issue #755 — a no-match FOR UPDATE must not leave InnoDB gap locks behind
# ---------------------------------------------------------------------------


async def test_cancel_pending_no_match_takes_no_range_lock(
    db_session, test_tenant, test_user
):
    with _capture_sql() as statements:
        count = await workspace_approvals.cancel_pending(
            db_session,
            actor_user_id=test_user.id,
            tenant_id=test_tenant.id,
            session_id=str(uuid.uuid4()),
            reason="superseded_by_new_message",
        )
    assert count == 0
    assert not _locks_a_range(statements), statements


async def test_cancel_pending_no_match_ends_the_transaction():
    session = AsyncSessionLocal()
    try:
        count = await workspace_approvals.cancel_pending(
            session,
            actor_user_id=str(uuid.uuid4()),
            tenant_id=str(uuid.uuid4()),
            session_id=str(uuid.uuid4()),
            reason="superseded_by_new_message",
        )
        assert count == 0
        assert session.in_transaction() is False
    finally:
        await session.close()


async def test_expire_stale_nothing_expired_takes_no_lock(
    db_session, test_tenant, test_user, test_session
):
    connection = await _connection(db_session, test_tenant, test_user)
    # One open request that is not due yet: the sweep must not lock the table.
    await _pending(db_session, test_tenant, test_user, test_session, connection)
    with _capture_sql() as statements:
        count = await workspace_approvals.expire_stale(db_session)
    assert count == 0
    assert not _locks_a_range(statements), statements


async def test_expire_stale_nothing_expired_ends_the_transaction():
    session = AsyncSessionLocal()
    try:
        count = await workspace_approvals.expire_stale(session)
        assert count == 0
        assert session.in_transaction() is False
    finally:
        await session.close()


@pytest.mark.skipif(
    not _IS_MYSQL, reason="InnoDB gap locks only exist on MySQL/MariaDB"
)
async def test_create_pending_succeeds_while_cancelled_holder_stays_open():
    """Issue #755 regression: the gate's INSERT must not block.

    Mirrors ``POST /chat/session/{id}/message``: one session runs a no-match
    ``cancel_pending()`` and stays open for the whole SSE stream while the
    workspace gate inserts its approval row on a second connection.  With the
    gap lock in place the INSERT fails with 1205 after
    ``innodb_lock_wait_timeout``; it is lowered here so a regression fails in
    ~2 s instead of 50 s.
    """

    session_id = str(uuid.uuid4())
    tenant_id = str(uuid.uuid4())
    created_id: str | None = None
    holder = AsyncSessionLocal()
    try:
        count = await workspace_approvals.cancel_pending(
            holder,
            actor_user_id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            session_id=session_id,
            reason="superseded_by_new_message",
        )
        assert count == 0
        assert holder.in_transaction() is False

        async with AsyncSessionLocal() as writer:
            await writer.execute(text("SET SESSION innodb_lock_wait_timeout = 2"))
            approval = await workspace_approvals.create_pending(
                writer,
                tenant_id=tenant_id,
                session_id=session_id,
                run_id=str(uuid.uuid4()),
                user_id=str(uuid.uuid4()),
                connection={
                    "id": str(uuid.uuid4()),
                    "name": "Dev box",
                    "host": "dev.example.com",
                    "root_path": "/srv/app",
                },
                tool_name="workspace_exec",
                remote_tool="exec",
                tool_call_id=str(uuid.uuid4()),
                arguments={
                    "command": "rm -f build",
                    "cwd": "",
                    "env": {},
                    "timeout_seconds": 0,
                },
                command="rm -f build",
                cwd=None,
                command_hash="a" * 64,
                policy=[{"rule": "rm", "match": "rm"}],
                env_keys=[],
                context_excerpt="clean the build",
            )
            created_id = approval.id
            assert approval.status == "pending"
    finally:
        await holder.close()
        if created_id:
            async with AsyncSessionLocal() as cleanup:
                await cleanup.execute(
                    delete(ChatRunApproval).where(ChatRunApproval.id == created_id)
                )
                await cleanup.commit()
