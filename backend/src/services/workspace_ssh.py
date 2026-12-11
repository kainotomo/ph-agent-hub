# =============================================================================
# PH Agent Hub — Remote Workspace SSH Probe (Issue #692)
# =============================================================================
# The connection test is the only place in this issue that talks to the remote
# machine.  It performs a host-key probe, pins the key explicitly (no silent
# TOFU), authenticates with the caller's own key, verifies the configured root
# directory and reports whether the future ``phub-remote`` helper is present.
#
# Nothing in this module writes to the database, returns secret material, or
# executes an agent tool.  Every network phase is bounded by a timeout and any
# failure is mapped to a named code so the API never leaks a stack trace.
# =============================================================================

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import socket
import stat as stat_module
from dataclasses import dataclass, field

import asyncssh

from ..core.config import settings

logger = logging.getLogger(__name__)

_FINGERPRINT_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]+={0,2}$")

#: Human-readable check names returned to the UI.
CHECK_NAMES = ("handshake", "host_key", "auth", "root", "helper")


class WorkspaceProbeError(Exception):
    """Internal error carrying a named code and a safe message."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class WorkspaceProbeResult:
    """Structured result of one connection test.

    ``ok`` covers the hard checks (handshake, host key, authentication and the
    root directory).  Helper presence is advisory in this issue because the
    helper ships in a later child issue; absence is reported in ``warnings``.
    """

    ok: bool
    code: str | None = None
    message: str = ""
    checks: dict[str, bool] = field(default_factory=dict)
    observed_fingerprint: str | None = None
    pinned_fingerprint: str | None = None
    helper_present: bool = False
    helper_version: str | None = None
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without network access)
# ---------------------------------------------------------------------------


def normalize_fingerprint(value: str | None) -> str | None:
    """Validate and canonicalise a ``SHA256:`` host-key fingerprint.

    Base64 padding is not significant for comparison, so it is stripped from
    the stored/compared value.  Raises ``ValueError`` for a malformed value.
    """

    if value is None:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if not candidate.startswith("SHA256:"):
        raise ValueError("Host key fingerprint must start with 'SHA256:'")
    candidate = candidate.rstrip("=")
    if not _FINGERPRINT_RE.match(candidate):
        raise ValueError("Host key fingerprint is not a valid SHA256 fingerprint")
    return candidate


def known_hosts_entry(host: str, port: int, public_key: str) -> str:
    """Build a single OpenSSH known_hosts line for a pinned server key.

    The bracketed ``[host]:port`` form is accepted by asyncssh for the default
    port as well, and is required for IPv6 literals and non-default ports.
    """

    public_key = public_key.strip()
    if not public_key:
        raise ValueError("Empty host public key")
    host = host.strip()
    if not host:
        raise ValueError("Empty host")
    return f"[{host}]:{int(port)} {public_key}\n"


def parse_helper_version(stdout: str | bytes | None) -> str | None:
    """Return the first line of ``helper --version`` output, capped for display."""

    if stdout is None:
        return None
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    return lines[0][:120]


def map_ssh_exception(exc: BaseException) -> tuple[str, str]:
    """Map an asyncssh/OS exception to a named code and a safe message."""

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout", "The SSH operation timed out."

    if isinstance(exc, asyncssh.KeyImportError):
        text = str(exc)
        if "Passphrase must be specified" in text:
            return (
                "key_passphrase_required",
                "The private key is encrypted; a passphrase is required.",
            )
        return "invalid_private_key", "The private key could not be parsed."

    if isinstance(exc, asyncssh.KeyEncryptionError):
        return "invalid_passphrase", "The SSH key passphrase is incorrect."

    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return (
            "host_key_mismatch",
            "The host key does not match the pinned fingerprint.",
        )

    if isinstance(exc, asyncssh.PermissionDenied):
        return "auth_failed", "SSH authentication failed."

    if isinstance(exc, asyncssh.SFTPNoSuchFile):
        return "root_not_found", "The configured root directory does not exist."

    if isinstance(exc, asyncssh.SFTPPermissionDenied):
        return (
            "root_permission_denied",
            "The SSH user cannot access the configured root directory.",
        )

    if isinstance(exc, asyncssh.SFTPError):
        return "root_unavailable", "The configured root directory could not be read."

    if isinstance(exc, socket.gaierror):
        return "dns_lookup_failed", "The host name could not be resolved."

    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused", "The SSH port refused the connection."

    if isinstance(exc, asyncssh.DisconnectError):
        return "handshake_failed", "The SSH handshake failed."

    if isinstance(exc, OSError):
        return "ssh_error", "The SSH connection failed."

    return "ssh_error", "The SSH connection failed."


def _failed(
    code: str,
    message: str,
    checks: dict[str, bool],
    *,
    observed_fingerprint: str | None = None,
    pinned_fingerprint: str | None = None,
    warnings: list[str] | None = None,
) -> WorkspaceProbeResult:
    return WorkspaceProbeResult(
        ok=False,
        code=code,
        message=message,
        checks=dict(checks),
        observed_fingerprint=observed_fingerprint,
        pinned_fingerprint=pinned_fingerprint,
        warnings=list(warnings or []),
    )


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


async def probe_connection(
    *,
    host: str,
    port: int,
    ssh_user: str,
    root_path: str,
    private_key: str,
    passphrase: str | None,
    pinned_fingerprint: str | None,
    trust_new_host_key: bool = False,
    connect_timeout: float | None = None,
    probe_timeout: float | None = None,
) -> WorkspaceProbeResult:
    """Test one workspace connection and return a structured result.

    Steps:
    1. Fetch the server host key and compare it with the pinned fingerprint.
       An unpinned connection is only accepted when *trust_new_host_key* is
       true, in which case the caller persists the observed fingerprint.
    2. Import the caller's private key and connect with the observed key in
       ``known_hosts`` so credentials are sent only after verification.
    3. Verify the configured root exists and is a directory (SFTP).
    4. Probe for the helper binary.  Missing helper is a warning in this issue.
    """

    checks = {name: False for name in CHECK_NAMES}
    connect_timeout = float(
        connect_timeout
        if connect_timeout is not None
        else settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS
    )
    probe_timeout = float(
        probe_timeout
        if probe_timeout is not None
        else settings.WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS
    )

    try:
        pinned = normalize_fingerprint(pinned_fingerprint)
    except ValueError as exc:
        return _failed("invalid_host_key_fingerprint", str(exc), checks)

    # ---- 1. Host key -----------------------------------------------------
    try:
        host_key = await asyncio.wait_for(
            # config=None: do not let a hub-local ~/.ssh/config change the
            # stored host/port/proxy for a user-configured workspace.
            asyncssh.get_server_host_key(host, port, config=None),
            timeout=connect_timeout,
        )
    except Exception as exc:  # noqa: BLE001 - mapped to a safe named error
        code, message = map_ssh_exception(exc)
        return _failed(code, message, checks, pinned_fingerprint=pinned)

    if host_key is None:
        return _failed(
            "handshake_failed",
            "The SSH server did not present a host key.",
            checks,
            pinned_fingerprint=pinned,
        )

    checks["handshake"] = True
    try:
        observed = normalize_fingerprint(host_key.get_fingerprint("sha256"))
    except ValueError:
        return _failed(
            "handshake_failed",
            "The SSH server presented an invalid host key.",
            checks,
            pinned_fingerprint=pinned,
        )

    if pinned is None:
        if not trust_new_host_key:
            return _failed(
                "host_key_unpinned",
                "The host key is not pinned yet. Verify the fingerprint and "
                "retry with trust_new_host_key=true.",
                checks,
                observed_fingerprint=observed,
                pinned_fingerprint=None,
            )
        pinned = observed
    elif observed != pinned:
        return _failed(
            "host_key_mismatch",
            "The host key does not match the pinned fingerprint.",
            checks,
            observed_fingerprint=observed,
            pinned_fingerprint=pinned,
        )

    checks["host_key"] = True

    # ---- 2. Private key and connection ----------------------------------
    try:
        key = asyncssh.import_private_key(private_key, passphrase=passphrase or None)
    except Exception as exc:  # noqa: BLE001
        code, message = map_ssh_exception(exc)
        return _failed(
            code,
            message,
            checks,
            observed_fingerprint=observed,
            pinned_fingerprint=pinned,
        )

    connection = None
    try:
        try:
            known_hosts = asyncssh.import_known_hosts(
                known_hosts_entry(
                    host, port, host_key.export_public_key("openssh").decode()
                )
            )
        except Exception:
            return _failed(
                "handshake_failed",
                "The host key could not be pinned for verification.",
                checks,
                observed_fingerprint=observed,
                pinned_fingerprint=pinned,
            )

        try:
            connection = await asyncio.wait_for(
                asyncssh.connect(
                    host,
                    port=port,
                    username=ssh_user,
                    client_keys=[key],
                    known_hosts=known_hosts,
                    agent_path=None,
                    preferred_auth="publickey",
                    config=None,
                ),
                timeout=connect_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            code, message = map_ssh_exception(exc)
            return _failed(
                code,
                message,
                checks,
                observed_fingerprint=observed,
                pinned_fingerprint=pinned,
            )

        checks["auth"] = True

        # ---- 3. Root directory ------------------------------------------
        try:
            async with connection.start_sftp_client() as sftp:
                attrs = await asyncio.wait_for(
                    sftp.stat(root_path), timeout=probe_timeout
                )
        except Exception as exc:  # noqa: BLE001
            code, message = map_ssh_exception(exc)
            return _failed(
                code,
                message,
                checks,
                observed_fingerprint=observed,
                pinned_fingerprint=pinned,
            )

        mode = getattr(attrs, "mode", None)
        if mode is None or not stat_module.S_ISDIR(mode):
            return _failed(
                "root_not_directory",
                "The configured root path is not a directory.",
                checks,
                observed_fingerprint=observed,
                pinned_fingerprint=pinned,
            )

        checks["root"] = True

        # ---- 4. Helper presence (advisory in this issue) -----------------
        warnings: list[str] = []
        helper_binary = settings.WORKSPACE_HELPER_BINARY
        try:
            probe = await asyncio.wait_for(
                connection.run(
                    f"command -v {shlex.quote(helper_binary)}",
                    check=False,
                ),
                timeout=probe_timeout,
            )
            helper_found = probe.exit_status == 0 and bool(
                (probe.stdout or "").strip()
            )
            helper_version = None
            if helper_found:
                checks["helper"] = True
                try:
                    version_probe = await asyncio.wait_for(
                        connection.run(
                            f"{shlex.quote(helper_binary)} --version",
                            check=False,
                        ),
                        timeout=probe_timeout,
                    )
                    helper_version = parse_helper_version(version_probe.stdout)
                except Exception:  # noqa: BLE001 - version is best-effort
                    helper_version = None
            else:
                warnings.append("helper_missing")
        except Exception:  # noqa: BLE001 - helper probe is best-effort
            warnings.append("helper_missing")
            helper_found = False
            helper_version = None

        message = "Connection ready."
        if warnings:
            message = "Connection ready. The remote helper is not installed yet."
        return WorkspaceProbeResult(
            ok=True,
            code=None,
            message=message,
            checks=dict(checks),
            observed_fingerprint=observed,
            pinned_fingerprint=pinned,
            helper_present=helper_found,
            helper_version=helper_version,
            warnings=warnings,
        )
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to close workspace SSH connection")
            try:
                await connection.wait_closed()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to wait for workspace SSH connection close")
