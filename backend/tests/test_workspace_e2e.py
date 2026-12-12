# =============================================================================
# PH Agent Hub — Remote Workspace end-to-end MCP test (Issue #693)
# =============================================================================
# Opt-in only: requires a reachable SSH target with phub-remote installed and
# the caller's key authorized.  CI excludes it with ``-m "not e2e"``.
#
# Example (inside the backend container on the dev stack):
#   docker cp infrastructure/ssh-test/keys/id_ed25519 \
#       phagent-hub-backend-1:/tmp/e2e_key
#   docker exec -e PHUB_E2E_WORKSPACE_HOST=ssh-target \
#       -e PHUB_E2E_PRIVATE_KEY_FILE=/tmp/e2e_key \
#       phagent-hub-backend-1 pytest tests/test_workspace_e2e.py -m e2e -v
# =============================================================================

import os
import uuid

import asyncssh
import pytest

from src.core.config import settings
from src.core.encryption import generate_ed25519_keypair
from src.db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from src.services import workspace_helper, workspace_ssh
from src.services.workspace_service import (
    bind_session_workspace,
    ensure_connection_tool,
)

pytestmark = [pytest.mark.e2e]


def _env() -> dict:
    host = os.getenv("PHUB_E2E_WORKSPACE_HOST")
    if not host:
        pytest.skip("PHUB_E2E_WORKSPACE_HOST is not set")
    key_file = os.getenv("PHUB_E2E_PRIVATE_KEY_FILE")
    if not key_file:
        pytest.skip("PHUB_E2E_PRIVATE_KEY_FILE is not set")
    return {
        "host": host,
        "port": int(os.getenv("PHUB_E2E_WORKSPACE_PORT", "22")),
        "ssh_user": os.getenv("PHUB_E2E_WORKSPACE_USER", "dev"),
        "root": os.getenv("PHUB_E2E_WORKSPACE_ROOT", "/workspace"),
        "key_file": key_file,
    }


def _text(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = []
        for item in result:
            parts.append(getattr(item, "text", str(item)))
        return "\n".join(parts)
    return str(result)


async def test_bound_session_calls_workspace_tool(
    db_session, test_tenant, test_user, test_session, monkeypatch
):
    env = _env()
    monkeypatch.setattr(settings, "WORKSPACE_REMOTE_EXECUTION_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_BINARY", "phub-remote")
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_PROTOCOL", "phub-remote/3")
    monkeypatch.setattr(settings, "WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS", 10)

    key_text = open(env["key_file"], encoding="utf-8").read()
    imported = asyncssh.import_private_key(key_text, None)
    host_key = await workspace_ssh.fetch_server_host_key(env["host"], env["port"])
    approval_private, approval_public = generate_ed25519_keypair()
    connection = WorkspaceConnection(
        id=str(uuid.uuid4()),
        tenant_id=test_tenant.id,
        owner_user_id=test_user.id,
        name="E2E target",
        host=env["host"],
        port=env["port"],
        ssh_user=env["ssh_user"],
        root_path=env["root"],
        host_key_fingerprint=workspace_ssh.normalize_fingerprint(
            host_key.get_fingerprint("sha256")
        ),
        approval_private_key=approval_private,
        approval_public_key=approval_public,
        enabled=True,
    )
    db_session.add(connection)
    await db_session.flush()
    await ensure_connection_tool(db_session, connection)

    credential = WorkspaceConnectionCredential(
        tenant_id=test_tenant.id,
        connection_id=connection.id,
        user_id=test_user.id,
        private_key=key_text,
        passphrase=None,
        key_type=imported.get_algorithm(),
        public_key_fingerprint=workspace_ssh.normalize_fingerprint(
            imported.get_fingerprint("sha256")
        ),
    )
    db_session.add(credential)
    await db_session.flush()

    await bind_session_workspace(db_session, test_user, test_session.id, connection)

    from agent_framework import MCPStdioTool
    from src.agents.runner import _resolve_tool_callables

    session_data = {
        "id": test_session.id,
        "tenant_id": test_tenant.id,
        "user_id": test_user.id,
        "is_temporary": False,
        "selected_skill_id": None,
    }
    callables, cleanup = [], []
    try:
        callables, cleanup = await _resolve_tool_callables(
            db_session,
            session_data,
            test_tenant.id,
            user_id=test_user.id,
        )
        workspace_tools = [c for c in callables if isinstance(c, MCPStdioTool)]
        assert len(workspace_tools) == 1, [type(c).__name__ for c in callables]
        tool = workspace_tools[0]
        function_names = {getattr(fn, "name", "") for fn in tool.functions}
        assert "workspace_exec" in function_names, function_names
        assert "workspace_edit_file" in function_names, function_names
        assert "workspace_apply_plan" not in function_names, function_names

        result = await tool.call_tool("exec", command="pwd && echo phub-e2e-ok")
        text = _text(result)
        assert "phub-e2e-ok" in text, text
        assert env["root"] in text, text

        result = await tool.call_tool(
            "write_file", path="e2e_backend.txt", content="hello from hub\n"
        )
        assert not getattr(result, "is_error", False), _text(result)

        result = await tool.call_tool("read_file", path="e2e_backend.txt")
        assert "hello from hub" in _text(result), _text(result)

        result = await tool.call_tool("git_status", path=".")
        assert not getattr(result, "is_error", False), _text(result)

        # `unlink` is not in the destructive policy list, so this cleanup does
        # not need an approval token (the test calls the MCP tool directly).
        await tool.call_tool("exec", command="unlink e2e_backend.txt")
    finally:
        for client in cleanup:
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close is not None:
                await close()


async def test_helper_is_installed_from_the_hub_artifact(
    db_session, test_tenant, test_user, monkeypatch
):
    """Issue #697 — the hub pushes its own helper build over SSH.

    Runs against the same opt-in target as the MCP test.  The target starts
    without ``phub-remote`` in ``~/.local/bin``; the hub must install it from
    ``WORKSPACE_HELPER_ARTIFACT_DIR`` and then report the second ensure as a
    no-op.
    """

    env = _env()
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", True)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_BINARY", "phub-remote")
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_PROTOCOL", "phub-remote/3")
    monkeypatch.setattr(settings, "WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS", 120)
    artifact = workspace_helper.load_artifact()

    key_text = open(env["key_file"], encoding="utf-8").read()
    imported = asyncssh.import_private_key(key_text, None)
    host_key = await workspace_ssh.fetch_server_host_key(env["host"], env["port"])
    connection = WorkspaceConnection(
        id=str(uuid.uuid4()),
        tenant_id=test_tenant.id,
        owner_user_id=test_user.id,
        name="E2E helper target",
        host=env["host"],
        port=env["port"],
        ssh_user=env["ssh_user"],
        root_path=env["root"],
        host_key_fingerprint=workspace_ssh.normalize_fingerprint(
            host_key.get_fingerprint("sha256")
        ),
        enabled=True,
    )
    credential = WorkspaceConnectionCredential(
        tenant_id=test_tenant.id,
        connection_id=connection.id,
        user_id=test_user.id,
        private_key=key_text,
        passphrase=None,
        key_type=imported.get_algorithm(),
        public_key_fingerprint=workspace_ssh.normalize_fingerprint(
            imported.get_fingerprint("sha256")
        ),
    )

    workspace_helper.clear_helper_cache()
    try:
        first = await workspace_helper.ensure_remote_helper(
            connection=connection,
            credential=credential,
            host_key=host_key,
            user_id=test_user.id,
        )
        assert first.ok, (first.code, first.message)
        assert first.action in (
            workspace_helper.ACTION_INSTALLED,
            workspace_helper.ACTION_UPDATED,
            workspace_helper.ACTION_UNCHANGED,
        ), first.action
        assert workspace_helper.normalize_version(
            first.version
        ) == workspace_helper.normalize_version(artifact.version)

        # A fresh ensure (cache cleared) must find the helper already current.
        workspace_helper.clear_helper_cache()
        second = await workspace_helper.ensure_remote_helper(
            connection=connection,
            credential=credential,
            host_key=host_key,
            user_id=test_user.id,
        )
        assert second.action == workspace_helper.ACTION_UNCHANGED, (
            second.action,
            second.code,
        )

        probe = await workspace_ssh.probe_connection(
            host=env["host"],
            port=env["port"],
            ssh_user=env["ssh_user"],
            root_path=env["root"],
            private_key=key_text,
            passphrase=None,
            pinned_fingerprint=connection.host_key_fingerprint,
        )
        assert probe.helper_present is True
        assert probe.warnings == []
    finally:
        workspace_helper.clear_helper_cache()
