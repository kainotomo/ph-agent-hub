# =============================================================================
# PH Agent Hub — Workspace terminal transport (Issue #737)
# =============================================================================
# One interactive SSH PTY per browser terminal tab.
#
# Privilege model (decided in Issue #737, do not add confinement here): the
# terminal is a plain SSH PTY session opened with the caller's own key and the
# connection's pinned host key.  It does NOT go through ``phub-remote`` and has
# no Landlock ruleset or network denial.  The session workspace path is only
# the starting directory; the user may ``cd`` anywhere.  The shell therefore
# has the SSH user's full permissions.
#
# The manager owns the live terminal registry, the reattach/replay contract,
# bounded output queues, input ceilings, the idle reaper and the audit hooks.
# All network and PTY work runs in async tasks; the event loop is never
# blocked.  Every failure is a named code that the WebSocket route can send to
# the browser as ``{"type":"error","code":...}``.
# =============================================================================

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import asyncssh

from ..core.config import settings
from . import workspace_audit, workspace_ssh

logger = logging.getLogger(__name__)

#: Default PTY size when the client supplies no (or an invalid) size.
DEFAULT_COLS = 120
DEFAULT_ROWS = 40

#: Read size for the PTY output pump.  Also the maximum size of one outbound
#: binary frame, so a burst is split into bounded chunks.
OUTPUT_CHUNK_BYTES = 32 * 1024

#: A full server->client send may not block forever behind a slow consumer.
#: Past this the socket is treated as failed and closed explicitly.
SEND_TIMEOUT_SECONDS = 30.0

#: Grace periods for process/SSH teardown.
TERMINATE_WAIT_SECONDS = 2.0
SSH_CLOSE_WAIT_SECONDS = 5.0

#: How long a finished attachment's sender gets to flush an exit frame/close
#: when the route is detaching.
DETACH_GRACE_SECONDS = 5.0

#: Waiting for the PTY stdin write buffer to flush.  A remote that never reads
#: input must not make the hub's input frame handling hang forever.
INPUT_DRAIN_TIMEOUT_SECONDS = 30.0

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: Map SSH connect failures to the named terminal errors the UI knows.
_CONNECT_ERROR_MAP = {
    "dns_lookup_failed": "host_unreachable",
    "connection_refused": "host_unreachable",
    "timeout": "host_unreachable",
    "ssh_error": "host_unreachable",
    "handshake_failed": "host_unreachable",
    "invalid_private_key": "auth_failed",
    "invalid_passphrase": "auth_failed",
    "key_passphrase_required": "auth_failed",
}

#: Failures while reading an already-running PTY map to the SSH transport
#: error rather than the connection-test vocabulary.
_RUNTIME_ERROR_MAP = {
    "dns_lookup_failed": "ssh_unavailable",
    "connection_refused": "ssh_unavailable",
    "timeout": "ssh_unavailable",
    "ssh_error": "ssh_unavailable",
    "handshake_failed": "ssh_unavailable",
    "root_unavailable": "ssh_unavailable",
}


class TerminalError(Exception):
    """Named terminal failure safe to send to the browser."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"))


def normalize_terminal_id(value: str | None) -> str | None:
    """Return the canonical UUID string, or ``None`` when the value is not one.

    The id travels in a URL query and later identifies the terminal to the
    reattach path, so only a canonical UUID-like value is accepted; anything
    else is answered with ``invalid_terminal`` and never reaches SSH.
    """

    if not value:
        return None
    text = str(value).strip()
    if not _UUID_RE.match(text):
        return None
    try:
        return str(uuid.UUID(text))
    except (ValueError, AttributeError):
        return None


def clamp_size(
    cols: Any,
    rows: Any,
    *,
    default_cols: int = DEFAULT_COLS,
    default_rows: int = DEFAULT_ROWS,
) -> tuple[int, int]:
    """Clamp a requested PTY size to ``1..MAX``; invalid values use defaults."""

    max_cols = max(int(settings.WORKSPACE_TERMINAL_MAX_COLS), 1)
    max_rows = max(int(settings.WORKSPACE_TERMINAL_MAX_ROWS), 1)

    def _one(value: Any, default: int, upper: int) -> int:
        if isinstance(value, bool):
            value = None
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return min(max(parsed, 1), upper)

    return _one(cols, default_cols, max_cols), _one(rows, default_rows, max_rows)


def _exit_code(process: Any) -> int | None:
    if process is None:
        return None
    for attr in ("exit_status", "returncode"):
        try:
            value = getattr(process, attr, None)
        except Exception:  # noqa: BLE001 - best-effort status read
            value = None
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


@dataclass
class Attachment:
    """One WebSocket attached to a terminal."""

    id: int
    websocket: Any
    queue: asyncio.Queue
    sender: asyncio.Task | None = None
    closing: bool = False
    removed: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    window_start: float = 0.0
    window_bytes: int = 0


@dataclass
class Terminal:
    """A live SSH PTY shell and its reattach state."""

    id: str
    session_id: str
    user_id: str
    tenant_id: str
    connection: dict[str, Any]
    root: str
    cols: int
    rows: int
    created: float
    last_activity: float
    status: str = "connecting"  # connecting | running | closed
    opened: bool = False
    reaping: bool = False
    ssh: Any = None
    process: Any = None
    attachments: dict[int, Attachment] = field(default_factory=dict)
    owner: int | None = None
    replay: bytearray = field(default_factory=bytearray)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    output_task: asyncio.Task | None = None
    exit_code: int | None = None
    close_reason: str | None = None


class TerminalManager:
    """Process-wide registry of live workspace terminals.

    A terminal is retained after its last socket disconnects so a browser
    reload or reconnect can reattach and replay the screen.  It is only
    removed by an explicit ``close``, a remote process exit, the idle reaper
    (for detached terminals) or hub shutdown.
    """

    def __init__(self) -> None:
        self._terminals: dict[str, Terminal] = {}
        self._lock = asyncio.Lock()
        self._next_attachment_id = 0
        self._reaper_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Registry helpers
    # ------------------------------------------------------------------

    def get_terminal(self, terminal_id: str) -> Terminal | None:
        return self._terminals.get(terminal_id)

    def _session_count_locked(self, session_id: str) -> int:
        return sum(1 for t in self._terminals.values() if t.session_id == session_id)

    def _user_count_locked(self, user_id: str) -> int:
        return sum(1 for t in self._terminals.values() if t.user_id == user_id)

    @staticmethod
    def _owner_for(terminal: Terminal) -> int | None:
        return max(terminal.attachments) if terminal.attachments else None

    # ------------------------------------------------------------------
    # SSH / PTY open
    # ------------------------------------------------------------------

    @staticmethod
    def _map_connect_error(code: str, message: str) -> tuple[str, str]:
        mapped = _CONNECT_ERROR_MAP.get(code, code)
        if mapped == "host_unreachable" and not message:
            message = "The workspace host could not be reached."
        return mapped, message

    @staticmethod
    def _map_runtime_error(code: str, message: str) -> tuple[str, str]:
        return _RUNTIME_ERROR_MAP.get(code, code), message

    async def _close_partial(self, ssh: Any, process: Any) -> None:
        if process is not None:
            snapshot = process
            with suppress(Exception):
                snapshot.close()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(
                    snapshot.wait_closed(), timeout=TERMINATE_WAIT_SECONDS
                )
        if ssh is not None:
            connection = ssh
            with suppress(Exception):
                connection.close()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(
                    connection.wait_closed(), timeout=SSH_CLOSE_WAIT_SECONDS
                )

    async def _open_process(
        self,
        *,
        connection: Any,
        credential: Any,
        root: str,
        cols: int,
        rows: int,
    ) -> tuple[Any, Any]:
        connect_timeout = float(
            max(int(settings.WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS), 1)
        )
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
            code, message = self._map_connect_error(exc.code, exc.message)
            raise TerminalError(code, message) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped to a named error
            code, message = workspace_ssh.map_ssh_exception(exc)
            code, message = self._map_connect_error(code, message)
            raise TerminalError(code, message) from exc

        # The remote side starts the user's default login shell.  The session
        # workspace is only the starting directory (there is no confinement).
        command = (
            f"cd -- {shlex.quote(root)} && exec \"${{SHELL:-/bin/sh}}\""
        )
        try:
            process = await asyncio.wait_for(
                ssh.create_process(
                    command,
                    term_type="xterm-256color",
                    term_size=(cols, rows),
                    encoding=None,
                    request_pty=True,
                ),
                timeout=connect_timeout,
            )
        except asyncio.CancelledError:
            await self._close_partial(ssh, None)
            raise
        except asyncssh.ChannelOpenError as exc:
            await self._close_partial(ssh, None)
            raise TerminalError(
                "pty_unavailable", "The remote host refused to open a PTY."
            ) from exc
        except (asyncio.TimeoutError, TimeoutError) as exc:
            await self._close_partial(ssh, None)
            raise TerminalError(
                "pty_unavailable", "The remote shell did not start in time."
            ) from exc
        except Exception as exc:  # noqa: BLE001 - mapped to a named error
            code, message = workspace_ssh.map_ssh_exception(exc)
            await self._close_partial(ssh, None)
            if code in (
                "host_key_mismatch",
                "auth_failed",
                "host_key_unpinned",
                "invalid_host_key_fingerprint",
            ):
                raise TerminalError(code, message) from exc
            raise TerminalError(
                "ssh_unavailable", "The SSH session could not start the shell."
            ) from exc
        return ssh, process

    async def _audit_open(self, terminal: Terminal) -> None:
        try:
            await workspace_audit.record_terminal_open(
                actor_user_id=terminal.user_id,
                tenant_id=terminal.tenant_id,
                session_id=terminal.session_id,
                connection=terminal.connection,
                terminal_id=terminal.id,
                cols=terminal.cols,
                rows=terminal.rows,
            )
        except Exception:  # noqa: BLE001 - audit must never break the terminal
            logger.exception(
                "Failed to audit workspace terminal open (terminal=%s)",
                terminal.id,
            )

    # ------------------------------------------------------------------
    # Allocation / attach
    # ------------------------------------------------------------------

    async def open_terminal(
        self,
        *,
        session_id: str,
        user_id: str,
        tenant_id: str,
        connection: Any,
        credential: Any,
        root: str,
        requested_id: str | None = None,
        create: bool = False,
        cols: Any = DEFAULT_COLS,
        rows: Any = DEFAULT_ROWS,
    ) -> tuple[Terminal, bool]:
        """Allocate or reattach, returning ``(terminal, created)``.

        A supplied ``requested_id`` without ``create`` is reattach-only.  A
        live terminal with that id for the same session/user is attached; an
        unknown id or one owned by someone else is ``terminal_not_found`` and
        never allocates.  Allocation enforces the per-session/per-user caps
        before any SSH connection is attempted.
        """

        normalized_id = (
            normalize_terminal_id(requested_id) if requested_id is not None else None
        )
        if requested_id is not None and normalized_id is None:
            raise TerminalError("invalid_terminal", "The terminal id is not valid.")
        cols, rows = clamp_size(cols, rows)

        async with self._lock:
            existing = (
                self._terminals.get(normalized_id) if normalized_id else None
            )
            if existing is not None:
                if (
                    existing.session_id == session_id
                    and existing.user_id == user_id
                    and existing.tenant_id == tenant_id
                    and existing.status == "running"
                    and not existing.reaping
                ):
                    return existing, False
                raise TerminalError(
                    "terminal_not_found", "That terminal is no longer available."
                )
            if normalized_id is not None and not create:
                raise TerminalError(
                    "terminal_not_found", "That terminal is no longer available."
                )

            session_cap = max(int(settings.WORKSPACE_TERMINAL_MAX_PER_SESSION), 1)
            user_cap = max(int(settings.WORKSPACE_TERMINAL_MAX_PER_USER), 1)
            if self._session_count_locked(session_id) >= session_cap:
                raise TerminalError(
                    "terminal_limit",
                    "Too many terminals are open for this session.",
                )
            if self._user_count_locked(user_id) >= user_cap:
                raise TerminalError(
                    "terminal_limit", "Too many terminals are open for this user."
                )

            terminal_id = normalized_id
            if terminal_id is None:
                terminal_id = str(uuid.uuid4())
                while terminal_id in self._terminals:
                    terminal_id = str(uuid.uuid4())
            now = time.monotonic()
            terminal = Terminal(
                id=terminal_id,
                session_id=session_id,
                user_id=user_id,
                tenant_id=tenant_id,
                connection=dict(
                    {
                        "id": getattr(connection, "id", None),
                        "name": getattr(connection, "name", None),
                        "host": getattr(connection, "host", None),
                        "root_path": getattr(connection, "root_path", None),
                    }
                ),
                root=root,
                cols=cols,
                rows=rows,
                created=now,
                last_activity=now,
            )
            self._terminals[terminal_id] = terminal

        try:
            ssh, process = await self._open_process(
                connection=connection,
                credential=credential,
                root=root,
                cols=cols,
                rows=rows,
            )
        except asyncio.CancelledError:
            async with self._lock:
                if self._terminals.get(terminal_id) is terminal:
                    self._terminals.pop(terminal_id, None)
            raise
        except TerminalError:
            async with self._lock:
                if self._terminals.get(terminal_id) is terminal:
                    self._terminals.pop(terminal_id, None)
            raise

        closed_while_connecting = False
        async with terminal.lock:
            if terminal.status != "connecting":
                closed_while_connecting = True
            else:
                terminal.ssh = ssh
                terminal.process = process
                terminal.status = "running"
                terminal.opened = True
        if closed_while_connecting:
            await self._close_partial(ssh, process)
            raise TerminalError(
                "terminal_not_found", "That terminal is no longer available."
            )

        await self._audit_open(terminal)
        # Start reading only after the open audit row is attempted, so a
        # process that exits immediately cannot write its close row first.
        # (The event loop isn't blocked while the audit write awaits.)
        if terminal.status == "running":
            terminal.output_task = asyncio.create_task(
                self._pump_output(terminal),
                name=f"workspace-terminal-{terminal.id}",
            )
        return terminal, True

    async def attach(self, terminal: Terminal, websocket: Any) -> Attachment:
        """Attach one socket, send ``ready`` + replay, and start its sender.

        The newest attachment becomes the input owner.  Queueing ``ready`` and
        the replay snapshot while holding the terminal lock guarantees they
        precede any live output broadcast to this attachment.
        """

        async with terminal.lock:
            if terminal.status != "running" or terminal.reaping:
                raise TerminalError(
                    "terminal_not_found", "That terminal is no longer available."
                )
            queue_max = max(
                int(settings.WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS), 2
            )
            attachment = Attachment(
                id=self._next_attachment_id,
                websocket=websocket,
                queue=asyncio.Queue(maxsize=queue_max),
            )
            self._next_attachment_id += 1
            terminal.attachments[attachment.id] = attachment
            terminal.owner = attachment.id
            terminal.last_activity = time.monotonic()
            attachment.queue.put_nowait(
                (
                    "text",
                    _json(
                        {
                            "type": "ready",
                            "terminal_id": terminal.id,
                            "cols": terminal.cols,
                            "rows": terminal.rows,
                        }
                    ),
                )
            )
            if terminal.replay:
                # One bounded binary frame; capacity is at least 2 so a full
                # replay snapshot never wedges the attach path.
                attachment.queue.put_nowait(("bytes", bytes(terminal.replay)))
            attachment.sender = asyncio.create_task(
                self._sender(terminal, attachment),
                name=f"workspace-terminal-sender-{terminal.id}-{attachment.id}",
            )
        return attachment

    async def _remove_attachment(
        self, terminal: Terminal, attachment: Attachment
    ) -> bool:
        async with terminal.lock:
            removed = terminal.attachments.pop(attachment.id, None) is not None
            attachment.removed = True
            if terminal.owner == attachment.id:
                terminal.owner = self._owner_for(terminal)
            if removed and not terminal.attachments:
                # The idle clock starts when the last client leaves, so a
                # reload/reconnect is not reaped for activity from before.
                terminal.last_activity = time.monotonic()
        return removed

    async def _sender(self, terminal: Terminal, attachment: Attachment) -> None:
        """Drain one attachment's bounded queue to its socket, in order."""

        try:
            while True:
                kind, payload = await attachment.queue.get()
                if kind == "close":
                    with suppress(Exception):
                        await asyncio.wait_for(
                            attachment.websocket.close(code=payload),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                    return
                try:
                    if kind == "bytes":
                        await asyncio.wait_for(
                            attachment.websocket.send_bytes(payload),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                    else:
                        await asyncio.wait_for(
                            attachment.websocket.send_text(payload),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A send that fails or times out is a dead/slow consumer:
                    # close it explicitly and stop feeding it.
                    with suppress(Exception):
                        await asyncio.wait_for(
                            attachment.websocket.close(code=1011),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                    await self._remove_attachment(terminal, attachment)
                    return
        except asyncio.CancelledError:
            raise
        finally:
            attachment.done.set()

    def _enqueue_close(
        self,
        attachment: Attachment,
        *,
        final_frame: str | None,
        close_code: int,
    ) -> None:
        """Queue optional final text frame then the close sentinel.

        If the queue is full the consumer is already behind; queued output is
        dropped so the terminal error/exit frame and close still fit within
        the configured bound.
        """

        frames: list[tuple[str, Any]] = []
        if final_frame is not None:
            frames.append(("text", final_frame))
        frames.append(("close", close_code))
        if attachment.queue.qsize() + len(frames) > attachment.queue.maxsize:
            while True:
                try:
                    attachment.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
        for frame in frames:
            try:
                attachment.queue.put_nowait(frame)
            except asyncio.QueueFull:
                # Only possible if the configured bound is < 2; the close
                # sentinel is the important one.
                logger.debug(
                    "Workspace terminal attachment queue full while closing"
                )

    def _finish_attachment(
        self,
        attachment: Attachment,
        *,
        final_frame: str | None,
        close_code: int = 1000,
    ) -> None:
        if attachment.closing:
            return
        attachment.closing = True
        self._enqueue_close(
            attachment, final_frame=final_frame, close_code=close_code
        )

    async def close_attachment(
        self,
        terminal: Terminal,
        attachment: Attachment,
        *,
        error_code: str | None = None,
        message: str | None = None,
        close_code: int = 1008,
    ) -> None:
        """Close just this socket (no terminal termination), optionally named.

        Used for protocol/input errors.  The terminal is retained for reattach
        (subject to the idle reaper), exactly like an unexpected disconnect.
        """

        await self._remove_attachment(terminal, attachment)
        if attachment.closing:
            return
        frame = None
        if error_code is not None:
            frame = _json(
                {
                    "type": "error",
                    "code": error_code,
                    **({"message": message} if message else {}),
                }
            )
        self._finish_attachment(
            attachment, final_frame=frame, close_code=close_code
        )

    def notify_error(
        self, attachment: Attachment, code: str, message: str | None = None
    ) -> None:
        """Send a non-fatal named error frame if the send queue has room."""

        frame = _json(
            {"type": "error", "code": code, **({"message": message} if message else {})}
        )
        try:
            attachment.queue.put_nowait(("text", frame))
        except asyncio.QueueFull:
            logger.debug(
                "Workspace terminal attachment queue full; dropping %s error", code
            )

    # ------------------------------------------------------------------
    # Input / resize / output
    # ------------------------------------------------------------------

    async def write_input(
        self, terminal: Terminal, attachment: Attachment, data: bytes
    ) -> str | None:
        """Forward decoded input bytes unchanged to the PTY.

        Returns ``None`` on success, or one of ``not_writer``, ``input_limit``
        or ``closed``.  Limits are per attachment; the newest attachment owns
        input.  Input bytes (Tab, Ctrl-C, escapes, partial UTF-8, bracketed
        paste) are passed to the PTY exactly as decoded.
        """

        now = time.monotonic()
        process = None
        async with terminal.lock:
            if terminal.status != "running":
                return "closed"
            if terminal.owner != attachment.id:
                return "not_writer"

            max_frame = max(
                int(settings.WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES), 0
            )
            if len(data) > max_frame:
                return "input_limit"
            max_second = max(
                int(settings.WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND), 0
            )
            if (
                attachment.window_start == 0.0
                or now - attachment.window_start >= 1.0
            ):
                attachment.window_start = now
                attachment.window_bytes = 0
            if attachment.window_bytes + len(data) > max_second:
                return "input_limit"
            attachment.window_bytes += len(data)

            process = terminal.process
            try:
                process.stdin.write(data)
            except Exception:  # noqa: BLE001 - channel already closed
                return "closed"
            terminal.last_activity = now

        drain = getattr(getattr(process, "stdin", None), "drain", None)
        if drain is not None:
            try:
                await asyncio.wait_for(
                    drain(), timeout=INPUT_DRAIN_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "Workspace terminal stdin drain timed out (terminal=%s)",
                    terminal.id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - channel closed
                return "closed"
        return None

    async def resize(self, terminal: Terminal, cols: Any, rows: Any) -> tuple[int, int]:
        cols, rows = clamp_size(cols, rows)
        process = None
        async with terminal.lock:
            if terminal.status != "running":
                return cols, rows
            terminal.cols = cols
            terminal.rows = rows
            terminal.last_activity = time.monotonic()
            process = terminal.process
        if process is not None:
            with suppress(Exception):
                process.change_terminal_size(cols, rows)
        return cols, rows

    async def _broadcast(self, terminal: Terminal, data: bytes) -> None:
        overflow: list[Attachment] = []
        async with terminal.lock:
            if terminal.status != "running":
                return
            terminal.last_activity = time.monotonic()
            max_bytes = max(
                int(settings.WORKSPACE_TERMINAL_REPLAY_BUFFER_MAX_BYTES), 0
            )
            if max_bytes:
                terminal.replay.extend(data)
                extra = len(terminal.replay) - max_bytes
                if extra > 0:
                    del terminal.replay[:extra]
            else:
                terminal.replay.clear()

            for attachment in list(terminal.attachments.values()):
                try:
                    attachment.queue.put_nowait(("bytes", data))
                except asyncio.QueueFull:
                    # Slow consumer: detach it now so no further output is
                    # queued, then tell it why and close it.
                    attachment.closing = True
                    attachment.removed = True
                    terminal.attachments.pop(attachment.id, None)
                    overflow.append(attachment)
            if terminal.owner not in terminal.attachments:
                terminal.owner = self._owner_for(terminal)
            if not terminal.attachments:
                terminal.last_activity = time.monotonic()

        for attachment in overflow:
            self._enqueue_close(
                attachment,
                final_frame=_json(
                    {
                        "type": "error",
                        "code": "slow_consumer",
                        "message": "The terminal output could not be delivered in time.",
                    }
                ),
                close_code=1008,
            )

    async def _pump_output(self, terminal: Terminal) -> None:
        reason = "exited"
        exit_code: int | None = None
        final_frame: str | None = None
        cancelled = False
        try:
            stdout = terminal.process.stdout
            while True:
                chunk = await stdout.read(OUTPUT_CHUNK_BYTES)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                await self._broadcast(terminal, chunk)
            # stdout EOF: wait for the channel to close so exit_status is set.
            with suppress(Exception):
                await terminal.process.wait()
            exit_code = _exit_code(terminal.process)
            if exit_code is None:
                exit_code = -1
            final_frame = _json({"type": "exit", "code": int(exit_code)})
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure while live
            code, message = workspace_ssh.map_ssh_exception(exc)
            mapped, _message = self._map_runtime_error(code, message)
            logger.warning(
                "Workspace terminal output pump failed (terminal=%s): %s",
                terminal.id,
                code,
            )
            reason = "error"
            final_frame = _json({"type": "error", "code": mapped})
        finally:
            if cancelled and terminal.status == "closed":
                # Another task (explicit close/idle/shutdown) is finalizing.
                return
            await self._finalize(
                terminal,
                reason=reason,
                exit_code=exit_code,
                final_frame=final_frame,
            )

    # ------------------------------------------------------------------
    # Termination / audit
    # ------------------------------------------------------------------

    async def _terminate(self, terminal: Terminal) -> bool:
        """Terminate the remote process tree and close its SSH connection.

        Returns True when a cleanup step failed; failures are logged and the
        close audit carries the code, so a broken teardown is not silent.
        """

        failed = False
        process = terminal.process
        ssh = terminal.ssh
        if process is not None:
            try:
                if _exit_code(process) is None:
                    process.terminate()
            except Exception:  # noqa: BLE001 - channel may already be gone
                logger.warning(
                    "Failed to terminate workspace terminal process (terminal=%s)",
                    terminal.id,
                    exc_info=True,
                )
                failed = True
            try:
                await asyncio.wait_for(
                    process.wait_closed(), timeout=TERMINATE_WAIT_SECONDS
                )
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:  # noqa: BLE001
                    failed = True
                with suppress(Exception):
                    process.close()
                try:
                    await asyncio.wait_for(
                        process.wait_closed(), timeout=TERMINATE_WAIT_SECONDS
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "Workspace terminal process did not close (terminal=%s)",
                        terminal.id,
                        exc_info=True,
                    )
                    failed = True
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed waiting for workspace terminal process (terminal=%s)",
                    terminal.id,
                    exc_info=True,
                )
                failed = True
            with suppress(Exception):
                process.close()
        if ssh is not None:
            try:
                ssh.close()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to close workspace terminal SSH connection (terminal=%s)",
                    terminal.id,
                    exc_info=True,
                )
                failed = True
            try:
                await asyncio.wait_for(
                    ssh.wait_closed(), timeout=SSH_CLOSE_WAIT_SECONDS
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Workspace terminal SSH connection did not close (terminal=%s)",
                    terminal.id,
                    exc_info=True,
                )
                failed = True
        return failed

    async def _finalize(
        self,
        terminal: Terminal,
        *,
        reason: str,
        exit_code: int | None = None,
        final_frame: str | None = None,
        close_code: int = 1000,
    ) -> None:
        """Idempotently end a terminal: detach sockets, kill SSH, audit."""

        async with terminal.lock:
            if terminal.status == "closed":
                return
            terminal.status = "closed"
            terminal.exit_code = exit_code
            terminal.close_reason = reason
            terminal.reaping = False
            attachments = list(terminal.attachments.values())
            terminal.attachments.clear()
            terminal.owner = None

        async with self._lock:
            if self._terminals.get(terminal.id) is terminal:
                self._terminals.pop(terminal.id, None)

        # An ordinary remote exit is already done (the PTY closed), so publish
        # its exit/error frame immediately.  Every terminating reason (explicit
        # close, idle reap, hub shutdown) kills the process tree and writes
        # the close audit first, then tells the sockets to close: a client
        # that observes the close is guaranteed the remote side is gone.
        early_notify = reason == "exited"
        if early_notify:
            for attachment in attachments:
                self._finish_attachment(
                    attachment, final_frame=final_frame, close_code=close_code
                )

        pump = terminal.output_task
        current = asyncio.current_task()
        if pump is not None and pump is not current and not pump.done():
            pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pump

        cleanup_failed = await self._terminate(terminal)

        if terminal.opened:
            try:
                await workspace_audit.record_terminal_close(
                    actor_user_id=terminal.user_id,
                    tenant_id=terminal.tenant_id,
                    session_id=terminal.session_id,
                    connection=terminal.connection,
                    terminal_id=terminal.id,
                    exit_code=exit_code,
                    duration_ms=max(
                        int((time.monotonic() - terminal.created) * 1000), 0
                    ),
                    reason=reason,
                    error_code=(
                        "terminal_cleanup_failed" if cleanup_failed else None
                    ),
                )
            except Exception:  # noqa: BLE001 - audit never breaks teardown
                logger.exception(
                    "Failed to audit workspace terminal close (terminal=%s)",
                    terminal.id,
                )

        if not early_notify:
            for attachment in attachments:
                self._finish_attachment(
                    attachment, final_frame=final_frame, close_code=close_code
                )

    async def close_terminal(
        self,
        terminal: Terminal,
        *,
        reason: str = "client_close",
        final_frame: str | None = None,
        close_code: int = 1000,
    ) -> None:
        await self._finalize(
            terminal,
            reason=reason,
            final_frame=final_frame,
            close_code=close_code,
        )

    # ------------------------------------------------------------------
    # Detach / idle reaper / shutdown
    # ------------------------------------------------------------------

    async def detach(self, terminal: Terminal, attachment: Attachment) -> None:
        """Detach one socket from a terminal without terminating it.

        If the attachment was already closing (exit frame / named error / slow
        consumer), let its sender flush and close the socket first.  Otherwise
        a plain client disconnect cancels the sender and closes the socket,
        while the terminal itself stays live for reattach.
        """

        await self._remove_attachment(terminal, attachment)
        sender = attachment.sender
        if attachment.closing:
            if sender is not None and not sender.done():
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(sender, timeout=DETACH_GRACE_SECONDS)
            if not attachment.done.is_set():
                with suppress(Exception):
                    await asyncio.wait_for(
                        attachment.websocket.close(code=1001),
                        timeout=SEND_TIMEOUT_SECONDS,
                    )
                attachment.done.set()
            return

        if sender is not None and not sender.done():
            sender.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await sender
        with suppress(Exception):
            await asyncio.wait_for(
                attachment.websocket.close(code=1000),
                timeout=SEND_TIMEOUT_SECONDS,
            )
        attachment.done.set()

    async def reap_idle(self) -> int:
        """Close terminals with no attachments and no recent activity."""

        idle = max(float(settings.WORKSPACE_TERMINAL_IDLE_SECONDS), 0.0)
        now = time.monotonic()
        candidates: list[Terminal] = []
        for terminal in list(self._terminals.values()):
            async with terminal.lock:
                if (
                    terminal.status == "running"
                    and not terminal.reaping
                    and not terminal.attachments
                    and now - terminal.last_activity >= idle
                ):
                    terminal.reaping = True
                    candidates.append(terminal)
        for terminal in candidates:
            try:
                await self._finalize(terminal, reason="idle")
            except Exception:  # noqa: BLE001 - one failure must not stop sweep
                logger.exception(
                    "Failed to reap workspace terminal %s", terminal.id
                )
        return len(candidates)

    def start_reaper(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        with suppress(RuntimeError):
            self._reaper_task = asyncio.create_task(
                self._reaper_loop(), name="workspace-terminal-reaper"
            )

    async def stop_reaper(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _reaper_loop(self) -> None:
        while True:
            interval = max(
                float(settings.WORKSPACE_TERMINAL_REAP_INTERVAL_SECONDS), 0.05
            )
            try:
                await asyncio.sleep(interval)
                await self.reap_idle()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never crash the reaper
                logger.exception("Workspace terminal idle sweep failed")

    async def close_all(self, *, reason: str = "shutdown") -> None:
        terminals = list(self._terminals.values())
        if not terminals:
            return
        await asyncio.gather(
            *(self._finalize(t, reason=reason) for t in terminals),
            return_exceptions=True,
        )

    async def shutdown(self) -> None:
        """Stop the reaper and terminate every live terminal (hub shutdown)."""

        await self.stop_reaper()
        await self.close_all(reason="shutdown")


#: Process-wide manager used by the WebSocket route and the app lifespan.
terminal_manager = TerminalManager()
#: Short alias for callers/tests that refer to the singleton as ``manager``.
manager = terminal_manager
