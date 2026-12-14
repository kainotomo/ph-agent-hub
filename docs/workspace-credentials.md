# Credentials in a Remote Workspace — Decision Record (Issue #705)

**Status:** accepted · **Decided:** 2026-12-14 · **Issue:** [#705](https://github.com/kainotomo/ph-agent-hub/issues/705)

This document records the decision the remote-workspace epic (#688) left open:
a command running inside a confined workspace has no credential to present, and
the failure it produces looks like a file-permission bug. It states what the
helper can reach, which options were considered, what was implemented, and
which operation must use which tool from now on.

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

Network egress is permitted (`/etc/resolv.conf` and `/etc/ssl` are readable), so
a command *can* reach `github.com` — it simply has nothing to authenticate
with.

## 2. Symptom this fixes

| Command | Failure |
|---|---|
| `gh issue close …` | `failed to read configuration: open ~/.config/gh/config.yml: permission denied` |
| `git push` over SSH | no readable `~/.ssh` |
| `npm publish`, `aws`, `docker`, `gcloud` | the same class of failure |

The error is a bare `Permission denied`: users read it as a `chmod` problem,
administrators read it as a bug. It is neither — the file is deliberately out of
reach.

## 3. Options considered

| Option | Verdict |
|---|---|
| **A.** Hub-injected, per-command credential | The general mechanism. **Not implemented yet** (see §4). |
| **B.** Pre-staged read-only credential dirs, opt-in per connection | **Refused.** See §6. |
| **C.** Remote-side git credential store | **Documented only**, on request. See §7. |
| **D.** Keep the shell credential-free and grow the hub tools | **Implemented** — this is the default answer. See §5. |

## 4. Option A — the general mechanism (accepted direction, not built)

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
| Merge a PR, add labels | `merge_pull_request`, `add_issue_labels` |
| Search code, read a file, list issues/PRs | `search_code`, `get_file_content`, `list_issues`, `list_pull_requests` |
| Edit the workspace itself (source, tests, docs) | the workspace tools: `exec`, `read_file`, `write_file`, `edit_file`, `delete_file`, `search`, `git_status`, `git_diff`, `run_start`/`run_output` |
| Commit / branch / push inside the workspace | `git` via `exec` — local commits and branches work; a push needs credentials (option A, or §7) |
| Publish to a registry, cloud CLI calls | **not supported** in a confined workspace; do it outside the agent until option A exists |

## 9. What stays true

- No credential of any kind is stored at rest on the workspace host by this
  change, and the ruleset is unchanged.
- The helper's confinement is still fail-closed: if Landlock is unavailable the
  tools refuse to run (`landlock_unavailable`), and the note does not replace
  that named error.
- GitHub tools keep using the tenant PAT and the repository allowlist; a
  repository outside the allowlist is refused before any request is made.

## 10. Acceptance (issue #705)

| Criterion | Where |
|---|---|
| A decision recorded in `docs/` | this document |
| One mechanism implemented | §5.1 (GitHub tools) and §5.2 (the hint) |
| A capability map in the user guide | `docs/user-guide.md` → *Which operation uses which tool* |

## 11. Tests

- `backend/tests/test_github_tools.py` — registration of the new verbs, the
  happy paths, validation and allowlist refusals, and the GitLab
  `not yet supported` paths.
- `remote/internal/tools/confinement_test.go` — the note fires only for
  confined paths on a failed command, never for in-root or system paths, and
  never twice.

## 12. Follow-ups

- Option A: per-command credential injection, with the three open questions in
  §4 resolved and documented in this file before it ships.
- GitLab parity for the single-object reads added in §5.1.
