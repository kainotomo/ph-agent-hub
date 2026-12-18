# The Workspace Terminal — Decision Record (Issues #737, #738, #739)

**Status:** accepted · **Decided:** 2026-12-16 · **Issue:** [#737](https://github.com/kainotomo/ph-agent-hub/issues/737) · [#738](https://github.com/kainotomo/ph-agent-hub/issues/738) · [#739](https://github.com/kainotomo/ph-agent-hub/issues/739) · **Epic:** [#731](https://github.com/kainotomo/ph-agent-hub/issues/731)

The workspace right rail gives a session bound to a remote workspace an
interactive **Terminal** tab. This document records the decision behind it:
the privilege model, who may open one, its limits and audit trail, the
transport, and what is deliberately out of scope. It is a decision record,
not a tutorial; the user-facing description is
[user-guide.md](user-guide.md#workspace-right-rail).

---

## 1. The terminal is a plain SSH PTY session

A workspace terminal is a **plain SSH PTY session on the session's workspace
connection**. The hub connects with the caller's own SSH key and the
connection's pinned host key (the same `workspace_ssh.connect_for_helper`
path the file API uses), requests a TTY, and runs the remote shell named by
`$SHELL` (else `/bin/sh`) after `cd`-ing to the session's workspace
directory. The shell is interactive and its terminal type is
`xterm-256color`.

The terminal is **not run through `phub-remote`**. There is no helper, **no
Landlock ruleset and no network denial**. The shell therefore has the SSH
user's full permissions: `git push`, package installs, and anything else that
user could do in their own SSH client work. The credential restrictions and
network denial in
[workspace-credentials.md](workspace-credentials.md) describe the agent's
tools; they do not apply to this shell.

The session's workspace path is the **starting directory only**. The hub does
not chroot the shell or restrict paths, and the user may `cd` anywhere the
SSH user can reach. The terminal and the agent are independent sessions: a
`cd` in the terminal does not move the agent's working directory, and the
agent's activity does not move the terminal.

## 2. Who may open one, and the limits

Only the authenticated **owner of the chat session** can open a terminal on
it. The owner must be able to access the session's workspace connection (a
shared connection is visible to everyone in the tenant), the connection must
be enabled, and the caller must have their **own** SSH key for it: a shared
connection still uses each user's own credential, so one user's key is never
used for another user's terminal. These checks run before any SSH connection
is attempted: a missing or foreign session answers `not_found`, an unbound
session `no_workspace`, a disabled connection `connection_disabled`, and a
missing key `credential_missing`. Demo tenants answer `demo_not_allowed`;
demo/guest tokens are not accepted as a user JWT and answer `unauthorized`.

The limits and bounds (all settings in `backend/src/core/config.py`):

| Bound | Setting | Default |
|---|---|---|
| Live terminals per chat session | `WORKSPACE_TERMINAL_MAX_PER_SESSION` | 8 |
| Live terminals per user (all sessions) | `WORKSPACE_TERMINAL_MAX_PER_USER` | 32 |
| One input frame | `WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES` | 64 KiB |
| Input per attachment per second | `WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND` | 1 MiB |
| Replay buffer per terminal | `WORKSPACE_TERMINAL_REPLAY_BUFFER_MAX_BYTES` | 1 MiB |
| Outbound queue per attachment | `WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS` | 64 frames |
| PTY width / height | `WORKSPACE_TERMINAL_MAX_COLS` / `WORKSPACE_TERMINAL_MAX_ROWS` | 500 / 200 |
| Idle window for a detached terminal | `WORKSPACE_TERMINAL_IDLE_SECONDS` | 7200 s (2 h) |
| Reaper sweep interval | `WORKSPACE_TERMINAL_REAP_INTERVAL_SECONDS` | 60 s |

Over the per-session or per-user cap a new allocation is refused with
`terminal_limit`; reattaching to an already-live terminal does not consume
another slot. An input frame or one-second input window over its ceiling is
closed with `input_limit` and nothing is forwarded to the PTY. PTY dimensions
are clamped to the maximum, never refused. The replay buffer keeps the newest
bytes and drops the oldest past its cap. A consumer whose bounded queue
overflows is told `slow_consumer` and disconnected instead of being buffered
without bound; a send that does not complete within 30 seconds is treated the
same way.

The idle reaper closes only **detached** terminals that have had no activity
for the idle window: a terminal with an attached client is never reaped,
however quiet it is. Explicit close, a remote process exit, the idle reaper
and hub shutdown all terminate the PTY process tree and SSH connection (a
teardown failure is logged and recorded on the close audit row as
`terminal_cleanup_failed`). The manager is stopped and closed as part of app
shutdown.

## 3. Audit

Every terminal open writes one `workspace.terminal_open` row and every close
writes one `workspace.terminal_close` row to the existing workspace audit log
(`backend/src/services/workspace_audit.py`). The rows carry the tenant, the
acting user, the session, the connection snapshot and the terminal id; a
close row also carries the exit code, duration and reason. The
open row records the initial PTY size and result. Close reasons are `exited`
(remote process ended), `client_close` (explicit close), `idle` (reaper) and
`shutdown` (hub shutdown); an audit row is attempted even when teardown
failed.

The terminal audit rows **never** contain typed command text or terminal
output — the PTY is the user's own shell, not a model action, and the audit
records lifecycle only.

## 4. The agent's shell is unchanged

Nothing here changes the sibling decision in
[workspace-credentials.md](workspace-credentials.md), which still holds for
the *agent*. The workspace tools (`exec`, `run_start`, `read_file`,
`write_file`, …) still run through `phub-remote` under the Landlock ruleset,
with network denied by default and no credential store in reach; GitHub
delivery still belongs to the hub tools or to the fallback commands run
outside the agent. The terminal is the **user's** own shell in the browser,
not a tool the model can call: its commands are not run by the agent, are
not approval-gated by the workspace gate, and are not in the audit log.

## 5. Transport and routing

### 5.1 One WebSocket route, JWT from `?token=`

The browser connects to `GET /api/workspace/sessions/{session_id}/terminal`
(WebSocket). A browser WebSocket cannot set an `Authorization` header, so the
user JWT arrives in `?token=<token>`; a non-browser client may also send
`Authorization: Bearer <token>`. The token must be a user JWT: demo/guest
tokens are rejected (`unauthorized`, close 4401) and a demo tenant is refused
(`demo_not_allowed`, close 4403). Session ownership, the workspace binding,
the enabled connection and the caller's credential are all resolved before
any SSH work; a missing or foreign session is `not_found` (close 4404).

Server to client frames are raw PTY output as **binary** frames and JSON
control frames `ready` (`terminal_id`, `cols`, `rows`), `exit` (`code`) and
`error` (`code`, optional `message`). Client to server frames are JSON
`input` (base64 of the raw bytes), `resize` (`cols`, `rows`) and `close`.
Malformed JSON, invalid base64, non-integer sizes or unknown control frames
answer `bad_frame` and close the socket. Input from an attachment that does
not own input answers the non-fatal `not_writer` and is not forwarded.

Every failure is a named code in the `error` frame, never raw transport text:
session/workspace (`unauthorized`, `demo_not_allowed`, `not_found`,
`invalid_terminal`, `no_workspace`, `connection_disabled`,
`credential_missing`), SSH/PTY (`host_key_mismatch`, `host_key_unpinned`,
`invalid_host_key_fingerprint`, `auth_failed`, `host_unreachable`,
`ssh_unavailable`, `pty_unavailable`), allocation (`terminal_not_found`,
`terminal_limit`) and protocol/limits (`bad_frame`, `input_limit`,
`slow_consumer`, `not_writer`, `internal_error`). The browser UI maps these
to plain wording; it does not display server transport diagnostics.

### 5.2 Identity, create vs reattach, replay

A terminal is addressed by a UUID. A request may supply `terminal_id` and
`create` in the query string (plus optional `cols`/`rows`). A valid supplied
`terminal_id` without `create=true` is **reattach-only**: a live terminal with
that id for the same session and user is attached, while an unknown or
foreign id answers `terminal_not_found` and never allocates. With
`create=true` the supplied id is used for allocation and is idempotent for a
live terminal owned by the same session and user. A malformed id answers
`invalid_terminal`. The browser mints the UUID before allocation, so a
reloaded page reconnects to the saved id without create and can discover that
the terminal is gone instead of silently allocating a replacement.

A terminal is retained when its last socket disconnects, so reattach works
after a reload or network blip. Each terminal keeps a bounded output replay
buffer; on attach the server queues `ready` and the replay snapshot before
live output. Multiple sockets may attach to one terminal: the newest
attachment owns input, older attachments still receive output but their input
is refused with `not_writer`.

### 5.3 Close vs detach

An unexpected socket disconnect **detaches** it and retains the terminal (the
idle clock starts when the last client leaves); it does not end the shell.
The explicit `{"type":"close"}` control frame terminates the process tree and
SSH connection and records the close with reason `client_close`. A remote
process exit ends the terminal with reason `exited` and sends the `exit`
frame with its code. The idle reaper (`idle`) and hub shutdown (`shutdown`)
terminate it as described in §2. In the UI, closing a tab sends `close`;
collapsing the rail or switching tabs only detaches the pane and leaves the
process alive. The Terminal tab's `tabpanel` never scrolls: it hands the whole
box to the terminal (`bodyLayout: "fill"`, Issue #766), so new output scrolls
inside xterm's own scrollback and the prompt line stays visible. A pane with no
measurable box (a hidden tab, a collapsed rail) is never fitted and sends no
`resize`; the owed fit is applied as soon as the box is measurable again.

### 5.4 Nginx and production routing

The development nginx (`infrastructure/nginx.conf`) needs a dedicated regex
location for `/api/workspace/sessions/[^/]+/terminal` **before** the generic
`/api/` block: the generic block sends `Connection ''` (correct for SSE, wrong
for a WebSocket upgrade) and has a 600 s read timeout. The dedicated location
uses HTTP/1.1 with `Upgrade`/`Connection "upgrade"`, buffering and cache off,
and 7200 s read/send timeouts to cover the 2 h idle window. Production routes
the API through Traefik, which already forwards HTTP/1.1 WebSockets; no
Traefik change is required for the terminal.

## 6. What is deliberately out of scope

- Split panes or floating panes in the rail — one pane, tabs only.
- Editing or creating files from the rail — preview is read-only.
- File watching or live auto-refresh — refresh on demand.
- Excel/Office preview or a native "open in app" action — the preview stops
  at code, Markdown, text, image and PDF.
- A browser (HTTP iframe) tab.
- A subagent conversation as a tab.
- Landlock confinement, an admin switch, or any confinement badge for the
  terminal.
- A shell picker — the shell is the SSH user's `$SHELL` (else `/bin/sh`).

## 7. Tests

- `backend/tests/test_workspace_terminal.py` — auth/ownership and other
  pre-SSH refusals, pinned-host-key + caller-key connection, named SSH/PTY
  failures, the full ready/input/output/resize/exit protocol, control
  characters and split UTF-8, close vs detach/retain/replay, caps, the idle
  reaper (detached only), input limits, slow consumer, audit without command
  text, and an opt-in real-SSH end-to-end test.
- `frontend/src/features/workspace/terminal/TerminalTab.test.tsx` — the tab's
  pre-allocation UUID and `create=1`, input encoding, ordered replay, resize,
  exit code, reload reattach without create, unavailable/New terminal,
  close frame, named errors and Retry, `terminal_limit`, `not_writer`/Take
  control, and rail-collapse survival; plus the fill `tabpanel`
  (non-scrolling, `display: none` while inactive), the no-percentage body, the
  zero-box fit guard (no fit, no `resize` until the box is measurable) and the
  500 × 200 dimension clamp (Issue #766).
- `frontend/src/features/workspace/rail/WorkspaceRail.test.tsx` — the per-tab
  body layout policy: a `bodyLayout: "fill"` tab gets a hidden-overflow flex
  panel, an inactive kept-alive fill panel is not laid out, and the default
  tabs and the start page keep the scrolling panel.
