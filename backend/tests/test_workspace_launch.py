"""Issue #711 — launch flags, state-key scoping and launch metadata."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agents import workspace_gate
from src.core.config import settings
from src.tools import workspace as ws

pytestmark = [pytest.mark.unit]


def test_build_remote_command_adds_flags_only_when_set():
    default = ws.build_remote_command(
        "phub-remote", "/srv/app", "conn-1", "phub-remote/3", "abc"
    )
    assert "--read-only" not in default
    assert "--workspace" not in default

    command = ws.build_remote_command(
        "phub-remote",
        "/srv/app",
        "conn-1",
        "phub-remote/3",
        "abc",
        read_only=True,
        workspace="projects/my repo",
    )
    assert " --read-only" in command
    assert "--workspace 'projects/my repo'" in command


def test_build_remote_command_trusted_flags_only_when_set():
    default = ws.build_remote_command(
        "phub-remote", "/srv/root", "conn-1", "phub-remote/3", "key-1"
    )
    assert "--allow-network" not in default
    assert "--allow-credentials" not in default

    trusted = ws.build_remote_command(
        "phub-remote",
        "/srv/root",
        "conn-1",
        "phub-remote/3",
        "key-1",
        allow_network=True,
        allow_credentials=True,
    )
    assert trusted.endswith(" --allow-network --allow-credentials")


def test_helper_supports_trusted_shell_gate():
    assert ws.helper_supports_trusted_shell("4.7.2") is True
    assert ws.helper_supports_trusted_shell("4.7.3") is True
    assert ws.helper_supports_trusted_shell("4.10.0") is True
    # 4.7.1 published helper artifacts built before the flag existed, and
    # the helper exits non-zero on an unknown flag: it must stay below
    # the gate.
    assert ws.helper_supports_trusted_shell("4.7.1") is False
    assert ws.helper_supports_trusted_shell("4.7.0") is False
    assert ws.helper_supports_trusted_shell("4.6.2") is False
    assert ws.helper_supports_trusted_shell("0.5.0") is False
    assert ws.helper_supports_trusted_shell("") is False
    assert ws.helper_supports_trusted_shell(None) is False
    assert ws.helper_supports_trusted_shell("not-a-version") is False


def test_state_key_is_scoped_to_the_session():
    first = ws.state_key("conn-1", "user-1", "session-1")
    second = ws.state_key("conn-1", "user-1", "session-2")
    assert first != second
    assert first == ws.state_key("conn-1", "user-1", "session-1")
    assert len(first) == 16


def test_workspace_launch_spec_table():
    root = "/srv/app"
    assert ws.workspace_launch_spec(root, "ask", "projects/repo") == (
        "/srv/app/projects/repo",
        None,
        False,
    )
    assert ws.workspace_launch_spec(root, "read_only", "projects/repo") == (
        root,
        "projects/repo",
        True,
    )
    assert ws.workspace_launch_spec(root, "workspace", "projects/repo") == (
        "/srv/app/projects/repo",
        None,
        False,
    )
    assert ws.workspace_launch_spec(root, "full", "projects/repo") == (
        root,
        "projects/repo",
        False,
    )


class _FakeSSHKey:
    def get_fingerprint(self, algorithm: str = "sha256") -> str:
        return "SHA256:abc123"

    def get_algorithm(self) -> str:
        return "ssh-ed25519"

    def export_public_key(self, fmt: str = "openssh") -> bytes:
        return b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKETESTKEY"


class _FakeImportedKey:
    def export_private_key(self, fmt: str = "openssh") -> bytes:
        return b"-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n"


@pytest.fixture
def launch_env(monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_REMOTE_EXECUTION_ENABLED", True)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_BINARY", "phub-remote")
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_PROTOCOL", "phub-remote/3")
    monkeypatch.setattr(settings, "WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS", 10)
    monkeypatch.setattr(settings, "MCP_TOOL_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", False)
    monkeypatch.setattr(
        ws.workspace_tokens,
        "get_or_create_approval_keypair",
        AsyncMock(return_value=("private-b64", "public-b64")),
    )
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
    ws.clear_host_key_cache()
    yield
    ws.clear_host_key_cache()


async def _build_with_context(
    access, max_access="full", trusted=False, helper_version="4.7.2"
):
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
    connection.review_mode = "destructive"
    connection.max_session_access = max_access
    connection.owner_user_id = "user-1"
    connection.helper_version = helper_version

    tool = MagicMock()
    tool.id = "tool-1"
    tool.config = {"connection_id": "conn-1"}
    tool.tenant_id = "tenant-1"

    credential = MagicMock()
    credential.private_key = "PRIVATE KEY TEXT"
    credential.passphrase = None
    credential.trusted_agent_shell = trusted

    db = MagicMock()
    db.get = AsyncMock(return_value=connection)
    result = MagicMock()
    result.scalar_one_or_none = MagicMock(return_value=credential)
    db.execute = AsyncMock(return_value=result)

    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="work",
        access=access,
        workspace_path="projects/repo",
    )
    try:
        with patch.object(ws, "MCPStdioTool") as mcp_cls:
            mcp_cls.return_value = MagicMock(name="mcp-tool")
            result_tools = await ws.build_workspace_mcp_tool(
                db,
                tool,
                "tenant-1",
                user_id="user-1",
                session_id="sess-1",
                cleanup_clients=[],
            )
    finally:
        workspace_gate.reset_run_context(token)

    assert len(result_tools) == 1
    remote = mcp_cls.call_args.kwargs["args"][-1]
    meta = result_tools[0]._phub_workspace_meta
    cleanup = result_tools[0]._phub_cleanup
    await cleanup.close()
    return remote, meta


@pytest.mark.parametrize(
    "access,max_access,expected_root,expected_workspace,read_only,expected_access",
    [
        ("ask", "full", "/srv/app/projects/repo", None, False, "ask"),
        (
            "read_only",
            "full",
            "/srv/app",
            "projects/repo",
            True,
            "read_only",
        ),
        (
            "workspace",
            "full",
            "/srv/app/projects/repo",
            None,
            False,
            "workspace",
        ),
        ("full", "full", "/srv/app", "projects/repo", False, "full"),
        # Full requested on a workspace-capped connection launches as workspace.
        (
            "full",
            "workspace",
            "/srv/app/projects/repo",
            None,
            False,
            "workspace",
        ),
    ],
)
async def test_builder_launches_with_the_expected_boundary(
    launch_env,
    access,
    max_access,
    expected_root,
    expected_workspace,
    read_only,
    expected_access,
):
    remote, meta = await _build_with_context(access, max_access=max_access)
    assert f"--root {expected_root}" in remote
    if read_only:
        assert " --read-only" in remote
    else:
        assert "--read-only" not in remote
    if expected_workspace:
        assert f"--workspace {expected_workspace}" in remote
    else:
        assert "--workspace" not in remote
    assert meta["workspace_path"] == "projects/repo"
    assert meta["max_session_access"] == max_access
    assert meta["access"] == expected_access
    assert f"--state-key {ws.state_key('conn-1', 'user-1', 'sess-1')}" in remote


def test_workspace_tool_description_names_the_root_the_tools_use():
    """Issue #754 — the description names the root file paths are relative to."""

    plain = ws.workspace_tool_description(
        "MyBox", "phalo", "devbox", "/srv/repo", None
    )
    assert plain == "Remote workspace MyBox (phalo@devbox:/srv/repo)"
    assert "session directory" not in plain

    pinned = ws.workspace_tool_description(
        "MyBox", "phalo", "devbox", "/srv/repo", "projects/app"
    )
    assert pinned.startswith(
        "Remote workspace MyBox (phalo@devbox:/srv/repo)"
    )
    assert "projects/app" in pinned
    assert "relative to this root" in pinned


def test_workspace_tool_description_follows_the_launch_spec():
    """`ask`/`workspace` narrow the root; `full`/`read_only` keep it."""

    root = "/srv/app"

    narrow_root, narrow_session, _ = ws.workspace_launch_spec(
        root, "ask", "projects/repo"
    )
    narrow = ws.workspace_tool_description(
        "Box", "u", "h", narrow_root, narrow_session
    )
    assert "(u@h:/srv/app/projects/repo)" in narrow
    assert "session directory" not in narrow

    wide_root, wide_session, _ = ws.workspace_launch_spec(
        root, "full", "projects/repo"
    )
    wide = ws.workspace_tool_description("Box", "u", "h", wide_root, wide_session)
    assert "(u@h:/srv/app)" in wide
    assert "projects/repo" in wide

    # No pinned directory: nothing extra is said.
    empty = ws.workspace_tool_description("Box", "u", "h", root, None)
    assert empty == "Remote workspace Box (u@h:/srv/app)"


# ---------------------------------------------------------------------------
# Issue #770 — trusted agent shell launch
# ---------------------------------------------------------------------------


async def test_trusted_shell_is_off_by_default(launch_env):
    remote, meta = await _build_with_context("full", trusted=False)
    assert "--allow-network" not in remote
    assert "--allow-credentials" not in remote
    assert meta["trusted_shell"] == "off"


async def test_trusted_shell_off_for_non_full_access(launch_env):
    for access in ("ask", "workspace", "read_only"):
        remote, meta = await _build_with_context(access, trusted=True)
        assert "--allow-network" not in remote
        assert "--allow-credentials" not in remote
        assert meta["trusted_shell"] == "off"


async def test_trusted_shell_on_for_full_access_opt_in(launch_env):
    remote, meta = await _build_with_context("full", trusted=True)
    assert remote.endswith(" --allow-network --allow-credentials")
    assert meta["trusted_shell"] == "on"


async def test_trusted_shell_degrades_with_a_stale_helper(launch_env):
    # 4.7.1 is the helper the previous release published: pre-flags build
    remote, meta = await _build_with_context(
        "full", trusted=True, helper_version="4.7.1"
    )
    assert "--allow-network" not in remote
    assert "--allow-credentials" not in remote
    assert meta["trusted_shell"] == "unavailable"


async def test_trusted_shell_audited_once_on_launch(launch_env, monkeypatch):
    from src.services import workspace_audit

    calls: list[dict] = []

    async def _record(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(workspace_audit, "record_trusted_shell", _record)
    await _build_with_context("full", trusted=True)
    assert len(calls) == 1
    assert calls[0]["access"] == "full"
    assert calls[0]["session_id"] == "sess-1"


async def test_trusted_shell_not_audited_when_off(launch_env, monkeypatch):
    from src.services import workspace_audit

    calls: list[dict] = []

    async def _record(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(workspace_audit, "record_trusted_shell", _record)
    await _build_with_context("full", trusted=False)
    assert calls == []
