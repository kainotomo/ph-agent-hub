# =============================================================================
# PH Agent Hub — Remote Workspace MCP tool builder tests (Issue #693)
# =============================================================================
# Pure/unit coverage for the opt-in ssh-stdio tool: flag behaviour, named
# failures, the ssh argv, temp-file handling and the auto-select retention.
# No real SSH server is contacted.
# =============================================================================

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import settings
from src.tools import workspace as ws

pytestmark = [pytest.mark.unit]


class _FakeSSHKey:
    def __init__(self, fingerprint: str = "SHA256:abc123"):
        self._fingerprint = fingerprint

    def get_fingerprint(self, algorithm: str = "sha256") -> str:
        return self._fingerprint

    def get_algorithm(self) -> str:
        return "ssh-ed25519"

    def export_public_key(self, fmt: str = "openssh") -> bytes:
        return b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKETESTKEY"


class _FakeImportedKey:
    def export_private_key(self, fmt: str = "openssh") -> bytes:
        return b"-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n"


def _connection(**overrides):
    connection = MagicMock()
    connection.id = "conn-1"
    connection.tenant_id = "tenant-1"
    connection.tool_id = "tool-1"
    connection.name = "Dev box"
    connection.host = "dev.example.com"
    connection.port = 2222
    connection.ssh_user = "dev"
    connection.root_path = "/srv/app"
    connection.host_key_fingerprint = "SHA256:abc123"
    connection.enabled = True
    for key, value in overrides.items():
        setattr(connection, key, value)
    return connection


def _tool():
    tool = MagicMock()
    tool.id = "tool-1"
    tool.config = {"connection_id": "conn-1"}
    tool.tenant_id = "tenant-1"
    return tool


def _db(connection, credential):
    db = MagicMock()
    db.get = AsyncMock(return_value=connection)
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=credential)
    db.execute = AsyncMock(return_value=result)
    return db


def _credential():
    credential = MagicMock()
    credential.private_key = "PRIVATE KEY TEXT"
    credential.passphrase = None
    return credential


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_REMOTE_EXECUTION_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_BINARY", "phub-remote")
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_PROTOCOL", "phub-remote/3")
    monkeypatch.setattr(settings, "WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(settings, "MCP_TOOL_TIMEOUT_SECONDS", 180)
    # Issue #697 — these tests build the tool only; the helper ensure step has
    # its own suite (tests/test_workspace_helper.py).
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", False)
    monkeypatch.setattr(
        ws.workspace_tokens,
        "get_or_create_approval_keypair",
        AsyncMock(return_value=("private-b64", "public-b64")),
    )
    ws.clear_host_key_cache()
    yield
    ws.clear_host_key_cache()


async def _build(monkeypatch, *, connection=None, credential=None, tool=None):
    connection = connection or _connection()
    credential = credential if credential is not None else _credential()
    tool = tool or _tool()
    db = _db(connection, credential)

    monkeypatch.setattr(ws.shutil, "which", lambda name: "/usr/bin/ssh")
    monkeypatch.setattr(
        ws.workspace_ssh,
        "fetch_server_host_key",
        AsyncMock(return_value=_FakeSSHKey()),
    )
    monkeypatch.setattr(
        ws.asyncssh,
        "import_private_key",
        lambda data, passphrase=None: _FakeImportedKey(),
    )
    with patch.object(ws, "MCPStdioTool") as mcp_cls:
        mcp_cls.return_value = MagicMock(name="mcp-tool")
        result = await ws.build_workspace_mcp_tool(
            db, tool, "tenant-1", user_id="user-1", cleanup_clients=[]
        )
    return result, mcp_cls, connection


class TestBuildWorkspaceTool:
    async def test_flag_off_returns_empty(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_REMOTE_EXECUTION_ENABLED", False)
        result = await ws.build_workspace_mcp_tool(
            MagicMock(), _tool(), "tenant-1", user_id="user-1"
        )
        assert result == []

    async def test_builds_ssh_stdio_tool(self, monkeypatch):
        result, mcp_cls, connection = await _build(monkeypatch)
        assert len(result) == 1
        mcp_cls.assert_called_once()
        kwargs = mcp_cls.call_args.kwargs
        assert kwargs["command"] == "ssh"
        assert kwargs["name"] == "workspace_conn-1"
        assert kwargs["tool_name_prefix"] == "workspace"
        assert kwargs["approval_mode"] == "never_require"
        assert kwargs["tool_result_content"] == "content_first"
        assert kwargs["request_timeout"] == 180
        # The approval token is hub-injected and absent from the model schema;
        # MAF must still forward it as an extra MCP argument (Issue #694).
        assert kwargs["additional_tool_argument_names"] == ["approval_token"]
        args = kwargs["args"]
        assert args[0] == "-F"
        assert "-F" in args and "/dev/null" in args
        assert "-i" in args
        key_path = args[args.index("-i") + 1]
        assert os.path.dirname(key_path).startswith("/tmp/phub-ws-")
        assert args[-2] == "dev@dev.example.com"
        remote = args[-1]
        assert "phub-remote mcp" in remote
        assert "--root /srv/app" in remote
        assert "--connection-id conn-1" in remote
        assert "--hub-protocol phub-remote/3" in remote
        assert "--review-mode destructive" in remote
        assert "--approval-pubkey public-b64" in remote
        assert "--state-key " in remote
        assert "StrictHostKeyChecking=yes" in args

        known_path = next(
            value.split("=", 1)[1]
            for value in args
            if value.startswith("UserKnownHostsFile=")
        )
        with open(known_path, encoding="utf-8") as handle:
            known = handle.read()
        assert "[dev.example.com]:2222" in known
        assert "ssh-ed25519" in known
        assert os.stat(key_path).st_mode & 0o777 == 0o600
        assert os.stat(known_path).st_mode & 0o777 == 0o600

        cleanup = result[0]._phub_cleanup
        temp_dir = os.path.dirname(key_path)
        await cleanup.close()
        assert not os.path.exists(temp_dir)

    async def test_host_key_mismatch_returns_empty(self, monkeypatch):
        monkeypatch.setattr(
            ws.workspace_ssh,
            "fetch_server_host_key",
            AsyncMock(return_value=_FakeSSHKey("SHA256:other")),
        )
        connection = _connection()
        db = _db(connection, _credential())
        monkeypatch.setattr(ws.shutil, "which", lambda name: "/usr/bin/ssh")
        result = await ws.build_workspace_mcp_tool(
            db, _tool(), "tenant-1", user_id="user-1", cleanup_clients=[]
        )
        assert result == []

    async def test_missing_credential_returns_empty(self, monkeypatch):
        connection = _connection()
        db = _db(connection, None)
        monkeypatch.setattr(ws.shutil, "which", lambda name: "/usr/bin/ssh")
        result = await ws.build_workspace_mcp_tool(
            db, _tool(), "tenant-1", user_id="user-1", cleanup_clients=[]
        )
        assert result == []

    async def test_disabled_connection_returns_empty(self, monkeypatch):
        connection = _connection(enabled=False)
        db = _db(connection, _credential())
        monkeypatch.setattr(ws.shutil, "which", lambda name: "/usr/bin/ssh")
        result = await ws.build_workspace_mcp_tool(
            db, _tool(), "tenant-1", user_id="user-1", cleanup_clients=[]
        )
        assert result == []

    async def test_ensure_helper_is_skipped_when_disabled(self, monkeypatch):
        ensure = AsyncMock()
        monkeypatch.setattr(ws.workspace_helper, "ensure_remote_helper", ensure)

        await _build(monkeypatch)

        # The flag is off in the fixture, so the builder must not touch the
        # helper state machine at all.
        ensure.assert_not_called()

    async def test_ensure_helper_runs_before_the_tool_is_built(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", True)
        ensure = AsyncMock(return_value=None)
        monkeypatch.setattr(ws.workspace_helper, "ensure_remote_helper", ensure)

        result, _mcp_cls, connection = await _build(monkeypatch)

        assert len(result) == 1
        kwargs = ensure.call_args.kwargs
        assert kwargs["connection"] is connection
        assert kwargs["user_id"] == "user-1"
        assert kwargs["host_key"] is not None

    async def test_ensure_helper_failure_never_blocks_the_tool(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", True)

        async def _boom(**_kwargs):
            raise RuntimeError("install exploded")

        monkeypatch.setattr(ws.workspace_helper, "ensure_remote_helper", _boom)

        result, _mcp_cls, _connection = await _build(monkeypatch)

        assert len(result) == 1


class TestPureHelpers:
    def test_state_key_is_per_user(self):
        one = ws.state_key("conn-1", "user-1")
        two = ws.state_key("conn-1", "user-2")
        assert one != two
        assert len(one) == 16
        assert ws.state_key("conn-1", "user-1") == one

    def test_remote_command_quotes_inputs(self):
        command = ws.build_remote_command(
            "phub-remote", "/srv/a b", "conn-1", "phub-remote/3", "abc"
        )
        assert "PATH=\"$HOME/.local/bin:$PATH\" exec" in command
        assert "--root '/srv/a b'" in command
        assert "--hub-protocol phub-remote/3" in command
        assert "--review-mode destructive" in command

    def test_ssh_args_are_strict(self):
        args = ws.build_ssh_args(
            key_path="/tmp/key",
            known_hosts_path="/tmp/known",
            host="dev.example.com",
            port=2222,
            ssh_user="dev",
            remote_command="exec phub-remote mcp",
            host_key_algorithms=("ssh-ed25519",),
            connect_timeout=10,
        )
        joined = " ".join(args)
        assert "-o IdentitiesOnly=yes" in joined
        assert "-o StrictHostKeyChecking=yes" in joined
        assert "-o GlobalKnownHostsFile=/dev/null" in joined
        assert "-o HostKeyAlgorithms=ssh-ed25519" in joined
        assert args[-2] == "dev@dev.example.com"
        assert args[-1] == "exec phub-remote mcp"


class TestMCPDispatch:
    async def test_flag_off_returns_empty(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_REMOTE_EXECUTION_ENABLED", False)
        from src.tools.mcp import build_mcp_tool_callables

        result = await build_mcp_tool_callables(
            db=MagicMock(), tool=_tool(), tenant_id="tenant-1", user_id="user-1"
        )
        assert result == []

    async def test_flag_on_delegates_with_user(self, monkeypatch):
        from src.tools.mcp import build_mcp_tool_callables

        with patch.object(
            ws, "build_workspace_mcp_tool", AsyncMock(return_value=["mcp"])
        ) as builder:
            result = await build_mcp_tool_callables(
                db=MagicMock(), tool=_tool(), tenant_id="tenant-1", user_id="user-1"
            )
        assert result == ["mcp"]
        builder.assert_awaited_once()
        assert builder.await_args.kwargs["user_id"] == "user-1"


class TestAutoSelectRetention:
    async def test_retains_bound_workspace_callable(self, monkeypatch):
        from src.agents import runner

        workspace_callable = MagicMock()
        workspace_callable.name = "workspace_conn-1"
        workspace_callable._phub_workspace_connection_id = "conn-1"

        candidate = MagicMock()
        candidate.id = "tool-2"
        candidate.name = "datetime"
        candidate.type = "datetime"
        candidate.category = "utility"
        candidate.enabled = True
        candidate.is_public = True

        async def fake_list_tools(*args, **kwargs):
            return [candidate], 1

        monkeypatch.setattr(
            "src.services.tool_service.list_tools", fake_list_tools
        )
        monkeypatch.setattr(
            runner, "_build_tool_callables", AsyncMock(return_value=[])
        )
        monkeypatch.setattr(
            "src.tools.file_list.build_file_list_tool", lambda *a, **k: []
        )
        monkeypatch.setattr(
            "src.tools.read_file.build_read_file_tool", lambda *a, **k: []
        )
        monkeypatch.setattr(
            "src.tools.memory.build_memory_tools", lambda *a, **k: []
        )

        db = MagicMock()
        sa_result = MagicMock()
        sa_result.all = MagicMock(return_value=[])
        db.execute = AsyncMock(return_value=sa_result)

        session_data = {
            "id": "session-1",
            "is_temporary": False,
            "workspace_connection_id": "conn-1",
            "user_id": "user-1",
        }
        result = await runner._auto_select_tools(
            db=db,
            session_data=session_data,
            tenant_id="tenant-1",
            user_message="hello",
            current_callables=[workspace_callable],
            cleanup_clients=[workspace_callable],
            context_length=None,
            user_id="user-1",
            diagnostics=[],
        )
        assert any(
            getattr(item, "_phub_workspace_connection_id", None) == "conn-1"
            for item in result
        )
