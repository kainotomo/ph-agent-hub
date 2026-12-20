# phub-remote — remote workspace helper (Issue #693)

`phub-remote` is the first-party execution plane for a PH Agent Hub remote
workspace. It is one static Linux binary, launched **only** as
`ssh <host> -- phub-remote mcp`; it has no listener, no daemon, no service
unit and needs no root.

This walking skeleton is the validation gate for epic #688. It proves the five
must criteria before the rest of the epic commits to the design. The hub
enables the execution plane by default; set
`WORKSPACE_REMOTE_EXECUTION_ENABLED=false` to disable it.

## Bootstrap decision

The helper is always installed for the remote SSH user, never for the hub and
never as root.  It is published as a checksummed Linux release artifact and the
hub installs and updates it automatically (Issue #697):

- The backend image is built with `PHUB_REMOTE_VERSION=<tag>`, which downloads
  `phub-remote-linux-{amd64,arm64}`, verifies them against `SHA256SUMS` and
  keeps them plus `VERSION` in `/opt/phub-remote`
  (`WORKSPACE_HELPER_ARTIFACT_DIR`).
- On the first workspace use of a connection (and on the "Test" action) the hub
  probes `phub-remote --version`; when the build is missing or stale it uploads
  the matching artifact over the existing SSH session, runs
  `phub-remote install` and re-verifies.  See `docs/remote-workspaces.md` §10.1.
- Manual installation still works: `remote/scripts/install.sh` downloads
  `phub-remote-linux-<arch>` and `SHA256SUMS`, verifies the checksum, then runs
  `phub-remote install`.
- `phub-remote install` copies the running binary to `~/.local/bin` (or
  `--prefix`) atomically and writes a `0600` receipt under
  `~/.local/state/ph-agent-hub/install.json` (the hub compares that receipt's
  `sha256` with its artifact before declaring the remote current).
- `phub-remote uninstall` removes only the receipt-matching binary;
  `--purge-state` also removes the helper state directory (opt-in), and
  `--force` allows removing a binary whose checksum changed.
- The hub image only gains `openssh-client`.  CI publishes `SHA256SUMS`,
  `VERSION` plus GitHub build-provenance attestation; a project signing key
  (e.g. minisign) is a follow-up, not part of this gate.

## Build and test

```bash
cd remote
make build          # CGO_ENABLED=0 static binary at bin/phub-remote
make test           # go test ./...
make race           # go test -race ./...
make vet
make e2e            # SSH/stdio gate tests (require env; skip otherwise)
make dist           # linux/amd64 + linux/arm64 + SHA256SUMS + VERSION
```

`VERSION` is what the hub compares `--version` against before it decides whether
a remote helper needs installing or replacing (Issue #697); keep it next to the
artifacts when you serve them from a local directory.

Go 1.27+ is required (`os.Root` and the MCP Go SDK).  No Go runtime is needed
on the remote machine.

## CLI

```
phub-remote mcp --root <abs> --connection-id <id> [flags]
phub-remote install [--prefix ~/.local/bin] [--add-to-path]
phub-remote uninstall [--purge-state] [--force]
phub-remote --version
```

`mcp` flags:

| Flag | Meaning |
|---|---|
| `--root` | Absolute connection root; required |
| `--connection-id` | Opaque connection id; required |
| `--state-key` | Per-connection/user state key (the hub passes a hash); default `default` |
| `--state-dir` | State directory; default `~/.local/state/ph-agent-hub` (or `XDG_STATE_HOME`) |
| `--hub-protocol` | Hub capability; default `phub-remote/3` |
| `--run-id` | Authoritative chat run id; approval tokens are bound to it |
| `--approval-pubkey` | Base64 Ed25519 public key used to verify approval tokens |
| `--review-mode` | File-change review: `off`, `destructive` (default) or `always` |
| `--allow-network` | Skip the Landlock network deny (default denies on ABI ≥4) |
| `--max-cpu-seconds`, `--max-file-size-mb`, `--max-open-files`, `--max-processes`, `--max-address-space-mb` | Best-effort child rlimits |
| `--debug` | Debug logging to stderr |

`--version` prints `phub-remote <semver>` on the first line, then the protocol
and detected Landlock ABI. The hub's connection probe reads the first line.

## MCP protocol

- stdio, newline-delimited JSON-RPC through the official Go SDK.
- `initialize` returns `serverInfo={name:"phub-remote",version}` and
  capabilities `tools` plus the `phub-remote/3` extension/experimental entry
  (`protocol`, `landlock_abi`, `network_denied`, `state_persistent`, `tools`).
- The capability extension also reports `policy_version`, `approval` and
`audit` (see below).  The first request may be `initialize` (MCP ≤2025-11-25 clients, including
  the hub's Python client) or `server/discover` (2026-07-28 clients). Any other
  first method is refused with `invalid_request`.
- An unknown `--hub-protocol` is refused before the MCP session starts with
  JSON-RPC `-32010 unsupported_hub_protocol` (exit code 3).
- Progress uses `notifications/progress` when the client supplies a token;
  cancellation is the request context (the Go SDK converts
  `notifications/cancelled`), and `run_cancel` covers work that outlives the
  request.

## Tools

Paths in file/search/git tools are **relative to the root**. Absolute paths and
`..` are refused before any filesystem call; symlinks are refused by
`RESOLVE_NO_SYMLINKS` at open time.

| Tool | Purpose |
|---|---|
| `exec` | Shell command; combined stdout/stderr, exit code, persistent cwd/env |
| `read_file` | UTF-8 text with line offset/limit and the full-file `sha256` |
| `write_file` | Atomic write; overwrite requires `expected_sha256` (CAS) |
| `edit_file` | Unique literal replacement; requires `expected_sha256` |
| `delete_file` | Atomic delete; requires `expected_sha256` |
| `apply_plan` | Internal: apply one reviewed plan after approval (hidden from the model) |
| `search` | RE2 line search under a relative directory, bounded results; a file path is refused with `not_a_directory` (Issue #780) |
| `git_status` | `git status --porcelain=v1` in the root (read-only) |
| `git_diff` | `git diff` (or `--cached`) in the root (read-only) |
| `run_start` | Background command; returns `handle`, `pid`, `pgid` |
| `run_output` | Offset-based output read with optional wait |
| `run_cancel` | Kill the run's process group and return the terminal status |
| `state_reset` | Clear cwd/env back to the root |

`exec` defaults to a 60 s timeout (max 600 s). For work beyond the hub's 180 s
MCP request timeout use `run_start`/`run_output`. A run started in the
background uses `context.Background()` with its own timeout, so returning
`run_start` does not cancel it. Closing stdin (SSH channel close), SIGTERM or
SIGHUP kills every run's process group.

### Approval tokens and destructive-command policy

`exec` and `run_start` are policy-checked **before** a process is spawned.
The versioned `destructive_shell/v1` rule set covers `rm`, `mv`, `shred`,
`truncate`, `dd`, `mkfs*`, `fdisk`, `parted`, `mount`, `umount`, `kill`
(not `kill -0`), `pkill`, `killall`, `sudo`, `su`, `doas`, `pkexec`,
`chmod`, `chown`, `chgrp`, `setfacl`, `git push|reset --hard|clean`,
`find -delete`, package installs and network commands (`curl`, `wget`, `nc`,
`ssh`, `scp`, `sftp`, `rsync`, `ftp`, `telnet`).  A matched command requires
an `approval_token` argument (hidden from the advertised schema, hub-injected
only) carrying a short-lived Ed25519 token bound to the connection, run, tool
and canonical command hash.  Missing → `approval_required`; bad signature →
`approval_token_invalid`; wrong binding → `approval_token_mismatch`; expiry →
`approval_token_expired`; reuse → `approval_token_replayed`;
`--approval-pubkey`/`--run-id` absent → `approval_unavailable`.  A matched
command longer than 4096 characters is refused with
`approval_command_too_long`; nothing runs.

The canonical hash is SHA-256 over compact JSON
`{"tool","command","cwd","env":[[k,v]...sorted],"timeout_seconds"}` with HTML
escaping disabled — byte-for-byte compatible with the Python hub.

Each `exec`/`run_start` and file mutation (including `apply_plan`) also appends a local `0600` JSONL audit
line (`audit-<state-key>.log` under the state directory, rotated at 5 MiB):
timestamp, connection, run, tool, command (capped), cwd, exit code, duration,
cancelled/timed-out, result, approval status and token id.  No environment
values or output body are written.

### Reviewed file changes (Issue #695)

File mutations are compare-and-swap. `read_file` returns the full-file
`sha256`; `write_file` requires it to overwrite an existing file, and
`edit_file`/`delete_file` always require it. A missing, stale or malformed
hash is refused with `stale_patch` before anything is written. Creates use
`RENAME_NOREPLACE`, so a file that appears between read and write is never
clobbered. Every successful mutation returns a bounded unified diff in a
```diff fence plus before/after hashes and line counts.

With `--review-mode destructive` (the default), overwrites, edits and deletes
do not write: the helper stores the exact proposed operation in a `0600` plan
file under `<state-dir>/plans-<state-key>/` (30-minute TTL, pruned) and returns
`approval_required` with `kind=write`, `plan_id`, `plan_sha256`,
`expected_sha256`, path/operation, the diff and its counts. `always` also
reviews creates; `off` applies directly (still CAS-checked). The hub shows the
diff and, on approval, calls the hidden `apply_plan` tool with a token bound to
`(run, connection, plan_id, plan_sha256, expected_sha256)`. Applying re-loads
the plan, verifies its hash, re-checks the file against the pre-image hash,
then writes through the same atomic path. Rejection writes nothing and the
plan expires; a changed pre-image returns `stale_patch`; a missing, expired or
corrupt plan returns `plan_missing`/`plan_expired`/`plan_corrupt`.

`apply_plan` is not exposed to the model. Binaries are treated as
`review_unavailable` (no reviewable diff), and files above 64 MiB cannot
produce a pre-image hash (`hash_unavailable`).

Tool errors are `CallToolResult{isError:true}` with a one-line JSON
`{"code":...,"message":...}`; command exit codes are normal results with
`exit_code`. Named codes include:

`path_traversal`, `absolute_path_not_allowed`, `symlink_not_allowed`,
`path_not_found`, `path_not_allowed`, `path_permission_denied`,
`not_a_regular_file`, `not_a_text_file`, `content_too_large`,
`cwd_unavailable`, `root_unavailable`, `landlock_unavailable`,
`landlock_abi_too_low`, `unsupported_hub_protocol`, `invalid_initialize`,
`exec_failed`, `process_start_failed`, `timeout`, `cancelled`, `run_not_found`,
`approval_required`, `approval_unavailable`, `approval_command_too_long`,
`approval_token_invalid`, `approval_token_expired`,
`approval_token_mismatch`, `approval_token_replayed`,
`stale_patch`, `edit_noop`, `edit_not_found`, `edit_not_unique`,
`review_unavailable`, `plan_missing`, `plan_expired`, `plan_corrupt`,
`plan_error`, `hash_unavailable`,
`too_many_runs`, `state_error`, `git_unavailable`, `install_permission_denied`,
`install_receipt_mismatch`.

## Confinement

Before any tool runs, the helper applies a Landlock ruleset:

- **RW:** the connection root, the state directory and its tmp directory.
- **RO/exec:** existing `/usr`, `/bin`, `/sbin`, `/lib`, `/lib64`,
  `/usr/local`; `$HOME/.local/bin`, `$HOME/.gitconfig`, `$HOME/.config/git`.
- **RO:** minimal `/etc` files/dirs (`ld.so*`, passwd/group, hosts,
  resolv.conf, nsswitch.conf, ssl, ca-certificates, gitconfig, profile*,
  environment), `/proc`, `/dev`.
- **RW files:** `/dev/null`, `/dev/zero`, `/dev/urandom`, `/dev/random`.
- **Network:** TCP bind/connect denied on ABI ≥4 (UDP as well on ABI ≥10);
  `--allow-network` opts out. Below ABI 4 the helper reports
  `network: not_restricted` in the capability.

The highest Landlock ABI supported by the kernel is used for path rules, with a
floor of ABI 1 (Linux 5.13). If Landlock cannot be applied, the helper keeps
serving MCP but **every tool returns `landlock_unavailable`**; there is no
string-check fallback. The helper also sets `PR_SET_NO_NEW_PRIVS` via the
Landlock library.

File tools additionally open every path with
`openat2(RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS)` from an `O_PATH` root fd;
directory creation and atomic renames use dirfd-relative `mkdirat`/`renameat`.
This refuses `../`, absolute paths, symlink components and symlink/TOCTOU
swaps at open time rather than relying on string checks.

## Exec and state

Each command runs under `/bin/sh -c` with a wrapper that applies best-effort
`ulimit -t/-f/-n/-u/-v`, changes to the stored/validated cwd, runs
`eval "$PHUB_COMMAND"` and on exit writes `pwd` + `env -0` to a private fd.
The helper parses that dump and saves only user-exported variables:

- `~/.local/state/ph-agent-hub/state-<key>.json`, mode `0600`, directory
  `0700`; atomic write + `flock`.
- Reserved names (`PHUB_*`, `SSH_*`, `HOME`, `PATH` handling, `PWD`, …) and
  secret-looking names (`*secret*`, `*token*`, `*passw*`, `*api_key*`, …) are
  not persisted. State is capped at 128 vars / 32 KiB per value / 64 KiB.
- A corrupt, oversized or root-escaping state is reset to the root.
- `run_start`/`run_output` output is kept in a 4 MiB ring with absolute
  offsets; evicted bytes are flagged with `dropped`.
- `state_reset` clears cwd/env.

The wrapper's EXIT trap is bypassed by a command that uses `exec`; in that case
no state is captured (documented, not an error).

## Limitations (walking skeleton)

- `search` and `git` are minimal read-only tools.  Reviewed edits (protocol
  `/3`) are implemented; a change journal / "revert run" remains a follow-up,
  and git is the recommended multi-file review/undo path.
- cgroup v2 delegation is not implemented; rlimits are best-effort and the
  remote OS is the backstop.
- No PTY/interactive applications; no Windows build; no multiple roots.
- Shared SSH accounts still share the remote filesystem; cwd/env state is
  isolated per hub user via `--state-key`.
- The hub's `audit_logs` row is authoritative; the helper's local `0600` JSONL
  log is defence in depth.

## Validation gate

See `docs/remote-workspaces-gate.md` for the rerunnable five-must checklist and
`remote/scripts/gate.sh`, which builds the helper, runs the Go suite, starts a
disposable Ubuntu 24.04 target, and records the transcript. The gate result
(five musts, kernel/Landlock ABI, limitations) is posted on issue #693.
