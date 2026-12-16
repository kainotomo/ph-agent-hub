# =============================================================================
# PH Agent Hub — Remote Workspace File API Unit Tests (Issue #733)
# =============================================================================
# Pure helper tests plus the list/stat/read/bytes paths with asyncssh
# monkeypatched.  No real SSH server, no database and no network access.
# =============================================================================

from types import SimpleNamespace

import asyncssh
import pytest

from src.core.config import settings
from src.services import workspace_files as files
from src.services import workspace_ssh

pytestmark = [pytest.mark.unit]

DIR = asyncssh.FILEXFER_TYPE_DIRECTORY
FILE = asyncssh.FILEXFER_TYPE_REGULAR
LINK = asyncssh.FILEXFER_TYPE_SYMLINK
FIFO = asyncssh.FILEXFER_TYPE_FIFO

ROOT = "/srv/app"
MTIME = 1_700_000_000


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _Attrs:
    def __init__(
        self,
        file_type,
        size: int = 0,
        mtime: int = MTIME,
        permissions: int = 0o644,
    ):
        self.type = file_type
        self.size = size
        self.mtime = mtime
        self.permissions = permissions


class _Entry:
    def __init__(self, filename: str, attrs: _Attrs):
        self.filename = filename
        self.attrs = attrs


class _FakeHandle:
    def __init__(self, data: bytes):
        self._data = data
        self.closed = False

    async def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._data
        return self._data[:size]

    async def close(self) -> None:
        self.closed = True


class _FakeSFTP:
    """A tiny in-memory SFTP tree keyed by absolute path.

    ``links`` maps a path to what ``realpath`` resolves it to (an escaping
    symlink resolves outside the root, an inner one resolves to a sibling),
    and ``denied`` makes a path raise ``SFTPPermissionDenied``.
    """

    def __init__(self, attrs, files=None, links=None, denied=()):
        self._attrs = attrs
        self._files = files or {}
        self._links = links or {}
        self._denied = set(denied)
        self._listings: dict[str, list[tuple[str, _Attrs]]] = {}
        self.readdir_calls: list[str] = []
        self.opened: list[str] = []
        self.handles: list[_FakeHandle] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def _check_denied(self, path: str) -> None:
        if path in self._denied:
            raise asyncssh.SFTPPermissionDenied(3, "Permission denied")

    async def realpath(self, path: str) -> str:
        self._check_denied(path)
        return self._links.get(path, path)

    async def stat(self, path: str):
        self._check_denied(path)
        if path not in self._attrs:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return self._attrs[path]

    async def readdir(self, path: str):
        self._check_denied(path)
        self.readdir_calls.append(path)
        children = list(self._listings.get(path) or ())
        if not children:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return [_Entry(name, attrs) for name, attrs in children]

    async def open(self, path: str, mode: str = "rb", encoding=None):
        self._check_denied(path)
        self.opened.append(path)
        if path not in self._files:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        handle = _FakeHandle(self._files[path])
        self.handles.append(handle)
        return handle


class _FakeSSH:
    def __init__(self, sftp: _FakeSFTP):
        self._sftp = sftp
        self.closed = False

    def start_sftp_client(self):
        return self._sftp

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def _connection(root_path: str = ROOT):
    return SimpleNamespace(
        id="conn-1",
        updated_at="2026-01-01T00:00:00+00:00",
        host="dev.example.com",
        port=22,
        ssh_user="dev",
        root_path=root_path,
        host_key_fingerprint="SHA256:pinned",
    )


def _credential():
    return SimpleNamespace(
        private_key="key", passphrase=None, updated_at="2026-01-01T00:00:00+00:00"
    )


def _tree():
    """A root with files, a nested folder, a fifo and three symlinks."""

    files_by_path = {
        f"{ROOT}/README.md": b"# readme\nsecond line\n",
        f"{ROOT}/notes.txt": b"line1\nline2\nline3\n",
        f"{ROOT}/file2.txt": b"two\n",
        f"{ROOT}/file10.txt": b"ten\n",
        f"{ROOT}/bin.dat": b"\x00\x01\x02binary",
        f"{ROOT}/bad.txt": b"\xff\xfe not utf8",
        f"{ROOT}/logo.png": b"\x89PNG\r\n\x1a\n" + b"0" * 32,
        f"{ROOT}/.env": b"SECRET=1\n",
        f"{ROOT}/projects/alpha.py": b"print('hi')\n",
        f"{ROOT}/projects/beta.py": b"print('bye')\n",
    }
    links = {
        f"{ROOT}/link": "/etc/passwd",
        f"{ROOT}/inner": f"{ROOT}/projects",
        f"{ROOT}/projects/escape": "/etc",
    }
    attrs: dict[str, _Attrs] = {
        ROOT: _Attrs(DIR, permissions=0o755),
        f"{ROOT}/projects": _Attrs(DIR, permissions=0o755),
        f"{ROOT}/.git": _Attrs(DIR, permissions=0o755),
        f"{ROOT}/fifo": _Attrs(FIFO, permissions=0o600),
    }
    for path, data in files_by_path.items():
        attrs[path] = _Attrs(FILE, size=len(data))
    for path in links:
        attrs[path] = _Attrs(LINK, permissions=0o777)
    for escape in (f"{ROOT}/link", f"{ROOT}/inner", f"{ROOT}/projects/escape"):
        # The link's own attrs say symlink; realpath resolves the target.
        attrs[escape] = _Attrs(LINK, permissions=0o777)

    sftp = _FakeSFTP(attrs, files_by_path, links)
    sftp._listings = {}
    for path, a in attrs.items():
        parent, _, name = path.rpartition("/")
        sftp._listings.setdefault(parent or "/", []).append((name, a))
    return sftp


def _patch_connect(monkeypatch, sftp: _FakeSFTP):
    ssh = _FakeSSH(sftp)

    async def _connect(**kwargs):
        return ssh, "SHA256:pinned"

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return ssh


def _no_connect(monkeypatch):
    calls: list[dict] = []

    async def _connect(**kwargs):  # pragma: no cover - must not run
        calls.append(kwargs)
        raise AssertionError("connect_for_helper must not be called")

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return calls


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestPureHelpers:
    def test_clean_client_path_normalises(self):
        assert files.clean_client_path("") == ""
        assert files.clean_client_path(None) == ""
        assert files.clean_client_path(".") == ""
        assert files.clean_client_path("./projects/") == "projects"
        assert files.clean_client_path("projects//repo") == "projects/repo"

    @pytest.mark.parametrize(
        "value",
        ["..", "../x", "a/../b", "a/../../b", "/etc", "/srv/app/x"],
    )
    def test_clean_client_path_refuses_escape(self, value):
        with pytest.raises(files.WorkspaceFileError) as exc:
            files.clean_client_path(value)
        assert exc.value.code == "outside_workspace"
        assert exc.value.status_code == 400

    @pytest.mark.parametrize("value", ["a\x00b", "a\nb", "a\rb", "x" * 2000])
    def test_clean_client_path_refuses_invalid(self, value):
        with pytest.raises(files.WorkspaceFileError) as exc:
            files.clean_client_path(value)
        assert exc.value.code == "invalid_path"

    def test_natural_key_orders_digits_numerically(self):
        names = ["file10.txt", "file2.txt", "File1.txt"]
        assert sorted(names, key=files.natural_key) == [
            "File1.txt",
            "file2.txt",
            "file10.txt",
        ]

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("main.py", "text/x-python"),
            ("index.ts", "text/plain"),
            ("readme.md", "text/markdown"),
            ("logo.png", "image/png"),
            ("photo.JPG", "image/jpeg"),
            ("doc.pdf", "application/pdf"),
        ],
    )
    def test_content_type_for(self, name, expected):
        assert files.content_type_for(name) == expected

    def test_content_type_for_falls_back_to_the_host_mime_database(
        self, monkeypatch
    ):
        """An unknown suffix asks the host mime database; either answer is safe.

        The host's ``/etc/mime.types`` decides the value, so the fallback is
        asserted with ``mimetypes`` stubbed — a hub whose mime database is
        missing or unreadable must still answer octet-stream, never raise.
        """

        assert (
            files.content_type_for("thing.unknownsuffix")
            == "application/octet-stream"
        )

        monkeypatch.setattr(
            files.mimetypes,
            "guess_type",
            lambda name: ("application/zip", None),
        )
        assert files.content_type_for("archive.zip") == "application/zip"

        def _boom(name):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(files.mimetypes, "guess_type", _boom)
        assert (
            files.content_type_for("archive.zip")
            == "application/octet-stream"
        )

    def test_join_root_and_absolute_root(self):
        assert files.absolute_root("/srv/app", None) == "/srv/app"
        assert files.absolute_root("/srv/app/", "") == "/srv/app"
        assert files.absolute_root("/srv/app", "projects") == "/srv/app/projects"
        assert files.join_root("/", "x") == "/x"
        assert files.join_root("", "x") == "/x"

    def test_inside(self):
        assert files._inside("/srv/app", "/srv/app") is True
        assert files._inside("/srv/app", "/srv/app/x") is True
        assert files._inside("/srv/app", "/srv/application") is False
        assert files._inside("/srv/app", "/etc/passwd") is False
        assert files._inside("/srv/app", "/srv/app/../etc") is False

    def test_version_is_mtime_and_size(self):
        assert files._version(_Attrs(FILE, size=12, mtime=99)) == "99:12"
        assert files._version(_Attrs(DIR)) == "1700000000:0"

    def test_page_limit_defaults_and_clamps(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_FILES_READ_DEFAULT_LINES", 500)
        monkeypatch.setattr(settings, "WORKSPACE_FILES_READ_MAX_LINES", 2000)
        assert files._page_limit(None) == 500
        assert files._page_limit(10) == 10
        assert files._page_limit(10_000) == 2000
        assert files._page_limit(0) == 1

    def test_error_status_tables(self):
        assert files.WorkspaceFileError("not_found", "x").status_code == 404
        assert files.WorkspaceFileError("outside_workspace", "x").status_code == 400
        assert files.WorkspaceFileError("not_text", "x").status_code == 415
        assert files.WorkspaceFileError("too_large", "x").status_code == 413
        assert files.WorkspaceFileError("host_key_unpinned", "x").status_code == 409
        assert files.WorkspaceFileError("ssh_error", "x").status_code == 502
        assert files.WorkspaceFileError("timeout", "x").status_code == 504
        assert files.WorkspaceFileError("not_found", "x").transport is False
        assert files.WorkspaceFileError("ssh_error", "x").transport is True


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


class TestListDirectory:
    async def test_root_listing_shape(self, monkeypatch):
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        result = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="",
        )

        assert result.path == ""
        assert result.absolute_path == ROOT
        assert result.truncated is False
        assert [entry.name for entry in result.entries] == [
            "projects",  # directories first
            "bad.txt",
            "bin.dat",
            "fifo",  # 'other' sorts with the files by name
            "file2.txt",  # natural order: 2 before 10
            "file10.txt",
            "inner",
            "link",
            "logo.png",
            "notes.txt",
            "README.md",  # case-insensitive
        ]
        by_name = {entry.name: entry for entry in result.entries}
        assert by_name["projects"].type == "directory"
        assert by_name["projects"].size is None
        assert by_name["notes.txt"].type == "file"
        assert by_name["notes.txt"].size == len(b"line1\nline2\nline3\n")
        # Symlink entries are not resolved per entry: both are "other".
        assert by_name["link"].type == "other"
        assert by_name["link"].size is None
        assert by_name["inner"].type == "other"
        assert by_name["fifo"].type == "other"
        assert sftp.readdir_calls == [ROOT]

    async def test_hidden_entries_are_excluded_by_default(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        default = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="",
        )
        names = [entry.name for entry in default.entries]
        assert ".git" not in names
        assert ".env" not in names

        with_hidden = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="",
            include_hidden=True,
        )
        names = [entry.name for entry in with_hidden.entries]
        assert names[0] == ".git"
        assert names[1] == "projects"
        assert ".env" in names

    async def test_nested_listing_returns_children_only(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        result = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="projects",
        )

        assert result.path == "projects"
        assert result.absolute_path == f"{ROOT}/projects"
        assert [entry.name for entry in result.entries] == [
            "alpha.py",
            "beta.py",
            "escape",
        ]

    async def test_entry_cap_sets_truncated(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_FILES_LIST_MAX_ENTRIES", 3)
        _patch_connect(monkeypatch, _tree())

        result = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="",
        )

        assert result.truncated is True
        assert len(result.entries) == 3

    async def test_listing_a_file_is_not_directory(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="README.md",
            )
        assert exc.value.code == "not_directory"

    async def test_missing_path_is_not_found(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="ghost",
            )
        assert exc.value.code == "not_found"
        assert exc.value.status_code == 404

    async def test_session_root_is_the_subdirectory_of_the_connection(
        self, monkeypatch
    ):
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        result = await files.list_directory(
            connection=_connection(),
            credential=_credential(),
            root_path=files.absolute_root(ROOT, "projects"),
            path="",
        )

        assert result.absolute_path == f"{ROOT}/projects"
        assert [entry.name for entry in result.entries] == [
            "alpha.py",
            "beta.py",
            "escape",
        ]
        assert sftp.readdir_calls == [f"{ROOT}/projects"]

    async def test_root_itself_may_be_a_symlink(self, monkeypatch):
        sftp = _tree()
        sftp._links["/mnt/data"] = ROOT
        _patch_connect(monkeypatch, sftp)

        result = await files.list_directory(
            connection=_connection(root_path="/mnt/data"),
            credential=_credential(),
            root_path="/mnt/data",
            path="projects",
        )

        assert result.path == "projects"
        # The display path keeps the configured root, not the resolved one.
        assert result.absolute_path == "/mnt/data/projects"


# ---------------------------------------------------------------------------
# Confinement
# ---------------------------------------------------------------------------


class TestConfinement:
    @pytest.mark.parametrize("value", ["..", "../etc", "projects/../../etc", "/etc"])
    async def test_traversal_never_reaches_the_host(self, monkeypatch, value):
        calls = _no_connect(monkeypatch)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path=value,
            )
        assert exc.value.code == "outside_workspace"
        assert calls == []

    async def test_escaping_symlink_is_outside_workspace(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.stat_path(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="link",
            )
        assert exc.value.code == "outside_workspace"

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="projects/escape",
            )
        assert exc.value.code == "outside_workspace"

    async def test_inner_symlink_is_followed(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        result = await files.stat_path(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="inner",
        )

        assert result.kind == "directory"
        assert result.path == "inner"
        assert result.absolute_path == f"{ROOT}/inner"


# ---------------------------------------------------------------------------
# Stat
# ---------------------------------------------------------------------------


class TestStat:
    async def test_stat_file_reports_size_and_version(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        result = await files.stat_path(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
        )

        size = len(b"line1\nline2\nline3\n")
        assert result.path == "notes.txt"
        assert result.absolute_path == f"{ROOT}/notes.txt"
        assert result.kind == "file"
        assert result.size == size
        assert result.version == f"{MTIME}:{size}"

    async def test_version_changes_with_mtime(self, monkeypatch):
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        first = await files.stat_path(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
        )
        sftp._attrs[f"{ROOT}/notes.txt"].mtime = MTIME + 5
        second = await files.stat_path(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
        )

        assert first.version != second.version

    async def test_root_stat(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        result = await files.stat_path(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="",
        )

        assert result.path == ""
        assert result.absolute_path == ROOT
        assert result.kind == "directory"
        assert result.size is None

    async def test_permission_denied_is_named(self, monkeypatch):
        sftp = _tree()
        sftp._denied.add(f"{ROOT}/notes.txt")
        _patch_connect(monkeypatch, sftp)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.stat_path(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="notes.txt",
            )
        assert exc.value.code == "permission_denied"
        assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# Read text
# ---------------------------------------------------------------------------


class TestReadText:
    async def test_first_page_reports_lines_and_eof(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        page = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
        )

        assert page.path == "notes.txt"
        assert page.offset == 1
        assert page.text == "line1\nline2\nline3"
        assert page.lines == 3
        assert page.eof is True
        assert page.total_lines == 3
        assert page.size == len(b"line1\nline2\nline3\n")
        assert page.version == f"{MTIME}:{len(b'line1\nline2\nline3\n')}"

    async def test_paging_offset_and_limit(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        page = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
            offset=2,
            limit=1,
        )

        assert page.offset == 2
        assert page.text == "line2"
        assert page.lines == 1
        assert page.eof is False

        last = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
            offset=3,
            limit=1,
        )
        assert last.text == "line3"
        assert last.eof is True

    async def test_offset_past_the_end_is_an_empty_final_page(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        page = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
            offset=99,
        )

        assert page.text == ""
        assert page.lines == 0
        assert page.eof is True
        assert page.total_lines == 3
        assert page.offset == 99

    async def test_limit_above_the_server_page_is_clamped(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_FILES_READ_MAX_LINES", 2)
        _patch_connect(monkeypatch, _tree())

        page = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
            limit=50,
        )

        assert page.lines == 2
        assert page.text == "line1\nline2"
        assert page.eof is False

    async def test_trailing_newline_is_not_a_phantom_line(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        page = await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="README.md",
        )

        assert page.total_lines == 2
        assert page.text == "# readme\nsecond line"

    async def test_nul_byte_is_not_text(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="bin.dat",
            )
        assert exc.value.code == "not_text"

    async def test_invalid_utf8_is_not_text(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="bad.txt",
            )
        assert exc.value.code == "not_text"

    async def test_file_over_the_text_cap_is_too_large(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_FILES_READ_MAX_BYTES", 10)
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="notes.txt",
            )
        assert exc.value.code == "too_large"
        assert sftp.opened == []  # refused before the file is opened

    async def test_read_on_a_directory_is_not_file(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="projects",
            )
        assert exc.value.code == "not_file"

    async def test_root_is_not_readable_as_a_file(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="",
            )
        assert exc.value.code == "invalid_path"

    async def test_missing_file_is_not_found(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_text(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="ghost.txt",
            )
        assert exc.value.code == "not_found"

    async def test_handle_is_closed_after_reading(self, monkeypatch):
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        await files.read_text(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="notes.txt",
        )

        assert sftp.handles and all(handle.closed for handle in sftp.handles)


# ---------------------------------------------------------------------------
# Read bytes
# ---------------------------------------------------------------------------


class TestReadBytes:
    async def test_bytes_returns_content_and_type(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        blob = await files.read_bytes(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="logo.png",
        )

        assert blob.path == "logo.png"
        assert blob.content_type == "image/png"
        assert blob.content.startswith(b"\x89PNG")
        assert blob.size == len(blob.content)
        assert blob.version == f"{MTIME}:{len(blob.content)}"
        assert blob.absolute_path == f"{ROOT}/logo.png"

    async def test_binary_content_is_returned_unchanged(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        blob = await files.read_bytes(
            connection=_connection(),
            credential=_credential(),
            root_path=ROOT,
            path="bin.dat",
        )

        assert blob.content == b"\x00\x01\x02binary"
        assert blob.content_type == "application/octet-stream"

    async def test_bytes_over_the_cap_is_too_large(self, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_FILES_BYTES_MAX_BYTES", 8)
        sftp = _tree()
        _patch_connect(monkeypatch, sftp)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_bytes(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="logo.png",
            )
        assert exc.value.code == "too_large"
        assert sftp.opened == []

    async def test_bytes_on_a_directory_is_not_file(self, monkeypatch):
        _patch_connect(monkeypatch, _tree())

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.read_bytes(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="projects",
            )
        assert exc.value.code == "not_file"


# ---------------------------------------------------------------------------
# Transport failures
# ---------------------------------------------------------------------------


class TestTransportFailures:
    async def test_unpinned_host_key_is_a_transport_code(self, monkeypatch):
        async def _no_pin(**kwargs):
            raise workspace_ssh.WorkspaceProbeError(
                "host_key_unpinned", "Pin the host key first."
            )

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _no_pin)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="",
            )
        assert exc.value.code == "host_key_unpinned"
        assert exc.value.transport is True
        assert exc.value.status_code == 409

    async def test_connection_is_closed_on_failure(self, monkeypatch):
        sftp = _tree()

        class _BrokenSFTP(_FakeSFTP):
            async def readdir(self, path: str):
                raise asyncssh.SFTPError(4, "broken")

        broken = _BrokenSFTP(sftp._attrs, sftp._files, sftp._links)
        ssh = _FakeSSH(broken)

        async def _connect(**kwargs):
            return ssh, "SHA256:pinned"

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.list_directory(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="",
            )
        assert exc.value.code == "root_unavailable"
        assert exc.value.transport is True
        assert ssh.closed is True

    async def test_unexpected_sftp_error_never_escapes_unnamed(
        self, monkeypatch
    ):
        class _ExplodingSFTP(_FakeSFTP):
            async def stat(self, path: str):
                raise RuntimeError("boom")

        sftp = _tree()
        _patch_connect(
            monkeypatch, _ExplodingSFTP(sftp._attrs, sftp._files, sftp._links)
        )

        with pytest.raises(files.WorkspaceFileError) as exc:
            await files.stat_path(
                connection=_connection(),
                credential=_credential(),
                root_path=ROOT,
                path="notes.txt",
            )
        assert exc.value.code == "ssh_error"
        assert "boom" not in exc.value.message
