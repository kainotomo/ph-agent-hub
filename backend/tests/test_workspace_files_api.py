# =============================================================================
# PH Agent Hub — Session Workspace File API Tests (Issue #733)
# =============================================================================
# HTTP-level coverage for GET /api/workspace/sessions/{id}/files[,
# /stat, /read, /bytes]: session resolution, root confinement, the named error
# bodies, paging, and the connection-level states.  The SSH transport is faked
# at ``workspace_ssh.connect_for_helper`` (the same seam the folder tests use)
# so the whole route -> service -> confinement path runs for real.
# =============================================================================

import asyncio

import asyncssh
import httpx
import pytest
import pytest_asyncio

from src.core.config import settings
from src.core.redis import delete_temp_session
from src.main import app
from src.services import workspace_folders, workspace_ssh

pytestmark = [pytest.mark.integration]

DIR = asyncssh.FILEXFER_TYPE_DIRECTORY
FILE = asyncssh.FILEXFER_TYPE_REGULAR
LINK = asyncssh.FILEXFER_TYPE_SYMLINK

ROOT = "/srv/app"
NOTES = "line1\nline2\nline3\nline4\nline5\n"
MTIME = 1_700_000_000


# ---------------------------------------------------------------------------
# Fake SSH/SFTP transport
# ---------------------------------------------------------------------------


class _Attrs:
    def __init__(self, file_type, size: int = 0, permissions: int = 0o644):
        self.type = file_type
        self.size = size
        self.mtime = MTIME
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
    """A small in-memory tree keyed by absolute path."""

    def __init__(self, attrs, files, links, listings):
        self._attrs = attrs
        self._files = files
        self._links = links
        self._listings = listings

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def realpath(self, path: str) -> str:
        return self._links.get(path, path)

    async def stat(self, path: str):
        if path not in self._attrs:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return self._attrs[path]

    async def readdir(self, path: str):
        children = self._listings.get(path)
        if children is None:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return [_Entry(name, attrs) for name, attrs in children]

    async def open(self, path: str, mode: str = "rb", encoding=None):
        if path not in self._files:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return _FakeHandle(self._files[path])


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


def _fake_tree() -> _FakeSFTP:
    files = {
        f"{ROOT}/notes.txt": NOTES.encode(),
        f"{ROOT}/README.md": b"# readme\n",
        f"{ROOT}/bin.dat": b"\x00\x01binary",
        f"{ROOT}/bad.txt": b"\xff\xfe not utf8",
        f"{ROOT}/.env": b"SECRET=1\n",
        f"{ROOT}/projects/alpha.py": b"print('hi')\n",
    }
    links = {
        f"{ROOT}/escape": "/etc/passwd",  # leaves the root
        f"{ROOT}/inner": f"{ROOT}/projects",  # stays inside
    }
    attrs: dict[str, _Attrs] = {
        ROOT: _Attrs(DIR, permissions=0o755),
        f"{ROOT}/projects": _Attrs(DIR, permissions=0o755),
    }
    for path, data in files.items():
        attrs[path] = _Attrs(FILE, size=len(data))
    for path in links:
        attrs[path] = _Attrs(LINK, permissions=0o777)

    listings: dict[str, list[tuple[str, _Attrs]]] = {}
    for path, item_attrs in attrs.items():
        parent, _, name = path.rpartition("/")
        listings.setdefault(parent or "/", []).append((name, item_attrs))
    return _FakeSFTP(attrs, files, links, listings)


def _patch_transport(monkeypatch, sftp: _FakeSFTP) -> list[dict]:
    """Fake ``connect_for_helper``; returns the recorded call kwargs."""

    ssh = _FakeSSH(sftp)
    calls: list[dict] = []

    async def _connect(**kwargs):
        calls.append(kwargs)
        return ssh, "SHA256:pinned"

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return calls


def _forbid_connect(monkeypatch) -> list[dict]:
    """Fail the test if the transport is reached (a path refusal must be local)."""

    calls: list[dict] = []

    async def _connect(**kwargs):  # pragma: no cover - must not run
        calls.append(kwargs)
        raise AssertionError("connect_for_helper must not be called")

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return calls


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def async_client(override_get_db) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture(autouse=True)
def _no_folder_check(monkeypatch):
    """Issue #720 — binding a session folder never opens a real SSH connection."""

    async def _ok_check(*args, **kwargs):
        return workspace_folders.FolderListing(ok=True, path=kwargs.get("path") or "")

    monkeypatch.setattr(workspace_folders, "check_folder", _ok_check)
    workspace_folders.clear_folder_cache()


async def _create_connection(client: httpx.AsyncClient, headers: dict, **overrides) -> dict:
    payload = {
        "name": "Dev box",
        "host": "dev.example.com",
        "port": 2222,
        "ssh_user": "dev",
        "root_path": ROOT,
    }
    payload.update(overrides)
    response = await client.post("/api/workspace/connections", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _add_key(client: httpx.AsyncClient, headers: dict, connection_id: str) -> None:
    response = await client.put(
        f"/api/workspace/connections/{connection_id}/credential",
        json={"generate": True},
        headers=headers,
    )
    assert response.status_code == 200, response.text


async def _bound_session(
    client: httpx.AsyncClient,
    headers: dict,
    *,
    workspace_path: str | None = None,
    is_temporary: bool = False,
) -> str:
    """Create a connection with a key and a session bound to it."""

    connection = await _create_connection(client, headers)
    await _add_key(client, headers, connection["id"])
    created = await client.post(
        "/api/chat/session",
        json={"title": "Workspace files", "is_temporary": is_temporary},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    body: dict = {"workspace_connection_id": connection["id"]}
    if workspace_path is not None:
        body["workspace_path"] = workspace_path
    bound = await client.put(
        f"/api/chat/session/{session_id}/workspace", json=body, headers=headers
    )
    assert bound.status_code == 200, bound.text
    return session_id


def _files_url(session_id: str, suffix: str = "") -> str:
    return f"/api/workspace/sessions/{session_id}/files{suffix}"


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


class TestFileApiHappyPaths:
    async def test_list_stat_read_and_bytes(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())

        listing = await async_client.get(_files_url(session_id), headers=headers)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["path"] == ""
        assert body["absolute_path"] == ROOT
        assert body["truncated"] is False
        names = [entry["name"] for entry in body["entries"]]
        assert names == [
            "projects",  # directories first
            "bad.txt",
            "bin.dat",
            "escape",
            "inner",
            "notes.txt",
            "README.md",  # case-insensitive
        ]
        assert ".env" not in names
        by_name = {entry["name"]: entry for entry in body["entries"]}
        assert by_name["projects"]["type"] == "directory"
        assert by_name["projects"]["size"] is None
        assert by_name["notes.txt"]["type"] == "file"
        assert by_name["notes.txt"]["size"] == len(NOTES)
        # A symlink entry is reported as "other" — the listing stays one call.
        assert by_name["escape"]["type"] == "other"

        stat = await async_client.get(
            _files_url(session_id, "/stat"),
            params={"path": "notes.txt"},
            headers=headers,
        )
        assert stat.status_code == 200, stat.text
        stat_body = stat.json()
        assert stat_body["path"] == "notes.txt"
        assert stat_body["absolute_path"] == f"{ROOT}/notes.txt"
        assert stat_body["kind"] == "file"
        assert stat_body["size"] == len(NOTES)
        assert stat_body["version"] == f"{MTIME}:{len(NOTES)}"

        page = await async_client.get(
            _files_url(session_id, "/read"),
            params={"path": "notes.txt", "offset": 1, "limit": 2},
            headers=headers,
        )
        assert page.status_code == 200, page.text
        page_body = page.json()
        assert page_body["offset"] == 1
        assert page_body["text"] == "line1\nline2"
        assert page_body["lines"] == 2
        assert page_body["eof"] is False
        assert page_body["version"] == stat_body["version"]

        last = await async_client.get(
            _files_url(session_id, "/read"),
            params={"path": "notes.txt", "offset": 5, "limit": 2},
            headers=headers,
        )
        assert last.status_code == 200, last.text
        assert last.json()["text"] == "line5"
        assert last.json()["eof"] is True

        blob = await async_client.get(
            _files_url(session_id, "/bytes"),
            params={"path": "notes.txt"},
            headers=headers,
        )
        assert blob.status_code == 200, blob.text
        assert blob.content == NOTES.encode()
        assert blob.headers["content-type"].startswith("text/plain")
        assert blob.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in blob.headers["content-security-policy"]
        assert "notes.txt" in blob.headers["content-disposition"]

    async def test_hidden_entries_are_opt_in(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())

        default = await async_client.get(_files_url(session_id), headers=headers)
        assert ".env" not in [entry["name"] for entry in default.json()["entries"]]

        shown = await async_client.get(
            _files_url(session_id), params={"include_hidden": "true"}, headers=headers
        )
        assert shown.status_code == 200, shown.text
        assert ".env" in [entry["name"] for entry in shown.json()["entries"]]

    async def test_session_workspace_path_is_the_root(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(
            async_client, headers, workspace_path="projects"
        )
        _patch_transport(monkeypatch, _fake_tree())

        listing = await async_client.get(_files_url(session_id), headers=headers)
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["absolute_path"] == f"{ROOT}/projects"
        assert [entry["name"] for entry in body["entries"]] == ["alpha.py"]

    async def test_limit_above_the_server_page_is_clamped(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())
        monkeypatch.setattr(settings, "WORKSPACE_FILES_READ_MAX_LINES", 2)

        page = await async_client.get(
            _files_url(session_id, "/read"),
            params={"path": "notes.txt", "limit": 99999},
            headers=headers,
        )
        assert page.status_code == 200, page.text
        assert page.json()["lines"] == 2
        assert page.json()["text"] == "line1\nline2"

    async def test_temporary_session_lists_its_workspace(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        temp_id = await _bound_session(async_client, headers, is_temporary=True)
        _patch_transport(monkeypatch, _fake_tree())
        try:
            listing = await async_client.get(_files_url(temp_id), headers=headers)
            assert listing.status_code == 200, listing.text
            assert "notes.txt" in [
                entry["name"] for entry in listing.json()["entries"]
            ]
        finally:
            await delete_temp_session(temp_id)


# ---------------------------------------------------------------------------
# Confinement and named errors
# ---------------------------------------------------------------------------


class TestFileApiNamedErrors:
    @pytest.mark.parametrize("bad_path", ["..", "../etc", "a/../../b", "/etc"])
    async def test_escaping_paths_answer_outside_workspace(
        self, async_client, auth_headers, test_user, monkeypatch, bad_path
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        for suffix in ("", "/stat", "/read", "/bytes"):
            response = await async_client.get(
                _files_url(session_id, suffix),
                params={"path": bad_path},
                headers=headers,
            )
            assert response.status_code == 400, (suffix, response.text)
            assert response.json()["code"] == "outside_workspace"
        assert calls == []

    async def test_escaping_symlink_and_inner_symlink(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())

        escape = await async_client.get(
            _files_url(session_id, "/stat"),
            params={"path": "escape"},
            headers=headers,
        )
        assert escape.status_code == 400, escape.text
        assert escape.json()["code"] == "outside_workspace"

        inner = await async_client.get(
            _files_url(session_id, "/stat"),
            params={"path": "inner"},
            headers=headers,
        )
        assert inner.status_code == 200, inner.text
        assert inner.json()["kind"] == "directory"

    async def test_not_directory_not_found_not_text_and_too_large(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())

        not_directory = await async_client.get(
            _files_url(session_id), params={"path": "notes.txt"}, headers=headers
        )
        assert not_directory.status_code == 400
        assert not_directory.json()["code"] == "not_directory"

        not_found = await async_client.get(
            _files_url(session_id, "/stat"),
            params={"path": "ghost.txt"},
            headers=headers,
        )
        assert not_found.status_code == 404
        assert not_found.json()["code"] == "not_found"

        for binary in ("bin.dat", "bad.txt"):
            not_text = await async_client.get(
                _files_url(session_id, "/read"),
                params={"path": binary},
                headers=headers,
            )
            assert not_text.status_code == 415, (binary, not_text.text)
            assert not_text.json()["code"] == "not_text"

        monkeypatch.setattr(settings, "WORKSPACE_FILES_BYTES_MAX_BYTES", 4)
        too_large = await async_client.get(
            _files_url(session_id, "/bytes"),
            params={"path": "notes.txt"},
            headers=headers,
        )
        assert too_large.status_code == 413
        assert too_large.json()["code"] == "too_large"

        read_on_dir = await async_client.get(
            _files_url(session_id, "/read"),
            params={"path": "projects"},
            headers=headers,
        )
        assert read_on_dir.status_code == 400
        assert read_on_dir.json()["code"] == "not_file"


# ---------------------------------------------------------------------------
# Session and connection states
# ---------------------------------------------------------------------------


class TestFileApiSessionStates:
    async def test_foreign_session_is_a_404(
        self, async_client, auth_headers, test_user, second_user, monkeypatch
    ):
        owner = auth_headers(test_user)
        session_id = await _bound_session(async_client, owner)
        other = auth_headers(second_user)
        _forbid_connect(monkeypatch)

        for suffix in ("", "/stat", "/read", "/bytes"):
            response = await async_client.get(
                _files_url(session_id, suffix),
                params={"path": "notes.txt"},
                headers=other,
            )
            assert response.status_code == 404, (suffix, response.text)

    async def test_session_without_a_workspace_is_no_workspace(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        created = await async_client.post(
            "/api/chat/session", json={"title": "No workspace"}, headers=headers
        )
        assert created.status_code == 201, created.text
        _forbid_connect(monkeypatch)

        response = await async_client.get(
            _files_url(created.json()["id"]), headers=headers
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "no_workspace"

    async def test_disabled_connection_is_a_named_error_not_a_500(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        connection = (await async_client.get(
            "/api/workspace/connections", headers=headers
        )).json()["items"][0]
        disabled = await async_client.post(
            f"/api/workspace/connections/{connection['id']}/disable",
            headers=headers,
        )
        assert disabled.status_code == 200, disabled.text
        _forbid_connect(monkeypatch)

        response = await async_client.get(_files_url(session_id), headers=headers)
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "connection_disabled"

    async def test_removed_key_leaves_the_session_unbound(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        """Deleting the SSH key unbinds the session (Issue #692 behaviour).

        The binding cannot outlive the key it needs, so the file API answers
        ``no_workspace`` — the same code as a session that was never bound —
        rather than reaching for a credential that is gone.
        """

        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        connection = (await async_client.get(
            "/api/workspace/connections", headers=headers
        )).json()["items"][0]
        removed = await async_client.delete(
            f"/api/workspace/connections/{connection['id']}/credential",
            headers=headers,
        )
        assert removed.status_code == 204, removed.text
        _forbid_connect(monkeypatch)

        response = await async_client.get(_files_url(session_id), headers=headers)
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "no_workspace"

    async def test_transport_failure_sets_and_success_clears_last_error(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        connection = (await async_client.get(
            "/api/workspace/connections", headers=headers
        )).json()["items"][0]

        async def _unpinned(**kwargs):
            raise workspace_ssh.WorkspaceProbeError(
                "host_key_unpinned", "Pin the host key first."
            )

        monkeypatch.setattr(workspace_ssh, "connect_for_helper", _unpinned)
        failed = await async_client.get(_files_url(session_id), headers=headers)
        assert failed.status_code == 409, failed.text
        assert failed.json()["code"] == "host_key_unpinned"

        read = await async_client.get(
            f"/api/workspace/connections/{connection['id']}", headers=headers
        )
        assert read.status_code == 200, read.text
        assert read.json()["last_error"].startswith("host_key_unpinned:")

        _patch_transport(monkeypatch, _fake_tree())
        ok = await async_client.get(_files_url(session_id), headers=headers)
        assert ok.status_code == 200, ok.text
        cleared = await async_client.get(
            f"/api/workspace/connections/{connection['id']}", headers=headers
        )
        assert cleared.json()["last_error"] is None

    async def test_file_contents_are_never_logged(
        self, async_client, auth_headers, test_user, monkeypatch, caplog
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, _fake_tree())

        with caplog.at_level("DEBUG"):
            await async_client.get(
                _files_url(session_id, "/read"),
                params={"path": "notes.txt"},
                headers=headers,
            )
        assert "line2" not in caplog.text
