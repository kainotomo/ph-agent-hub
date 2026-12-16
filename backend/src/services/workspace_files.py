# =============================================================================
# PH Agent Hub — Remote Workspace File API (Issue #733)
# =============================================================================
# Read-only listing, stat and reads of files inside ONE SESSION'S workspace
# root, over the hub's own verified SSH/SFTP path (``workspace_ssh``: pinned
# host key, fail closed, the caller's own key).  The remote ``phub-remote``
# helper is deliberately NOT involved, and nothing here goes through the LLM
# tool channel or enters the model context.
#
# Confinement (the guarantee ``remote/internal/safefs`` gives the agent's
# helper, reproduced here because a client path is never trusted):
#   * a client path is always relative to the session workspace root; an
#     absolute path or any ``..`` segment is refused (``outside_workspace``);
#   * the root is resolved with ``realpath`` first (the root itself may be a
#     symlink) and the requested path is resolved with ``realpath`` too, then
#     checked to be inside the resolved root — so a symlink that leaves the
#     root is refused (``outside_workspace``);
#   * a symlink that stays inside the root is followed.  This is a deliberate
#     difference from folder browsing (Issue #720), which refuses every
#     symlink because the stored folder is handed to the helper;
#   * symlink entries in a listing are reported as ``other`` (no per-entry
#     resolution), so one directory listing stays one round trip.
#
# Every failure is a :class:`WorkspaceFileError` carrying a stable ``code`` in
# the JSON body; the HTTP status follows the code tables below.  File contents
# are never logged, and no absolute path other than the requested entry's own
# is returned.
# =============================================================================

from __future__ import annotations

import asyncio
import logging
import mimetypes
import posixpath
import re
import stat as stat_module
from dataclasses import dataclass
from typing import Any

import asyncssh

from ..core.config import settings
from ..core.exceptions import AppException
from . import workspace_ssh

logger = logging.getLogger(__name__)

#: Codes that describe the path the client asked for, and their HTTP status.
LOCAL_STATUS: dict[str, int] = {
    "not_found": 404,
    "outside_workspace": 400,
    "invalid_path": 400,
    "not_directory": 400,
    "not_file": 400,
    "not_text": 415,
    "too_large": 413,
    "permission_denied": 403,
    "no_workspace": 400,
    "credential_missing": 400,
    "connection_disabled": 409,
}

#: Codes that come from the workspace host / transport, i.e. everything
#: ``workspace_ssh.map_ssh_exception`` and ``connect_for_helper`` produce.
TRANSPORT_STATUS: dict[str, int] = {
    "timeout": 504,
    "host_key_unpinned": 409,
    "host_key_mismatch": 502,
    "invalid_host_key_fingerprint": 400,
    "key_passphrase_required": 400,
    "invalid_private_key": 400,
    "invalid_passphrase": 400,
    "auth_failed": 502,
    "dns_lookup_failed": 502,
    "connection_refused": 502,
    "handshake_failed": 502,
    "ssh_error": 502,
    "root_not_found": 502,
    "root_permission_denied": 403,
    "root_not_directory": 502,
    "root_unavailable": 502,
}

#: Status for a transport code we did not name explicitly.
TRANSPORT_FALLBACK_STATUS = 502

#: Longest relative path accepted from the client.
MAX_RELATIVE_PATH = 1024

#: Safe wording for the two "missing" codes (path vs configured root).
_MISSING_MESSAGES = {
    "not_found": "That path does not exist in this workspace.",
    "root_not_found": "The workspace root does not exist on the workspace host.",
}


class WorkspaceFileError(AppException):
    """Named file-API failure: ``{"detail": message, "code": code, …}``.

    Raised from the service layer and rendered by the app's existing
    ``AppException`` handler, so the browser gets the same
    ``detail`` + extra-keys shape as the rest of the API and never a stack.
    """

    def __init__(self, code: str, message: str, *, path: str | None = None):
        status = LOCAL_STATUS.get(code) or TRANSPORT_STATUS.get(
            code, TRANSPORT_FALLBACK_STATUS
        )
        extra: dict[str, Any] = {"code": code}
        if path is not None:
            extra["path"] = path
        super().__init__(message, status_code=status, extra=extra)

    @property
    def code(self) -> str:
        return str(self.extra.get("code") or "")

    @property
    def transport(self) -> bool:
        """True when the failure is about the host/connection, not the path."""

        return self.code not in LOCAL_STATUS


# ---------------------------------------------------------------------------
# Result shapes (all frozen: one result per call, never mutated)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileEntry:
    """One child of a listed directory."""

    name: str
    type: str  # "file" | "directory" | "other"
    size: int | None  # bytes for a regular file, None otherwise


@dataclass(frozen=True)
class FileListing:
    path: str  # relative to the session workspace root, "" = the root
    absolute_path: str
    entries: tuple[FileEntry, ...]
    truncated: bool


@dataclass(frozen=True)
class FileStat:
    path: str
    absolute_path: str
    kind: str  # "file" | "directory" | "other"
    size: int | None
    version: str  # opaque equality token (mtime + size)


@dataclass(frozen=True)
class FileTextPage:
    path: str
    offset: int  # 1-based, echoed
    text: str
    lines: int  # lines returned in this page
    eof: bool
    version: str
    total_lines: int
    size: int  # bytes read (the whole file)


@dataclass(frozen=True)
class FileBytes:
    path: str
    absolute_path: str
    content: bytes
    content_type: str
    size: int
    version: str


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without network access)
# ---------------------------------------------------------------------------

_NATURAL_RE = re.compile(r"(\d+)")


def natural_key(name: str) -> tuple:
    """Case-insensitive natural sort key: ``file2`` sorts before ``file10``."""

    parts: list[tuple[int, int, str]] = []
    for chunk in _NATURAL_RE.split(name or ""):
        if not chunk:
            continue
        if chunk.isdigit():
            parts.append((0, int(chunk), ""))
        else:
            parts.append((1, 0, chunk.casefold()))
    return tuple(parts)


def clean_client_path(path: str | None, *, allow_empty: bool = True) -> str:
    """Normalise a client path relative to the session workspace root.

    Refuses control characters and over-long paths (``invalid_path``), and an
    absolute path or any ``..`` component (``outside_workspace``).  The value
    is walk input only: the remote resolution still confines the result.
    """

    text = "" if path is None else str(path)
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise WorkspaceFileError(
            "invalid_path", "The path contains invalid characters."
        )
    text = text.strip()
    if len(text) > MAX_RELATIVE_PATH:
        raise WorkspaceFileError("invalid_path", "The path is too long.")
    if text.startswith("/"):
        raise WorkspaceFileError(
            "outside_workspace",
            "Paths are relative to the session workspace root.",
        )
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise WorkspaceFileError(
                "outside_workspace",
                "The path must stay inside the session workspace root.",
            )
        parts.append(part)
    clean = "/".join(parts)
    if not clean and not allow_empty:
        raise WorkspaceFileError("invalid_path", "A path is required.")
    return clean


def join_root(root_path: str, rel_path: str | None) -> str:
    """Join an absolute root and a relative path (never normalises ``..``)."""

    base = str(root_path or "").rstrip("/")
    rel = str(rel_path or "").strip("/")
    if not rel or rel == ".":
        return base or "/"
    return f"{base}/{rel}" if base else f"/{rel}"


def absolute_root(root_path: str, session_path: str | None) -> str:
    """The session's workspace root: connection root + ``workspace_path``."""

    return join_root(root_path, session_path)


def _inside(root_real: str, target_real: str) -> bool:
    """Containment test on already-resolved absolute paths.

    Both sides are normalised again before comparing: an SFTP server that
    answers ``realpath`` with a non-canonical value (``/srv/app/../etc``) must
    not slip past a plain prefix test.
    """

    root = posixpath.normpath(str(root_real or "") or "/").rstrip("/")
    target = posixpath.normpath(str(target_real or "") or "/")
    if not root:
        return target.startswith("/")
    return target == root or target.startswith(root + "/")


def _kind(attrs) -> str:
    """Classify SFTP attributes as ``file`` | ``directory`` | ``other``."""

    if attrs is None:
        return "other"
    file_type = getattr(attrs, "type", None)
    permissions = getattr(attrs, "permissions", None) or 0
    if file_type == asyncssh.FILEXFER_TYPE_DIRECTORY:
        return "directory"
    if file_type == asyncssh.FILEXFER_TYPE_REGULAR:
        return "file"
    if file_type:
        # symlink, special (fifo/socket/device) or anything else.
        return "other"
    if stat_module.S_ISDIR(permissions):
        return "directory"
    if stat_module.S_ISREG(permissions):
        return "file"
    return "other"


def _file_size(attrs, kind: str) -> int | None:
    if kind != "file" or attrs is None:
        return None
    try:
        return int(getattr(attrs, "size", 0) or 0)
    except (TypeError, ValueError):
        return None


def _version(attrs) -> str:
    """Opaque equality token: mtime + size, never compared as a timestamp."""

    return (
        f"{int(getattr(attrs, 'mtime', 0) or 0)}:"
        f"{int(getattr(attrs, 'size', 0) or 0)}"
    )


def _split_lines(text: str) -> list[str]:
    """Split like the host ``read_file`` tool: no phantom trailing line."""

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _page_limit(limit: int | None) -> int:
    """Clamp ``limit`` to the server page size; ``None`` uses the default."""

    maximum = max(int(settings.WORKSPACE_FILES_READ_MAX_LINES), 1)
    default = min(
        max(int(settings.WORKSPACE_FILES_READ_DEFAULT_LINES), 1), maximum
    )
    if limit is None:
        return default
    return max(min(int(limit), maximum), 1)


def _read_cap() -> int:
    return max(int(settings.WORKSPACE_FILES_READ_MAX_BYTES), 1)


def _bytes_cap() -> int:
    return max(int(settings.WORKSPACE_FILES_BYTES_MAX_BYTES), 1)


def _too_large(limit: int, *, rel_path: str) -> WorkspaceFileError:
    return WorkspaceFileError(
        "too_large",
        f"That file is larger than the {limit} byte limit for this endpoint.",
        path=rel_path,
    )


def _decode_text(raw: bytes, *, rel_path: str) -> str:
    """Decode UTF-8 strictly; binary or invalid bytes are ``not_text``."""

    if b"\x00" in raw:
        raise WorkspaceFileError(
            "not_text", "That file is binary, not UTF-8 text.", path=rel_path
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise WorkspaceFileError(
            "not_text", "That file is not valid UTF-8 text.", path=rel_path
        ) from exc


#: Suffixes the preview renders, so a suffix never leans on the host's
#: ``/etc/mime.types`` (which maps e.g. ``.ts`` to ``video/mp2t``).
_EXPLICIT_TYPES = {
    ".astro": "text/plain",
    ".bat": "text/plain",
    ".c": "text/x-c",
    ".cfg": "text/plain",
    ".conf": "text/plain",
    ".cpp": "text/x-c",
    ".cs": "text/plain",
    ".css": "text/css",
    ".csv": "text/csv",
    ".env": "text/plain",
    ".go": "text/x-go",
    ".h": "text/x-c",
    ".html": "text/html",
    ".ini": "text/plain",
    ".java": "text/x-java",
    ".js": "text/javascript",
    ".json": "application/json",
    ".jsx": "text/javascript",
    ".kt": "text/plain",
    ".log": "text/plain",
    ".markdown": "text/markdown",
    ".md": "text/markdown",
    ".mjs": "text/javascript",
    ".php": "text/plain",
    ".properties": "text/plain",
    ".py": "text/x-python",
    ".rb": "text/x-ruby",
    ".rs": "text/x-rust",
    ".scss": "text/x-scss",
    ".sh": "text/x-sh",
    ".sql": "application/sql",
    ".toml": "application/toml",
    ".ts": "text/plain",
    ".tsx": "text/plain",
    ".txt": "text/plain",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
}


def content_type_for(name: str) -> str:
    """Content type from the suffix; unknown suffixes are octet-stream.

    Only the known suffixes in ``_EXPLICIT_TYPES`` are trusted outright; every
    other suffix asks ``mimetypes``, and a host whose mime database is missing
    or unreadable answers octet-stream instead of failing the download.
    """

    suffix = posixpath.splitext(name or "")[1].lower()
    if suffix in _EXPLICIT_TYPES:
        return _EXPLICIT_TYPES[suffix]
    try:
        guessed, _encoding = mimetypes.guess_type(name or "")
    except Exception:  # noqa: BLE001 - an unreadable mime.types is not fatal
        logger.debug("mimetypes database unavailable; using octet-stream")
        guessed = None
    return guessed or "application/octet-stream"


# ---------------------------------------------------------------------------
# Remote phases
# ---------------------------------------------------------------------------


async def _sftp_call(coro, *, rel_path: str, missing: str = "not_found"):
    """Await one SFTP call and map every failure to a named file error."""

    try:
        return await coro
    except WorkspaceFileError:
        raise
    except asyncio.TimeoutError as exc:
        raise WorkspaceFileError(
            "timeout",
            "The workspace host did not answer in time.",
            path=rel_path,
        ) from exc
    except asyncssh.SFTPNoSuchFile as exc:
        raise WorkspaceFileError(
            missing,
            _MISSING_MESSAGES.get(
                missing, "That path does not exist in this workspace."
            ),
            path=rel_path,
        ) from exc
    except asyncssh.SFTPPermissionDenied as exc:
        raise WorkspaceFileError(
            "permission_denied",
            "The SSH user cannot access that path.",
            path=rel_path,
        ) from exc
    except Exception as exc:  # noqa: BLE001 - mapped to a safe named error
        code, message = workspace_ssh.map_ssh_exception(exc)
        raise WorkspaceFileError(code, message, path=rel_path) from exc


async def _realpath(sftp, path: str, *, timeout: float) -> str:
    """Resolve one absolute path on the host (symlinks included)."""

    resolved = await _sftp_call(
        asyncio.wait_for(sftp.realpath(path), timeout=timeout),
        rel_path="",
        missing="root_not_found",
    )
    text = str(resolved or "").strip()
    if not text.startswith("/"):
        raise WorkspaceFileError(
            "root_not_found",
            "The workspace root could not be resolved on the host.",
        )
    return text


async def _resolve(
    sftp, root_real: str, rel_path: str, *, timeout: float
) -> tuple[str, Any]:
    """Resolve a client path to (absolute real path, attrs), confined.

    The root is already resolved.  The requested path is resolved with
    ``realpath`` so a symlink inside the root is followed, then checked to be
    inside the resolved root: a symlink that leaves it is refused.
    """

    target = posixpath.join(root_real, rel_path) if rel_path else root_real
    real = await _sftp_call(
        asyncio.wait_for(sftp.realpath(target), timeout=timeout),
        rel_path=rel_path,
    )
    real = str(real or "").strip()
    if not _inside(root_real, real):
        raise WorkspaceFileError(
            "outside_workspace",
            "That path resolves outside the session workspace root.",
            path=rel_path,
        )
    attrs = await _sftp_call(
        asyncio.wait_for(sftp.stat(real), timeout=timeout),
        rel_path=rel_path,
    )
    return real, attrs


async def _readdir(sftp, absolute: str, *, rel_path: str, timeout: float):
    raw = await _sftp_call(
        asyncio.wait_for(sftp.readdir(absolute), timeout=timeout),
        rel_path=rel_path,
    )
    return list(raw or ())


async def _read_all(
    sftp, absolute: str, cap: int, *, rel_path: str, timeout: float
) -> bytes:
    """Read at most ``cap`` bytes; more than that is ``too_large``."""

    handle = await _sftp_call(
        asyncio.wait_for(sftp.open(absolute, "rb", encoding=None), timeout=timeout),
        rel_path=rel_path,
    )
    try:
        raw = await _sftp_call(
            asyncio.wait_for(handle.read(cap + 1), timeout=timeout),
            rel_path=rel_path,
        )
    finally:
        try:
            await handle.close()
        except Exception:  # noqa: BLE001 - best-effort cleanup
            logger.debug("Failed to close a workspace file handle")
    data = raw if isinstance(raw, bytes) else str(raw or "").encode("utf-8")
    if len(data) > cap:
        raise _too_large(cap, rel_path=rel_path)
    return data


async def _run(*, connection, credential, operation) -> Any:
    """One verified SSH connection + SFTP session; every failure is named."""

    op_timeout = float(max(int(settings.WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS), 1))
    connect_timeout = float(
        max(int(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS), 1)
    )
    deadline = float(max(int(settings.WORKSPACE_FILES_CALL_TIMEOUT_SECONDS), 1))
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
            raise WorkspaceFileError(exc.code, exc.message) from exc

        try:
            async with ssh.start_sftp_client() as sftp:
                return await asyncio.wait_for(
                    operation(sftp, op_timeout), timeout=deadline
                )
        except WorkspaceFileError:
            raise
        except asyncio.TimeoutError as exc:
            raise WorkspaceFileError(
                "timeout", "The workspace host did not answer in time."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - sftp subsystem/handshake
            code, message = workspace_ssh.map_ssh_exception(exc)
            raise WorkspaceFileError(code, message) from exc
    finally:
        if ssh is not None:
            try:
                ssh.close()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to close workspace file connection")
            try:
                await ssh.wait_closed()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                logger.debug("Failed to wait for workspace file connection close")


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


async def list_directory(
    *,
    connection,
    credential,
    root_path: str,
    path: str = "",
    include_hidden: bool = False,
) -> FileListing:
    """List the direct children of one directory inside the workspace root."""

    rel = clean_client_path(path, allow_empty=True)

    async def _op(sftp, timeout: float) -> FileListing:
        root_real = await _realpath(sftp, root_path, timeout=timeout)
        real, attrs = await _resolve(sftp, root_real, rel, timeout=timeout)
        if _kind(attrs) != "directory":
            raise WorkspaceFileError(
                "not_directory", "That path is not a directory.", path=rel
            )
        entries: list[FileEntry] = []
        for item in await _readdir(
            sftp, real, rel_path=rel, timeout=timeout
        ):
            name = str(getattr(item, "filename", "") or "")
            if name in ("", ".", ".."):
                continue
            if name.startswith(".") and not include_hidden:
                continue
            item_attrs = getattr(item, "attrs", None)
            kind = _kind(item_attrs)
            entries.append(
                FileEntry(
                    name=name, type=kind, size=_file_size(item_attrs, kind)
                )
            )
        entries.sort(
            key=lambda entry: (
                entry.type != "directory",
                natural_key(entry.name),
            )
        )
        cap = max(int(settings.WORKSPACE_FILES_LIST_MAX_ENTRIES), 1)
        return FileListing(
            path=rel,
            absolute_path=join_root(root_path, rel),
            entries=tuple(entries[:cap]),
            truncated=len(entries) > cap,
        )

    return await _run(
        connection=connection, credential=credential, operation=_op
    )


async def stat_path(
    *,
    connection,
    credential,
    root_path: str,
    path: str = "",
) -> FileStat:
    """Metadata and the opaque ``version`` token for one path."""

    rel = clean_client_path(path, allow_empty=True)

    async def _op(sftp, timeout: float) -> FileStat:
        root_real = await _realpath(sftp, root_path, timeout=timeout)
        _real, attrs = await _resolve(sftp, root_real, rel, timeout=timeout)
        kind = _kind(attrs)
        return FileStat(
            path=rel,
            absolute_path=join_root(root_path, rel),
            kind=kind,
            size=_file_size(attrs, kind),
            version=_version(attrs),
        )

    return await _run(
        connection=connection, credential=credential, operation=_op
    )


async def read_text(
    *,
    connection,
    credential,
    root_path: str,
    path: str,
    offset: int = 1,
    limit: int | None = None,
) -> FileTextPage:
    """One page of lines of a UTF-8 text file.

    ``offset`` is 1-based; ``limit`` is clamped to the server page size.  A
    file with a NUL byte or invalid UTF-8 is ``not_text``, and one above the
    text cap is ``too_large`` — never rendered as mojibake or a partial page.
    """

    rel = clean_client_path(path, allow_empty=False)
    page_limit = _page_limit(limit)

    async def _op(sftp, timeout: float) -> FileTextPage:
        root_real = await _realpath(sftp, root_path, timeout=timeout)
        real, attrs = await _resolve(sftp, root_real, rel, timeout=timeout)
        kind = _kind(attrs)
        if kind == "directory":
            raise WorkspaceFileError(
                "not_file", "That path is a directory, not a file.", path=rel
            )
        if kind != "file":
            raise WorkspaceFileError(
                "not_file", "That path is not a regular file.", path=rel
            )
        cap = _read_cap()
        if int(getattr(attrs, "size", 0) or 0) > cap:
            raise _too_large(cap, rel_path=rel)
        raw = await _read_all(sftp, real, cap, rel_path=rel, timeout=timeout)
        lines = _split_lines(_decode_text(raw, rel_path=rel))
        total = len(lines)
        if offset > total:
            page: list[str] = []
            eof = True
        else:
            start = max(offset - 1, 0)
            page = lines[start : start + page_limit]
            eof = start + len(page) >= total
        return FileTextPage(
            path=rel,
            offset=offset,
            text="\n".join(page),
            lines=len(page),
            eof=eof,
            version=_version(attrs),
            total_lines=total,
            size=len(raw),
        )

    return await _run(
        connection=connection, credential=credential, operation=_op
    )


async def read_bytes(
    *,
    connection,
    credential,
    root_path: str,
    path: str,
) -> FileBytes:
    """The complete bytes of one file, under the raw-bytes cap."""

    rel = clean_client_path(path, allow_empty=False)

    async def _op(sftp, timeout: float) -> FileBytes:
        root_real = await _realpath(sftp, root_path, timeout=timeout)
        real, attrs = await _resolve(sftp, root_real, rel, timeout=timeout)
        kind = _kind(attrs)
        if kind != "file":
            raise WorkspaceFileError(
                "not_file",
                "That path is a directory, not a file."
                if kind == "directory"
                else "That path is not a regular file.",
                path=rel,
            )
        cap = _bytes_cap()
        if int(getattr(attrs, "size", 0) or 0) > cap:
            raise _too_large(cap, rel_path=rel)
        raw = await _read_all(sftp, real, cap, rel_path=rel, timeout=timeout)
        return FileBytes(
            path=rel,
            absolute_path=join_root(root_path, rel),
            content=raw,
            content_type=content_type_for(posixpath.basename(rel)),
            size=len(raw),
            version=_version(attrs),
        )

    return await _run(
        connection=connection, credential=credential, operation=_op
    )
