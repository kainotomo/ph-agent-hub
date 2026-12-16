# =============================================================================
# PH Agent Hub — Remote Workspace Folder Browsing (Issue #720)
# =============================================================================
# Lists and verifies directories inside a workspace connection root over the
# hub's own verified SSH/SFTP path.  It reuses ``workspace_ssh`` exactly like
# ``workspace_helper`` does: pinned host key (fail closed), the caller's own
# SSH key, and the shared named-error mapping.  The remote ``phub-remote``
# helper is deliberately NOT involved, so browsing and validating a folder
# needs no helper install and no protocol bump.
#
# Rules:
#   * Symlinks below the root are refused everywhere (matching the helper's
#     openat2(RESOLVE_NO_SYMLINKS) rule).  The root itself may be a symlink:
#     it is resolved with sftp.realpath() before the component walk.
#   * Only directories and symlinks are listed; regular files are counted.
#   * Dot-entries are returned with ``hidden=True`` (never dropped).
#   * ``DEFINITIVE_CODES`` are facts about the folder and refuse a save;
#     every other code is a transport/pin/auth problem and only warns.
#   * This module must not import ``workspace_service`` (no import cycle).
# =============================================================================

from __future__ import annotations

import asyncio
import logging
import posixpath
import stat as stat_module
import time
from dataclasses import dataclass

import asyncssh

from ..core.config import settings
from . import workspace_ssh

logger = logging.getLogger(__name__)

#: Codes that prove the folder itself is wrong (refuse the write, HTTP 400).
DEFINITIVE_CODES = frozenset(
    {
        "folder_not_found",
        "folder_not_directory",
        "folder_symlink",
        "folder_outside_root",
        "folder_permission_denied",
    }
)

#: Successful listings only, keyed by (connection, updated_at, path).
_CACHE_TTL: dict[tuple, float] = {}
_CACHE_RESULT: dict[tuple, "FolderListing"] = {}


@dataclass(frozen=True)
class FolderEntry:
    """One sub-folder (or symlink) of a listed directory."""

    name: str
    path: str  # relative to the connection root
    hidden: bool
    is_symlink: bool
    selectable: bool  # False for symlinks


@dataclass(frozen=True)
class FolderListing:
    """Result of one folder listing or verification."""

    ok: bool
    code: str | None = None
    message: str = ""
    path: str = ""  # normalised relative path, "" = the root itself
    absolute_path: str = ""  # connection.root_path + "/" + path (display)
    parent: str | None = None  # None at the root or for a single segment
    is_repo: bool = False
    file_count: int = 0
    entries: tuple[FolderEntry, ...] = ()
    truncated: bool = False


class _FolderError(Exception):
    """Internal named error (code + safe message)."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# Cache helpers (unit-tested directly)
# ---------------------------------------------------------------------------


def clear_folder_cache() -> None:
    """Drop every cached listing (tests, connection changes)."""

    _CACHE_TTL.clear()
    _CACHE_RESULT.clear()


def _cache_key(connection, credential, path: str) -> tuple:
    """Cache identity: connection + both rows' ``updated_at`` + path.

    A credential replacement or a connection edit changes ``updated_at``, so
    the entry invalidates itself without any hook.
    """

    return (
        str(connection.id),
        getattr(connection, "updated_at", None),
        getattr(credential, "updated_at", None),
        path,
    )


def _cache_get(key: tuple) -> FolderListing | None:
    expires = _CACHE_TTL.get(key)
    if expires is None:
        return None
    if expires <= time.monotonic():
        _CACHE_TTL.pop(key, None)
        _CACHE_RESULT.pop(key, None)
        return None
    return _CACHE_RESULT.get(key)


def _cache_put(key: tuple, listing: FolderListing) -> None:
    ttl = int(settings.WORKSPACE_FOLDER_CACHE_SECONDS)
    if ttl <= 0:
        return
    _CACHE_TTL[key] = time.monotonic() + ttl
    _CACHE_RESULT[key] = listing


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without network access)
# ---------------------------------------------------------------------------


def _is_directory(attrs) -> bool:
    """Mirror ``workspace_ssh.probe_connection``'s SFTP type check."""

    file_type = getattr(attrs, "type", None)
    permissions = getattr(attrs, "permissions", None) or 0
    if file_type is not None:
        return file_type == asyncssh.FILEXFER_TYPE_DIRECTORY
    return stat_module.S_ISDIR(permissions)


def _is_symlink(attrs) -> bool:
    file_type = getattr(attrs, "type", None)
    permissions = getattr(attrs, "permissions", None) or 0
    if file_type is not None:
        return file_type == asyncssh.FILEXFER_TYPE_SYMLINK
    return stat_module.S_ISLNK(permissions)


def _clean_relative_path(path: str | None) -> str:
    """Normalise a relative folder path; refuse ``..`` (definitive)."""

    text = str(path or "").strip()
    if not text or text == ".":
        return ""
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise _FolderError(
                "folder_outside_root",
                "The folder must stay inside the workspace root.",
            )
        parts.append(part)
    return "/".join(parts)


def _parent_of(rel_path: str) -> str | None:
    if not rel_path:
        return None
    parts = rel_path.split("/")
    if len(parts) < 2:
        return None
    return "/".join(parts[:-1])


def _failure(connection, rel_path: str, code: str, message: str) -> FolderListing:
    return FolderListing(
        ok=False,
        code=code,
        message=message,
        path=rel_path,
        absolute_path="",
        parent=None,
    )


def _entry_sort_key(entry: FolderEntry) -> tuple:
    """Visible folders first, then symlinks, then case-insensitive by name."""

    return (entry.hidden, entry.is_symlink, entry.name.lower())


# ---------------------------------------------------------------------------
# Remote phases
# ---------------------------------------------------------------------------


async def _realpath_root(sftp, root_path: str, *, timeout: float) -> str:
    try:
        resolved = await asyncio.wait_for(sftp.realpath(root_path), timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - mapped to a safe named error
        code, message = workspace_ssh.map_ssh_exception(exc)
        raise _FolderError(code, message) from exc
    text = str(resolved or "").strip()
    if not text.startswith("/"):
        raise _FolderError(
            "root_not_found", "The configured workspace root could not be resolved."
        )
    return text


async def _lstat(sftp, path: str, *, timeout: float):
    try:
        return await asyncio.wait_for(sftp.lstat(path), timeout=timeout)
    except asyncssh.SFTPNoSuchFile as exc:
        raise _FolderError(
            "folder_not_found", "That folder does not exist on the workspace host."
        ) from exc
    except asyncssh.SFTPPermissionDenied as exc:
        raise _FolderError(
            "folder_permission_denied",
            "The SSH user cannot access that folder.",
        ) from exc
    except Exception as exc:  # noqa: BLE001
        code, message = workspace_ssh.map_ssh_exception(exc)
        raise _FolderError(code, message) from exc


async def _readdir(sftp, path: str, *, timeout: float):
    try:
        return await asyncio.wait_for(sftp.readdir(path), timeout=timeout)
    except asyncssh.SFTPNoSuchFile as exc:
        raise _FolderError(
            "folder_not_found", "That folder does not exist on the workspace host."
        ) from exc
    except asyncssh.SFTPPermissionDenied as exc:
        raise _FolderError(
            "folder_permission_denied",
            "The SSH user cannot read that folder.",
        ) from exc
    except Exception as exc:  # noqa: BLE001
        code, message = workspace_ssh.map_ssh_exception(exc)
        raise _FolderError(code, message) from exc


async def _browse(sftp, connection, rel_path: str, *, timeout: float) -> FolderListing:
    """Resolve the root, walk the path component by component and list it."""

    root_real = await _realpath_root(sftp, connection.root_path, timeout=timeout)
    parts = [part for part in rel_path.split("/") if part]

    current = root_real
    for part in parts:
        target = posixpath.join(current, part)
        attrs = await _lstat(sftp, target, timeout=timeout)
        if _is_symlink(attrs):
            raise _FolderError(
                "folder_symlink",
                "Symlinks cannot be used as a workspace folder.",
            )
        if not _is_directory(attrs):
            raise _FolderError(
                "folder_not_directory", "The selected path is not a folder."
            )
        current = target

    base = root_real.rstrip("/")
    if parts and not (current == base or current.startswith(base + "/")):
        raise _FolderError(
            "folder_outside_root",
            "The folder resolves outside the workspace root.",
        )

    raw_entries = await _readdir(sftp, current, timeout=timeout)

    folders: list[FolderEntry] = []
    is_repo = False
    file_count = 0
    for item in raw_entries or ():
        name = str(getattr(item, "filename", "") or "")
        if name in ("", ".", ".."):
            continue
        attrs = getattr(item, "attrs", None)
        hidden = name.startswith(".")
        child_path = posixpath.join(rel_path, name) if rel_path else name
        if attrs is not None and _is_symlink(attrs):
            folders.append(
                FolderEntry(
                    name=name,
                    path=child_path,
                    hidden=hidden,
                    is_symlink=True,
                    selectable=False,
                )
            )
        elif attrs is not None and _is_directory(attrs):
            if name == ".git":
                is_repo = True
            folders.append(
                FolderEntry(
                    name=name,
                    path=child_path,
                    hidden=hidden,
                    is_symlink=False,
                    selectable=True,
                )
            )
        else:
            file_count += 1

    folders.sort(key=_entry_sort_key)
    cap = max(int(settings.WORKSPACE_FOLDER_LIST_MAX_ENTRIES), 1)
    truncated = len(folders) > cap
    entries = tuple(folders[:cap])

    return FolderListing(
        ok=True,
        code=None,
        message="",
        path=rel_path,
        absolute_path=(
            posixpath.join(connection.root_path, rel_path)
            if rel_path
            else connection.root_path
        ),
        parent=_parent_of(rel_path),
        is_repo=is_repo,
        file_count=file_count,
        entries=entries,
        truncated=truncated,
    )


async def _list_remote(*, connection, credential, rel_path: str) -> FolderListing:
    """One SSH connection + SFTP session; every failure becomes a listing."""

    timeout = float(max(int(settings.WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS), 1))
    connect_timeout = float(
        max(int(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS), 1)
    )
    ssh = None
    try:
        try:
            ssh, _observed = await workspace_ssh.connect_for_helper(
                host=connection.host,
                port=int(connection.port),
                ssh_user=connection.ssh_user,
                private_key=credential.private_key,
                passphrase=credential.passphrase,
                pinned_fingerprint=connection.host_key_fingerprint,
                connect_timeout=connect_timeout,
            )
        except workspace_ssh.WorkspaceProbeError as exc:
            return _failure(connection, rel_path, exc.code, exc.message)

        try:
            async with ssh.start_sftp_client() as sftp:
                return await _browse(sftp, connection, rel_path, timeout=timeout)
        except _FolderError as exc:
            return _failure(connection, rel_path, exc.code, exc.message)
        except Exception as exc:  # noqa: BLE001 - sftp subsystem/handshake
            code, message = workspace_ssh.map_ssh_exception(exc)
            return _failure(connection, rel_path, code, message)
    except asyncio.TimeoutError:
        return _failure(
            connection,
            rel_path,
            "timeout",
            "The workspace host did not answer in time.",
        )
    except Exception:  # noqa: BLE001 - never raise out of a browse
        logger.warning(
            "Workspace folder listing failed for connection %s",
            getattr(connection, "id", "?"),
            exc_info=True,
        )
        return _failure(
            connection,
            rel_path,
            "ssh_error",
            "The workspace host could not be read.",
        )
    finally:
        if ssh is not None:
            try:
                ssh.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to close workspace folder connection")
            try:
                await ssh.wait_closed()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to wait for workspace folder connection close")


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


async def list_folder(
    *,
    connection,
    credential,
    path: str,
    refresh: bool = False,
) -> FolderListing:
    """List one level of directories inside the connection root.

    Never raises for remote failures: the result carries ``ok=False`` and a
    named ``code`` (see ``DEFINITIVE_CODES`` for the subset that proves the
    folder itself is wrong).
    """

    try:
        rel_path = _clean_relative_path(path)
    except _FolderError as exc:
        return _failure(connection, str(path or ""), exc.code, exc.message)

    key = _cache_key(connection, credential, rel_path)
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached

    listing = await _list_remote(
        connection=connection, credential=credential, rel_path=rel_path
    )
    if listing.ok:
        _cache_put(key, listing)
    return listing


async def check_folder(*, connection, credential, path: str) -> FolderListing:
    """Verify a folder without returning its entries.

    Same resolution and same cache entry as :func:`list_folder`, so a folder
    the picker showed cannot fail verification for a different reason.
    """

    listing = await list_folder(
        connection=connection, credential=credential, path=path
    )
    if not listing.ok or not listing.entries:
        return listing
    return FolderListing(
        ok=True,
        code=None,
        message="",
        path=listing.path,
        absolute_path=listing.absolute_path,
        parent=listing.parent,
        is_repo=listing.is_repo,
        file_count=listing.file_count,
        entries=(),
        truncated=listing.truncated,
    )
