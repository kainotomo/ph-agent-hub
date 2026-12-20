# Remote workspace validation gate (Issue #693)

This is the **gate** for epic #688. The walking skeleton must prove the five
must criteria on a disposable Linux machine before the rest of the epic commits
to the design. The gate result (pass/fail per must, kernel/Landlock ABI,
limitations) is attached to issue #693.

The hub enables `WORKSPACE_REMOTE_EXECUTION_ENABLED` by default. The gate does
not change the configured value; set it to `false` to disable the execution
plane. The gate tests themselves only set it in-process.

## What the gate proves

| Must | Proof | Automated by |
|---|---|---|
| 1 exec + file + search + git | Call each implemented tool | `remote/e2e` `TestStdioMusts` / `TestSSHMusts`; `backend/tests/test_workspace_e2e.py` |
| 2 remote-side confinement | `../`, absolute, symlink, TOCTOU swap refused; `exec` outside the root denied by Landlock | `internal/safefs` escape suite; `internal/sandbox` subprocess test; e2e escape cases |
| 3 stream, exit, cancel, long-running | Progress, exit code, `sleep 300` cancelled with no PTY and PID gone, >180 s run through `run_start`/`run_output` | `internal/execx`, `internal/runs`, `TestLongRunning`, e2e |
| 4 persistent cwd + env | Reconnect and compare `pwd` + exported var; `state_reset` clears | `internal/execx`/`internal/state`; `TestSSHMusts` reconnect |
| 5 SSH-only, no listener/daemon/root | Install/uninstall as non-root `dev`; no new listening socket; no service | `remote/scripts/gate.sh` |
| approval + audit (#694) | `exec rm` is refused without a token, executes once with a correctly bound token, replay is rejected; local audit line is `0600` | `remote/e2e` `TestApprovalStdio`; `internal/tools`, `internal/approval`, `internal/audit` |
| reviewed file changes (#695) | overwrite pauses with a diff and leaves the file unchanged; `apply_plan` writes exactly once; replay/stale plans are refused; `write_file` CAS refuses an unread/changed file | `remote/e2e` `TestReviewStdio`; `internal/tools` `TestReviewPauseAndApply`/`TestReviewStalePlan`; backend `test_workspace_gate.py` |
| end-to-end | MCP handshake through the hub's `MCPStdioTool` and one tool call from a bound session | `backend/tests/test_workspace_e2e.py` |

## Sub-agents and the gate (Issue #706)

A delegated child runs as a stream inside the parent's run and cannot pause
(`pauses_allowed=false` on its workspace run context).

**Issue #757 — depth does not widen the gate.** A delegation tree deeper than
one level re-resolves `workspace_grant` against the same parent access at every
hop, and `resolve_child_grant` is idempotent for `off`/`write`/`full`, so a
grandchild is never wider than its parent: a `read_only` session, an `ask`
session's `inherit` and a plan-mode run (installed as `read_only`) resolve to
`off` at depth 2 exactly as at depth 1. Every child shares the root run's
`TreeBudget` and its deadline, and the gate's audit rows still carry the root
run id and the session user.  A tree can be bounded globally with
`SUBAGENT_MAX_DEPTH`, per persona with `max_depth`, and in total child runs per
turn with `SUBAGENT_MAX_CHILD_RUNS` (see `docs/admin-guide.md` §7.4).

**Issue #730 — the grant inherits the session level by default (Issue #752 —
shell included at `workspace` access).** The persona's
`workspace_grant` defaults to `inherit` and is resolved to `off`/`write`/`full`
against the session's effective access (`workspace_gate.resolve_child_grant`)
*before* the child's tool pool is built: `full` resolves to `full`,
`workspace` to `full`, `ask` and `read_only` to `off`.

**Issue #778 — the session level is a ceiling, not a hint.** A child gets the
parent session's *unattended* authority (`workspace_gate.unattended_grant`:
`workspace`/`full` → `full`, `ask`/`read_only` → `off`) and an explicit
`off`/`write`/`full` on the persona can only **narrow** it, never exceed it.
At `ask` that means every persona grant resolves to `off`: the root turn pauses
for a human, and a child stream can never pause, so neither side executes
unattended. The root turn's own `session_access` auto-approval is decided by
the same table and **no longer checks `pauses_allowed`**, so a
Goal/autopilot or workflow run at `workspace`/`full` access auto-approves a
gated command exactly as its delegated child does. The pool filter,
the child's capability instructions and the executed grant all
use that one resolved value, so the child never holds a tool every call of
which the gate would refuse.  The child shares the parent's helper, Landlock
root and session folder, so a `workspace` session's shell is still confined to
the session folder — the grant never widens what the kernel allows.

The gate resolves a child's gated call in one of three ways:

- **Covered by the persona's `workspace_grant`** — the helper's
  `approval_required` is resolved in-process: the hub creates the
  `chat_run_approvals` row, approves it as the session user, mints a
  single-use token bound to the run id and command hash, and executes the
  action once through the same audit/settlement core as a human-approved
  resume. The child receives the tool result and continues.
- **Not covered** (for example `exec` under `workspace_grant: "write"`) — the
  gate refuses with `approval_outside_grant`, audits the refusal and returns
  the named error as a tool result. The pool filter already withholds tools
  the grant cannot use.
- **No grant** (`off`) — the child gets read-only workspace tools; a gated
  call is refused with `approval_unavailable` and audited.

**Named refusals reach the model (Issue #779).** The helper answers a refusal as an
MCP `isError` result carrying `{"error": {"code", "message"}}`; MAF converts that
into a `ToolExecutionException` and would render it as the opaque
`Error: Function failed.`.  `workspace_gate.install_workspace_gate` therefore also
installs an error surface (`install_error_surface`) around **every** model-visible
workspace tool, gated or not, which converts that exception back into the gate's own
grammar: `Error: <code> - <sentence>` plus a `. <hint>` sentence for codes in
`WORKSPACE_ERROR_HINTS` (`not_a_directory`, `path_not_found`, `stale_patch`, …).  An
unparsable payload is named `tool_error`, and a `UserInputRequiredException` or
`CancelledError` still propagates.  `prepare_resume` uses the same text for a
non-`approval_required` helper failure.

No `chat_approval_required` SSE event is emitted for child actions; they
appear in the child's nested timeline and the workspace audit log. The
helper's confinement, root checks, `expected_sha256` CAS and single-use token
checks are unchanged.

## Run the gate

Prerequisites: Go 1.27+, Docker (or an existing disposable SSH target), `ssh`,
`ssh-keygen`, `ssh-keyscan`, and `remote/dist/` writable.

```bash
cd remote
./scripts/gate.sh                 # fresh Ubuntu 24.04 container on 127.0.0.1:2222
./scripts/gate.sh --fast          # skip the >180 s handle proof
```

The script writes `remote/dist/gate-transcript-<timestamp>.txt` (gitignored).
It prints the environment, installs the helper as the non-root `dev` user,
runs the Go suite, the stdio and SSH e2e tests, uninstall/reinstall, and the
listener/daemon checks.

For a standalone VM:

```bash
PHUB_E2E_SSH_TARGET=dev@vm.example.com \
PHUB_E2E_SSH_PORT=22 \
PHUB_E2E_SSH_KEY=$HOME/.ssh/gate-key \
PHUB_E2E_KNOWN_HOSTS=$PWD/known_hosts \
PHUB_E2E_ROOT=/home/dev/workspace \
./scripts/gate.sh
```

The target must be disposable: the script writes the helper, its state and
test files there. The private key never appears in the transcript.

## Backend end-to-end proof

The hub proof runs against the dev stack's `ssh-target` (or any target with
the helper installed and the key authorized):

```bash
cd infrastructure
./workspace-test.sh up
cd ../remote
CGO_ENABLED=0 go build -o dist/phub-remote-linux-amd64 ./cmd/phub-remote
docker cp dist/phub-remote-linux-amd64 phagent-hub-ssh-target-1:/tmp/phub-remote
docker exec -u dev phagent-hub-ssh-target-1 sh -c \
  'chmod 0755 /tmp/phub-remote && /tmp/phub-remote install --prefix ~/.local/bin'
cd ..
docker cp infrastructure/ssh-test/keys/id_ed25519 phagent-hub-backend-1:/tmp/e2e_key
docker compose -f infrastructure/docker-compose.yml build backend
docker compose -f infrastructure/docker-compose.yml up -d backend
docker exec \
  -e PHUB_E2E_WORKSPACE_HOST=ssh-target \
  -e PHUB_E2E_PRIVATE_KEY_FILE=/tmp/e2e_key \
  -e PHUB_E2E_WORKSPACE_ROOT=/workspace \
  -w /app phagent-hub-backend-1 \
  python -m pytest tests/test_workspace_e2e.py -m e2e -v
```

The manual `docker cp` / `phub-remote install` steps above are optional now:
the hub installs its pinned helper automatically on the first Test or workspace
call (Issue #697). The gate keeps the explicit install/uninstall proof because
the helper's own bootstrap is a must criterion.

Expected: one workspace `MCPStdioTool`, `workspace_exec` in its functions,
`pwd`/`write_file`/`read_file`/`git_status` calls succeed, and the temp key
directory is removed after cleanup.

## Transcript template

Paste the following into the issue comment (redact the SSH key):

```
Gate target: <Ubuntu 24.04 VM | Ubuntu 24.04 container on <kernel>> 
Kernel: <uname -r>
Landlock ABI: <n>
Helper: phub-remote <version> (phub-remote/3)
Approval: PASS/FAIL  evidence: <without-token refusal, token execution, replay rejection>
Review: PASS/FAIL  evidence: <pause diff, apply exactly once, replay, stale_patch>
Hub commit: <sha>

Must 1 — exec/file/search/git: PASS/FAIL  evidence: <commands/results>
Must 2 — remote confinement:   PASS/FAIL  evidence: <escape suite + cat outside>
Must 3 — stream/cancel/long:   PASS/FAIL  evidence: <tty/exit/run_cancel/PID/sleep 181>
Must 4 — cwd/env persistence:  PASS/FAIL  evidence: <reconnect pwd/var/reset>
Must 5 — SSH-only/no root:     PASS/FAIL  evidence: <install/uninstall id/ss/ps>
End-to-end — hub MCPStdioTool: PASS/FAIL  evidence: <pytest test name/result>

Limitations: <cgroup v2 not delegated; search/git minimal; no revert-run journal yet;
Windows deferred; network deny default; shared SSH account ...>
Production flag: WORKSPACE_REMOTE_EXECUTION_ENABLED=<configured value>
```

Write the result to `remote/dist/gate-result.md` (gitignored) and post it:

```bash
gh issue comment 693 --body-file remote/dist/gate-result.md
```

`gate.sh` writes the transcript (`remote/dist/gate-transcript-*.txt`); the
gate result file is the short pass/fail summary composed from it.

## Notes and failure modes

- A target without Landlock (or with an ABI the helper cannot use) makes every
  tool return `landlock_unavailable`/`landlock_abi_too_low`; that is a gate
  failure, not a silent pass.
- The network deny is applied only on ABI ≥4; record `network_denied` from the
  helper capability (or the transcript) if the kernel is older.
- The `exec` outside-root denial is a Landlock proof (not a parse of shell
  syntax): a file the OS would allow must be unreadable inside `exec`.
- The TOCTOU test lives in `internal/safefs` and races a symlink swap; it must
  never return outside content.
- `run_start` handles are per helper process; a reconnect drops running
  handles, while the cwd/env state file survives. Record that in limitations.
- The backend e2e creates test rows inside the test transaction and writes
  `e2e_backend.txt` under `/workspace`; it removes the file before closing.
