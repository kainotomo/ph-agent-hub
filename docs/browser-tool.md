# Interactive browser tool (Issue #783)

The `browser` tool type has two modes, selected by `config.mode`:

| Mode | Verbs | Where the browser runs |
|---|---|---|
| `read_only` (default) | `take_screenshot`, `extract_text`, `extract_table` — unchanged | in-process, one Chromium per call (as before) |
| `interactive` | the three above **plus** 13 session-scoped verbs | the **browser worker** service |

The interactive mode is what makes the hub able to *use* a web app rather than
only *read* a page: the agent opens a URL, gets a snapshot carrying stable
element refs, then clicks / types / selects by ref, and the page state survives
across the turns of one chat session.

**Non-goal.** There is no browser extension and no bridge to a user's real
Chrome profile. Authenticated content stays the job of the connected-account
tools (Gmail, Calendar, GitHub, ERPNext, …): token-scoped, auditable, no
scraping.

## Verdict: what was built

1. **Interaction** — 13 verbs, refs instead of CSS selectors (`browser_snapshot`
   hands out `e1…eN`).
2. **Session state** — a chat session maps to one worker session with an idle
   TTL, so a multi-step task (open → filter → next page) works.
3. **Not built** — the real-Chrome extension bridge.

## Verbs (interactive mode)

| Verb | Arguments | Notes |
|---|---|---|
| `browser_navigate` | `url` | opens the page, creates the session if needed; clears the ref map |
| `browser_snapshot` | — | text snapshot of visible interactive elements with refs; `unchanged: true` when the page is byte-identical to the previous snapshot |
| `browser_click` | `ref` | |
| `browser_type` | `ref`, `text`, `submit=false` | replaces the field content; `submit` presses Enter |
| `browser_select` | `ref`, `value` | `<select>` option by value or label |
| `browser_press` | `key` | e.g. `Enter`, `Escape`, `Tab` |
| `browser_scroll` | `direction="down"`, `amount=800` | |
| `browser_wait_for` | `selector` or `ms` | one of the two |
| `browser_back` | — | history back; clears the ref map |
| `browser_screenshot` | `full_page=true` | PNG uploaded to MinIO; returns a presigned `url`, like `take_screenshot` |
| `browser_tabs_list` | — | index, url, title, active |
| `browser_tab_select` | `index` | |
| `browser_close` | — | idempotent; frees the Chromium context |

Refs are valid only until the page changes. A ref the session does not know is
refused with `stale_ref`; the model is told to call `browser_snapshot` again.

## Tool config

`browser` tool rows accept (JSON or the structured fields in the admin form):

| Key | Default | Meaning |
|---|---|---|
| `timeout` | `30000` | page-load timeout, ms |
| `viewport_width` / `viewport_height` | `1280` / `720` | |
| `mode` | `read_only` | `read_only` or `interactive` |
| `allowed_domains` | `[]` | host suffixes `browser_navigate` may reach; empty = any public host. Subresources are **not** domain-restricted |
| `max_actions_per_run` | `30` | interactive actions one run may spend |
| `session_ttl` | `300` | idle seconds before the browser session expires |
| `snapshot_max_chars` | `8000` | cap on one snapshot's text |

## Security model

Defence in depth, three independent layers:

1. **Live-run gate (hub).** Every interactive verb resolves the run context and
   refuses with `interactive_unavailable` unless the turn is a live,
   non-temporary, non-delegated, non-read-only chat run. Autopilot, scheduled
   tasks, the embed widget and demo runs never get the interactive verbs; the
   read-only three still work.
2. **Egress guard (worker).** Every request the browser makes — the first URL,
   redirects, subresources and `fetch()` from page JavaScript — goes through
   `context.route()`, which resolves the hostname and aborts the request when
   any resolved address is private, loopback, link-local, reserved, multicast,
   unspecified or not global, or when the host is a known compose service name
   (`mariadb`, `redis`, `minio`, `backend`, `host.docker.internal`, …). The hub
   applies the same rule to the navigation URL before calling the worker
   (`backend/src/tools/_url_safety.py`; the worker mirrors it in
   `browser_worker/app/guard.py` — the two files must be kept in sync).
3. **Network topology (compose).** The worker is attached only to
   `browser-net`. MariaDB, Redis and MinIO are on `phagent-network` only, so a
   page that somehow defeated the guard still has no route to them. The worker
   has no published port in production and no Traefik router.

The worker API is protected by a shared bearer token: `BROWSER_WORKER_TOKEN`
must be set to the same value on the backend and on the worker. With the token
unset the worker answers 503 `worker_misconfigured` and the hub reports
`browser_worker_unavailable`; the read-only browser tools are unaffected.

Dialogs (`alert`/`confirm`) are auto-dismissed and reported in the action
result. Downloads are refused with `downloads_not_supported`. Only the top
frame is snapshotted (documented limitation).

## Cost control

A browser loop is the platform's worst token sink: a big DOM snapshot re-sent
on each of 20–40 model round trips. Therefore, in v1:

* refs and one-line element summaries instead of HTML,
* `REF_CAP` = 80 elements per snapshot and `snapshot_max_chars` per answer,
* `unchanged: true` short-circuits an identical snapshot,
* `max_actions_per_run` (default 30) hard-caps the per-run action counter in
  Redis (`browser:actions:{run_id}`).

If a deployment still finds it expensive, lower `max_actions_per_run` to 12.

## Failure codes the agent sees

| Code | Meaning |
|---|---|
| `interactive_unavailable` | no live chat run (or temporary / delegated / read-only) |
| `browser_worker_unavailable` | worker unset, down, misconfigured or timing out |
| `browser_state_unavailable` | Redis (session registry / counter) unreachable — fail closed |
| `session_lost` | the worker session expired or the worker restarted; call `browser_navigate` |
| `too_many_sessions` | per-tenant browser-session cap (`BROWSER_MAX_SESSIONS_PER_TENANT`) reached |
| `action_budget_exhausted` | this run spent `max_actions_per_run` |
| `url_not_allowed` | blocked host/scheme (hub or worker) |
| `domain_not_allowed` | host not in `allowed_domains` |
| `stale_ref` | ref unknown or expired — snapshot again |
| `navigation_timeout` | page did not finish loading in `timeout` ms |
| `browser_crashed` | the worker's Chromium died mid-action (OOM kill, crashed renderer); the session and its refs are gone — call `browser_navigate` to start a new one |
| `downloads_not_supported` | the page tried to download a file |

## Data flow

```
model → browser_* callable (backend/src/tools/browser.py)
      → _gate()            # workspace_gate.run_id / access / temporary / child
      → call_browser()     # backend/src/tools/_browser_worker.py
            ├─ Redis: browser:actions:{run_id} (per-run budget)
            ├─ Redis: browser:sess:{tenant_id}:{session_id} (worker session id)
            └─ HTTP → browser-worker:8100/sessions/{id}/<verb>
                        → Playwright context for this chat session
```

Mutating verbs (`navigate`, `click`, `type`, `select`, `press`) write one audit
row each: `browser.<verb>`, `target_type = "browser_session"`.

The row is written on **its own short-lived session** (`AsyncSessionLocal`) and
never on the chat turn's session, and `target_id` is the **chat session id**
(36 characters — `audit_logs.target_id` is `CHAR(36)`); the tenant and the full
session id travel in the payload.  Both rules exist because of a real failure:
the first version wrote `target_id = "{tenant_id}:{session_id}"` (73 chars) on
the turn's own session, MySQL refused the insert with `DataError (1406)`, and
the failed flush left the whole turn needing `Session.rollback()` — every
browser action ended in
`This Session's transaction has been rolled back …`.
`audit_service.write_audit_log()` commits on the session it is given, so it is
never handed the runner's session by a best-effort writer.

## Deployment

Environment (`settings_registry.py` → `/admin/settings`, `docs/configuration.md`):

| Variable | Default | Notes |
|---|---|---|
| `BROWSER_WORKER_URL` | *(empty)* | e.g. `http://browser-worker:8100`. Empty disables interactive mode |
| `BROWSER_WORKER_TOKEN` | *(empty)* | shared bearer secret; **environment only** (never settable from `/admin/settings`); must be identical on the backend and the worker |
| `BROWSER_SESSION_TTL_SECONDS` | `300` | the worker reads this same name from the env file (Issue #801) |
| `BROWSER_MAX_SESSIONS_PER_TENANT` | `3` | enforced by the hub |
| `BROWSER_MAX_ACTIONS_PER_RUN` | `30` | enforced by the hub (Redis counter) |
| `BROWSER_SNAPSHOT_MAX_CHARS` | `8000` | the worker reads this same name from the env file (Issue #801) |

The hub-side limits (`BROWSER_MAX_SESSIONS_PER_TENANT`,
`BROWSER_MAX_ACTIONS_PER_RUN`) can be changed live from `/admin/settings`.  The
worker reads `BROWSER_SESSION_TTL_SECONDS` and `BROWSER_SNAPSHOT_MAX_CHARS`
straight from its `env_file` (they are no longer routed through compose
interpolation): the documented name wins, and the suffix-less
`SESSION_TTL_SECONDS` / `SNAPSHOT_MAX_CHARS` are still accepted as a fallback.
`MAX_SESSIONS` (8) and `REAP_INTERVAL_SECONDS` (30) are worker-local.  A value
saved in `/admin/settings` lives in the database and never reaches the worker
container, so set the two values in `env` when you need the worker side
changed.  The worker logs its effective values at startup
(`browser worker settings: ttl=… snapshot_max_chars=… max_sessions=…`).

The worker image must carry `fontconfig`, `fonts-liberation` and
`fonts-dejavu-core`: without a font at all, Chromium's renderer dies the first
time it lays out a page and `POST /sessions` answered an unhandled HTTP 500
(`TargetClosedError`).  Chromium is installed under
`PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` so the production compose's
`read_only: true` + tmpfs on `/root/.cache` cannot hide it.

Both compose files define the `browser-worker` service and the `browser-net`
network. `infrastructure/build.sh` also builds and pushes
`phalouvas/ph-agent-hub-browser-worker`.

## Smoke test

```bash
# 1. token + URL go in the ENV FILE (the token is env-only, never from the UI)
cd infrastructure
printf '\nBROWSER_WORKER_URL=http://browser-worker:8100\nBROWSER_WORKER_TOKEN=%s\n' \
    "$(openssl rand -hex 32)" >> env
# dev:  docker compose up --build -d
# prod: docker compose -f docker-compose.prod.yml up -d
# 2. in /admin/tools: edit "Browser" → Mode = Interactive, save
```

Then in a saved chat session: *"Open example.com, list the links, then take a
screenshot."* Expect a `browser_navigate` → `browser_snapshot` →
`browser_screenshot` chain and a PNG download link in the reply.

## Tests

```bash
cd backend       && pytest tests/test_url_safety.py tests/test_browser_interactive.py \
                           tests/test_tools_integration.py tests/test_settings_registry.py -q
cd browser_worker && pytest -q
```

`browser_worker/tests` never launches Chromium: the FastAPI routes are driven
with a stub session manager and the guard tests monkeypatch DNS.

## Deferred

* per-action approval cards for mutating verbs (needs a generic pause path the
  workspace gate owns today; v1 gates by availability instead),
* the same resolve-and-check SSRF fix for `fetch_url.py`,
* iframe snapshots,
* the real-Chrome extension bridge (explicitly not planned).
