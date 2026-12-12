# =============================================================================
# PH Agent Hub — Remote Workspace SSH Probe Unit Tests (Issue #692)
# =============================================================================
# Pure helper tests plus probe branches with asyncssh monkeypatched.  No real
# SSH server, no database and no network access is required.
# =============================================================================

import asyncio
import socket

import asyncssh
import pytest

from src.services import workspace_ssh as ssh

pytestmark = [pytest.mark.unit]


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeKey:
    def __init__(self, fingerprint: str = "SHA256:abc123"):
        self._fingerprint = fingerprint

    def get_fingerprint(self, algorithm: str = "sha256") -> str:
        return self._fingerprint

    def get_algorithm(self) -> str:
        return "ssh-ed25519"

    def export_public_key(self, format: str = "openssh") -> bytes:
        return b"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKETESTKEY"


class _FakeAttrs:
    def __init__(
        self,
        file_type: int = asyncssh.FILEXFER_TYPE_DIRECTORY,
        permissions: int = 0o755,
    ):
        self.type = file_type
        self.permissions = permissions


class _FakeSFTP:
    def __init__(self, attrs=None, exc: Exception | None = None):
        self._attrs = attrs or _FakeAttrs()
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def stat(self, path: str):
        if self._exc is not None:
            raise self._exc
        return self._attrs


class _FakeProcess:
    def __init__(self, exit_status: int = 0, stdout: str = ""):
        self.exit_status = exit_status
        self.stdout = stdout


class _FakeConnection:
    def __init__(
        self,
        *,
        attrs: _FakeAttrs | None = None,
        stat_exc: Exception | None = None,
        helper_exit: int = 0,
        helper_stdout: str = "/usr/bin/phub-remote\n",
        version_stdout: str = "phub-remote 1.0.0\nprotocol phub-remote/3\n",
    ):
        self._attrs = attrs
        self._stat_exc = stat_exc
        self._helper_exit = helper_exit
        self._helper_stdout = helper_stdout
        self._version_stdout = version_stdout
        self.closed = False

    def start_sftp_client(self):
        return _FakeSFTP(self._attrs, self._stat_exc)

    async def run(self, command: str, check: bool = False):
        if "command -v " in command:
            return _FakeProcess(self._helper_exit, self._helper_stdout)
        return _FakeProcess(0, self._version_stdout)

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


def _patch_connect(monkeypatch, connection: _FakeConnection):
    monkeypatch.setattr(ssh.asyncssh, "connect", _async_return(connection))
    monkeypatch.setattr(
        ssh.asyncssh, "import_private_key", lambda data, passphrase=None: object()
    )
    monkeypatch.setattr(
        ssh.asyncssh, "import_known_hosts", lambda data: object()
    )


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class TestFingerprintHelpers:
    def test_normalize_strips_padding_and_whitespace(self):
        assert ssh.normalize_fingerprint("  SHA256:abc123=  ") == "SHA256:abc123"

    def test_normalize_none_or_empty(self):
        assert ssh.normalize_fingerprint(None) is None
        assert ssh.normalize_fingerprint("   ") is None

    def test_normalize_rejects_non_sha256(self):
        with pytest.raises(ValueError):
            ssh.normalize_fingerprint("MD5:aa:bb")

    def test_normalize_rejects_garbage(self):
        with pytest.raises(ValueError):
            ssh.normalize_fingerprint("SHA256:not a fingerprint!")

    def test_known_hosts_entry_default_port(self):
        line = ssh.known_hosts_entry("example.com", 22, "ssh-ed25519 AAAA")
        assert line == "example.com ssh-ed25519 AAAA\n"

    def test_known_hosts_entry_custom_port(self):
        line = ssh.known_hosts_entry("example.com", 2222, "ssh-ed25519 AAAA")
        assert line == "[example.com]:2222 ssh-ed25519 AAAA\n"

    def test_known_hosts_entry_ipv6(self):
        line = ssh.known_hosts_entry("::1", 22, "ssh-ed25519 AAAA")
        assert line.startswith("[::1]:22 ")

    def test_known_hosts_entry_rejects_empty(self):
        with pytest.raises(ValueError):
            ssh.known_hosts_entry("example.com", 22, "   ")


class TestHostKeyAlgorithms:
    def test_ed25519_is_shared_as_is(self):
        assert ssh.host_key_algorithms(_FakeKey()) == ("ssh-ed25519",)

    def test_rsa_expands_to_modern_signature_algorithms(self):
        class _RsaKey:
            def get_algorithm(self):
                return "ssh-rsa"

        assert ssh.host_key_algorithms(_RsaKey()) == (
            "rsa-sha2-512",
            "rsa-sha2-256",
            "ssh-rsa",
        )


class TestHelperVersion:
    def test_parses_first_line(self):
        assert ssh.parse_helper_version("phub-remote 1.2.3\nbuilt today\n") == (
            "phub-remote 1.2.3"
        )

    def test_parses_bytes(self):
        assert ssh.parse_helper_version(b"phub-remote 1.0.0\n") == "phub-remote 1.0.0"

    def test_empty_and_none(self):
        assert ssh.parse_helper_version(None) is None
        assert ssh.parse_helper_version("  \n\n") is None

    def test_caps_length(self):
        assert len(ssh.parse_helper_version("x" * 500)) == 120


class TestExceptionMapping:
    def test_key_passphrase_required(self):
        exc = asyncssh.KeyImportError(
            "Passphrase must be specified to import encrypted private keys"
        )
        assert ssh.map_ssh_exception(exc)[0] == "key_passphrase_required"

    def test_invalid_private_key(self):
        assert ssh.map_ssh_exception(asyncssh.KeyImportError("bad"))[0] == (
            "invalid_private_key"
        )

    def test_invalid_passphrase(self):
        assert ssh.map_ssh_exception(asyncssh.KeyEncryptionError("bad"))[0] == (
            "invalid_passphrase"
        )

    def test_auth_failed(self):
        assert ssh.map_ssh_exception(asyncssh.PermissionDenied("no"))[0] == "auth_failed"

    def test_host_key_mismatch(self):
        assert ssh.map_ssh_exception(asyncssh.HostKeyNotVerifiable("no"))[0] == (
            "host_key_mismatch"
        )

    def test_dns_failure(self):
        assert ssh.map_ssh_exception(socket.gaierror("nope"))[0] == "dns_lookup_failed"

    def test_connection_refused(self):
        assert ssh.map_ssh_exception(ConnectionRefusedError())[0] == (
            "connection_refused"
        )

    def test_timeout(self):
        assert ssh.map_ssh_exception(asyncio.TimeoutError())[0] == "timeout"

    def test_unknown_is_sanitized(self):
        code, message = ssh.map_ssh_exception(RuntimeError("secret detail"))
        assert code == "ssh_error"
        assert "secret detail" not in message


# ---------------------------------------------------------------------------
# Probe branches
# ---------------------------------------------------------------------------


def _probe_kwargs(**overrides):
    values = {
        "host": "example.com",
        "port": 22,
        "ssh_user": "dev",
        "root_path": "/srv/project",
        "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n",
        "passphrase": None,
        "pinned_fingerprint": None,
        "trust_new_host_key": False,
        "connect_timeout": 1,
        "probe_timeout": 1,
    }
    values.update(overrides)
    return values


class TestProbe:
    async def test_unpinned_host_key_returns_observed(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )

        result = await ssh.probe_connection(**_probe_kwargs())

        assert result.ok is False
        assert result.code == "host_key_unpinned"
        assert result.observed_fingerprint == "SHA256:observed"
        assert result.checks["handshake"] is True
        assert result.checks["host_key"] is False

    async def test_pinned_mismatch_is_rejected(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:other")
        )

        assert result.ok is False
        assert result.code == "host_key_mismatch"
        assert result.observed_fingerprint == "SHA256:observed"
        assert result.pinned_fingerprint == "SHA256:other"

    async def test_missing_host_key(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh, "get_server_host_key", _async_return(None)
        )

        result = await ssh.probe_connection(**_probe_kwargs())

        assert result.ok is False
        assert result.code == "handshake_failed"

    async def test_invalid_private_key(self, monkeypatch):
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )

        def _bad_key(data, passphrase=None):
            raise asyncssh.KeyImportError("bad key")

        monkeypatch.setattr(ssh.asyncssh, "import_private_key", _bad_key)

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:observed")
        )

        assert result.ok is False
        assert result.code == "invalid_private_key"
        assert result.checks["host_key"] is True

    async def test_success_reports_root_and_helper(self, monkeypatch):
        connection = _FakeConnection()
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )
        _patch_connect(monkeypatch, connection)

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:observed")
        )

        assert result.ok is True
        assert result.code is None
        assert result.checks == {
            "handshake": True,
            "host_key": True,
            "auth": True,
            "root": True,
            "helper": True,
        }
        assert result.helper_present is True
        assert result.helper_version == "phub-remote 1.0.0"
        assert result.warnings == []
        assert connection.closed is True

    async def test_success_without_helper_is_warning(self, monkeypatch):
        connection = _FakeConnection(helper_exit=127, helper_stdout="")
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )
        _patch_connect(monkeypatch, connection)

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:observed")
        )

        assert result.ok is True
        assert result.checks["root"] is True
        assert result.checks["helper"] is False
        assert result.warnings == ["helper_missing"]

    async def test_root_missing(self, monkeypatch):
        connection = _FakeConnection(stat_exc=asyncssh.SFTPNoSuchFile("missing"))
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )
        _patch_connect(monkeypatch, connection)

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:observed")
        )

        assert result.ok is False
        assert result.code == "root_not_found"
        assert result.checks["auth"] is True

    async def test_root_not_a_directory(self, monkeypatch):
        connection = _FakeConnection(
            attrs=_FakeAttrs(
                file_type=asyncssh.FILEXFER_TYPE_REGULAR, permissions=0o644
            )
        )
        monkeypatch.setattr(
            ssh.asyncssh,
            "get_server_host_key",
            _async_return(_FakeKey("SHA256:observed")),
        )
        _patch_connect(monkeypatch, connection)

        result = await ssh.probe_connection(
            **_probe_kwargs(pinned_fingerprint="SHA256:observed")
        )

        assert result.ok is False
        assert result.code == "root_not_directory"
