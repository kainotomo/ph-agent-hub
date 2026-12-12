# =============================================================================
# PH Agent Hub — Remote Workspace Helper Install/Update Tests (Issue #697)
# =============================================================================
# Unit tests only: no SSH server, no database, no network.  The fake remote
# models the four commands the installer runs (platform detect, version probe,
# mktemp/install, cleanup) plus the SFTP put and the install receipt.
# =============================================================================

import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncssh
import pytest

from src.core.config import settings
from src.services import workspace_helper as wh
from src.services import workspace_ssh as ssh

pytestmark = [pytest.mark.unit]

VERSION = "phub-remote 9.9.9"
PROTOCOL = "phub-remote/3"
LOCAL_BYTES = b"fake-helper-binary"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeProcess:
    def __init__(self, exit_status: int = 0, stdout: str = "", stderr: str = ""):
        self.exit_status = exit_status
        self.stdout = stdout
        self.stderr = stderr


class _FakeFile:
    def __init__(self, payload: bytes):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def read(self):
        return self._payload


class _FakeSftp:
    def __init__(self, remote: "_FakeRemote"):
        self._remote = remote

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def put(self, local: str, remote_path: str):
        self._remote.puts.append((local, remote_path))
        return None

    async def chmod(self, path: str, mode: int):
        self._remote.chmods.append((path, mode))
        return None

    def open(self, path: str, mode: str = "r"):
        if self._remote.receipt is None:
            raise asyncssh.SFTPNoSuchFile("missing receipt")
        return _FakeFile(json.dumps(self._remote.receipt).encode())


class _FakeRemote:
    """Models the remote side of one ensure call."""

    def __init__(
        self,
        *,
        home: str = "/home/dev",
        os_name: str = "Linux",
        machine: str = "x86_64",
        probes: list[tuple[int, str]] | None = None,
        install_exit: int = 0,
        receipt: dict | None = None,
        receipt_after: dict | None = None,
        detect_exit: int = 0,
        mktemp_out: str = "/tmp/phub-tmp-1\n",
    ):
        self.home = home
        self.os_name = os_name
        self.machine = machine
        self.probes = list(probes or [(0, f"{VERSION}\nprotocol {PROTOCOL}\n")])
        self.install_exit = install_exit
        self.receipt = receipt
        self.receipt_after = receipt_after
        self.detect_exit = detect_exit
        self.mktemp_out = mktemp_out
        self.commands: list[str] = []
        self.puts: list[tuple[str, str]] = []
        self.chmods: list[tuple[str, int]] = []
        self.closed = False

    def start_sftp_client(self):
        return _FakeSftp(self)

    def _probe(self):
        if len(self.probes) > 1:
            return self.probes.pop(0)
        return self.probes[0]

    async def run(self, command: str, check: bool = False):
        self.commands.append(command)
        if "uname -s" in command:
            out = f"{self.home}\n{self.os_name}\n{self.machine}\n"
            return _FakeProcess(self.detect_exit, out)
        if "--version" in command:
            exit_status, stdout = self._probe()
            return _FakeProcess(exit_status, stdout)
        if "mktemp -d" in command:
            return _FakeProcess(0, self.mktemp_out)
        if " install --prefix " in command:
            if self.install_exit == 0 and self.receipt_after is not None:
                self.receipt = self.receipt_after
            return _FakeProcess(self.install_exit, "", "boom" if self.install_exit else "")
        if "rm -rf " in command:
            return _FakeProcess(0, "")
        return _FakeProcess(0, "")

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class _FakeKey:
    def __init__(self, fingerprint: str = "SHA256:abc123"):
        self._fingerprint = fingerprint

    def get_fingerprint(self, algorithm: str = "sha256"):
        return self._fingerprint

    def get_algorithm(self):
        return "ssh-ed25519"

    def export_public_key(self, format: str = "openssh"):
        return b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKETESTKEY"


def _connection():
    return SimpleNamespace(
        id="conn-1",
        host="example.com",
        port=22,
        ssh_user="dev",
        host_key_fingerprint="SHA256:abc123",
        tenant_id="tenant-1",
    )


def _credential():
    return SimpleNamespace(
        private_key="-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n",
        passphrase=None,
    )


@pytest.fixture
def artifact_dir(tmp_path, monkeypatch):
    """Write a valid amd64 artifact and point settings at it."""

    payload = LOCAL_BYTES
    digest = hashlib.sha256(payload).hexdigest()
    name = "phub-remote-linux-amd64"
    (tmp_path / name).write_bytes(payload)
    (tmp_path / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  {name}\n", encoding="utf-8")
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", True)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS", 3600)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_RETRY_SECONDS", 300)
    monkeypatch.setattr(settings, "WORKSPACE_HELPER_PROTOCOL", PROTOCOL)
    wh.clear_helper_cache()
    yield tmp_path, digest
    wh.clear_helper_cache()


@pytest.fixture
def persist_recorder(monkeypatch):
    calls: list[wh.HelperEnsureResult] = []

    async def _persist(connection_id, user_id, result):
        calls.append(result)

    monkeypatch.setattr(wh, "_persist", _persist)
    return calls


def _patch_connect(monkeypatch, remote: _FakeRemote, *, calls: list | None = None):
    async def _connect(**kwargs):
        if calls is not None:
            calls.append(kwargs)
        return remote, "SHA256:abc123"

    monkeypatch.setattr(wh.workspace_ssh, "connect_for_helper", _connect)


# ---------------------------------------------------------------------------
# Artifact loading
# ---------------------------------------------------------------------------


class TestLoadArtifact:
    def test_reads_version_and_verifies_checksum(self, artifact_dir):
        directory, digest = artifact_dir

        artifact = wh.load_artifact()

        assert artifact.version == "9.9.9"
        assert artifact.sha256["amd64"] == digest
        assert artifact.paths["amd64"].endswith("phub-remote-linux-amd64")
        assert "arm64" not in artifact.paths
        assert artifact.identity

    def test_missing_directory(self, tmp_path, monkeypatch):
        wh.clear_helper_cache()
        monkeypatch.setattr(
            settings, "WORKSPACE_HELPER_ARTIFACT_DIR", str(tmp_path / "nope")
        )

        with pytest.raises(wh.HelperInstallError) as exc:
            wh.load_artifact()

        assert exc.value.code == "helper_artifact_missing"

    def test_empty_setting(self, monkeypatch):
        wh.clear_helper_cache()
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_ARTIFACT_DIR", "  ")

        with pytest.raises(wh.HelperInstallError) as exc:
            wh.load_artifact()

        assert exc.value.code == "helper_artifact_missing"

    def test_checksum_mismatch(self, artifact_dir):
        directory, _digest = artifact_dir
        (directory / "SHA256SUMS").write_text(
            f"{'0' * 64}  phub-remote-linux-amd64\n", encoding="utf-8"
        )

        with pytest.raises(wh.HelperInstallError) as exc:
            wh.load_artifact()

        assert exc.value.code == "helper_artifact_invalid"

    def test_missing_version_file(self, artifact_dir):
        directory, _digest = artifact_dir
        (directory / "VERSION").unlink()

        with pytest.raises(wh.HelperInstallError) as exc:
            wh.load_artifact()

        assert exc.value.code == "helper_artifact_missing"

    def test_no_supported_artifact(self, tmp_path, monkeypatch):
        wh.clear_helper_cache()
        (tmp_path / "VERSION").write_text("9.9.9\n", encoding="utf-8")
        (tmp_path / "SHA256SUMS").write_text("", encoding="utf-8")
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_ARTIFACT_DIR", str(tmp_path))

        with pytest.raises(wh.HelperInstallError) as exc:
            wh.load_artifact()

        assert exc.value.code == "helper_artifact_missing"

    def test_for_arch_rejects_unshipped_arch(self, artifact_dir):
        artifact = wh.load_artifact()

        with pytest.raises(wh.HelperInstallError) as exc:
            artifact.for_arch("arm64")

        assert exc.value.code == "helper_artifact_missing"


class TestParsers:
    def test_parse_sums_skips_malformed_lines(self):
        digest = "a" * 64
        sums = wh._parse_sums(
            f"{digest}  one\n\nnot-a-sum  two\nff  three\n"
        )

        assert sums == {"one": digest}

    def test_parse_target_ok(self):
        assert wh._parse_target("/home/dev\nLinux\nx86_64\n") == (
            "/home/dev",
            "Linux",
            "x86_64",
        )

    def test_parse_target_too_short(self):
        with pytest.raises(wh.HelperInstallError):
            wh._parse_target("/home/dev\nLinux\n")

    def test_parse_target_relative_home(self):
        with pytest.raises(wh.HelperInstallError):
            wh._parse_target("home/dev\nLinux\nx86_64\n")

    def test_parse_target_none(self):
        with pytest.raises(wh.HelperInstallError):
            wh._parse_target(None)


class TestCache:
    def test_success_uses_check_interval(self, artifact_dir, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS", 60)
        monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
        artifact = wh.load_artifact()
        key = wh._cache_key("c1", artifact)
        result = wh.HelperEnsureResult(action=wh.ACTION_UNCHANGED, version="v")

        wh._cache_put(key, result)

        assert wh._cache_get(key) is result
        monkeypatch.setattr(time, "monotonic", lambda: 1061.0)
        assert wh._cache_get(key) is None

    def test_failure_uses_retry_interval(self, artifact_dir, monkeypatch):
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_RETRY_SECONDS", 5)
        monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
        artifact = wh.load_artifact()
        key = wh._cache_key("c1", artifact)

        wh._cache_put(key, wh.HelperEnsureResult(action=wh.ACTION_FAILED, code="x"))

        monkeypatch.setattr(time, "monotonic", lambda: 1006.0)
        assert wh._cache_get(key) is None

    def test_identity_changes_with_artifact(self, artifact_dir):
        artifact = wh.load_artifact()
        key = wh._cache_key("c1", artifact)

        assert key[0] == "c1"
        assert key[1] == artifact.identity


# ---------------------------------------------------------------------------
# Decision matrix
# ---------------------------------------------------------------------------


class TestEnsure:
    async def test_unchanged_skips_every_write(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        _directory, digest = artifact_dir
        remote = _FakeRemote(receipt={"sha256": digest})
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_UNCHANGED
        assert result.version == VERSION
        assert remote.puts == []
        assert not any("mktemp" in c for c in remote.commands)
        assert persist_recorder[-1].action == wh.ACTION_UNCHANGED

    async def test_same_version_but_rebuilt_binary_is_replaced(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        """A rebuild keeps the version; the receipt pins the exact bytes."""

        _directory, digest = artifact_dir
        probes = [
            (0, f"{VERSION}\nprotocol {PROTOCOL}\n"),
            (0, f"{VERSION}\nprotocol {PROTOCOL}\n"),
        ]
        remote = _FakeRemote(
            probes=probes,
            receipt={"sha256": "b" * 64},
            receipt_after={"sha256": digest},
        )
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_UPDATED
        assert result.sha256 == digest
        assert len(remote.puts) == 1

    async def test_installs_when_helper_missing(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        _directory, digest = artifact_dir
        probes = [
            (127, ""),
            (0, f"{VERSION}\nprotocol {PROTOCOL}\n"),
        ]
        remote = _FakeRemote(probes=probes, receipt={"sha256": digest.upper()})
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_INSTALLED
        assert result.version == VERSION
        assert result.from_version is None
        assert len(remote.puts) == 1
        assert remote.puts[0][1] == "/tmp/phub-tmp-1/phub-remote"
        assert remote.chmods == [("/tmp/phub-tmp-1/phub-remote", 0o700)]
        assert any(" install --prefix " in c for c in remote.commands)
        assert any("rm -rf /tmp/phub-tmp-1" in c for c in remote.commands)
        assert remote.closed is True
        assert persist_recorder[-1].action == wh.ACTION_INSTALLED

    async def test_updates_when_version_differs(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        _directory, digest = artifact_dir
        probes = [
            (0, "phub-remote 1.0.0\nprotocol phub-remote/1\n"),
            (0, f"{VERSION}\nprotocol {PROTOCOL}\n"),
        ]
        remote = _FakeRemote(probes=probes, receipt={"sha256": digest})
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_UPDATED
        assert result.from_version == "phub-remote 1.0.0"

    async def test_protocol_only_mismatch_triggers_update(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        _directory, digest = artifact_dir
        probes = [
            (0, f"{VERSION}\nprotocol phub-remote/1\n"),
            (0, f"{VERSION}\nprotocol {PROTOCOL}\n"),
        ]
        remote = _FakeRemote(probes=probes, receipt={"sha256": digest})
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_UPDATED

    async def test_install_failure_is_named(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        remote = _FakeRemote(probes=[(127, "")], install_exit=1)
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_FAILED
        assert result.code == "helper_install_denied"
        assert any("rm -rf /tmp/phub-tmp-1" in c for c in remote.commands)
        assert persist_recorder[-1].code == "helper_install_denied"

    async def test_receipt_mismatch_fails(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        remote = _FakeRemote(probes=[(127, "")], receipt={"sha256": "0" * 64})
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_FAILED
        assert result.code == "helper_install_verify_failed"

    async def test_verify_probe_mismatch_fails(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        probes = [
            (127, ""),
            (0, "phub-remote 0.0.1\nprotocol phub-remote/3\n"),
        ]
        remote = _FakeRemote(probes=probes, receipt=None)
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_FAILED
        assert result.code == "helper_install_verify_failed"

    async def test_non_linux_is_unsupported(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        remote = _FakeRemote(os_name="Darwin", machine="arm64")
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_FAILED
        assert result.code == "helper_platform_unsupported"
        assert remote.puts == []

    async def test_unknown_arch_is_unsupported(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        remote = _FakeRemote(machine="riscv64")
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.code == "helper_platform_unsupported"
        assert remote.puts == []

    async def test_detect_failure_is_unsupported(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        remote = _FakeRemote(detect_exit=1)
        _patch_connect(monkeypatch, remote)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.code == "helper_platform_unsupported"

    async def test_connect_failure_is_named(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        async def _fail(**kwargs):
            raise ssh.WorkspaceProbeError("auth_failed", "Authentication failed.")

        monkeypatch.setattr(wh.workspace_ssh, "connect_for_helper", _fail)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_FAILED
        assert result.code == "auth_failed"

    async def test_disabled_setting_skips(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", False)
        connects: list = []
        _patch_connect(monkeypatch, _FakeRemote(), calls=connects)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.action == wh.ACTION_SKIPPED
        assert connects == []

    async def test_missing_artifact_fails_without_ssh(
        self, tmp_path, persist_recorder, monkeypatch
    ):
        wh.clear_helper_cache()
        monkeypatch.setattr(
            settings, "WORKSPACE_HELPER_ARTIFACT_DIR", str(tmp_path / "nope")
        )
        monkeypatch.setattr(settings, "WORKSPACE_HELPER_AUTO_INSTALL", True)
        connects: list = []
        _patch_connect(monkeypatch, _FakeRemote(), calls=connects)

        result = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )
        again = await wh.ensure_remote_helper(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        assert result.code == "helper_artifact_missing"
        assert again.code == "helper_artifact_missing"
        assert connects == []
        # The failure is remembered for the retry interval: one persist, not two.
        assert len(persist_recorder) == 1

    async def test_second_call_uses_cache(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        connects: list = []
        _patch_connect(monkeypatch, _FakeRemote(), calls=connects)
        kwargs = dict(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        first = await wh.ensure_remote_helper(**kwargs)
        second = await wh.ensure_remote_helper(**kwargs)

        assert first.action == wh.ACTION_UNCHANGED
        assert second.action == wh.ACTION_UNCHANGED
        assert len(connects) == 1


    async def test_force_bypasses_the_cached_verdict(
        self, artifact_dir, persist_recorder, monkeypatch
    ):
        connects: list = []
        _patch_connect(monkeypatch, _FakeRemote(), calls=connects)
        kwargs = dict(
            connection=_connection(),
            credential=_credential(),
            host_key=_FakeKey(),
            user_id="user-1",
        )

        await wh.ensure_remote_helper(**kwargs)
        await wh.ensure_remote_helper(**kwargs, force=True)

        assert len(connects) == 2


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, row):
        self.row = row
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, model, key):
        return self.row

    async def commit(self):
        self.commits += 1


def _fake_row():
    return SimpleNamespace(
        id="conn-1",
        tenant_id="tenant-1",
        helper_version=None,
        helper_protocol=None,
        helper_sha256=None,
        helper_installed_at=None,
        helper_checked_at=None,
        last_error=None,
    )


class TestPersist:
    async def test_success_records_artifact_identity(self, monkeypatch):
        row = _fake_row()
        session = _FakeSession(row)
        monkeypatch.setattr(wh, "AsyncSessionLocal", lambda: session)
        write = AsyncMock()
        monkeypatch.setattr(
            wh.audit_service, "resolve_audit_actor", AsyncMock(return_value=object())
        )
        monkeypatch.setattr(wh.audit_service, "write_audit_log", write)
        result = wh.HelperEnsureResult(
            action=wh.ACTION_INSTALLED,
            version="phub-remote 9.9.9",
            sha256="a" * 64,
        )

        await wh._persist("conn-1", "user-1", result)

        assert session.commits == 1
        assert row.helper_version == "phub-remote 9.9.9"
        assert row.helper_sha256 == "a" * 64
        assert row.helper_installed_at is not None
        assert row.helper_checked_at is not None
        assert row.last_error is None
        assert write.call_args.kwargs["action"] == wh.AUDIT_INSTALLED

    async def test_failure_records_error_and_audits(self, monkeypatch):
        row = _fake_row()
        session = _FakeSession(row)
        monkeypatch.setattr(wh, "AsyncSessionLocal", lambda: session)
        write = AsyncMock()
        monkeypatch.setattr(
            wh.audit_service, "resolve_audit_actor", AsyncMock(return_value=object())
        )
        monkeypatch.setattr(wh.audit_service, "write_audit_log", write)

        await wh._persist(
            "conn-1",
            "user-1",
            wh.HelperEnsureResult(action=wh.ACTION_FAILED, code="helper_install_denied"),
        )

        assert row.last_error.startswith("helper_install_denied:")
        assert write.call_args.kwargs["action"] == wh.AUDIT_FAILED

    async def test_unchanged_is_not_audited(self, monkeypatch):
        row = _fake_row()
        session = _FakeSession(row)
        monkeypatch.setattr(wh, "AsyncSessionLocal", lambda: session)
        write = AsyncMock()
        monkeypatch.setattr(wh.audit_service, "write_audit_log", write)

        await wh._persist(
            "conn-1",
            "user-1",
            wh.HelperEnsureResult(action=wh.ACTION_UNCHANGED, version="v"),
        )

        assert session.commits == 1
        write.assert_not_called()

    async def test_missing_row_is_ignored(self, monkeypatch):
        session = _FakeSession(None)
        monkeypatch.setattr(wh, "AsyncSessionLocal", lambda: session)

        await wh._persist(
            "conn-1",
            "user-1",
            wh.HelperEnsureResult(action=wh.ACTION_UNCHANGED),
        )

        assert session.commits == 0


# ---------------------------------------------------------------------------
# connect_for_helper (SSH primitive)
# ---------------------------------------------------------------------------


class TestConnectForHelper:
    async def test_requires_pinned_fingerprint(self):
        with pytest.raises(ssh.WorkspaceProbeError) as exc:
            await ssh.connect_for_helper(
                host="example.com",
                port=22,
                ssh_user="dev",
                private_key="key",
                passphrase=None,
                pinned_fingerprint=None,
            )

        assert exc.value.code == "host_key_unpinned"

    async def test_rejects_mismatched_fingerprint(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:other")),
        )

        with pytest.raises(ssh.WorkspaceProbeError) as exc:
            await ssh.connect_for_helper(
                host="example.com",
                port=22,
                ssh_user="dev",
                private_key="key",
                passphrase=None,
                pinned_fingerprint="SHA256:abc123",
                connect_timeout=1,
            )

        assert exc.value.code == "host_key_mismatch"

    async def test_reuses_verified_host_key(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh, "import_private_key", lambda data, passphrase=None: object()
        )
        monkeypatch.setattr(
            ssh.asyncssh, "import_known_hosts", lambda data: object()
        )
        monkeypatch.setattr(ssh.asyncssh, "connect", _async_return(object()))

        def _explode(*args, **kwargs):  # pragma: no cover - must not run
            raise AssertionError("host key must not be re-fetched")

        monkeypatch.setattr(ssh.asyncssh, "get_server_host_key", _explode)

        connection, observed = await ssh.connect_for_helper(
            host="example.com",
            port=22,
            ssh_user="dev",
            private_key="key",
            passphrase=None,
            pinned_fingerprint="SHA256:abc123",
            host_key=_FakeKey("SHA256:abc123"),
            connect_timeout=1,
        )

        assert connection is not None
        assert observed == "SHA256:abc123"


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner
