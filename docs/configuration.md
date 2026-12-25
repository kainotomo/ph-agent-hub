# Configuration Reference

<!-- GENERATED FILE — do not edit by hand.
     Source: backend/src/core/settings_registry.py
     Regenerate: cd backend && python scripts/generate_config_docs.py -->

Every environment-backed setting of PH Agent Hub is listed here.  The page is generated from `backend/src/core/settings_registry.py`, the same source that renders the **Settings → Environment** screen in `/admin/settings` and the comments in `infrastructure/env.example`, so the three can never drift apart (Issue #765).

**163 settings** — 118 editable in the admin UI (16 of them need a restart) and 45 environment-only.

## How a value is resolved

1. **Environment first.**  If the variable is present in the process environment (or in the `env` / `.env` file the container loads), that value wins.  The admin UI shows such a field read-only with a *set by environment* tag, and the API refuses to overwrite it.
2. **Database second.**  Otherwise a row in the `app_settings` table fills the gap.  This is what the admin UI writes.
3. **Registry default last.**  If neither is set, the default in this table applies.

A value written from the admin UI is applied to the running process immediately; other replicas pick it up within 30 seconds (the overlay is re-read periodically), or instantly after a restart.

Changing a value **requires the `admin` role** — in PH Agent Hub the roles are `admin` (installation super user), `manager` (tenant operator) and `user` (member).  Every change is written to the audit log as `settings.updated`.

Restart-only rows (`⟳`) are captured when the backend process starts — rate limits bound to the route decorators, a few module-level constants in the agent runner, and background loop intervals.  Saving one stores the value and the UI shows the restart badge; it takes effect on the next restart.

🔒 marks a secret.  Environment-only secrets are never returned by any API, and the license key is redacted in the audit log.

## Contents

- [Agent loop](#agent-loop)
- [Tool output & context budget](#tool-output--context-budget)
- [Persistent memory](#persistent-memory)
- [Sub-agents](#sub-agents)
- [Sessions, autopilot & background tasks](#sessions-autopilot--background-tasks)
- [Background loops & scheduler](#background-loops--scheduler)
- [Rate limits](#rate-limits)
- [File uploads](#file-uploads)
- [Interactive browser](#interactive-browser)
- [Remote workspaces](#remote-workspaces)
- [Workspace terminal](#workspace-terminal)
- [A2A protocol](#a2a-protocol)
- [Secrets & credentials](#secrets--credentials)
- [Infrastructure & storage](#infrastructure--storage)
- [Security & network policy](#security--network-policy)
- [Run registry & stream liveness](#run-registry--stream-liveness)
- [Deprecated](#deprecated)

## Agent loop

Step, token and timeout budgets of the agent execution loop, plus the DeepSeek stabilizer switches.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `AGENT_MAX_STEPS` | Max steps | `50` | integer | Maximum number of tool-call rounds before the agent loop terminates; a parallel batch counts as one round.  This is the last-resort backstop: loop detection catches repeat loops much earlier.  A per-skill or per-template max_steps overrides this value. |
| `AGENT_MAX_INPUT_TOKENS` | Max input tokens | `0` | integer | Global fallback for the per-skill/template max_input_tokens budget: the maximum cumulative input tokens reported by the provider for one agent invocation.  0 disables the token budget. |
| `AGENT_BUDGET_WARN_RATIO` | Budget warning ratio | `0.6` | number | Fraction of a run budget at which the agent loop emits a budget_warning stream event (0 < ratio < 1).  0.6 = 60%. |
| `AGENT_MAX_STEPS_CEILING` | Max steps ceiling | `500` | integer | Upper bound accepted for a per-skill/template max_steps override.  The global AGENT_MAX_STEPS is not clamped by this. |
| `AGENT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST` | Max consecutive tool errors | `3` | integer | Number of consecutive tool errors before the in-flight request is aborted. |
| `AGENT_LOOP_DETECTION_ENABLED` | Loop detection | `true` | true / false | When on, a turn is terminated early if the agent repeats the same tool call (identical name and arguments) consecutively.  This is the primary runaway guard. |
| `AGENT_LOOP_REPEAT_THRESHOLD` | Loop repeat threshold | `4` | integer | Number of consecutive identical tool calls that triggers loop detection. |
| `AGENT_PARALLEL_TOOLS_ENABLED` | Parallel tool calls | `true` | true / false | When on, the system prompt tells the model to batch independent tool calls into a single response so they execute concurrently. |
| `AUTO_SELECT_TOOLS_TOP_K` | Auto-selected tools | `8` | integer | Number of tools presented to the model when automatic tool selection is active. |
| `AGENT_MAX_TURN_SECONDS` | Max turn duration | `1800` | integer | Absolute wall-clock cap for one agent turn, independent of the step and token budgets.  0 disables the cap. |
| `AGENT_STREAM_IDLE_TIMEOUT_SECONDS` | Stream idle timeout | `120.0` | number | How long the loop waits for the next event while the model is generating (no tool call in flight) before ending the turn with stream_end=idle_timeout. |
| `AGENT_TOOL_PHASE_TIMEOUT_SECONDS` | Tool phase timeout | `360.0` | number | How long the loop waits for the next event while tool calls are executing.  Raised automatically above the configured per-tool timeouts and SUBAGENT_TIMEOUT. |
| `AGENT_WRAPUP_TIMEOUT_SECONDS` | Wrap-up timeout | `60.0` | number | Timeout for the tool-less wrap-up model call that concludes a turn stopped early (budget, loop, interrupted stream, deadline). |
| `MCP_TOOL_TIMEOUT_SECONDS` | MCP tool timeout | `180` | integer | Per-request timeout passed to MCP tools.  When it expires the model receives a normal tool result and continues the turn.  0 leaves MCP requests unbounded (not recommended). |
| `AGENT_CONTEXT_PRESSURE_MULTIPLIER` | Context pressure multiplier | `20.0` | number | Multiple of the model context window at which one turn's cumulative input tokens emit a context_pressure event and warning.  Telemetry only, not enforcement.  0 disables it. |
| `DEEPSEEK_MAX_RETRIES` | DeepSeek retries | `3` | integer | Number of retries the DeepSeek stabilizer performs on a transient provider failure. |
| `DEEPSEEK_STRIP_REASONING` | Strip DeepSeek reasoning | `true` | true / false | Remove reasoning content echoed back by DeepSeek before the next request is assembled. |
| `DEEPSEEK_VALIDATE_TOOL_CALLS` | Validate DeepSeek tool calls | `true` | true / false | Validate tool-call JSON produced by DeepSeek and drop malformed entries instead of failing the turn. |
| `DEEPSEEK_JSON_REPAIR` | Repair DeepSeek JSON | `true` | true / false | Attempt to repair truncated or malformed JSON arguments from DeepSeek instead of discarding the tool call. |

## Tool output & context budget

How much tool output reaches the model context, how much is stored in the transcript, and how oversized conversations are summarized.

### Editable in `/admin/settings`

A ⟳ in the *Restart* column means the value is captured when the process starts (or when a background loop starts), so it takes effect only after a restart.  Every other row applies on save.

| Variable | Label | Default | Type | Restart | Description |
|---|---|---|---|---|---|
| `TOOL_OUTPUT_CAP_MAX_CHARS` | Tool output cap ceiling | `40000` | integer | yes ⟳ | Absolute ceiling in characters for one tool result entering the model context, independent of the model's declared window.  0 disables the ceiling. |
| `COMPACTION_TOKEN_CEILING` | Compaction token ceiling | `150000` | integer | yes ⟳ | Absolute ceiling for the mid-run compaction token budget, so a 1M-token model does not get a budget that never fires.  0 restores the purely window-scaled behaviour. |
| `HISTORY_TOOL_RESULT_MAX_CHARS` | History tool result budget | `16000` | integer | yes ⟳ | Character budget for a tool result replayed into the prompt as conversation history on a later turn; head and tail are kept and the middle is replaced with a marker.  0 replays the whole stored result. |
| `STORAGE_TOOL_OUTPUT_MAX_CHARS` | Stored tool output cap | `64000` | integer | yes ⟳ | Character budget for the tool-result text stored inside a persisted assistant message.  0 stores the output in full (the live model-context cap still applies). |
| `CONTEXT_SUMMARY_INPUT_RATIO` | Summary input ratio | `0.4` | number | no | Fraction of the usable input window one summarization request may consume.  The conversation is split into as many batches as needed so no summary request can exceed the window. |
| `CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN` | Max summary batches per turn | `4` | integer | no | Maximum summarization model calls made before a single turn starts; the rest are processed on later turns.  0 removes the cap. |
| `CONTEXT_SUMMARY_TIMEOUT_SECONDS` | Summary timeout | `180` | integer | no | Wall-clock budget for all summarization calls of one turn.  On expiry nothing is marked summarized and the turn continues with a bounded history. |
| `CONTEXT_SUMMARY_SKIP_TTL_SECONDS` | Summary failure memo TTL | `3600` | integer | no | How long a context-length summarization failure is remembered for a given input, so the identical input is not retried from a new turn until the memo expires. |

## Persistent memory

Prompt budgeting, retrieval and retention of the persistent user memory entries.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `MEMORY_PROMPT_MAX_ENTRIES` | Max memory entries in prompt | `50` | integer | Cap on memory entries fetched for the prompt block. |
| `MEMORY_PROMPT_MAX_CHARS` | Memory prompt budget | `8000` | integer | Maximum characters the injected persistent-memory block may use. |
| `MEMORY_PROMPT_VALUE_TRUNCATE_CHARS` | Per-entry truncation | `1000` | integer | Per-entry cap inside the prompt block (a context-tax control; the full value stays available to the model through list_memory). |
| `MEMORY_MAX_ENTRIES_PER_USER` | Max entries per user | `500` | integer | Global cap on memory entries a single user may accumulate.  0 disables the cap. |
| `MEMORY_RETENTION_DAYS` | Memory retention | `0` | integer | Age-based retention for memory entries.  0 disables retention. |
| `MEMORY_TOOL_MAX_ENTRIES` | list_memory max entries | `100` | integer | Maximum entries the list_memory tool returns. |
| `MEMORY_TOOL_MAX_CHARS` | list_memory output budget | `20000` | integer | Hard character budget for list_memory output so the response cannot be clipped by the runner tool-output cap. |
| `MEMORY_PROMPT_SEMANTIC_RANKING` | Semantic ranking | `true` | true / false | Rank memory entries by semantic relevance to the user message instead of newest-first. |
| `MEMORY_PROMPT_CANDIDATE_ENTRIES` | Ranking candidates | `100` | integer | Maximum entries fetched as ranking candidates before the best ones are selected for the prompt. |

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `CROSS_SESSION_EMBEDDING_MODEL` | Embedding model (environment only) | `text-embedding-3-small` | text | Changing the embedding model invalidates every stored vector, so it is a migration decision rather than a runtime knob. |

## Sub-agents

Delegated sub-agent timeouts, hop depth, fan-out and tree budgets.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `SUBAGENT_TIMEOUT` | Sub-agent timeout | `300` | integer | Maximum wall-clock seconds a single delegated sub-agent run may take before it is aborted. |
| `SUBAGENT_MAX_STEPS` | Sub-agent max steps | `12` | integer | Maximum tool-call rounds a delegated sub-agent may perform, independent of AGENT_MAX_STEPS which governs the parent loop. |
| `SUBAGENT_MAX_DEPTH` | Max delegation depth | `1` | integer | Maximum delegation hops from the root turn.  1 means a delegated child cannot delegate further; 0 disables delegation entirely.  A persona's max_depth can only tighten this ceiling. |
| `SUBAGENT_MAX_CHILD_RUNS` | Max child runs per tree | `8` | integer | Maximum delegated child runs one delegation tree (one root turn) may start, counted across every depth.  0 removes the cap. |
| `SUBAGENT_TREE_MAX_INPUT_TOKENS` | Tree input-token budget | `0` | integer | Tree-wide input-token budget; once the tree has spent it the next delegation is refused with tree_budget.  0 leaves it unlimited. |
| `SUBAGENT_MAX_CONCURRENT` | Max concurrent children | `3` | integer | Maximum delegated children of one tree running at the same time; a larger fan-out queues instead of being refused.  0 leaves it unlimited. |

## Sessions, autopilot & background tasks

Session lifetimes, autopilot limits, background-task caps and notifications.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `TEMPORARY_SESSION_TTL_SECONDS` | Temporary session TTL | `86400` | integer | How long an ephemeral (temporary) chat session is kept in the cache before it expires. |
| `DEMO_SESSION_TTL_SECONDS` | Demo session TTL | `3600` | integer | How long an anonymous demo session is kept before it expires. |
| `AUTOPILOT_MAX_TURNS` | Autopilot max turns | `20` | integer | Maximum agent-invocation turns before the autopilot controller forces a summary; protects against runaway autonomous sessions that never call task_complete. |
| `AUTOPILOT_MAX_TOKENS` | Autopilot token budget | `0` | integer | Maximum cumulative tokens (input + output) before the autopilot stops. 0 means no limit. |
| `MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER` | Background tasks per user | `3` | integer | Maximum concurrent background tasks a single user may run.  0 means unlimited. |
| `BACKGROUND_TASK_TIMEOUT_SECONDS` | Background task timeout | `3600` | integer | Maximum wall-clock time for a single background task before it is auto-cancelled.  0 disables the timeout. |
| `WORKFLOW_MAX_STEPS` | Workflow max steps | `25` | integer | Maximum number of steps before a workflow terminates. |
| `NOTIFY_MIN_COMPLETED_SECONDS` | Notification threshold | `60` | integer | A run that completed with no subscribed browser becomes a server-side notification only when it lasted at least this many seconds.  Failures are always recorded. |
| `IMPERSONATION_TOKEN_TTL_SECONDS` | Impersonation token TTL | `1800` | integer | Lifetime of an administrator impersonation token; these tokens are never refreshable. |

## Background loops & scheduler

Cadence and retention of the in-process background sweeps and the scheduled-task poller.

### Editable in `/admin/settings`

A ⟳ in the *Restart* column means the value is captured when the process starts (or when a background loop starts), so it takes effect only after a restart.  Every other row applies on save.

| Variable | Label | Default | Type | Restart | Description |
|---|---|---|---|---|---|
| `WORKFLOW_CHECKPOINT_TTL_SECONDS` | Checkpoint retention | `604800` | integer | yes ⟳ | How long workflow checkpoints are kept before the retention sweep removes them.  0 disables checkpoint expiry. |
| `WORKFLOW_CHECKPOINT_CLEANUP_INTERVAL_SECONDS` | Checkpoint cleanup interval | `3600` | integer | no | Cadence of the background sweep that enforces checkpoint retention. |
| `SCHEDULER_POLL_INTERVAL_SECONDS` | Scheduler poll interval | `30` | integer | yes ⟳ | How often the scheduler loop looks for due scheduled tasks. |
| `SCHEDULER_CLAIM_TTL_SECONDS` | Scheduler claim TTL | `900` | integer | yes ⟳ | How far an atomic claim pushes next_run_at forward while a task executes; a crashed executor leaves the task due again after this window. |

## Rate limits

slowapi limits applied to HTTP endpoints.  These strings are captured when the routes are registered, so a change needs a restart.

### Editable in `/admin/settings`

A ⟳ in the *Restart* column means the value is captured when the process starts (or when a background loop starts), so it takes effect only after a restart.  Every other row applies on save.

| Variable | Label | Default | Type | Restart | Description |
|---|---|---|---|---|---|
| `LOGIN_RATE_LIMIT` | Login rate limit | `5/minute` | rate limit | yes ⟳ | Per-IP limit for the login endpoint, e.g. 5/minute. |
| `WIDGET_CONFIG_LIMIT` | Widget config limit | `30/hour` | rate limit | yes ⟳ | Per-IP limit for the widget bootstrap endpoint GET /widget/config/{token}. |
| `WIDGET_MESSAGE_LIMIT` | Widget message limit | `20/minute` | rate limit | yes ⟳ | Per-guest short-window limit for POST /widget/session/message. |
| `WIDGET_TOTAL_MESSAGE_LIMIT` | Widget total message limit | `100/hour` | rate limit | yes ⟳ | Per-guest long-window limit for POST /widget/session/message. |
| `WIDGET_SESSION_READ_LIMIT` | Widget session read limit | `60/minute` | rate limit | yes ⟳ | Per-guest limit for reading the widget session, its messages and the stream endpoint. |
| `WORKSPACE_TEST_RATE_LIMIT` | Workspace test limit | `10/minute` | rate limit | yes ⟳ | Limit for testing a workspace connection. |
| `WORKSPACE_FOLDER_LIST_RATE_LIMIT` | Folder browse limit | `60/minute` | rate limit | yes ⟳ | Limit for listing folders on a workspace connection. |
| `WORKSPACE_FILES_RATE_LIMIT` | Session file API limit | `240/minute` | rate limit | yes ⟳ | Limit for the session file API (list / stat / read / bytes). |

## File uploads

Size limit and MIME allowlist enforced by the upload service.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `UPLOAD_MAX_SIZE_BYTES` | Max upload size | `104857600` | integer | Largest file size accepted by the upload service. |
| `UPLOAD_ALLOWED_TYPES` | Allowed MIME types | `text/plain,text/csv,text/markdown,application...` | comma-separated list | Comma-separated allowlist of MIME types accepted on upload. |
| `VISION_MAX_IMAGES_PER_TURN` | Max images per turn | `8` | integer | How many image attachments one turn may send to a vision-capable model.  Attaching more is refused before the model is called. |
| `VISION_REPLAY_IMAGE_TURNS` | Image context turns | `1` | integer | How many earlier image-bearing turns are re-attached with their images so a follow-up question can still refer to them.  0 re-attaches nothing and sends only the current turn's images.  Each re-attached image costs at most 1024 input tokens. |

## Interactive browser

Endpoint, session lifetime and action budget of the interactive browser worker (Issue #783).  An empty worker URL disables the interactive verbs and leaves the read-only browser tools working.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `BROWSER_WORKER_URL` | Browser worker URL | *(empty)* | text | Base URL of the browser worker service (for example http://browser-worker:8100).  Empty disables the interactive browser verbs; the read-only browser tools keep working. |
| `BROWSER_SESSION_TTL_SECONDS` | Browser session TTL | `300` | integer | How long a browser session survives without an action before the worker closes its Chromium context. |
| `BROWSER_MAX_SESSIONS_PER_TENANT` | Max browser sessions per tenant | `3` | integer | Maximum live interactive browser sessions one tenant may hold at once. |
| `BROWSER_MAX_ACTIONS_PER_RUN` | Max browser actions per run | `30` | integer | Maximum interactive browser actions one agent run may perform before further actions are refused. |
| `BROWSER_SNAPSHOT_MAX_CHARS` | Snapshot character cap | `8000` | integer | Character cap on a returned DOM snapshot.  Snapshots are the biggest token sink of a browser loop, so keep it small. |

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `BROWSER_WORKER_TOKEN` 🔒 | Browser worker token | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |

## Remote workspaces

SSH/SFTP timeouts, file API page sizes, helper install/update lifecycle, approval TTLs and search caps.

### Editable in `/admin/settings`

A ⟳ in the *Restart* column means the value is captured when the process starts (or when a background loop starts), so it takes effect only after a restart.  Every other row applies on save.

| Variable | Label | Default | Type | Restart | Description |
|---|---|---|---|---|---|
| `WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS` | SSH connect timeout | `10` | integer | no | Maximum wall-clock seconds for the SSH connection to a remote workspace. |
| `WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS` | SSH probe timeout | `20` | integer | no | Maximum wall-clock seconds for the SSH probe used by connection tests. |
| `WORKSPACE_FOLDER_CACHE_SECONDS` | Folder listing cache | `60` | integer | no | How long a successful folder listing is cached in-process; an edit of the connection invalidates it immediately.  0 disables the cache. |
| `WORKSPACE_FOLDER_LIST_MAX_ENTRIES` | Folder listing page size | `500` | integer | no | Maximum number of sub-folders returned for one listing level. |
| `WORKSPACE_FILES_LIST_MAX_ENTRIES` | Directory listing page size | `2000` | integer | no | Maximum entries returned for one directory listing level; a longer directory is cut and the response carries truncated: true. |
| `WORKSPACE_FILES_READ_MAX_BYTES` | Text preview size limit | `2097152` | integer | no | Largest file the paged text preview loads in full; above it the endpoint answers too_large instead of a partial page. |
| `WORKSPACE_FILES_READ_DEFAULT_LINES` | Default page lines | `500` | integer | no | Lines returned by a text page when the caller does not pass limit. |
| `WORKSPACE_FILES_READ_MAX_LINES` | Max page lines | `2000` | integer | no | Server page size: a larger limit is clamped, never refused. |
| `WORKSPACE_FILES_BYTES_MAX_BYTES` | Raw download size limit | `8388608` | integer | no | Largest file the raw-bytes endpoint returns; above it the response is too_large. |
| `WORKSPACE_FILES_CALL_TIMEOUT_SECONDS` | File API call timeout | `30` | integer | no | Wall-clock deadline for one file API call (connect + SFTP work). |
| `WORKSPACE_FILES_SEARCH_MAX_RESULTS` | Search result cap | `500` | integer | no | Maximum matches returned by one workspace search; more matches set truncated: true. |
| `WORKSPACE_FILES_SEARCH_MAX_ENTRIES` | Search walk cap | `20000` | integer | no | Maximum directory entries examined by one workspace search; hitting it sets incomplete: true. |
| `WORKSPACE_FILES_SEARCH_TIMEOUT_SECONDS` | Search timeout | `20` | integer | no | Wall-clock budget for the directory walk of one workspace search; exhausting it returns the matches found so far. |
| `WORKSPACE_FILES_SEARCH_IGNORE_MAX_BYTES` | Ignore-file read cap | `262144` | integer | no | Largest ignore file (.gitignore / .ignore / global git exclude) read during a search. |
| `WORKSPACE_REMOTE_EXECUTION_ENABLED` | Remote execution | `true` | true / false | no | When on, a session bound to a workspace connection builds the remote phub-remote MCP tool over SSH stdio.  Off disables the execution plane without a code change. |
| `WORKSPACE_HELPER_AUTO_INSTALL` | Automatic helper install | `true` | true / false | no | When on, a session that uses a workspace connection installs or updates the remote phub-remote from the hub's pinned artifact before the first tool call.  Off restores manual installation. |
| `WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS` | Helper re-check interval | `3600` | integer | no | How long a successful helper verification is trusted before the hub re-checks the remote version; a change of the hub's own artifact bypasses the interval. |
| `WORKSPACE_HELPER_RETRY_SECONDS` | Helper retry interval | `300` | integer | no | How long a failed install is remembered before it is retried, so a broken remote does not cost an SSH round-trip on every turn. |
| `WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS` | Helper install timeout | `120` | integer | no | Maximum wall-clock seconds for the push + install + verify sequence. |
| `WORKSPACE_APPROVAL_TTL_SECONDS` | Approval request TTL | `900` | integer | no | How long a paused chat run waits for an approval decision before the request expires (and is audited as approval_expired). |
| `WORKSPACE_APPROVAL_TOKEN_TTL_SECONDS` | Approval token TTL | `300` | integer | no | Lifetime of the short-lived Ed25519 approval token minted when a user approves a command.  The helper also enforces expiry and single use. |
| `WORKSPACE_APPROVAL_SWEEP_SECONDS` | Approval sweep interval | `60` | integer | yes ⟳ | Cadence of the background sweep that expires stale approval requests and audits them. |
| `WORKSPACE_AUDIT_COMMAND_MAX_CHARS` | Audited command length cap | `4096` | integer | no | Maximum command length stored in the audit payload and shown in the approval UI.  A longer destructive command is refused because the user cannot review it. |

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `WORKSPACE_HELPER_BINARY` | Helper binary name | `phub-remote` | text | Hub/helper identity — the hub and the installed phub-remote must agree; a mismatch fails closed. |
| `WORKSPACE_HELPER_ARTIFACT_DIR` | Helper artifact directory | `/opt/phub-remote` | text | Hub/helper identity — the hub and the installed phub-remote must agree; a mismatch fails closed. |
| `WORKSPACE_HELPER_PROTOCOL` | Helper protocol | `phub-remote/3` | text | Hub/helper identity — the hub and the installed phub-remote must agree; a mismatch fails closed. |

## Workspace terminal

PTY allocation limits, input frame limits, replay buffer and the idle reaper.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `WORKSPACE_TERMINAL_MAX_PER_SESSION` | Terminals per session | `8` | integer | Maximum live terminal sessions for one chat session; reattaching to an already live terminal does not consume another slot. |
| `WORKSPACE_TERMINAL_MAX_PER_USER` | Terminals per user | `32` | integer | Maximum live terminal sessions across all chat sessions for one user. |
| `WORKSPACE_TERMINAL_MAX_COLS` | Max terminal columns | `500` | integer | Largest PTY width a client may request; larger values are clamped. |
| `WORKSPACE_TERMINAL_MAX_ROWS` | Max terminal rows | `200` | integer | Largest PTY height a client may request; larger values are clamped. |
| `WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES` | Max input frame | `65536` | integer | Maximum decoded bytes in one input control frame; a larger frame is answered with input_limit and the socket is closed. |
| `WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND` | Input rate limit | `1048576` | integer | Maximum decoded input bytes accepted from one attachment per second; exceeding it closes the socket with input_limit. |
| `WORKSPACE_TERMINAL_REPLAY_BUFFER_MAX_BYTES` | Replay buffer size | `1048576` | integer | Size of the per-terminal output replay buffer kept so a reattaching client can restore its screen; oldest bytes are dropped past the cap. |
| `WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS` | Attachment queue bound | `64` | integer | Per-attachment outbound queue bound in frames; a slow consumer is told slow_consumer and disconnected explicitly. |
| `WORKSPACE_TERMINAL_IDLE_SECONDS` | Terminal idle timeout | `7200` | integer | How long a terminal with no attached client and no activity is kept before the idle reaper closes it.  An attached terminal is never reaped. |
| `WORKSPACE_TERMINAL_REAP_INTERVAL_SECONDS` | Idle reaper interval | `60` | integer | Cadence of the background sweep that closes idle detached terminals. |

## A2A protocol

Agent Card organization fields and the resilience defaults used when an A2A server row leaves a column empty.

### Editable in `/admin/settings`

| Variable | Label | Default | Type | Description |
|---|---|---|---|---|
| `A2A_ORGANIZATION_NAME` | Organization name | `PH Agent Hub` | text | Organization name shown in the Agent Card provider field. |
| `A2A_ORGANIZATION_URL` | Organization URL | *(empty)* | text | Organization URL shown in the Agent Card provider field. |
| `A2A_DOCS_URL` | Documentation URL | *(empty)* | text | Documentation URL shown in the Agent Card. |
| `A2A_TASK_CANCEL_TTL_SECONDS` | Cancel flag TTL | `120` | integer | TTL of the Redis cancellation flag an A2A task sets so the agent notices quickly. |
| `A2A_DEFAULT_RETRY_MAX_ATTEMPTS` | Retry attempts | `3` | integer | Default maximum retry attempts for A2A transient errors, used when an A2A server row leaves the column empty. |
| `A2A_DEFAULT_RETRY_BACKOFF_BASE_SECONDS` | Retry backoff base | `1.0` | number | Default exponential backoff base in seconds. |
| `A2A_DEFAULT_RETRY_BACKOFF_MAX_SECONDS` | Retry backoff cap | `60.0` | number | Default exponential backoff cap in seconds. |
| `A2A_DEFAULT_TIMEOUT_CONNECT_SECONDS` | Connect timeout | `30.0` | number | Default HTTP connect timeout in seconds. |
| `A2A_DEFAULT_TIMEOUT_READ_SECONDS` | Read timeout | `300.0` | number | Default HTTP read timeout for non-streaming A2A calls. |
| `A2A_DEFAULT_TIMEOUT_STREAM_SECONDS` | Stream timeout | `600.0` | number | Default HTTP read timeout for streaming A2A calls. |
| `A2A_DEFAULT_CIRCUIT_BREAKER_THRESHOLD` | Circuit breaker threshold | `5` | integer | Consecutive failures that trip the A2A circuit breaker. |
| `A2A_DEFAULT_CIRCUIT_BREAKER_WINDOW_SECONDS` | Circuit breaker window | `60` | integer | Window in seconds over which the failure count is accumulated. |
| `A2A_DEFAULT_CIRCUIT_BREAKER_COOLDOWN_SECONDS` | Circuit breaker cooldown | `300` | integer | Cooldown in seconds before the circuit breaker allows a probe attempt. |

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `A2A_SERVER_ENABLED` | A2A server enabled | `false` | true / false | Routes are registered at import time, so this is a deployment decision that also needs a restart. |
| `A2A_PUBLIC_URL` | A2A public URL | *(empty)* | text | Deployment topology — baked into the published Agent Card. |

## Secrets & credentials

Boot secrets and third-party credentials.  Never stored in the database, never returned by the API.

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `DATABASE_URL` 🔒 | Database URL | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `REDIS_URL` 🔒 | Redis URL | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `MINIO_ENDPOINT` | MinIO endpoint | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `MINIO_ACCESS_KEY` 🔒 | MinIO access key | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `MINIO_SECRET_KEY` 🔒 | MinIO secret key | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `MINIO_BUCKET_PREFIX` | MinIO bucket prefix | *(required)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `MINIO_PUBLIC_ENDPOINT` | MinIO public endpoint | *(empty)* | text | Boot prerequisite — read before the database is available, so it cannot come from the database. |
| `JWT_SECRET` 🔒 | JWT secret | *(required)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `ENCRYPTION_KEY` 🔒 | Encryption key | *(required)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `EMBED_GUEST_TOKEN_SECRET` 🔒 | Widget guest token secret | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `OPENAI_API_KEY` 🔒 | Embedding API key | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `EMBEDDING_API_URL` | Embedding API URL | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `GOOGLE_CLIENT_ID` | Google OAuth client ID | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `GOOGLE_CLIENT_SECRET` 🔒 | Google OAuth client secret | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `MS_CLIENT_ID` | Microsoft OAuth client ID | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `MS_CLIENT_SECRET` 🔒 | Microsoft OAuth client secret | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |
| `LICENSE_PUBLIC_KEY` | License public key | *(empty)* | text | Secret — must stay in the environment; it is never stored in the database nor returned by the settings API. |

## Infrastructure & storage

Database, cache, object storage and deployment URLs.  Boot prerequisites.

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `API_BASE_URL` | API base URL | `http://localhost:8000` | text | Deployment topology — the redirect URIs registered at the OAuth provider must match it, and it is baked into generated links. |
| `FRONTEND_URL` | Frontend URL | `http://localhost:3000` | text | Deployment topology — the OAuth redirect destinations must match the browser origin. |

## Security & network policy

Authentication lifetimes, cookies, CORS, host-file access and licensing policy.

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `JWT_EXPIRES_IN` | Access token lifetime | `3600` | integer | Authentication policy — changing it from a web form would let a stolen session outlive the operator's intent, and it is not read per request consistently. |
| `JWT_REFRESH_EXPIRES_IN` | Refresh token lifetime | `2592000` | integer | Authentication policy — see JWT_EXPIRES_IN. |
| `COOKIE_SECURE` | Secure cookies | `false` | true / false | Network policy — a wrong value either leaks the refresh cookie over HTTP or breaks login completely. |
| `CORS_ALLOWED_ORIGINS` | CORS allowed origins | `http://localhost:3000` | text | Security boundary — read once when the CORS middleware is built. |
| `WORKSPACE_ROOTS` | Host file reader roots | *(empty)* | text | Host filesystem allowlist — a web form for it would turn an admin login into a local file read. |
| `MAX_FREE_TENANTS` | Free tier tenant limit | `3` | integer | Licensing enforcement — editable from the UI it would let anyone lift the free-tier limit. |
| `SEED_ALLOW_WEAK_PASSWORD` | Allow weak seed password | `false` | true / false | First-run switch read only by scripts/seed.py; not read by the application at all. |
| `TESTING` | Testing mode | `false` | true / false | Test-runner switch; must never be flippable by a running instance. |
| `LOG_LEVEL` | Log level | `INFO` | text | Read directly from os.environ at startup, before logging is configured. |

## Run registry & stream liveness

Lease, heartbeat and grace windows of the authoritative session run registry.  Coupled invariants — kept in the environment on purpose.

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `RUN_LEASE_TTL_SECONDS` | Run lease TTL | `20` | integer | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_HEARTBEAT_INTERVAL_SECONDS` | Lease heartbeat interval | `2.0` | number | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_DB_HEARTBEAT_INTERVAL_SECONDS` | Durable heartbeat interval | `5.0` | number | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_LOST_GRACE_SECONDS` | Lost-run grace window | `30` | integer | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_LOST_CONFIRM_SECONDS` | Lost-run confirm delay | `1.0` | number | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_USER_INDEX_TTL_SECONDS` | User index TTL | `86400` | integer | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_LAST_MARKER_TTL_SECONDS` | Outcome marker TTL | `90` | integer | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `RUN_STATUS_POLL_INTERVAL_SECONDS` | Status stream poll interval | `1.0` | number | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |
| `STREAM_CANCEL_TTL_SECONDS` | Cancel flag TTL | `60` | integer | Liveness invariant (grace > lease > heartbeat): editing it from a form is how crash detection breaks. |

## Deprecated

Declared in `Settings` but no longer read by any code.

### Environment only

| Variable | Label | Default | Type | Why it is not editable |
|---|---|---|---|---|
| `A2A_TASK_TTL_SECONDS` *(deprecated)* | A2A task TTL (unused) | `86400` | integer | Deprecated — no code reads this value. |

## See also

- `infrastructure/env.example` — the same keys as a copy-paste env file.
- `docs/deployment.md` — how the env file is supplied to the stack.
- `docs/admin-guide.md` — the `/admin/settings` screen that edits these
  values, and what a *set by environment* / *restart required* badge means.
- `backend/src/core/settings_registry.py` — the machine-readable source.
