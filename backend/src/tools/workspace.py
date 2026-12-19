# =============================================================================
# PH Agent Hub — Remote Workspace MCP Tool Builder (Issue #693)
# =============================================================================
# A session bound to a workspace connection gets one MCPStdioTool that launches
# ``ssh <host> -- phub-remote mcp``.  The helper is the remote execution plane:
# it applies Landlock, confines file tools to the connection root and keeps the
# cwd/env state.  This module only builds the local ssh command; it never
# executes a remote command itself, never returns key material, and never
# trusts a model-supplied path.
#
# The feature is enabled by default; set WORKSPACE_REMOTE_EXECUTION_ENABLED=false
# to disable it.  If anything is missing (helper, key, pin, ssh client) the
# session simply has no workspace tools; the connection test remains the
# user-facing diagnostic.
# =============================================================================

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import posixpath
import shlex
import shutil
import tempfile
import time
from dataclasses import dataclass
from typing import Any

import asyncssh
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..agents import workspace_gate
from ..core.config import settings
from ..db.orm.tools import Tool
from ..db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from ..services import workspace_helper, workspace_ssh, workspace_tokens
from agent_framework import MCPStdioTool

logger = logging.getLogger(__name__)


class WorkspaceToolError(Exception):
    """Named failure that keeps the session running without workspace tools."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class _HostKeyCacheEntry:
    key: asyncssh.SSHKey
    expires_at: float


# A short-lived in-process cache avoids a host-key handshake on every turn.
# The actual SSH connection still verifies known_hosts, so a stale entry can
# only cause a refused connection, never a bypass.
_HOST_KEY_CACHE: dict[tuple[str, int, str], _HostKeyCacheEntry] = {}
_HOST_KEY_TTL_SECONDS = 300.0


def clear_host_key_cache() -> None:
    """Test helper."""
    _HOST_KEY_CACHE.clear()


class _TempFileCleanup:
    """Async cleanup registered after the MCP tool in cleanup_clients."""

    def __init__(self, path: str):
        self.path = path
        self._closed = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        shutil.rmtree(self.path, ignore_errors=True)

    def __del__(self) -> None:  # pragma: no cover - defensive fallback
        if not self._closed:
            shutil.rmtree(self.path, ignore_errors=True)


def _write_private_file(path: str, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def state_key(
    connection_id: str, user_id: str, session_id: str | None = None
) -> str:
    """Per-connection, per-hub-user (and, since #711, per-session) state key.

    Shared connections use the same remote SSH account, so keying state only
    by connection id would leak one user's cwd/env to another.  Issue #711
    adds the session: two sessions of one user can hold a different workspace
    and a different access level, so they must not share the cwd, the audit
    log or the replay store.
    """

    seed = f"{connection_id}:{user_id}"
    if session_id:
        seed = f"{seed}:{session_id}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def build_remote_command(
    helper_binary: str,
    root_path: str,
    connection_id: str,
    protocol: str,
    key: str,
    *,
    run_id: str | None = None,
    approval_pubkey: str | None = None,
    review_mode: str = "destructive",
    read_only: bool = False,
    workspace: str | None = None,
    allow_network: bool = False,
    allow_credentials: bool = False,
) -> str:
    """Build the trusted remote command string (never model input)."""

    helper = shlex.quote(helper_binary)
    command = (
        'PATH="$HOME/.local/bin:$PATH" exec '
        f"{helper} mcp "
        f"--root {shlex.quote(root_path)} "
        f"--connection-id {shlex.quote(connection_id)} "
        f"--state-key {shlex.quote(key)} "
        f"--hub-protocol {shlex.quote(protocol)} "
        f"--review-mode {shlex.quote(str(review_mode))}"
    )
    # Issue #711 — additive flags only; the default command line is unchanged.
    if read_only:
        command += " --read-only"
    # Issue #711 — the session directory inside the connection root: the cwd a
    # reset state starts in and the default path of search and git.
    if workspace:
        command += f" --workspace {shlex.quote(str(workspace))}"
    if run_id:
        command += f" --run-id {shlex.quote(str(run_id))}"
    if approval_pubkey:
        command += f" --approval-pubkey {shlex.quote(str(approval_pubkey))}"
    # Issue #770 — trusted agent shell, only for a credential the owner
    # opted in and only from a helper that supports the flags.
    if allow_network:
        command += " --allow-network"
    if allow_credentials:
        command += " --allow-credentials"
    return command


#: Issue #770 — first helper build that understands --allow-credentials.
#: The published helper reports the *release tag* as its version (the
#: Remote Helper Release workflow passes the tag through ldflags), so this
#: names the first hub release whose helper knows the flags: 4.7.2.
#: Release 4.7.1 published helper artifacts built from that tag, i.e. the
#: pre-#770 binary, and the helper parses flags with flag.ContinueOnError
#: (a parse error exits non-zero): handing that build --allow-credentials
#: would fail the launch outright.  4.7.0 and 4.7.1 are therefore both
#: below the gate and get the confined launch instead.
TRUSTED_SHELL_MIN_HELPER_VERSION = "4.7.2"


def helper_supports_trusted_shell(version: str | None) -> bool:
    """True when *version* is a helper build that supports trusted mode."""

    raw = str(version or "").strip()
    if not raw:
        return False
    parts = []
    for chunk in raw.split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    if not parts:
        return False
    while len(parts) < 3:
        parts.append(0)
    wanted = [int(x) for x in TRUSTED_SHELL_MIN_HELPER_VERSION.split(".")]
    return parts[:3] >= wanted


def workspace_launch_spec(
    root_path: str, access: str, workspace_path: str | None
) -> tuple[str, str | None, bool]:
    """Return ``(helper_root, helper_workspace, read_only)`` for a launch.

    Issue #711 §2.1 — ``workspace`` (and ``ask`` with a folder) shrinks the
    helper root to the folder, so safefs, Landlock and the repo-oriented tools
    all use the same boundary.  ``full`` and ``read_only`` keep the connection
    root and pass the folder as the starting cwd/default path.
    """

    helper_root = root_path
    helper_workspace = None
    if workspace_path:
        if access in ("ask", "workspace"):
            helper_root = posixpath.join(root_path, workspace_path)
        else:
            helper_workspace = workspace_path
    return helper_root, helper_workspace, access == "read_only"


def workspace_tool_description(
    connection_name: str,
    ssh_user: str,
    host: str,
    helper_root: str,
    session_dir: str | None,
    *,
    trusted_shell: bool = False,
) -> str:
    """Describe the root the workspace file tools resolve paths against.

    Issue #754 — the model is told the path the user sees in the Files tab, so
    the description has to name the root those paths are relative to.  For
    ``ask``/``workspace`` sessions the helper root *is* the session directory
    (``workspace_launch_spec``); for ``full``/``read_only`` it is the
    connection root and the session directory is only the starting cwd.  The
    old description always printed ``connection.root_path``, which is wrong in
    the first case and silent about the directory in the second.
    """

    base = f"Remote workspace {connection_name} ({ssh_user}@{host}:{helper_root})"
    description = base
    if session_dir:
        description = (
            base + f"; the session directory is {session_dir} inside this root"
            " — file tool paths are relative to this root"
        )
    if trusted_shell:
        # Issue #770 — the owner opted this credential into trusted mode.
        description += (
            ". Trusted mode is ON for this session: the shell has network "
            "access and can read the SSH user's ~/.ssh and ~/.config/gh."
        )
    return description


def build_ssh_args(
    *,
    key_path: str,
    known_hosts_path: str,
    host: str,
    port: int,
    ssh_user: str,
    remote_command: str,
    host_key_algorithms: tuple[str, ...],
    connect_timeout: float,
) -> list[str]:
    """Build the fixed ssh argv used by MCPStdioTool.

    ``-F /dev/null`` prevents a hub-local ~/.ssh/config from changing the
    destination; ``IdentitiesOnly``/``IdentityAgent=none`` prevent any other
    key from being offered.
    """

    timeout = max(1, int(math.ceil(connect_timeout)))
    algorithms = ",".join(host_key_algorithms)
    return [
        "-F", "/dev/null",
        "-T",
        "-i", key_path,
        "-p", str(port),
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "CheckHostIP=no",
        "-o", "UpdateHostKeys=no",
        "-o", f"HostKeyAlgorithms={algorithms}",
        "-o", "PreferredAuthentications=publickey",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "RequestTTY=no",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
        "-o", "LogLevel=ERROR",
        "-o", f"ConnectTimeout={timeout}",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "--",
        f"{ssh_user}@{host}",
        remote_command,
    ]


async def _verified_host_key(connection: WorkspaceConnection) -> asyncssh.SSHKey:
    try:
        pinned = workspace_ssh.normalize_fingerprint(connection.host_key_fingerprint)
    except ValueError as exc:
        raise WorkspaceToolError("invalid_host_key_fingerprint", str(exc)) from exc
    if pinned is None:
        raise WorkspaceToolError(
            "host_key_unpinned",
            "The workspace host key is not pinned; run the connection test first.",
        )
    cache_key = (connection.host, int(connection.port), pinned)
    now = time.monotonic()
    cached = _HOST_KEY_CACHE.get(cache_key)
    if cached is not None and cached.expires_at > now:
        return cached.key

    try:
        key = await workspace_ssh.fetch_server_host_key(
            connection.host,
            int(connection.port),
            timeout=float(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS),
        )
    except Exception as exc:  # noqa: BLE001 - mapped to a safe named error
        code, _ = workspace_ssh.map_ssh_exception(exc)
        raise WorkspaceToolError(code, "The workspace host key could not be verified.") from exc
    if key is None:
        raise WorkspaceToolError(
            "handshake_failed", "The SSH server did not present a host key."
        )

    observed = workspace_ssh.normalize_fingerprint(key.get_fingerprint("sha256"))
    if observed != pinned:
        raise WorkspaceToolError(
            "host_key_mismatch",
            "The host key does not match the pinned fingerprint.",
        )
    _HOST_KEY_CACHE[cache_key] = _HostKeyCacheEntry(
        key=key, expires_at=now + _HOST_KEY_TTL_SECONDS
    )
    return key


def _export_private_key(credential: WorkspaceConnectionCredential) -> bytes:
    try:
        key = asyncssh.import_private_key(
            credential.private_key, passphrase=credential.passphrase or None
        )
    except asyncssh.KeyImportError as exc:
        raise WorkspaceToolError(
            "invalid_private_key", "The stored SSH key could not be parsed."
        ) from exc
    except asyncssh.KeyEncryptionError as exc:
        raise WorkspaceToolError(
            "invalid_passphrase", "The stored SSH key passphrase is incorrect."
        ) from exc
    try:
        return key.export_private_key("openssh")
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceToolError(
            "invalid_private_key", "The stored SSH key could not be exported."
        ) from exc


async def _load_credential(
    db: AsyncSession,
    connection: WorkspaceConnection,
    user_id: str,
    tenant_id: str,
) -> WorkspaceConnectionCredential | None:
    result = await db.execute(
        select(WorkspaceConnectionCredential).where(
            WorkspaceConnectionCredential.connection_id == connection.id,
            WorkspaceConnectionCredential.user_id == user_id,
            WorkspaceConnectionCredential.tenant_id == tenant_id,
        )
    )
    return result.scalar_one_or_none()


async def build_workspace_mcp_tool(
    db: AsyncSession,
    tool: Tool,
    tenant_id: str,
    *,
    user_id: str,
    session_id: str = "",
    cleanup_clients: list | None = None,
) -> list:
    """Build the workspace MCP tool, or return ``[]`` with a logged reason."""

    if not settings.WORKSPACE_REMOTE_EXECUTION_ENABLED:
        logger.debug("Workspace execution plane is disabled; tool %s stays idle", tool.id)
        return []
    if not user_id:
        logger.warning("Workspace tool %s has no authenticated user", tool.id)
        return []

    config = tool.config or {}
    connection_id = config.get("connection_id") if isinstance(config, dict) else None
    if not connection_id:
        return []
    try:
        connection = await db.get(WorkspaceConnection, connection_id)
        if connection is None or connection.tenant_id != tenant_id:
            raise WorkspaceToolError(
                "workspace_connection_missing", "The workspace connection no longer exists."
            )
        if connection.tool_id and connection.tool_id != tool.id:
            raise WorkspaceToolError(
                "workspace_connection_missing", "The workspace tool row no longer matches."
            )
        if not connection.enabled:
            raise WorkspaceToolError("workspace_disabled", "The workspace connection is disabled.")

        credential = await _load_credential(db, connection, user_id, tenant_id)
        if credential is None:
            raise WorkspaceToolError(
                "credential_missing", "Add your SSH key for this workspace before using it."
            )
        try:
            _approval_private, approval_public = (
                await workspace_tokens.get_or_create_approval_keypair(connection)
            )
        except Exception as exc:  # noqa: BLE001 - fail closed, no workspace tools
            raise WorkspaceToolError(
                "approval_key_unavailable",
                "The workspace approval key could not be initialised.",
            ) from exc
        if not shutil.which("ssh"):
            raise WorkspaceToolError(
                "ssh_client_missing", "The hub image does not provide the ssh client."
            )
        helper_binary = settings.WORKSPACE_HELPER_BINARY
        protocol = settings.WORKSPACE_HELPER_PROTOCOL
        if not helper_binary:
            raise WorkspaceToolError(
                "helper_missing", "WORKSPACE_HELPER_BINARY is empty."
            )
        review_mode = getattr(connection, "review_mode", None)
        if review_mode not in ("off", "destructive", "always"):
            review_mode = "destructive"

        host_key = await _verified_host_key(connection)
        known_hosts = workspace_ssh.known_hosts_entry(
            connection.host,
            int(connection.port),
            host_key.export_public_key("openssh").decode("utf-8"),
        )
        key_bytes = _export_private_key(credential)

        # Issue #697 — make sure the remote helper is the build this hub ships
        # before the session starts using it.  A cached verdict costs nothing;
        # a missing or stale helper is pushed over the same verified host key.
        # ``ensure_remote_helper`` fails open, and the extra try/except keeps a
        # future regression in that contract from ever breaking the turn.
        if settings.WORKSPACE_HELPER_AUTO_INSTALL:
            try:
                await workspace_helper.ensure_remote_helper(
                    connection=connection,
                    credential=credential,
                    host_key=host_key,
                    user_id=user_id,
                )
            except Exception:  # noqa: BLE001 - never break a chat turn
                logger.warning(
                    "Helper ensure raised for connection %s",
                    connection.id,
                    exc_info=True,
                )

        temp_dir = tempfile.mkdtemp(prefix="phub-ws-")
        cleanup = _TempFileCleanup(temp_dir)
        try:
            os.chmod(temp_dir, 0o700)
            key_path = os.path.join(temp_dir, "id")
            known_path = os.path.join(temp_dir, "known_hosts")
            _write_private_file(key_path, key_bytes)
            _write_private_file(known_path, known_hosts.encode("utf-8"))

            run_context = workspace_gate.current_context()
            # Issue #711 — the access level and session workspace come from the
            # run context (the runner resolved them for this turn).  The
            # connection ceiling is applied again here so a stale context can
            # never widen a connection beyond what its owner granted.
            from ..services import workspace_service

            requested_access = (
                run_context.access if run_context is not None else "ask"
            )
            access = workspace_service.effective_session_access(
                requested_access,
                getattr(connection, "max_session_access", None),
            )
            workspace_path = workspace_service.clean_workspace_path(
                run_context.workspace_path if run_context is not None else None
            )
            helper_root, helper_workspace, read_only = workspace_launch_spec(
                connection.root_path, access, workspace_path
            )
            state_session_id = session_id or (
                run_context.session_id if run_context is not None else None
            )

            # Issue #770 — the trusted agent shell.  It is granted only when
            # the credential owner opted in, the session is at 'full'
            # access, the launch is not read-only (plan mode) and the
            # remote helper is new enough to understand the flags.  A
            # stale helper degrades to the confined launch instead of
            # failing the turn.
            opted_in = bool(getattr(credential, "trusted_agent_shell", False))
            trusted_eligible = opted_in and access == "full" and not read_only
            helper_version = getattr(connection, "helper_version", None)
            if trusted_eligible and not helper_supports_trusted_shell(
                helper_version
            ):
                trusted_shell_state = "unavailable"
                trusted_active = False
            elif trusted_eligible:
                trusted_shell_state = "on"
                trusted_active = True
            else:
                trusted_shell_state = "off"
                trusted_active = False

            remote = build_remote_command(
                helper_binary,
                helper_root,
                connection.id,
                protocol,
                state_key(
                    connection.id,
                    user_id,
                    state_session_id,
                ),
                run_id=(run_context.run_id if run_context is not None else None),
                approval_pubkey=approval_public,
                review_mode=review_mode,
                read_only=read_only,
                workspace=helper_workspace,
                allow_network=trusted_active,
                allow_credentials=trusted_active,
            )
            args = build_ssh_args(
                key_path=key_path,
                known_hosts_path=known_path,
                host=connection.host,
                port=int(connection.port),
                ssh_user=connection.ssh_user,
                remote_command=remote,
                host_key_algorithms=workspace_ssh.host_key_algorithms(host_key),
                connect_timeout=float(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS),
            )
            tool_kwargs: dict[str, Any] = {}
            if settings.MCP_TOOL_TIMEOUT_SECONDS > 0:
                tool_kwargs["request_timeout"] = int(settings.MCP_TOOL_TIMEOUT_SECONDS)
            mcp_tool = MCPStdioTool(
                name=f"workspace_{connection.id[:8]}",
                tool_name_prefix="workspace",
                command="ssh",
                args=args,
                description=workspace_tool_description(
                    connection.name,
                    connection.ssh_user,
                    connection.host,
                    helper_root,
                    helper_workspace,
                    trusted_shell=trusted_active,
                ),
                approval_mode="never_require",
                # The helper's structured content is a short summary; the text
                # block carries the actual command output / file content.
                tool_result_content="content_first",
                # Issue #694 — MAF filters tools/call kwargs down to the
                # helper's advertised inputSchema plus this allowlist.  The
                # approval token is intentionally absent from the schema (the
                # model must never see or supply it), so opt the name in here
                # or the approved execution silently loses its token.
                additional_tool_argument_names=["approval_token"],
                **tool_kwargs,
            )
            mcp_tool._phub_workspace_connection_id = connection.id  # type: ignore[attr-defined]
            mcp_tool._phub_workspace_meta = {  # type: ignore[attr-defined]
                "id": connection.id,
                "name": connection.name,
                "host": connection.host,
                "root_path": connection.root_path,
                # Issue #706 — the gate needs the review mode to decide
                # whether its tools can ever require approval (and therefore
                # whether a delegated child may hold them).
                "review_mode": review_mode,
                # Issue #711 — the session access level the helper was
                # launched under, and the session workspace it was given.
                "access": access,
                "workspace_path": workspace_path,
                "max_session_access": getattr(
                    connection, "max_session_access", None
                ),
                "shared": workspace_service.is_shared(connection),
                "helper_root": helper_root,
                # Issue #770 — trusted mode state for the audit rows and
                # the approval UI: "on", "off" or "unavailable".
                "trusted_shell": trusted_shell_state,
            }
            if trusted_active:
                # Issue #770 — one best-effort audit row so the log can
                # never be read as if this shell had been confined.
                try:
                    from ..services import workspace_audit

                    await workspace_audit.record_trusted_shell(
                        actor_user_id=user_id,
                        tenant_id=tenant_id,
                        session_id=state_session_id or "",
                        connection={
                            "id": connection.id,
                            "name": connection.name,
                            "host": connection.host,
                            "root_path": connection.root_path,
                            "access": access,
                            "workspace_path": workspace_path,
                        },
                        access=access,
                    )
                except Exception:  # noqa: BLE001 — audit never breaks a turn
                    logger.warning(
                        "Trusted-shell audit row failed for connection %s",
                        connection.id,
                        exc_info=True,
                    )
            mcp_tool._phub_cleanup = cleanup  # type: ignore[attr-defined]
            return [mcp_tool]
        except Exception:
            await cleanup.close()
            raise
    except WorkspaceToolError as exc:
        logger.warning(
            "Workspace tool unavailable for connection %s: %s",
            connection_id,
            exc.code,
        )
        return []
    except Exception:  # noqa: BLE001 - never break a chat turn
        logger.warning(
            "Workspace tool build failed for connection %s", connection_id,
            exc_info=True,
        )
        return []
