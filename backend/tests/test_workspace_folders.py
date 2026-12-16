# =============================================================================
# PH Agent Hub — Remote Workspace Folder Browsing Unit Tests (Issue #720)
# =============================================================================
# Pure helper tests plus the browse/resolve branches with asyncssh
# monkeypatched.  No real SSH server, no database and no network access.
# =============================================================================

from types import SimpleNamespace

import asyncssh
import pytest

from src.core.config import settings
from src.services import workspace_folders as folders
from src.services import workspace_ssh

pytestmark = [pytest.mark.unit]

DIR = asyncssh.FILEXFER_TYPE_DIRECTORY
FILE = asyncssh.FILEXFER_TYPE_REGULAR
LINK = asyncssh.FILEXFER_TYPE_SYMLINK


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _Attrs:
    def __init__(self, file_type, permissions: int = 0o755):
        self.type = file_type
        self.permissions = permissions


class _Entry:
    def __init__(self, filename: str, attrs: _Attrs):
        self.filename = filename
        self.attrs = attrs


class _FakeSFTP:
    """A tiny in-memory SFTP tree keyed by absolute path."""

    def __init__(self, attrs_by_path, listings, realpath_map=None):
        self._attrs = attrs_by_path
        self._listings = listings
        self._realpath = realpath_map or {}
        self.readdir_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def realpath(self, path: str) -> str:
        if path in self._realpath:
            return self._realpath[path]
        return path

    async def lstat(self, path: str):
        if path not in self._attrs:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return self._attrs[path]

    async def readdir(self, path: str):
        self.readdir_calls.append(path)
        if path not in self._listings:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return [
            _Entry(name, attrs) for name, attrs in self._listings[path]
        ]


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


def _connection(root_path: str = "/srv/app"):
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
    """Root with a repo, a nested folder, a symlink, a file and a dot-folder."""

    attrs = {
        "/srv/app": _Attrs(DIR),
        "/srv/app/projects": _Attrs(DIR),
        "/srv/app/projects/repo": _Attrs(DIR),
        "/srv/app/projects/link": _Attrs(LINK, 0o777),
        "/srv/app/projects/README.md": _Attrs(FILE, 0o644),
        "/srv/app/.config": _Attrs(DIR),
        "/srv/app/projects/repo/.git": _Attrs(DIR),
    }
    listings = {
        "/srv/app": [
            ("projects", _Attrs(DIR)),
            (".config", _Attrs(DIR)),
            ("notes.txt", _Attrs(FILE, 0o644)),
            ("escape", _Attrs(LINK, 0o777)),
        ],
        "/srv/app/projects": [
            ("repo", _Attrs(DIR)),
            ("link", _Attrs(LINK, 0o777)),
            ("README.md", _Attrs(FILE, 0o644)),
        ],
        "/srv/app/projects/repo": [(".git", _Attrs(DIR))],
    }
    return attrs, listings


def _patch_connect(monkeypatch, sftp: _FakeSFTP):
    ssh = _FakeSSH(sftp)

    async def _connect(**kwargs):
        return ssh, "SHA256:pinned"

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return ssh


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestPureHelpers:
    def test_clean_relative_path_normalises(self):
        assert folders._clean_relative_path("") == ""
        assert folders._clean_relative_path(None) == ""
        assert folders._clean_relative_path(".") == ""
        assert folders._clean_relative_path("projects//repo/") == "projects/repo"
        assert folders._clean_relative_path(" ./projects/./repo ") == "projects/repo"

    @pytest.mark.parametrize("value", ["..", "../x", "a/../b", "a/../../b"])
    def test_clean_relative_path_refuses_traversal(self, value):
        with pytest.raises(folders._FolderError) as exc:
            folders._clean_relative_path(value)
        assert exc.value.code == "folder_outside_root"

    def test_parent_of(self):
        assert folders._parent_of("") is None
        assert folders._parent_of("projects") is None
        assert folders._parent_of("projects/repo") == "projects"
        assert folders._parent_of("a/b/c") == "a/b"

    def test_attrs_classification(self):
        assert folders._is_directory(_Attrs(DIR))
        assert folders._is_symlink(_Attrs(LINK))
        assert not folders._is_directory(_Attrs(LINK))
        assert not folders._is_symlink(_Attrs(DIR))
        assert not folders._is_directory(_Attrs(FILE))
        # Permission-bit fallback when the type is absent.
        fallback_dir = SimpleNamespace(type=None, permissions=0o040755)
        fallback_link = SimpleNamespace(type=None, permissions=0o120777)
        assert folders._is_directory(fallback_dir)
        assert folders._is_symlink(fallback_link)


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


class TestListFolder:
    async def test_root_listing_shape(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="",
        )

        assert result.ok is True
        assert result.code is None
        assert result.path == ""
        assert result.absolute_path == "/srv/app"
        assert result.parent is None
        assert result.is_repo is False
        assert result.file_count == 1
        assert result.truncated is False
        names = [entry.name for entry in result.entries]
        # Visible directories first, then symlinks, then hidden entries.
        assert names[0] == "projects"
        assert "escape" in names
        assert ".config" in names
        assert "notes.txt" not in names
        escape = next(e for e in result.entries if e.name == "escape")
        assert escape.is_symlink is True
        assert escape.selectable is False
        assert escape.path == "escape"
        hidden = next(e for e in result.entries if e.name == ".config")
        assert hidden.hidden is True
        assert hidden.selectable is True
        assert hidden.path == ".config"

    async def test_nested_folder_sets_parent_and_relative_paths(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )

        assert result.ok is True
        assert result.path == "projects"
        assert result.parent is None
        assert result.absolute_path == "/srv/app/projects"
        repo = next(e for e in result.entries if e.name == "repo")
        assert repo.path == "projects/repo"
        assert result.file_count == 1

    async def test_repo_detected_from_git_folder(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/repo",
        )

        assert result.ok is True
        assert result.is_repo is True
        assert result.parent == "projects"
        assert [e.name for e in result.entries] == [".git"]

    async def test_root_symlink_is_resolved_before_the_walk(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        listings["/mnt/data"] = listings["/srv/app"]
        listings["/mnt/data/projects"] = listings["/srv/app/projects"]
        attrs["/mnt/data"] = attrs["/srv/app"]
        attrs["/mnt/data/projects"] = attrs["/srv/app/projects"]
        sftp = _FakeSFTP(
            attrs, listings, realpath_map={"/srv/app": "/mnt/data"}
        )
        _patch_connect(monkeypatch, sftp)

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )

        assert result.ok is True
        assert result.path == "projects"
        # Display path keeps the configured root, not the resolved one.
        assert result.absolute_path == "/srv/app/projects"

    async def test_entry_cap_truncates(self, monkeypatch):
        folders.clear_folder_cache()
        monkeypatch.setattr(settings, "WORKSPACE_FOLDER_LIST_MAX_ENTRIES", 2)
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="",
        )

        assert result.ok is True
        assert result.truncated is True
        assert len(result.entries) == 2


# ---------------------------------------------------------------------------
# Failure mapping
# ---------------------------------------------------------------------------


class TestFailureMapping:
    async def test_missing_folder_is_definitive(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/ghost",
        )

        assert result.ok is False
        assert result.code == "folder_not_found"
        assert result.code in folders.DEFINITIVE_CODES

    async def test_symlink_component_is_refused(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/link",
        )

        assert result.ok is False
        assert result.code == "folder_symlink"
        assert result.code in folders.DEFINITIVE_CODES

    async def test_file_in_path_is_not_a_directory(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/README.md",
        )

        assert result.ok is False
        assert result.code == "folder_not_directory"
        assert result.code in folders.DEFINITIVE_CODES

    async def test_permission_denied_readdir_is_definitive(self, monkeypatch):
        folders.clear_folder_cache()

        class _DeniedSFTP(_FakeSFTP):
            async def readdir(self, path: str):
                raise asyncssh.SFTPPermissionDenied(3, "Permission denied")

        attrs, listings = _tree()
        _patch_connect(monkeypatch, _DeniedSFTP(attrs, listings))

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="",
        )

        assert result.ok is False
        assert result.code == "folder_permission_denied"

    async def test_traversal_never_reaches_the_host(self, monkeypatch):
        folders.clear_folder_cache()
        calls = []

        async def _connect(**kwargs):  # pragma: no cover - must not run
            calls.append(kwargs)
            raise AssertionError("connect_for_helper must not be called")

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="../etc",
        )

        assert result.ok is False
        assert result.code == "folder_outside_root"
        assert calls == []

    async def test_unpinned_host_key_is_not_definitive(self, monkeypatch):
        folders.clear_folder_cache()

        async def _no_pin(**kwargs):
            raise workspace_ssh.WorkspaceProbeError(
                "host_key_unpinned", "Pin the host key first."
            )

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _no_pin)

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )

        assert result.ok is False
        assert result.code == "host_key_unpinned"
        assert result.code not in folders.DEFINITIVE_CODES

    async def test_connection_is_closed_on_failure(self, monkeypatch):
        folders.clear_folder_cache()

        class _BrokenSFTP(_FakeSFTP):
            async def readdir(self, path: str):
                raise asyncssh.SFTPError(4, "broken")

        attrs, listings = _tree()
        ssh = _FakeSSH(_BrokenSFTP(attrs, listings))

        async def _connect(**kwargs):
            return ssh, "SHA256:pinned"

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)

        result = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="",
        )

        assert result.ok is False
        # A bare SFTPError is inconclusive (mapped by workspace_ssh), never a
        # refusal about the folder itself.
        assert result.code == "root_unavailable"
        assert result.code not in folders.DEFINITIVE_CODES
        assert ssh.closed is True


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class TestFolderCache:
    async def test_second_call_is_served_from_the_cache(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        first = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )
        second = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )

        assert first == second
        assert len(sftp.readdir_calls) == 1

    async def test_refresh_bypasses_the_cache(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        await folders.list_folder(
            connection=_connection(), credential=_credential(), path="projects"
        )
        await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
            refresh=True,
        )

        assert len(sftp.readdir_calls) == 2

    async def test_connection_edit_invalidates_the_cache(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        await folders.list_folder(
            connection=_connection(), credential=_credential(), path="projects"
        )
        edited = _connection()
        edited.updated_at = "2026-02-02T00:00:00+00:00"
        await folders.list_folder(
            connection=edited, credential=_credential(), path="projects"
        )

        assert len(sftp.readdir_calls) == 2

    async def test_failures_are_not_cached(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        missing = await folders.list_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/ghost",
        )
        assert missing.ok is False
        assert folders._cache_get(
            folders._cache_key(_connection(), _credential(), "projects/ghost")
        ) is None

    async def test_zero_ttl_disables_the_cache(self, monkeypatch):
        folders.clear_folder_cache()
        monkeypatch.setattr(settings, "WORKSPACE_FOLDER_CACHE_SECONDS", 0)
        attrs, listings = _tree()
        sftp = _FakeSFTP(attrs, listings)
        _patch_connect(monkeypatch, sftp)

        await folders.list_folder(
            connection=_connection(), credential=_credential(), path="projects"
        )
        await folders.list_folder(
            connection=_connection(), credential=_credential(), path="projects"
        )

        assert len(sftp.readdir_calls) == 2


# ---------------------------------------------------------------------------
# check_folder
# ---------------------------------------------------------------------------


class TestCheckFolder:
    async def test_check_folder_drops_entries(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.check_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects",
        )

        assert result.ok is True
        assert result.path == "projects"
        assert result.absolute_path == "/srv/app/projects"
        assert result.entries == ()

    async def test_check_folder_keeps_failures(self, monkeypatch):
        folders.clear_folder_cache()
        attrs, listings = _tree()
        _patch_connect(monkeypatch, _FakeSFTP(attrs, listings))

        result = await folders.check_folder(
            connection=_connection(),
            credential=_credential(),
            path="projects/ghost",
        )

        assert result.ok is False
        assert result.code == "folder_not_found"
