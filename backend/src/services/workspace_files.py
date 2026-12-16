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
import time
from collections.abc import Iterable, Sequence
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
    # Issue #735 — workspace search.
    "invalid_query": 400,
    "invalid_exclude_rule": 400,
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


@dataclass(frozen=True)
class FileSearchMatch:
    """One workspace-relative entry matched by a search."""

    path: str
    type: str  # "file" | "directory"


@dataclass(frozen=True)
class FileSearchResult:
    """One search result page plus the two honesty flags.

    ``truncated`` — more matches exist than the applied ``limit``.
    ``incomplete`` — the walk stopped early: it hit the entry cap, a
    subdirectory could not be read, or the time budget expired.
    """

    matches: tuple[FileSearchMatch, ...]
    truncated: bool
    incomplete: bool
    limit: int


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


# ---------------------------------------------------------------------------
# Search helpers (Issue #735) — pure, unit-testable
# ---------------------------------------------------------------------------

#: Longest search query accepted from the client.
MAX_SEARCH_QUERY = 1024

#: Characters that would turn an exclusion into a glob rule.  They are refused
#: by design, so a rule is always an exact entry name or exact relative path.
_EXCLUDE_GLOB_CHARS = ("*", "?", "[", "]", "{", "}", "!")


@dataclass(frozen=True)
class _ExcludeRule:
    value: str
    is_path: bool


@dataclass(frozen=True)
class IgnoreRule:
    """One compiled gitignore-style rule."""

    regex: re.Pattern[str]
    negated: bool
    directory_only: bool
    anchored: bool


@dataclass(frozen=True)
class IgnoreLayer:
    """The rules of one ignore file, in the order they apply.

    ``base`` is the workspace-relative directory that contains the ignore
    file (``""`` = the workspace root itself); ``None`` means the rules came
    from above/at an ancestor of the workspace root, in which case
    ``prefix`` is prepended to a candidate before matching.
    """

    rules: tuple[IgnoreRule, ...]
    base: str | None = None
    prefix: str = ""


def clean_search_query(query: str | None) -> str:
    """Validate and strip a search query.

    ``..`` is ordinary query text: it is only ever substring-matched against
    confined workspace-relative paths, never resolved.  A blank query is the
    named ``invalid_query`` error.
    """

    text = "" if query is None else str(query).strip()
    if not text:
        raise WorkspaceFileError(
            "invalid_query", "Enter something to search for."
        )
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise WorkspaceFileError(
            "invalid_query", "The query contains invalid characters."
        )
    if len(text) > MAX_SEARCH_QUERY:
        raise WorkspaceFileError("invalid_query", "The query is too long.")
    return text


def parse_exclude_rules(
    values: Iterable[str] | None,
) -> tuple[_ExcludeRule, ...]:
    """Validate the repeated ``exclude`` parameter into exact rules.

    A value without ``/`` is an entry name excluded at any depth; a value with
    ``/`` (including a leading or trailing slash) is one workspace-relative
    path.  Blank values, glob characters and paths escaping the root are
    refused with the named ``invalid_exclude_rule`` error.
    """

    rules: list[_ExcludeRule] = []
    for raw in values or ():
        text = "" if raw is None else str(raw).strip()
        if not text:
            raise WorkspaceFileError(
                "invalid_exclude_rule", "An exclusion rule is blank."
            )
        if any(ch in text for ch in _EXCLUDE_GLOB_CHARS):
            raise WorkspaceFileError(
                "invalid_exclude_rule",
                "Exclusion rules cannot contain glob characters.",
            )
        if any(ch in text for ch in ("\x00", "\n", "\r")):
            raise WorkspaceFileError(
                "invalid_exclude_rule",
                "The exclusion rule contains invalid characters.",
            )
        if len(text) > MAX_RELATIVE_PATH:
            raise WorkspaceFileError(
                "invalid_exclude_rule", "The exclusion rule is too long."
            )
        is_path = "/" in text
        parts: list[str] = []
        for part in text.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise WorkspaceFileError(
                    "invalid_exclude_rule",
                    "Exclusion paths must stay inside the session workspace root.",
                )
            parts.append(part)
        if not parts:
            raise WorkspaceFileError(
                "invalid_exclude_rule", "An exclusion rule is blank."
            )
        rules.append(_ExcludeRule(value="/".join(parts), is_path=is_path))
    return tuple(rules)


def _is_excluded(
    rules: Sequence[_ExcludeRule], *, rel_path: str, name: str
) -> bool:
    for rule in rules:
        if rule.is_path:
            if rel_path == rule.value:
                return True
        elif name == rule.value:
            return True
    return False


def _translate_ignore_pattern(pattern: str) -> str:
    """Translate one gitignore pattern to an anchored regular expression.

    Supports ``*`` (never crosses ``/``), ``?`` (never crosses ``/``), ``**``
    (``**/`` is zero or more leading directories, a trailing ``**`` is
    anything beneath the prefix), character classes and backslash escapes.
    The caller decides whether the subject is the basename (non-anchored
    rule) or the path relative to the ignore file's directory (anchored
    rule).
    """

    out: list[str] = []
    index = 0
    length = len(pattern)
    while index < length:
        char = pattern[index]
        if char == "*":
            if index + 1 < length and pattern[index + 1] == "*":
                end = index
                while end < length and pattern[end] == "*":
                    end += 1
                if end < length and pattern[end] == "/":
                    out.append("(?:.*/)?")
                    index = end + 1
                else:
                    out.append(".*")
                    index = end
            else:
                out.append("[^/]*")
                index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "\\":
            if index + 1 < length:
                out.append(re.escape(pattern[index + 1]))
                index += 2
            else:
                out.append(re.escape("\\"))
                index += 1
        elif char == "[":
            end = index + 1
            if end < length and pattern[end] in ("!", "^"):
                end += 1
            if end < length and pattern[end] == "]":
                end += 1
            while end < length and pattern[end] != "]":
                end += 1
            if end >= length:
                out.append(re.escape("["))
                index += 1
            else:
                body = pattern[index + 1 : end]
                negated = body.startswith("!") or body.startswith("^")
                if negated:
                    body = body[1:]
                body = body.replace("\\", "\\\\")
                out.append("[" + ("^" if negated else "") + body + "]")
                index = end + 1
        else:
            out.append(re.escape(char))
            index += 1
    return "^" + "".join(out) + "$"


def parse_ignore_file(text: str) -> tuple[IgnoreRule, ...]:
    """Parse a gitignore-style file into ordered rules.

    Supports comments, blank lines, negation ``!``, trailing ``/``
    (directory-only), leading ``/`` (anchored), internal ``/`` (anchored to
    the ignore file's directory), ``**``, ``*``, ``?``, character classes
    and backslash escapes.  Later rules override earlier ones.
    """

    rules: list[IgnoreRule] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip("\r").rstrip(" ")
        if not line or line.startswith("#"):
            continue
        escaped_leading = False
        if line.startswith("\\#") or line.startswith("\\!"):
            line = line[1:]
            escaped_leading = True
        negated = False
        if line.startswith("!") and not escaped_leading:
            negated = True
            line = line[1:]
        if not line:
            continue
        anchored = line.startswith("/")
        if anchored:
            line = line[1:]
        directory_only = line.endswith("/")
        if directory_only:
            line = line[:-1]
        if not line:
            continue
        if "/" in line:
            anchored = True
        try:
            regex = re.compile(_translate_ignore_pattern(line))
        except re.error:
            continue
        rules.append(
            IgnoreRule(
                regex=regex,
                negated=negated,
                directory_only=directory_only,
                anchored=anchored,
            )
        )
    return tuple(rules)


def _is_ignored(
    rel_path: str,
    name: str,
    kind: str,
    layers: Sequence[IgnoreLayer],
) -> bool:
    """Whether an entry is ignored by the stack of ordered ignore layers."""

    ignored = False
    is_dir = kind == "directory"
    for layer in layers:
        if layer.base is None:
            subject_path = (
                f"{layer.prefix}/{rel_path}" if layer.prefix else rel_path
            )
        elif not layer.base:
            subject_path = rel_path
        elif rel_path.startswith(layer.base + "/"):
            subject_path = rel_path[len(layer.base) + 1 :]
        else:
            continue
        for rule in layer.rules:
            if rule.directory_only and not is_dir:
                continue
            subject = subject_path if rule.anchored else name
            if rule.regex.match(subject):
                ignored = not rule.negated
    return ignored


def _git_config_excludesfile(text: str) -> str | None:
    """Best-effort ``core.excludesFile`` lookup in a git config file."""

    section = ""
    value: str | None = None
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("["):
            end = line.find("]")
            if end == -1:
                continue
            header = line[1:end].strip()
            section = header.split()[0].strip('"').lower() if header else ""
            continue
        if section != "core" or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key.strip().lower() != "excludesfile":
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        value = val
    return value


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


def _ignore_cap() -> int:
    return max(int(settings.WORKSPACE_FILES_SEARCH_IGNORE_MAX_BYTES), 1)


async def _read_ignore_text(
    sftp, absolute: str, *, timeout: float
) -> str | None:
    """Read one ignore file, best-effort, at most the ignore byte cap.

    A missing, unreadable or slow ignore file is skipped (``None``): ignore
    metadata must never fail a search.  Only the readable prefix is used when
    a file is larger than the cap.
    """

    wait = max(float(timeout), 0.001)
    try:
        handle = await asyncio.wait_for(
            sftp.open(absolute, "rb", encoding=None), timeout=wait
        )
    except Exception:  # noqa: BLE001 - a missing/unreadable ignore file is skipped
        return None
    raw: Any = None
    try:
        raw = await asyncio.wait_for(handle.read(_ignore_cap()), timeout=wait)
    except Exception:  # noqa: BLE001 - best-effort metadata
        raw = None
    finally:
        try:
            await handle.close()
        except Exception:  # noqa: BLE001 - best-effort cleanup
            logger.debug("Failed to close a workspace ignore file handle")
    if raw is None:
        return None
    data = raw if isinstance(raw, bytes) else str(raw or "").encode("utf-8")
    return data.decode("utf-8", "replace")


async def _path_exists(sftp, path: str, *, timeout: float) -> bool:
    """Best-effort existence probe (used for a ``.git`` marker)."""

    try:
        await asyncio.wait_for(
            sftp.stat(path), timeout=max(float(timeout), 0.001)
        )
        return True
    except Exception:  # noqa: BLE001 - absence and errors both answer False
        return False


async def _remote_home(sftp, *, timeout: float) -> str | None:
    """Best-effort remote home directory for global git excludes."""

    wait = max(float(timeout), 0.001)
    try:
        resolved = await asyncio.wait_for(sftp.realpath("."), timeout=wait)
        text = str(resolved or "").strip()
        if text.startswith("/"):
            return text.rstrip("/") or "/"
    except Exception:  # noqa: BLE001 - global excludes are best-effort
        pass
    getcwd = getattr(sftp, "getcwd", None)
    if callable(getcwd):
        try:
            resolved = await asyncio.wait_for(getcwd(), timeout=wait)
            text = str(resolved or "").strip()
            if text.startswith("/"):
                return text.rstrip("/") or "/"
        except Exception:  # noqa: BLE001 - best-effort
            pass
    return None


async def _search_walk(
    sftp,
    root_real: str,
    *,
    query: str,
    include_hidden: bool,
    respect_ignore: bool,
    exclude_rules: tuple[_ExcludeRule, ...],
    limit: int,
    max_entries: int,
    timeout: float,
    deadline: float,
) -> FileSearchResult:
    """Walk the confined workspace tree and collect matching entries.

    Every child path is built from the already-resolved root plus names read
    from ``readdir``; a child is never resolved, and symlink entries are
    classified ``other`` and skipped, so the walk cannot leave the root.
    """

    query_cf = query.casefold()
    path_query = "/" in query
    matches: list[FileSearchMatch] = []
    truncated = False
    incomplete = False

    def left() -> float:
        return deadline - time.monotonic()

    def call_timeout() -> float:
        return max(min(left(), timeout), 0.001)

    def result() -> FileSearchResult:
        return FileSearchResult(
            matches=tuple(matches),
            truncated=truncated,
            incomplete=incomplete,
            limit=limit,
        )

    initial_layers: list[IgnoreLayer] = []
    root_in_repo = False

    if respect_ignore:
        # Find the enclosing git repository: the workspace root itself or an
        # ancestor with a .git marker (directory or gitfile).
        repo_root: str | None = None
        current = root_real
        while True:
            if left() <= 0:
                return FileSearchResult((), False, True, limit)
            if await _path_exists(
                sftp,
                posixpath.join(current, ".git"),
                timeout=call_timeout(),
            ):
                repo_root = current
                break
            parent = posixpath.dirname(current)
            if parent == current:
                break
            current = parent
        if repo_root is not None:
            root_in_repo = True
            prefix = ""
            if root_real != repo_root and root_real.startswith(repo_root + "/"):
                prefix = root_real[len(repo_root) + 1 :]
            # Global git excludes (lowest precedence): ~/.config/git/ignore
            # plus core.excludesFile from ~/.gitconfig / ~/.config/git/config.
            if left() <= 0:
                return FileSearchResult((), False, True, limit)
            home = await _remote_home(sftp, timeout=call_timeout())
            global_files: list[str] = []
            if home:
                global_files.append(
                    posixpath.join(home, ".config", "git", "ignore")
                )
                for config_name in (".gitconfig", ".config/git/config"):
                    config_text = await _read_ignore_text(
                        sftp,
                        posixpath.join(home, config_name),
                        timeout=call_timeout(),
                    )
                    if not config_text:
                        continue
                    configured = _git_config_excludesfile(config_text)
                    if not configured:
                        continue
                    if configured.startswith("~/"):
                        configured = posixpath.join(home, configured[2:])
                    elif configured.startswith("~"):
                        configured = home + configured[1:]
                    elif not configured.startswith("/"):
                        configured = posixpath.join(home, configured)
                    if configured not in global_files:
                        global_files.append(configured)
                global_rules: list[IgnoreRule] = []
                for global_file in global_files:
                    if left() <= 0:
                        return FileSearchResult((), False, True, limit)
                    text = await _read_ignore_text(
                        sftp, global_file, timeout=call_timeout()
                    )
                    if text:
                        global_rules.extend(parse_ignore_file(text))
                if global_rules:
                    initial_layers.append(
                        IgnoreLayer(
                            rules=tuple(global_rules),
                            base=None,
                            prefix=prefix,
                        )
                    )
            # Parent .gitignore/.ignore files between the repository root and
            # the session root (the session root's own are read by the walk).
            if root_real != repo_root:
                parts = prefix.split("/") if prefix else []
                current_abs = repo_root
                for index, part in enumerate(parts):
                    if left() <= 0:
                        return FileSearchResult((), False, True, limit)
                    ancestor_prefix = "/".join(parts[index:])
                    for ignore_name in (".gitignore", ".ignore"):
                        text = await _read_ignore_text(
                            sftp,
                            posixpath.join(current_abs, ignore_name),
                            timeout=call_timeout(),
                        )
                        if not text:
                            continue
                        rules = parse_ignore_file(text)
                        if rules:
                            initial_layers.append(
                                IgnoreLayer(
                                    rules=rules,
                                    base=None,
                                    prefix=ancestor_prefix,
                                )
                            )
                    current_abs = posixpath.join(current_abs, part)

    if left() <= 0:
        return FileSearchResult((), False, True, limit)

    # Stack items: (workspace-relative dir, absolute dir, ignore layers, repo?)
    stack: list[tuple[str, str, tuple[IgnoreLayer, ...], bool]] = [
        ("", root_real, tuple(initial_layers), root_in_repo)
    ]
    visited = 0

    while stack:
        rel_dir, abs_dir, inherited_layers, inherited_repo = stack.pop()
        if left() <= 0:
            incomplete = True
            break
        try:
            raw = await _readdir(
                sftp, abs_dir, rel_path=rel_dir, timeout=call_timeout()
            )
        except WorkspaceFileError as exc:
            # A slow/broken subdirectory costs its contents, not the search.
            # A root-level failure that is not our own time budget keeps the
            # same named error #733 gives.
            if left() <= 0 or (
                exc.code == "timeout" and left() <= timeout
            ):
                incomplete = True
                break
            if not rel_dir:
                raise
            incomplete = True
            continue
        items: list[tuple[str, str]] = []
        raw_names: set[str] = set()
        for item in raw:
            name = str(getattr(item, "filename", "") or "")
            if (
                name in ("", ".", "..")
                or "/" in name
                or "\x00" in name
            ):
                continue
            raw_names.add(name)
            attrs = getattr(item, "attrs", None)
            items.append((name, _kind(attrs)))
        # A nested .git marker (directory or gitfile) makes that subtree a
        # repository; the marker is seen even when hidden entries are skipped.
        in_repo = inherited_repo or (".git" in raw_names)
        layers = inherited_layers
        if respect_ignore:
            if left() <= 0:
                incomplete = True
                break
            kind_by_name: dict[str, str] = {}
            for name, kind in items:
                kind_by_name.setdefault(name, kind)
            own_layers: list[IgnoreLayer] = []
            if in_repo and kind_by_name.get(".gitignore") == "file":
                text = await _read_ignore_text(
                    sftp,
                    posixpath.join(abs_dir, ".gitignore"),
                    timeout=call_timeout(),
                )
                if text:
                    rules = parse_ignore_file(text)
                    if rules:
                        own_layers.append(
                            IgnoreLayer(rules=rules, base=rel_dir)
                        )
            if kind_by_name.get(".ignore") == "file":
                text = await _read_ignore_text(
                    sftp,
                    posixpath.join(abs_dir, ".ignore"),
                    timeout=call_timeout(),
                )
                if text:
                    rules = parse_ignore_file(text)
                    if rules:
                        own_layers.append(
                            IgnoreLayer(rules=rules, base=rel_dir)
                        )
            if own_layers:
                layers = layers + tuple(own_layers)
        items.sort(
            key=lambda item: (
                item[1] != "directory",
                natural_key(item[0]),
            )
        )
        children: list[tuple[str, str, tuple[IgnoreLayer, ...], bool]] = []
        stop_walk = False
        for name, kind in items:
            if visited >= max_entries:
                incomplete = True
                stop_walk = True
                break
            visited += 1
            if name.startswith(".") and not include_hidden:
                continue
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            if exclude_rules and _is_excluded(
                exclude_rules, rel_path=rel_path, name=name
            ):
                continue
            if kind == "other":
                continue
            if respect_ignore and _is_ignored(
                rel_path, name, kind, layers
            ):
                continue
            matched = (
                query_cf in rel_path.casefold()
                if path_query
                else query_cf in name.casefold()
            )
            if matched:
                if len(matches) >= limit:
                    truncated = True
                    stop_walk = True
                    break
                matches.append(FileSearchMatch(path=rel_path, type=kind))
            if kind == "directory":
                children.append(
                    (
                        rel_path,
                        posixpath.join(abs_dir, name),
                        layers,
                        in_repo,
                    )
                )
        if stop_walk:
            break
        for child in reversed(children):
            stack.append(child)

    return result()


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


async def search_files(
    *,
    connection,
    credential,
    root_path: str,
    query: str,
    include_hidden: bool = False,
    respect_gitignore: bool = True,
    exclude: Iterable[str] | None = None,
) -> FileSearchResult:
    """Search the session workspace by entry name or workspace-relative path.

    This is a hub-side walker over the same verified SSH/SFTP path as the
    rest of the file API, not the helper's ``search`` tool: that tool is a
    regex over file *contents* with a glob filter, so it cannot match entry
    names/paths or apply per-file ignore and exclusion controls.

    ``query`` is stripped first; a query with a ``/`` is matched
    case-insensitively against workspace-relative paths and a query without
    one against entry names.  Directories are searchable entries too.
    Ancestor directories are deliberately NOT returned as matches: the
    client derives the tree levels it needs from the matched paths.  Nothing
    outside the session root is ever walked, and ``..`` in a query is just
    ordinary text.

    The walk honours the exclusion list, hidden-entry choice and the ignore
    files (``.gitignore`` only inside a git repository, ``.ignore`` anywhere,
    plus global git excludes) and stops at the configured result cap, entry
    cap or time budget.  ``truncated`` and ``incomplete`` say which.
    """

    query_text = clean_search_query(query)
    exclude_rules = parse_exclude_rules(exclude)
    limit = max(int(settings.WORKSPACE_FILES_SEARCH_MAX_RESULTS), 1)
    max_entries = max(int(settings.WORKSPACE_FILES_SEARCH_MAX_ENTRIES), 1)

    async def _op(sftp, timeout: float) -> FileSearchResult:
        start = time.monotonic()
        call_timeout = max(
            int(settings.WORKSPACE_FILES_CALL_TIMEOUT_SECONDS), 1
        )
        search_timeout = max(
            int(settings.WORKSPACE_FILES_SEARCH_TIMEOUT_SECONDS), 1
        )
        # Stay just inside the outer call deadline so an exhausted search
        # budget becomes "incomplete": true rather than a transport timeout.
        budget = min(
            float(search_timeout), max(float(call_timeout) - 0.5, 0.5)
        )
        deadline = start + budget
        left = deadline - time.monotonic()
        if left <= 0:
            return FileSearchResult((), False, True, limit)
        try:
            root_real = await _realpath(
                sftp,
                root_path,
                timeout=max(min(left, timeout), 0.001),
            )
        except WorkspaceFileError as exc:
            if exc.code == "timeout" and left <= timeout:
                return FileSearchResult((), False, True, limit)
            raise
        return await _search_walk(
            sftp,
            root_real,
            query=query_text,
            include_hidden=include_hidden,
            respect_ignore=respect_gitignore,
            exclude_rules=exclude_rules,
            limit=limit,
            max_entries=max_entries,
            timeout=timeout,
            deadline=deadline,
        )

    return await _run(
        connection=connection, credential=credential, operation=_op
    )
