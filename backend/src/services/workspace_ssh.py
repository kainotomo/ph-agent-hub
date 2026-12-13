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

#: Host-key algorithms in the order we prefer them.  The probe fetches one
#: key from this list and then forces the same family for the authenticated
#: connection, so the key placed in known_hosts is the key the server presents.
_HOST_KEY_ALGORITHMS = (
    "ssh-ed25519",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-512",
    "rsa-sha2-256",
    "ssh-rsa",
)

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
    helper_protocol: str | None = None
    # Issue #697 — what the automatic helper install/update did for this
    # probe.  ``None`` means the caller did not run an ensure step.
    helper_action: str | None = None
    helper_error: str | None = None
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


def host_key_algorithms(key: asyncssh.SSHKey) -> tuple[str, ...]:
    """Return the signature algorithms that use the same fetched host key.

    ``ssh-rsa`` keys can sign with rsa-sha2-* algorithms; the key type in
    known_hosts remains ``ssh-rsa`` for all of them.
    """

    algorithm = key.get_algorithm()
    if algorithm == "ssh-rsa" or algorithm.startswith("rsa-"):
        return ("rsa-sha2-512", "rsa-sha2-256", "ssh-rsa")
    return (algorithm,)


def known_hosts_entry(host: str, port: int, public_key: str) -> str:
    """Build a single OpenSSH known_hosts line for a pinned server key.

    OpenSSH omits the port for the default port 22; the bracketed
    ``[host]:port`` form is required for non-default ports and IPv6 literals.
    asyncssh's connection verifier enforces the same convention even though
    its ``match()`` helper accepts both forms.
    """

    public_key = public_key.strip()
    if not public_key:
        raise ValueError("Empty host public key")
    host = host.strip()
    if not host:
        raise ValueError("Empty host")
    port = int(port)
    if port == 22 and ":" not in host:
        host_part = host
    else:
        host_part = f"[{host}]:{port}"
    return f"{host_part} {public_key}\n"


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


def parse_helper_protocol(stdout: str | bytes | None) -> str | None:
    """Return the ``protocol <value>`` line from ``helper --version`` output."""

    if stdout is None:
        return None
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", "replace")
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("protocol "):
            return stripped.split(None, 1)[1].strip()[:64] or None
    return None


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


async def fetch_server_host_key(
    host: str,
    port: int,
    *,
    timeout: float | None = None,
) -> asyncssh.SSHKey | None:
    """Fetch the server host key with the pinned algorithm preference.

    Used by the connection test and by the execution-plane builder so both
    verify the same key family.  No credentials are sent by this call.
    """

    return await asyncio.wait_for(
        asyncssh.get_server_host_key(
            host,
            port,
            server_host_key_algs=_HOST_KEY_ALGORITHMS,
            config=None,
        ),
        timeout=float(
            timeout
            if timeout is not None
            else settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS
        ),
    )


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


async def connect_for_helper(
    *,
    host: str,
    port: int,
    ssh_user: str,
    private_key: str,
    passphrase: str | None,
    pinned_fingerprint: str | None,
    connect_timeout: float | None = None,
    host_key: asyncssh.SSHKey | None = None,
) -> tuple[asyncssh.SSHClientConnection, str]:
    """Open one verified SSH connection for the helper install/update step.

    Issue #697.  Reuses the same primitives as :func:`probe_connection` (host
    key fetch with the pinned algorithm preference, explicit known_hosts entry,
    public-key-only authentication) but is deliberately *not* the probe: it
    only runs after a successful probe, so it fails closed when the fingerprint
    is missing or changed instead of offering a trust-new-key path.

    When the caller already verified the host key (*host_key*), the extra
    handshake probe is skipped; the key is still written to ``known_hosts`` so
    the authenticated connection verifies the same key family.

    Returns the live connection and the observed fingerprint.  The caller owns
    the connection and must close it.  Every failure is a named
    :class:`WorkspaceProbeError`.
    """

    connect_timeout = float(
        connect_timeout
        if connect_timeout is not None
        else settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS
    )

    try:
        pinned = normalize_fingerprint(pinned_fingerprint)
    except ValueError as exc:
        raise WorkspaceProbeError("invalid_host_key_fingerprint", str(exc)) from exc
    if pinned is None:
        raise WorkspaceProbeError(
            "host_key_unpinned",
            "Pin the host key with a connection test before using the workspace.",
        )

    if host_key is None:
        try:
            host_key = await fetch_server_host_key(
                host, port, timeout=connect_timeout
            )
        except Exception as exc:  # noqa: BLE001 - mapped to a safe named error
            code, message = map_ssh_exception(exc)
            raise WorkspaceProbeError(code, message) from exc

    if host_key is None:
        raise WorkspaceProbeError(
            "handshake_failed", "The SSH server did not present a host key."
        )

    try:
        observed = normalize_fingerprint(host_key.get_fingerprint("sha256"))
    except ValueError as exc:
        raise WorkspaceProbeError(
            "handshake_failed", "The SSH server presented an invalid host key."
        ) from exc

    if observed != pinned:
        raise WorkspaceProbeError(
            "host_key_mismatch",
            "The host key does not match the pinned fingerprint.",
        )

    try:
        key = asyncssh.import_private_key(private_key, passphrase=passphrase or None)
    except Exception as exc:  # noqa: BLE001
        code, message = map_ssh_exception(exc)
        raise WorkspaceProbeError(code, message) from exc

    try:
        known_hosts = asyncssh.import_known_hosts(
            known_hosts_entry(
                host, port, host_key.export_public_key("openssh").decode()
            )
        )
    except Exception as exc:
        raise WorkspaceProbeError(
            "handshake_failed", "The host key could not be pinned for verification."
        ) from exc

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
                server_host_key_algs=host_key_algorithms(host_key),
                config=None,
            ),
            timeout=connect_timeout,
        )
    except Exception as exc:  # noqa: BLE001
        code, message = map_ssh_exception(exc)
        raise WorkspaceProbeError(code, message) from exc

    return connection, observed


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
    4. Probe for the helper binary.  The helper check is advisory; a missing or
       stale build is installed later by the automatic installer (Issue #697).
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
        # config=None: do not let a hub-local ~/.ssh/config change the
        # stored host/port/proxy for a user-configured workspace.  The
        # explicit algorithm preference makes the fetched key identical to
        # the key the authenticated connection will use below.
        host_key = await fetch_server_host_key(
            host, port, timeout=connect_timeout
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
                    server_host_key_algs=host_key_algorithms(host_key),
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

        # asyncssh exposes the SFTP file type separately from the POSIX
        # permission bits (``SFTPAttrs.type``); do not use the raw mode bits.
        file_type = getattr(attrs, "type", None)
        permissions = getattr(attrs, "permissions", None) or 0
        if file_type is not None:
            is_directory = file_type == asyncssh.FILEXFER_TYPE_DIRECTORY
        else:  # pragma: no cover - defensive fallback for older asyncssh
            is_directory = stat_module.S_ISDIR(permissions)
        if not is_directory:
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
                    f'PATH="$HOME/.local/bin:$PATH" '
                    f"command -v {shlex.quote(helper_binary)}",
                    check=False,
                ),
                timeout=probe_timeout,
            )
            helper_found = probe.exit_status == 0 and bool(
                (probe.stdout or "").strip()
            )
            helper_version = None
            helper_protocol = None
            if helper_found:
                checks["helper"] = True
                try:
                    version_probe = await asyncio.wait_for(
                        connection.run(
                            f'PATH="$HOME/.local/bin:$PATH" '
                            f"{shlex.quote(helper_binary)} --version",
                            check=False,
                        ),
                        timeout=probe_timeout,
                    )
                    helper_version = parse_helper_version(version_probe.stdout)
                    helper_protocol = parse_helper_protocol(version_probe.stdout)
                    if helper_protocol != settings.WORKSPACE_HELPER_PROTOCOL:
                        # Issue #694 — the approval enforcement lives in /2;
                        # an older helper is refused by the execution plane.
                        warnings.append("helper_protocol_mismatch")
                except Exception:  # noqa: BLE001 - version is best-effort
                    helper_version = None
                    helper_protocol = None
            else:
                warnings.append("helper_missing")
        except Exception:  # noqa: BLE001 - helper probe is best-effort
            warnings.append("helper_missing")
            helper_found = False
            helper_version = None
            helper_protocol = None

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
            helper_protocol=helper_protocol,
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
