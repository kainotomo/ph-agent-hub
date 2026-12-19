# Credentials in a Remote Workspace — Decision Record (Issues #705, #712, #770)

**Status:** accepted · **Decided:** 2026-12-14 · **Issue:** [#705](https://github.com/kainotomo/ph-agent-hub/issues/705) · **Update:** [#712](https://github.com/kainotomo/ph-agent-hub/issues/712) · [#770](https://github.com/kainotomo/ph-agent-hub/issues/770)

This document records the decision the remote-workspace epic (#688) left open:
a command running inside a confined workspace has no credential to present, and
the failure it produces looks like a file-permission bug. It states what the
helper can reach, which options were considered, what was implemented, and
which operation must use which tool from now on. Issue #712 extends the
decision with GitHub branch, commit, tag and release delivery from the hub,
truthful delivery failures, and the helper's network confinement.

---

## 1. What the confined helper can reach

`phub-remote` installs the Landlock ruleset in
`remote/internal/sandbox/landlock.go` before any tool runs. It grants:

| Access | Paths |
|---|---|
| Read/write | the workspace root, the state dir and its tmp dir |
| Read-only | `/usr`, `/bin`, `/sbin`, `/lib`, `/lib64`, `/usr/local`, `/proc`, `/dev` |
| Read-only | a fixed `/etc` file list (`ld.so.cache`, `ld.so.conf`, `localtime`, `nsswitch.conf`, `passwd`, `group`, `hosts`, `resolv.conf`, `environment`, `profile`, `bash.bashrc`, `gitconfig`, `ca-certificates.conf`) and the dirs `/etc/ssl`, `/etc/ca-certificates`, `/etc/ld.so.conf.d`, `/etc/profile.d` |
| Read-only | under `$HOME` only `~/.local/bin`, `~/.config/git` and `~/.gitconfig` |

Network egress is denied by default as well. Under Landlock ABI 4 or newer the
ruleset denies TCP bind and connect; on ABI 10 or newer it denies UDP as well.
On kernels older than ABI 4 the ruleset is filesystem-only, and the helper
reports that (`network_note: "landlock ABI < 4; filesystem only"`) rather than
pretending network is confined. `--allow-network` opts out of the denial.
`/etc/resolv.conf` and `/etc/ssl` stay readable for local name resolution and
certificates, but readability is not egress. The helper records the effective
state as `network_denied` in its log and reports it to the hub, which in turn
tells the agent that network access is denied (see §5.2).

## 2. Symptom this fixes

| Command | Failure |
|---|---|
| `gh issue close …` | `failed to read configuration: open ~/.config/gh/config.yml: permission denied` |
| `git push` over SSH (when network is allowed) | no readable `~/.ssh` |
| `npm publish`, `aws`, `docker`, `gcloud` | the same class of failure |
| `git push`, `gh` over HTTPS/SSH | `ssh: connect to host github.com port 22: Permission denied`, or a connection error over HTTPS — the socket was denied, not the remote |
| `curl`, package installs, cloud CLIs | `curl: (7) Failed to connect …`, `network is unreachable`, name-resolution failure |

The error is a bare `Permission denied`: users read it as a `chmod` problem,
administrators read it as a bug. It is neither — the file is deliberately out of
reach.

A command that tries to open a network connection fails for a different,
equally deliberate reason: on Landlock ABI ≥ 4 the helper denies the socket
itself, so `git push`, `gh`, `curl` and package installs fail with a connection
error even when the network is healthy. Their results gain a trailing line when
the output matches a network-denial or connection pattern:

```
note: network access is denied in this workspace (Landlock confinement), so commands cannot reach a remote; repository delivery must use the hub tools or run outside the agent
```

`ssh: connect … Permission denied` here is not a missing SSH credential: no
command can reach the remote at all. Repository delivery belongs to the hub
tools (§5.1, §5.3) or to commands the user runs outside the agent.

## 3. Options considered

| Option | Verdict |
|---|---|
| **A.** Hub-injected, per-command credential | The general mechanism. **Not implemented yet** (see §4). |
| **B.** Pre-staged read-only credential dirs, opt-in per connection | **Refused.** See §6. |
| **C.** Remote-side git credential store | **Documented only**, on request. See §7. |
| **D.** Keep the shell credential-free and grow the hub tools | **Implemented** — this is the default answer. See §5. |

## 4. Option A — the general mechanism (accepted direction, not built)

> Issue #770 built the narrower form of this idea that needed no
> open question answered: a **per-credential opt-in** that lets the
> confined helper itself reach the network and `~/.ssh`.  It is
> recorded in §4A; the per-command injection described below is still
> the accepted general mechanism and is not built.

Reuse `workspace_connection_credentials` / `UserToolCredential` with
`EncryptedText`: the gate injects, for one `exec`/`run_start` invocation, a
credential such as `GITHUB_TOKEN` into that command's environment only — never
into the `0600` state file, redacted in audit and display (the gate already
redacts environment values). Revocation is instant and nothing long-lived is at
rest on the target.

Open questions that must be answered before this is built, and the reason it is
not part of this change:

- which commands may receive the injection (binary allowlist vs. approval
  class) — the same approval plumbing as #694 is the natural carrier;
- the TTL of an injected credential and what happens to a background run
  started with one;
- how to keep the value out of the model-visible surface: `env`, `printenv`
  and `/proc/self/environ` all expose the environment of the process the model
  itself controls.

Until those are answered, option D covers the operations users actually need.

## 4A. Trusted agent shell — the per-credential opt-in (Issue #770)

The escape hatch for the operations the REST path still cannot do
(`git push`, `git push origin --delete`, `--force-with-lease`, local
history and signatures) is a flag on the **credential**, set by the
person whose SSH key it is:

- `workspace_connection_credentials.trusted_agent_shell` (Boolean,
  default **false**).  The key holder turns it on in Account Settings
  (**Let the agent's shell use my SSH permissions**) through
  `PATCH /api/workspace/connections/{id}/credential/trusted-shell`;
  the change is audited as `workspace.credential_trusted_shell` and the
  connection card shows a **Trusted shell** tag while it is on.  It
  needs an existing credential (`422` otherwise), is refused for
  another user's connection (`404`), and is never a tenant default or
  an admin switch: the permission it grants is the key owner's own.
- It takes effect only when the session is at **`full` access** — not
  `ask`, `workspace` or `read_only`, and never in plan mode (which
  launches the helper read-only).  The connection's
  `max_session_access` ceiling still clamps the session first.
- It takes effect only with a remote helper **shipped by release 4.7.2
  or newer**.  The published helper reports its release tag as its
  version; release `4.7.1` published artifacts built before the flags
  existed, and the helper exits non-zero on an unknown flag, so `4.7.1`
  and earlier must not receive them.
  An older helper is launched confined and the meta records
  `trusted_shell: "unavailable"`; the turn never fails because of it.

What the launch changes (and nothing else): the helper is started with
`--allow-network --allow-credentials`.  `--allow-network` drops the
Landlock TCP/UDP denial; `--allow-credentials` adds three rules to the
filesystem ruleset — `~/.ssh` read-only, `~/.config/gh` read-only and
`~/.ssh/known_hosts` writable (so a first connection can be recorded).
Every other credential store (`~/.aws`, `~/.netrc`, …) stays out of
reach, the workspace root keeps its read/write (or read-only) boundary
and the SSH key material itself is still never written to the target.

Visibility and audit: a trusted launch writes one
`workspace.trusted_shell_launch` audit row (session, connection, access,
`trusted_shell: true`, `network_denied: false`), the workspace meta and
the approval/audit snapshots carry `trusted_shell`, and the
`## Remote Workspace Delivery` prompt block switches to a trusted
variant that names the working commands and still prefers the hub
tools for auditable writes.  A known caveat is documented for the user:
`git push` over SSH needs the host in `~/.ssh/known_hosts`
(connect once, or set `StrictHostKeyChecking accept-new` in
`~/.ssh/config`).

The right-rail terminal (`docs/workspace-terminal.md` §1) is unchanged:
it was never confined and remains a plain SSH PTY.

## 5. Option D — what is implemented

### 5.1 New GitHub tools (the default answer for GitHub)

Routine GitHub work no longer has to fall back to an authenticated shell. These
verbs were added to `backend/src/tools/github.py`, all bound by the existing
PAT and repository allowlist, and all returning `rate_limit_remaining`:

| Tool | Purpose |
|---|---|
| `get_issue` | read one issue or pull request: state, `state_reason`, body, labels, author, timestamps |
| `update_issue` | set `state` (`open`/`closed`), `title`, `body` or the complete `labels` list — only the fields you pass are sent |
| `list_commits` | recent commits on a branch (sha, first line, author, date, url) |
| `get_pull_request` | one pull request: mergeable state, head/base, additions/deletions, changed files, merged |
| `list_workflow_runs` | GitHub Actions runs, filterable by branch and status/conclusion |

Closing an issue, checking CI, reading a PR or listing commits is now a
tool call, not `gh` inside a workspace. GitLab is refused explicitly by these
verbs (`… via GitLab are not yet supported`) rather than failing obscurely.

Issue #712 adds the delivery family to the same tool, bound by the same PAT
and `allowed_repos` allowlist:

| Tool | Purpose |
|---|---|
| `get_repo_access` | delivery preflight: `can_deliver`, per-action `capabilities`, `hub_tools`, `blockers`, `warnings`, token source/scopes, repository default branch and permissions, branch/tag existence, `fallback_commands` and `fallback_note` |
| `create_branch` | create a branch through the GitHub API from a branch, tag or commit; an existing branch returns `created: false` with its SHA and is never force-updated |
| `commit_files` | one GitHub commit that writes or deletes multiple files on an existing branch through the Git Data API |
| `create_tag` | lightweight tag (empty `message`) or annotated tag (`message` supplied); an existing tag returns `created: false` and is never force-updated |
| `create_release` | release for an existing tag, or create the tag at `target`; an existing release returns `created: false` with its data |

Issue #770 adds:

| Tool | Purpose |
|---|---|
| `delete_branch` | delete a branch through `DELETE /git/refs/heads/…`; idempotent (`deleted: false`, `already_gone: true`), refuses the default branch (`protected_ref`), honours `expected_sha` (`head_mismatch`), and is listed in `get_repo_access.capabilities` |
| `wait_for_workflow_run` | poll a workflow run for at most 60 s and answer `completed` (with up to five `failed_jobs` on failure), `in_progress` (call again) or `not_found` |

`commit_files` also gained three things in Issue #770.  **Verification:** every
blob it creates is hashed locally as a git blob
(`sha1("blob <len>\\0" + data)`) and compared with the id GitHub returned; a
mismatch re-reads the blob and, if the content differs, aborts with
`error_kind="content_mismatch"` (`expected_sha`, `actual_sha`,
`expected_bytes`, `actual_bytes`, `stage="blob"`, `ref_updated: false`) before
any tree, commit or ref write; invalid base64 is refused before the first
request.  **In-place edits:** a `files` entry may be
`{"path", "edits": [{"old_string", "new_string", "replace_all"}],
"expected_blob_sha"}` instead of `content`/`delete` — the hub reads the file
from the branch (contents API, blob API above 1 MiB), applies the literal
edits in order and commits the result, so files too large to re-send (the
170 KB `CHANGELOG.md`, the 64 KB `docs/user-guide.md`) are editable through
the hub.  Failures are resolved before any blob is written: `path_not_found`,
`blob_mismatch`, `edit_too_large` (5 MiB cap), `edit_not_text`,
`edit_conflict` (anchor absent), `edit_ambiguous` (anchor occurs more than
once and `replace_all` is false).  An edit that leaves the file byte-identical
reports `action: "unchanged"` and all-unchanged means no commit
(`committed: false`).  **Authorship:** `author_name`/`author_email` and
`committer_name`/`committer_email` (both parts required) are sent to the Git
Data API; without them the commit is attributed to the token identity.

`add_issue_labels` now has real add/remove/replace semantics: `labels` alone is
additive (`POST`), `replace=True` replaces the whole list (`PUT`), `remove`
deletes named labels one by one and reports absent names in
`removed_missing` instead of failing; the final label list is re-read.

`create_pull_request` and `merge_pull_request` already existed and complete the
flow: `get_repo_access` → `create_branch` → `commit_files` →
`create_pull_request` → `merge_pull_request` → `create_tag` → `create_release`.

`commit_files(repo, branch, message, files, expected_head_sha="")` takes
`files` as `{path, content}` objects (optional `encoding: "utf-8"|"base64"` and
optional `mode: "100644"|"100755"`) or `{path, delete: true}`. It must be
applied to an existing branch; a missing branch is `ref_not_found`. One call
creates exactly one commit, attributed to the token's GitHub identity rather
than the local git author: local commit SHAs, signatures and multi-commit
history are **not** preserved. When exact local history matters, hand the user
the `fallback_commands` and let them run the commands outside the agent.
`create_branch`, `create_tag` and `create_release` are idempotent in the safe
direction — they report `created: false` with existing data and never
force-update. Every delivery failure carries `error_kind` (§5.3), and GitLab
refuses the new delivery verbs explicitly (`unsupported_provider`).

### 5.2 Confinement hint in the helper

Independently of the decision above, the helper now explains the failure it
already knows how to diagnose. When a command exits non-zero and its output
names a path that the ruleset keeps out of reach, the tool result gains one
trailing line:

```
note: path is outside the workspace root (Landlock confinement, not file permissions); credentials must be supplied by the hub
```

Rules (see `remote/internal/tools/confinement.go`):

- only on a non-zero exit, and only when the output says
  `permission denied` / `operation not permitted`;
- only when at least one named path (`~` is expanded, relative paths ignored)
  is outside the workspace root **and** outside the read-only locations listed
  in §1 — so `/usr/local/bin/x: permission denied` stays an ordinary OS
  permission problem and gets no note;
- at most one note per result, never duplicated if the line is already present;
- a note, never an error: the exit code, the output and the audit record are
  unchanged.

**Network hint (Issue #712).** When `NetworkDenied` is true, the helper's MCP
server instructions and the `exec`/`run_start` tool descriptions state that
network access is denied and that repository delivery belongs to the hub tools
or to commands outside the agent. When a command exits non-zero and its output
matches a network-denial or connection pattern — `permission denied` or
`operation not permitted` together with a connect/socket/network word,
`couldn't connect to server`, `failed to connect to`, `connection refused`,
`network is unreachable`, a temporary name-resolution failure or `no route to
host` — the result gains one trailing line:

```
note: network access is denied in this workspace (Landlock confinement), so commands cannot reach a remote; repository delivery must use the hub tools or run outside the agent
```

The same rules as the filesystem hint apply: only on a non-zero exit, at most
one note per result, and never duplicated if the line is already present. The
filesystem confinement note is checked first and takes precedence, so a result
gets at most one note. The note never replaces an error or changes the exit
code, output or audit record.

### 5.3 GitHub delivery preflight, errors and honest failure (Issue #712)

`get_repo_access(repo, branch="", base="", tag="")` is the delivery preflight.
Call it **once** before a delivery workflow (pushing a branch, opening or
merging a pull request, creating a tag or a release). It returns `can_deliver`,
`capabilities` per action, the `hub_tools` mapping, `blockers` (each with a
stable `code` and a message), `warnings`, `token` (`source` and `scopes` —
never the token value), `repository` (default branch and permissions), `refs`
(branch/tag existence), `fallback_commands`, `fallback_note` and a `summary`.

Issue #770 adds two codes for a GitHub App that is configured but fails:
`github_app_credentials_invalid` (bad key or app id, HTTP 401/4xx) and
`github_app_not_installed` (installation 404).  An App that is configured and
fails is a hard error, never a silent fallback to the tenant PAT.

Blocker codes include: `no_token`, `invalid_credentials`, `insufficient_permissions`,
`network_unreachable`, `timeout`, `repo_not_found_or_no_access`,
`no_push_permission`, `repository_archived`, `repo_not_allowed` and
`unsupported_provider`; a private repository with a classic token missing
`repo` also reports `token_missing_repo_scope`. `can_deliver` is true only when
every delivery capability is available.

When `can_deliver` is false the agent must tell the user once, plainly, which
step the hub cannot complete, repeat the exact `fallback_commands` returned,
and then stop probing with the shell or other read tools. `summary` says the
same thing, and `fallback_note` explains that the commands must run where
`git`/`gh` credentials exist. The fallback commands are, in order:

```
git push -u origin <branch>
gh pr create --repo <repo> --head <branch> --base <base> --fill
gh pr merge <PR-number> --repo <repo> --merge
git tag -a <tag> -m "<tag>" && git push origin <tag>
gh release create <tag> --repo <repo> --title <tag> --generate-notes
```

Delivery failures are truthful about their cause and carry `error_kind`:

| `error_kind` | Meaning |
|---|---|
| `no_credentials` | no tenant token and no connected per-user account |
| `invalid_credentials` | the token was rejected (HTTP 401) |
| `insufficient_permissions` | authenticated, but the token may not perform the action (HTTP 403) — not a missing branch or repository |
| `network_unreachable` | the hub could not reach GitHub |
| `timeout` | the GitHub request or the disambiguation probe timed out |
| `repo_not_found_or_no_access` | the repository does not exist or the token cannot see it |
| `ref_not_found` | a branch, ref, tag or commit is missing on the remote — often not pushed yet; an ambiguous 404 is probed and attributed instead of being reported as a repository error |
| `path_not_found` | the ref exists, but the file path is wrong |
| `unsupported_provider` | the tool's provider is GitLab, which does not support the delivery verbs |

Other delivery outcomes include `validation_error`, `repo_not_allowed`,
`tag_not_found`, `head_mismatch`, `non_fast_forward` and `upstream_error`.

`list_pull_requests` and `list_issues` now return `count`, `has_more` (when a
next page exists) and the filter fields (`state`, `per_page`). When the page is
empty they include a `note` saying the empty page is the API answer for that
filter at that moment, not proof the repository has no items; for pull requests
the note suggests trying `state='all'` or re-checking before concluding a PR is
missing. The agent must not turn an empty page into a claim that nothing
exists.

A session bound to a workspace connection receives a `## Remote Workspace
Delivery` system-prompt block (unbound sessions get none). It tells the agent
that the shell has no network or GitHub credentials, to call `get_repo_access`
once, use the hub tools when `can_deliver` is true, otherwise tell the user
once with `fallback_commands` and stop probing, and that `ref_not_found` means a
missing remote ref while `no_credentials`/`network_unreachable` mean the hub
itself cannot act.

## 6. Option B — why pre-staged credential dirs are refused

Appending a `credential_paths` list to the ruleset is the cheapest option and
the wrong one: read-only rules are not scoped to a command, an approval or an
audit entry. Adding `~/.ssh` or `~/.config/gh` means **every** command the
model runs — including one suggested by a prompt-injected file in the
repository (see the #703 discussion) — can read the private key and post it
anywhere, on a host with open egress. It also puts a long-lived secret at rest
on the target where the hub cannot revoke it.

## 7. Option C — `git push` over HTTPS, on request only

`~/.config/git` is already read-only for the helper, so a credential store
works today with zero hub change:

```bash
# on the workspace host, as the SSH user, outside the agent
git config --global credential.helper 'store --file=/home/<user>/.config/git/credentials'
```

This covers `git push`/`fetch` over HTTPS and nothing else, and it is still an
at-rest secret readable by every command the agent runs: adopt it only if you
accept that, and prefer a scoped deploy token over a personal one. It is not
implemented or automated by the hub, and no admin UI exposes it.

## 8. Capability map

The end-user version of this table lives in
[user-guide.md](user-guide.md#which-operation-uses-which-tool).

| Operation | Use |
|---|---|
| Close / reopen / relabel / retitle an issue | `update_issue` |
| Read an issue | `get_issue` |
| Read a pull request, check mergeability | `get_pull_request` |
| List commits on a branch | `list_commits` |
| Check CI status | `list_workflow_runs` |
| Comment, create an issue or PR, push a file | `comment_on_issue`, `create_issue`, `create_pull_request`, `create_or_update_file` |
| Merge a PR, add/remove/replace labels | `merge_pull_request`, `add_issue_labels` (`replace: true`, `remove`) |
| Delete a merged branch | `delete_branch` |
| Wait for a CI run to finish | `wait_for_workflow_run` (call again while `in_progress`) |
| Search code, read a file, list issues/PRs | `search_code`, `get_file_content`, `list_issues`, `list_pull_requests` |
| Edit the workspace itself (source, tests, docs) | the workspace tools: `exec`, `read_file`, `write_file`, `edit_file`, `delete_file`, `search`, `git_status`, `git_diff`, `run_start`/`run_output` |
| Check delivery capability and get fallback commands | `get_repo_access` (once, before a delivery workflow) |
| Create a branch on GitHub | `create_branch` |
| Commit multiple files, delete files or patch an existing file | `commit_files` (one API-authored commit; `edits` patches without re-sending, optional author/committer) |
| Create a tag | `create_tag` |
| Create a release | `create_release` after `create_tag`, or with `target` to create the tag |
| Push a branch, open and merge its PR | `create_branch`, `commit_files`, `create_pull_request`, `merge_pull_request`; call `get_repo_access` first |
| Commit / branch inside the workspace | `git` via `exec` — local commits and branches work; nothing can be pushed from the shell because it has neither network nor credentials |
| Preserve exact local commit history, signatures or authors | the returned `fallback_commands` (`git push`, `gh pr create`, `gh pr merge`, `git tag`/`git push`, `gh release create`) run outside the agent; `commit_files` cannot reproduce them |
| Publish to a registry, cloud CLI calls | **not supported** in a confined workspace (no network, no credentials); do it outside the agent until option A exists |
| `git push`, `--force-with-lease`, `gh` from the agent shell | only in the **trusted agent shell** (§4A): the credential owner's opt-in plus a `full`-access session and a helper from release 4.7.2 or newer |

## 9. What stays true

- No credential of any kind is stored at rest on the workspace host; neither
  the filesystem ruleset nor the network denial hands the helper one.
- The helper denies network access by default under Landlock ABI ≥ 4
  (`--allow-network` opts out), so no command can reach a remote host to
  deliver code; delivery is either a hub tool call or a command the user runs
  outside the agent.
- The helper's confinement is still fail-closed: if Landlock is unavailable the
  tools refuse to run (`landlock_unavailable`), and the note does not replace
  that named error.
- GitHub tools keep using the per-user credential, a GitHub App installation
  token or the tenant PAT (in that order) and the repository allowlist; a
  repository outside the allowlist is refused before any request is made.
- Confinement is the default.  The only way a helper runs with network or
  `~/.ssh` access is a credential whose owner turned on
  `trusted_agent_shell` (§4A), in a `full`-access session, with an
  auditable `workspace.trusted_shell_launch` row per launch.

## 10. Acceptance (issue #705)

| Criterion | Where |
|---|---|
| A decision recorded in `docs/` | this document |
| One mechanism implemented | §5.1 (GitHub tools) and §5.2 (the hint) |
| A capability map in the user guide | `docs/user-guide.md` → *Which operation uses which tool* |

## 11. Tests

- `backend/tests/test_github_tools.py` — registration of the new verbs, the
  happy paths, validation and allowlist refusals, and the GitLab
  `not yet supported` paths; for Issue #712, the delivery verbs,
  `get_repo_access` blockers and fallback commands, token redaction,
  `error_kind` classification (including `ref_not_found` versus
  `repo_not_found_or_no_access`), `commit_files` validation and
  `head_mismatch`, idempotent branch/tag/release creation, and the GitLab
  `unsupported_provider` errors; for Issue #770, blob verification
  (`content_mismatch`, refetch-equal, invalid base64), `delete_branch`
  (happy, `already_gone`, `expected_sha`, default branch, allowlist, GitLab,
  capability), `commit_files` `edits` (single, ordered, `replace_all`,
  `edit_conflict`, `edit_ambiguous`, `blob_mismatch`, `edit_not_text`,
  `edit_too_large`, no-op, mixed with `content`/`delete`, the blob-API
  fallback above 1 MiB), author/committer payloads, `wait_for_workflow_run`
  (`completed`, `failure` jobs, `in_progress`, `not_found`, allowlist, GitLab)
  and the label add/replace/remove paths.
- `backend/tests/test_github_app.py` — App credentials (all three keys,
  encrypted key), the RS256 JWT claims, mint + cache hit, 401/404/transport
  mapping, bad key, and token precedence user > App > PAT (a failing App is a
  hard error).
- `backend/tests/test_workspace_launch.py` — trusted-shell launch flags
  (`--allow-network --allow-credentials` only for an opted-in credential, a
  `full`-access session and a helper from 4.7.2), the stale-helper
  degradation (`4.7.0`/`4.7.1` reject the flags and launch confined),
  the meta state and the one audit row per trusted launch.
- `backend/tests/test_workspace_api.py` — the trusted-shell route: default
  off, persistence, the `workspace.credential_trusted_shell` audit rows, the
  missing-key 422 and the other-user 404.
- `remote/internal/sandbox/landlock_test.go` — `AllowCredentials` grants
  `~/.ssh` and `~/.config/gh` read-only plus a writable `known_hosts` and
  leaves `~/.aws` out of reach.
- `frontend/src/features/chat/components/FallbackCommands.test.tsx` and
  `frontend/src/features/workspace/terminal/runInTerminal.test.ts` — the
  fallback-command buttons and the terminal typing wiring.
- `backend/tests/test_session_context.py` — the `## Remote Workspace
  Delivery` block is present only when the session has a workspace connection,
  and mentions `get_repo_access`, `fallback_commands` and `ref_not_found`.
- `remote/internal/tools/confinement_test.go` — the note fires only for
  confined paths on a failed command, never for in-root or system paths, and
  never twice; the network note fires on network-denial/connection patterns,
  not on a plain permission denial, a successful command or a non-network
  failure, is suppressed when already present, is disabled when `NetworkDenied`
  is false, and yields to the filesystem note.

## 12. Follow-ups

- Option A: per-command credential injection, with the three open questions in
  §4 resolved and documented in this file before it ships.
- GitLab parity for the single-object reads and the delivery verbs added in
  §5.1.
