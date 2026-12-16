# =============================================================================
# PH Agent Hub — Workspace Terminal Transport Tests (Issue #737)
# =============================================================================
# The WebSocket endpoint is exercised through the real FastAPI app and its
# ASGI websocket protocol with a small in-process client, so auth, DB session
# resolution, queueing, replay and error frames all run for real.  The SSH
# transport is faked at ``workspace_ssh.connect_for_helper`` (the same seam
# the file/folder tests use); the fake PTY proves the command, PTY request,
# input forwarding, resize, exit and teardown contract without a network.
#
# The opt-in e2e test at the bottom uses the real infrastructure/ssh-test
# target and is skipped unless PHUB_E2E_WORKSPACE_HOST /
# PHUB_E2E_PRIVATE_KEY_FILE are set.
# =============================================================================

import asyncio
import base64
import json
import shlex
import time
import uuid
from contextlib import suppress
from urllib.parse import urlencode

import asyncssh
import pytest
import pytest_asyncio

from src.core.config import settings
from src.core.dependencies import get_db
from src.core.jwt import create_access_token, create_demo_token
from src.db.orm.users import User
from src.main import app
from src.services import (
    workspace_audit,
    workspace_ssh,
    workspace_terminals,
)

pytestmark = [pytest.mark.integration]

ROOT = "/srv/app"
FINGERPRINT = "SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
KEY_TEXT = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
MANAGER = workspace_terminals.terminal_manager


# ---------------------------------------------------------------------------
# Fake SSH / PTY
# ---------------------------------------------------------------------------


class FakeProcess:
    """Minimal asyncssh.SSHClientProcess stand-in used by the manager."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdin = FakeStdin(self)
        self.exit_status = None
        self.returncode = None
        self.sizes = []
        self.terminate_calls = 0
        self.kill_calls = 0
        self.close_calls = 0
        self.on_input = None

    async def wait(self, *args, **kwargs):
        return None

    async def wait_closed(self):
        return None

    def change_terminal_size(self, cols, rows):
        self.sizes.append((cols, rows))

    def terminate(self):
        self.terminate_calls += 1
        self.exit_status = -15
        self.returncode = -15

    def kill(self):
        self.kill_calls += 1

    def close(self):
        self.close_calls += 1

    def feed(self, data: bytes) -> None:
        self.stdout.feed_data(data)

    def finish(self, code: int = 0) -> None:
        self.exit_status = code
        self.returncode = code
        self.stdout.feed_eof()


class FakeStdin:
    def __init__(self, process: FakeProcess):
        self.process = process
        self.buffer = bytearray()
        self.drain_calls = 0

    def write(self, data):
        if isinstance(data, str):
            data = data.encode()
        self.buffer.extend(data)
        if self.process.on_input is not None:
            self.process.on_input(bytes(data))

    async def drain(self):
        self.drain_calls += 1


class FakeSSH:
    def __init__(self, process: FakeProcess, create_error: Exception | None = None):
        self.process = process
        self.create_error = create_error
        self.closed = False
        self.create_calls = []

    async def create_process(self, command, **kwargs):
        self.create_calls.append((command, kwargs))
        if self.create_error is not None:
            raise self.create_error
        return self.process

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class FakeTransport:
    """Fake ``connect_for_helper`` that records calls and returns fake PTYs."""

    def __init__(self, *, fail: str | None = None, create_error=None):
        self.fail = fail
        self.create_error = create_error
        self.connect_calls: list[dict] = []
        self.sshes: list[FakeSSH] = []
        self.processes: list[FakeProcess] = []

    async def connect(self, **kwargs):
        self.connect_calls.append(kwargs)
        if self.fail is not None:
            message = {
                "host_key_mismatch": "The host key does not match the pinned fingerprint.",
                "auth_failed": "SSH authentication failed.",
                "connection_refused": "The SSH port refused the connection.",
            }.get(self.fail, "forced failure")
            raise workspace_ssh.WorkspaceProbeError(self.fail, message)
        process = FakeProcess()
        ssh = FakeSSH(process, create_error=self.create_error)
        self.sshes.append(ssh)
        self.processes.append(process)
        return ssh, "SHA256:observed"


def _patch_connect(monkeypatch, *, fail: str | None = None, create_error=None):
    transport = FakeTransport(fail=fail, create_error=create_error)

    async def _connect(**kwargs):
        return await transport.connect(**kwargs)

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return transport


def _forbid_connect(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    async def _connect(**kwargs):  # pragma: no cover - must not run
        calls.append(kwargs)
        raise AssertionError("connect_for_helper must not be called")

    monkeypatch.setattr(workspace_ssh, "connect_for_helper", _connect)
    return calls


# ---------------------------------------------------------------------------
# In-process ASGI WebSocket client
# ---------------------------------------------------------------------------


class WSClient:
    """Drive the real FastAPI app over an ASGI websocket scope.

    This mirrors what uvicorn does for a browser WebSocket: an initial
    ``websocket.connect``, client messages from a queue, and a
    ``websocket.disconnect`` after the app sends ``websocket.close``.
    """

    def __init__(
        self,
        session_id: str,
        token: str,
        *,
        terminal_id: str | None = None,
        create: bool = False,
        cols: int | None = None,
        rows: int | None = None,
        header_token: str | None = None,
        block_binary: asyncio.Event | None = None,
        binary_blocked: asyncio.Event | None = None,
    ):
        params = {"token": token} if token is not None else {}
        if terminal_id is not None:
            params["terminal_id"] = terminal_id
        if create:
            params["create"] = "true"
        if cols is not None:
            params["cols"] = str(cols)
        if rows is not None:
            params["rows"] = str(rows)
        path = f"/api/workspace/sessions/{session_id}/terminal"
        headers = [(b"host", b"testserver")]
        if header_token is not None:
            headers.append((b"authorization", f"Bearer {header_token}".encode()))
        self.scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": urlencode(params).encode(),
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 54321),
            "server": ("testserver", 80),
            "subprotocols": [],
            "state": {},
        }
        self._connect_pending = True
        self._client_queue: asyncio.Queue = asyncio.Queue()
        self._server_queue: asyncio.Queue = asyncio.Queue()
        self.accepted = False
        self.closed_code = None
        self._app_closed = False
        self.block_binary = block_binary
        self.binary_blocked = binary_blocked
        self.task = asyncio.create_task(
            app(self.scope, self._receive, self._send)
        )

    async def _receive(self):
        if self._connect_pending:
            self._connect_pending = False
            return {"type": "websocket.connect"}
        if self._app_closed:
            return {"type": "websocket.disconnect", "code": self.closed_code or 1000}
        return await self._client_queue.get()

    async def _send(self, message):
        mtype = message["type"]
        if mtype == "websocket.accept":
            self.accepted = True
        if (
            self.block_binary is not None
            and mtype == "websocket.send"
            and message.get("bytes") is not None
        ):
            if self.binary_blocked is not None:
                self.binary_blocked.set()
            await self.block_binary.wait()
        if mtype == "websocket.close":
            self._app_closed = True
            self.closed_code = message.get("code")
            await self._server_queue.put(message)
            await self._client_queue.put(
                {"type": "websocket.disconnect", "code": 1000}
            )
            return
        await self._server_queue.put(message)

    async def send_text(self, text: str) -> None:
        await self._client_queue.put({"type": "websocket.receive", "text": text})

    async def send_json(self, payload: dict) -> None:
        await self.send_text(json.dumps(payload))

    async def disconnect(self, code: int = 1006) -> None:
        await self._client_queue.put(
            {"type": "websocket.disconnect", "code": code}
        )

    async def recv_message(self, timeout: float = 3.0) -> dict:
        return await asyncio.wait_for(self._server_queue.get(), timeout)

    async def wait_json(self, timeout: float = 3.0) -> dict:
        while True:
            message = await self.recv_message(timeout)
            if (
                message["type"] == "websocket.send"
                and message.get("text") is not None
            ):
                return json.loads(message["text"])
            if message["type"] == "websocket.close":
                raise AssertionError(
                    f"socket closed before a JSON frame (code={message.get('code')})"
                )

    async def wait_ready(self, timeout: float = 3.0) -> dict:
        payload = await self.wait_json(timeout)
        assert payload["type"] == "ready", payload
        return payload

    async def wait_error(self, timeout: float = 3.0) -> dict:
        payload = await self.wait_json(timeout)
        assert payload["type"] == "error", payload
        return payload

    async def wait_binary(self, timeout: float = 3.0) -> bytes:
        while True:
            message = await self.recv_message(timeout)
            if (
                message["type"] == "websocket.send"
                and message.get("bytes") is not None
            ):
                return message["bytes"]

    async def wait_close(self, timeout: float = 3.0) -> int:
        while True:
            message = await self.recv_message(timeout)
            if message["type"] == "websocket.close":
                return message.get("code")

    async def wait_done(self, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self.task, timeout)

    async def close(self, timeout: float = 3.0) -> None:
        if not self.task.done():
            with suppress(Exception):
                await self.disconnect(1000)
            try:
                await asyncio.wait_for(self.task, timeout)
            except asyncio.TimeoutError:
                self.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await self.task


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# Fixtures and API helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def audit_rows(monkeypatch):
    rows: list[dict] = []

    async def _write(**kwargs):
        rows.append(kwargs)
        return True

    monkeypatch.setattr(workspace_audit, "_write", _write)
    return rows


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_terminals():
    yield
    await MANAGER.shutdown()


@pytest_asyncio.fixture
async def async_client(override_get_db):
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        yield client


def _bearer(headers: dict) -> str:
    return headers["Authorization"].split(" ", 1)[1]


def _open_ws(session_id: str, token: str, **kwargs) -> WSClient:
    return WSClient(session_id, token, **kwargs)


async def _create_connection(client, headers, **overrides) -> dict:
    payload = {
        "name": "Dev box",
        "host": "dev.example.com",
        "port": 2222,
        "ssh_user": "dev",
        "root_path": ROOT,
        "host_key_fingerprint": FINGERPRINT,
    }
    payload.update(overrides)
    response = await client.post(
        "/api/workspace/connections", json=payload, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _set_key(client, headers, connection_id: str) -> None:
    response = await client.put(
        f"/api/workspace/connections/{connection_id}/credential",
        json={"private_key": KEY_TEXT},
        headers=headers,
    )
    assert response.status_code == 200, response.text


async def _bound_session(client, headers):
    """Create a connection, its key and a session bound to it."""

    connection = await _create_connection(client, headers)
    await _set_key(client, headers, connection["id"])
    created = await client.post(
        "/api/chat/session",
        json={"title": "Terminal session"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    bound = await client.put(
        f"/api/chat/session/{session_id}/workspace",
        json={"workspace_connection_id": connection["id"]},
        headers=headers,
    )
    assert bound.status_code == 200, bound.text
    return session_id, connection


async def _session_only(client, headers) -> str:
    created = await client.post(
        "/api/chat/session", json={"title": "No workspace"}, headers=headers
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]



# ---------------------------------------------------------------------------
# Auth, ownership and pre-SSH refusals
# ---------------------------------------------------------------------------


class TestTerminalAuthAndWorkspace:
    async def test_connect_uses_pinned_host_key_and_callers_key(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)

        ws = _open_ws(session_id, _bearer(headers))
        try:
            ready = await ws.wait_ready()
            assert ready["cols"] == 120 and ready["rows"] == 40
            assert workspace_terminals.normalize_terminal_id(ready["terminal_id"])
            assert not ws.task.done()

            assert len(transport.connect_calls) == 1
            call = transport.connect_calls[0]
            assert call["host"] == "dev.example.com"
            assert call["port"] == 2222
            assert call["ssh_user"] == "dev"
            # The caller's own key + the connection's pinned host key.
            assert call["private_key"].strip() == KEY_TEXT.strip()
            assert call["pinned_fingerprint"] == connection["host_key_fingerprint"]
            assert call["passphrase"] is None

            ssh = transport.sshes[0]
            assert len(ssh.create_calls) == 1
            command, kwargs = ssh.create_calls[0]
            assert command == (
                f'cd -- {shlex.quote(ROOT)} && exec "${{SHELL:-/bin/sh}}"'
            )
            assert "bash" not in command
            assert kwargs["term_type"] == "xterm-256color"
            assert kwargs["term_size"] == (120, 40)
            assert kwargs["encoding"] is None
            assert kwargs["request_pty"] is True
        finally:
            await ws.close()

    async def test_host_key_mismatch_fails_closed_without_pty(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch, fail="host_key_mismatch")

        ws = _open_ws(session_id, _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "host_key_mismatch"
            await ws.wait_close()
            await ws.wait_done()
            assert len(transport.connect_calls) == 1
            assert transport.sshes == []  # no PTY was ever created
            assert MANAGER._terminals == {}
        finally:
            await ws.close()

    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            ("auth_failed", "auth_failed"),
            ("connection_refused", "host_unreachable"),
        ],
    )
    async def test_ssh_failures_map_to_named_errors(
        self, async_client, auth_headers, test_user, monkeypatch, failure, expected
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        _patch_connect(monkeypatch, fail=failure)

        ws = _open_ws(session_id, _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == expected
            await ws.wait_close()
            await ws.wait_done()
        finally:
            await ws.close()

    async def test_pty_open_failure_is_named(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        _patch_connect(
            monkeypatch,
            create_error=asyncssh.ChannelOpenError(1, "pty refused"),
        )

        ws = _open_ws(session_id, _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "pty_unavailable"
            await ws.wait_close()
            await ws.wait_done()
            # The failed open must not leave a terminal slot behind.
            assert MANAGER._terminals == {}
        finally:
            await ws.close()

    async def test_session_without_workspace_refused_before_ssh(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id = await _session_only(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        ws = _open_ws(session_id, _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "no_workspace"
            await ws.wait_close()
            await ws.wait_done()
            assert calls == []
        finally:
            await ws.close()

    async def test_demo_tenant_refused_before_ssh(
        self, async_client, auth_headers, test_tenant, db_session, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        test_tenant.is_demo = True
        await db_session.flush()
        calls = _forbid_connect(monkeypatch)

        ws = _open_ws(session_id, _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "demo_not_allowed"
            await ws.wait_close()
            await ws.wait_done()
            assert calls == []
        finally:
            await ws.close()

    async def test_demo_guest_token_is_not_a_user_jwt(
        self, async_client, auth_headers, test_user, test_tenant, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)
        demo_token = create_demo_token(
            {"sub": test_tenant.id, "session_id": session_id}
        )

        ws = _open_ws(session_id, demo_token)
        try:
            error = await ws.wait_error()
            assert error["code"] == "unauthorized"
            await ws.wait_close()
            await ws.wait_done()
            assert calls == []
        finally:
            await ws.close()

    async def test_foreign_session_refused_before_ssh(
        self, async_client, auth_headers, test_tenant, db_session, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        other = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="pbkdf2:sha256:600000$test-salt$test-hash",
            display_name="Other User",
            role="user",
            is_active=True,
        )
        db_session.add(other)
        await db_session.flush()
        other_headers = auth_headers(other)
        calls = _forbid_connect(monkeypatch)

        ws = _open_ws(session_id, _bearer(other_headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "not_found"
            await ws.wait_close()
            await ws.wait_done()
            assert calls == []
        finally:
            await ws.close()

    async def test_unknown_session_refused_before_ssh(
        self, override_get_db, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        calls = _forbid_connect(monkeypatch)

        ws = _open_ws(str(uuid.uuid4()), _bearer(headers))
        try:
            error = await ws.wait_error()
            assert error["code"] == "not_found"
            await ws.wait_close()
            await ws.wait_done()
            assert calls == []
        finally:
            await ws.close()

    async def test_invalid_and_unknown_terminal_ids(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        calls = _forbid_connect(monkeypatch)

        invalid = _open_ws(session_id, _bearer(headers), terminal_id="not-a-uuid")
        try:
            error = await invalid.wait_error()
            assert error["code"] == "invalid_terminal"
            await invalid.wait_close()
            await invalid.wait_done()
        finally:
            await invalid.close()

        missing = _open_ws(
            session_id, _bearer(headers), terminal_id=str(uuid.uuid4())
        )
        try:
            error = await missing.wait_error()
            assert error["code"] == "terminal_not_found"
            await missing.wait_close()
            await missing.wait_done()
        finally:
            await missing.close()
        assert calls == []

    async def test_create_with_supplied_id_uses_it(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        _patch_connect(monkeypatch)
        wanted = str(uuid.uuid4())

        ws = _open_ws(
            session_id, _bearer(headers), terminal_id=wanted, create=True
        )
        try:
            ready = await ws.wait_ready()
            assert ready["terminal_id"] == wanted
            assert MANAGER.get_terminal(wanted) is not None
        finally:
            await ws.close()

    async def test_authorization_header_also_authenticates(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        _patch_connect(monkeypatch)

        ws = WSClient(
            session_id, "", header_token=_bearer(headers)
        )
        try:
            ready = await ws.wait_ready()
            assert ready["type"] == "ready"
        finally:
            await ws.close()


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


class TestTerminalProtocol:
    async def test_ready_input_binary_output_resize_and_exit(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        process = None
        try:
            ready = await ws.wait_ready()
            assert ready["terminal_id"]
            process = transport.processes[0]
            process.on_input = lambda data: (
                process.feed(b"hi\r\n") if data == b"echo hi\n" else None
            )

            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"echo hi\n").decode()}
            )
            output = await ws.wait_binary()
            assert b"hi" in output
            assert process.stdin.buffer == b"echo hi\n"

            await ws.send_json({"type": "resize", "cols": 300, "rows": 100})
            await _wait_until(lambda: process.sizes)
            assert process.sizes[-1] == (300, 100)
            await ws.send_json({"type": "resize", "cols": 9999, "rows": 9999})
            await _wait_until(lambda: len(process.sizes) >= 2)
            assert process.sizes[-1] == (500, 200)

            process.finish(0)
            exit_frame = await ws.wait_json()
            assert exit_frame == {"type": "exit", "code": 0}
            assert await ws.wait_close() == 1000
            await ws.wait_done()
            assert MANAGER.get_terminal(ready["terminal_id"]) is None
        finally:
            await ws.close()

    async def test_control_characters_tab_and_split_utf8_unchanged(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        try:
            await ws.wait_ready()
            process = transport.processes[0]
            frames = [b"\x03", b"\t", b"\x1b[A", b"\xc3", b"\xa9"]
            for frame in frames:
                await ws.send_json(
                    {"type": "input", "data": base64.b64encode(frame).decode()}
                )
            await _wait_until(lambda: len(process.stdin.buffer) == sum(
                len(f) for f in frames
            ))
            assert bytes(process.stdin.buffer) == b"".join(frames)
            # Raw bytes, including a split multi-byte UTF-8 sequence, were
            # forwarded without decoding or corruption.
            assert b"\xc3\xa9" in bytes(process.stdin.buffer)
        finally:
            await ws.close()

    async def test_explicit_close_terminates_process_and_leaves_no_task(
        self, async_client, auth_headers, test_user, monkeypatch, audit_rows
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        try:
            ready = await ws.wait_ready()
            terminal = MANAGER.get_terminal(ready["terminal_id"])
            assert terminal is not None
            attachment = next(iter(terminal.attachments.values()))
            process = transport.processes[0]

            await ws.send_json({"type": "close"})
            await ws.wait_close()
            await ws.wait_done()

            assert process.terminate_calls >= 1
            assert transport.sshes[0].closed is True
            assert MANAGER.get_terminal(ready["terminal_id"]) is None
            assert terminal.output_task is not None and terminal.output_task.done()
            assert attachment.sender is not None and attachment.sender.done()
            # One open and one close audit row, no typed command text.
            actions = [row["action"] for row in audit_rows]
            assert workspace_audit.ACTION_TERMINAL_OPEN in actions
            assert workspace_audit.ACTION_TERMINAL_CLOSE in actions
            close_row = next(
                row
                for row in audit_rows
                if row["action"] == workspace_audit.ACTION_TERMINAL_CLOSE
            )
            assert close_row["payload"]["reason"] == "client_close"
            assert close_row["payload"]["terminal_id"] == ready["terminal_id"]
            assert close_row["payload"]["connection"]["id"]
        finally:
            await ws.close()

    async def test_disconnect_detaches_retains_and_reattaches_with_replay(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)
        first = _open_ws(session_id, _bearer(headers))
        second = None
        try:
            ready = await first.wait_ready()
            terminal_id = ready["terminal_id"]
            process = transport.processes[0]
            process.feed(b"replay me\r\n")
            assert b"replay me" in await first.wait_binary()

            # Unexpected socket loss (not an explicit close): retain.
            await first.disconnect()
            await first.wait_done()
            terminal = MANAGER.get_terminal(terminal_id)
            assert terminal is not None
            assert terminal.attachments == {}

            second = _open_ws(session_id, _bearer(headers), terminal_id=terminal_id)
            ready2 = await second.wait_ready()
            assert ready2["terminal_id"] == terminal_id
            replay = await second.wait_binary()
            assert b"replay me" in replay
            # Reattach never opens another SSH connection.
            assert len(transport.connect_calls) == 1

            # The newest attachment owns input again.
            process.stdin.buffer.clear()
            await second.send_json(
                {"type": "input", "data": base64.b64encode(b"x").decode()}
            )
            await _wait_until(lambda: bytes(process.stdin.buffer) == b"x")
        finally:
            await first.close()
            if second is not None:
                await second.close()

    async def test_second_attachment_owns_input_and_explicit_close_ends_all(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        transport = _patch_connect(monkeypatch)
        first = _open_ws(session_id, _bearer(headers))
        second = None
        try:
            ready = await first.wait_ready()
            terminal_id = ready["terminal_id"]
            second = _open_ws(session_id, _bearer(headers), terminal_id=terminal_id)
            await second.wait_ready()
            process = transport.processes[0]

            # The older attachment is no longer the writer.
            await first.send_json(
                {"type": "input", "data": base64.b64encode(b"old").decode()}
            )
            error = await first.wait_error()
            assert error["code"] == "not_writer"
            # ...and its input is not forwarded.
            await asyncio.sleep(0.05)
            assert b"old" not in bytes(process.stdin.buffer)

            await second.send_json(
                {"type": "input", "data": base64.b64encode(b"new").decode()}
            )
            await _wait_until(lambda: bytes(process.stdin.buffer) == b"new")
        finally:
            await first.close()
            if second is not None:
                await second.close()

    async def test_per_session_cap_returns_terminal_limit(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        monkeypatch.setattr(settings, "WORKSPACE_TERMINAL_MAX_PER_SESSION", 1)
        transport = _patch_connect(monkeypatch)
        first = _open_ws(session_id, _bearer(headers))
        second = None
        try:
            await first.wait_ready()
            second = _open_ws(session_id, _bearer(headers))
            error = await second.wait_error()
            assert error["code"] == "terminal_limit"
            await second.wait_close()
            await second.wait_done()
            assert len(transport.connect_calls) == 1
        finally:
            await first.close()
            if second is not None:
                await second.close()

    async def test_idle_reaper_closes_detached_only(
        self, async_client, auth_headers, test_user, monkeypatch, audit_rows
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        monkeypatch.setattr(settings, "WORKSPACE_TERMINAL_IDLE_SECONDS", 1)
        transport = _patch_connect(monkeypatch)
        attached = _open_ws(session_id, _bearer(headers))
        detached = None
        try:
            ready1 = await attached.wait_ready()
            detached = _open_ws(session_id, _bearer(headers))
            ready2 = await detached.wait_ready()
            terminal_attached = MANAGER.get_terminal(ready1["terminal_id"])
            terminal_detached = MANAGER.get_terminal(ready2["terminal_id"])
            assert terminal_attached is not None and terminal_detached is not None

            await detached.disconnect()
            await detached.wait_done()
            assert MANAGER.get_terminal(ready2["terminal_id"]) is not None

            old = time.monotonic() - 1000
            terminal_attached.last_activity = old
            terminal_detached.last_activity = old
            await MANAGER.reap_idle()

            # Detached abandoned terminal is closed and audited; the quiet but
            # attached one is left alone.
            assert MANAGER.get_terminal(ready2["terminal_id"]) is None
            assert MANAGER.get_terminal(ready1["terminal_id"]) is terminal_attached
            assert transport.processes[1].terminate_calls >= 1
            assert any(
                row["action"] == workspace_audit.ACTION_TERMINAL_CLOSE
                and row["payload"]["reason"] == "idle"
                for row in audit_rows
            )
            assert await detached.wait_close() == 1000

            # The attached terminal still works after the sweep.
            transport.processes[0].feed(b"still alive")
            assert b"still alive" in await attached.wait_binary()
        finally:
            await attached.close()
            if detached is not None:
                await detached.close()

    async def test_input_frame_limit(self, async_client, auth_headers, test_user, monkeypatch):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        monkeypatch.setattr(
            settings, "WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES", 4
        )
        transport = _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        try:
            await ws.wait_ready()
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"hello").decode()}
            )
            error = await ws.wait_error()
            assert error["code"] == "input_limit"
            await ws.wait_close()
            await ws.wait_done()
            assert bytes(transport.processes[0].stdin.buffer) == b""
        finally:
            await ws.close()

    async def test_input_per_second_limit(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        monkeypatch.setattr(
            settings, "WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND", 4
        )
        transport = _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        try:
            await ws.wait_ready()
            process = transport.processes[0]
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"abc").decode()}
            )
            await _wait_until(lambda: bytes(process.stdin.buffer) == b"abc")
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"de").decode()}
            )
            error = await ws.wait_error()
            assert error["code"] == "input_limit"
            await ws.wait_close()
            await ws.wait_done()
            assert bytes(process.stdin.buffer) == b"abc"
        finally:
            await ws.close()

    async def test_invalid_control_frames_are_named(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        _patch_connect(monkeypatch)

        bad_json = _open_ws(session_id, _bearer(headers))
        try:
            await bad_json.wait_ready()
            await bad_json.send_text("not json")
            error = await bad_json.wait_error()
            assert error["code"] == "bad_frame"
            await bad_json.wait_close()
            await bad_json.wait_done()
        finally:
            await bad_json.close()

        bad_b64 = _open_ws(session_id, _bearer(headers))
        try:
            await bad_b64.wait_ready()
            await bad_b64.send_json({"type": "input", "data": "!!!"})
            error = await bad_b64.wait_error()
            assert error["code"] == "bad_frame"
            await bad_b64.wait_close()
            await bad_b64.wait_done()
        finally:
            await bad_b64.close()

    async def test_slow_consumer_is_told_and_disconnected(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        session_id, _connection = await _bound_session(async_client, headers)
        monkeypatch.setattr(
            settings, "WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS", 2
        )
        transport = _patch_connect(monkeypatch)
        gate = asyncio.Event()
        blocked = asyncio.Event()
        ws = _open_ws(
            session_id,
            _bearer(headers),
            block_binary=gate,
            binary_blocked=blocked,
        )
        try:
            ready = await ws.wait_ready()
            terminal = MANAGER.get_terminal(ready["terminal_id"])
            process = transport.processes[0]
            chunk = b"x" * workspace_terminals.OUTPUT_CHUNK_BYTES

            process.feed(chunk)
            await asyncio.wait_for(blocked.wait(), 3.0)
            # The sender is now blocked on the first chunk; fill the queue and
            # overflow it with more output.
            for _ in range(4):
                process.feed(chunk)
                await asyncio.sleep(0.02)
            await _wait_until(lambda: not terminal.attachments)

            gate.set()
            frames = []
            while True:
                message = await ws.recv_message()
                frames.append(message)
                if message["type"] == "websocket.close":
                    break
            text_frames = [
                json.loads(m["text"])
                for m in frames
                if m["type"] == "websocket.send" and m.get("text") is not None
            ]
            assert any(
                f.get("type") == "error" and f.get("code") == "slow_consumer"
                for f in text_frames
            ), text_frames
            assert frames[-1]["code"] == 1008
            await ws.wait_done()
            # The terminal survived the slow attachment; only the socket died.
            assert MANAGER.get_terminal(ready["terminal_id"]) is terminal
        finally:
            await ws.close()

    async def test_audit_open_close_has_no_command_text(
        self, async_client, auth_headers, test_user, monkeypatch, audit_rows
    ):
        headers = auth_headers(test_user)
        session_id, connection = await _bound_session(async_client, headers)
        _patch_connect(monkeypatch)
        ws = _open_ws(session_id, _bearer(headers))
        try:
            ready = await ws.wait_ready()
            await ws.send_json(
                {
                    "type": "input",
                    "data": base64.b64encode(b"SECRET_COMMAND_TEXT\n").decode(),
                }
            )
            await asyncio.sleep(0.05)
            await ws.send_json({"type": "close"})
            await ws.wait_close()
            await ws.wait_done()
        finally:
            await ws.close()

        open_rows = [
            row for row in audit_rows
            if row["action"] == workspace_audit.ACTION_TERMINAL_OPEN
        ]
        close_rows = [
            row for row in audit_rows
            if row["action"] == workspace_audit.ACTION_TERMINAL_CLOSE
        ]
        assert len(open_rows) == 1 and len(close_rows) == 1
        encoded = json.dumps(open_rows + close_rows)
        assert "SECRET_COMMAND_TEXT" not in encoded
        assert "command" not in encoded.lower()
        for row in open_rows + close_rows:
            assert row["actor_user_id"] == test_user.id
            assert row["tenant_id"] == test_user.tenant_id
            assert row["payload"]["session_id"] == session_id
            assert row["payload"]["connection"]["id"] == connection["id"]
            assert row["payload"]["terminal_id"] == ready["terminal_id"]


# ---------------------------------------------------------------------------
# Opt-in real-SSH e2e (Issue #737 acceptance)
# ---------------------------------------------------------------------------


def _e2e_env() -> dict:
    import os

    host = os.getenv("PHUB_E2E_WORKSPACE_HOST")
    if not host:
        pytest.skip("PHUB_E2E_WORKSPACE_HOST is not set")
    key_file = os.getenv("PHUB_E2E_PRIVATE_KEY_FILE")
    if not key_file:
        pytest.skip("PHUB_E2E_PRIVATE_KEY_FILE is not set")
    return {
        "host": host,
        "port": int(os.getenv("PHUB_E2E_WORKSPACE_PORT", "22")),
        "ssh_user": os.getenv("PHUB_E2E_WORKSPACE_USER", "dev"),
        "root": os.getenv("PHUB_E2E_WORKSPACE_ROOT", "/workspace"),
        "key_file": key_file,
    }


async def _e2e_setup(db_session, test_tenant, test_user, test_session):
    from src.core.encryption import generate_ed25519_keypair
    from src.db.orm.workspace_connections import (
        WorkspaceConnection,
        WorkspaceConnectionCredential,
    )
    from src.services.workspace_service import bind_session_workspace

    env = _e2e_env()
    key_text = open(env["key_file"], encoding="utf-8").read()
    imported = asyncssh.import_private_key(key_text, None)
    host_key = await workspace_ssh.fetch_server_host_key(env["host"], env["port"])
    approval_private, approval_public = generate_ed25519_keypair()
    connection = WorkspaceConnection(
        id=str(uuid.uuid4()),
        tenant_id=test_tenant.id,
        owner_user_id=test_user.id,
        name="E2E terminal target",
        host=env["host"],
        port=env["port"],
        ssh_user=env["ssh_user"],
        root_path=env["root"],
        host_key_fingerprint=workspace_ssh.normalize_fingerprint(
            host_key.get_fingerprint("sha256")
        ),
        approval_private_key=approval_private,
        approval_public_key=approval_public,
        enabled=True,
    )
    db_session.add(connection)
    await db_session.flush()
    credential = WorkspaceConnectionCredential(
        tenant_id=test_tenant.id,
        connection_id=connection.id,
        user_id=test_user.id,
        private_key=key_text,
        passphrase=None,
        key_type=imported.get_algorithm(),
        public_key_fingerprint=workspace_ssh.normalize_fingerprint(
            imported.get_fingerprint("sha256")
        ),
    )
    db_session.add(credential)
    await db_session.flush()
    await bind_session_workspace(db_session, test_user, test_session.id, connection)
    app.dependency_overrides[get_db] = lambda: db_session
    token = create_access_token(
        {"sub": test_user.id, "tenant_id": test_user.tenant_id, "role": test_user.role}
    )
    return connection, token, key_text


@pytest.mark.e2e
async def test_real_ssh_terminal_echo_resize_exit_and_close_cleanup(
    db_session, test_tenant, test_user, test_session, monkeypatch
):
    connection, token, key_text = await _e2e_setup(
        db_session, test_tenant, test_user, test_session
    )
    try:
        # 1. Normal exit path: echo, resize/stty, exit code 0.
        ws = _open_ws(test_session.id, token)
        try:
            await ws.wait_ready()
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"echo hi\n").decode()}
            )
            output = bytearray()
            while b"hi" not in output:
                output.extend(await ws.wait_binary(timeout=10))
            await ws.send_json({"type": "resize", "cols": 100, "rows": 30})
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"stty size\n").decode()}
            )
            output = bytearray()
            while b"30 100" not in output:
                output.extend(await ws.wait_binary(timeout=10))
            await ws.send_json(
                {"type": "input", "data": base64.b64encode(b"exit\n").decode()}
            )
            exit_frame = await ws.wait_json(timeout=10)
            assert exit_frame == {"type": "exit", "code": 0}
            await ws.wait_close(timeout=10)
            await ws.wait_done(timeout=10)
        finally:
            await ws.close()

        # 2. Explicit close kills the remote child process tree.  The shell
        #    runs a foreground child that records its own pid in a temp file.
        marker_file = f"/tmp/phub-terminal-e2e-{uuid.uuid4().hex}.pid"
        command = (
            "sh -c 'echo $$ > "
            + marker_file
            + "; exec sleep 300'\n"
        )
        ws2 = _open_ws(test_session.id, token)
        child_pid = None
        try:
            await ws2.wait_ready()
            await ws2.send_json(
                {
                    "type": "input",
                    "data": base64.b64encode(command.encode()).decode(),
                }
            )
            await asyncio.sleep(1.0)
            await ws2.send_json({"type": "close"})
            await ws2.wait_close(timeout=10)
            await ws2.wait_done(timeout=10)
        finally:
            await ws2.close()

        # A fresh SSH connection checks whether the child survived.
        ssh = None
        try:
            ssh, _ = await workspace_ssh.connect_for_helper(
                host=connection.host,
                port=int(connection.port),
                ssh_user=connection.ssh_user,
                private_key=key_text,
                passphrase=None,
                pinned_fingerprint=connection.host_key_fingerprint,
                connect_timeout=10,
            )
            reading = await ssh.run(f"cat {marker_file}", check=False)
            if reading.exit_status == 0 and (reading.stdout or "").strip():
                child_pid = int((reading.stdout or "").strip().split()[0])
                result = await ssh.run(f"kill -0 {child_pid}", check=False)
                if result.exit_status == 0:
                    await ssh.run(f"kill -9 {child_pid}", check=False)
                    raise AssertionError(
                        f"terminal child {child_pid} survived explicit close"
                    )
            await ssh.run(f"rm -f {marker_file}", check=False)
        finally:
            if ssh is not None:
                ssh.close()
                with suppress(Exception):
                    await ssh.wait_closed()
    finally:
        app.dependency_overrides.pop(get_db, None)
        await MANAGER.shutdown()

