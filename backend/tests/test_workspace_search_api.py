# =============================================================================
# PH Agent Hub — Session Workspace Search API Tests (Issue #735)
# =============================================================================
# Coverage for GET /api/workspace/sessions/{id}/files/search: name vs path
# matching, hidden entries, ignore files (only inside a git repository for
# .gitignore, always for .ignore, plus global git excludes), exclusions, the
# result/entry/time bounds, confinement, and the session/connection states.
# The SSH transport is faked at ``workspace_ssh.connect_for_helper`` so the
# route -> service -> walker path runs for real without a network or SSH.
# =============================================================================

import asyncio
import posixpath

import asyncssh
import httpx
import pytest
import pytest_asyncio

from src.core.config import settings
from src.main import app
from src.services import workspace_files as files
from src.services import workspace_folders, workspace_ssh

pytestmark = [pytest.mark.integration]

DIR = asyncssh.FILEXFER_TYPE_DIRECTORY
FILE = asyncssh.FILEXFER_TYPE_REGULAR
LINK = asyncssh.FILEXFER_TYPE_SYMLINK
MTIME = 1_700_000_000

ROOT = "/srv/app"
HOME = "/home/dev"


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
    """A small in-memory SFTP tree keyed by absolute path.

    ``denied`` lists paths whose stat/readdir/open answers
    ``SFTPPermissionDenied``; ``links`` maps a path to what ``realpath``
    resolves it to (``{".": HOME}`` makes the remote-home probe work).
    """

    def __init__(self, attrs, files, links, listings, denied=()):
        self._attrs = attrs
        self._files = files
        self._links = links
        self._listings = listings
        self._denied = set(denied)
        self.readdir_calls: list[str] = []
        self.realpath_calls: list[str] = []
        self.opened: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def _check_denied(self, path: str) -> None:
        if path in self._denied:
            raise asyncssh.SFTPPermissionDenied(3, "Permission denied")

    async def realpath(self, path: str) -> str:
        self.realpath_calls.append(path)
        return self._links.get(path, path)

    async def stat(self, path: str):
        self._check_denied(path)
        if path not in self._attrs:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return self._attrs[path]

    async def readdir(self, path: str):
        self._check_denied(path)
        self.readdir_calls.append(path)
        children = self._listings.get(path)
        if children is None:
            raise asyncssh.SFTPNoSuchFile(2, "No such file")
        return [_Entry(name, attrs) for name, attrs in children]

    async def open(self, path: str, mode: str = "rb", encoding=None):
        self._check_denied(path)
        self.opened.append(path)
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


def _tree(
    files: dict[str, bytes] | None = None,
    *,
    dirs=(),
    git: bool = False,
    extra_files: dict[str, bytes] | None = None,
    links: dict[str, str] | None = None,
    symlinks: dict[str, str] | None = None,
    denied=(),
) -> _FakeSFTP:
    """Build an in-memory SFTP tree rooted at ``ROOT``.

    ``files`` keys are workspace-relative; ``extra_files`` are absolute paths
    outside the workspace (a remote home directory, a sibling directory that
    must never leak).  ``git=True`` adds a root ``.git`` gitfile marker.
    """

    base_files = {
        f"{ROOT}/{rel}": data for rel, data in (files or {}).items()
    }
    if git:
        base_files[f"{ROOT}/.git"] = b"gitdir: /srv/repo/.git\n"
    all_files = dict(base_files)
    all_files.update(extra_files or {})

    dirs_abs = {ROOT}
    for rel in (
        list(files or {}) + list(dirs) + list(symlinks or {})
    ):
        parent = posixpath.dirname(f"{ROOT}/{rel}")
        while parent and parent != ROOT and parent.startswith(ROOT + "/"):
            dirs_abs.add(parent)
            parent = posixpath.dirname(parent)

    attrs = {path: _Attrs(DIR, permissions=0o755) for path in dirs_abs}
    for path, data in all_files.items():
        attrs[path] = _Attrs(FILE, size=len(data))
    for rel in (symlinks or {}):
        attrs[f"{ROOT}/{rel}"] = _Attrs(LINK, permissions=0o777)

    listings: dict[str, list[tuple[str, _Attrs]]] = {}
    for path, item_attrs in attrs.items():
        parent, _, name = path.rpartition("/")
        listings.setdefault(parent or "/", []).append((name, item_attrs))
    return _FakeSFTP(attrs, all_files, links or {}, listings, denied)


def _patch_transport(monkeypatch, sftp: _FakeSFTP) -> None:
    ssh = _FakeSSH(sftp)

    async def _connect(**kwargs):
        return ssh, "SHA256:pinned"

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)


def _forbid_connect(monkeypatch) -> list[dict]:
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
    """Binding a session folder never opens a real SSH connection."""

    async def _ok_check(*args, **kwargs):
        return workspace_folders.FolderListing(
            ok=True, path=kwargs.get("path") or ""
        )

    monkeypatch.setattr(workspace_folders, "check_folder", _ok_check)
    workspace_folders.clear_folder_cache()


async def _create_connection(
    client: httpx.AsyncClient, headers: dict, **overrides
) -> dict:
    payload = {
        "name": "Dev box",
        "host": "dev.example.com",
        "port": 2222,
        "ssh_user": "dev",
        "root_path": ROOT,
    }
    payload.update(overrides)
    response = await client.post(
        "/api/workspace/connections", json=payload, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _add_key(
    client: httpx.AsyncClient, headers: dict, connection_id: str
) -> None:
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
    connection = await _create_connection(client, headers)
    await _add_key(client, headers, connection["id"])
    created = await client.post(
        "/api/chat/session",
        json={"title": "Workspace search", "is_temporary": is_temporary},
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


def _search_url(session_id: str) -> str:
    return f"/api/workspace/sessions/{session_id}/files/search"


def _paths(body: dict) -> list[str]:
    return [match["path"] for match in body["matches"]]


# ---------------------------------------------------------------------------
# Pure search helpers
# ---------------------------------------------------------------------------


class TestPureSearchHelpers:
    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("  read ", "read"),
            ("../../", "../../"),
            ("a/b", "a/b"),
        ],
    )
    def test_clean_search_query_strips_and_keeps_dotdot(self, query, expected):
        assert files.clean_search_query(query) == expected

    @pytest.mark.parametrize("query", ["", "   ", "\x00", "a\nb", "x" * 2000])
    def test_clean_search_query_refuses_invalid(self, query):
        with pytest.raises(files.WorkspaceFileError) as exc:
            files.clean_search_query(query)
        assert exc.value.code == "invalid_query"
        assert exc.value.status_code == 400

    def test_parse_exclude_rules_name_vs_path(self):
        rules = files.parse_exclude_rules(
            ["node_modules", "/src/build/", "docs/guide.md", "  .git  "]
        )
        assert [(rule.value, rule.is_path) for rule in rules] == [
            ("node_modules", False),
            ("src/build", True),
            ("docs/guide.md", True),
            (".git", False),
        ]

    @pytest.mark.parametrize(
        "value",
        ["", "   ", "*.py", "node_?", "[abc]", "a{b}", "!keep", "../etc"],
    )
    def test_parse_exclude_rules_refuses_blank_glob_and_escape(self, value):
        with pytest.raises(files.WorkspaceFileError) as exc:
            files.parse_exclude_rules([value])
        assert exc.value.code == "invalid_exclude_rule"
        assert exc.value.status_code == 400

    def test_exclude_matching(self):
        rules = files.parse_exclude_rules(["node_modules", "src/build"])
        assert files._is_excluded(
            rules, rel_path="a/node_modules", name="node_modules"
        )
        assert files._is_excluded(
            rules, rel_path="src/build", name="build"
        )
        assert not files._is_excluded(
            rules, rel_path="build", name="build"
        )
        assert not files._is_excluded(
            rules, rel_path="src/build/out.txt", name="out.txt"
        )

    def test_gitignore_patterns(self):
        rules = files.parse_ignore_file(
            "# comment\n"
            "\n"
            "*.log\n"
            "!keep.log\n"
            "build/\n"
            "/root.txt\n"
            "docs/**/draft.md\n"
            "**/temp.txt\n"
            "?.md\n"
            "file[0-9].txt\n"
            "\\#literal\n"
        )
        layer = files.IgnoreLayer(rules=rules, base="")

        def ignored(rel, kind="file"):
            return files._is_ignored(
                rel, posixpath.basename(rel), kind, [layer]
            )

        assert ignored("app.log")
        assert not ignored("keep.log")
        assert ignored("build", "directory")
        assert not ignored("build")
        assert ignored("root.txt")
        assert not ignored("sub/root.txt")
        assert ignored("docs/draft.md")
        assert ignored("docs/a/b/draft.md")
        assert ignored("temp.txt")
        assert ignored("sub/temp.txt")
        assert ignored("a.md")
        assert not ignored("ab.md")
        assert ignored("file3.txt")
        assert ignored("#literal")

    def test_nested_ignore_layer_negation(self):
        root_rules = files.parse_ignore_file("*.log\n")
        sub_rules = files.parse_ignore_file("!keep.log\n")
        layers = [
            files.IgnoreLayer(rules=root_rules, base=""),
            files.IgnoreLayer(rules=sub_rules, base="sub"),
        ]
        assert files._is_ignored(
            "keep.log", "keep.log", "file", layers
        )
        assert not files._is_ignored(
            "sub/keep.log", "keep.log", "file", layers
        )
        assert files._is_ignored(
            "sub/other.log", "other.log", "file", layers
        )

    def test_ancestor_layer_prefix_and_global_config_parser(self):
        # A rule anchored at an ancestor (the repository root) sees the
        # workspace path prefixed with the session root's repo-relative path.
        rules = files.parse_ignore_file("/packages/app/dist\n*.log\n")
        layer = files.IgnoreLayer(
            rules=rules, base=None, prefix="packages/app"
        )
        assert files._is_ignored(
            "dist", "dist", "directory", [layer]
        )
        assert files._is_ignored(
            "x.log", "x.log", "file", [layer]
        )
        assert not files._is_ignored(
            "sub/dist", "dist", "directory", [layer]
        )
        assert (
            files._git_config_excludesfile(
                "[user]\n\tname = Dev\n[core]\n\texcludesFile = ~/.gitignore_global\n"
            )
            == "~/.gitignore_global"
        )
        assert files._git_config_excludesfile("[user]\n\tname = Dev\n") is None


# ---------------------------------------------------------------------------
# Matching, hidden entries and ignore files
# ---------------------------------------------------------------------------


class TestSearchMatching:
    async def test_name_and_path_queries_are_case_insensitive(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    "README.md": b"# readme\n",
                    "docs/readme.md": b"# docs readme\n",
                    "docs/guide.md": b"# guide\n",
                    "src/main.py": b"print(1)\n",
                }
            ),
        )

        by_name = await async_client.get(
            _search_url(session_id), params={"q": "read"}, headers=headers
        )
        assert by_name.status_code == 200, by_name.text
        body = by_name.json()
        assert set(body) == {"matches", "truncated", "incomplete", "limit"}
        assert body["limit"] == settings.WORKSPACE_FILES_SEARCH_MAX_RESULTS
        assert body["truncated"] is False
        assert body["incomplete"] is False
        assert _paths(body) == ["README.md", "docs/readme.md"]
        assert all(match["type"] == "file" for match in body["matches"])

        upper = await async_client.get(
            _search_url(session_id), params={"q": "READ"}, headers=headers
        )
        assert _paths(upper.json()) == ["README.md", "docs/readme.md"]

        # A query with a / matches the workspace-relative path, not the name.
        by_path = await async_client.get(
            _search_url(session_id),
            params={"q": "DOCS/README"},
            headers=headers,
        )
        assert by_path.status_code == 200, by_path.text
        assert _paths(by_path.json()) == ["docs/readme.md"]

        # Directories are searchable entries too (type directory).
        directory = await async_client.get(
            _search_url(session_id), params={"q": "src"}, headers=headers
        )
        assert directory.status_code == 200, directory.text
        assert directory.json()["matches"] == [
            {"path": "src", "type": "directory"}
        ]

    async def test_hidden_entries_are_opt_in(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".env": b"SECRET=1\n",
                    ".hidden/inside.txt": b"hidden\n",
                    "visible.txt": b"visible\n",
                }
            ),
        )

        for query in ("env", "inside", "hidden"):
            default = await async_client.get(
                _search_url(session_id),
                params={"q": query},
                headers=headers,
            )
            assert default.status_code == 200, default.text
            assert default.json()["matches"] == [], query

        shown = await async_client.get(
            _search_url(session_id),
            params={"q": "hidden", "include_hidden": "true"},
            headers=headers,
        )
        assert shown.status_code == 200, shown.text
        assert shown.json()["matches"] == [
            {"path": ".hidden", "type": "directory"}
        ]

        shown_env = await async_client.get(
            _search_url(session_id),
            params={"q": "env", "include_hidden": "true"},
            headers=headers,
        )
        assert _paths(shown_env.json()) == [".env"]

        shown_child = await async_client.get(
            _search_url(session_id),
            params={"q": "inside", "include_hidden": "true"},
            headers=headers,
        )
        assert _paths(shown_child.json()) == [".hidden/inside.txt"]

    async def test_gitignore_and_dotignore_inside_a_git_repository(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\n!keep.log\nignored/\n",
                    ".ignore": b"secret.txt\n",
                    "app.log": b"a\n",
                    "keep.log": b"k\n",
                    "ignored/inside.txt": b"i\n",
                    "secret.txt": b"s\n",
                    "notes.txt": b"n\n",
                },
                git=True,
            ),
        )

        logs = await async_client.get(
            _search_url(session_id), params={"q": "log"}, headers=headers
        )
        assert _paths(logs.json()) == ["keep.log"]

        ignored_dir = await async_client.get(
            _search_url(session_id), params={"q": "inside"}, headers=headers
        )
        assert ignored_dir.json()["matches"] == []

        ignored_name = await async_client.get(
            _search_url(session_id), params={"q": "ignored"}, headers=headers
        )
        assert ignored_name.json()["matches"] == []

        dotignore = await async_client.get(
            _search_url(session_id), params={"q": "secret"}, headers=headers
        )
        assert dotignore.json()["matches"] == []

        notes = await async_client.get(
            _search_url(session_id), params={"q": "notes"}, headers=headers
        )
        assert _paths(notes.json()) == ["notes.txt"]

    async def test_nested_gitignore_applies_to_its_subtree(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\n",
                    "sub/.gitignore": b"!keep.log\n",
                    "keep.log": b"root\n",
                    "sub/keep.log": b"sub\n",
                    "sub/other.log": b"other\n",
                },
                git=True,
            ),
        )

        keep = await async_client.get(
            _search_url(session_id), params={"q": "keep"}, headers=headers
        )
        assert _paths(keep.json()) == ["sub/keep.log"]

        other = await async_client.get(
            _search_url(session_id), params={"q": "other"}, headers=headers
        )
        assert other.json()["matches"] == []

    async def test_gitignore_has_no_effect_outside_a_git_repository(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\nignored/\n",
                    ".ignore": b"secret.txt\n",
                    "app.log": b"a\n",
                    "ignored/inside.txt": b"i\n",
                    "secret.txt": b"s\n",
                    "notes.txt": b"n\n",
                },
            ),
        )

        logs = await async_client.get(
            _search_url(session_id), params={"q": "log"}, headers=headers
        )
        assert _paths(logs.json()) == ["app.log"]

        inside = await async_client.get(
            _search_url(session_id), params={"q": "inside"}, headers=headers
        )
        assert _paths(inside.json()) == ["ignored/inside.txt"]

        # .ignore does apply outside a git repository.
        secret = await async_client.get(
            _search_url(session_id), params={"q": "secret"}, headers=headers
        )
        assert secret.json()["matches"] == []

    async def test_respect_gitignore_false_disables_every_ignore_file(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\n",
                    ".ignore": b"secret.txt\n",
                    "app.log": b"a\n",
                    "secret.txt": b"s\n",
                    "notes.txt": b"n\n",
                },
                git=True,
            ),
        )

        logs = await async_client.get(
            _search_url(session_id),
            params={"q": "log", "respect_gitignore": "false"},
            headers=headers,
        )
        assert logs.status_code == 200, logs.text
        assert _paths(logs.json()) == ["app.log"]

        secret = await async_client.get(
            _search_url(session_id),
            params={"q": "secret", "respect_gitignore": "false"},
            headers=headers,
        )
        assert _paths(secret.json()) == ["secret.txt"]

    async def test_global_git_excludes_from_home(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    "global.txt": b"g\n",
                    "configured.txt": b"c\n",
                    "local.txt": b"l\n",
                },
                git=True,
                links={".": HOME},
                extra_files={
                    f"{HOME}/.config/git/ignore": b"global.txt\n",
                    f"{HOME}/.gitconfig": b"[core]\n\texcludesFile = ~/.git-excludes\n",
                    f"{HOME}/.git-excludes": b"configured.txt\n",
                },
            ),
        )

        for query in ("global", "configured"):
            response = await async_client.get(
                _search_url(session_id),
                params={"q": query},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json()["matches"] == [], query

        local = await async_client.get(
            _search_url(session_id), params={"q": "local"}, headers=headers
        )
        assert _paths(local.json()) == ["local.txt"]

    async def test_repository_root_marker_and_ignore_files_above_the_session_root(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(
            async_client, headers, workspace_path="packages/app"
        )
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\n",
                    "packages/app/app.log": b"a\n",
                    "packages/app/keep.txt": b"k\n",
                },
                git=True,
            ),
        )

        logs = await async_client.get(
            _search_url(session_id), params={"q": "log"}, headers=headers
        )
        assert logs.status_code == 200, logs.text
        assert logs.json()["matches"] == []

        keep = await async_client.get(
            _search_url(session_id), params={"q": "keep"}, headers=headers
        )
        assert _paths(keep.json()) == ["keep.txt"]


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


class TestSearchExclusions:
    def _tree(self) -> _FakeSFTP:
        return _tree(
            {
                "node_modules/a.js": b"a\n",
                "src/node_modules/b.js": b"b\n",
                "src/app.py": b"app\n",
                "src/build/x.txt": b"x\n",
                "build/out.txt": b"out\n",
                "docs/guide.md": b"guide\n",
                "keep.txt": b"keep\n",
            }
        )

    async def test_exclusion_without_slash_matches_name_at_any_depth(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, self._tree())

        without = await async_client.get(
            _search_url(session_id), params={"q": "js"}, headers=headers
        )
        assert set(_paths(without.json())) == {
            "node_modules/a.js",
            "src/node_modules/b.js",
        }

        excluded = await async_client.get(
            _search_url(session_id),
            params={"q": "js", "exclude": "node_modules"},
            headers=headers,
        )
        assert excluded.status_code == 200, excluded.text
        assert excluded.json()["matches"] == []

        # The excluded directories are not themselves matches either.
        dirs = await async_client.get(
            _search_url(session_id),
            params={"q": "node_modules", "exclude": "node_modules"},
            headers=headers,
        )
        assert dirs.json()["matches"] == []

        # A sibling path is still searched.
        app = await async_client.get(
            _search_url(session_id),
            params={"q": "app", "exclude": "node_modules"},
            headers=headers,
        )
        assert _paths(app.json()) == ["src/app.py"]

    async def test_exclusion_with_slash_matches_only_that_path(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(monkeypatch, self._tree())

        excluded = await async_client.get(
            _search_url(session_id),
            params={"q": "txt", "exclude": "src/build"},
            headers=headers,
        )
        assert set(_paths(excluded.json())) == {"build/out.txt", "keep.txt"}

        # Leading/trailing slashes normalise to the same workspace path.
        normalised = await async_client.get(
            _search_url(session_id),
            params={"q": "txt", "exclude": "/src/build/"},
            headers=headers,
        )
        assert set(_paths(normalised.json())) == {
            "build/out.txt",
            "keep.txt",
        }

        # The excluded directory and its contents are gone.
        hidden = await async_client.get(
            _search_url(session_id),
            params={"q": "src/build", "exclude": "src/build"},
            headers=headers,
        )
        assert hidden.json()["matches"] == []

        # The same name elsewhere is not affected by a path rule.
        build = await async_client.get(
            _search_url(session_id),
            params={"q": "build", "exclude": "src/build"},
            headers=headers,
        )
        assert build.json()["matches"] == [
            {"path": "build", "type": "directory"}
        ]

    @pytest.mark.parametrize("rule", ["*.py", "node_?", "[abc]", "a{b}", "!keep"])
    async def test_glob_rule_is_refused(
        self, async_client, auth_headers, test_user, monkeypatch, rule
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(session_id),
            params={"q": "x", "exclude": rule},
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "invalid_exclude_rule"
        assert calls == []

    async def test_blank_rule_is_refused(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        for params in (
            {"q": "x", "exclude": ""},
            {"q": "x", "exclude": "   "},
        ):
            response = await async_client.get(
                _search_url(session_id), params=params, headers=headers
            )
            assert response.status_code == 400, response.text
            assert response.json()["code"] == "invalid_exclude_rule"
        assert calls == []


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


class TestSearchBounds:
    async def test_result_cap_sets_truncated(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        monkeypatch.setattr(settings, "WORKSPACE_FILES_SEARCH_MAX_RESULTS", 3)
        _patch_transport(
            monkeypatch,
            _tree({f"item{i}.txt": b"x\n" for i in range(1, 6)}),
        )

        response = await async_client.get(
            _search_url(session_id), params={"q": "item"}, headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["limit"] == 3
        assert len(body["matches"]) == 3
        assert body["truncated"] is True
        assert body["incomplete"] is False
        assert _paths(body) == ["item1.txt", "item2.txt", "item3.txt"]

    async def test_walk_entry_cap_sets_incomplete(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        monkeypatch.setattr(
            settings, "WORKSPACE_FILES_SEARCH_MAX_ENTRIES", 3
        )
        _patch_transport(
            monkeypatch,
            _tree({f"item{i}.txt": b"x\n" for i in range(1, 6)}),
        )

        response = await async_client.get(
            _search_url(session_id), params={"q": "item"}, headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["matches"]) == 3
        assert body["truncated"] is False
        assert body["incomplete"] is True

    async def test_unreadable_directory_sets_incomplete_and_keeps_matches(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    "visible.txt": b"v\n",
                    "secret/a.txt": b"a\n",
                },
                denied={f"{ROOT}/secret"},
            ),
        )

        response = await async_client.get(
            _search_url(session_id), params={"q": "txt"}, headers=headers
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert _paths(body) == ["visible.txt"]
        assert body["incomplete"] is True
        assert body["truncated"] is False

    async def test_root_read_failure_is_the_named_error(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree({"item.txt": b"x\n"}, denied={ROOT}),
        )

        response = await async_client.get(
            _search_url(session_id),
            params={"q": "item", "respect_gitignore": "false"},
            headers=headers,
        )
        assert response.status_code == 403, response.text
        assert response.json()["code"] == "permission_denied"

    async def test_time_budget_sets_incomplete_without_a_500(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        monkeypatch.setattr(
            settings, "WORKSPACE_FILES_SEARCH_TIMEOUT_SECONDS", 1
        )

        class _SlowSFTP(_FakeSFTP):
            async def readdir(self, path: str):
                await asyncio.sleep(1.2)
                return await super().readdir(path)

        base = _tree({"item.txt": b"x\n"})
        _patch_transport(
            monkeypatch,
            _SlowSFTP(
                base._attrs, base._files, base._links, base._listings
            ),
        )

        response = await async_client.get(
            _search_url(session_id),
            params={"q": "item", "respect_gitignore": "false"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["matches"] == []
        assert body["incomplete"] is True


# ---------------------------------------------------------------------------
# Confinement, invalid query and session states
# ---------------------------------------------------------------------------


class TestSearchConfinementAndErrors:
    async def test_dotdot_in_query_is_ordinary_text_not_a_traversal(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        sftp = _tree(
            {"README.md": b"# readme\n", "sub/file.txt": b"x\n"},
            extra_files={
                f"{ROOT}/../other/secret.txt": b"secret\n",
                "/etc/passwd": b"root\n",
            },
            symlinks={"escape": "/etc"},
        )
        _patch_transport(monkeypatch, sftp)

        for query in ("../../", "../other/secret", "../../README", "passwd", "secret"):
            response = await async_client.get(
                _search_url(session_id), params={"q": query}, headers=headers
            )
            assert response.status_code == 200, (query, response.text)
            assert response.json()["matches"] == [], query
        # A plain name query still finds only inside the workspace.
        readme = await async_client.get(
            _search_url(session_id), params={"q": "readme"}, headers=headers
        )
        assert _paths(readme.json()) == ["README.md"]
        # Symlinks are never followed and never returned as matches.
        escape = await async_client.get(
            _search_url(session_id), params={"q": "escape"}, headers=headers
        )
        assert escape.json()["matches"] == []
        # No path outside the root was ever listed or resolved for traversal.
        assert all(call.startswith(ROOT) for call in sftp.readdir_calls)
        assert all(".." not in call for call in sftp.realpath_calls)

    @pytest.mark.parametrize("query", ["", "   "])
    async def test_blank_query_is_invalid_query(
        self, async_client, auth_headers, test_user, monkeypatch, query
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(session_id), params={"q": query}, headers=headers
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "invalid_query"
        assert calls == []

    async def test_omitted_query_is_invalid_query(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(session_id), headers=headers
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "invalid_query"
        assert calls == []

    async def test_foreign_session_is_a_404(
        self, async_client, auth_headers, test_user, second_user, monkeypatch
    ):
        owner = auth_headers(test_user)
        session_id = await _bound_session(async_client, owner)
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(session_id),
            params={"q": "x"},
            headers=auth_headers(second_user),
        )
        assert response.status_code == 404, response.text
        assert calls == []

    async def test_session_without_a_workspace_is_no_workspace(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        created = await async_client.post(
            "/api/chat/session",
            json={"title": "No workspace"},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(created.json()["id"]),
            params={"q": "x"},
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "no_workspace"
        assert calls == []

    async def test_disabled_connection_is_a_named_error(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        connection = (
            await async_client.get(
                "/api/workspace/connections", headers=headers
            )
        ).json()["items"][0]
        disabled = await async_client.post(
            f"/api/workspace/connections/{connection['id']}/disable",
            headers=headers,
        )
        assert disabled.status_code == 200, disabled.text
        calls = _forbid_connect(monkeypatch)

        response = await async_client.get(
            _search_url(session_id), params={"q": "x"}, headers=headers
        )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "connection_disabled"
        assert calls == []

    async def test_search_does_not_return_ignore_file_contents_or_leak_in_logs(
        self, async_client, auth_headers, test_user, monkeypatch, caplog
    ):
        headers = auth_headers(test_user)
        session_id = await _bound_session(async_client, headers)
        _patch_transport(
            monkeypatch,
            _tree(
                {
                    ".gitignore": b"*.log\n",
                    ".ignore": b"secret-token-value\n",
                    "secret-token-value.txt": b"x\n",
                    "notes.txt": b"n\n",
                },
                git=True,
            ),
        )

        with caplog.at_level("DEBUG"):
            response = await async_client.get(
                _search_url(session_id), params={"q": "notes"}, headers=headers
            )
        assert response.status_code == 200, response.text
        assert _paths(response.json()) == ["notes.txt"]
        assert "secret-token-value" not in response.text
        assert "secret-token-value" not in caplog.text
