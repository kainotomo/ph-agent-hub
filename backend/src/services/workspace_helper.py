# =============================================================================
# PH Agent Hub — Remote Workspace Helper Install/Update (Issue #697)
# =============================================================================
# Keeps the remote ``phub-remote`` helper in step with the hub that ships it.
#
# The hub is the only source of truth: it never asks the remote host to
# download "latest".  The artifact it was built with is pushed over the SSH
# connection the workspace already uses, installed with the helper's own
# ``install`` command and then re-verified by asking the helper for its
# version.  A no-op check is one ``--version`` call; the push only happens when
# the remote is missing the binary or reports a different version/protocol.
#
# Rules that keep this safe:
#   * Fail open.  An install failure never breaks the chat turn: the caller
#     still builds the MCP tool, the reason is stored on the connection and
#     audited, and the connection test reports it.
#   * Pin or nothing.  The install connection only runs against a already
#     pinned host key; there is no trust-new-key path here.
#   * No model input.  Every remote command is built from settings, the
#     artifact directory and the connection row.
#   * Own session.  Results are persisted through a short-lived session, never
#     through the caller's turn session.
# =============================================================================

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import asyncssh

from ..core.config import settings
from ..db.base import AsyncSessionLocal
from ..db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from . import audit_service, workspace_audit, workspace_ssh

logger = logging.getLogger(__name__)

# Result actions.  ``unchanged`` and ``skipped`` are successes.
ACTION_UNCHANGED = "unchanged"
ACTION_INSTALLED = "installed"
ACTION_UPDATED = "updated"
ACTION_SKIPPED = "skipped"
ACTION_FAILED = "failed"

ACTIONS = (
    ACTION_UNCHANGED,
    ACTION_INSTALLED,
    ACTION_UPDATED,
    ACTION_SKIPPED,
    ACTION_FAILED,
)

#: Audit actions written for a real install attempt (not for no-ops).
AUDIT_INSTALLED = workspace_audit.ACTION_HELPER_INSTALLED
AUDIT_FAILED = workspace_audit.ACTION_HELPER_INSTALL_FAILED

#: ``uname -m`` → artifact architecture suffix.
_ARCH_ALIASES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}

#: Artifact file name per architecture.
_ARTIFACT_FILENAMES = {
    "amd64": "phub-remote-linux-amd64",
    "arm64": "phub-remote-linux-arm64",
}

_RECEIPT_PATH = ".local/state/ph-agent-hub/install.json"

#: Cache-key discriminator for a failure to load the hub's own artifact.
ARTIFACT_FAILURE_KEY = "artifact"

#: Positive verdicts (and the artifact identity they were computed for).
#: Keyed by ``(connection_id, artifact_sha256)`` so a hub upgrade always
#: re-checks immediately instead of waiting for the interval to expire.
_CACHE_TTL: dict[tuple[str, str], float] = {}
_CACHE_RESULT: dict[tuple[str, str], HelperEnsureResult] = {}

#: One lock per connection so two turns cannot install at the same time.
_LOCKS: dict[str, asyncio.Lock] = {}

#: The artifact directory is immutable inside a running image, so the loaded
#: (checksum-verified) artifact is cached and the warm path never re-hashes it.
_ARTIFACT: HelperArtifact | None = None


class HelperInstallError(Exception):
    """Named, user-safe install failure (code + message)."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class HelperArtifact:
    """The hub-pinned helper builds available on this machine."""

    version: str
    identity: str
    paths: dict[str, str] = field(default_factory=dict)
    sha256: dict[str, str] = field(default_factory=dict)

    def for_arch(self, arch: str) -> tuple[str, str]:
        path = self.paths.get(arch)
        digest = self.sha256.get(arch)
        if not path or not digest:
            raise HelperInstallError(
                "helper_artifact_missing",
                f"The hub has no helper artifact for {arch}.",
            )
        return path, digest


@dataclass(frozen=True)
class HelperEnsureResult:
    """Outcome of one ensure call."""

    action: str
    version: str | None = None
    from_version: str | None = None
    code: str | None = None
    message: str = ""
    installed_at: datetime | None = None
    platform: str | None = None
    sha256: str | None = None

    @property
    def ok(self) -> bool:
        return self.action != ACTION_FAILED

    @property
    def changed(self) -> bool:
        return self.action in (ACTION_INSTALLED, ACTION_UPDATED)


# ---------------------------------------------------------------------------
# Cache helpers (unit-tested directly)
# ---------------------------------------------------------------------------


def clear_helper_cache() -> None:
    """Drop every cached verdict and the artifact cache (tests, reloads)."""

    global _ARTIFACT
    _CACHE_TTL.clear()
    _CACHE_RESULT.clear()
    _LOCKS.clear()
    _ARTIFACT = None


def _cache_key(connection_id: str, artifact: HelperArtifact) -> tuple[str, str]:
    """Cache identity: the connection plus the exact artifact the hub ships.

    A hub upgrade changes the artifact identity, so the interval never hides a
    stale helper after an upgrade.
    """

    return (str(connection_id), artifact.identity)


def _cache_get(key: tuple[str, str]) -> HelperEnsureResult | None:
    expires = _CACHE_TTL.get(key)
    if expires is None:
        return None
    if expires <= time.monotonic():
        _CACHE_TTL.pop(key, None)
        _CACHE_RESULT.pop(key, None)
        return None
    return _CACHE_RESULT.get(key)


def _cache_put(key: tuple[str, str], result: HelperEnsureResult) -> None:
    ttl = (
        max(int(settings.WORKSPACE_HELPER_RETRY_SECONDS), 1)
        if result.action == ACTION_FAILED
        else max(int(settings.WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS), 1)
    )
    _CACHE_TTL[key] = time.monotonic() + ttl
    _CACHE_RESULT[key] = result


def _lock_for(connection_id: str) -> asyncio.Lock:
    lock = _LOCKS.get(str(connection_id))
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[str(connection_id)] = lock
    return lock


# ---------------------------------------------------------------------------
# Artifact loading (no network, fully unit-tested)
# ---------------------------------------------------------------------------


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        digest, name = parts
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest.lower()):
            sums[name.lstrip("*")] = digest.lower()
    return sums


def load_artifact(*, refresh: bool = False) -> HelperArtifact:
    """Load and checksum the hub-pinned artifacts.

    The result is cached for the life of the process because the artifact
    directory is baked into the image.  Raises :class:`HelperInstallError` with
    ``helper_artifact_missing`` when the directory, ``VERSION`` or
    ``SHA256SUMS`` is absent, and ``helper_artifact_invalid`` when a checksum
    does not match.
    """

    global _ARTIFACT
    if _ARTIFACT is not None and not refresh:
        return _ARTIFACT

    directory = (settings.WORKSPACE_HELPER_ARTIFACT_DIR or "").strip()
    if not directory:
        raise HelperInstallError(
            "helper_artifact_missing",
            "No helper artifact directory is configured.",
        )
    if not os.path.isdir(directory):
        raise HelperInstallError(
            "helper_artifact_missing",
            "The hub's helper artifact directory does not exist.",
        )

    version_path = os.path.join(directory, "VERSION")
    sums_path = os.path.join(directory, "SHA256SUMS")
    try:
        with open(version_path, "r", encoding="utf-8") as handle:
            version = handle.read().strip()
    except OSError as exc:
        raise HelperInstallError(
            "helper_artifact_missing", "The helper artifact VERSION file is missing."
        ) from exc
    if not version:
        raise HelperInstallError(
            "helper_artifact_invalid", "The helper artifact VERSION file is empty."
        )

    try:
        with open(sums_path, "r", encoding="utf-8") as handle:
            sums = _parse_sums(handle.read())
    except OSError as exc:
        raise HelperInstallError(
            "helper_artifact_missing", "The helper SHA256SUMS file is missing."
        ) from exc

    paths: dict[str, str] = {}
    digests: dict[str, str] = {}
    for arch, filename in _ARTIFACT_FILENAMES.items():
        path = os.path.join(directory, filename)
        if not os.path.isfile(path):
            continue
        expected = sums.get(filename)
        if not expected:
            raise HelperInstallError(
                "helper_artifact_invalid",
                f"SHA256SUMS does not list {filename}.",
            )
        actual = _sha256_file(path)
        if actual != expected:
            raise HelperInstallError(
                "helper_artifact_invalid",
                f"The {filename} checksum does not match SHA256SUMS.",
            )
        paths[arch] = path
        digests[arch] = actual

    if not paths:
        raise HelperInstallError(
            "helper_artifact_missing",
            "The hub has no helper artifact for a supported Linux architecture.",
        )

    identity_seed = f"{version}:" + ",".join(
        f"{arch}={digests[arch]}" for arch in sorted(digests)
    )
    identity = hashlib.sha256(identity_seed.encode("utf-8")).hexdigest()[:32]

    artifact = HelperArtifact(
        version=version, identity=identity, paths=paths, sha256=digests
    )
    _ARTIFACT = artifact
    return artifact


# ---------------------------------------------------------------------------
# Remote phases
# ---------------------------------------------------------------------------


def _parse_target(stdout: str | bytes | None) -> tuple[str, str, str]:
    """Return ``(home, os_name, machine)`` from the detect command output."""

    text = stdout.decode("utf-8", "replace") if isinstance(stdout, bytes) else (stdout or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3:
        raise HelperInstallError(
            "helper_platform_unsupported",
            "The remote host did not report its platform.",
        )
    home, os_name, machine = lines[0], lines[1], lines[2]
    if not home.startswith("/"):
        raise HelperInstallError(
            "helper_platform_unsupported",
            "The remote host did not report an absolute home directory.",
        )
    return home, os_name, machine


def _probe_remote(stdout: str | bytes | None) -> tuple[str | None, str | None]:
    """Return ``(version, protocol)`` from ``--version`` output."""

    version = workspace_ssh.parse_helper_version(stdout)
    protocol = workspace_ssh.parse_helper_protocol(stdout)
    return version, protocol


def normalize_version(value: str | None) -> str | None:
    """Compare the version, not the display prefix.

    ``--version`` prints ``phub-remote 1.2.3`` while the artifact's VERSION file
    holds ``1.2.3`` (a release tag) — both sides are reduced to the bare value.
    """

    if not value:
        return None
    text = str(value).strip()
    prefix = f"{settings.WORKSPACE_HELPER_BINARY} "
    if text.startswith(prefix):
        text = text[len(prefix):]
    return text.strip() or None


async def _run(
    connection: asyncssh.SSHClientConnection,
    command: str,
    *,
    timeout: float,
) -> asyncssh.SSHCompletedProcess:
    return await asyncio.wait_for(connection.run(command, check=False), timeout=timeout)


async def _detect_target(
    connection: asyncssh.SSHClientConnection, *, timeout: float
) -> tuple[str, str, str]:
    result = await _run(
        connection, 'printf "%s\\n" "$HOME"; uname -s; uname -m', timeout=timeout
    )
    if result.exit_status != 0:
        raise HelperInstallError(
            "helper_platform_unsupported",
            "The remote host could not report its platform.",
        )
    return _parse_target(result.stdout)


async def _read_receipt(
    connection: asyncssh.SSHClientConnection, home: str, *, timeout: float
) -> str | None:
    """Return the sha256 recorded in the remote install receipt, if readable."""

    path = f"{home}/{_RECEIPT_PATH}"
    try:
        async with connection.start_sftp_client() as sftp:
            async with sftp.open(path, "r") as handle:
                raw = await asyncio.wait_for(handle.read(), timeout=timeout)
    except Exception:  # noqa: BLE001 - receipt is a confirmation, not a gate
        logger.debug("Helper install receipt not readable at %s", path)
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    digest = payload.get("sha256") if isinstance(payload, dict) else None
    return str(digest).lower() if digest else None


async def _push_and_install(
    connection: asyncssh.SSHClientConnection,
    *,
    path: str,
    digest: str,
    home: str,
    timeout: float,
) -> None:
    """Upload the local artifact, run ``install`` and confirm the receipt."""

    tmp_result = await _run(connection, "mktemp -d", timeout=timeout)
    tmp_dir = (tmp_result.stdout or "").strip()
    if tmp_result.exit_status != 0 or not tmp_dir.startswith("/"):
        raise HelperInstallError(
            "helper_install_failed",
            "The remote host could not create a temporary directory.",
        )

    uploaded = f"{tmp_dir}/phub-remote"
    try:
        async with connection.start_sftp_client() as sftp:
            await asyncio.wait_for(sftp.put(path, uploaded), timeout=timeout)
            await asyncio.wait_for(sftp.chmod(uploaded, 0o700), timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise HelperInstallError(
            "helper_install_denied",
            "The helper binary could not be uploaded to the remote host.",
        ) from exc

    try:
        result = await _run(
            connection,
            f'{shlex.quote(uploaded)} install --prefix "$HOME/.local/bin"',
            timeout=timeout,
        )
        if result.exit_status != 0:
            detail = ((result.stderr or "") if isinstance(result.stderr, str) else "").strip()
            raise HelperInstallError(
                "helper_install_denied",
                "The helper install command failed on the remote host"
                + (f": {detail[:200]}" if detail else "."),
            )

        receipt = await _read_receipt(connection, home, timeout=timeout)
        if receipt is not None and receipt != digest:
            raise HelperInstallError(
                "helper_install_verify_failed",
                "The remote install receipt does not match the pushed artifact.",
            )
    finally:
        try:
            await _run(connection, f"rm -rf {shlex.quote(tmp_dir)}", timeout=timeout)
        except Exception:  # noqa: BLE001 - cleanup is best effort
            logger.debug("Could not remove remote helper staging dir %s", tmp_dir)


async def _install_locked(
    connection: asyncssh.SSHClientConnection,
    artifact: HelperArtifact,
    *,
    timeout: float,
) -> HelperEnsureResult:
    home, os_name, machine = await _detect_target(connection, timeout=timeout)
    platform = f"{os_name.lower()}/{machine}"
    if os_name.lower() != "linux":
        raise HelperInstallError(
            "helper_platform_unsupported",
            "Only Linux workspace hosts are supported by the helper.",
        )
    arch = _ARCH_ALIASES.get(machine.lower())
    if arch is None:
        raise HelperInstallError(
            "helper_platform_unsupported",
            f"Unsupported workspace architecture {machine}.",
        )
    path, digest = artifact.for_arch(arch)

    probe = await _run(
        connection,
        f'PATH="$HOME/.local/bin:$PATH" {shlex.quote(settings.WORKSPACE_HELPER_BINARY)} --version',
        timeout=timeout,
    )
    current_version: str | None = None
    current_protocol: str | None = None
    if probe.exit_status == 0:
        current_version, current_protocol = _probe_remote(probe.stdout)
    if (
        normalize_version(current_version) == normalize_version(artifact.version)
        and current_protocol == settings.WORKSPACE_HELPER_PROTOCOL
    ):
        # The version matches, but a rebuild can reuse the same version.  The
        # install receipt records the exact binary the hub wrote, so an
        # unreadable or matching receipt means "leave it alone" and a
        # different digest means "replace it".
        receipt = await _read_receipt(connection, home, timeout=timeout)
        if receipt is None or receipt == digest:
            return HelperEnsureResult(
                action=ACTION_UNCHANGED,
                version=current_version,
                platform=platform,
                sha256=receipt or digest,
            )

    action = ACTION_UPDATED if current_version else ACTION_INSTALLED
    await _push_and_install(
        connection, path=path, digest=digest, home=home, timeout=timeout
    )

    verify = await _run(
        connection,
        f'PATH="$HOME/.local/bin:$PATH" {shlex.quote(settings.WORKSPACE_HELPER_BINARY)} --version',
        timeout=timeout,
    )
    version, protocol = _probe_remote(verify.stdout) if verify.exit_status == 0 else (None, None)
    if (
        normalize_version(version) != normalize_version(artifact.version)
        or protocol != settings.WORKSPACE_HELPER_PROTOCOL
    ):
        raise HelperInstallError(
            "helper_install_verify_failed",
            "The installed helper does not report the expected version.",
        )

    return HelperEnsureResult(
        action=action,
        version=version,
        from_version=current_version,
        platform=platform,
        installed_at=datetime.now(timezone.utc),
        sha256=digest,
    )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _failure(code: str, message: str) -> HelperEnsureResult:
    return HelperEnsureResult(action=ACTION_FAILED, code=code, message=message[:400])


def apply_helper_state(
    connection: WorkspaceConnection,
    result: HelperEnsureResult,
    *,
    now: datetime | None = None,
) -> None:
    """Copy an ensure verdict onto an already-loaded connection row.

    Used by callers that own the connection transaction (the connection test)
    so the row is written once, by one session.  Returns nothing; the caller
    commits.
    """

    now = now or datetime.now(timezone.utc)
    connection.helper_checked_at = now
    if result.ok:
        connection.helper_version = result.version or connection.helper_version
        connection.helper_protocol = settings.WORKSPACE_HELPER_PROTOCOL
        connection.helper_sha256 = result.sha256 or connection.helper_sha256
        if result.changed:
            connection.helper_installed_at = result.installed_at or now
        connection.last_error = None
    else:
        connection.last_error = f"{result.code}: {result.message}"[:1000]


async def _audit_result(
    connection_id: str,
    tenant_id: str | None,
    user_id: str | None,
    result: HelperEnsureResult,
) -> None:
    """Write the one install/failure audit row (own session, no state write)."""

    if not (result.changed or result.action == ACTION_FAILED):
        return
    try:
        async with AsyncSessionLocal() as session:
            actor = await audit_service.resolve_audit_actor(session, user_id)
            if actor is None:
                return
            payload = {
                "action": result.action,
                "from_version": result.from_version,
                "to_version": result.version,
                "platform": result.platform,
                "code": result.code,
            }
            await audit_service.write_audit_log(
                session,
                actor=actor,
                action=AUDIT_INSTALLED if result.ok else AUDIT_FAILED,
                target_type=workspace_audit.TARGET_TYPE,
                target_id=connection_id,
                payload={k: v for k, v in payload.items() if v is not None},
                tenant_id=tenant_id,
            )
    except Exception:  # noqa: BLE001 - bookkeeping never breaks a turn
        logger.warning(
            "Could not audit helper state for connection %s", connection_id,
            exc_info=True,
        )


async def _persist(
    connection_id: str,
    user_id: str | None,
    result: HelperEnsureResult,
) -> None:
    """Record the outcome on the connection and audit a real install attempt."""

    try:
        async with AsyncSessionLocal() as session:
            row = await session.get(WorkspaceConnection, connection_id)
            if row is None:
                return
            apply_helper_state(row, result)
            await session.commit()
            tenant_id = row.tenant_id
    except Exception:  # noqa: BLE001 - bookkeeping never breaks a turn
        logger.warning(
            "Could not persist helper state for connection %s", connection_id,
            exc_info=True,
        )
        return

    await _audit_result(connection_id, tenant_id, user_id, result)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def unchanged_verdict(
    version: str | None, protocol: str | None
) -> HelperEnsureResult | None:
    """Return an ``unchanged`` verdict when a probe already matches the hub.

    The connection test runs a probe first; when that probe reports the exact
    version and protocol the hub ships there is nothing left to do, so the test
    does not pay for a second SSH connection.  ``None`` means "ask the ensure
    step" (missing/stale helper, or the hub artifact cannot be read).
    """

    try:
        artifact = load_artifact()
    except Exception:  # noqa: BLE001 - the ensure step reports this properly
        return None
    if (
        normalize_version(version) == normalize_version(artifact.version)
        and protocol == settings.WORKSPACE_HELPER_PROTOCOL
    ):
        return HelperEnsureResult(action=ACTION_UNCHANGED, version=version)
    return None


async def ensure_remote_helper(
    *,
    connection: WorkspaceConnection,
    credential: WorkspaceConnectionCredential,
    host_key: asyncssh.SSHKey | None,
    user_id: str | None,
    persist: bool = True,
    force: bool = False,
) -> HelperEnsureResult:
    """Install or update the remote helper when it is missing or stale.

    Never raises: every failure is returned as ``action="failed"`` with a named
    ``code`` so the caller can keep the session running and surface the reason.

    ``persist=False`` skips the state write and lets the caller apply the
    verdict with :func:`apply_helper_state` inside its own transaction (the
    connection test does this so one session owns the row).  The audit row is
    written either way.

    ``force=True`` ignores cached verdicts — an explicit user action ("Test")
    must reflect the machine as it is now, including a helper removed by hand.
    """

    async def _record(result: HelperEnsureResult) -> None:
        if persist:
            await _persist(connection.id, user_id, result)
        else:
            await _audit_result(
                connection.id, connection.tenant_id, user_id, result
            )

    if not settings.WORKSPACE_HELPER_AUTO_INSTALL:
        return HelperEnsureResult(action=ACTION_SKIPPED, code="auto_install_disabled")

    # A broken artifact directory is a hub-side fact, not a per-turn event:
    # remember the failure for the retry interval so a misconfigured deployment
    # does not write a row and log a warning on every turn.
    failure_key = (str(connection.id), ARTIFACT_FAILURE_KEY)
    if not force:
        cached_failure = _cache_get(failure_key)
        if cached_failure is not None:
            return cached_failure

    try:
        artifact = load_artifact()
    except HelperInstallError as exc:
        result = _failure(exc.code, exc.message)
        await _record(result)
        _cache_put(failure_key, result)
        return result
    except Exception:  # noqa: BLE001 - never break a turn
        logger.warning("Helper artifact load failed", exc_info=True)
        result = _failure("helper_artifact_invalid", "The helper artifact is unreadable.")
        await _record(result)
        _cache_put(failure_key, result)
        return result

    key = _cache_key(connection.id, artifact)
    if not force:
        cached = _cache_get(key)
        if cached is not None:
            return cached

    lock = _lock_for(connection.id)
    async with lock:
        if not force:
            cached = _cache_get(key)
            if cached is not None:
                return cached

        timeout = float(max(int(settings.WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS), 1))
        ssh: asyncssh.SSHClientConnection | None = None
        try:
            ssh, _observed = await workspace_ssh.connect_for_helper(
                host=connection.host,
                port=int(connection.port),
                ssh_user=connection.ssh_user,
                private_key=credential.private_key,
                passphrase=credential.passphrase,
                pinned_fingerprint=connection.host_key_fingerprint,
                connect_timeout=float(
                    max(int(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS), 1)
                ),
                host_key=host_key,
            )
            result = await asyncio.wait_for(
                _install_locked(ssh, artifact, timeout=timeout), timeout=timeout
            )
        except workspace_ssh.WorkspaceProbeError as exc:
            result = _failure(exc.code, exc.message)
        except HelperInstallError as exc:
            result = _failure(exc.code, exc.message)
        except asyncio.TimeoutError:
            result = _failure(
                "helper_install_timeout",
                "The helper install did not finish in time.",
            )
        except Exception:  # noqa: BLE001 - fail open, never break the turn
            logger.warning(
                "Helper ensure failed for connection %s", connection.id, exc_info=True
            )
            result = _failure(
                "helper_install_failed", "The helper install failed unexpectedly."
            )
        finally:
            if ssh is not None:
                try:
                    ssh.close()
                except Exception:  # noqa: BLE001
                    logger.debug("Failed to close helper install connection")
                try:
                    await ssh.wait_closed()
                except Exception:  # noqa: BLE001
                    logger.debug("Failed to wait for helper install connection close")

        await _record(result)
        _cache_put(key, result)

        if result.ok:
            logger.info(
                "Remote helper %s on connection %s (version=%s from=%s)",
                result.action,
                connection.id,
                result.version,
                result.from_version,
            )
        else:
            logger.warning(
                "Remote helper install failed on connection %s: %s %s",
                connection.id,
                result.code,
                result.message,
            )
        return result
