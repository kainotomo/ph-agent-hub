# Changelog

All notable changes to PH Agent Hub are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

## [4.11.3] — 2026-12-26

### Fixed

- **The browser worker now honours `BROWSER_SESSION_TTL_SECONDS` /
  `BROWSER_SNAPSHOT_MAX_CHARS` from `env_file` (Issue #801).**  Compose
  interpolation reads the shell env and the project `.env` only — never
  `env_file` — so on any host without the `infrastructure/.env → env` symlink
  (a fresh clone, a CI checkout) the `SESSION_TTL_SECONDS` /
  `SNAPSHOT_MAX_CHARS` lines in the `browser-worker` service pinned the literal
  defaults and the documented knobs moved only the hub side.  The worker's
  `_env_int` now accepts aliases and the documented `BROWSER_*` name wins, with
  the suffix-less name kept as a fallback; both compose files drop the two
  interpolated lines (`MAX_SESSIONS: "8"` stays).  The worker logs its
  effective `ttl` / `snapshot_max_chars` / `max_sessions` at startup, and the
  `browser_worker` unit tests now run in the PR backend gate.
  `docs/browser-tool.md` and `browser_worker/README.md` describe the new
  resolution.

## [4.11.2] — 2026-12-26

### Fixed

- **The composer's desktop Stop button is announced as "Stop", not "stop Stop"
  (Issue #808).**  `StopOutlined` renders its own `aria-label`, which the
  accessible-name computation concatenated with the button text — the same
  defect #803 fixed on the send button.  The glyph is now `aria-hidden="true"`.
  The same pass marks the other composer glyphs decorative and gives the
  icon-only ones a label: the attach button reads "Attach files" (was
  "paper-clip"), the edit-mode cancel and plan-ready dismiss buttons read
  "Cancel edit" / "Dismiss" (were "close"), and "Use as goal" no longer
  prefixes "robot".  Two new tests assert the Stop name in mobile and desktop
  mode.

## [4.11.1] — 2026-12-26

### Fixed

- **The frontend test suite is green again, so the PR gate no longer needs a
  carve-out (Issue #803).**  Three vitest failures that pre-dated the CI work
  are repaired and the matching `--exclude` flags are gone from
  `.github/workflows/pr-frontend.yml`:
  - `ChatWindow.test.tsx` (send button) — the Ant Design send/edit/autopilot
    glyphs carried their own `aria-label`, which the accessible-name
    computation concatenated with the button text, so the desktop send button
    was named `send Send`.  The icons are now `aria-hidden="true"`; the
    button's name is `Send` again.
  - `useWorkspaceMentions.test.tsx` (caret) — the harness's detached textarea
    never received the draft, and jsdom clamps `setSelectionRange` to
    `value.length`, so the caret could only be reported as 0.  The harness now
    mirrors the value write React performs for the real controlled textarea.
  - `EnvironmentSettings.test.tsx` (partial save) — the module mock forwarded
    TanStack Query's second `mutationFn` argument (the client context) to the
    spy; it now mirrors the real single-argument `updateSettings(payload)`.
- `.github/CONTRIBUTING.md` drops the note about the three excluded files.

## [4.11.0] — 2026-12-26

### Added

- **Pull requests are type-checked and tested automatically (Issue #802).**
  `.github/workflows/ci.yml` is `workflow_dispatch`-only, so nothing checked a
  pull request before it was merged — which is how 4.10.0 and 4.10.1 shipped a
  frontend image that `tsc` rejects.  Two new path-filtered workflows close
  that gap; a docs-only PR still triggers nothing:
  - **PR Frontend** (`.github/workflows/pr-frontend.yml`) — `npm ci` →
    `tsc --noEmit` → vitest → `vite build`, on any PR that touches
    `frontend/**` or the workflow itself.
  - **PR Backend** (`.github/workflows/pr-backend.yml`) — a five-file,
    service-free pytest subset (`test_browser_interactive`, `test_url_safety`,
    `test_tools_integration`, `test_settings_registry`, `test_build_info`) on
    any PR that touches `backend/**`, `browser_worker/**` or the workflow.

  The full manual pipeline in `ci.yml` is unchanged.
- **Three vitest files are excluded from the PR Frontend gate for now
  (Issue #803)** — `useWorkspaceMentions.test.tsx`, `ChatWindow.test.tsx` and
  `EnvironmentSettings.test.tsx` already fail on `main` (974 passed / 3
  failed).  Each `--exclude` flag is deleted in the commit that repairs its
  file.
- **`.github/CONTRIBUTING.md` now describes the real triggers** — it claimed
  CI "runs on every pull request" (it does not) and that the frontend has no
  test framework (it has vitest).

## [4.10.2] — 2026-12-25

### Fixed

- **The frontend image builds again (Issue #783).**  4.10.1 shipped a
  `ToolForm.tsx` that `tsc` rejects: `browserConfigFields()` declared its
  parameter as `Record<string, unknown> | undefined` while `ToolData.config` is
  `Record<string, unknown> | null`, so both call sites (the edit path and the
  duplicate path) failed with `error TS2345: Argument of type
  'Record<string, unknown> | null' is not assignable to parameter of type
  'Record<string, unknown> | undefined'` and `frontend/Dockerfile.prod`'s
  `npm run build` (`tsc && vite build`) aborted the frontend image build.  The
  parameter now accepts `null` as well — the body already coalesced it with
  `(config || {})`.  Verified with the real toolchain: `tsc --noEmit` reproduced
  the error before the fix and is clean after, `npm run build` completes, and
  `vitest run` reports 974 passed with the same three pre-existing, unrelated
  failures as on 4.10.1.

## [4.10.1] — 2026-12-25

Deployment follow-up for the interactive browser tool (Issue #783).

### Fixed

- **The production stack carries the browser worker (Issue #783).**
  `infrastructure/docker-compose.prod.yml` ships the `browser-worker` service
  (image `${BROWSER_WORKER_IMAGE:-phalouvas/ph-agent-hub-browser-worker}`,
  attached only to a compose-created `phagent-browser-net`, no published port,
  `read_only` + tmpfs, `shm_size: 512m`), and the backend joins that network to
  reach it.  The worker's `SESSION_TTL_SECONDS` / `SNAPSHOT_MAX_CHARS` now
  interpolate `BROWSER_SESSION_TTL_SECONDS` / `BROWSER_SNAPSHOT_MAX_CHARS`, so
  one env value drives both services; `MAX_SESSIONS` stays the worker's own
  per-instance cap.  `docs/deployment.md` §4.2 documents the two required env
  keys (`BROWSER_WORKER_URL`, `BROWSER_WORKER_TOKEN`) and the post-deploy
  health check, and `infrastructure/env.example` lists `BROWSER_WORKER_IMAGE`.
  `infrastructure/build.sh` keeps its executable bit.

## [4.10.0] — 2026-12-25

Interactive browser tool (Issue #783).

### Added

- **The browser tool can now interact with a page, not just read it (Issue #783).**
  `config.mode = "interactive"` adds 13 session-scoped verbs to the existing
  `browser` tool type — `browser_navigate`, `browser_snapshot`, `browser_click`,
  `browser_type`, `browser_select`, `browser_press`, `browser_scroll`,
  `browser_wait_for`, `browser_back`, `browser_screenshot`, `browser_tabs_list`,
  `browser_tab_select`, `browser_close`.  `browser_snapshot` hands the model
  stable element refs (`e1…eN`) instead of asking it to invent CSS selectors, and
  the page state survives across the turns of one chat session (idle TTL, default
  300 s).  The default mode, `read_only`, is byte-for-byte the previous tool: the
  three original verbs, unchanged, first in the returned list.
- **New `browser_worker/` service** — FastAPI + Playwright, owning the stateful
  headless-Chromium contexts.  It is attached only to its own `browser-net`
  Docker network (no route to mariadb, redis or minio) and protected by a shared
  bearer token.  Added to both compose files and to `infrastructure/build.sh`
  (`phalouvas/ph-agent-hub-browser-worker`).
- **New settings** — `BROWSER_WORKER_URL`, `BROWSER_WORKER_TOKEN` (secret),
  `BROWSER_SESSION_TTL_SECONDS`, `BROWSER_MAX_SESSIONS_PER_TENANT`,
  `BROWSER_MAX_ACTIONS_PER_RUN`, `BROWSER_SNAPSHOT_MAX_CHARS`, all registered in
  the settings registry (so they appear in `/admin/settings`,
  `docs/configuration.md` and `infrastructure/env.example`).
- **Structured browser config in the admin tool form** — mode, allowed domains,
  action budget, session TTL and snapshot cap, plus `docs/browser-tool.md`
  describing the verbs, the config and the security model.

### Security

- **The URL guard now resolves DNS and checks every address (Issue #783).**
  `backend/src/tools/_url_safety.py` replaces the old string-prefix host check:
  it rejects any resolved address that is private, loopback, link-local,
  reserved, multicast, unspecified or non-global — which closes DNS rebinding and
  `nip.io`-style names, and covers IPv6-mapped IPv4.  The browser worker mirrors
  the rule in its `context.route` handler, so redirects, subresources and
  `fetch()` from page JS are blocked too, not only the first URL.
- **The interactive verbs only run in a live chat turn.**  Every one of them
  refuses with `interactive_unavailable` in a temporary session, a delegated
  child, an unattended run (autopilot, scheduled task, embed widget, demo) or a
  read-only / plan run — the same condition the workspace approval gate uses.
  Each run also has an action budget (`max_actions_per_run`, default 30), and
  mutating verbs write an audit row.
- **No real-Chrome / browser-extension bridge** — that is a deliberate non-goal;
  authenticated content stays with the connected-account tools.

### Fixed

- **The browser worker survives a Chromium crash (Issue #783).**  Verified on a
  live dev stack: the worker image installed Chromium but no `fontconfig` and no
  fonts, so the renderer died the moment it first laid out a page and
  `POST /sessions` answered an unhandled HTTP 500 (`TargetClosedError:
  Browser.new_context: Target page, context or browser has been closed`) — for
  the rest of the process's life, because the dead `self._browser` was cached.
  The image now installs `fontconfig`, `fonts-liberation` and
  `fonts-dejavu-core` and puts Chromium at `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`
  (outside the production container's read-only tmpfs).  Independently, the
  worker now checks `browser.is_connected()`: a dead browser is dropped together
  with its sessions and relaunched on the next call, a crash mid-verb becomes a
  structured 503 `browser_crashed` (the hub keeps that code instead of
  flattening it into `browser_worker_unavailable`), and a rejected request body
  (HTTP 422) is reported as `invalid_request`.
- **An interactive browser action no longer breaks the chat turn's
  transaction (Issue #783).**  The audit row was written on the turn's own DB
  session with `target_id = "{tenant_id}:{session_id}"` — 73 characters against
  an `audit_logs.target_id CHAR(36)` column.  MySQL rejected the insert with
  `DataError (1406, "Data too long for column 'target_id'")`, and because
  `write_audit_log()` commits the session it is handed, the failed flush left
  the whole turn needing `Session.rollback()`: every `browser_navigate` died
  with *"This Session's transaction has been rolled back due to a previous
  exception during flush"*.  The row now goes through its own short-lived
  session (like the workspace audit writer) and `target_id` is the 36-character
  chat session id, with the tenant and session id carried in the payload.
## [4.9.0] — 2026-12-24

Image input for vision-capable models (Issue #791).

### Added

- **An attached image now reaches the model (Issue #791)** — a chat turn can send
  JPEG/PNG/GIF/WebP attachments to a model that can actually see them.  The new
  `src/agents/vision.py` owns the decision and the wire format: the image rides the
  current user message as a `Content` data part, which the OpenAI-compatible client
  turns into `{"type": "image_url", "image_url": {"url": "data:image/...;base64,..."}}`
  — the exact body the live DeepSeek endpoint accepted while answering "Red" for a
  red PNG and "Green" for a green one.  Images of the last
  `VISION_REPLAY_IMAGE_TURNS` (default 1) replayed user turns are re-attached, so a
  follow-up question can still refer to the picture.
- **`models.supports_vision`** (boolean, default false) — the capability is a column,
  not a provider string, and the gate is fail-closed.  Migration
  `f5b6c7d8e9a1` adds it and backfills the DeepSeek vision names
  (`deepseek-flash`, `deepseek-v4-flash`, `deepseek-v4-flash-vision-exp`); every other
  row stays text-only until an administrator ticks **Accepts images (vision)** in the
  model form (also shown as a **Vision** column in the model list and exposed on the
  admin and user model APIs).
- **Two settings** (category *File uploads*): `VISION_MAX_IMAGES_PER_TURN` (8) and
  `VISION_REPLAY_IMAGE_TURNS` (1).

### Changed

- **The image refusal is now a capability check** — `_inject_file_content` no longer
  refuses images because `provider == "deepseek"`; it asks
  `vision.guard_image_attachments()`, which the runner, the widget and the demo also
  call, so no entry point can bypass it.  The user-facing sentence and the
  `code: image_attachment_unsupported` are unchanged, and a model whose row is
  missing still refuses (a PNG sent to `deepseek-v4-pro` answered HTTP 200 with the
  image silently dropped — 22 prompt tokens against 201 on Flash — so only the flag
  admits an image).
- **New 422 codes**: `image_format_unsupported` (SVG/BMP/TIFF/AVIF),
  `image_limit_exceeded`, `image_unavailable` (no attachment could be read),
  `image_attachment_not_supported_in_mode` (Autopilot, background tasks and workflow
  skills receive a synthetic string, so the image would be dropped).  An image that
  is too large (>16 MiB each, >24 MiB per request) or unreadable is skipped with a
  `warning` SSE event instead of failing the turn.
- **Auto-routing keeps a vision turn on a vision model** — candidates are filtered to
  `supports_vision` when the message carries an image; with no such model the turn
  answers the normal 422 instead of routing to a text-only one.
- **The prompt estimate counts the images** — each attached image adds its documented
  ceiling of 1024 input tokens to the context planner's estimate (current turn and
  replayed turns), so summarization and the hard input limit see them.

### Known gap

- The chat transcript still does not render an attached image in the message bubble
  (the frontend has no image content part); the attachment is visible in the composer
  and in the session Files tab.  Images are still not OCR'd or indexed for RAG.

## [4.8.4] — 2026-12-24

Test-suite health release: the 22 pre-existing failures (Issue #794) and the slow,
lock-contended full run (Issue #796). No schema change — the alembic head stays
`i4j5k6l7m8n9`.

### Fixed

- **22 backend tests were red on a clean tree (Issue #794)** — three unrelated causes.
  `TestCredentials::test_public_metadata_only` still asserted a four-key set after
  `workspace_service.set_credential()` gained `trusted_agent_shell` (#770); the set stays
  **exact**, so an accidentally exposed private field still fails. `TestGoalSkillPromptTail`
  asserted the word `task_complete` never appears, while plan mode's own sentence says *"do not
  call `task_complete`"* — the contract is that the call form is not **advertised**
  (`task_complete(summary=` absent). The two log assertions (reasoning-only round, SEC
  User-Agent warning) failed only in a full run: `src/db/migrations/env.py` called
  `logging.config.fileConfig(...)`, whose default `disable_existing_loggers=True` set every
  `src.*` logger to disabled, and `tests/test_migrations.py` sorts before both. `env.py` now
  passes `disable_existing_loggers=False`, and a new migration test pins it. Finally
  `tests/test_release_path.py` and `tests/test_settings_registry.py` failed whenever the
  repository root was not mounted (the dev container binds `backend/` alone, so `parents[2]`
  resolved to `/`): they now walk up to the directory holding `.github` and `infrastructure`
  (`tests/_repo_paths.py`) and **skip explicitly**, naming the missing mount.
- `test_workspace_api::test_trusted_shell_toggle_is_persisted_and_audited` compared the two
  audit rows in insertion order, but the query has no `ORDER BY` and `audit_logs.id` is a
  random UUID; it now compares the multiset.
- `upload_service.create_upload` handed a freshly created `AsyncSession` to a fire-and-forget
  RAG indexing task that never closed it, leaking one pooled connection per upload with
  extracted text (`SAWarning: ... non-checked-in connection`).
  `_index_upload_in_background` owns and closes its own session, mirroring
  `runner._schedule_message_embedding` (#634).

### Changed

- **The full backend suite no longer stalls on InnoDB locks (Issue #796)** —
  `tests/test_tools_finance.py::test_filing_text_http_timeout` slept a literal 31 s to simulate
  an edgartools timeout and now raises `TimeoutError` immediately. The five streaming tests in
  `tests/test_chat_api.py` let the endpoint spawn `_run_agent_background`, which opens its own
  `AsyncSessionLocal()` and blocked on the `db_session` fixture's open transaction until
  `innodb_lock_wait_timeout` (50 s, twice — the ~96 s `test_send_message_streaming`); they now
  use the new `inert_run_background` fixture, which keeps the request contract and does the
  teardown without touching the database.
- **The suite can run against a dedicated database.** Export `TEST_DATABASE_URL` and
  `tests/conftest.py` points `DATABASE_URL` at it before the app imports, prints the database
  in use at session start, and lets the session-end cleanup run (it was always skipped on the
  dev database, so committed test rows leaked permanently). Unset: behaviour unchanged (CI).
- `innodb_lock_wait_timeout` is capped at **10 s** (`SET SESSION`, no privilege needed) on
  every connection the test app opens, so a leaked open transaction fails loudly instead of
  stalling for a minute.
- A new autouse fixture reports any test that leaves a pooled DB connection checked out
  (`PH_TEST_LEAK_GUARD=fail` asserts instead of reporting) and cancels pending background
  tasks at teardown.
- `.github/CONTRIBUTING.md` documents the dedicated test database and the fast loop.

## [4.8.3] — 2026-12-23

### Fixed

- **Every "Response ready" notification appeared twice (Issue #793)** — a finished chat run was
  reported by two independent writers: the server's unattended catch-up
  (`services/run_notifications.py`, called from the run's teardown in `api/chat.py`) and the
  browser's `POST /api/notifications/run-finished`.  The duplicate check compared the newest
  record's `created_at` with the `started_at` the client sent, and answered "not recorded" when
  that timestamp was missing — which it was on the polling path: `GET /chat/runs` omitted
  `started_at` from its `finished` entries, and the optimistic local run carried no start time
  either.  `notifications` now has a run-scoped `dedupe_key` (`chat_run:<run_id>`) with a unique
  index on `(user_id, dedupe_key)` (new migration `i4j5k6l7m8n9`), the insert in
  `services/notification_service.create_notification` is idempotent inside a savepoint, and both
  writers pass the run id.  `GET /chat/runs` now carries `started_at` on `finished` entries and
  the client forwards `run_id`.
- **Notification timestamps were two hours old for a UTC+2 user (Issue #793)** — MariaDB
  returns `DATETIME` columns *naive*, so Pydantic serialized `created_at` with no offset and the
  browser read the string as local time.  Every response model in `api/` and `models/` now types
  its datetime fields as `UtcDatetime` (`core/schemas.py`), which serializes to UTC ISO-8601 with
  a trailing `Z` while staying a `datetime` in Python and keeping the OpenAPI type
  (`string` / `date-time`).  `str`-typed timestamps (credentials, the session dict, RAG
  documents, the license `expires_at`, the JSON/TXT session export) go through the same helper's
  `iso_utc`.  `to_naive_utc` converts a client-supplied timestamp back to the naive UTC a
  MariaDB bind expects — the message-list cursor and the admin `date_from`/`date_to` filters were
  pinned to it.  A guard test (`tests/test_datetime_serialization.py`) fails if a Pydantic model
  under `api/` or `models/` reintroduces a bare `datetime` field.  The bell's `timeAgo` also
  parses an offset-less string as UTC as a defensive measure
  (`frontend/src/shared/utils/datetime.ts`).

## [4.8.2] — 2026-12-20

### Fixed

- **The frontend image no longer fails to build (a syntax error in a test file)** — the
  `serverErrorMessage` test added in 4.8.1 closed its `new Response(...)` call with `);` instead
  of `});` in `frontend/src/shared/utils/http.test.ts`, so `tsc` — which `npm run build` runs in
  `frontend/Dockerfile.prod` and which type-checks `src` including tests — stopped with
  `error TS1136: Property assignment expected` and the frontend image could not be built.  The
  call is closed correctly; the three frontend suites touched by 4.8.1 (60 tests) and
  `frontend/Dockerfile.prod` now build clean.

## [4.8.1] — 2026-12-20

### Fixed

- **The auto-summary card had no text (Issue #785)** — a compaction summary is stored as a
  `sender: "system"` message, but `MessageBubble` rendered only the yellow **Summary** badge:
  the body read its text from the user path and from the assistant process steps, so a system
  message always produced an empty card.  System bubbles now render their text as markdown,
  collapse behind **Show more** when long, and stay expanded while they are the newest message.
  New tests in `frontend/src/features/chat/components/MessageBubble.test.tsx`.
- **An image attachment on a non-vision model reported only "HTTP 422" (Issue #788)** — the chat
  start rejection (`POST /chat/session/:id/message`) answered with a JSON `detail` that
  `useStream` discarded, so the user saw `The server could not start the response (HTTP 422)`.
  `useStream` now reads the body through the new `serverErrorMessage` helper
  (`frontend/src/shared/utils/http.ts`) and shows the server's own sentence for a new turn and
  for a resumed stream, keeping the generic message as the fallback.  The DeepSeek image guard
  now answers *"This model cannot accept an image attachment. Remove the image, or attach a PDF
  or text file instead."* with `code: "image_attachment_unsupported"`.  New tests in
  `frontend/src/features/chat/hooks/useStream.test.ts`,
  `frontend/src/shared/utils/http.test.ts` and `backend/tests/test_chat_api.py`.

## [4.8.0] — 2026-12-20

### Changed

- **The mobile composer is now two lines (Issue #784)** — after the Chat | Plan | Goal control
  arrived beside the message field, the single-line input area on a phone left the message
  field almost no width.  On mobile the composer renders a tools row above the message row:
  the mode control (with the Goal **BG** button) and the attach button on the first line, the
  message field and the send button on the second; send and stop are icon-only on mobile
  (`aria-label` keeps the accessible name).  Desktop is unchanged.  New tests in
  `frontend/src/features/chat/components/ChatWindow.test.tsx`.

## [4.7.5] — 2026-12-20

### Fixed

- **Scheduled tasks now actually execute (Issue #782)** —
  `execute_scheduled_task()` initialised the run status from
  `ScheduledTask.STATE_FAILED`, a constant the model does not define (it has
  only `STATE_ACTIVE`, `STATE_PAUSED`, `STATE_DELETED`), so every due task
  raised `AttributeError` before the `try:` block: no session created, no
  autopilot run, `last_run_status`/`last_run_error` left NULL, no
  notification, and the task re-claimed every `SCHEDULER_CLAIM_TTL_SECONDS`
  instead of being rescheduled from its cron expression.  The status now
  starts as the plain string `"FAILED"`, matching the `"SUCCESS"`/`"FAILED"`
  values `record_run_result()` and `last_run_status` already use.  New
  regression tests in `backend/tests/test_scheduler_executor.py` cover the
  success and the failure path with a mocked autopilot.

## [4.7.4] — 2026-12-20

### Fixed

- **A delegated child now runs with the parent session's unattended workspace
  authority (Issue #778)** — the delegated child was *more privileged* than its
  parent: a non-pausable (Goal/autopilot or workflow) root turn at
  `workspace`/`full` access was refused `approval_unavailable` while its child
  auto-approved the same destructive command, because the child carried a grant
  and the root's `session_access` auto-approve was additionally gated on
  `pauses_allowed`.  One authority table now decides both sides:
  `workspace_gate.unattended_grant(access)` (`read_only`/`ask` → `off`,
  `workspace`/`full` → `full`), with `grant_rank`/`narrower_grant`.
  `resolve_child_grant` returns `narrower(unattended_grant(access), persona)`,
  so the session level is the ceiling and an explicit persona `workspace_grant`
  can only narrow it — at `ask` it delegates no standing grant at all.  The
  `session_access` auto-approve in `_invoke` no longer requires
  `pauses_allowed`, so a `workspace`/`full` session resolves approvals the same
  way in chat, autopilot and workflow runs; an `ask` session still pauses for a
  human when it can and is refused when it cannot (and its child is refused
  too).  Tests: new `backend/tests/test_workspace_parity.py`.  Docs:
  `admin-guide.md`, `remote-workspaces.md`, `remote-workspaces-gate.md`.
- **Workspace refusals reach the model as named errors, never `Function
  failed.` (Issue #779)** — the helper answers a refusal as an MCP `isError`
  result, MAF raised it as a `ToolExecutionException` and rendered it as the
  opaque `Error: Function failed.`, so a small local child retried the same
  step until its step cap.  `workspace_gate.install_workspace_gate` now also
  installs `install_error_surface` over every model-visible workspace tool
  (gated or not), converting a `ToolExecutionException` into the gate's own
  grammar `Error: <code> - <message>[. <hint>]` via the new
  `helper_error_text(exc)` and `WORKSPACE_ERROR_HINTS`; an unparsable payload
  is still named (`tool_error`), and `UserInputRequiredException` /
  `CancelledError` still propagate.  `prepare_resume` uses the same text.
- **`workspace_search` on a file path answers `not_a_directory` (Issue #780)**
  — `search` walked the path with `Walk`, which opens it `O_DIRECTORY`, so a
  file path failed with the generic `path_not_allowed`.  The helper now stats
  the path first and refuses a non-directory with the new additive code
  `not_a_directory`; a missing path keeps `path_not_found`.  Tests:
  `remote/internal/tools/search_test.go`.
- **`interrupt_subagent` cannot rewrite a terminal child and the cancel flag is
  consumed (Issue #777)** — `_interrupt_subagent` set the row's status to
  `interrupted` unconditionally and wrote a `subagent:cancel:<child_id>` flag a
  finished child would never read, so an `interrupt_subagent` on a completed
  child destroyed its recorded outcome and broke the next `send_to_subagent`.
  A terminal child is now refused with `child_not_running` (an already
  `interrupted` child answers `interrupted` idempotently), the flag is written
  before the row commits, and `_run_child` consumes the flag
  (`core.redis.consume_subagent_cancel`) and clears it on every terminal path
  in its `finally` block.  New `subagent_run_service.TERMINAL_STATUSES` /
  `is_terminal`.

## [4.7.3] — 2026-12-19

### Fixed

- **A Goal-Based skill now runs as autopilot in every composer mode (Issue
  #772)** — Issue #448 made a goal-based skill imply an autopilot run, but the
  guard that implemented it required the request to *not* carry an explicit
  `false`: `if skill_id and not body.plan and not (body.autopilot is False and
  body.background is False)`.  `MessageCreate.autopilot` and `.background` are
  plain `bool = False` and the client never sends `false`, so the condition was
  always false in Chat mode.  The consequence: picking a goal-based skill and
  sending a normal message ran **one ordinary turn** (no loop, no
  `task_complete`), while the system prompt still injected "Work autonomously
  toward this goal … call `task_complete(summary=...)`" — a tool that only
  exists inside autopilot.  Now `chat.py` resolves the selected skill once,
  **before** the run lease is taken, through `_resolve_goal_based_skill` (the
  single reader of the row; a missing skill, a non-goal skill, a blank goal or
  a failed lookup all return `None` and leave the send an ordinary turn), and
  that one decision drives the lease kind (`autopilot`, so `run_kind`, the
  durable run record and the admission line agree), the streaming handler
  (`_handle_streaming_autopilot` with `goal_override`/`max_turns_override`) and
  the non-streaming `run_autopilot` call.  `max_turns` is read from the skill's
  `agent_config` only when it is a positive integer.  Plan mode still wins over
  the skill (it stays a single read-only answer), and a temporary session keeps
  its ordinary single turn instead of failing the send with a 422.  The goal
  prompt's closing instruction now comes from `_goal_skill_tail(plan_mode=…,
  autopilot=…)` using the new request-scoped `session_data["_goal_autopilot"]`
  flag: `task_complete` is advertised **only** when an autopilot run is really
  in flight.  Tests: new `backend/tests/test_goal_based_skill_autopilot.py`
  (resolver unit tests plus API tests for a goal skill in Chat mode streaming
  and non-streaming, a prompt-based skill left as a plain turn, plan mode and a
  temporary session).

## [4.7.2] — 2026-12-18

### Added

- **GitHub delivery: verified commits, branch deletion, in-place edits, author
  fidelity and CI feedback (Issue #770)** — five gaps that made the hub's
  REST-based delivery path untrustworthy.  `commit_files` now **verifies what
  GitHub stored**: the bytes it sent are hashed as a git blob
  (`sha1("blob <len>\0" + data)`) and compared with the object id GitHub
  returned; a mismatch re-reads the blob and, when the content really differs,
  aborts with `error_kind="content_mismatch"` (with `expected_sha`,
  `actual_sha`, `expected_bytes`, `actual_bytes`, `stage="blob"`,
  `ref_updated=false`) before any tree, commit or ref write — a silently
  corrupted deliverable is no longer possible.  Invalid base64 is refused
  before the first request.  `files` entries accept a third form beside
  `content`/`delete`: `{"path": ..., "edits": [{"old_string", "new_string",
  "replace_all"}]}` patches an **existing** file without re-sending it — the
  hub reads the blob from the branch (contents API, falling back to the blob
  API above 1 MiB), applies the edits in order and commits the result, so
  `CHANGELOG.md` and `docs/user-guide.md` can be edited through the hub at all.
  An anchor that is missing is `edit_conflict`, one that occurs more than once
  without `replace_all` is `edit_ambiguous`, a non-UTF-8 file is `edit_not_text`,
  a file above 5 MiB is `edit_too_large`, a stale `expected_blob_sha` is
  `blob_mismatch`, a missing path is `path_not_found`; every one of those is
  resolved before a single blob is written, and an edit that leaves the file
  byte-identical is reported `action: "unchanged"` (all-unchanged ⇒ no commit,
  `committed: false`).  `commit_files` also takes `author_name`/`author_email`
  and `committer_name`/`committer_email` (name and email must be passed
  together; an explicit author is sent to the Git Data API instead of the
  token identity).  New **`delete_branch(repo, branch, expected_sha="")`**
  closes the post-merge step: it is idempotent (a missing branch answers
  `deleted: false`, `already_gone: true`), refuses the repository's default
  branch (`protected_ref`), honours an `expected_sha` pin (`head_mismatch`), and
  travels in `get_repo_access.capabilities`.  New **`wait_for_workflow_run(repo,
  run_id=0, branch="", timeout_seconds=60, poll_seconds=5)`** polls a workflow
  run (capped at 60 s so it stays inside the tool timeout) and answers
  `completed` (with up to five `failed_jobs` on failure), `in_progress` (call
  again) or `not_found`; the delivery prompt block now tells the agent to check
  CI after a merge or release and that `git push --force-with-lease` fails with
  `stale info` when the remote branch was never fetched.  `add_issue_labels`
  gains real add/remove/replace semantics (`labels` additive by default,
  `replace=True` for a true `PUT`, `remove=[...]` with a tolerant
  `removed_missing`), and its docstring no longer claims the additive `POST`
  replaces the list.
- **GitHub App installation tokens (Issue #770)** — new
  `backend/src/services/github_app.py` mints an installation access token from a
  GitHub App private key (RS256 JWT via `python-jose`, cached in Redis with an
  in-memory fallback until shortly before expiry) and is configured on the
  `github` Tool row (`github_app_id`, `github_app_installation_id`,
  `github_app_private_key`, the key encrypted at rest).  Token resolution is
  now asynchronous and ordered **user credential → GitHub App → tenant PAT**;
  an App that is configured but fails is a hard structured error
  (`github_app_credentials_invalid`, `github_app_not_installed`, `timeout`,
  `network_unreachable`) instead of a silent fallback to the PAT the
  organisation blocks.  `get_repo_access` reports `token.source: "app"`, a null
  `scopes` and skips the classic-token scope warning for an App token.
- **Trusted agent shell: a per-credential opt-in (Issue #770)** — the
  per-connection escape hatch agreed after #770.  New
  `workspace_connection_credentials.trusted_agent_shell` column (Boolean, default
  0, migration `h3i4j5k6l7m8`) is owned by the key holder and flipped from
  Account Settings (**Let the agent's shell use my SSH permissions**, default
  off) through `PATCH /api/workspace/connections/{id}/credential/trusted-shell`
  (audited as `workspace.credential_trusted_shell`; a connection card shows a
  **Trusted shell** tag while it is on).  When it is on **and** the session is
  at `full` access (never for `ask`/`workspace`/`read_only`, never in plan
  mode) and the remote helper comes from release `4.7.2` or newer, the hub
  launches the helper
  with `--allow-network --allow-credentials`: the Landlock ruleset additionally
  makes `~/.ssh` and `~/.config/gh` readable and `~/.ssh/known_hosts` writable
  (`--allow-network` already existed but was never passed), so `git push`,
  `git push origin --delete`, `--force-with-lease`, tags and `gh` work from the
  agent's shell.  Nothing else under `$HOME` is opened.  A launch in trusted
  mode writes one `workspace.trusted_shell_launch` audit row, the workspace
  meta and approval/audit snapshots carry `trusted_shell`, and the
  `## Remote Workspace Delivery` prompt block switches to a trusted variant.  A
  stale helper degrades silently to the confined launch
  (`trusted_shell: "unavailable"`).  The published helper reports its
  release tag as its version, which is why the gate names `4.7.2`: the
  helper parses flags with `flag.ContinueOnError` and exits non-zero on an
  unknown one, and release `4.7.1` shipped helper artifacts built before
  the flag existed.
- **Run in terminal for fallback commands (Issue #770)** — a tool result that
  carries `fallback_commands` now renders a **Run in terminal** button per
  command in the process fold.  Clicking it focuses the session's open Terminal
  tab and types the command into that shell (`TerminalSession.runCommand`,
  `runInWorkspaceTerminal`), so the confined default's copy-paste step is one
  click.  It never allocates a terminal or a rail store: with no Terminal tab
  the buttons are disabled with an explanation, and nothing is offered for a
  session without a workspace rail.

## [4.7.1] — 2026-12-18

### Added

- **Environment settings in `/admin/settings` (Issue #765)** — the settings that
  used to be reachable only by editing `.env` are now documented and, where it
  is safe, editable from the admin UI.  `backend/src/core/settings_registry.py`
  is the single source of truth for all **155** `Settings` fields: **111** are
  editable in a new **Environment Settings** section (grouped by category and
  rendered from `GET /api/admin/settings/schema`, so the UI is data-driven and
  a new setting needs no front-end change) and **44** stay environment-only with
  a written reason.  A value is resolved **environment first, database second,
  registry default last**: a key supplied by the environment is shown read-only
  with a *set by environment* tag and the API refuses to overwrite it.  Saved
  values are written to `app_settings`, validated (type, bounds, slowapi rate
  limit syntax), applied to the running process immediately, re-read by every
  replica within 30 s (`services/settings_runtime.py`) and audited as
  `settings.updated`.  Sixteen keys captured at import or loop start carry a
  **restart required** badge.  `docs/configuration.md` and the generated tail of
  `infrastructure/env.example` are rendered from the same registry by
  `backend/scripts/generate_config_docs.py`, and
  `tests/test_settings_registry.py` fails the build when a `Settings` field is
  unclassified, a documented default drifts, or either generated file is stale.

## [4.7.0] — 2026-12-18

### Added

- **Reference a workspace file or folder in a message (Issue #754)** — type
  `@` in a workspace-bound chat's message box and pick from the session's
  workspace tree (start typing to search; `↑`/`↓`, `Enter`/`Tab`, `Esc`), or
  use the new **Reference in the message** action on a Files row (search
  results too) / the `R` key. What is inserted is the session-root-relative
  path in single backticks (`` `src/api/chat.py` ``, a folder with a trailing
  slash) — a **pointer, not an attachment**: nothing is uploaded and no file is
  read on the user's behalf. The path travels as ordinary message text, so
  persistence, edit, retry, export/import and model switching need no schema
  change, and the agent still opens the file with its own workspace tools under
  the session's access level and review rules. Chips above the message box
  mirror the references in the draft (closing one removes its path). The picker
  and the rail action share `isWorkspaceRailVisible`, so they exist exactly
  where the rail does. The workspace MCP tool description now names the root
  its file tools resolve against (the pinned session directory for `ask` /
  `workspace` sessions, the connection root plus the session directory for
  `full` / `read_only`), so a cited path cannot silently resolve elsewhere.

## [4.6.2] — 2026-12-18

### Fixed

- **Collapsed workspace rail no longer offers a dead Preview button (Issue
  #769)** — the collapsed icon strip rendered every registered tab kind, so the
  guide-less Preview tab (removed from the start page and add menu in c8d8086)
  stayed behind as an icon that opened an empty "No file selected" tab.
  `listOpenableWorkspaceKinds()` in the rail registry is now the single rule
  for "a kind a user may open stand-alone" (guide-bearing kinds only), used by
  the collapsed strip, the start page and the add menu so the three surfaces
  cannot drift apart.  Preview still opens from a Files row or a chat file
  link, and a Preview tab opened the old way stays closable.

## [4.6.1] — 2026-12-18

### Fixed

- **Terminal tab fits the rail panel instead of overflowing it (Issue #766)** —
  a workspace tab definition now declares how its `tabpanel` box is laid out
  (`bodyLayout?: "scroll" | "fill"`, default `"scroll"` = today's behaviour, so
  Files, Preview and the start page are unchanged).  The Terminal registers
  `bodyLayout: "fill"`: its panel is a non-scrolling flex column
  (`overflow: hidden`) and an inactive kept-alive terminal panel is
  `display: none` inline, so a background terminal cannot compete for the
  panel's height (an inline `display: flex` would otherwise beat the
  user-agent `[hidden]` rule).  The terminal body now takes its box with
  `flex: 1` instead of `height: 100%`, which resolved against a content-sized
  panel and let output grow the terminal past the viewport, and the
  non-overlay rail panel carries a definite `height: 100%`.  `fitScreen()`
  refuses to fit a pane with a 0x0 box (hidden tab, collapsed rail, an error
  panel covering the screen) and `handleContainerResize()` records the owed
  fit and sends nothing until the box is measurable again; client dimensions
  are clamped to the server's 500 x 200 PTY bound in `knownDimensions()` so the
  resize frame and the allocation query never disagree with the PTY.

## [4.6.0] — 2026-12-18

### Added

- **Sub-agent child providers: a capability-checked provider seam plus a
  remote A2A peer (Issue #760)** — a `subagent` persona may now name the
  backend its child runs on: `provider` (default `hub`, the in-process MAF
  child) in `config`.  New `agents/subagent_providers.py` is the seam: a
  registry (`register_provider`/`get_provider`/`provider_names`), a
  `ProviderCapabilities` record every provider advertises
  (`output_schema`, `depth_limit`, `tool_filter`, `inherits_parent_context`,
  `run_location`, `permission_policy`), a `ChildRequest`/`ChildResult`
  contract and `capability_problem` / `unsupported_message` so the request is
  validated **before** a child starts — an unsupported combination is a
  named `provider_unsupported` refusal, never a half-started run.  Two
  providers ship built in: **`hub`** (in-process; advertises every
  capability; its `run` forwards to `_run_child`) and **`a2a`** (Phase 2 —
  runs the delegated task as a call to a remote A2A agent skill, reusing the
  existing A2A client stack, `a2a_server_id` / `skill_id` on the persona).
  The A2A peer sits outside the hub's confinement — no tool filter, no
  `workspace_grant`, no parent-context fork, provider-managed depth — so it
  advertises `output_schema=False`, `depth_limit=False`, `tool_filter=False`,
  `inherits_parent_context=False`, `run_location="remote-agent"`, and a
  persona asking it for a structured answer is refused.  An external child
  produces the same `subagent_*` events, the same persisted `subagent_runs`
  row and the same usage billing as a hub child, and writes one
  `subagent.external_run` audit row (actor, session, run, persona, skill,
  duration, ok).  `structured_output.provider_supports_structured_output`
  now reads the registry instead of a hardcoded set, and `tool_service`
  validates `provider` (known name, `a2a` requires `a2a_server_id` and
  `skill_id`, no capability the provider lacks).  `subagent_start` now
  carries `provider`, the folded transcript (`subagent_events.py`) keeps it,
  and `ProcessSteps.tsx` shows `via <provider>` on the sub-agent header for a
  child that ran on an external provider (nothing for the in-process `hub`).
  An external child executes once: `send_to_subagent` refuses a child that
  ran on a provider other than `hub` with `provider_not_continuable`, and
  `describe_run` (so `list_subagents`) carries the `provider` of every child.

- **Sub-agent parallel fan-out bound and structured child output (Issue #759)** —
  two additions to the delegate call contract.  **Fan-out:** new
  `SUBAGENT_MAX_CONCURRENT` (default `3`, `0` = unlimited) bounds how many
  children of one delegation tree run at the same time; the limit is a
  semaphore on the shared `TreeBudget` (`TreeBudget.concurrency_slot()`), so a
  fan-out above it **queues** rather than being refused, and nested children
  compete for the same slots.  Each child keeps its own `ChildRun` identity,
  transcript and error handling, so one failing or timing out never affects
  its siblings; every `subagent_*` event already carried `child_id`, so
  interleaved children fold into their own transcript.  **Structured
  output:** a persona may declare `output_schema` (a JSON Schema object,
  validated in `tool_service`); the child then gets a single-call
  `structured_output` tool (arguments = the schema), a
  `## Structured answer required` system-prompt section, and one retry if it
  never calls it.  The first call is the answer (single-call guard), the
  object is validated and the **JSON object** is what the parent receives;
  named failures `structured_output_missing` / `structured_output_invalid`
  carry the child's free text as `partial_output`, and a provider that cannot
  constrain an answer is refused before the child starts with
  `provider_unsupported`.  New pure module `agents/structured_output.py`
  (schema check, validation subset: `type`, `required`, `properties`,
  `additionalProperties`, `items`, `enum`).

- **Continuable sub-agents: persisted child runs with follow-up, interrupt and
  listing (Issue #758)** — every delegated child is now persisted as one
  `subagent_runs` row (new ORM `db/orm/subagent_runs.py`, migration
  `e2b3c4d5e6f7` revising `c7d4e2f1a9b3`, service
  `services/subagent_run_service.py`) keyed by the `ChildRun.child_id` the SSE
  events already carry: tenant/user/session/run ids, parent call id, parent
  child id, persona tool id/name, depth, ancestry, provider, model role/name,
  status (`running`/`completed`/`failed`/`cancelled`/`interrupted`), a bounded
  transcript (newest 60 entries, 4000 chars each) and token/step usage.  Writes
  are best-effort on a short-lived session; rows are deleted with their parent
  session on single and batch delete.
  Three model-facing control tools (`tools/subagent_control.py`) are appended
  to a session's pool whenever it has at least one subagent persona and are
  never inherited by a child: **`send_to_subagent(child_id, message)`**
  continues the same child conversation (its transcript is replayed into the
  child's prompt and the follow-up runs with the persona's own filtered tool
  pool, resolved grant, depth and ancestry), **`interrupt_subagent(child_id)`**
  sets a per-child Redis cancel flag (`subagent:cancel:<child_id>`, polled by
  the running child next to the session cancel; the run ends with
  `reason = interrupted`, keeps its transcript and can be continued),
  and **`list_subagents()`** lists this session's children.  Authority is the
  owning parent session: an id from another session or tenant is refused with
  `unknown_child`, a still-running child with `child_busy`, a deleted persona
  with `persona_missing`.  A successful delegate answer now ends with a
  `[subagent child_id: … — continue it with send_to_subagent]` trailer; a
  structured failure payload already carries `child_id`.  `send_to_subagent`
  gets the same extended tool timeout a delegate tool has.

- **Sub-agent fork: history-seeded children (Issue #756)** — a `subagent`
  persona may set `history_mode: "prefix"` (default `"none"` = today's
  empty-conversation child).  In `prefix` mode the child's system prompt
  carries a `## Parent conversation (context only)` block: the parent
  session's messages rendered exactly as the main chat replays history
  (`_build_history`, honouring the child model's token budget and skipping
  summarised messages), **excluding** the in-flight turn identified by the
  just-persisted user message id (`session_data["_in_flight_message_id"]`).
  History is context only — the child's tool pool, resolved `workspace_grant`,
  depth/ancestry and non-pausable context are identical to a `none` fork.
  `subagent_start` reports `history_messages`; temporary (Redis) sessions are
  supported; the replayed prefix is billed to the parent turn like every other
  child token.  Validated in `tool_service`.

- **Sub-agent delegation trees: depth, ancestry and a tree-wide budget
  (Issue #757)** — nesting is no longer hard-capped at one level.  A new pure
  module `agents/child_run.py` defines the **`ChildRun`** identity record
  (child id, parent call id, parent child id, depth, persona ancestry,
  provider, subtree ceiling) and one **`TreeBudget`** shared *by reference*
  down the tree, so nesting × fan-out counts against a single child-run /
  input-token budget.  New settings: `SUBAGENT_MAX_DEPTH` (default `1` —
  today's behaviour; `0` disables delegation), `SUBAGENT_MAX_CHILD_RUNS`
  (default `8`) and `SUBAGENT_TREE_MAX_INPUT_TOKENS` (default `0`).
  A persona may tighten the ceiling with `max_depth` (1–10, validated in
  `tool_service`), never widen it.
  `WorkspaceRunContext` carries `delegation_depth`, `ancestry`, `max_depth`,
  `deadline`, `tree_budget` and `child`; `begin_child_run()` installs the
  child's place in the tree and clamps its deadline to the parent's.
  Below the ceiling the child is offered delegate tools for the **sibling**
  personas only (never its own persona, never an ancestor — the cycle guard),
  built by the same `build_delegate_tools()` loop the root pool now uses.
  Refusals before a child starts return a structured payload with `reason`
  `depth_limit`, `delegation_cycle` or `tree_budget` plus parent-facing
  guidance.  Every `subagent_*` SSE event now carries `child_id`,
  `parent_child_id` and the display `depth` (a direct child is `0`); the
  transcript fold nests a grandchild's record into its parent child's delegate
  step and **Process Steps** renders the nested fold.

### Fixed

- **Workspace approval gap lock (Issue #755)** — `workspace_approvals.cancel_pending()`
  and `expire_stale()` no longer leave InnoDB gap locks behind when the
  `SELECT … FOR UPDATE` matches nothing.  The candidate probe is lock-free, only
  the matching rows are locked (re-selected with `populate_existing=True`), and
  an empty lock result ends the transaction; `mark_consumed()` / `mark_failed()`
  release the same way on a missing request.  `delete_credential()` now cancels
  pending approvals *before* staging the credential delete, so the commit that
  ends an empty probe can never persist a half-finished deletion.  An
  approval-gated `workspace_exec` (parent or delegated child) persists its row
  and completes in seconds instead of failing with `1205 Lock wait timeout`
  after ~100 s.

## [4.5.0] — 2026-12-17

### Added

- **Composer modes: Chat | Plan | Goal, with a one-click plan → goal handoff
  (Issue #762)** — the composer's autopilot toggle is now a three-way
  segmented control.  **Chat** is a normal answer; **Goal** is the existing
  autopilot run (Issue #446) under a clearer name, with the `BG` background
  sub-option (Issue #449); **Plan** is new and answers with an implementation
  plan only.  Plan mode is request-scoped (`plan: true` on
  `POST /chat/session/{id}/message`, never stored on the session) and
  physically cannot change anything: the run goes out read-only, so
  write-prefixed tools are stripped (`create_`, `update_`, `delete_`, `save_`,
  `send_`, `upload_`, … including `save_memory` / `delete_memory`, while the
  read-only `list_memory` and `propose_schedule` are exempt), the scheduling
  pair is withheld outright there because `confirm_schedule` creates a real
  task, a bound remote workspace's MCP container is pruned to its read
  helpers
  (`read_file`, `search`, `git_status`, `git_diff`, `run_output` — dropping
  `exec`, `run_start`, `write_file`, `edit_file`, `delete_file`, `run_cancel`,
  `state_reset` and failing closed when the container cannot be pruned), the
  workspace gate run context is set to `read_only` so a delegated child can
  never resolve a shell grant, and the `## Plan Mode` prompt block asks for
  Goal / Current state / Steps / Risks & open questions / Verification.  Plan
  mode cannot be combined with `autopilot` or `background` (HTTP 422), and a
  goal-based skill no longer forces autopilot when the turn is a plan.  A
  finished plan answer shows a *Plan ready* bar whose **Use as goal** button
  puts the plan in the composer and switches to Goal mode.  A retry keeps the
  mode it was sent in.  Docs: `docs/user-guide.md` §13 rewritten from
  "Autopilot Mode" (it told users to toggle Autopilot in session settings,
  which no longer exists) to *Composer Modes: Chat, Plan and Goal*.  Tests:
  `backend/tests/test_plan_mode.py` (guidance block, workspace container
  pruning, fail-closed container, `_resolve_session_config` strip and normal
  run) and two `plan_mode` cases in `backend/tests/test_chat_api.py`.

## [4.4.1] — 2026-12-17

### Fixed

- **Delegated sub-agents now get the session's workspace access in full,
  shell included, and are actually visible to the parent model (Issue #752)**
  — two changes to sub-agent delegation inside a workspace session.
  1. `workspace_gate.resolve_child_grant` no longer caps a child at `write`
     when the session is at `workspace` access: `inherit` resolves to `full`,
     and an explicit persona `full` is honoured instead of being capped, so a
     delegated child receives `workspace_exec` / `workspace_run_start` exactly
     as the chat window does.  The child runs inside the parent's helper, its
     Landlock root and the same session folder, so the kernel still confines
     it to what the session user allowed; explicit `off` / `write` on the
     persona stay the operator's restriction.  A gated child command is
     resolved through the existing auto-approval path (one
     `chat_run_approvals` row, policy `delegation_grant`, one audit row).
  2. The parent model saw a persona only through its delegate tool's
     description, which fell back to "Delegate a task to the <name>
     sub-agent." when the row had no description (the live tenant's persona
     did), while `config.instructions` stayed invisible in the child's system
     prompt — so a model handling a task its own workspace tools could answer
     never delegated.  `build_delegate_description` now composes the
     description from the row description, else the opening line of
     `config.instructions`, plus one fixed usage sentence ("Give it one
     complete, self-contained task; it does not see this conversation…"),
     capped at 400 chars with the usage sentence always preserved; and
     `_build_delegation_block` appends a short **Delegating a sub-task**
     section to the system prompt whenever the resolved pool contains a
     delegate tool, listing the available `delegate_to_*` names with their
     descriptions and the rule not to delegate a single tool call the session's
     own tools can answer.  Docs updated: `docs/remote-workspaces.md`,
     `docs/remote-workspaces-gate.md`, `docs/admin-guide.md`,
     `docs/user-guide.md`.

## [4.4.0] — 2026-12-17

### Added

- **Workspace right rail documentation and 4.4.0 release (Issue #739)** —
  `docs/workspace-terminal.md` records the terminal's plain-SSH PTY privilege
  model, ownership and limits, audit rows, transport/reattach semantics and
  explicit out-of-scope list; `docs/user-guide.md` adds the Workspace Right
  Rail section with the tab table and "what is not there yet"; the application
  version is `4.4.0` (`APP_VERSION` and `frontend/package.json`), and
  `GET /health` now reports the running application version alongside
  `status`. This release covers epic #731 (#732–#738).
- **Workspace right rail: terminal tab (xterm.js, exit code, rename,
  reconnect) (Issue #738)** — a session bound to a workspace now has a
  **Terminal** tab (kind `terminal`, id `@phub/terminal`, guide order 30,
  `keepMounted`) that opens the connection's login shell over #737's
  WebSocket.  `@xterm/xterm` 6 + `@xterm/addon-fit` are **lazy-loaded** when a
  terminal body mounts: the build emits separate `xterm`/`addon-fit` chunks
  and an xterm CSS asset, and the entry `index.html` still loads only
  `index`, `vendor-antd`, `vendor-codemirror`, `vendor-core` and the runtime
  (no xterm code); the screen uses scrollback 1000, font size 13, the
  monospace stack and antd `theme.useToken()` colours that update in place.
  A new tab mints its UUID **before allocation** through the rail shell's new
  `initialParams` hook (`create=1` with that id), while the persisted
  `terminalId` is the only identity, so `openTab("terminal", { terminalId })`
  focuses an existing tab and adding from the strip, add menu or start page
  always opens a fresh one.  A reloaded page (module state empty) reconnects
  the saved id **without create** and a missing/reclaimed target
  (`terminal_not_found`) shows the **unavailable** panel with **New
  terminal** and never allocates automatically; **New terminal** replaces the
  tab in place with a fresh UUID.  The tab shows a themed accessible status
  for connecting, a named #737 error message (never raw transport text) with
  **Retry** where retry can help, the **exit code** with **New terminal** and
  the screen retained, a temporary-disconnect banner with **Reconnect**
  (reattach-only, no auto-reconnect) that keeps the screen, and on a
  non-fatal `not_writer` frame a **Take control** banner while output keeps
  flowing; input is not sent while another attachment owns the terminal, and
  **Take control** reattaches attach-only so this window becomes newest
  owner.  Output binary frames are written to xterm in order (ArrayBuffer,
  typed-array and Blob), input (including Tab, Ctrl-C, escapes and IME
  commits) is base64 of the raw UTF-8 bytes, and a container resize sends
  `resize` via FitAddon/ResizeObserver.  The xterm instance, screen DOM and
  socket belong to a module-level session, not to the React body: collapsing
  the rail, switching tabs or remounting only detaches the pane and never
  sends `close`, so the process and screen survive; an explicit tab close
  (new optional `onClose` shell hook) sends `{"type":"close"}`, disposes the
  screen and shows an error notice if the cleanup frame cannot be sent.
  Double-clicking any tab chip title opens an inline rename input
  (Enter/blur commits, Escape cancels, empty clears to the derived title;
  `WorkspaceTabStrip` now has `onRename`, wired to `store.setTitle`), and the
  shell's `openTab`/`closeTab` gained `initialParams`/`onClose` while existing
  #732/#734/#735/#736 behaviour stays intact.  Tests:
  `frontend/src/features/workspace/terminal/TerminalTab.test.tsx`
  (pre-allocation UUID + create=1, input base64, ordered binary replay,
  resize, exit code + New terminal, reload reattach/no-create/unavailable/no
  auto-allocation, close frame, no-token error, cleanup failure notice,
  not_writer input blocking + Take control reattach, named errors + Retry,
  terminal_limit, unexpected close/Reconnect, rail collapse survival, rename)
  and `WorkspaceRailExtensions.test.tsx` (initialParams, onClose, inline
  rename), with the full frontend suite passing.
- **Workspace right rail: file preview tab (code, Markdown, text, image, PDF)
  (Issue #736)** — a session bound to a remote workspace now has a read-only
  **Preview** tab (kind `preview`, id `@phub/preview`, guide order 20,
  `keepMounted`) whose title is the opened file's basename; the workspace
  relative `path` is the only tab identity, so the same file opened twice
  (with or without a line) focuses the existing tab while two files with one
  basename in different directories are two tabs.  Renderers are chosen by
  suffix case-insensitively: `.md`/`.markdown` use `react-markdown` +
  `remark-gfm` with a leading YAML frontmatter block rendered above the body
  as a key/value list (string values resolved; lists/mappings keep authored
  YAML), invalid YAML or a non-mapping block shown verbatim, and an
  unterminated block left as Markdown — the new `yaml` dependency is
  lazy-loaded only when frontmatter exists; known code suffixes use
  `react-syntax-highlighter` with line numbers, a language label (for example
  TypeScript/Python/YAML) and a copy control that copies the source **without**
  line numbers; `.txt` and unknown suffixes are plain text with the same font
  size/line height as code; images (`.png .jpg .jpeg .gif .webp .bmp .ico
  .svg`) render through `GET …/files/bytes` and Blob URLs in an `<img>` (SVG
  is never injected as markup/object/iframe, so its scripts cannot execute),
  fit width by default with zoom and drag-pan when scaled content overflows;
  `.pdf` reads the same bytes endpoint and is shown in the browser's native
  PDF viewer in an iframe over the Blob URL — paged, selectable text and the
  browser's zoom come from the viewer, and the toolbar zoom scales the
  embedded viewer (a lazy `pdfjs-dist` renderer was considered but not added
  for this issue, so no pdfjs package is bundled); a known binary suffix
  with no renderer (`.zip`, `.exe`, archives, media, Office documents, fonts,
  `.sqlite`, …) shows the file-type icon and `Unsupported preview` **without
  any read/stat/bytes request**.  Text-compatible sources offer **Plain
  text** alongside their default renderer (`.md` Markdown/Plain text, code
  Code/Plain text, `.svg` Image/Plain text); binary images and PDF offer only
  their renderer, and a single renderer shows no picker.  The choice is
  remembered per tab in the tab's live state.
  Text sources are **paged** through `GET …/files/read`: page 1 on mount,
  incremental accumulation of the prefix, a **Load more** control while not
  `eof`, and scrolling near the bottom requests the next page until `eof`; a
  newer `version` on a page past the first restarts from page 1 instead of
  mixing versions.  Images/PDF are complete bytes under the server cap
  (`too_large` shows the state, never a partial image).  **Reload** re-reads
  only this tab, keeps its scroll offset, and retires older in-flight requests
  (late answers never paint); Blob URLs are revoked on reload, mode change
  and unmount.  No automatic refresh or file watching.  One ongoing indicator
  carries an accessible `role="status"`; a failure before content replaces
  the body with the explanation plus Retry when retrying can help, a failure
  after content keeps the content and adds Retry below it.  Failure states:
  `not_text`/`too_large` (naming the byte limit from the server detail)/
  `not_found`/`outside_workspace`/`not_file` explain without Retry; transport
  failures explain with Retry.  A directory address (`not_file` whose detail
  says directory) is not previewed: the preview opens the **Files** tab with
  `{ path }` and closes itself; the Files tab accepts that `path` as
  non-identity view state, expands the ancestor chain and the target folder,
  lists the needed levels, marks the row `aria-current` and scrolls it into
  view.
  The header shows the workspace-relative path with directories subdued and
  the full path on hover; controls are renderer picker (when >1), wrap toggle
  (Code/Plain text only), image/PDF zoom, reload, and copy (Code only).  Chat
  deep links: a new shared `openWorkspacePreview(sessionId, path, line?)`
  bumps a navigation revision and opens `{ path, line, nav }`; the rail store
  `openTab` now merges newly supplied params into an existing tab (so a
  focused preview receives the new line/nav revision while view-state params
  such as the Files tab's expanded directories are never cleared by opening
  with `{}`), and `safeTabTitle` now passes the opened params to a title
  definition so the Preview chip shows the basename.  `FilesTab`'s
  `openPreview` goes through the helper, and `ProcessSteps` renders a subtle
  accessible file link for a tool call's `path`/`file_path`/`filePath` (with
  an integer `line`/`start_line`/`offset` appended) that calls the helper
  without disturbing the JSON args display.  A line navigation stays pending
  while pages load, pages until the line is present or `eof`, then scrolls
  the line into view and marks it (`data-line-revealed`, a fading band);
  Markdown/image/PDF answer it without moving, each revision is consumed
  once, a new revision clears the old reveal, and reload/newer navigation
  cancels an older pending one.  Lazy loading/build: the chat and preview
  import `react-syntax-highlighter` through its Prism entry, which Vite groups
  (with `refractor`/`prismjs`) into a `vendor-syntax` chunk that the entry
  does not import (the old manual grouping in `vendor-markdown` made the
  entry statically load it; the entry's chunks are now `index`, `vendor-antd`,
  `vendor-codemirror`, `vendor-core` and `runtime`); `yaml` and the syntax
  highlighter are loaded only on demand and are absent from the entry chunk.
  Tests: `frontend/src/features/workspace/preview/PreviewTab.test.tsx`
  (renderer selection/alternatives/per-tab choice and titles, binary
  no-request state, Load more/scroll paging and `eof`, version restart,
  reload retirement and scroll restore, copy without line numbers, every
  failure state and Retry rules, accessible loading, pending/partial
  `file:line` reveal and new revisions, directory hand-off to Files, SVG
  `<img>` safety, PDF/image bytes, Blob URL revocation, frontmatter
  valid/invalid/unterminated), `renderers.test.ts` (all suffix mappings and
  code languages), `frontmatter.test.ts` (split/parse), plus the tool-call
  path link tests in `ProcessSteps.test.tsx`; existing #732/#734/#735 suites
  pass.
- **Workspace terminal transport: SSH PTY over WebSocket (backend, Issue #737)**
  — a session bound to an enabled workspace connection can now open a real
  interactive shell at
  `GET /api/workspace/sessions/{session_id}/terminal` (WebSocket).  The route
  authenticates with the user's JWT from `?token=` (or an `Authorization:
  Bearer` header), reuses the file API's session/ownership/workspace
  resolution, and refuses unknown/foreign sessions, sessions with no binding,
  demo tenants (and demo/guest tokens) before any SSH work.  The shell is a
  **plain SSH PTY on the connection** opened with the caller's own key and the
  connection's pinned host key, starting `$SHELL` (else `/bin/sh`) in the
  session's workspace directory; it is **not** confined and intentionally has
  the SSH user's full permissions (no helper, no Landlock, no network denial).
  Server→client PTY output is binary; JSON control frames carry the opening
  `{"type":"ready","terminal_id","cols","rows"}`, `resize`, `exit` and named
  `error` codes (`host_key_mismatch`, `auth_failed`, `host_unreachable`,
  `pty_unavailable`, `ssh_unavailable`, `terminal_limit`, `input_limit`,
  `slow_consumer`, `bad_frame`, …).  Terminals are addressed by UUID; a
  supplied `terminal_id` without `create=true` is reattach-only and an
  unknown id answers `terminal_not_found` without allocating, while
  `create=true` is idempotent for a live terminal owned by the same
  session/user.  A terminal keeps a bounded output replay buffer and is
  **retained** when its last socket disconnects, so a reload/reconnect can
  reattach and replay the screen; multiple sockets may attach, the newest owns
  input (older attachments get `not_writer` and never forward), and per-frame
  and per-second input ceilings plus bounded per-attachment queues with an
  explicit slow-consumer disconnect guard hub memory.  An idle reaper (2 h by
  default, 60 s sweep) closes only detached terminals; explicit `close`, a
  remote process exit, the reaper and hub shutdown terminate the PTY process
  tree/SSH connection (with close failures logged and recorded), and the
  manager is stopped/closed on app shutdown.  Terminal lifecycle is written to
  the existing workspace audit log as `workspace.terminal_open` /
  `workspace.terminal_close` with tenant, user, session, connection, terminal
  id, exit code, duration and reason — never typed command text or output.
  New `WORKSPACE_TERMINAL_*` settings cover caps (8 per session, 32 per user),
  PTY size (max 500×200), input limits, replay/queue bounds and idle/reap
  intervals.  Development nginx gets a dedicated WebSocket location before the
  generic `/api/` SSE block (HTTP/1.1 upgrade, no buffering/cache, 2 h read
  timeout); production Traefik already forwards HTTP/1.1 WebSockets with no
  change needed.  Tests: `backend/tests/test_workspace_terminal.py`
  (auth/ownership/pre-SSH refusals, pinned-key + caller-key connect, SSH/PTY
  named failures, the full ready/input/output/resize/exit protocol, control
  characters and split UTF-8, close vs detach/retain/replay, caps, idle
  reaper, input limits, slow consumer, audit without command text, plus an
  opt-in `@pytest.mark.e2e` real-SSH test).
- **Workspace right rail: workspace search (name/path, ignore rules,
  exclusions) (Issue #735)** — the Files tab now has a search field in its
  header (collapsed behind the magnifier), backed by
  `GET /api/workspace/sessions/{session_id}/files/search?q=&include_hidden=&respect_gitignore=&exclude=…`
  and a new typed `searchSessionFiles` client function (repeated `exclude`
  params, `AbortSignal`).  The backend search is a **hub-side walker over the
  existing verified SSH/SFTP path**, not the remote helper's `search` tool:
  the helper searches file *contents* as a regex with a glob filter and cannot
  match entry names/paths or apply per-file ignore and exclusion controls.
  A query without `/` matches entry names and one with `/` matches
  workspace-relative paths, case-insensitively; the walk honours the hidden
  choice, `.gitignore` (only inside a repository), `.ignore` and global git
  excludes, and repeated exclusion rules (a name matches at any depth, a
  `/`-path one exact entry, an excluded directory takes its contents with it;
  glob characters are refused `invalid_exclude_rule`); results are capped with
  `truncated`, and the entry/time budget or unreadable directories set
  `incomplete` — the flat answer deliberately leaves ancestor directories for
  the client.  The UI sends one search at a time per pane, aborting the
  previous query and discarding late answers, keeps the previous results drawn
  under a spinner/`aria-busy` region while the next one runs, and clears back
  to the untouched tree (expansion, scroll and current row preserved) on an
  empty field.  Results draw as a fully expanded tree pruned to the matches
  with derived ancestor levels, directories first in natural order, each name
  highlighting the case-insensitive match (a `/` query highlights nothing
  across names), a polite live-region result count, an empty-result
  explanation naming the active filters (hidden entries off, exclusions
  active, ignore rules respected), separate truncation and incomplete lines,
  and a classified failure with Retry rather than an empty list.  The search
  bar's eye toggle shares the tree's hidden-entries state; that choice is
  stored per workspace root under the versioned
  `phub.sidebar-files.workspace-search.v1:<encoded root>` key with only
  changed fields written, so a malformed/missing value reads as the defaults
  and later default changes reach untouched roots.  A floating rules panel
  lists exclusions newest-first with enable checkboxes and remove controls, an
  add field (client validation for blank/absolute/parent/glob rules plus
  backend `invalid_exclude_rule` wording), the default-respecting "Respect
  ignore files (.gitignore, etc.)" checkbox (on by default), and a
  restore-defaults control shown only while the list differs; it saves the
  rule draft when it closes via its close button, Escape, focus leaving it or
  a press outside.  The default exclusion list (`.git`, `.hg`, `.next`,
  `.pnpm-store`, `.svn`, `.turbo`, `.yarn`, `build`, `coverage`, `dist`,
  `node_modules`, `.DS_Store`, `.Spotlight-V100`, `.Trashes`, `.fseventsd`,
  `Thumbs.db`, `desktop.ini`, `$RECYCLE.BIN`, `System Volume Information`)
  narrows search only, never the tree.  Keyboard: ↓ from the field enters the
  result rows, ↑/↓ move between them, ↑ on the first returns to the field,
  Enter opens a file's preview (`kind: "preview"`, `{ path }`), and Escape
  closes the rules panel first and only then clears the text, without
  collapsing the rail.  The search text lives in the tab's in-memory state
  (kept across tab switches and rail collapse, never persisted across a
  reload).  Tests: `frontend/src/features/workspace/files/FilesSearch.test.tsx`
  (request abort/late answers, highlights and live count, empty-result filter
  wording, truncation/incompleteness, tree restoration on clear, keyboard,
  rules panel save/restore/validation/respect-ignore/outside/Escape, failure
  Retry, per-root hidden storage, tab-lifetime text) and
  `searchRules.test.tsx` (defaults, rule validation, storage shape/fallbacks,
  result-tree derivation, highlights).
- **Workspace right rail: Files tab (Issue #734)** — a session bound to a
  remote workspace now has a **Files** tab in the right rail: a lazy tree
  rooted at that session's workspace root (never above it), listing one
  directory level per expansion through the #733 API and re-listing on reload
  — no file watching, no polling.  The tab header names the workspace root and
  reserves the search slot for #735; it also carries the reload control and an
  eye toggle (`aria-pressed`) for hidden entries.  Dotfiles come from an
  `include_hidden=true` listing filtered in the client, so toggling needs no
  request and an **all-hidden** directory can say so; an **empty** directory
  says that, a capped listing draws its truncation marker while keeping the
  entries it got, and every failure is one visible line under its directory
  (`not_found` / `outside_workspace` / `not_directory` / other #733 codes get
  per-code wording that still names the code, anything else falls back to the
  transport message; connection-disabled / host-unreachable lines carry a
  Retry that re-lists the root).  Directories toggle on click and
  Enter/Space, files open a `kind: "preview"` tab through the shell's
  `openTab` hook (registered now; a no-op until #736 registers the preview
  tab), `other` entries are greyed and non-clickable, and the tree supports
  arrow-key row navigation with the current row marked `aria-current`.
  Expanded levels and the hidden toggle persist in the tab's params, while
  the current row and scroll position live in not-persisted tab state across
  tab switches and rail collapse; a page reload restores the tab and
  re-lists the visible levels.  To keep view-state params from changing tab
  identity, `WorkspaceTabDefinition` gained an optional `identityParams`
  mapping (#732 behaviour unchanged otherwise), and tab bodies can read
  session facts and `openTab` through the new `useWorkspaceSession()` context.
  The frontend API client gained typed `listSessionFiles`,
  `statSessionFile`, `readSessionFile` and `readSessionFileBytes` functions,
  with `ApiError` now carrying the server's named `code` (and parsed body) so
  path failures can be worded per code.  Tests:
  `frontend/src/features/workspace/files/FilesTab.test.tsx` (lazy request
  counts, nested named errors, hidden toggle, in-place reload, truncation,
  empty / all-hidden lines, persistence, rail gating, keyboard, preview hook).
  No backend change, no migration, no version bump (epic #731 defers 4.4.0
  to #739).
- **Session workspace file API (Issue #733)** — four read-only HTTP routes let
  the browser list, stat and read files inside **one session's** workspace
  root, over the hub's own verified SSH/SFTP path (`workspace_ssh`, pinned host
  key, fail closed, the caller's own key — no helper, no protocol bump) and with
  no agent involvement: nothing goes through the LLM tool channel or enters the
  model context. `GET /api/workspace/sessions/{id}/files?path=&include_hidden=`
  lists one directory level (directories first, then case-insensitive natural
  name order, dotfiles hidden unless asked, capped at 2 000 entries with
  `truncated: true`), `…/files/stat?path=` returns metadata plus an opaque
  `version` token (`<mtime>:<size>`, never persisted, never a date),
  `…/files/read?path=&offset=&limit=` returns one page of lines of a **UTF-8**
  file (`offset` 1-based, `limit` clamped to the server page size, `eof` on the
  last page; a NUL byte or invalid UTF-8 is `not_text` and a file over 2 MiB is
  `too_large` rather than a partial or mangled page), and `…/files/bytes?path=`
  returns the raw file under an 8 MiB cap with the content type from its suffix.
  **The root is resolved server-side only** from the session binding
  (`workspace_connection_id` + `sessions.workspace_path`), a foreign session is
  a 404 like the connection routes, and a session with no binding answers
  `no_workspace` (not `not_found`). Confinement matches the agent helper's
  `safefs`: a client path is always relative, an absolute path or any `..`
  segment is refused `outside_workspace` before any SSH connection is opened,
  and every path is `realpath`-resolved and compared against the resolved root
  so an escaping symlink is refused (an inner symlink is followed — unlike
  folder browsing, which refuses all symlinks — and symlink entries list as
  `type: "other"`). Errors are the named codes `not_found`,
  `outside_workspace`, `invalid_path`, `not_directory`, `not_file`, `not_text`,
  `too_large`, plus `no_workspace`, `credential_missing`, `connection_disabled`
  and the transport codes `workspace_ssh` already maps (a disabled connection is
  a named error, never a 500), served through the existing `AppException`
  handler. Reads are not audited and file contents are never logged; a transport
  failure records the code on the connection's existing `last_error` trail and a
  later success clears it. Seven new `WORKSPACE_FILES_*` settings (rate limit
  240/minute, 2 000 entries, 2 MiB text cap, 500/2 000 line page, 8 MiB bytes
  cap, 30 s call deadline). No migration, no schema change, no frontend change,
  and no version bump (epic #731 defers 4.4.0 to #739).
  Tests: `backend/tests/test_workspace_files.py` (unit, faked SFTP transport)
  and `backend/tests/test_workspace_files_api.py` (integration over HTTP), and
  `docs/remote-workspaces.md` grew §3.3 plus the four API-summary rows.
- **Workspace right rail shell (Issue #732)** — a session bound to a remote
  workspace now gets a per-session right rail beside the conversation, in a new
  feature slice `frontend/src/features/workspace/rail/`. Nothing is rendered at
  all when the session has no workspace binding (nor for demo, widget, embedded
  or lazily-created sessions), so unbound sessions lose nothing. Collapsed it is
  a 40 px icon strip with one button per registered tab kind plus an expand
  control; expanded it is a 380 px panel (drag- or keyboard-resizable within
  280–640 px) whose header names the connection and the workspace root, so
  "workspace" is never ambiguous across sessions. The panel carries a
  `role="tablist"` tab strip (one chip per open tab, `aria-selected` /
  `aria-controls` / roving focus, ArrowLeft/ArrowRight/Home/End, close per
  chip, an **add** menu beside the tablist) and a `role="tabpanel"` body that
  falls back to a start page listing every registered kind (title, one-line
  description, icon) instead of ever rendering empty; Escape collapses back to
  the strip unless a tab body claims the key, and focus returns to the expand
  control. `registerWorkspaceTab({ id, kind, title, icon, guide?, render,
  keepMounted? })` is the seam the later tab issues (#734 files, #735 search,
  #736 preview, #738 terminal) call, with `useWorkspaceTab()` exposing each
  tab's params, live state, `setParams`/`setState`/`setTitle`/`close`;
  `frontend/src/features/workspace/tabs/index.ts` is the side-effect import
  point and registers nothing yet. Opening the same `(kind, params)` focuses
  the existing tab instead of duplicating it. Layout (expanded, width, open
  tabs, active tab) is remembered per session in `localStorage` under
  `workspace-rail:<sessionId>`; a missing or malformed value restores the
  collapsed rail with no tabs, and a tab whose kind is no longer registered is
  dropped on restore. Connection failures are shown, never hidden: while the
  panel is expanded it reads the existing `GET /api/workspace/connections/{id}`
  (no new endpoint, no probe on open) and shows one named line — disabled,
  unreachable, auth/host-key/root failure, deleted connection, or an outdated
  helper — while the start page and tabs keep rendering; a **Check** button
  re-runs `POST …/test`. So a stale helper is detectable without an SSH probe,
  `WorkspaceConnectionResponse` gained two additive nullable fields,
  `helper_expected_version` and `helper_expected_protocol` (from a new
  `workspace_service.expected_helper_build()`, which reports `(None, None)`
  when no artifact is shipped). No migration, no protocol bump, no version bump
  (epic #731 defers 4.4.0 to #739). Tests: `rail/WorkspaceRail.test.tsx`,
  `rail/WorkspaceTabStrip.test.tsx`, `rail/railLayout.test.ts`,
  `rail/registry.test.ts`, two rail-mount cases in `ChatWindow.test.tsx`, and
  two `helper_expected_*` cases in `backend/tests/test_workspace_api.py`.
- **Remote workspace folder picker and validation (Issue #720)** — the session
  folder (`sessions.workspace_path`) is now chosen in the UI and validated when
  it is saved. `GET /api/workspace/connections/{id}/folders?path=&refresh=`
  lists one level of directories inside a connection root over the hub's own
  verified SSH/SFTP path (`workspace_ssh.connect_for_helper`: pinned host key,
  the caller's own key) and answers HTTP 200 with a structured body
  (`ok`/`code`/`message`/`path`/`absolute_path`/`parent`/`is_repo`/`file_count`/
  `truncated`/`entries[]`), like the connection test; the `phub-remote` helper
  is not involved, so there is no protocol bump and no migration. The root is
  resolved with `realpath` and the relative path is walked with `lstat`:
  symlinks below the root are refused and listed as `selectable: false`,
  dot-folders come back with `hidden: true`, and one level is capped at
  `WORKSPACE_FOLDER_LIST_MAX_ENTRIES`. Every write of `workspace_path`
  (`POST /chat/session`, the lazy first-message create, `PUT /chat/session/{id}`
  and `PUT /chat/session/{id}/workspace`) verifies the folder: definitive codes
  (`folder_not_found`, `folder_not_directory`, `folder_symlink`,
  `folder_outside_root`, `folder_permission_denied`) return HTTP 400 and store
  nothing, while transport/host-key/auth failures are inconclusive — the save
  proceeds, `PUT /chat/session/{id}/workspace` returns `workspace_path_warning`
  and the UI shows a warning toast. The new `WorkspaceFolderPicker` modal
  (opened by a **Browse…** button beside the folder input, which stays
  typeable) navigates with breadcrumbs and states the absolute target path.
  Three new settings: `WORKSPACE_FOLDER_LIST_RATE_LIMIT` (`60/minute`),
  `WORKSPACE_FOLDER_CACHE_SECONDS` (`60`) and
  `WORKSPACE_FOLDER_LIST_MAX_ENTRIES` (`500`). Tests in
  `backend/tests/test_workspace_folders.py`,
  `backend/tests/test_workspace_api.py`,
  `frontend/src/features/chat/components/WorkspaceFolderPicker.test.tsx` and
  `WorkspaceSelector.test.tsx`.

- **`generate_markdown` in the document_generation tool (Issue #715)** — the
  `document_generation` factory (`backend/src/tools/document_generation.py`)
  gains a fourth tool: `generate_markdown(markdown, filename="document.md")`
  stores the Markdown content byte-for-byte as UTF-8 under
  `generated/<uuid>.md` in the tenant bucket with content type
  `text/markdown; charset=utf-8`, and returns the same
  `url` / `filename` / `size_bytes` shape as the PDF, Excel and CSV tools
  (presigned URL TTL 1 hour). The suggested filename is sanitised and gets
  `.md` appended when missing; empty content, a missing tenant ID and a
  storage failure each return an `error` dict instead of raising. The
  docstring steers the model towards `generate_pdf` for a typeset document and
  to `generate_markdown` only for the raw source. No enum, migration or admin
  UI change is needed — the factory is built dynamically in
  `backend/src/agents/runner.py` and the advertised capability list is derived
  from the module's `@tool` docstrings. Tests in
  `backend/tests/test_tools_code_docs.py`.

- **GitHub repository delivery and preflight (Issue #712)** — the `github`
  tool gains `get_repo_access`, `create_branch`, `commit_files`, `create_tag`
  and `create_release`, all bound to the existing tenant/per-user PAT and
  `allowed_repos` allowlist. `get_repo_access(repo, branch, base, tag)` is the
  one-call preflight: it returns `can_deliver`, per-action `capabilities`,
  `hub_tools`, structured `blockers` (`no_token`, `invalid_credentials`,
  `insufficient_permissions`, `network_unreachable`, `timeout`,
  `repo_not_found_or_no_access`, `no_push_permission`, `repository_archived`,
  `repo_not_allowed`, `unsupported_provider`), `warnings`, token source/scopes
  (never the token), repository permissions, branch/tag existence, exact
  `fallback_commands` and a `summary`. `create_branch`, `commit_files`,
  `create_tag` and `create_release` complete the delivery flow with the
  existing `create_pull_request`/`merge_pull_request`; branch/tag/release
  creation is idempotent (`created: false`) and never force-updates, while
  `commit_files` writes or deletes multiple paths in one API-authored commit
  without preserving local SHAs, signatures or multi-commit history. Tests in
  `backend/tests/test_github_tools.py`.

- **Remote workspace delivery prompt block (Issue #712)** — a session bound to
  a workspace connection now receives a `## Remote Workspace Delivery` system
  prompt block: call `get_repo_access` once, use the hub tools when
  `can_deliver`, otherwise tell the user once with `fallback_commands` and
  stop probing; `ref_not_found` means a missing remote ref and
  `no_credentials`/`network_unreachable` mean the hub cannot act. Covered by
  `backend/tests/test_session_context.py`.

### Changed

- **The workspace right rail appears as soon as a workspace is selected** —
  choosing a workspace on a new (pending) chat now materialises that chat under
  its existing URL id, so Files, Preview and Terminal are usable immediately
  instead of only after the first message creates the session. Preview is no
  longer offered as an empty start-page or add-menu tab; it opens from a file.

- **Truthful GitHub delivery errors and list metadata (Issue #712)** — every
  delivery failure carries `error_kind` (`no_credentials`,
  `invalid_credentials`, `insufficient_permissions`, `network_unreachable`,
  `timeout`, `repo_not_found_or_no_access`, `ref_not_found`, `path_not_found`,
  `unsupported_provider`), and a 404 is disambiguated between a missing
  branch/ref/tag/commit and a missing or inaccessible repository instead of
  being reported as a repository error. `list_pull_requests` and `list_issues`
  add `count`, `has_more`, `state` and `per_page`, and an empty page now
  carries a note that it is the API answer for that filter at that moment, not
  proof the repository has no items.

- **Workspace helper announces and explains network confinement (Issue #712)**
  — when the helper denies network (Landlock ABI ≥ 4; `--allow-network` opts
  out), its MCP server instructions and `exec`/`run_start` descriptions say
  network access is denied, and failed commands whose output matches a
  network-denial or connection pattern gain one trailing note (the existing
  filesystem note takes precedence; at most one note, duplicates suppressed).
  `remote/internal/tools/confinement_test.go` covers the network note.

### Fixed

- **A failed workspace approval persist no longer claims to be transient
  (Issue #741)** — when the gate could not save its `chat_run_approvals`
  row, the tool result and the `warning` SSE event told the model the failure
  was "a transient hub error — the action can be retried" even for
  deterministic causes (schema drift, `Data too long`, a rotated encryption
  key), so the model retried the identical call forever. The failure is now
  classified in one place (`workspace_gate._classify_persist_error` →
  `(kind, retryable)`) from the MySQL error number on the driver exception
  (the number, not the SQLAlchemy class: `Unknown column` arrives as
  `OperationalError`, `Table doesn't exist` as `ProgrammingError`), then the
  exception class name, then the message: `schema_drift` / `constraint` /
  `data_invalid` / `encryption` / `programming` are `retryable=false`,
  `connection` / `lock` / `timeout` and anything unclassified stay
  `retryable=true`. One wording builder (`_approval_failure_copy`) produces
  both the `approval_state_error` tool result and the warning `message`, so
  they can never disagree; the warning payload gains `error_kind`,
  `error_type`, `retryable` (derived, no longer hardcoded) and `terminal`, and
  the message names the exception class and the cause instead of asserting
  transience (the frontend toast already renders `data.message`). The
  auto-approve stage (`stage: approve`) uses the same classification. A second
  persist failure for the same action (tool + command/plan hash) in one run is
  always terminal — the `WorkspaceRunContext.approval_failures` fingerprint is
  shared with delegated child runs like the warning list — and the tool result
  then says *do not retry* so the model reports the failure instead of
  looping. Unchanged: the retry-once + idempotency probe (#721), the
  `chat_run_approvals` schema, helper policy and `review_mode = off`. Tests in
  `backend/tests/test_workspace_gate.py`; `docs/remote-workspaces.md` §11.6
  documents the classification.

- **Delegated sub-agents inherit the session's workspace access (Issue #730)** —
  a delegation used to be read-only inside a session that could write: the
  child's authority came only from the persona's `workspace_grant` (Issue #706,
  default `off`) while the session's own access level (Issue #711) never
  reached it, so the child's approval-gated workspace tools were withheld and
  the sub-agent silently returned prose for the parent to apply. Delegation now
  runs at the level the human already approved. `workspace_grant` is
  four-valued — `inherit` (new default), `off`, `write`, `full` — and is
  resolved against the session's effective access by
  `workspace_gate.resolve_child_grant` before the child's tool pool is built:
  `full` session + `inherit` = `full`, `workspace` + `inherit` = `write`,
  `ask` + `inherit` = `off`, `read_only` = `off`; an explicit persona grant is
  still capped by the session. `begin_child_run` defaults to `inherit` and
  resolves through the same function (`_clamp_child_grant` stays as an alias),
  and `resolve_child_grant_for_context` lets the delegate builder filter the
  pool with the value the child will execute under — which also fixes the
  reverse bug where a persona `full` inside a `workspace` session received the
  shell tool and had every call refused with `approval_outside_grant`. A child
  at an `ask` session still resolves `inherit` to `off`: a child stream cannot
  pause for the approval that level needs. The `delegation_grant` approval
  policy is recorded only for a resolved `write`/`full`; the approval row,
  single-use token and audit trail are unchanged. `_build_child_pool` and
  `_capability_block` now describe the resolved grant, `tool_service` accepts
  `inherit` in `workspace_grant`, and the admin form hint, `docs/admin-guide.md`
  §7.4 and `docs/remote-workspaces-gate.md` document the resolution table and
  the `ask`/`read_only` read-only limitation. No migration: the grant lives in
  the tool's config JSON and an absent key already resolves to `inherit`. Tests
  in `backend/tests/test_workspace_gate.py`, `test_subagent_tool.py`
  and `test_tool_service.py`.

- **Remote workspaces section renders as a white card (Issue #702)** — on
  `/settings` the Remote workspaces section was a bare `<div>` while the
  sibling Notifications and connected-account sections use an antd `Card`, so
  the block showed the gray page background instead of a white panel.
  `WorkspaceConnectionsSection` now renders a `<Card>` that keeps the
  `#workspaces` id (the `/settings#workspaces` deep link from the chat
  workspace selector still works), with the `CloudServerOutlined` title in the
  card header, the **Add workspace** button in the card `extra`, and the
  description line moved into the card body. No backend, API, schema or
  routing change.

- **`github` per-user credentials are loaded on the auto-select path (Issue
  #723)** — a GitHub PAT connected in *Account Settings → Connected Accounts →
  GitHub* was ignored whenever the session used the default **Auto Tool
  Selection**, because the per-user credentials map was built from inline
  tool-type lists and `github` was missing from the two auto-select sites (the
  credential load and the force-include-past-Top-K step): `get_repo_access`
  reported `token.source: "none"`, `can_deliver: false` and `search_code`
  returned `401`. The two sets now live once, in
  `backend/src/core/tool_types.py`: `CREDENTIAL_TOOL_TYPES` (`email`,
  `calendar`, `tasks`, `erpnext`, `github`) and `PERSONAL_ACCOUNT_TOOL_TYPES`
  (`email`, `calendar`, `tasks`, `github`). `runner.py` imports them at all
  credential sites (auto-enable, manual and auto-select loading — the two
  duplicated load blocks collapse into one `_load_user_credentials_map(db,
  user_id, tools)` helper — and the auto-select credential retention), and
  `session_service.py` and the tool drawer mirror the personal-account set so a
  session can pin a GitHub credential like an email one; the validation message
  is derived from the set. A `github` group in the auto-select `INTENT_KEYWORDS`
  (`github`, `repo`, `repository`, `pull request`, `branch`, `commit`, `issue`,
  `gitlab`, `merge request`) ranks the github tool for repository requests.
  `docs/user-guide.md` §6.2 and `docs/data-model.md` updated; no migration, no
  API or schema change. Guard tests in
  `backend/tests/test_credential_tool_types.py` fail if `CREDENTIAL_TOOL_TYPES`
  drifts from the `user_credentials=` dispatch in `_build_tool_callables` or
  from the factories' signatures.

- **A failed workspace approval insert is retried once, named, and surfaced to
  the user (Issue #721)** — in a workspace-bound session a mutating tool call
  could abort with `approval_state_error — the delegated action was not
  executed because its approval request could not be saved` when the
  `chat_run_approvals` insert failed transiently: the audit row carried only a
  bare error code, no approval card appeared, the user was never told, and the
  wording read like a denial, so the model reported the action as not
  permitted. `backend/src/agents/workspace_gate.py` now persists the pending
  row through `_persist_pending`, which retries the idempotent insert once
  after 0.25 s and, when the first attempt actually landed (the same
  `request_id` for the same tenant, session and tool), recovers that row
  instead of failing or duplicating it. A terminal failure raises
  `ApprovalPersistenceError` and the auto-approve, human-pause and
  grant-approval paths return a tool result that names the workspace action
  (`workspace shell command (workspace_exec)` /
  `workspace file change (workspace_write_file)`), marks `retryable=true` and
  carries `Underlying error: <Class: message>`; the failed audit row records
  the same detail in a new optional `error_detail` field
  (`backend/src/services/workspace_audit.py`, present only on failure rows, no
  migration). The gate also queues a `warning` SSE event
  (`code: workspace_approval_state_error`) that `run_agent_stream` drains after
  the tool batch and the chat UI shows as "A workspace action did not run"
  (`frontend/src/features/chat/components/ChatWindow.tsx`).
  `docs/remote-workspaces.md` §11.6 updated; tests in
  `backend/tests/test_workspace_gate.py`.

- **`./build.sh` preflights the helper release before Docker, and no longer
  reports the same tag twice (Issue #719)** — when the `phub-remote` helper
  assets for the version being built were not published yet (a tag pushed
  seconds before, with `Remote Helper Release` still running), `build.sh` only
  found out inside the builder stage of `docker build`, after the `apt-get`
  and `pip` layers, and the message suggested the workflow that was already
  running. `build.sh` now probes `releases/download/<tag>/SHA256SUMS` for each
  distinct tag form before the first `docker build` and exits non-zero in about
  a second, naming the tags it tried and printing the `gh run list` check and
  the exact `gh workflow run remote-release.yml --repo
  kainotomo/ph-agent-hub -f tag=<version>` command. A non-404 answer (rate
  limit, 5xx, no network) is a warning and the build continues — the in-image
  lookup stays the authority — and the probe is skipped when
  `PHUB_REMOTE_VERSION=` opts out of helper artifacts or when `curl` is not
  installed. The backend Dockerfile deduplicates the candidate list the same
  way, so a v-prefixed `PHUB_REMOTE_VERSION` (the `build.sh` default) no longer
  downloads the same URL twice and no longer reports
  `(tried 'v4.2.1', 'v4.2.1' and '4.2.1')`. Guardrail tests in
  `backend/tests/test_release_path.py` execute the Dockerfile's dedupe
  statements and drive the real `build.sh` with stub `curl`/`docker` binaries.

- **Backend image no longer re-pushes apt-get and Playwright layers on every
  version bump (Issue #717)** — since Issue #697 the final build stage copied
  the version-dependent `phub-remote` helper artifacts first, right after
  `FROM`, so every version bump invalidated every layer below it and each
  release re-pushed (and every deployment re-pulled) the `apt-get` runtime
  dependencies and the Playwright Chromium browser — hundreds of megabytes for
  a few MB of actual change. The helper `COPY` now sits last, after `COPY . .`
  and the `GIT_COMMIT` metadata, so a version bump invalidates only the
  application code layer and the ~17 MB helper layer. A comment on the final
  stage states the "version-dependent layers go last" invariant, and two new
  unit tests in `backend/tests/test_release_path.py` guard the ordering of both
  the final stage and the builder stage (which was already ordered correctly).

- **Helper release assets for bare version tags** — a release tagged `4.1.2`
  (without the leading `v`) never triggered `Remote Helper Release`, so the
  backend Dockerfile failed downloading the helper assets with a bare
  `curl: (22) ... 404`. The workflow now triggers for both `vX.Y.Z` and `X.Y.Z`
  tags, accepts a `tag` input to publish assets for an existing release, pins
  checkout/release upload to the resolved tag and overwrites assets on rerun.
  The backend Dockerfile tries the supplied release tag, its `v`-prefixed form
  and the bare version, and fails with the exact `gh workflow run` command if
  none exist. `infrastructure/build.sh` documents both forms while keeping
  `PHUB_REMOTE_VERSION=` as the no-artifacts opt-out. Guardrail tests live in
  `backend/tests/test_release_path.py`.

- **Workspace credentials documentation corrected (Issue #712)** —
  `docs/workspace-credentials.md` §1 incorrectly said a confined command could
  reach the network; it now documents the default Landlock network denial
  (TCP bind/connect from ABI 4, UDP from ABI 10, `--allow-network` opt-out).
  The decision record also documents the delivery verbs, preflight, error
  kinds and fallback handoff; `docs/user-guide.md` and `docs/admin-guide.md`
  describe the delivery ability and token permission requirements (classic
  `repo`/`public_repo`; fine-grained Contents, Pull requests and Releases
  write, plus Issues write for issue verbs).

## [4.1.1] — 2026-12-14

### Fixed

- **"Generate a new key" now generates a key (Issue #701)** — the button only
  re-selected the "generate" mode the SSH-key dialog already opened in, so the
  click sent no request and nothing changed. The dialog now performs the action
  it advertises: **Generate a new key** creates the Ed25519 key immediately and
  shows the public half, **Import a key** reveals the private-key field with
  **Install key**, and a failed request is reported inside the dialog while it
  stays open for a retry.

## [4.1.0] — 2026-12-14

### Added

- **Fully capable sub-agents (Issue #706)** — a `subagent` persona can carry a
  standing `workspace_grant`: `off` (default, read-only workspace), `write`
  (file mutations inside the workspace root) or `full` (writes plus shell
  commands). Under a grant a delegated child no longer pauses for approval:
  the hub mints the single-use workspace token, executes the action once and
  records an approved `chat_run_approvals` row plus an audit row under the
  session user (policy `delegation_grant`). The child receives the tool result
  and keeps iterating, so delegated work reads, edits, runs commands and
  verifies in one run. `max_steps` is now a per-persona tool-round cap
  (1–500, falling back to `SUBAGENT_MAX_STEPS`). Docs:
  `docs/admin-guide.md` §7.4, `docs/remote-workspaces-gate.md`.

- **GitHub issue, PR, commit and CI verbs (Issue #705)** — `get_issue`,
  `update_issue` (state, title, body or the complete label list),
  `list_commits`, `get_pull_request` and `list_workflow_runs` join the GitHub
  tools, bound by the same PAT and repository allowlist. Closing an issue,
  checking CI, reading a pull request or listing commits is now a tool call
  instead of `gh`/`git` inside a workspace that deliberately holds no
  credential; GitLab refuses these verbs explicitly instead of failing
  obscurely.

### Changed

- **Workspace approval gate recognises delegated runs (Issue #706)** — the
  gate marks each wrapped workspace tool with its connection's review mode, so
  a persona's grant decides exactly which gated tools a child receives: the
  child's pool expands the workspace MCP container into individual tools and
  withholds the ones outside the grant instead of handing over a tool it can
  never use. A child runs in a non-pausable workspace context; an uncovered
  gated call is refused with `approval_outside_grant` (or
  `approval_unavailable` with no grant) and audited, never raised into the
  delegation.

- **Confinement hint in remote workspace results (Issue #705)** — when a
  command running in a workspace exits non-zero and names a path the Landlock
  ruleset keeps out of reach, the tool result gains one trailing line saying
  so: the `Permission denied` users met on `~/.config/gh`, `~/.ssh` or
  `~/.aws` is the confinement working, not a file-permission problem. A note
  only — the exit code, the output and the audit record are unchanged. The
  decision, the refused alternatives and the per-operation capability map are
  recorded in `docs/workspace-credentials.md` and `docs/user-guide.md`.

- **MinIO image source (Issue #699)** — `minio/minio` is no longer available on
  Docker Hub. Both compose files now pin the third-party `elestio/minio` by
  digest (the same MinIO release and binary as the previously cached image),
  and CI uses the same digest. `docs/deployment.md` records the source, digest,
  release and a backup/restore/cutover/rollback runbook, and a regression test
  keeps CI and compose from drifting.

### Fixed

- **A blocked sub-agent no longer discards its work (Issue #706)** — an
  approval request, a step-cap hit, a timeout or a cancellation now returns a
  structured result to the parent: the child's accumulated `partial_output`,
  a named `reason`, `steps_completed`, `tools_used`, the `withheld_tools` and
  a `guidance` line saying what to do next. The `subagent_error` transcript
  event carries the reason, and the child's system prompt states its
  capabilities (and, for a read-only child, the exact edit-instruction format
  the parent can apply).

## [4.0.0] — 2026-12-12

This release completes the remote-workspace epic (#688): remote execution is
enabled by default, the hub installs and keeps the helper current on each
workspace host, and remote commands and file edits are approval-gated and
audited.

### Added

- **Remote workspace connections (Issue #692)** — a tenant-scoped connection
  object for one machine + SSH user + root directory, with personal ownership
  or admin-shared visibility. Per-user SSH keys are stored encrypted at rest
  with `EncryptedText`; a shared connection never reuses another user's key.
  New `/api/workspace/connections` CRUD, key management, explicit host-key
  pinning/test and enable/disable endpoints, a managed `type="mcp"`
  `config={"connection_id": …}` Tool row per connection, and a single
  `sessions.workspace_connection_id` binding managed through
  `PUT /chat/session/{id}/workspace`. The chat UI gains a workspace picker,
  an active-workspace badge and an empty state; Account Settings gains the
  connection/key/test UI. Disabling a connection cancels its live runs through
  the existing run registry. Docs: `docs/remote-workspaces.md`.
- **phub-remote walking skeleton + validation gate (Issue #693)** — a
  first-party static Linux helper (`remote/`) that runs as
  `ssh <host> -- phub-remote mcp`: MCP over stdio, Landlock + rooted
  `openat2` confinement, `exec`/`read_file`/`write_file`/`search`/
  `git_status`/`git_diff`, progress and process-group cancellation,
  `run_start`/`run_output`/`run_cancel` handles, and a `0600` persistent
  cwd/env state file. Hub integration is enabled by default through
  `WORKSPACE_REMOTE_EXECUTION_ENABLED` (set it to `false` to disable) and
  builds one `MCPStdioTool` per bound session; auto-select force-retains it. The backend image gains
  `openssh-client`; the helper is a checksummed release artifact that the hub
  bakes into the image and installs remotely (Issue #697). CI builds
  linux/amd64 + arm64, runs the escape suite and publishes
  the gate transcript. The execution plane is enabled by default; operators can
  disable it with `WORKSPACE_REMOTE_EXECUTION_ENABLED=false`. Docs:
  `remote/README.md`, `docs/remote-workspaces-gate.md`.

- **Remote workspace command approvals + audit (Issue #694)** — plain chat
  runs can now pause for an explicit approval before a destructive remote
  command executes. A helper-side `destructive_shell/v1` policy refuses
  `exec`/`run_start` commands without a short-lived, single-use Ed25519 token
  bound to the connection, run, tool and exact command hash; the hub shows the
  command/workspace, persists the decision across reloads and audits every
  outcome. New `GET/POST /chat/session/{id}/approvals` routes, the
  `chat_approval_required` SSE event, a `paused` run outcome and the
  `chat_run_approvals` table. Every `exec`/`run_start`/`write_file` produces
  one `workspace.exec`/`workspace.write` audit row (never env values, output
  bodies or key material). The helper protocol is now `phub-remote/2`
  (upgrade required) and writes a local `0600` JSONL audit line. Docs:
  `docs/remote-workspaces.md`, `remote/README.md`.

- **Reviewable remote workspace edits (Issue #695)** — the helper now exposes
  `edit_file` and `delete_file`, returns a full-file `sha256` from
  `read_file`, and makes `write_file`/`edit_file`/`delete_file`
  compare-and-swap: an unread or changed file is refused with `stale_patch`
  and a bounded unified diff is returned for every mutation. A per-connection
  `review_mode` (`off`, `destructive` default, `always`) can pause overwrites,
  edits and deletes before anything is written; the helper keeps the exact
  proposed operation in a short-lived `0600` plan, the hub stores only the plan
  id/hashes plus an encrypted diff preview in `chat_run_approvals`, and an
  approval applies it exactly once through the hidden `apply_plan` tool.
  The chat gains a diff viewer for pending approvals and completed mutations;
  Account Settings gains the review-mode selector. New
  `workspace.write` audit fields cover operation, before/after hashes,
  additions/deletions and the approval outcome. Helper protocol is
  `phub-remote/3`. Docs: `docs/remote-workspaces.md`, `remote/README.md`.

- **Automatic remote helper install/update (Issue #697)** — the backend image
  bakes in the pinned `phub-remote` release: `PHUB_REMOTE_VERSION=<tag>`
  downloads both Linux binaries and `SHA256SUMS`, verifies the checksums and
  writes `VERSION` in `/opt/phub-remote`. On the first workspace operation of a
  session, and on every connection test, the hub asks the remote host for its
  platform and its current `phub-remote --version`; when the remote build is
  missing or stale it pushes the matching artifact over the connection's
  verified SSH session and installs it, and a matching version/checksum is a
  no-op. Verdicts are cached per connection for an hour and a failed install is
  remembered for five minutes. A failure fails open: `last_error` is recorded,
  one `workspace.helper_install_failed` audit row is written and the MCP tool is
  still built. A successful install/update writes `workspace.helper_installed`,
  persists `helper_version`, `helper_protocol`, `helper_sha256`,
  `helper_installed_at` and `helper_checked_at` on the connection (returned by
  the connection API) and adds migration `d9e3f4a5b6c7`. New settings:
  `WORKSPACE_HELPER_AUTO_INSTALL`, `WORKSPACE_HELPER_ARTIFACT_DIR`,
  `WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS`, `WORKSPACE_HELPER_RETRY_SECONDS`
  and `WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS`; auto-install can be turned
  off to restore manual installation. Docs: `docs/remote-workspaces.md`.

### Changed

- **Remote file writes now require a pre-image hash (Issue #695)** —
  overwriting an existing file with `write_file` requires the `sha256`
  returned by `read_file`; `edit_file` and `delete_file` always require it.
  The model-facing remedy is included in the `stale_patch` error. Existing
  helper binaries are refused (`phub-remote/3`) and updated by the automatic
  installer (#697).

### Fixed

- **Dev frontend silently kept pre-upgrade dependencies (Issue #690)** —
  the development container keeps `node_modules` in an anonymous Docker volume,
  so after the 3.22.0 antd 5 → 6 upgrade a plain `docker compose up` kept
  serving antd 5 against antd-6 source. antd 5 ignores the new `Space`
  `orientation` prop, so vertical layouts (session-tool rows, notification
  switches, the connect-account modal buttons) rendered horizontally.
  `frontend/entrypoint.dev.sh` now re-runs `npm ci` whenever `package.json`
  and `package-lock.json` differ from the tree in the volume, and
  `docs/deployment.md` documents the volume behaviour, the recovery command and
  the version check.

---

## [3.23.0] — 2026-12-10

### Added
- **Per-session account selection for Email, Calendar and Tasks (Issue #687)** —
  a chat session can now pin its Email, Calendar or Tasks tool to one connected
  account. The choice is stored per session (none of the Account Settings, tool
  configuration or credentials change), it survives reopening the session and
  temporary→permanent finalization, and sessions without a selection keep
  today's behaviour of exposing every connected account.
- **Session account API** — `GET /chat/session/{id}/tool-accounts` returns the
  per-session `{tool_id: credential_id}` bindings and
  `PUT /chat/session/{id}/tools/{tool_id}/account` sets or clears one. Account
  options come from the existing `/credentials` list; no new tool rows, no
  reconnect and no data backfill are involved.
- **Session tool drawer account picker** — Email, Calendar and Tasks rows show
  an account dropdown once the tool is active ("All connected accounts
  (default)" plus each connected account, with the default marked). A brand-new
  chat buffers the picker choice locally and sends it with the first message,
  so the very first run already honours it.

### Changed
- **Schema** — `session_active_tools.credential_id` (nullable, FK to
  `user_tool_credentials.id`, `ON DELETE SET NULL`) with migration
  `f3a4b5c6d7e8`. Disconnecting an account unbinds it; deleting the tool from
  the session clears the binding. Existing rows stay `NULL`, so every existing
  session keeps working unchanged.
- **Tool credential resolution** — when a session binds one account, the
  email/calendar/tasks factories receive exactly that credential in both the
  manual and auto-select build paths; a model-supplied `account_label` can no
  longer reach a different account, and a stale binding falls back to the
  default account with a warning.
- **Version metadata** — `backend/src/core/build_info.py` (`APP_VERSION`) and
  `frontend/package-lock.json` had drifted one release behind `package.json`;
  all three are now `3.23.0`.

## [3.22.0] — 2026-12-10

### Changed
- **Runtimes moved onto supported, non-EOL lines** — Python 3.11 → **3.14**,
  Node 20 → **24 LTS**. Node 20 reached end of life on 2026-04-30, so the
  frontend image had been building on an unpatched runtime since then. Python
  3.14 is the only interpreter line still receiving bugfix releases (3.11,
  3.12 and 3.13 are all security-only now), and it is what unblocks numpy 2.5
  and scipy 1.18, which publish wheels only for 3.12+. Python 3.15 was
  deliberately skipped: `markitdown` caps `requires_python` at `<3.15` and the
  resolver silently back-solves it to a March 2025 release instead of failing.
- **Frontend majors** — React 18 → 19, antd 5 → 6 (with
  `@ant-design/icons` 5 → 6, which is incompatible with antd 5 and must move
  together), `react-router-dom` 6 → 7, Vite 5 → 8, Vitest 4 → 5, jsdom 29 →
  31, `@testing-library/jest-dom` 6 → 8, `vite-plugin-pwa` 0.20 → 2,
  `react-markdown` 9 → 10, `react-syntax-highlighter` 15 → 16.
  `@testing-library/jest-dom@8` requires Vitest `>=5 <6`, and Vitest 5 plus
  jsdom 31 require Node ≥24.15 — the three only form a valid set on Node 24,
  which is why the runtime and toolchain moved together.
- **antd 6 API migration** — `Space` `direction` → `orientation` (37 sites),
  `Table` `size="middle"` → `"medium"` (5), `Divider` label position
  `orientation` → `titlePlacement` (5), `Drawer` `maskClosable` →
  `mask.closable` (1), and `ConfigProvider` `theme.cssVar` dropped from all
  three providers (CSS variables are the v6 default). Vite 8 ships rolldown,
  which rejected the object form of `manualChunks` with "manualChunks is not a
  function"; the vendor grouping is preserved as a function.
- **Unused dependencies removed** — `@refinedev/core`, `@refinedev/antd` and
  `@refinedev/react-router-v6` were imported by zero files (only a stale
  comment and a `vite` chunk entry referenced them). Removing them avoided a
  pointless Refine 5 + router-v7 migration.
- **Backend dependencies refreshed to the 2026-12 releases** —
  `agent-framework-core` 1.26.0 → **1.27.0** (kept exactly pinned: MAF marks
  breaking changes inside 1.x minors), plus `fastapi` 0.166, `openai` 3.66,
  `mcp` 2.3, `sqlalchemy` 2.1.10, `cryptography` 51, `pandas` 3.1.2,
  `playwright` 1.65.3, `weasyprint` 70, `pytest` 9.2 and the remaining floors.
  The duplicate `httpx` declaration is gone. Full analysis:
  [`docs/dependency-review-2026-12-10.md`](docs/dependency-review-2026-12-10.md).
- **Reproducible installs** — the new `backend/requirements.lock` pins all 162
  packages for the image platform; the backend image and all three CI jobs now
  install from it, and CI runs `npm ci` instead of `npm install`. The manifest
  holds floors only, so until now an image rebuilt on any given day silently
  installed newer code than the previous build.

### Fixed
- **Test harness path bug (pre-existing)** — `tests/test_tool_descriptions.py`
  imported `backend.src.…` (21 sites) while every other test file imports
  `src.…`. That fails whenever pytest runs from `backend/`, which is exactly
  how CI invokes it, so the file could never pass there.
- **antd 6 test environment** — jsdom implements neither `ResizeObserver` nor
  `IntersectionObserver`, both of which antd 6 uses for measurement; mounting
  any observed component previously threw `ResizeObserver is not defined`.
  Both are now stubbed in `test-setup.ts`, and the tests that asserted on antd
  internals were updated for v6's DOM (`.ant-select-selector` →
  `.ant-select-content`, `.ant-progress-inner` → `.ant-progress-body`, and
  pagination's click handler moving from `<li>` to the inner `<a>`).

### Known issues
- Two pre-existing failures remain and are unrelated to this change:
  `test_tool_descriptions.py::TestTypeCapabilities::test_calculator_capabilities`
  (expects the literal `"calculate"` in the capability list) and
  `test_ollama_client.py::test_build_custom_endpoint_client_defaults_placeholders_and_requires_url`
  (its regex does not match the actual "Custom endpoint provider requires a
  base_url" message).
- The suite is not reliable under `pytest -n auto`. Parallel workers share one
  MariaDB schema, so the RAG/upload tests intermittently deadlock
  (`(1213, 'Deadlock found when trying to get lock')`) and, before the fix in
  this release, poisoned the session event loop (`Event loop is closed`). The
  `asyncio.get_event_loop().run_until_complete(...)` calls that caused the loop
  poisoning are fixed; the remaining deadlock is test-isolation work
  (per-worker schema or a sequential run) and is tracked separately.
- Three further tests are **order-dependent**: they pass in isolation but fail
  in a full sequential run (`test_reasoning_only_round.py::TestZeroContentRoundWarning`
  ×2 and `test_tools_utilities.py::TestFetchUrlSecUserAgent::test_warns_when_sec_user_agent_is_noncompliant`).
  A module elsewhere in the suite leaves global logging/warning state behind.
  Unrelated to the runtime change — the same three pass on their own — but the
  polluter should be found and the global state restored.

## [3.21.0] — 2026-12-08

### Added
- **Model deletion impact confirmation** — deleting a model from **Admin Area →
  Models** now opens a confirmation dialog that shows the affected
  conversations and messages, workflow role bindings, embed/widget defaults,
  and any currently running sessions. The backend requires
  `delete_sessions=true` together with the confirmed session count, so a stale
  dialog or script cannot delete unseen conversations; a matching live run
  returns `409 sessions_running` without cancelling the run.

### Changed
- **Deleting a model now deletes the conversations that used it** — every
  session in the model's tenant that selected it or contains a message
  produced by it is deleted with its messages, uploads, memories, tags,
  autopilot runs and run history. Role bindings are removed, embed/widget
  defaults are cleared, and user/skill defaults are cleared. `usage_logs`
  remain as historical cost records.

### Fixed
- **Deleting a model used by sessions returned 500** — `delete_model` removed
  session/message references but not `model_role_bindings` or
  `embed_configs.default_model_id`, so the `models` delete violated a foreign
  key and surfaced as `{"detail": "Internal server error"}`. The deletion path
  now cleans both, and the affected sessions are removed through the existing
  session-deletion cascade.

## [3.20.1] — 2026-12-07

### Fixed
- **Multi-round usage accounting over-counted every turn (Issue #682)** — from
  3.18.0 the streaming runner added each provider usage sample to the turn
  totals, but MAF 1.22+ projects a run-cumulative snapshot from the second
  model round onward (tagged `merge_mode="replace"`). A 12-round turn was
  therefore billed and logged ~5× its provider aggregate (roughly `(N+1)/2`),
  tenant cost/balance deductions followed the inflated rows, and
  `AGENT_MAX_INPUT_TOKENS` plus the `context_pressure` warning fired at a
  fraction of their configured budgets. Absolute snapshots now contribute only
  their difference from the rounds already accounted within the same
  `agent.run` attempt (with a per-attempt baseline so a reasoning-only retry
  does not under-count), so `usage_logs.tokens_in`,
  `metrics.cumulative_input_tokens`, the live usage overlay and the budget
  footer equal the provider aggregate. `last_input_tokens`, `context_growth`,
  decode-token and average-cost telemetry again describe a single request's
  prompt instead of a cumulative total. Per-request providers (MAF ≤1.21,
  Anthropic's append-mode increments) still sum as before. A final
  reconciliation warning now reports a material disagreement between the
  streamed total and the run's `AgentResponse.usage_details`, and the admin
  guide states which counter the budget uses. Rows recorded on 3.18.0–3.20.0
  keep their recorded (inflated) values; history is not replayed.

## [3.20.0] — 2026-12-07

### Fixed
- **Auto-summarization deadlock at the context limit (Issue #681)** — a session
  that outgrew the model window could neither continue nor recover. Context
  decisions used a `characters / 4` estimate that undercounts Greek text and
  dense JSON by ~1.7×, so summarization triggered only after the request was
  already past the provider's limit; the summary request was itself unbounded
  (1,470,392 tokens against a 1,048,576-token limit) and a failed summary left
  no state, so every retry re-sent the same ~1M-token request. The runner now
  budgets in tokens with a conservative, content-aware estimator, sizes the
  summary input from the window (`CONTEXT_SUMMARY_INPUT_RATIO`, default 40 %)
  and splits it into batches (`CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN`), commits
  the `summarized` flags and the summary row atomically, and continues with a
  bounded, newest-first history when summarization fails instead of
  deadlocking. A mid-turn projection of the next round's prompt stops the turn
  with `stop_reason="context_limit"` before the provider rejects it; a provider
  rejection is classified as `context_length_exceeded` and memoized for that
  input so the identical failing request is not retried. The next turn
  compacts first and replays only the compaction budget's worth of history. A
  message that cannot fit even alone fails before any request is sent (HTTP
  413, `code="context_length_exceeded"`).
- **The current turn's user message was replayed twice** — the streaming path
  persists the user message before building context, so the replayed history
  block contained it and then the prompt appended `Current message: …` again.
  The just-persisted row is now excluded from the replay (Issue #681).
- **Summarization failure was silent** — it is now a `summarization_failed`
  `warning` stream event, a warning log line, and the `context_plan` part of the
  turn's `metrics` (window, budget, estimate, batch outcome and the
  `context_length_hit` / `context_limit_reached` flags). The manual
  `POST /session/{id}/summarize` endpoint uses the same bounded, atomic path and
  reports a context-size failure distinctly from a provider failure.

### Changed
- History replay is packed newest-first against a token budget instead of
  slicing the tail of a character string; when nothing is truncated the output
  is unchanged. `context_stats["history_messages"]` now counts only the
  messages actually replayed.
- The `metrics` part gains `context_plan`; `stop_reason` and `stream_end` can be
  `context_limit`; the `summarized` event still reports the number of messages
  compressed.

### Configuration
- New settings: `CONTEXT_SUMMARY_INPUT_RATIO` (0.40),
  `CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN` (4),
  `CONTEXT_SUMMARY_TIMEOUT_SECONDS` (180) and
  `CONTEXT_SUMMARY_SKIP_TTL_SECONDS` (3600).

### Notes
- The multi-round usage-accounting discrepancy recorded in Issue #681
  (per-round samples summed into a run-cumulative total) is **not** changed
  here; it is tracked in its own issue because it affects billing and session
  statistics. A provider-reported prompt size above the declared window is
  ignored for summarization triggering until that fix lands.

---

## [3.19.0] — 2026-12-04

### Added
- **Administrator impersonation** — admins can now impersonate an active
  manager/user from **Admin → Users**. `POST /admin/users/{id}/impersonate`
  returns a short-lived token that acts as the target, and a global warning
  banner shows who is impersonating whom with an **Exit impersonation** action.
  Managers and users cannot impersonate, and administrators, inactive users,
  and self-impersonation are rejected.
- **Impersonation audit trail** — starting/ending a session writes
  `user.impersonation_started` / `user.impersonation_ended`. Audited actions
  performed during impersonation keep the target as the actor and add
  `payload.impersonated_by = {id, role}` for the real administrator.
- **`IMPERSONATION_TOKEN_TTL_SECONDS`** (default 1800 seconds) controls the
  impersonation token lifetime.

### Security
- Impersonation tokens are body-only, short-lived, and never refreshable. The
  client refuses to call `/auth/refresh` while impersonating, so a 401 ends the
  session instead of silently restoring admin privileges.
- The session is memory-only: a page reload restores the administrator session.
  Target deactivation/deletion or promotion to admin also ends it.
- React Query caches are cleared on both identity switches to prevent data from
  one identity leaking into the other.

### Changed
- JWT documentation now covers the `imp`/`act` claims, the impersonation TTL,
  and the admin-guide documents the feature and its limitations.

---

## [3.18.0] — 2026-12-01

### Added
- **DSH-parity session statistics** — the chat footer now reports model rounds
  (`steps`), per-round first-token latency (`avg_ttft_ms`), decode-only TPS, and
  LLM time measured per model round, matching the DeepSeek Harness definitions.
  `tool_steps` retains the old tool-batch count, and `timing_model` names the
  source (`round`, `turn`, `workflow_executor`, `mixed`, `none`) so legacy and
  workflow turns are never silently compared with round-based ones.
- **Live session statistics** — the runner publishes an in-flight usage overlay
  to Redis (`session:live_usage:{session_id}`); `GET
  /chat/session/{id}/usage` merges it until the assistant row is persisted,
  with a `message_id` race guard and a 15-minute freshness guard. The footer
  also refreshes on `step_complete`.
- **Provider-normalized token buckets** — `agents/usage_buckets.py` normalizes
  Anthropic's cache-qualified keys (including cache writes), OpenAI Responses'
  `openai.cached_input_tokens`, OpenAI Chat's `prompt/cached_tokens`, and MAF's
  standard keys into disjoint input/cache-read/cache-write/output buckets. The
  usage API exposes `cache_write_tokens`; the token popover shows a cache-write
  row when the provider reports one.

### Changed
- **Session usage semantics** — `turns` counts persisted assistant turns (a
  user message whose run never produced an assistant row no longer inflates
  it); `steps` is the model-round count; `avg_ttft_ms` and `tps` are `null` for
  legacy/workflow timing instead of presenting the old per-turn first-text
  figure as TTFT. The `SessionUsageResponse` docstring and the user guide
  document each measure.
- **Context indicator source** — `GET /chat/session/{id}/context` returns
  `source` (`provider`, `estimated`, or `none`) and no longer falls back to the
  cumulative `tokens_in`, which could pin the ring at 100% after a long
  multi-round turn. The popover names the source and shows an em dash when no
  measurement exists.
- **Workflow statistics** — workflow turns report the number of executors
  actually invoked (not the static graph size) and executor wall time with
  `timing_model="workflow_executor"`; TTFT/TPS are not derived from them.

### Fixed
- **Parallel tools no longer make LLM time zero or inflate TPS** — LLM time is
  the sum of measured model-round durations, not `turn wall − Σ(tool
  durations)`, so overlapping parallel tool time cannot double-subtract.
- **Partial cache hits no longer display 100%** — the footer formats
  cache-hit percentage with enough precision to keep a 99.6% hit below 100%.
- **Anthropic/OpenAI cache accounting** — cache-read and cache-write tokens
  are counted on both streaming and non-streaming paths; `tokens_total`,
  `uncached_input`, and `cache_hit_percent` reconcile.
- **Sub-agent totals are consistent** — the finally block now folds child
  usage before snapshotting the persisted row, so the saved turn, usage log,
  and `message_complete` agree.
- **Budget-stop wrap-up calls are counted** — the extra tool-less model call
  adds one round, its wall time, and its tokens instead of disappearing.
- **Soft-deleted messages still count toward lifetime usage** — usage
  aggregation includes them; deleting a message no longer rewrites history.

---

## [3.17.0] — 2026-11-30

### Added
- **A connected account can be re-authorized in place (#676)** — Account
  Settings showed a **Reconnect** action only when the backend had already
  marked the credential `expired`, which never happened, so an expired Gmail or
  Outlook token left the account unusable until it was deleted and created
  again. Every connected account now carries a **Reconnect** action: Google and
  Microsoft accounts re-run the OAuth consent flow and the callback updates the
  existing row (merged tokens, `active` status) instead of inserting a
  duplicate, while IMAP, ERPNext, and GitHub accounts reopen their setup form
  prefilled with the saved non-secret settings and save over the same
  credential. The consent request now resolves the tool from the credential, so
  Calendar and Tasks reconnect asks for their own scopes instead of the Gmail
  fallback, and a denied or cancelled consent returns to the settings popup as
  a readable message rather than a raw JSON validation error. The settings API
  also exposes a provider-whitelisted `public_config` (never passwords, API
  secrets, or tokens) for those prefilled forms, and a connection test now
  keeps the status badge truthful without downgrading an account on transient
  network errors. ([#676])

## [3.16.3] — 2026-11-28

### Fixed
- **The sessions sidebar scrolls to the selected chat once, not again on
  every background refresh (#674)** — the auto-scroll effect depended on
  `sessions` and `rows`, and both get fresh identities on every sidebar
  render: the paged source rebuilds its array and the 3-second run-status
  poll re-renders the provider even when nothing changed. A smooth scroll was
  re-scheduled about 100 ms after each poll, pulling the list back to the
  active conversation while the user was scrolling it to pick another one.
  The sidebar now records the chat it last scrolled to and only scrolls when
  the selected id changes, so background refetches leave the list where the
  user left it. The first attempt still retries while a deep-linked chat
  loads or its collapsed folder is expanded, and collapsing the active
  chat's folder afterwards is left alone. ([#674])

## [3.16.2] — 2026-11-27

### Fixed
- **An export can now prove which build recorded a turn, and why context
  pressure fired (#672)** — the 3.16.0 export that opened the issue reported
  `context_pressure: true` beside `context_pressure_threshold: 20,000,000` and
  10,474,495 input tokens, and its metrics part had no `context_compacted` key
  although the recording build writes one. Both oddities are provenance
  failures rather than missing code: the export's `app_version` names the build
  that *exported* the session (Issue #659), so an old session exported by a new
  build reads as a new build that omitted keys. Every turn's metrics part now
  carries its own `app_version`, plus `cumulative_input_tokens` and
  `context_pressure_at_input_tokens` — the counter the pressure threshold is
  compared against and its value when the event fired, `null` when it did not
  — so the flag can never again be read as true without evidence.
  `tokens_in` keeps its #595 behaviour (it may hold the final round's usage),
  so `avg_input_tokens_per_step` now divides the cumulative counter instead:
  the issue's turn is 111,431 tokens per step, not 3,297. ([#672])

### Changed
- **A truncated line-oriented read keeps a contiguous head instead of the text
  at each end (#672)** — the 40,000-character cap splits a 177 KB document into
  windows and the #657 marker tells the model to continue at a character
  offset, but every window also re-delivered the last ~20,000 characters as a
  tail: the same 176,825-character document cost 312,408 characters (1.77x)
  across its reads. Line-oriented results now keep ~95 % of the cap at the head
  and a 2,000-character tail (never more than half), so a forward page advances
  through the document; the same read is 5 pages and 1.04x in a test that
  walks it by the marker's own `continue_at`. Single-line payloads (JSON
  dumps) keep the half/half split, and caps at or below 4,000 characters are
  unchanged, so every #652/#657 behaviour a test pins stays where it was.
  ([#672])

## [3.16.1] — 2026-11-27

### Fixed
- **A run that triggers a browser notification now also lands in the bell
  (#669)** — the bell only stored runs the server considered unwatched (no
  live stream and at least 60 seconds old) or failed, so a short run that
  notified a hidden tab, or a run in another session, produced an OS
  notification with nothing to review or clear afterwards. When the browser
  actually shows a notification, the client now records the same outcome via
  `POST /api/notifications/run-finished` (user/tenant scoped,
  preference-gated, and deduplicated against the server's catch-up record for
  the same run) and invalidates the notification queries. The bell list also
  ignores the app-wide 60-second cache while open, so new rows appear without
  closing and reopening the panel. ([#669])

## [3.16.0] — 2026-11-27

### Added
- **Clear read notifications (#669)** — the notification bell now has a
  **Clear read** action next to **Mark all read**. It deletes every notification
  the user has already read — across all pages, not just the 20 shown in the
  panel — after a confirmation prompt, reports how many were removed, and
  leaves unread notifications (and the badge) untouched. The backend exposes
  `DELETE /api/notifications/read`, scoped to the signed-in user and tenant and
  returning the deleted count. ([#669])

## [3.15.6] — 2026-11-26

### Fixed
- **A compacted request no longer breaks the DeepSeek reasoning round-trip
  (#664)** — with `tools` present, DeepSeek thinking mode requires
  `reasoning_content` back on *every* assistant message in all subsequent
  requests, "even for turns where the model did not perform a tool call". The
  3.15.5 fix echoed it only on tool-call messages, which was not enough: in-run
  compaction replaces older tool-call rounds with synthetic `[Tool results: …]`
  assistant messages that never had reasoning, so any turn that compacted sent
  one assistant message without the field and the *next* request failed with
  `400 - The reasoning_content in the thinking mode must be passed back to the
  API`, aborting the turn after the tools had run (three consecutive
  productions sessions: `stream_end=abort`, `context_compacted=true`). The
  client now sends `reasoning_content: ""` on every prepared assistant message
  that has none while thinking is on — compaction summaries included — and
  nothing when thinking is off. A test runs real MAF compaction and asserts
  every assistant message in the projected request carries the field. ([#664])
- **A leaked DSML container no longer becomes the turn's answer, and an
  interrupted turn always says how to resume (follow-up to #579)** — two
  2026-11-27 sessions ended without a usable answer. A DeepSeek stream can leak
  a native DSML container whose sentinel (`｜｜DSML｜｜`) wraps a bare
  `< calls>` shell; stripping only the sentinel persisted `< calls>` as the
  answer, and because it counted as text the no-answer guard never fired. The
  sanitizer now removes the shell and repeats until stable, and the turn counts
  *visible* text, so a markup/whitespace-only round is concluded through the
  wrap-up instead of being reported as completed. Separately, the
  interrupted-turn wrap-up told the user to re-run the prompt from the top even
  though the saved state resumes on the next message; the conclusion now never
  advises a restart and always ends with "Send another message and I'll
  continue from where I stopped." ([#579])

## [3.15.5] — 2026-11-26

### Fixed
- **A DeepSeek tool-call round with no reasoning no longer 400s the next
  request (Issue #664)** — thinking mode requires `reasoning_content` on every
  assistant message that carries `tool_calls`, and the client only echoed it
  when there was reasoning to reconstruct. A round that emitted a tool call
  with no reasoning went back without the key and the following request was
  rejected with `400 - The reasoning_content in the thinking mode must be
  passed back to the API`; the tool had already run, so the turn died mid-run
  and was persisted through the interrupted wrap-up. The client now sends
  `reasoning_content: ""` for such a message when thinking is on (and nothing
  when it is off, where DeepSeek rejects the field). Found from the
  `stream_error` metric added in 3.15.4. ([#664])

## [3.15.4] — 2026-11-26

### Added
- **An aborted model stream records its cause in the export (Issue #661
  follow-up)** — a turn whose model stream dies mid-run is concluded through
  the tool-less wrap-up, so the outer producer never sees an exception: the run
  is persisted as interrupted, no error frame reaches the client, and the cause
  survived only in the server log. The `metrics` part now carries
  `stream_error` — `{type, message, code}` with the same code the run-terminal
  frame uses, or `null` on a clean turn — so a session file can explain a
  failed turn on its own. ([#661])

## [3.15.3] — 2026-11-26

### Added
- **A turn records the exact message it handed the model (Issue #661)** — a
  session stored one user message, but the string the model received was the
  contextualized one (and MAF could compact it further in-run), so an export
  could not tell a model failure from a message-fidelity failure: the three
  2026-11-26 runs of one session produced three different model-visible
  messages with nothing in the file to show which was real. Every new agent
  and workflow turn now persists six additive fields in its `metrics` part,
  computed from the exact string passed to `agent.run(...)`: `user_message_chars`,
  `user_message_sha256`, `user_message_head`, `user_message_tail`,
  `history_messages` and `contextualized`. Head *and* tail are kept (200
  characters each) because the observed loss was at the end of the message; the
  hash covers the whole string, never the preview. For a turn with no replayed
  history the hash is the stored message's; a contextualized turn deliberately
  hashes the agent input. The values ride inside the existing JSON content, so
  exports round-trip them and older exports still import. ([#661])

### Fixed
- **Compaction can no longer drop the user's message from the model's context
  (Issue #661)** — MAF's in-run token-budget fallback keeps only the last
  non-system message group, so a tool-heavy turn excluded the user's request
  first: the model reasoned about tool results and its own earlier rounds with
  no subject in context while the transcript still showed the request. The
  budget became reachable when Issue #652 clamped it to
  `COMPACTION_TOKEN_CEILING` (150K) for every window — a 1M-window model kept a
  700K budget in 3.14.x, where a 300K-token turn was never compacted. The agent
  and workflow step compaction now use `TurnInputPreservingCompaction`, which
  re-includes the request group after MAF's pass, and the turn records the new
  `context_compacted` metric so an export can distinguish a model that lost the
  thread from one that never had it. The early-stop wrap-up call had the same
  class of bug: it built `Original request:` from the first 2,000 characters of
  the *contextualized* prompt, so on a long conversation the real request was
  past the cut; it now receives the user's own message, clipped head+tail.
  ([#661])

## [3.15.2] — 2026-11-26

### Added
- **A first-class host file reader (`read_file`, Issue #658)** — the hub's only
  file reader was keyed by `file_id` (uploaded documents), so a file that lives
  on the host could only be read through a shell/MCP tool: capped at 40,000
  characters, decoding with the shell's code page (PowerShell 5.1 turned UTF-8
  into mojibake) and offering no `offset`/`limit`. The new built-in
  `read_file(path, offset=1, limit=..., encoding="utf-8")` pages a file by line
  with 1-based numbering, explicit decoding, `total_lines`/`total_bytes` and an
  exact `continue_at`. One call stays at 600 lines / 30,000 characters, below
  the model-context cap, so a page is never middle-truncated. It is registered
  only when `WORKSPACE_ROOTS` names an existing directory; paths outside the
  roots, `..` traversal, symlinks and non-regular files return a named
  `error_code` instead of an empty result. ([#658])
- **The session export names the build that produced it (Issue #659)** — the
  export root carried only `version` (the schema, 1), so triage could not tell
  which build wrote an export; the 2026-11-26 export had to be dated by
  inferring `TOOL_OUTPUT_CAP_MAX_CHARS` behaviour. Exports now also carry
  `app_version` (semver, from the single `APP_VERSION` constant FastAPI and the
  export share) and `commit` (short sha from the image build / deployment
  environment, falling back to git in a checkout, `null` when unknown).
  `version` stays 1 and the fields are additive, so old exports and the import
  path are unaffected. `infrastructure/build.sh` stamps `GIT_COMMIT` into the
  backend image. ([#659])

### Fixed
- **A truncated tool result now says exactly where to resume (Issue #657)** —
  `_truncate_tool_output()` kept the head and tail, but the marker only said how
  many characters were dropped: not the total, not the kept ranges, not the
  first dropped offset, not even whether the cut fell on a line boundary. A
  176 KB file read arrived as 40,041 of 176,825 characters with both cuts
  mid-line, and the model spent 3 of that turn's 7 tool calls probing for the
  boundary. The marker now reports the total, both kept character ranges and
  both continuation offsets — plus the line numbers and total line count for
  line-oriented text — and for line-oriented text both cut points are moved to
  line boundaries so the line numbers are exact for LF, CRLF and a file with no
  trailing newline. The cap, which results are truncated and the storage marker
  are unchanged; a test reconstructs the original from the kept slices plus the
  advertised offsets. ([#657])

## [3.15.1] — 2026-11-26

### Fixed
- **A clean model stream is no longer reported as interrupted (regression
  from #645)** — on Python 3.11, wrapping MAF's `__anext__` in
  `asyncio.wait_for` ran each call in a new Task with a copied context.
  Agent Framework's observability finalizer stores a ContextVar token across
  `__anext__` calls and resets it in a later one, so a clean
  `StopAsyncIteration` turned into `ValueError: ... was created in a
  different Context`. The hub caught that as `stream_end="abort"`, appended a
  bogus "response was interrupted" wrap-up (or persisted a turn whose metrics
  said abort), even when the model had finished with `finish_reason="stop"`.
  The watchdog now uses `asyncio.timeout()` (3.11+), which enforces the same
  deadline without leaving the current context. Observed in production on
  2026-11-25/26 in 7 runs; the fast-fail happened after a normal answer or
  between tool rounds. ([#645])
- **MCP results that arrive as a JSON string envelope are unwrapped too
  (follow-up to #654)** — the first #654 fix unwrapped dicts at the
  FunctionTool boundary, but an MCP tool returns `list[Content]` whose text is
  already a string. The production PowerShell server's
  `{"result": "Response: ...\r\n...Status Code: 0"}` therefore still reached
  the model and the transcript with the wrapper, the escaped `\r\n`
  sequences and the status line. Text envelopes with a `result`/`output` key
  are now unwrapped before the cap is applied, and legacy stored envelopes
  are rendered without the wrapper in the chat UI and exports. Structured
  single-key payloads such as `{"ticker": "BAC"}` are left alone. ([#654])

## [3.15.0] — 2026-11-26

### Changed
- **Caps now have absolute ceilings (Issue #652)** — every tool-output defence
  was proportional to the model's declared window, so a large-window model
  made them decorative: a 1M-token declaration bought a 200,000-character
  per-result cap and a 700,000-token compaction budget, and neither fired on
  a 47-round turn that reached ~300k tokens of context. `TOOL_OUTPUT_CAP_MAX_CHARS`
  (default 40,000) now caps one tool result independently of the window, and
  `COMPACTION_TOKEN_CEILING` (default 150,000) caps the compaction budget.
  Both are environment-configurable; `0` restores the old window-scaled
  behaviour. Models with no declared `context_length` keep the historical
  100,000-character fallback. ([#652])
- **Context pressure is now visible on every turn (Issue #653)** — a single
  turn spent 9.66M input tokens (98% cache reads) and ended with no signal at
  all, because `max_input_tokens` defaults to unlimited and `budget_warning`
  was gated on that dimension. The agent now emits a `context_pressure`
  stream event (and a warning log) once per turn when cumulative input crosses
  `AGENT_CONTEXT_PRESSURE_MULTIPLIER` × the model window (default 20), and the
  persisted `metrics` part records `avg_input_tokens_per_step`,
  `context_growth` (last prompt minus first prompt, in tokens) and the
  pressure flag/threshold. The admin guide now documents the recommended
  `max_input_tokens` for tool-heavy skills. ([#653])

### Fixed
- **MCP and other non-FunctionTool results are capped again (Issue #651)** —
  `_wrap_tool_with_output_cap` returned anything without a `.func` unchanged,
  so MCP-backed and externally registered tools never passed through the
  model-context cap. A PowerShell MCP tool returned 126,684 characters in one
  result, untruncated; that result alone was ~16% of the run's input bill and
  stayed in context for 35 rounds. MCP-discovered `FunctionTool`s are now
  wrapped after `connect()` (the same objects the Agent invokes), the
  truncation helper handles `list[Content]` as well as strings and dicts, and
  the existing truncation marker and `STORAGE_TOOL_OUTPUT_MAX_CHARS` storage
  clip apply to those results. ([#651])
- **Single-key tool-result envelopes no longer reach the model verbatim
  (Issue #654)** — a custom tool returning `{"result": "..."}` was JSON-
  serialised by MAF, so the model read the wrapper, every `\r\n` escape
  (10,550 of them, ~3.4% of the stored characters) and a trailing status line
  on every round, and the wrapper was re-sent with the rest of the history.
  A dict with exactly one string value is now unwrapped at the tool-result
  boundary (multi-key and error-shaped dicts are kept), so the model and the
  persisted transcript see the bare text. ([#654])

## [3.14.5] — 2026-11-26

### Fixed
- **Non-ASCII tool output and conversation export work again (Issue #649)** — tool results were stored as ASCII-escaped JSON, so Greek (and Cyrillic/CJK) text in `web_search` / `wikipedia_search` output rendered as escape sequences in the transcript and in exports. The storage formatter now serialises with `ensure_ascii=False`, and legacy compact-JSON outputs are decoded when rendered or exported, so existing conversations display correctly too. Separately, a non-ASCII session title made the JSON/TXT export raise `UnicodeEncodeError` while building the `Content-Disposition` header; the UI swallowed the 500, so “Download as JSON” did nothing. The export header now uses RFC 5987 (`filename*`) with a control-free ASCII fallback, the exported JSON is UTF-8 text, the client parses `filename*`, and a failed export shows an error toast. ([#649])

## [3.14.4] — 2026-11-25

### Changed
- **Models list shows the context window instead of pricing internals (Issue #647)** — the `/admin/models` table no longer shows the API Key, Max Tokens, Input Price and Output Price columns; it now shows each model's Context Window, formatted with thousands separators and `—` when unset. The removed values remain editable in the model form. ([#647])

## [3.14.3] — 2026-11-25

### Fixed
- **Long turns survive slow tools and never end silently (Issue #645)** — a
  turn that stalled while MAF executed a tool batch was killed by the single
  120s stream watchdog, and because the model had already streamed a one-line
  preamble (`turn_text_chars > 0`) the #642 "no answer text" guard never fired:
  the run was persisted as `completed` with the preamble and no answer, and the
  client offered neither an error nor a retry. The interruption had two
  causes. MCP tools never received a per-request timeout — they are not
  wrapped by the 90s `FunctionTool` execution timeout — so a hung MCP server
  kept the stream silent until the watchdog fired; they now get
  `MCP_TOOL_TIMEOUT_SECONDS` (default 180s) as MAF's `request_timeout`, which
  turns the hang into a normal tool error the model can react to. And the
  watchdog itself is now phase-aware: `AGENT_STREAM_IDLE_TIMEOUT_SECONDS`
  (120s) covers model silence, `AGENT_TOOL_PHASE_TIMEOUT_SECONDS` (360s,
  automatically floored above the configured tool timeouts) covers tool
  execution, `AGENT_MAX_TURN_SECONDS` (default 30 min, `stop_reason`
  `turn_deadline`) caps the whole turn, and the wrap-up model call is bounded
  by `AGENT_WRAPUP_TIMEOUT_SECONDS` (60s). On an unclean end the turn is now
  concluded through the wrap-up unless the round that was cut short had
  already rendered its answer and stopped normally, and the abandoned MAF
  stream is closed so an in-flight tool cannot finish an orphan side effect
  after the turn was reported.

## [3.14.2] — 2026-11-25

### Changed
- **Backend dependencies upgraded to the 2026-11 releases** — `sqlalchemy` 2.1,
  `alembic` 1.20, `cryptography` 50, `redis` 8, `a2a-sdk` 1.3, `pytest` 9 /
  `pytest-asyncio` 1.5, `playwright` 1.65, `weasyprint` 70, `edgartools` 6,
  `croniter` 7, `pandas` 3.1 and the remaining direct requirements. The
  `bcrypt<4.1` pin is gone: `passlib>=1.9.5` supports bcrypt 5.x and existing
  password hashes verify unchanged. The stale `openai<3` cap moves to `<4`
  (the dev environment already ran openai 3.x). `pytz` and `json-repair`, both
  imported by the code but only ever present transitively (or not at all), are
  now declared; the duplicated `httpx` / `pytest` entries and the
  contradictory `pytest-asyncio<1.0` cap are removed. Full analysis:
  [`docs/dependency-review-2026-11-25.md`](docs/dependency-review-2026-11-25.md).
- **`agent-framework` 1.26.0** — the aggregate `agent-framework` package is
  replaced by `agent-framework-core` plus the provider plugins the app
  actually imports (`agent-framework-openai`, `agent-framework-anthropic`) and
  `mcp` / `tenacity` for MCP tools. The unused `[all]` plugin set is no longer
  installed; among it `agent-framework-ag-ui`, which capped FastAPI below
  0.142.
- **pytest-asyncio 1.x loop scopes** — `backend/pytest.ini` now sets
  `asyncio_default_test_loop_scope` / `asyncio_default_fixture_loop_scope` to
  `session` (the engine is created at import time and must stay on one loop),
  and the deprecated session `event_loop` fixture in `tests/conftest.py` is
  removed.

### Fixed
- **A turn can no longer end with no answer text at all (Issue #642)** — the
  #639 retry only covered a round with reasoning, no text and *no* tool
  activity on a cleanly exhausted stream, so two shapes of empty turn still
  slipped through: a round that ended on `finish_reason=tool_calls` and never
  received a tool result (the execution raised, the stream aborted, an approval
  stalled), and a stream that ended uncleanly (provider error, idle timeout,
  client disconnect) before the round was classified. Both left the turn with
  zero answer characters, and because the reasoning segment is still persisted
  the run was reported as `completed`: the client showed an empty bubble and
  offered no retry. The loop now counts round tool results as well as tool
  activity, treats a tool call that received no result as degenerate and gives
  it the same one-shot #639 nudge retry, and never re-drives a model after an
  unclean end (the aborted round may have been mid-write) — it concludes
  through the tool-less #579 wrap-up instead. A turn that produced no answer
  text at all sets `stop_reason="no_answer"` and is concluded the same way, and
  the terminal state now requires non-empty answer text before it may report
  `completed`, so a reasoning-only message becomes `failed` / `empty_output`
  and the client offers a retry. `finish_reason` is closed per model round
  instead of being carried over from an earlier round, and the per-message
  `metrics` part also carries `stream_end` (`clean` / `abort` /
  `idle_timeout` / `loop` / `budget`), `rounds`, `attempts`,
  `pending_tool_calls_at_end`, `final_round_finish_reason` and `stop_reason`.
  ([#642])
- **A reasoning-only round no longer ends the turn as `empty_output`
  (Issue #639)** — a thinking model could finish a turn having streamed only
  `reasoning_content`: the final round carried no text and no tool call, so
  the loop closed the turn and the terminal path reported *"The run ended
  without producing or persisting an answer"* with nothing retried and no
  reason recorded. The streaming loop now accounts for every model round
  (closed by the provider's `finish_reason` chunk), recognises a round that
  produced reasoning but neither text nor a tool call, and retries it once
  with a directive nudge that resumes the run — the retry is fed the run's
  own conversation (assistant rounds, tool results and the reasoning-only
  reply) plus the nudge, so it continues instead of restarting. A second
  degenerate round falls back to the #579 tool-less wrap-up, so the turn never
  ends on an empty bubble. The per-message `metrics` part now persists
  `finish_reason` (so `length` vs `stop` is answerable after the fact), the
  provider usage totals behind the turn, and `reasoning_only_retried`; a
  warning records the model id, `finish_reason`, reasoning size and effective
  `max_tokens` whenever a round ends with no content and no tool call.
  ([#639])
- **Reasoning keeps the whitespace the model produced (Issue #640)** — every
  streamed reasoning delta was passed through the DSML sanitiser, which
  unconditionally trimmed it. Reasoning arrives one token per delta, so every
  space and newline was deleted: the Thinking fold showed one run-on word
  salad per segment and each later round re-sent that fused text to the
  provider as `reasoning_content` (roughly 100k characters of it by the third
  turn of the reported session). The sanitiser now trims only when it actually
  removed markup, markup detection is checked before sanitising at all, and
  reasoning deltas are persisted and re-sent verbatim; the final answer is
  still trimmed when it is stored.
  ([#640])
- **The live response timer now reads as a clock (Issue #637)** — while a
  turn streamed, the header showed elapsed time as a minutes:centiseconds
  counter with an `s` suffix (65 s rendered as `65:00s`), which was hard to
  read past a minute. It is now a zero-padded `hh:mm:ss` clock (`00:01:05`),
  still shown only while the response streams. ([#637])
- **An enabled subagent is no longer hidden, and `save_to` no longer uses
  the run's session (Issue #635)** — a persona created and enabled for the
  tenant could still never reach the model: Auto Tool Selection built its
  candidate pool from `enabled` alone, a subagent row scored ~0 against the
  message, and the Top-K cut dropped it unless the session had it active.
  Auto-select now builds its pool through `list_tools`, so the same
  Public-or-group rule as the session drawer applies (a private, ungrouped
  tool is not auto-selected for a user outside its group); accessible
  subagent personas are force-retained outside the Top-K cut, delegation
  intent keywords are ranked, and the retained/excluded names are logged.
  Separately, `save_to` wrote through the runner's shared `AsyncSession`, so
  its commit could flush stale `file_uploads` state and raise
  `StaleDataError`; each save now uses a short-lived session of its own
  (the lock still serialises the quota check + insert). File reads built by
  the runner use a fresh short-lived session too, so a save committed on
  another session is visible to `read_file_content` in the same turn
  (MariaDB's REPEATABLE READ snapshot would otherwise hide it). New subagent
  tools default to Public (backend and admin form) so they are activatable
  without an extra group step, a failed delegate build now emits a
  `warning` SSE event (`subagent_delegate_build_failed`) instead of only a
  log line, and the admin/user/streaming docs describe the full activation
  chain. ([#635])
- **A streamed answer is no longer lost when the turn's DB session fails
  (Issue #634)** — after a long chat the response could stream to the end and
  then be replaced by *"The response failed / The run ended without producing
  or persisting an answer"* because the terminal path raised while reading an
  expired `cfg.model` attribute **before** persisting. The value was a
  tool-write failure (e.g. a parallel `save_memory` batch) that left the
  shared `AsyncSession` in `PendingRollback`; every later ORM read on it
  failed. The terminal path now uses plain-value snapshots taken before the
  agent runs, persists against a fresh session with one retry, converts a
  produced-but-unsaved answer into a distinct `persist_failed` outcome (never
  `empty_output`), and heals a poisoned session mid-run. Tool DB access for a
  turn is serialized so a batch cannot corrupt the session in the first
  place, background embeddings close their session, and the web client keeps
  the already-printed answer on screen for failed/lost runs instead of
  clearing it on close. ([#634])

---

## [3.12.0] — 2026-11-24

### Added
- **`save_to` on `extract_pdf` / `fetch_url` (Issue #626)** — both tools
  returned the whole document body, and MAF replays every tool result into
  each later step of the turn, so a filing read at call 12 of 55 was billed
  dozens of times (26% of one measured turn's input tokens). Passing
  `save_to="name.txt"` now stores the text in the existing tenant-scoped
  store (`file_uploads` + MinIO, via `create_text_upload`) and returns only a
  manifest — `file_id`, `chars`, `sha256`, a ≤500-char `preview` — with no
  `text` key. Saved documents are not RAG-indexed. Omitting `save_to` keeps
  the previous behaviour exactly. ([#626])
- **`read_file_content` can search and page (Issue #626)** — the built-in
  reader gained `pattern` (case-insensitive regex), `offset` and `limit`, so
  a 25k-character extraction can be answered with the half-dozen lines that
  matter instead of the whole body. Results report `matched_lines`,
  `total_lines` and `first_line`/`last_line`; a call with no new arguments
  returns the same shape as before. ([#626])
- **Admin bulk memory deletion (Issue #624)** — the admin **Memories**
  screen now supports selecting multiple entries (table row checkboxes on
  desktop, per-card checkboxes on mobile) and deleting them in one action via
  `POST /admin/memories/delete`. Admins may delete any entry; managers are
  limited to their own tenant, with missing or cross-tenant ids reported as
  skipped. Each deletion is audited as `memory.deleted`. ([#624])

### Fixed
- **A live run is no longer reported as lost during a long chat (Issue
  #632)** — the "Lost connection to the run / The run's lease expired before
  a terminal state was recorded." banner came from the read-path repair
  writing `lost` the first time a run's 6 s Redis lease was missing, even
  though the process kept working: an event-loop stall inside a synchronous
  tool call (or a Redis blip) starved the heartbeat, and the heartbeat task
  then stopped for good. The lease is now heartbeated from admission
  (covering auto-routing/attachment work), the TTL is 20 s, an expired key is
  re-acquired with the same run id unless another run already owns the
  session, and every run also refreshes `chat_runs.last_heartbeat_at` every
  5 s. A `running` row is only resolved to `lost` when both the lease and
  that durable heartbeat are older than `RUN_LOST_GRACE_SECONDS` (30 s),
  after a short confirm re-read; `/chat/runs`, the sidebar flags and
  `/run-state` keep reporting such a run as `running`, and the client can
  revive a `lost` view when the server confirms the same run is alive again.
  The synchronous yfinance/pdfplumber/WeasyPrint/BeautifulSoup calls in the
  tool handlers were moved to `asyncio.to_thread` so they no longer stall
  the loop at all. ([#632])
- **Deleting a session or a message left its RAG chunks searchable (Issue
  #628)** — `delete_uploads_for_session()` and `delete_uploads_for_message()`
  removed the `file_uploads` rows and the MinIO objects but not the chunks
  indexed from those files. The FK was `ON DELETE SET NULL`, so those rows
  were orphaned with `file_id = NULL`, could never be reclaimed (every delete
  path filters by `file_id`) and still answered `rag_search` queries for the
  whole tenant. Chunk cleanup now runs before every upload delete (session,
  message, temp/demo cleanup, single file), the FK is `ON DELETE CASCADE` so
  future paths cannot regress, and
  `scripts/backfill_orphan_rag_chunks.py` reports and removes pre-existing
  orphans without touching ad-hoc indexed text. ([#628])
- **The context indicator reported a turn's cumulative billing as the window
  in use (Issue #627)** — `GET /chat/session/{id}/context` read the assistant
  message's `tokens_in`, which the streaming runner accumulates across every
  model call in the turn, so any long turn pinned the ring at 100% (10.9M
  tokens on a 41-step turn) and the popover's breakdown mixed one-call and
  41-call figures. The runner now also records the final prompt's size as
  `last_input_tokens` in the message metrics part — workflow runs record their
  largest single-step prompt — and the endpoint prefers it, deriving
  `messages_tokens` from it so the breakdown rows add up. Messages stored
  before the field existed keep the cumulative fallback, and the turn total is
  still what billing and the usage toolbar report. ([#627])

## [3.9.1] — 2026-11-21

### Fixed
- **Embed widget's first message crashed (Issue #622)** — temporary
  widget/demo sessions were created with `active_tool_ids: null`, and the
  auto-select tool step called `set.update()` on that value, so any tenant
  with at least one tool failed with `TypeError: 'NoneType' object is not
  iterable` before the model ran. Creation now writes `[]` and every
  temp-session reader tolerates `null`, so existing Redis sessions keep
  working without a flush. ([#622])
- **Widget/demo follow-up endpoints returned 500 (Issue #622)** — both
  endpoints called the tenant-scoped Redis helper with only the session id;
  they now pass `(tenant_id, session_id)` and return `200 {"questions": []}`
  when nothing is stored. ([#622])
- **Unhandled backend errors returned plain-text 500s (Issue #622)** — a new
  app-level handler returns
  `{"detail": "Internal server error", "code": "internal_error"}` for any
  uncaught exception, keeping the traceback in the server log instead of
  exposing it (or a body the widget cannot parse) to clients. ([#622])
- **Embedded chat called user-only endpoints (Issue #622)** — guest sessions
  no longer request `/models`, the session usage toolbar (`/usage`,
  `/context`), per-message uploads, or lazy step bodies, eliminating the
  console's 401 noise. Non-JSON errors now surface as readable messages
  instead of `SyntaxError: Unexpected token 'I'`. ([#622])

## [3.8.0] — 2026-11-13

### Added
- **One composed session runtime view** — the backend now answers "what is this conversation doing?" in one place (`services/session_runtime.py`) instead of exposing Redis, MariaDB and the transport as three separate truths. A live lease wins, then the newest `chat_runs` row, then the short-lived completion marker; the result carries a monotonically increasing `revision`. `GET /chat/session/{id}/run-state`, `GET /chat/runs` and every session/sidebar/search response are built from that view, and session responses add `runtime_revision` so a list fetched before a run started can no longer overwrite a newer live state. The browser now applies "highest revision wins" instead of maintaining first-snapshot flags and finished-run tombstones.
- **Database-backed outcome fallback** — when the 90-second Redis completion marker has expired, the status snapshot reads the durable `chat_runs` row instead of reporting nothing (or a false `lost`).

### Fixed
- **Scheduled tasks could never run** — the scheduler loop read `settings.SCHEDULER_POLL_INTERVAL_SECONDS`, which was missing from `Settings`; the loop raised `AttributeError` on its first tick and died silently, so no scheduled task ever executed. The setting (and `SCHEDULER_CLAIM_TTL_SECONDS`) is now defined.
- **Scheduled tasks could double-run or be disabled forever** — the dedup guard cleared `next_run_at` with a non-atomic read-modify-write and only recovered on a successful run record. A due task is now claimed with a compare-and-swap `UPDATE` and its `next_run_at` is pushed forward by a claim window: concurrent replicas cannot both execute it, and a process killed mid-execution leaves the task due again (at-least-once) instead of never running.
- **A run orphaned by another replica kept reporting `running`** — the orphan sweep only ran on startup. It now also runs every minute, and `GET /run-state` repairs a stale unfinished row to `lost` on read when no live lease exists.
- **Deleting a conversation while its agent was writing** — session deletion now takes an exclusive lock (honoured by `acquire_run`), cancels the live run and waits for its lease to clear before deleting, then removes the lease, completion marker, cancellation flags and per-user index entry. Batch delete cancels and skips busy sessions with an `Agent is running` reason. Deleting a message is refused while a run is active, because it truncates every later message.
- **`chat_runs.message_id` could point at a deleted message** — a new FK (`ON DELETE SET NULL`, migration `f7a8b9c0d1e2`) keeps the durable record honest, and `finalize_run` verifies the assistant message exists before recording `persisted=true` (a missing row is downgraded to `failed/not_persisted` instead of failing the terminal write).

### Changed
- `GET /chat/runs` and the session responses include the runtime `revision`; the frontend status store, provider and polling hook order updates by it. `statusStreamReadyRef` and the finished-run tombstones were removed in favour of a per-session revision high-water mark.
- `SessionSeed`/`SessionData` gained `runtime_revision`.

---

## [Unreleased]

### Added
- **Session-scoped workspace access (Issue #711)** — a chat now carries its own
  access level and optional folder instead of inheriting only the connection's
  behaviour. **Ask every change** remains the default; **Read-only** lets the
  session read and run read-only commands while refusing every write;
  **Workspace write** shrinks the helper root, file tools and Landlock to the
  chosen folder and runs gated actions without a card; **Full access** allows
  the whole connection root after one confirmation. A connection's
  `max_session_access` ceiling (default `workspace`) is re-resolved on every
  run, so lowering it immediately downgrades live sessions. The gate audits the
  effective level and folder on every `workspace.exec`/`workspace.write` row,
  delegated child grants are clamped to the parent level, and the helper state
  key is now per session (a one-time cwd/env reset for existing sessions). The
  session payload and `PUT /chat/session/{id}/workspace` expose partial
  level/folder updates, and the toolbar/options panel disables levels above the
  connection ceiling. Docs: `docs/remote-workspaces.md` §3.1,
  `docs/user-guide.md`.
- **Authoritative session run state (Issue #604)** — the sidebar's "running" indicator is now backed by an authoritative Redis run registry instead of a browser-local set. A session can have at most one live run: sends, edits, regenerations and autopilot resumes acquire a lease (`run:{session_id}`, 6 s TTL, 2 s heartbeat) and a concurrent request is rejected with `409 session_busy` plus the active `run_id` **before** anything is persisted. Cancellation is addressed per run (`DELETE /chat/session/{id}/stream?run_id=`, stale ids are a no-op), and a run-scoped marker records `cancelled` even after the runner clears the session flag. Session, sidebar, search and single-session responses now carry `running`/`run_id`, computed with one Redis pipeline per page; the new `GET /chat/streams` multiplexed SSE stream seeds every client with a `status_snapshot` and emits `run_status` start/finish deltas, so a reloaded tab or a second tab/device shows the spinner without having started the run. A graceful shutdown releases this process's leases, and a crashed host stops looking busy after the lease TTL instead of five minutes. The sidebar also shows a per-device completion dot when a run finishes while its session is not being viewed (cleared on open). Live status is authoritative after its first snapshot: stale `running: true` values from an older session-list fetch can no longer resurrect a finished spinner (finished run ids are tombstoned, the list is refetched on transitions, and the seed effect is stabilized), and navigating to a session that is still running shows an **Agent is running…** banner with a Stop button until the reconnecting stream takes over. A finish also bumps a per-session completion revision that invalidates the chat’s `messages`/`session`/context/usage queries, and chat history is reconciled whenever the conversation mounts, so the final answer appears without a tab reload even when the run finished in another tab or while the conversation was closed. Live reconnect still uses the in-process stream bridge, so cross-replica event replay remains a follow-up. ([#604])
- **Progressive sidebar session loading** — the chat sidebar now fetches five sessions per folder group on first load (instead of the whole session list) and reveals five more per click with a **"Show N more sessions"** row. Two paged endpoints back it: `GET /chat/sessions/sidebar?per_group=5` returns each non-empty group's first page plus its full visible count, and `GET /chat/sessions/sidebar/group?group=<id|unfiled>&offset=&limit=` pages a single group. Folder header counts come from the server totals, search results are unaffected (all matches still shown), and the active session is surfaced even when it is outside the loaded pages (deep links, search, temporary chats). The legacy `GET /chat/sessions` still returns the full list but no longer computes the unused `last_message` preview.
- **Per-skill/template run budgets + observable step guard (Issue #595)** — configurable per-skill/template run budgets with global fallbacks: `max_steps` (integer 1..500) and `max_input_tokens` (integer >= 0, 0 = unlimited) on skills (existing `agent_config` JSON column) and templates (new nullable `agent_config` JSON column, migration `t7u8v9w0x1y2`), with precedence skill → template → global setting (`AGENT_MAX_STEPS` fallback for `max_steps`, `AGENT_MAX_INPUT_TOKENS` for `max_input_tokens`). Budgets are per agent invocation: autopilot internal turns each get the budget, the autopilot run-level `AUTOPILOT_MAX_TOKENS` is unchanged, sub-agent tokens are billed to the parent turn but not counted in its mid-run budget, and workflows are unchanged. Enforcement: at `ceil(budget * AGENT_BUDGET_WARN_RATIO)` a `budget_warning` stream event is emitted (once per dimension); at 100% the run stops and emits a `budget_exceeded` event (`kind` = `"steps"` or `"input_tokens"`), makes one tool-less wrap-up call, and appends a deterministic budget footer to the final text. `message_complete` now carries `input_tokens`, `output_tokens`, `cache_hits`, `steps`, `tool_calls`, `budget_exceeded` and the effective `budget`; the persisted per-message `metrics` part also carries `tool_calls`, `budget_exceeded`, `budget_kind`, `budget` and `budget_enforced`; and `GET /session/{id}/usage` adds `tool_calls` and `budget_exceeded_turns` alongside its existing token/cache totals. `steps` (model round-trips, a parallel batch counts as one) and `tool_calls` (individual tool executions) are now distinguishable. Non-streaming runs bind MAF's `max_iterations` to the effective `max_steps + 1`; a token-budget overage cannot interrupt the run mid-loop and is reported after the fact (`budget_exceeded=true` in metrics plus a short notice appended to the response), with `budget_enforced=false` recorded and a warning logged when the provider never reports usage mid-stream. ([#595])
- **Runaway-guard hardening + DSML sanitising (Issue #579)** — a tool-heavy turn could run away and then end abruptly with leaked DeepSeek special-token markup (e.g. `｜｜DSML｜｜ calls`). Two defects were fixed: the `AGENT_MAX_STEPS` guard in `_run_agent_stream` was nested inside the per-content loop, so it over-counted steps and its `break` never exited the stream (the run continued to MAF's own `max_iterations=40`, where MAF requests a final response *with tools disabled* and DeepSeek answers with raw DSML tool-call text); and the leaked markup was only partially stripped. The guard now runs once per update and genuinely terminates the stream, MAF's `function_invocation_configuration["max_iterations"]` is bound to `AGENT_MAX_STEPS + 1` in `get_chat_client`, a shared `strip_dsml_markers` sanitises both live `token` / `reasoning_token` deltas and persisted text, repeating identical tool calls end the turn early via `AGENT_LOOP_DETECTION_ENABLED` / `AGENT_LOOP_REPEAT_THRESHOLD`, and an early stop asks the model for a short tool-less wrap-up (falling back to a clear canned message) so the turn finishes cleanly instead of on an empty bubble. `AGENT_MAX_STEPS` default raised `15` → `50` (it never actually bound before, so the effective ceiling was MAF's 40; loop detection catches genuine repeats early, and the wrap-up keeps a capped turn coherent). ([#579])
- **Subagent Delegation** — a session's agent can delegate a focused task to a sub-agent that runs in its own context, so the work does not consume the parent conversation's context. Personas are tenant data: an admin creates a `subagent` tool whose config carries the child's `instructions` and a bound `model_role` (`@reasoning` / `@general` / `@fast`), with optional `tool_deny`, `temperature` and `timeout_s`, and the existing `approval_required` flag gates the delegation itself. The child's tool set is always a subset of the parent session's already-resolved pool — delegated tools are removed so nesting is exactly one level, approval-gated tools are withheld and reported, and an operator deny list subtracts further — so a persona can never grant a capability the session did not have. Progress streams as `subagent_*` SSE events and the child's reasoning and tool calls are persisted as a nested timeline on the delegate's tool result, rendered as its own fold in the transcript. Child token usage is billed with the parent turn. The `tools.type` enum migration refuses to run if the live column is missing any pre-existing value, rather than silently dropping them. ([#574])
- **Current session context** — the agent is told which conversation it is running in, so it can cite that conversation in its answers and in anything it writes downstream. A `## Current Session` block carrying the session id and canonical `{FRONTEND_URL}/chat/{id}` URL is injected into the system prompt directly after the platform identity, and admin templates may reference the running session with the `{{SESSION_ID}}` / `{{SESSION_URL}}` placeholders. Workflow step agents, which never receive the session system prompt, get the same block appended to their per-step instructions (as a config-only change, so checkpoint resumability is unaffected); resumed runs keep the same session id and URL. Every tool invocation is additionally seeded with `session_id` and `session_url` alongside `session_data`, so a writer tool can stamp provenance from `ctx.kwargs` without the model retyping the link. Sessions with no resolvable link — guest/widget and demo identities, or an unconfigured `FRONTEND_URL` — are reported as such rather than handed a URL that cannot open. ([#572])
- **MAF 1.19.0 Workflow Engine** — `workflow_based` skills now execute as multi-step, multi-model agent graphs via the MAF 1.19.0 Workflow API. Each step uses its own model configuration, progress streams as SSE `workflow_step` events, and per-step failures are reported without fallback to single-agent execution. Includes a two-step example workflow (`web_research_report`: research → report). ([#XXX])
- **Workflow Step Progress UI** — chat renders workflow step progress indicators (step name, status dot: started/completed/failed) inline in the chat view alongside other streaming events.
- **Process Steps Fold** — one collapsible fold per assistant response showing every step (reasoning, tool call, tool result) in exact order. Replaces the separate "Reasoning" and "Tool Activity" dropdowns. ([#538])
- **Bulk Move Chats** — select multiple chats in the sidebar and move them to a folder (or Unfiled) in one action, mirroring bulk delete. ([#526])
- **Chat Folders** — organise chat sessions into collapsible folders in the sidebar, with native drag & drop and a Move-to-folder menu. ([#526])
- **Parallel Tool Execution** — multiple independent tool calls run concurrently via `asyncio.gather`. Parallel batches count as a single step toward `AGENT_MAX_STEPS`. ([#447])
- **Self-Improving Agent** — agent learns from feedback, usage patterns, and outcomes to improve over time. ([#451])
- **Stream Resilience** — preserves partial response when user navigates away mid-stream; reconnects to live agent stream after page navigation. ([#455], [#457])
- **Agent Autopilot** — autonomous multi-turn execution without requiring user prompts. Supports pause, resume, and stop. Configurable turn and token limits for runaway protection. ([#446])
- **Background Tasks** — long-running agent execution with progress tracking, cancellation, and notifications. Runs independently of the user's current chat session. ([#449])
- **Scheduled & Recurring Tasks** — time-based autonomous agent execution with one-shot (datetime) and recurring (cron) schedules. Background polling loop checks for due tasks. ([#297])
- **Goal-Based Skills** — define objectives instead of prompts; the agent plans its own execution to achieve the goal. Skills now have a `goal_based` execution type. ([#448])
- **In-App Notifications** — persistent notification records for background task completion, scheduled task events, and other agent-triggered events. Bell icon with unread count badge. 
- **Auto Tool Selection** — LLM automatically selects relevant tools from the available pool. Configurable top-K (default 8) with random diversity sampling. ([#439])
- **Improved Sidebar** — redesigned sidebar navigation for better usability. ([#467])
- **Mobile Compatible Scheduled Tasks** — scheduled tasks view is now mobile-responsive. ([#466])
- **Mass Delete Chat Sessions** — admin can delete multiple chat sessions at once. ([#460])
- **Memory export, clear-all and merge** — `GET /memory/export` returns every entry
  (full values) as JSON, `DELETE /memory` clears the caller's memory, and
  `POST /memory/merge` folds near-duplicate entries into one. The chat Memory
  drawer gains **Export** and **Clear all** buttons plus a duplicate-key warning
  with a merge dialog. ([#569])
- **Memory growth policy** — new `MEMORY_MAX_ENTRIES_PER_USER` (default 500, 0
  disables) and `MEMORY_RETENTION_DAYS` (default 0 = disabled) settings bound the
  memory table. Pruning runs on every write path and only ever removes
  `source="automatic"` global entries; user-created entries are never deleted. ([#569])
- **Memory audit logging** — user-initiated memory create, update, delete, clear
  and merge now write audit-log rows (`memory.created`, `memory.updated`,
  `memory.deleted`, `memory.cleared`, `memory.merged`), matching the existing
  admin actions. Payloads never include the stored value. ([#569])

### Changed
- **Run status comes from the run registry (Issue #604)** — the old `stream:active:{session_id}` flag (300 s TTL, refreshed every 60 s) has been removed. `GET /chat/session/{id}/stream-status` and the session-list snapshot now read the run registry's lease, and cancellation flags carry the addressed `run_id`. This makes a crashed/cancelled run stop spinning in seconds and prevents a finished run from clearing a newer run's state. ([#604])
- **Configurable tool-output caps, with paging hints (Issue #584 follow-up)** — the
  storage cap is now `STORAGE_TOOL_OUTPUT_MAX_CHARS` (default raised `16,000` →
  `64,000`, `0` = store the full output) and the history-replay cap is
  `HISTORY_TOOL_RESULT_MAX_CHARS` (default raised `2,000` → `16,000`, `0` = replay
  the full stored result). They remain separate controls on purpose: the first
  bounds the JSON message row (and the Redis cache, exports and the chat API), the
  second bounds what a later turn replays into the prompt. A 118 KB `Get-Content`
  dump now keeps 1,084 of 2,000 lines in the transcript instead of 271, and the
  model sees ~16,000 characters of it on the next turn instead of ~2,000 from each
  end. The clip marker now ends with a paging instruction (`re-read with an
  offset/line range for the rest`, or `request the next page (offset/limit)` for
  list payloads), so a clipped read is a prompt to fetch the remainder rather than
  a dead end. Both knobs are documented in `infrastructure/env.example`. Note that
  MCP tools are not wrapped by the live `TOOL_OUTPUT_CAP_*` (they expose no
  `.func`), so setting the storage cap to `0` is only advisable when large dumps
  are expected and accepted.
- **Tool outputs are shaped at the source (Issue #584 follow-up)** — the output caps
  were clipping payloads that never needed to be that large, and a production run
  showed all three causes. `get_financials` now omits line items the provider has no
  value for instead of sending them as `null` (a balance sheet was ~20% null and
  16,108 characters — 108 over the stored cap) and reports `null_fields_omitted`, so
  an omitted key is not read as "no such field". `get_historical_prices` takes
  `fields` (`all` | `ohlc` | `close`), so a two-year weekly series for valuation
  multiples is ~7 KB instead of ~21.5 KB. `extract_pdf` takes a 1-based `pages`
  selection (`"150-160"`), so a 282-page annual report can be read by section instead
  of returning 211 KB of text that is then clipped — and its page separators now
  carry real page numbers instead of the literal `{n}`. On the storage side, a
  payload within 10% of the cap is stored whole: clipping has to save something to
  be worth losing a key. ([#584])
- **In-Sidebar Session Search** — session search now filters the left sidebar in place
  instead of opening a separate results drawer. The magnifier icon toggles an inline
  search field (scope: All / Title / Content / Tag, plus the `#tag` exact-tag form).
  Results keep folder grouping: groups without matches are hidden, and the remaining
  groups are shown expanded. Filtered rows carry matched-field badges, and queries are
  debounced so the list updates
  as you type. The old right-side `SessionSearch` drawer was replaced by
  `SessionSearchBar` and the `useSessionSearch` hook.
- **Microsoft Agent Framework 1.12.1 → 1.19.0**, now pinned exactly in `backend/requirements.txt`
  (`agent-framework==1.19.0`). The dependency was previously unpinned, so image builds could silently
  resolve a different framework version than the one that was tested. `openai` is held at `>=2.25.0,<3`
  because `src/models/deepseek.py` relies on a deep OpenAI type path.
- Test suite result is unchanged from the pre-upgrade baseline (2 pre-existing failures, 1866 passed,
  5 skipped).
- **MCP behaviour changes** in the framework: server-initiated *sampling* requests are now denied by
  default, and framework-created MCP HTTP clients no longer persist response cookies. MCP servers
  configured in PH Agent Hub are unaffected (their HTTP client is caller-supplied).
- **Ordered reasoning segments** — assistant reasoning is now stored as ordered `reasoning` parts
  interleaved with tool events at the position it occurred, instead of one concatenated part at the
  front of the message content. No API, database, or UI change; existing messages remain valid. ([#537])
- **Session Usage Toolbar** — a session-level usage toolbar now renders below the message input with (a) session statistics — turns, steps, tok/s, with a popover showing LLM time, tool time, average TTFT, and TPS; (b) token usage — total, cache hit %, uncached input, cached input, and output; (c) the context ring moved from the chat top bar into that toolbar and its popover now shows a context breakdown (system prompt, tool definitions, messages); and (d) the per-response token chip was removed from assistant messages because it presented a truncated per-message count as a precise measure. ([#531])
- **Lighter chat history loading** — the chat view requests 10 messages per page instead of 50, so long conversations open with far less content in the browser. Older pages still load on scroll-up, and the API's `limit` contract (default 50, max 100) is unchanged. ([#536])
- **On-Demand Step Details** — the message list no longer ships reasoning and tool-result bodies. Bulky parts are collapsed to a short preview (`{ chars, summary }`) and the full body is fetched only when a step is expanded, keeping long thinking traces out of the initial payload. ([#539])
- **Workflow definition identity and edit policy** — `WorkflowDefinition.key` must match the module's `MAF_KEY` and is immutable (renaming is a create, not an edit); step `id` must be a non-empty, whitespace-free executor identity; and a new derived classification (`unchanged` / `config_only` / `topology`) states which edits leave paused runs resumable and which cannot be resumed. ([#551])

### Fixed
- **A finished run no longer leaves the chat view "thinking" (Issue #616)** —
  the chat view's "AI is thinking…" placeholder and Stop control were gated on
  the SSE transport's `streaming` flag, while the sidebar used the polled run
  registry. `@microsoft/fetch-event-source` resolves silently when the tab
  aborts a stream and never calls `onclose`, so the watchdog stall path and the
  `stream_resync` path left `streaming` stuck at `true` forever (the #609
  terminal banner was suppressed by `!streaming`), and a session switch could
  leave the previous session's watchdog armed. The client now handles the
  backend's mandatory `run_terminal` frame, settles the local transport on
  intentional aborts, ignores callbacks from a superseded stream, gates the
  thinking/terminal UI on the run-state machine, and reconciles the visible
  conversation from `GET /run-state` when the status store reports its run
  finished (plus on tab visibility). A reload is no longer needed.
- **Parallel sessions no longer contend on MCP tool rows (Issue #613)** —
  session tool resolution used to inject `_allowed_tool_names` into the shared
  `Tool.config` in memory to pass the active-tool filter to the MCP builder.
  SQLAlchemy's autoflush then wrote that internal key to the `tools` row on the
  builder's next query, and because an agent run holds one long-lived session,
  the row lock survived for the rest of the run; a second session resolving the
  same MCP server waited for `innodb_lock_wait_timeout` and failed with
  `(1205, 'Lock wait timeout exceeded')`. The filter is now passed as an explicit
  `allowed_tool_names` argument through `_build_tool_callables` and
  `build_mcp_tool_callables`, so resolving tools is read-only; the internal
  config key is neither written nor read. ([#613])
- **Live answer text no longer freezes mid-stream (Issue #600)** — the
  `displayMessages` memo in the chat view read `streamingContent` without
  listing it as a dependency, so after the first token it kept returning the
  array it had already built and the assistant's text stopped updating until
  `message_complete` refetched the persisted row. It looked intermittent
  because `streamingSegments` changes while reasoning streams, which happened
  to recompute the memo. The dependency is now declared, so text updates on
  every token. ([#600])
- **`fetch_url` no longer gets SEC 403 on sec.gov URLs (Issue #594)** — SEC's
  fair-access policy returned `403 Undeclared Automated Tool` for the tool's
  default User-Agent because it declared no contact address. Probing also
  showed that SEC rejects User-Agents containing a URL even when an email is
  present, so appending an address to the old string would not have worked.
  Requests to `*.sec.gov` now send
  `ph-agent-hub/1.0 (fetch-url tool; phalouvas@gmail.com)` by default and can
  be overridden per tool with the new `sec_user_agent` config key (or
  `user_agent`, which applies to every host); all other hosts keep the
  previous User-Agent unchanged. A non-compliant SEC User-Agent is logged as a
  warning, and the tool docstring points EDGAR work at the `sec_filings`
  tools. Verified against Realty Income's 2026 Q3 8-K index: 200 instead of
  403. ([#594])
- **`get_filing_text` returns the exhibit named in the URL (Issue #593)** —
  for a URL naming a specific document (an 8-K Ex. 99.1, an earnings release),
  the tool resolved the accession and returned `filing.text`, which is the
  filing's primary document — the 8-K cover. The result echoed the requested
  URL, so a caller asking for the earnings release received a plausible-looking
  document with no financial statements. A named document that differs from
  the filing's `primary_document` is now fetched from that exact URL and
  returned; index/viewer URLs and the primary document itself still use
  edgartools' cleaned text, so 10-K/10-Q output is unchanged. A failed exhibit
  fetch now returns an error instead of falling back to the cover, and the
  tool docstring states which document it returns. `get_filing_section` keeps
  its existing behaviour and is documented as extracting from the filing's
  primary/structured document. Verified on Realty Income's 2026 Q3 8-K: the
  Ex. 99.1 URL returns 56,837 characters of the release instead of the
  5,804-character cover. ([#593])
- **First-thinking process header no longer shows raw reasoning (Issue #591)** —
  while a turn's first reasoning was the only process step, the collapsed fold
  header rendered the first line of the raw thinking, then switched to
  "Thought for a while" once a tool step joined the turn. The header now always
  uses `summarizeProcess()` from the first reasoning token, so it reads
  "Thought for a while" / "Thought for a while - N tool calls" for the whole
  turn; the reasoning preview and body stay in the expandable Thinking row.
  Persisted reasoning-only messages get the same header. No API, schema, or
  stored-content change.
- **Session TTFT is labelled as time to first text (Issue #588)** — `ttft_ms`
  measures from turn start to the first streamed **text** delta, so it includes
  any tool execution (and reasoning) that ran before that text and can
  legitimately exceed `llm_ms`, which excludes tool time. The session statistics
  popover presented it as "Avg time to first token", which read as model latency
  and appeared to contradict LLM time. It is now labelled "Avg time to first
  text (TTFT)", and the metric's meaning is documented at the calculation and
  API aggregation sites. Stored values are unchanged, so existing sessions keep
  a consistent metric. ([#588])
- **An unanswered news feed is no longer reported as "no news" (Issue #587)** —
  `get_company_news` returned the same 71-character empty payload whether Yahoo
  had nothing to report, had changed the endpoint, or had failed outright, so a
  downstream report closed a material-events check on the strength of a feed
  that may not have answered. It now reports `provider_status` (`ok` | `empty` |
  `unparsed` | `failed`), the `route` that served the articles, the
  `requested_count`, and one `attempts` entry per route tried, so a caller can
  tell "the feed answered with nothing" from "the feed did not answer". A probe
  found the `ticker.get_news()` XHR endpoint answering HTTP 404
  `{"message":"Not Found"}` for every symbol — AAPL included — which `yfinance`
  silently turns into `[]`; the tool now falls back once to Yahoo's RSS headline
  feed (`rss_headline`), so `0700.HK` returns its 13 articles again. RSS
  articles carry no publisher name and no `tab` filtering, and a route that
  raised is reported as `failed` with the error instead of as an empty result.
  ([#587])
- **Tool results were clipped silently in stored messages (Issue #584)** — every
  tool result was hard-clipped at 4,000 characters with a bare `...(truncated)`
  before being stored on the persisted assistant message, so a five-row prefix of
  a twelve-row table read — to the model and to anyone replaying the transcript —
  as a complete five-row table. The model had no way to tell a cut list from a
  short one and reported the missing facts as sourced. The clip now states what
  it dropped: characters, plus lines for line-oriented output (the `Format-List`
  case) or records for list payloads, e.g.
  `... [truncated: 4,000 of 7,079 chars shown, 67 of 120 lines, cut mid-line]`.
  The budget itself was also raised `4,000` → `16,000` on production evidence: in
  a 30-day window 31% of all tool results were clipped, concentrated on the data
  tools (`get_financials` 95%, `get_stock_snapshot` 82%, `extract_pdf` 82%,
  `get_filing_text` 80%) rather than on page text, and 16,000 holds a full
  quarterly statement (8 periods × ~50 line items, ~14–16 KB) at ~1/6 of the live
  context cap. The 300-character history replay cap got the same treatment
  (`_extract_message_text` → `HISTORY_TOOL_RESULT_MAX_CHARS = 2,000`, head+tail
  with an explicit total): 74% of stored results are longer than 300 chars, and a
  simulation over 30 days of traffic showed 2,000 chars keeps the replayed history
  at ~11% of its 60%-of-context budget with the oldest-first truncation still never
  engaging. Clipping by records instead of characters and offering a continuation
  path remain as follow-ups. ([#584])
- **Multiple memories saved in one turn** — when the model emitted more than one
  `save_memory` call in a single parallel tool batch, only the first succeeded:
  the memory tools share the runner's single `AsyncSession`, and MAF executes a
  parallel batch concurrently, so later calls failed with
  `InvalidRequestError: Session is already flushing`. The memory tools now
  serialize their database access with a per-run `asyncio.Lock`, so every fact
  in a multi-fact request is persisted. ([#583])
- **Saved prompts with large content** — the Prompt Library failed silently when
  saving a prompt larger than ~64 KB: `prompts.content` was a MariaDB `TEXT`
  column (65,535-byte limit), so the insert raised a database error that the UI
  never surfaced. The column is now `LONGTEXT`, and a failed save shows an error
  toast and keeps the editor open instead of silently doing nothing. Existing
  prompts are unaffected.
- **Mobile chat header and usage row** — on phones the chat header now keeps
  Tasks, Scheduled and the new Options trigger on the same row as the
  notification bell (icon-only with tooltips; desktop keeps its text labels),
  and the session usage row below the message input no longer wraps: session
  statistics and token usage collapse to icon buttons that open the same
  popovers, while the context ring keeps showing its percentage. ([#573])
- **Workflow tool-role references** now resolve against the tenant's enabled tool **type** (the tools.type column) instead of the tool's display name, so the shipped web_research_report workflow runs for tenants that have Web Search enabled. ([#550])
- Search queries are now matched as a literal, case-insensitive substring of the selected field (e.g. `MC:xpar` returns only that session, `XXX:xpar` returns none). Wildcard characters (`%`, `_`) are matched literally. The stale FULLTEXT index `idx_sessions_title_ft` has been dropped. ([#541])
- Admin session deletion now works correctly. ([#460])
- Chat no longer auto-scrolls to the end when a response finishes while the user
  is reading earlier messages; a badge on the scroll-to-bottom button indicates
  the finished response. ([#521])
- Reasoning panel now stays collapsed by default during streaming and expands
  only when clicked, matching Tool Activity. ([#524])
- Context-window gauge is now accessible: visible percentage text, non-hue-only
  severity bands, and a warning icon at ≥75% usage. Relocated from the sidebar
  header to the chat top bar, hidden for unsent new chats. ([#530])
- **Relevance-ranked memory injection** — when a user has more global memory
  entries than `MEMORY_PROMPT_MAX_ENTRIES`, the injected entries are now ranked by
  embedding similarity to the current message instead of always being the newest
  ones. The candidate pool is bounded by the new
  `MEMORY_PROMPT_CANDIDATE_ENTRIES` (default 100) and can be disabled with
  `MEMORY_PROMPT_SEMANTIC_RANKING=false`. Below the limit the previous
  most-recently-updated ordering is kept, so no embeddings are computed for the
  common small-memory case. ([#569])
- **Memory value caps revisited** — the injected prompt block now truncates each
  value at 1000 characters (was 500) while the storage cap stays at 8000
  characters, and `list_memory` has its own self-bounded output
  (`MEMORY_TOOL_MAX_ENTRIES` = 100, `MEMORY_TOOL_MAX_CHARS` = 20000). A very large
  memory set can no longer be silently clipped by the runner tool-output cap: the
  tool reports `truncated`, `omitted` and a message instead. Full values remain
  available through the tool and the export endpoint. ([#569])
- **`/admin/memories` pagination is validated** — `page` must be ≥ 1 and
  `page_size` between 1 and 200, matching the other admin list endpoints. ([#569])
- **Admin memory list resolves user names** — the User column now shows the user's
  display name (falling back to their email, then a shortened id) instead of a raw
  UUID. ([#569])
- **`read_only` goal-based skills no longer write memory** — `save_memory` and
  `delete_memory` are stripped along with the other write tools, and the memory
  guidance block is omitted from the prompt so the model is not told to call a
  tool it no longer has. `list_memory` stays available. ([#569])
- **Temporary sessions no longer run cross-session retrieval** — temporary
  sessions are documented as leaving no trace, but the semantic retrieval of past
  conversation snippets still ran for them. It is now skipped, matching the
  persistent-memory block. ([#569])

---

## [1.25.1] — 2026-07-03

### Added
- **File upload session promotion** — temporary (guest/widget) messages are promoted to permanent sessions when a file is uploaded, preserving context. ([#445])
- **GitHub tool — expanded API coverage** — read/write capabilities for repositories, issues, and pull requests. ([#441])
- **GitHub personal account integration** — frontend UI for connecting personal GitHub accounts via OAuth. ([#434])
- **Auto tool selection improvements** — tools are now randomly loosened to improve selection diversity; ERPNext included in auto-select set. ([#439])
- **ERPNext per-user credentials** — users can connect their own ERPNext accounts via Account Settings, with tenant-level config as fallback. ([#432])

### Changed
- Version bumped to 1.25.1.
- `erpnext` added to auto-select tools list.
- Automatic tool callable filtering removed — all tools are available regardless of enabled state.

### Fixed
- Temporary session messages now persist correctly during file upload.
- GitHub token mocks updated in integration tests.

---

## [1.25.0] — 2026-07-03

### Added
- **GitHub tool — read/write API coverage** — full CRUD for repositories, issues, pull requests, and files. ([#441])
- **GitHub personal accounts** — frontend UI for OAuth-based personal GitHub account connection. ([#434])
- **Auto-select diversity** — random tool selection loosening for better coverage. ([#439])

---

## [1.24.3] — 2026-07-02

### Added
- `erpnext` included in auto-select tools list.

### Changed
- Version bumped to 1.24.3.

---

## [1.24.2] — 2026-07-02

### Changed
- Removed enabled-check for tool callables — all registered tools are now available to the agent regardless of their `enabled` flag state.
- Version bumped to 1.24.2.

---

## [1.24.1] — 2026-07-02

### Changed
- Enhanced ERPNext tool handling in modals.
- Version bumped to 1.24.1.

---

## [1.24.0] — 2026-07-02

### Added
- **Per-user ERPNext credentials** — users can connect their own ERPNext sites with distinct API keys/permissions via Account Settings. Tenant-level API key serves as fallback. ([#432], D-14)

---

## [1.23.0] — 2026-06-29

### Added
- **Stock Screener tool** — screen stocks using `yfinance` EquityQuery with configurable filters (market cap, sector, price, volume). ([#428])
- Stock Screener option added to ToolForm and ToolList UI.

---

## [1.22.5] — 2026-06-25

### Fixed
- **Mobile view hidden content** — hidden elements on mobile now display correctly. ([#422])
- **Android PWA installation** — resolved installation issues on Android Chrome. ([#421])

---

## [1.22.1] — 2026-06-22

### Added
- **A2A (Agent-to-Agent) Protocol** — full implementation of the Google A2A protocol (HTTP+JSON/REST binding). ([#404], [#406])
  - **A2A Server** — exposes ph-agent-hub agents as A2A-compatible agents via `/.well-known/agent-card.json` discovery. ([#404])
  - **A2A Client** — connect to external A2A agents as callable tools. ([#404])
  - **Task lifecycle** — `SUBMITTED → WORKING → COMPLETED/FAILED/CANCELED/INPUT_REQUIRED/AUTH_REQUIRED` state machine with Redis-backed cancellation and DB persistence. ([#411])
  - **INPUT_REQUIRED support** — agents can request user input mid-task; frontend displays inline prompts. ([#415], [#416])
  - **AUTH_REQUIRED support** — OAuth2 authentication trigger for task lifecycle. ([#417])
  - **Outbound OAuth2** — OAuth2 Authorization Code grant for connecting to remote agents. ([#418])
  - **A2A Call Logs** — admin UI page for viewing call history with pagination and filtering. ([#419])
  - **Resilience** — retry logic (configurable attempts, exponential backoff), timeouts (connect/read/stream), circuit breaker (configurable threshold/window/cooldown), observability via call logs. ([#409])
  - **Tool fidelity** — structured I/O, examples, and Part type support. ([#408])
  - **End-to-end tests** for INPUT_REQUIRED flow.
- **Frontend unit tests** — core chat components. ([#402])

### Fixed
- **Email Account Settings scrolling** — account settings page now scrolls properly. ([#405])
- **Auto model selection** — resolved issue where "Auto" model option could not be selected. ([#400])
- **Follow-up questions session validation** — follow-up question endpoint now properly validates session ownership. ([#395])
- **CI coverage threshold** — gradually raised `--cov-fail-under` for better quality enforcement. ([#381])

### Changed
- Version bumped to 1.22.1.
- A2A task records use DB-backed persistence with configurable TTL.

[#395]: https://github.com/kainotomo/ph-agent-hub/issues/395
[#398]: https://github.com/kainotomo/ph-agent-hub/issues/398
[#400]: https://github.com/kainotomo/ph-agent-hub/issues/400
[#402]: https://github.com/kainotomo/ph-agent-hub/issues/402
[#404]: https://github.com/kainotomo/ph-agent-hub/issues/404
[#405]: https://github.com/kainotomo/ph-agent-hub/issues/405
[#406]: https://github.com/kainotomo/ph-agent-hub/issues/406
[#408]: https://github.com/kainotomo/ph-agent-hub/issues/408
[#409]: https://github.com/kainotomo/ph-agent-hub/issues/409
[#411]: https://github.com/kainotomo/ph-agent-hub/issues/411
[#415]: https://github.com/kainotomo/ph-agent-hub/issues/415
[#416]: https://github.com/kainotomo/ph-agent-hub/issues/416
[#417]: https://github.com/kainotomo/ph-agent-hub/issues/417
[#418]: https://github.com/kainotomo/ph-agent-hub/issues/418
[#419]: https://github.com/kainotomo/ph-agent-hub/issues/419
[#421]: https://github.com/kainotomo/ph-agent-hub/issues/421
[#422]: https://github.com/kainotomo/ph-agent-hub/issues/422
[#428]: https://github.com/kainotomo/ph-agent-hub/issues/428
[#432]: https://github.com/kainotomo/ph-agent-hub/issues/432
[#434]: https://github.com/kainotomo/ph-agent-hub/issues/434
[#439]: https://github.com/kainotomo/ph-agent-hub/issues/439
[#441]: https://github.com/kainotomo/ph-agent-hub/issues/441
[#445]: https://github.com/kainotomo/ph-agent-hub/issues/445
[#446]: https://github.com/kainotomo/ph-agent-hub/issues/446
[#447]: https://github.com/kainotomo/ph-agent-hub/issues/447
[#448]: https://github.com/kainotomo/ph-agent-hub/issues/448
[#449]: https://github.com/kainotomo/ph-agent-hub/issues/449
[#451]: https://github.com/kainotomo/ph-agent-hub/issues/451
[#455]: https://github.com/kainotomo/ph-agent-hub/issues/455
[#457]: https://github.com/kainotomo/ph-agent-hub/issues/457
[#460]: https://github.com/kainotomo/ph-agent-hub/issues/460
[#466]: https://github.com/kainotomo/ph-agent-hub/issues/466
[#467]: https://github.com/kainotomo/ph-agent-hub/issues/467
[#521]: https://github.com/kainotomo/ph-agent-hub/issues/521
[#524]: https://github.com/kainotomo/ph-agent-hub/issues/524
[#526]: https://github.com/kainotomo/ph-agent-hub/issues/526
[#530]: https://github.com/kainotomo/ph-agent-hub/issues/530
[#531]: https://github.com/kainotomo/ph-agent-hub/issues/531
[#536]: https://github.com/kainotomo/ph-agent-hub/issues/536
[#539]: https://github.com/kainotomo/ph-agent-hub/issues/539
[#541]: https://github.com/kainotomo/ph-agent-hub/issues/541
[#573]: https://github.com/kainotomo/ph-agent-hub/issues/573
[#574]: https://github.com/kainotomo/ph-agent-hub/issues/574
[#583]: https://github.com/kainotomo/ph-agent-hub/issues/583
[#584]: https://github.com/kainotomo/ph-agent-hub/issues/584
[#587]: https://github.com/kainotomo/ph-agent-hub/issues/587
[#588]: https://github.com/kainotomo/ph-agent-hub/issues/588
[#593]: https://github.com/kainotomo/ph-agent-hub/issues/593
[#600]: https://github.com/kainotomo/ph-agent-hub/issues/600
[#622]: https://github.com/kainotomo/ph-agent-hub/issues/622
[#624]: https://github.com/kainotomo/ph-agent-hub/issues/624
[#626]: https://github.com/kainotomo/ph-agent-hub/issues/626
[#627]: https://github.com/kainotomo/ph-agent-hub/issues/627
[#628]: https://github.com/kainotomo/ph-agent-hub/issues/628
[#632]: https://github.com/kainotomo/ph-agent-hub/issues/632
[#634]: https://github.com/kainotomo/ph-agent-hub/issues/634
[#635]: https://github.com/kainotomo/ph-agent-hub/issues/635
[#637]: https://github.com/kainotomo/ph-agent-hub/issues/637
[#639]: https://github.com/kainotomo/ph-agent-hub/issues/639
[#640]: https://github.com/kainotomo/ph-agent-hub/issues/640
[#642]: https://github.com/kainotomo/ph-agent-hub/issues/642
[#647]: https://github.com/kainotomo/ph-agent-hub/issues/647
[#649]: https://github.com/kainotomo/ph-agent-hub/issues/649
[#651]: https://github.com/kainotomo/ph-agent-hub/issues/651
[#652]: https://github.com/kainotomo/ph-agent-hub/issues/652
[#653]: https://github.com/kainotomo/ph-agent-hub/issues/653
[#654]: https://github.com/kainotomo/ph-agent-hub/issues/654
[#657]: https://github.com/kainotomo/ph-agent-hub/issues/657
[#658]: https://github.com/kainotomo/ph-agent-hub/issues/658
[#659]: https://github.com/kainotomo/ph-agent-hub/issues/659
[#661]: https://github.com/kainotomo/ph-agent-hub/issues/661
[#669]: https://github.com/kainotomo/ph-agent-hub/issues/669
[#672]: https://github.com/kainotomo/ph-agent-hub/issues/672
[#674]: https://github.com/kainotomo/ph-agent-hub/issues/674
[#676]: https://github.com/kainotomo/ph-agent-hub/issues/676
