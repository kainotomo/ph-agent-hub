"""HTTP contract tests for chat-run command approvals (Issue #694)."""

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from src.db.orm.workspace_connections import WorkspaceConnection
from src.services import workspace_approvals, workspace_tokens

pytestmark = [pytest.mark.integration]


@pytest_asyncio.fixture
async def async_client(override_get_db):
    import httpx

    from src.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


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


async def _pending(db_session, tenant, user, session, connection):
    return await workspace_approvals.create_pending(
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
        tool_name="workspace_exec",
        remote_tool="exec",
        tool_call_id=str(uuid.uuid4()),
        arguments={"command": "rm -rf build", "cwd": "", "env": {}, "timeout_seconds": 0},
        command="rm -rf build",
        cwd=None,
        command_hash="a" * 64,
        policy=[{"rule": "rm", "match": "rm"}],
        env_keys=[],
        context_excerpt="clean the build",
    )


async def test_list_pending_approval(
    async_client, auth_headers, db_session, test_tenant, test_user, test_session
):
    headers = auth_headers(test_user)
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )

    response = await async_client.get(
        f"/api/chat/session/{test_session.id}/approvals", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["request_id"] == approval.id
    assert item["command"] == "rm -rf build"
    assert item["workspace"]["id"] == connection.id
    assert "arguments" not in item


async def test_deny_settles_and_audits(
    async_client, auth_headers, db_session, test_tenant, test_user, test_session
):
    headers = auth_headers(test_user)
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
        response = await async_client.post(
            f"/api/chat/session/{test_session.id}/approvals/{approval.id}",
            json={"approved": False},
            headers=headers,
        )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "denied"
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["result"] == "denied"


async def test_deny_twice_is_conflict(
    async_client, auth_headers, db_session, test_tenant, test_user, test_session
):
    headers = auth_headers(test_user)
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
        first = await async_client.post(
            f"/api/chat/session/{test_session.id}/approvals/{approval.id}",
            json={"approved": False},
            headers=headers,
        )
        second = await async_client.post(
            f"/api/chat/session/{test_session.id}/approvals/{approval.id}",
            json={"approved": False},
            headers=headers,
        )
    assert first.status_code == 200
    assert second.status_code == 409


async def test_approve_spawns_resume_run(
    async_client, auth_headers, db_session, test_tenant, test_user, test_session
):
    headers = auth_headers(test_user)
    connection = await _connection(db_session, test_tenant, test_user)
    approval = await _pending(
        db_session, test_tenant, test_user, test_session, connection
    )
    minted = workspace_tokens.MintedToken(
        token="phub1.payload.signature",
        token_id="token-1",
        command_hash="a" * 64,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )

    spawned = {}

    def _spawn(**kwargs):
        spawned.update(kwargs)
        kwargs["lease"].handed_off = True
        return MagicMock()

    with patch.object(
        workspace_tokens,
        "get_or_create_approval_keypair",
        AsyncMock(return_value=("private", "public")),
    ), patch.object(
        workspace_tokens,
        "mint_approval_token",
        MagicMock(return_value=minted),
    ), patch(
        "src.api.chat._spawn_agent_background",
        side_effect=_spawn,
    ):
        response = await async_client.post(
            f"/api/chat/session/{test_session.id}/approvals/{approval.id}",
            json={"approved": True},
            headers=headers,
        )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "approved"
    assert body["run_id"]
    assert spawned["approval_resume"]["token"] == "phub1.payload.signature"
    assert spawned["approval_resume"]["resume_run_id"] == body["run_id"]

    # Release the test lease we handed to the mocked spawn.
    from src.services.run_registry import get_run, release_run

    lease = await get_run(test_session.id)
    if lease is not None:
        await release_run(lease, outcome="cancelled")


async def test_unknown_approval_is_404(
    async_client, auth_headers, test_user, test_session
):
    headers = auth_headers(test_user)
    response = await async_client.post(
        f"/api/chat/session/{test_session.id}/approvals/{uuid.uuid4()}",
        json={"approved": False},
        headers=headers,
    )
    assert response.status_code == 404
