# Backend Architecture — PH Agent Hub

The backend of PH Agent Hub is the core service responsible for agent execution, model orchestration, tool integration, authentication, multi-tenant routing, and all persistent data operations. It exposes the APIs and streaming interfaces consumed by the single React frontend, which contains separate chat and admin areas.

This document defines the backend's responsibilities, internal structure, and integration points.

---

## 1. Backend Responsibilities

The backend provides the following core capabilities:

### **1.1 Agent Execution**
- Runs agent loops using the [Microsoft Agent Framework (MAF)](agent-framework-integration.md) — Python package `agent-framework`
- Agents are assembled per request from tenant and session state (model, template, skill, active tools)
- Supports multi‑step reasoning and tool calling via MAF's `Agent` and `Workflow` primitives
- Provides a DeepSeek‑compatible stabilization layer implemented as MAF middleware (JSON repair, retries, output filtering)
- Supports streaming responses and agent events to the chat area via SSE

### **1.2 Model Orchestration**
- Supports multiple model providers (DeepSeek, OpenAI, Anthropic, Ollama, local models, etc.)
- Allows per‑tenant model configuration
- Allows administrators to enable/disable models
- Provides routing logic for selecting the correct model per request

### **1.3 Tool Execution**
- MCP (Model Context Protocol) tools — connect to external MCP servers and sync their tools
- A2A (Agent-to-Agent) Protocol tools — discover remote A2A agents via Agent Cards and use their skills as tools
  - `services/a2a_service.py` — CRUD, connection test, tool sync, Agent Card resolution with version negotiation
  - `services/a2a_circuit_breaker.py` — Redis-backed circuit breaker for A2A servers (consecutive failure tracking, auto-recovery)
  - `services/a2a_client.py` — resilient `send_message` wrapper with configurable timeouts, retry with exponential backoff, structured logging, and call log persistence
  - `tools/a2a.py` — builds MAF-compatible tool callables from A2A Tool records; delegates to the resilient client
- ERPNext API tools (per‑tenant with optional per‑user credentials)
- Membrane tools
- Custom tools (Python modules)
- Tool permission enforcement based on user roles and tenant settings
- Session-level tool activation: users may activate tenant-approved tools per session; the active tool list is enforced at execution time
- Managers may create, edit, and delete tools within their tenant

**Parallel Tool Execution (Issue #447):** When the LLM returns multiple
`tool_calls` in a single response for independent operations, MAF executes
them concurrently via `asyncio.gather`. The system prompt includes guidance
encouraging the LLM to batch independent calls. The feature is gated by
`AGENT_PARALLEL_TOOLS_ENABLED` (default `True`) in `backend/src/core/config.py`.
Streaming SSE events include a `batch_id` field so the frontend can display
parallel execution indicators. Parallel batches count as a single step toward
`AGENT_MAX_STEPS`, preventing premature termination.

**Runaway-guard hardening (Issue #579):** Two defects let a tool-heavy turn
run away. First, the `AGENT_MAX_STEPS` guard in `_run_agent_stream` was nested
inside the per-content loop, so it over-counted steps and its `break` never
exited the stream (the run continued to MAF's own `max_iterations=40`). Second,
MAF's limit then fired a *final request with tools disabled*; DeepSeek answered
with native DSML tool-call markup (`｜｜DSML｜｜`, `<｜tool_calls｜>`) which leaked
into the response as text. The guard now runs once per update and genuinely
terminates the stream; `get_chat_client` binds MAF's
`function_invocation_configuration["max_iterations"]` to `AGENT_MAX_STEPS + 1`;
`strip_dsml_markers` removes leaked markup from live deltas and persisted text;
and repeated identical tool calls end the turn early
(`AGENT_LOOP_DETECTION_ENABLED` / `AGENT_LOOP_REPEAT_THRESHOLD`). Early stops
emit a synthetic final message so the turn never ends on an empty bubble.

**Run budgets (Issue #595):** Each skill (via its existing `agent_config` JSON column) and template (via the new nullable `agent_config` JSON column, migration `t7u8v9w0x1y2`) can carry per-run budget keys `max_steps` (integer 1..500) and `max_input_tokens` (integer >= 0, `0` = unlimited). Budgets are per agent invocation: the autopilot's internal turns each get the budget, the autopilot run-level `AUTOPILOT_MAX_TOKENS` is unchanged, sub-agent tokens are billed to the parent turn but not counted in its mid-run budget, and workflows are unchanged. Precedence per dimension is skill → template → global fallback (`AGENT_MAX_STEPS` for `max_steps`, `AGENT_MAX_INPUT_TOKENS` for `max_input_tokens`); `AGENT_BUDGET_WARN_RATIO` sets the warning fraction and `AGENT_MAX_STEPS_CEILING` bounds admin-supplied per-skill/template step values. `max_steps` counts model round-trips that executed at least one tool — a parallel batch counts as ONE step (Issue #447) — while `max_input_tokens` counts cumulative provider-reported input tokens (cache hits included) for one agent invocation/turn. At `ceil(budget * AGENT_BUDGET_WARN_RATIO)` the stream emits a `budget_warning` event (once per dimension); at 100% it stops and emits a `budget_exceeded` event with `kind` = `"steps"` or `"input_tokens"`, then makes one tool-less wrap-up call and appends a deterministic footer to the final text (`_Budget: 70 steps / 12,000,000 input tokens · Used: 70 steps, 78 tool calls, 12,345,678 input tokens_`). Non-streaming runs bind MAF's `max_iterations` to the effective `max_steps + 1`; a token-budget overage cannot interrupt the run mid-loop, so it is reported after the fact (`budget_exceeded=true` in metrics plus a short notice appended to the response). If the provider never reports usage mid-stream, the token budget cannot bind, so `budget_enforced=false` is recorded and a warning is logged. `steps` (model rounds) and `tool_calls` (individual tool executions) are now reported so a run is never ambiguous.

**Session statistics (3.18.0):** `GET /chat/session/{id}/usage` folds two
sources. Persisted assistant `metrics` parts carry the durable per-turn
figures; while a turn is still streaming, a Redis key
`session:live_usage:{session_id}` carries the in-flight counters and the
endpoint merges it unless the same `message_id` is already persisted (a
15-minute freshness guard ignores a crashed runner). Usage queries include
soft-deleted messages, so lifetime totals survive a transcript edit.

The v2 `metrics` fields are `model_llm_ms`, `model_ttft_ms`,
`model_ttft_steps`, `decode_ms`, `decode_tokens`, `cache_write_tokens`,
`uncached_input_tokens`, and `timing_model`. `llm_ms`/`ttft_ms`/`steps` keep
their legacy turn-based meaning for old readers; the endpoint prefers the v2
fields per message and reports `timing_model` = `round`, `turn`,
`workflow_executor`, `mixed`, or `none`. `steps` in the API is the sum of model
rounds (falling back to the old tool-batch count); `tool_steps` keeps the old
count. TTFT is a per-round first-token mean, TPS is decode-only, and LLM time
is the sum of measured round wall time, so parallel tools cannot make it
negative or zero. Provider usage is normalized at ingestion by
`agents/usage_buckets.py`: Anthropic's cache-qualified keys and input that
excludes cache traffic, OpenAI Responses' `openai.cached_input_tokens`, and
MAF's standard keys all become disjoint input/cache-read/cache-write/output
buckets. Streamed usage is accumulated by `_run_agent_stream`: MAF's
function-invocation layer (core ≥1.22, including the pinned 1.26) rewrites every
usage content from the second model round onward into a run-cumulative snapshot
tagged `merge_mode="replace"`, so the runner adds only that sample's difference
from the rounds already accounted within the same `agent.run` attempt;
per-request samples are still summed, and a per-attempt baseline keeps a
reasoning-only retry's fresh cumulative series from being measured against the
previous attempt. The resulting `tokens_in` / `cumulative_input_tokens` is the
provider aggregate for the turn, not a sum of cumulative snapshots (Issue
#682). Workflow turns report executed executors and executor wall time
(`timing_model="workflow_executor"`) but do not enter TTFT/TPS averages.
Legacy messages without v2 timing keep their LLM/tool time and omit TTFT/TPS
rather than presenting the old per-turn first-text value as model latency.

**Reasoning-only rounds and reasoning integrity (Issues #639, #640):** A model
round that streams `reasoning_content` but produces no text and no tool call
cannot continue the turn; it used to be accepted as the natural end, so the
terminal path reported `empty_output` with no retry and no recorded reason.
`_run_agent_stream` now closes every model round on the provider's
`finish_reason` chunk and tracks that round's text, reasoning and tool
activity. A round with reasoning but no text and no tool call is logged
(model id, `finish_reason`, reasoning size, effective `max_tokens`) and retried
once: the retry re-enters `agent.run` with the run's own conversation
(assistant rounds, tool results, the reasoning-only reply) plus a directive
nudge, so it resumes instead of restarting. If no conversation can be recovered
or the retry is degenerate too, the #579 tool-less wrap-up produces the final
message, so such a turn never ends on an empty bubble. The persisted
per-message `metrics` part now also carries `finish_reason` (why the final
round stopped — `stop` vs `length`), `provider_usage` (the provider-reported
input/output/cache totals behind the turn's token fields) and
`reasoning_only_retried`.

Reasoning whitespace is content: streamed reasoning arrives one token per
delta, so each delta is persisted and re-sent as `reasoning_content` verbatim.
The DSML sanitiser trims a delta only when it actually removed leaked markup
(previously it `.strip()`ed every delta, deleting every space and newline and
fusing the reasoning into one run-on string). The final answer text is still
trimmed when it is stored.

**Every assistant message must echo `reasoning_content` (Issues #661, #664):**
with `tools` present, DeepSeek thinking mode requires `reasoning_content` to be
passed back in *all* subsequent requests, for every assistant message — "even
for turns where the model did not perform a tool call" (thinking-mode guide,
Tool Calls). The client reconstructed it from the streamed `text_reasoning`
contents, but only when there was reasoning to reconstruct, so the *next*
request was rejected with `400 - The reasoning_content in the thinking mode
must be passed back to the API` and the turn aborted through the #642
interrupted wrap-up after the tools had already run. Two shapes of message
reached the API without the key:

- a thinking round that emitted a tool call with **no reasoning** (the
  original #664 report — 3.15.3/3.15.4 sessions died on the request after such a
  round), and
- a **synthetic assistant message** inserted by in-run compaction: MAF replaces
  older tool-call rounds with `[Tool results: …]` summaries that never had
  reasoning. This is why #664's first fix — limited to tool-call messages — did
  not stop the 400 on 3.15.5: every real round in that session had reasoning,
  and the only reasoning-free assistant messages were the compaction summaries.
  It also explains the version boundary: compaction only became reachable for
  large-window models when Issue #652 clamped the budget to
  `COMPACTION_TOKEN_CEILING`, so 3.14.x sessions never produced those messages.

The client now sends `reasoning_content: ""` on every prepared assistant
message that has none while thinking is on (nothing when thinking is off, where
DeepSeek rejects the field), so a compacted request is accepted and a
tool-call round with no reasoning no longer poisons the next request. A test
runs real MAF compaction and asserts every assistant message in the projected
request carries the field.

**A turn may never end without answer text (Issue #642):** the #639 retry only
covered a round with reasoning, no text and *no* tool activity on a cleanly
exhausted stream, so two shapes of empty turn still escaped it. A round can end
with `finish_reason=tool_calls` and never receive a tool result (the execution
raised, the stream was aborted, or an approval stalled), and a stream can end
uncleanly (provider error, `MAF_STREAM_IDLE_TIMEOUT`, client disconnect) and
break the loop before the round is classified at all. Both left the turn with
zero answer characters; because the reasoning segment is still persisted, the
run was then reported as `completed`, so the client showed an empty bubble and
offered no retry.

`_run_agent_stream` now snapshots `tool_results` per round alongside
`tool_activity`, treats a round that called a tool and received no result as
degenerate (same one-shot #639 nudge retry), and records how the stream ended
(`stream_end`: `clean`, `abort`, `idle_timeout`, `loop`, `budget`). An unclean
end is never re-driven — the aborted round may have been mid-write, so a nudge
could repeat a side effect — instead it sets `stop_reason="stream_interrupted"`
and falls through to the tool-less #579 wrap-up. After the loop, a turn that
produced no answer text at all sets `stop_reason="no_answer"` and is concluded
the same way, so an empty bubble is no longer reachable. The terminal state now
requires non-empty answer text before it may report `completed`; a
reasoning-only message is reported as `failed` / `empty_output` so the client
offers a retry. `finish_reason` is closed per model round (it was only reset per
attempt, so it could describe an earlier round), and the per-message `metrics`
part also carries `final_round_finish_reason`, `stream_end`, `rounds`,
`attempts`, `pending_tool_calls_at_end` and `stop_reason`.

**Slow tools must not kill a turn, and an interrupted turn must still answer
(Issue #645):** the #642 guard keyed on `turn_text_chars == 0`, so a one-line
preamble ("I'll start by reading the prompt…") streamed before the tool calls
defeated it, and a turn that died mid-tool was still persisted as `completed`.
The single 120s watchdog covered both model silence and tool execution, and
MCP tools carried no per-request timeout, so a hung MCP server held the stream
silent until the watchdog fired. The stream budget is now phase-aware:
`AGENT_STREAM_IDLE_TIMEOUT_SECONDS` (default 120s) applies while the model
generates, `AGENT_TOOL_PHASE_TIMEOUT_SECONDS` (default 360s, floored above the
configured per-tool timeouts and `SUBAGENT_TIMEOUT`) applies while a tool batch
runs, and `AGENT_MAX_TURN_SECONDS` (default 1800s) caps the whole turn with
`stop_reason="turn_deadline"`. MCP tools receive `MCP_TOOL_TIMEOUT_SECONDS`
(default 180s) as MAF's `request_timeout`, so a hung server becomes a normal
tool error the model can react to instead of a silent stream. On an unclean
end the turn sets `stop_reason="stream_interrupted"` unless the round that was
cut short already rendered its answer and stopped normally; the wrap-up call
is bounded by `AGENT_WRAPUP_TIMEOUT_SECONDS` (default 60s), and the abandoned
MAF stream is closed so an in-flight tool cannot finish an orphan side effect
after the turn is reported.

**A turn records what it handed the model (Issue #661):** a session could show
the stored user message but not the string the model actually received, so a
model that lost the thread and a message-fidelity failure looked identical in
an export. Every new agent and workflow turn now persists six fields inside its
`metrics` part: `user_message_chars`, `user_message_sha256`,
`user_message_head`, `user_message_tail`, `history_messages` and
`contextualized`. They are computed from the exact string passed to
`agent.run(...)` — i.e. after contextualization, never from the stored row — so
a turn that replayed no history hashes to the stored message and a
contextualized turn deliberately does not. Head *and* tail are kept (200
characters each): the observed loss was at the end of the message, and a
head-only preview would have looked healthy three times. `history_messages`
counts the stored messages that actually rendered into the replayed
`[Previous conversation]` block (the count and the renderer share one filter)
and `contextualized` says whether that block was prepended at all. The values
are bounded (≤ ~450 characters per turn) so a 176 KB file-injected message
cannot enlarge the row; they ride inside the existing JSON content, so exports
round-trip them and an export without them still imports. A workflow turn hashes
the workflow's input message (`null` on a checkpoint resume). The digest is not
re-taken for the one-shot reasoning-only retry; `reasoning_only_retried` flags
that case.

The same issue closed the two ways the hub could hand the model a conversation
without the user's request while the transcript kept it. First, MAF's in-run
compaction budget fallback keeps only the last non-system message group, so on
a tool-heavy turn the request is the first thing excluded; the composed
strategy is now `TurnInputPreservingCompaction`, which re-includes the request
group after MAF's pass (it is a few hundred characters and costs almost
nothing) and counts the rounds in which compaction changed the conversation at
all. That count is the turn's seventh, additive metric key — `context_compacted`
— so an export can tell "the model lost the thread" from "the model never had
the thread". The trigger became *reachable* when Issue #652 clamped the
mid-run budget to `COMPACTION_TOKEN_CEILING` (150K): a 1M-window model keeps a
700K budget in 3.14.x, where a 300K-token turn was never compacted, and gets
150K afterwards. Second, the early-stop wrap-up call built
`Original request:` from the first 2,000 characters of the *contextualized*
prompt, so on a long conversation the real request was past the cut; it now
receives the user's stored message (clipped head+tail by
`HISTORY_TOOL_RESULT_MAX_CHARS`) and is therefore about the actual request.

When a model stream dies mid-turn, the turn is concluded through the
tool-less wrap-up, so the outer producer never sees an exception and the cause
used to survive only in the server log. The metrics part now also carries
`stream_error` — `{type, message (first 500 chars), code}` or `null` on a clean
turn — so an export alone says whether a failed turn lost its provider stream,
and why.

Issue #672 added the provenance an export needs to be readable as evidence.
The metrics part names `app_version` — the build that *recorded* the turn, as
opposed to the export's top-level `app_version`, which names the build that
produced the export (Issue #659): a session recorded on an older build and
exported on a newer one otherwise looks like a current build that omitted
keys. It also persists `cumulative_input_tokens` and
`context_pressure_at_input_tokens` (the value that counter had when the
`context_pressure` event fired, `null` when it never did). The export that
opened the issue reported `context_pressure: true` beside
`context_pressure_threshold: 20,000,000` and a 10.5M-token turn — a
combination the code cannot produce and no reader could resolve; a new turn
carries the evidence for the flag instead. `avg_input_tokens_per_step` now
divides the cumulative counter, because Issue #595 may replace `tokens_in`
with the final round's usage and turn a ~111K per-step cost into a few
thousand.

Note that on the streaming path the user message is persisted before the
context is built, so it is itself part of the replayed block and a first
streaming turn reports `contextualized: true` with `history_messages >= 1`.
The fields describe what actually reached the model, which is the point;
changing that replay is a separate issue.

**Auto Tool Selection (Issues #287, #439):** Instead of requiring users to
manually activate tools per session, the agent can automatically select
relevant tools from the available pool. The LLM receives tool definitions
and chooses which to invoke based on the user's request. The number of tools
presented to the LLM is capped by `AUTO_SELECT_TOOLS_TOP_K` (default `8`).
This feature works alongside manual tool activation — both are supported.

**Autopilot Mode (Issue #446):** An autonomous multi-turn execution mode
where the agent continues working without requiring a user prompt after each
response. The autopilot controller manages turn boundaries, invokes the
agent in a loop, and can pause/resume execution. Protections include
`AUTOPILOT_MAX_TURNS` (default `20`) to prevent runaway sessions and
`AUTOPILOT_MAX_TOKENS` (default `0` = unlimited) for cumulative token limits.
Progress is streamed via SSE and displayed in a dedicated UI.

**Workflow Engine (MAF 1.19.0):** Skills with `skill_type=workflow_based` are
executed as multi-step, multi-model agent graphs via the MAF 1.19.0 Workflow
API. A workflow is defined in a Python module as a `WorkflowDefinition`
Pydantic model; it declares steps with independent model/provider config,
tools, and prompts. Steps execute sequentially (or in parallel where declared),
each step producing its own LLM response and tool results. Progress streams as
SSE `workflow_step` events (`{workflow_key, step_id, step_index, total_steps,
status}`) so the frontend can render per-step indicators. Per-step failures
are reported directly (no fallback to single-agent execution). Includes a
two-step example workflow: `web_research_report` (research → report).

**Background Tasks (Issue #449):** Long-running agent executions that run
independently of the user's current chat session. Users can start a task in
background mode, navigate away, and receive a notification when it completes.
Configurable limits: `MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER` (default `3`)
and `BACKGROUND_TASK_TIMEOUT_SECONDS` (default `3600`).

**Scheduled Tasks (Issue #297):** Time-based autonomous agent execution
scheduled at specific times or intervals. Supports one-shot (run at datetime)
and recurring (cron-like) schedules. Tasks are stored in the database with
states: `ACTIVE`, `PAUSED`. A background scheduler loop polls for due tasks
at `SCHEDULER_POLL_INTERVAL_SECONDS` (default `30`). Users and admins can
create, pause, resume, and delete scheduled tasks.

**Notifications:** Users receive notifications for background task completion,
scheduled task events, and other agent-triggered events. Notifications are
stored in the database with read/unread state. The API provides list, mark
read, mark all read, and unread count endpoints. The frontend displays a bell
icon with unread badge.

### **1.4 Authentication & Authorization**
- JWT‑based authentication
- Three user roles:
  - **admin** — platform-wide access; manages all tenants and platform configuration
  - **manager** — tenant-scoped operator; can manage tools, models, templates, skills, and users within their own tenant
  - **user** — end user; chat area access only
- Tenant isolation enforced on every request
- Per‑tenant model and tool access rules
- Role claims in JWT used for endpoint-level permission enforcement
- Security and tenant-isolation behaviour is validated by an automated test suite (see [security-testing.md](security-testing.md))

### **1.5 Data Storage**
- Users, roles, tenants (with tenant count gated by license on free tier)
- Models and tool configurations
- MCP server configurations (encrypted env vars and headers stored at rest)
- A2A server configurations (encrypted auth tokens and headers stored at rest; cached Agent Cards)
- Templates, user prompts, and skills (tenant-shared and user-owned)
- Permanent chat sessions and messages (MariaDB)
- Temporary chat sessions (Redis with TTL; purged on logout or expiry, convertible to permanent)
- Message branches, soft-deleted messages, and message feedback
- Session-level active tool associations (auto-synced on skill change)
- User-scoped session folders (single-level; a session belongs to at most one folder, NULL = "Unfiled") — Issue #526
- Memory items (per user, optionally per session; supports manual user entries, pagination, and cross-session retrieval)
- RAG documents
- ERPNext instance configurations
- License verification (Ed25519 signature-based; optional for Pro tier)
- Schema defined as SQLAlchemy ORM models; migrations versioned and applied with Alembic

### **1.6 Multi‑Tenant Routing**
Each request is routed based on:
- JWT tenant claim
- Tenant‑specific model list
- Tenant‑specific tool list
- Tenant‑specific ERPNext instance (optional)
- Tenant‑specific templates and shared skills
- User‑owned prompts and personal skills within the tenant boundary

### **1.7 Spending Limit Enforcement**
Tenants with a numeric `balance_euros` have a spending limit enforced on every agent run:

1. **Pre-flight check**: Before any LLM call, the agent runner queries the tenant's balance. If `balance_euros <= 0`, the request is rejected with HTTP 402 (`InsufficientBalanceError`) and a clear error message.
2. **Unlimited tenants**: Tenants with `balance_euros IS NULL` are skipped entirely — no check, no deduction.
3. **Post-call deduction**: After a successful agent run (both streaming and non-streaming), the computed cost from the usage log is atomically deducted: `UPDATE tenants SET balance_euros = balance_euros - cost WHERE id = :tenant_id`.
4. **Last-call grace**: A call is allowed if `balance > 0` at the time of the check, even if the cost exceeds the remaining balance — the balance may go negative after that one call, blocking subsequent requests.
5. **Audit trail**: Every balance change is recorded in the `balance_transactions` table with a snapshot of the balance after the transaction.

The balance is stored and updated directly in MariaDB using atomic `UPDATE` statements — no Redis dependency is needed for this feature.

### **1.7 Extensibility**
The backend is designed to be fully patchable:
- Custom model adapters
- DeepSeek monkey‑patching
- Custom tool runners
- Custom agent behaviors
- Skill definitions mapped to MAF agents and workflows via `maf_target_key` (see [agent-framework-integration.md](agent-framework-integration.md))
- Middleware for request/response processing

---

## 2. High‑Level Backend Architecture

```
┌──────────────────────────────────────────────┐
│                API Layer (REST)              │
│  - Auth endpoints                             │
│  - Chat endpoints                             │
│  - Admin endpoints                            │
└──────────────────────────────────────────────┘
                 │
                 ▼
┌──────────────────────────────────────────────┐
│          Agent Orchestration Layer           │
│  - Agent loop                                │
│  - Tool calling                              │
│  - DeepSeek stabilizer                       │
│  - Model routing                             │
└──────────────────────────────────────────────┘
                 │
                 ▼
┌──────────────────────────────────────────────┐
│              Integration Layer               │
│  - Model adapters                            │
│  - ERPNext client                            │
│  - Membrane client                           │
│  - Custom tools                              │
└──────────────────────────────────────────────┘
                 │
                 ▼
┌──────────────────────────────────────────────┐
│               Persistence Layer              │
│  - MariaDB (primary DB)                      │
│  - Redis (cache, queues, memory)             │
│  - MinIO (object storage for file uploads)   │
│  - MariaDB embedded vectors (RAG)            │
└──────────────────────────────────────────────┘
```

---

## 3. API Structure

### **3.1 Authentication**
```
POST /auth/login
POST /auth/refresh
GET  /auth/me
```

### **3.2 Chat**
```
POST   /chat/session
GET    /chat/session/:id
PUT    /chat/session/:id
POST   /chat/session/:id/message
GET    /chat/session/:id/messages
PUT    /chat/session/:id/message/:msgId
DELETE /chat/session/:id/message/:msgId
POST   /chat/session/:id/message/:msgId/regenerate
POST   /chat/session/:id/message/:msgId/feedback
GET    /chat/session/:id/stream
DELETE /chat/session/:id
POST   /chat/session/:id/finalize       # Convert temp → permanent (v1.10)
GET    /chat/sessions                    # Full list (legacy; no preview)
GET    /chat/sessions/sidebar            # First page per folder group + totals
GET    /chat/sessions/sidebar/group      # One page of a single group
GET    /chat/sessions/search
GET    /chat/folders                    # List folders (Issue #526)
POST   /chat/folders                    # Create folder
PUT    /chat/folders/:id                # Rename / recolour / reorder
DELETE /chat/folders/:id                # Delete folder (sessions move to Unfiled)
```

> **`GET /chat/sessions/sidebar?per_group=5`** — paged sidebar source. Returns the first *per_group* sessions (1..50, default 5) of every non-empty folder group, each with the group's full visible count:

```json
{ "per_group": 5,
  "groups": [
    { "key": "<folder-id>", "folder_id": "<folder-id>", "total": 12, "sessions": ["…"] },
    { "key": "unfiled", "folder_id": null, "total": 80, "sessions": ["…"] }
  ] }
```

> **`GET /chat/sessions/sidebar/group?group=<id|unfiled>&offset=0&limit=5`** — one page of a single group, plus its `total`. `group=unfiled` targets sessions with `folder_id IS NULL`; any other value must be a folder owned by the caller (unknown/foreign ids return 422). Sessions are ordered `is_pinned DESC, updated_at DESC, id DESC`. The client deduplicates by id, so offset pagination tolerates reordering between refreshes. The legacy `GET /chat/sessions` remains for full-list clients and no longer computes the unused `last_message` preview.

> **`POST /chat/session/:id/finalize`** — Converts a temporary (Redis) session into a permanent (MariaDB) session. Migrates messages, tool activations, and file uploads. Returns the new permanent session. Requires the session to be in temporary mode.

> **`GET /chat/sessions/search?q=<term>&scope=<scope>`** — Session search across a user's permanent sessions.
> - `q` (required): the search term.
> - `scope` (optional, default `all`): limits which fields are searched — `all` (title + content + tag), `title`, `content`, or `tag`. Invalid values return 422.
> - Each result extends the standard session payload with `matched_fields` (e.g. `["title", "content"]`) indicating which scopes matched, so clients can show *why* a session matched when searching `all`.

> **Session folders** (Issue #526) — Sessions can be grouped into user-scoped, single-level folders. `sessions.folder_id` is nullable; `NULL` means the session appears under "Unfiled" in the sidebar. Folder ids are validated against the caller's own folders on both session creation and update, so a session can never be filed into another user's folder. Move a session with `PUT /chat/session/:id` and `{"folder_id": "<id>"}`, or `{"folder_id": null}` to unfile it. Deleting a folder keeps its sessions and moves them to Unfiled. Folders are not supported for temporary (Redis) sessions.

### **3.2.1 Current Session Context** *(Issue #572)*

The agent is told which conversation it is running in, so it can cite that conversation in its answers and in anything it writes downstream.

**System prompt block.** `_build_system_prompt()` (`src/agents/runner.py`) appends a `## Current Session` block directly after the platform identity, before the template. It carries the session id and, when one exists, the canonical URL. Admins may also reference the running session from a template system prompt with the literals `{{SESSION_ID}}` and `{{SESSION_URL}}`; both are expanded when the prompt is assembled. `{{SESSION_URL}}` expands to a short "no resolvable link" marker rather than an empty string when the session has no link.

**Workflow steps.** Step agents are built from `step.instructions` (or the registered agent module's `INSTRUCTIONS`) and never receive the session system prompt, so `build_workflow()` takes an optional `session_context` string and appends it to every step's instructions. `instructions` is a config-only property and is absent from MAF's `graph_signature`, so this per-run text does not affect edit classification or checkpoint resumability. A resumed run passes the same block, so the session id and URL do not change across a pause/resume.

**Tool invocation context.** Every tool invocation is seeded with `session_id` and `session_url` in addition to `session_data` (`_seed_invocation_kwargs`). A tool opts in by declaring `ctx: FunctionInvocationContext | None = None` and reading `ctx.kwargs`. For a `FunctionTool` these values are kept separate from the model-supplied arguments, so the model cannot override them — which is what makes the value trustworthy in a downstream record. See `docs/agent-framework-integration.md` for the contract and its MCP caveats.

**URL shape and access.**
- Shape: `{FRONTEND_URL}/chat/{session_id}` — the same link the scheduler publishes in notification emails. No tenant segment is included; a deployment resolves the tenant from the signed-in user.
- **Authentication is required.** `/chat/:sessionId` sits behind the frontend route guard and `GET /chat/session/:id` enforces `_require_session_owner` (owner *and* tenant match). A link published into a record therefore resolves only for the user who owns the session, and only while signed in. There is no public or share-token view.
- **Ids are not guessable or enumerable.** `sessions.id` is a UUID4 primary key, not sequential, so a published link cannot be walked to another session.
- The id is stable for the life of the session and never changes between turns.

**When no link is available.** The block states that no URL exists instead of omitting the field, and `session_url` is left out of the invocation kwargs entirely. This applies when `FRONTEND_URL` is unconfigured, and for ephemeral guest identities created by the embed widget (`guest:<embed_config_id>`) and demo mode (`demo:<tenant_id>`) — neither has an account that can sign in, so `/chat/{id}` is unreachable for them.

**Retention.** See `docs/data-model.md` §3.1 for the per-session-type retention rule. A link is only as durable as its session: temporary sessions expire, and a user can delete a permanent session at any time, which revokes its link.

### **3.3 File Uploads**
```
POST   /chat/session/:id/upload
GET    /chat/session/:id/uploads
GET    /chat/session/:id/upload/:fileId/url
DELETE /chat/session/:id/upload/:fileId
```

### **3.4 Embed Widget**

Widget endpoints are public (no user auth) — they use a guest token or short-lived
guest JWT instead:
```
GET    /api/widget/config/:token         # Bootstrap: returns theme + guest JWT + session
GET    /api/widget/session                # Get session info (guest JWT)
GET    /api/widget/session/messages       # List messages (guest JWT)
POST   /api/widget/session/message        # Send message + SSE stream (guest JWT)
DELETE /api/widget/session/stream         # Stop streaming (guest JWT)
```

Admin embed config management (requires auth):
```
GET    /api/admin/embed-configs           # List configs
POST   /api/admin/embed-configs           # Create config
GET    /api/admin/embed-configs/:id       # Get config
PUT    /api/admin/embed-configs/:id       # Update config
DELETE /api/admin/embed-configs/:id       # Delete config
POST   /api/admin/embed-configs/:id/regenerate-token  # Regenerate guest token
```

See [`embed-widget.md`](embed-widget.md) for full documentation.

### **3.5 User-Facing Configuration**
```
GET  /models
GET  /templates
GET  /prompts
POST /prompts
PUT  /prompts/:id
DELETE /prompts/:id
GET  /skills          (supports ?page=&page_size=&search=&sort_by=&sort_dir=)
POST /skills
PUT  /skills/:id
DELETE /skills/:id
```

### **3.5 Memory**
```
GET    /memory                 # paginated list (optional ?session_id=)
POST   /memory                 # create a global entry (source="manual")
PUT    /memory/:id             # update key/value (owner only)
DELETE /memory/:id             # delete one entry (owner only)
GET    /memory/export          # full JSON export (optional ?session_id=)
DELETE /memory                 # clear every entry for the caller
POST   /memory/merge           # merge source entries into a target entry
```

Memory supports pagination via `?page=&page_size=` query parameters. When a `session_id` filter is applied, global memories (`session_id IS NULL`) are also included alongside session-scoped entries.

User-initiated create, update, delete, clear and merge are written to the audit
log (`memory.created`, `memory.updated`, `memory.deleted`, `memory.cleared`,
`memory.merged`). Payloads carry the key and changed field names — never the
stored value.

**Growth policy** (`memory_service.prune_memories`) runs on every write path
(API create and the agent's `save_memory` tool). It only ever deletes
`source="automatic"` global entries: `MEMORY_MAX_ENTRIES_PER_USER` (default 500,
0 disables) caps the global entry count by removing the oldest automatic
entries, and `MEMORY_RETENTION_DAYS` (default 0 = disabled) removes automatic
entries older than that. User-created entries are never pruned.

**Prompt injection** (`select_memories_for_prompt`) injects only global entries.
When the user has more entries than `MEMORY_PROMPT_MAX_ENTRIES` and
`MEMORY_PROMPT_SEMANTIC_RANKING` is enabled, the candidate pool
(`MEMORY_PROMPT_CANDIDATE_ENTRIES`) is ranked by embedding similarity to the
current message — the same mechanism used for cross-session retrieval. Within
the limit the previous most-recently-updated ordering is kept, so the common
small-memory case never pays for embeddings.

### **3.6 Session Tools**
```
GET    /chat/session/:id/tools
POST   /chat/session/:id/tools/:toolId
DELETE /chat/session/:id/tools/:toolId
```

### **3.6.1 Remote Workspaces (Issues #692–#697)**
```
GET    /workspace/connections
GET    /workspace/connections/:id
POST   /workspace/connections
PATCH  /workspace/connections/:id
POST   /workspace/connections/:id/enable
POST   /workspace/connections/:id/disable
DELETE /workspace/connections/:id
PUT    /workspace/connections/:id/credential
GET    /workspace/connections/:id/credential
DELETE /workspace/connections/:id/credential
POST   /workspace/connections/:id/test
PUT    /chat/session/:id/workspace
```

`services/workspace_service.py` owns the connection lifecycle, per-user
encrypted keys, the one managed `type="mcp"` Tool row per connection, and the
session binding. `services/workspace_ssh.py` pins the host key explicitly,
authenticates with the caller's key, checks the root directory and probes for
`phub-remote`. The execution plane (Issue #693) is enabled by default
(`WORKSPACE_REMOTE_EXECUTION_ENABLED=true`; set false to disable):
`tools/workspace.py` builds one ssh-stdio `MCPStdioTool` per bound connection,
and `tools/mcp.py` returns no callables when the flag is false. Auto-select force-retains the already-built
workspace callable so the binding survives the shortlist. The hub image ships
`openssh-client` and bakes the pinned `phub-remote` release into
`/opt/phub-remote` (`PHUB_REMOTE_VERSION`, Issue #697);
`services/workspace_helper.py` pushes that build over the connection's verified
SSH session and keeps it current. Helper-side confinement, the destructive
policy and the approval tokens are enforced on the remote machine, not by the
hub.

**Approvals and audit (Issue #694)** reuse the existing run lifecycle:
`agents/workspace_gate.py` wraps the workspace MCP FunctionTools after
connect, catches the helper's `approval_required` error and raises MAF's
`UserInputRequiredException`.  `run_agent_stream` turns that into the
`chat_approval_required` event and a `paused` `chat_runs` row.
`services/workspace_approvals.py` owns the durable `chat_run_approvals` row,
the approve/deny/cancel/expire decisions and the one-audit-row-per-command
contract; `services/workspace_tokens.py` mints the Ed25519 token and
`services/workspace_audit.py` writes `workspace.exec`/`workspace.write` rows
through the normal `audit_service`.  Routes:

```
GET    /chat/session/:id/approvals
POST   /chat/session/:id/approvals/:request_id   {approved: bool}
DELETE /chat/session/:id/stream                 (also cancels a pending approval)
```

SSE adds `chat_approval_required`; `run_terminal.outcome` can be `paused`.

**Reviewed file changes (Issue #695)** reuse the same durable row: the helper
stores the exact operation in a short-lived `0600` plan and returns
`approval_required` with the plan id, plan/pre-image hashes and a bounded diff.
The hub persists only that metadata plus an encrypted diff preview; approving
calls the hidden `apply_plan` tool with a token bound to `(run, connection,
tool, plan_id, plan_sha256, expected_sha256)` and the helper re-checks the
pre-image before writing. A per-connection `review_mode`
(`off`/`destructive`/`always`) decides which mutations pause.

The helper protocol is `phub-remote/3` (older helpers are refused and replaced
by the automatic installer). Migrations: `b7d1c4e2a9f0` (connections),
`c8d2e3f4a5b6` (approvals + approval key), `d9e3f4a5b6c7` (helper state) and
`e9f0a1b2c3d4` (review mode + plan metadata).

### **3.7 Admin / Manager Users**
```
GET    /admin/users
POST   /admin/users
PUT    /admin/users/:id
DELETE /admin/users/:id
POST   /admin/users/:id/impersonate        # admin only (Issue #679)
DELETE /admin/users/:id/impersonate        # admin only — records the end event
```

> Admins see users across all tenants. Managers see only users within their own tenant. Scope is enforced by the backend using the `tenant_id` claim in the JWT.

**Impersonation (Issue #679):** `POST /admin/users/:id/impersonate` mints a
short-lived access token (`IMPERSONATION_TOKEN_TTL_SECONDS`, default 1800s)
whose `sub` is the target user and whose `act` claim identifies the acting
administrator. Only `admin` may call it; the target must be active, must not be
the caller, and must not be another administrator. Managers get 403. The token
is body-only, is never accompanied by a refresh token/cookie, and is rejected
if the DB role of the target is `admin` (for example after a promotion). The
client swaps its in-memory access token for the impersonation token, so every
subsequent request is enforced against the target's role and tenant. Exiting
restores the administrator's token and calls `DELETE /admin/users/:id/impersonate`
to record a best-effort end event. Actions performed while impersonating are
audited with the target as actor and `payload.impersonated_by = {id, role}` for
the administrator.

### **3.8 Admin Tenants** *(admin only)*
```
GET    /admin/tenants
POST   /admin/tenants
PUT    /admin/tenants/:id
DELETE /admin/tenants/:id
```

### **3.9 Admin / Manager Models**
```
GET    /admin/models
POST   /admin/models
PUT    /admin/models/:id
GET    /admin/models/:id/delete-impact
DELETE /admin/models/:id?delete_sessions=true&expected_sessions=N
```
`GET /admin/models/:id/delete-impact` returns the session, message, role-binding,
embed-config and running-session counts used by the admin confirmation dialog.
`DELETE` requires `delete_sessions=true` when any session uses the model; those
sessions are deleted with it. `expected_sessions` is the count the administrator
confirmed, so a stale dialog cannot delete unseen conversations. A live run
returns `409 sessions_running` and nothing is deleted or cancelled.

### **3.10 Admin / Manager MCP Servers** *(added in v1.10)*
```
GET    /admin/mcp-servers
POST   /admin/mcp-servers
PUT    /admin/mcp-servers/:id
DELETE /admin/mcp-servers/:id
POST   /admin/mcp-servers/:id/test-connection
POST   /admin/mcp-servers/:id/sync-tools
```

MCP (Model Context Protocol) servers let administrators connect external tool sources. Supported transports:
- **streamable_http** — remote HTTP/SSE endpoint
- **stdio** — local subprocess (`npx`, `uvx`, etc.)
- **websocket** — persistent bidirectional connection

Secret env vars and HTTP headers are encrypted at rest using the Fernet key and masked in API responses.

### **3.11 Admin / Manager Tools**
```
GET    /admin/tools
POST   /admin/tools
PUT    /admin/tools/:id
DELETE /admin/tools/:id
```

Tools now support a `mcp` type (alongside the existing `erpnext`, `membrane`, `datetime`, and many more — see the full list in §4). MCP tools are synced automatically from MCP server configurations via the `POST /admin/mcp-servers/:id/sync-tools` endpoint.

### **3.12 Admin Groups**
```
GET    /admin/groups
POST   /admin/groups
PUT    /admin/groups/:id
DELETE /admin/groups/:id
POST   /admin/groups/:id/models
DELETE /admin/groups/:id/models/:modelId
POST   /admin/groups/:id/tools
DELETE /admin/groups/:id/tools/:toolId
```

Groups are collections of models and tools that can be assigned to templates or skills for simplified configuration.

### **3.13 Admin Embed Configurations**
```
GET    /admin/embed-configs
POST   /admin/embed-configs
GET    /admin/embed-configs/:id
PUT    /admin/embed-configs/:id
DELETE /admin/embed-configs/:id
POST   /admin/embed-configs/:id/regenerate-token
```

Embed configurations control the embeddable chat widget appearance and behavior. See [`embed-widget.md`](embed-widget.md) for details.

### **3.14 Admin RAG Documents**
```
GET    /admin/rag/documents
DELETE /admin/rag/documents/:id
POST   /admin/rag/documents/:fileId/reindex
```

RAG document management — list, delete, and re-index uploaded documents. See [data-model.md](data-model.md) §4.2 for the data model.

### **3.15 Admin Sessions**
```
GET    /admin/sessions
GET    /admin/sessions/:id
DELETE /admin/sessions/:id
```

Administrative session viewing and cleanup. Admins see all sessions; managers see sessions in their own tenant.

### **3.16 Admin / Manager Templates**
```
GET    /admin/templates
POST   /admin/templates
PUT    /admin/templates/:id
DELETE /admin/templates/:id
```

### **3.17 Admin / Manager Skills**
```
GET    /admin/skills
POST   /admin/skills
PUT    /admin/skills/:id
DELETE /admin/skills/:id
```

### **3.18 Analytics and Audit**
```
GET /admin/usage
GET /admin/logs
GET /admin/audit
```

> `GET /admin/audit` is admin-only. Managers can access `/admin/usage` and `/admin/logs` scoped to their own tenant. Audit log entries are read-only — no delete endpoint is exposed.

### **3.19 Background Tasks** *(admin/manager)*
```
GET    /background-tasks           # List tasks (paginated, filterable by state)
POST   /background-tasks/:id/cancel  # Cancel a running background task
```

Background tasks are long-running agent executions that run independently of the user's current chat session. They support states like `RUNNING`, `COMPLETED`, `FAILED`, `CANCELED`. Tasks are tracked in the `autopilot_runs` table and can be viewed in the admin panel or from the user's chat sidebar.

### **3.20 Scheduled Tasks** *(admin/manager)*
```
GET    /scheduled-tasks            # List tasks (paginated, filterable by state)
POST   /scheduled-tasks            # Create a scheduled task
GET    /scheduled-tasks/:id        # Get task details
PUT    /scheduled-tasks/:id        # Update a scheduled task
DELETE /scheduled-tasks/:id        # Delete a scheduled task
POST   /scheduled-tasks/:id/pause  # Pause a scheduled task
POST   /scheduled-tasks/:id/resume # Resume a paused scheduled task
```

Scheduled tasks support time-based autonomous agent execution. States: `ACTIVE`, `PAUSED`. They can be one-shot (run at a specific datetime) or recurring (cron-like schedule). A background scheduler loop polls for due tasks.

### **3.21 Notifications** *(user)*
```
GET    /notifications              # List notifications (paginated, unread_only filter)
POST   /notifications/read/:id     # Mark a notification as read
POST   /notifications/read-all     # Mark all notifications as read
DELETE /notifications/read         # Delete all read notifications
POST   /notifications/run-finished  # Record a browser-notified run outcome
GET    /notifications/unread-count # Get unread notification count
```

Notifications are created for background task completion, scheduled task events, and other agent-triggered events. They are user-scoped with read/unread state tracking.

Chat runs also produce a record when they end while nobody is watching (`services/run_notifications.py`): failures are recorded whenever the user's notifications are enabled, and successful completions only when no browser was subscribed to the run's stream and the run lasted at least `NOTIFY_MIN_COMPLETED_SECONDS` (default `60`). These records point at a session (`reference_type = "session"`) and are gated by the user's notification preferences below.

Two writers can report the same finished run — that catch-up path and the browser's `POST /notifications/run-finished` — so run records carry a `dedupe_key` (`chat_run:<run_id>`, Issue #793) under a unique index on `(user_id, dedupe_key)`. `services/notification_service.create_notification` performs the insert inside a savepoint and returns `None` when the key already exists, which makes the write idempotent even when both requests arrive at once. Records created without a key (`TASK_*`, `TASK_SCHEDULED_*`) are unaffected: MariaDB allows many NULLs in a unique index.

Per-user preferences live in the `users.notification_prefs` JSON column and are normalised by `services/user_preferences.py`:

```
GET  /users/me                 # response includes notification_prefs
PUT  /users/me/notifications   # merge-update (omitted fields are preserved)
```

The preference keys are `enabled` (master switch, opt-in), `on_completion`, `on_failure`, and `sound`.

### **3.22 Update Semantics**

All `PUT` endpoints follow a consistent convention for handling request bodies:

- **Omitted field** — The field is absent from the JSON body. The existing value is **preserved** unchanged.
- **Explicit `null`** — The field is sent as `{"field_name": null}`. The DB column is **set to NULL** (if nullable).

This is implemented via Pydantic's `model_dump(exclude_unset=True)`, which returns only the fields the caller explicitly provided. The utility function `collect_update_fields(body)` in `backend/src/core/schemas.py` wraps this pattern and is used by all `PUT` endpoints.

**Before this convention** (legacy pattern), `PUT` endpoints used `if val is not None` guards that treated explicit `null` the same as omission, making it impossible for clients to clear nullable fields.

> Use `PATCH` semantics with `PUT`: send only the fields you want to change. See `backend/src/core/schemas.py` for the shared utility.

### **3.22.1 Datetime serialization** *(Issue #793)*

MariaDB's `DATETIME` carries no zone: the columns hold UTC, but SQLAlchemy hands back a **naive** `datetime`. Pydantic would then serialize it without an offset and the browser would read the string as *local* time (a UTC+2 user saw every timestamp two hours old). Three helpers in `backend/src/core/schemas.py` keep the wire format unambiguous:

- **`UtcDatetime`** — the type every datetime field of a response model under `src/api/` and `src/models/` uses. In Python it is still a `datetime`; in JSON it is `...Z`, and the OpenAPI field stays `string` / `date-time`. `tests/test_datetime_serialization.py` fails if a Pydantic model reintroduces a bare `datetime` field.
- **`iso_utc(value)`** — the same format for fields typed `str` (credentials, the session dict, RAG documents, the license `expires_at`, session export).
- **`to_naive_utc(value)`** — for a client-supplied timestamp that gets bound to or compared against a column (the message-list cursor, admin `date_from` / `date_to`). Without it an aware `Z` value would reach a MariaDB bind.

Request bodies and query params accept both forms: a naive value is treated as UTC (`as_utc`).

### **3.23 A2A Server** *(A2A Protocol — Inbound)*

The A2A server implements the inbound side of the Agent-to-Agent protocol (Google A2A Spec §11 — HTTP+JSON/REST binding). It exposes ph-agent-hub agents as A2A-compatible agents that external clients can discover and invoke. These endpoints are served on the A2A binding path (not under `/api/`) and are only enabled when `A2A_SERVER_ENABLED=true`.

```
GET    /.well-known/agent-card.json         # Agent discovery (AgentCard per A2A §8)
POST   /message:send                        # Execute a task (sync or async)
POST   /message:stream                      # Execute a task (SSE streaming)
GET    /tasks/{task_id}                     # Poll task status
POST   /tasks/{task_id}:cancel              # Cancel a running task
```

**Task lifecycle** (Issue #411):
- **`returnImmediately: true`** — Spawns background agent execution and returns immediately with `TASK_STATE_SUBMITTED`. The client polls `GET /tasks/{id}` until completion.
- **`taskId` in request** — Resumes a suspended task (`TASK_STATE_INPUT_REQUIRED` or `TASK_STATE_AUTH_REQUIRED`) for multi-turn conversations. The follow-up message is appended to the existing session history.
- **Input-required flow** — The agent can request additional user input by calling the built-in `ask_user(question)` tool. This stores the question in Redis under `ask_user:{task_id}`. After `agent.run()` returns, the A2A layer detects the flag and transitions the task to `TASK_STATE_INPUT_REQUIRED` with the question as `status_message`. The client can then resume the task by sending a follow-up message with the original `taskId`.
- **Cancellation** — `POST /tasks/{id}:cancel` sets Redis-backed cancellation flags, transitions the task to `TASK_STATE_CANCELED`, and the agent runner aborts.
- **Persistence** — Tasks are stored in the `a2a_tasks` database table (ORM: `A2aTask`). Tasks survive server restarts.

Task states:
```
SUBMITTED → WORKING → COMPLETED
                    → FAILED
                    → CANCELED
                    → INPUT_REQUIRED → (resume) → WORKING → COMPLETED
                    → AUTH_REQUIRED  → (resume) → WORKING → COMPLETED
```

Key files:
- `api/a2a_server.py` — All 5 endpoints + background task processor
- `api/admin.py` — A2A server CRUD endpoints (under `/admin/a2a-servers/`), circuit breaker inspection/reset, call log listing
- `services/a2a_task_service.py` — CRUD + state management for `A2aTask`
- `services/a2a_service.py` — A2A server configuration CRUD (outbound admin)
- `services/a2a_client.py` — Resilient A2A client with retry, timeout, circuit breaker
- `services/a2a_circuit_breaker.py` — Redis-backed circuit breaker
- `tools/a2a.py` — A2A tool callable builder for outbound remote calls
- `core/redis.py` — A2A cancellation flags (`set_a2a_cancel`, `check_a2a_cancel`) and ask_user helpers (`store_a2a_question`, `get_a2a_question`)
- `db/orm/a2a_servers.py` — `A2aServer` ORM model with resilience columns
- `db/orm/a2a_tasks.py` — `A2aTask` ORM model
- `db/orm/a2a_call_logs.py` — `A2aCallLog` ORM model (denormalized call history)

Admin API endpoints (see `api/admin.py`):
| Endpoint | Method | Purpose |
|---|---|---|
| `/admin/a2a-servers` | GET | List A2A servers (paginated, filterable) |
| `/admin/a2a-servers` | POST | Create A2A server |
| `/admin/a2a-servers/{id}` | GET | Get A2A server details |
| `/admin/a2a-servers/{id}` | PUT | Update A2A server |
| `/admin/a2a-servers/{id}` | DELETE | Delete A2A server (cascades to tools) |
| `/admin/a2a-servers/{id}/test` | POST | Test connection to remote agent |
| `/admin/a2a-servers/{id}/sync-tools` | POST | Sync remote agent skills as Tool records |
| `/admin/a2a-servers/{id}/circuit-breaker` | GET | Get circuit breaker state |
| `/admin/a2a-servers/{id}/circuit-breaker/reset` | POST | Manually reset circuit breaker |
| `/admin/a2a-call-logs` | GET | List A2A call logs (filterable by server/status/date) |

---

## 4. Backend Folder Structure

```
/backend
  /src
    /api
      a2a_oauth.py         — A2A OAuth2 authentication endpoints
      a2a_server.py        — A2A protocol server (Agent Card, task lifecycle)
      admin.py             — admin/manager CRUD (users, tenants, models, tools, groups,
                              templates, skills, embed configs, MCP servers, analytics, audit)
      auth.py              — login, refresh, logout, me
      background_tasks.py  — list/cancel background agent tasks
      chat.py              — sessions, messages, streaming, branches, feedback, files
      credentials.py       — OAuth credential management (Google, Microsoft, GitHub)
      demo.py              — public demo endpoint
      memory.py            — user memory CRUD
      models.py            — user-facing model listing
      notifications.py     — list/mark/delete notifications, record notified runs
      prompts.py           — user prompt CRUD
      scheduled_tasks.py   — CRUD + pause/resume for scheduled agent tasks
      skills.py            — user skill CRUD
      templates.py         — user-facing template listing
      users.py             — user management
      widget.py            — embed widget endpoints (guest sessions)
    /agents
      runner.py            — agent assembly, execution, streaming
      stabilizer.py        — DeepSeek stabilizer middleware
      deepseek_patch.py    — DeepSeek monkey-patches
      registry.py          — MAF agent/workflow scanner (scans skills/ and workflows/)
      autopilot.py         — autonomous multi-turn agent controller
      stream_bridge.py     — SSE streaming bridge between agent loop and frontend
      identity.txt         — bot identity/system prompt
      skills/              — MAF skill definitions (scanned at startup)
      workflows/           — MAF workflow definitions (scanned at startup)
    /models
      base.py              — provider client factory
      deepseek.py          — DeepSeek ChatClient adapter
      openai.py            — OpenAI ChatClient adapter
      anthropic.py         — Anthropic ChatClient adapter
      ollama.py            — Ollama ChatClient adapter
    /tools                 — 30+ MAF tool implementations
      mcp.py               — MCP tool runner (dynamically invokes MCP server tools)
      erpnext.py           — ERPNext REST API tools
      membrane.py          — Membrane tools
      browser.py           — web scraping tool
      calculator.py        — arithmetic tool
      calendar.py          — date/time calculation tool
      code_interpreter.py  — Python code execution tool
      currency_exchange.py — FX rate lookup tool
      custom_tool_executor.py  — user-defined code tool runner
      datetime.py          — current date/time tool
      document_generation.py   — document creation tool
      email.py             — email sending tool
      etf_data.py          — ETF market data tool
      fetch_url.py         — HTTP fetch tool
      file_list.py         — file listing tool
      github.py            — GitHub API tool
      image_generation.py  — AI image generation tool
      market_overview.py   — market summary tool
      memory.py            — memory management tool
      pdf_extractor.py     — PDF text extraction tool
      portfolio.py         — portfolio analysis tool
      rag_search.py        — RAG document search tool
      rss_feed.py          — RSS feed reader tool
      sec_filings.py       — SEC filing lookup tool
      slack.py             — Slack messaging tool
      sql_query.py         — SQL query execution tool
      stock_data.py        — stock price tool
      weather.py           — weather forecast tool
      web_search.py        — web search tool
      wikipedia.py         — Wikipedia lookup tool
    /storage
      s3.py              — all MinIO/boto3 interactions; single module rule
    /services
      audit_service.py       — audit log writes/queries
      autopilot_service.py   — background/autopilot task lifecycle management
      balance_service.py     — per-tenant spending limits and auto-blocking
      credential_service.py  — OAuth token management, per-user tool credentials
      embed_service.py       — embed configuration management
      embedding_service.py   — text embedding generation
      group_service.py       — model/tool group management
      license_service.py     — Ed25519 license verification, tenant gating
      mcp_service.py         — MCP server CRUD, encryption, tool sync
      memory_service.py      — pagination, cross-session retrieval
      model_service.py       — model CRUD
      notification_service.py — user notification CRUD and push
      prompt_service.py      — user prompt CRUD
      rag_service.py         — RAG ingestion, semantic search, doc management
      router_service.py      — LLM model routing and load balancing
      scheduled_task_service.py   — scheduled task CRUD and execution logic
      scheduler_executor.py  — background scheduler polling loop
      session_service.py     — session CRUD, temp→permanent conversion
      settings_service.py    — system settings management
      skill_service.py       — skill CRUD
      template_service.py    — template CRUD
      tenant_service.py      — tenant CRUD
      tool_service.py        — tool CRUD
      upload_service.py      — file upload handling
      usage_service.py       — usage analytics
      user_service.py        — user CRUD
    /db
      base.py              — SQLAlchemy declarative base and async session factory
      /orm                 — SQLAlchemy ORM model definitions
        app_settings.py
        audit_logs.py
        embed_configs.py
        file_uploads.py
        groups.py
        a2a_call_logs.py       — A2A call history
        a2a_servers.py          — A2A server config with resilience columns
        a2a_tasks.py            — A2A task persistence
        app_settings.py
        audit_logs.py
        autopilot_runs.py       — autopilot execution tracking
        balance_transactions.py — spending limit transactions
        embed_configs.py
        file_uploads.py
        groups.py
        mcp_servers.py
        memory.py
        message_embeddings.py
        messages.py
        models.py
        notifications.py        — user notification records
        prompts.py
        rag.py
        scheduled_tasks.py      — scheduled agent task definitions
        sessions.py
        skills.py
        tags.py
        templates.py
        tenants.py
        tools.py
        usage_logs.py
        user_tool_credentials.py — per-user OAuth/credential storage
        user_tool_preferences.py
        users.py
      /migrations          — Alembic migration scripts
        env.py
        versions/
    alembic.ini
    /core
      config.py
      dependencies.py    — FastAPI dependency injection helpers
      encryption.py      — Fernet encrypt/decrypt; only module that imports cryptography
      exceptions.py      — shared exception types and HTTP error handlers
      jwt.py             — JWT encode/decode; single module rule
      limiter.py         — rate-limiting helpers
      pagination.py      — paginated query helpers
      redis.py           — Redis client singleton
      security.py        — password hashing
  Dockerfile
```

---

## 5. ORM & Database Migrations

The backend uses **SQLAlchemy 2.0** as the ORM and **Alembic** for schema migrations.

### **5.1 SQLAlchemy ORM**
- All database tables are defined as SQLAlchemy model classes under `/db/orm/`
- The async session factory (`AsyncSession`) is configured in `/db/base.py` using `aiomysql` as the MariaDB driver
- Complex queries (e.g., message branching tree, session search) are written as raw SQL via `session.execute(text(...))` and called from the service layer
- JSON columns (`messages.content`, `messages.tool_calls`, `tools.config`, etc.) map to SQLAlchemy's `JSON` column type and are read/written as Python dicts

### **5.2 Alembic Migrations**
- Migration scripts live in `/db/migrations/versions/`
- Alembic tracks applied migrations in the `alembic_version` table it manages in MariaDB
- To generate a migration after changing a model: `alembic revision --autogenerate -m "description"`
- All generated migration files must be reviewed before applying — autogenerate does not detect changes inside JSON columns, custom check constraints, or complex index types
- To apply all pending migrations: `alembic upgrade head`

### **5.3 Migration on Startup**
- The backend container runs `alembic upgrade head` as part of its Docker entrypoint before starting the application server
- This ensures the schema is always up to date on every deployment without manual intervention
- The MariaDB container must be healthy before the backend starts; a health-check is used in `docker-compose.yml` for this purpose

---

## 6. DeepSeek Stabilization Layer

The backend includes a dedicated stabilization module responsible for:

- Stripping `<think>` reasoning tokens
- Repairing invalid JSON
- Validating tool calls
- Retrying failed model outputs
- Enforcing schema compliance
- Filtering hallucinated tool names
- Preventing infinite agent loops

This module is fully monkey‑patchable.

---

## 7. JWT Payload and Multi-Tenant Enforcement

Every protected request carries a JWT signed with `JWT_SECRET`. The payload contains:

```json
{
  "sub": "<user_id>",
  "tenant_id": "<tenant_id>",
  "role": "admin | manager | user",
  "exp": 1234567890,
  "iat": 1234567890
}
```

Administrator **impersonation tokens** add two claims and are always
short-lived:

```json
{
  "sub": "<target_user_id>",
  "tenant_id": "<target_tenant_id>",
  "role": "manager | user",
  "act": {"sub": "<admin_user_id>", "role": "admin"},
  "imp": true,
  "exp": 1234567890,
  "iat": 1234567890
}
```

`act` follows the RFC 8693 actor-claim convention. `get_current_user` attaches
it to the DB-loaded user as `user.impersonator` so audit writes can record both
identities; it rejects an `act` token whose target currently has the `admin`
role. The TTL is controlled by `IMPERSONATION_TOKEN_TTL_SECONDS` (default 1800)
and no refresh token is ever issued for an impersonation session — the browser
keeps the administrator's refresh cookie, so a reload restores the admin. The
frontend never calls `/auth/refresh` while impersonating; a 401 exits the
impersonation instead of silently elevating back to admin.

**Why no `permissions` field:** The three roles are rigid and fully defined — a manager always has exactly the same capabilities as every other manager. There is nothing a `permissions` array could express that `role` does not already cover. Putting a derived permissions list in the JWT would create a split-brain risk: if the token's claims diverge from DB state (e.g. a role change before token expiry), the backend could enforce stale permissions. All access decisions are derived from `role` at request time using a single authorisation dependency injected into every protected endpoint.

### Role enforcement rules

| Claim check | Enforcement point |
|---|---|
| `role == admin` | Admin-only endpoints (tenant management, system settings) |
| `role in (admin, manager)` | Admin area endpoints; manager is additionally scoped to own `tenant_id` |
| `tenant_id` matches resource | Every data query — no cross-tenant data ever returned |
| `role == user` OR any role | Chat area endpoints |

### Token lifetime and refresh

- Access token TTL: configurable via `JWT_EXPIRES_IN` (default 3600 seconds)
- Impersonation token TTL: configurable via `IMPERSONATION_TOKEN_TTL_SECONDS` (default 1800 seconds); never refreshable
- Refresh token: issued alongside the access token; stored as an `httpOnly` cookie; TTL configurable via `JWT_REFRESH_EXPIRES_IN` (default 7 days)
- The `/auth/refresh` endpoint validates the refresh token cookie and issues a new access token
- On logout, the refresh token is invalidated server-side via a Redis denylist keyed by `jti` claim
- Role changes (e.g. a manager being demoted) take effect at the next token refresh

### Implementation

JWT logic lives exclusively in `/backend/src/core/jwt.py`. No other module encodes or decodes tokens directly.

---

## 8. Encryption

Sensitive fields (`models.api_key`, MCP server env vars and headers) are encrypted at the application layer using **Fernet symmetric encryption** (AES-128-CBC + HMAC-SHA256) from the Python `cryptography` library.

### How it works
- The encryption key is loaded from the `ENCRYPTION_KEY` environment variable at startup
- All encrypt/decrypt operations go through `/backend/src/core/encryption.py` — the only file that imports `cryptography`
- Values are encrypted before being written to MariaDB and decrypted after being read
- The `models` ORM model uses a custom `EncryptedString` column type for `api_key` that transparently handles encrypt/decrypt at the ORM layer, so service code never handles raw ciphertext
- MCP server secrets (env vars and HTTP headers) are also encrypted via `mcp_service.py` using the same Fernet key

### Key generation
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```
The output is a 32-byte base64url-encoded key. Store it in `.env` as `ENCRYPTION_KEY`.

### Key rotation
If the encryption key must be rotated:
1. Generate a new key
2. Run the provided key-rotation migration utility: `python -m backend.src.core.encryption rotate --old-key OLD --new-key NEW`
3. Replace `ENCRYPTION_KEY` in `.env` and redeploy

The key and the encrypted data live on the same server — this is acceptable for a self-hosted platform where physical server access already implies full compromise. For stricter requirements, the `encryption.py` module can be replaced with a Vault or Azure Key Vault adapter without changing any other code.

---

## 9. Deployment

The backend runs as a Docker container and depends on:

- MariaDB (embedding vectors stored as JSON for RAG)
- MinIO
- Nginx reverse proxy

It is designed for both single‑server and multi‑server deployments.

---

## 9. Goals of the Backend

- Provide a stable, extensible agent runtime
- Support DeepSeek and other advanced models
- Enable multi‑tenant AI applications
- Provide clean APIs for both frontend areas
- Allow safe monkey‑patching and customization
- Maintain strict separation of concerns
- Support dual-mode session persistence (permanent via MariaDB, temporary via Redis)
- Support non-destructive message branching for edits and regeneration
- Expose message feedback for model quality analytics

---

## 10. File Uploads

PH Agent Hub uses **MinIO** as the object storage backend for all file uploads. The S3-compatible API enables future migration to AWS S3 or Cloudflare R2 with only environment variable changes.

### 10.1 Storage Architecture

- All `boto3` calls are contained in `/backend/src/storage/s3.py` — the only module that interacts with MinIO directly
- One bucket per tenant, created automatically on tenant provisioning: `phhub-tenant-{tenant_id}`
- Object key format: `uploads/{user_id}/{session_id}/{file_id}-{safe_filename}`
  The filename portion is sanitized via `_sanitize_storage_filename()` in
  `upload_service.py` — Unicode characters are normalized (NFKD → ASCII),
  path separators (`/`, `\\`) replaced, and characters unsafe for HTTP
  headers removed. The original filename is preserved in the DB for display.
- All objects are private; access is always via presigned URLs (15-minute validity)
- Migration to Azure Blob Storage would require adding an adapter to `s3.py` only

### 10.2 Data Model

**Table: `file_uploads`**

| Column | Type | Notes |
|---|---|---|
| `id` | UUID, PK | |
| `tenant_id` | UUID, FK | |
| `user_id` | UUID, FK | |
| `session_id` | UUID, FK, nullable | Null if uploaded outside a session |
| `message_id` | UUID, FK, nullable | Linked when attached to a message |
| `original_filename` | string | |
| `content_type` | string | MIME type |
| `size_bytes` | int | |
| `storage_key` | string | Full object key within the tenant bucket |
| `bucket` | string | MinIO bucket name |
| `is_temporary` | boolean | True if parent session is temporary |
| `created_at` | timestamp | |

### 10.3 API Endpoints

| Method | Endpoint | Purpose | Auth |
|---|---|---|---|
| `POST` | `/chat/session/:id/upload` | Upload a file (multipart/form-data) | JWT + session owner + temp guard (403) |
| `GET` | `/chat/session/:id/uploads` | List files for a session | JWT + session owner |
| `GET` | `/chat/session/:id/upload/:fileId/url` | Get presigned download URL | JWT + session owner + file owner (403) |
| `DELETE` | `/chat/session/:id/upload/:fileId` | Delete a file | JWT + session owner + file owner (403) |

### 10.4 Upload Flow

```
User selects file → Frontend POSTs multipart/form-data → Backend validates
(JWT, file type, file size, session ownership) → Stores object in MinIO →
Inserts file_uploads row → Returns file_id → Frontend attaches file_id(s)
to next message → Backend links message_id after message is persisted
```

### 10.5 Limits

| Setting | Default | Env var |
|---|---|---|
| Max file size | 100 MB | `UPLOAD_MAX_SIZE_BYTES` |
| Allowed MIME types | `text/plain`, `text/csv`, `text/markdown`, `application/pdf`, `application/json`, `image/png`, `image/jpeg`, `image/gif`, `image/webp`, `image/svg+xml`, `image/bmp`, `image/tiff`, `image/avif`, Office formats | `UPLOAD_ALLOWED_TYPES` |
| Max images per turn | 8 (sent to a `supports_vision` model) | `VISION_MAX_IMAGES_PER_TURN` |
| Image context turns | 1 (earlier image turns re-attached) | `VISION_REPLAY_IMAGE_TURNS` |

Image attachments are stored like any other upload and are **not** text-extracted
(`_IMAGE_MIME_TYPES`); they reach the model only when the session's model row has
`supports_vision` set (Issue #791).  `src/agents/vision.py` owns the guard, the
per-image (16 MiB) and per-request (24 MiB) byte caps, and the `Content` parts —
the image is attached to the current user message as
`{"type": "image_url", "image_url": {"url": "data:image/...;base64,..."}}`, and
images of the last `VISION_REPLAY_IMAGE_TURNS` replayed user turns are re-attached.
Autopilot and workflow runs answer `422 image_attachment_not_supported_in_mode`.

### 10.6 Authorization Model

Every file upload endpoint enforces a **two-layer authorization** model:

1. **Session-level** (`_require_session_owner` in `chat.py`): Verifies the JWT's `user_id` matches the session owner and the `tenant_id` matches the session tenant. Returns `403 Forbidden` on mismatch.
2. **File-level** (`get_upload_by_id` in `upload_service.py`): Verifies the requesting `user_id` matches `file_uploads.user_id`. Returns `403 Forbidden` on mismatch.

Additional guards:
- **Temporary session guard** (in `create_upload`): File uploads are rejected with `403 Forbidden` for sessions still in temporary (Redis-only) mode.
- **Tenant isolation**: The `list_uploads` function filters by both `user_id` and `session_id` in the SQL query; admin endpoints rely on the `require_admin` dependency for broader access.
- **All endpoints** go through JWT authentication first. Unauthenticated requests return `401 Unauthorized`.

Unauthorized access produces a controlled `403` response with a JSON body like:
```json
{"detail": "You do not own this session"}
```
or
```json
{"detail": "You do not own this file upload"}
```

This model ensures defense-in-depth: even if the session-level check were bypassed, the file-level ownership check would still reject unauthorized access.

### 10.7 Temporary Session Rules

- File uploads are **disabled** for temporary sessions (`403`)
- The frontend hides the upload button when the session is in temporary mode
- No file cleanup needed on temp session expiry — uploads were never permitted

### 10.8 File Lifecycle

| Event | Action |
|---|---|
| Session deleted (permanent) | All `file_uploads` rows deleted; objects removed from MinIO |
| User account deleted | All files owned by user deleted from MinIO and DB |
| Tenant deleted | All tenant bucket objects deleted; all rows deleted |
| Temporary session expires | No cleanup needed — uploads blocked |

### 10.9 Filename Sanitization

User-provided filenames are sanitized at two points in the upload lifecycle:

1. **S3/MinIO storage keys** (`upload_service.py:create_upload`): The `_sanitize_storage_filename()` function normalizes the filename to a safe ASCII-only form for use in object keys. This prevents path traversal (`../`), header injection characters (`"`, `;`), null bytes, and Unicode homoglyph attacks.

2. **Download `Content-Disposition` headers** (`chat.py:download_upload`): The `_encode_content_disposition_filename()` function uses **RFC 5987** encoding for filenames containing non-ASCII characters. The header emits both `filename` (ASCII fallback) and `filename*` (percent-encoded UTF-8), ensuring correct browser handling across all modern clients. The conversation export (`chat.py:export_session`) reuses the same helper, so a non-ASCII session title cannot break the response header; a title with control characters is scrubbed from the ASCII fallback.

The `original_filename` column in the database is **never modified** — it retains the user's original name for display purposes.

### 10.9 Agent Tool Integration

When a message includes attached files, the backend extracts content before the agent loop runs:
- **Text-based files** (PDF, CSV, Markdown, JSON, plain text): extracted and injected into the agent's context window
- **Images**: passed as multi-modal message content if the selected model supports vision

### 10.10 Environment Variables

```
MINIO_ENDPOINT=http://minio:9000
MINIO_ACCESS_KEY=minioadmin
MINIO_SECRET_KEY=minioadmin
MINIO_BUCKET_PREFIX=phhub-tenant
UPLOAD_MAX_SIZE_BYTES=104857600
UPLOAD_ALLOWED_TYPES=text/plain,text/csv,text/markdown,application/pdf,application/json,image/png,image/jpeg,image/gif,image/webp,image/svg+xml,image/bmp,image/tiff,image/avif,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,application/vnd.openxmlformats-officedocument.wordprocessingml.document,application/vnd.openxmlformats-officedocument.presentationml.presentation,application/msword,application/vnd.ms-excel,application/vnd.ms-powerpoint
```

---

## 11. Streaming Protocol

PH Agent Hub uses **Server-Sent Events (SSE)** over HTTP for streaming agent responses to the frontend. WebSocket is not used — chat streaming is unidirectional (server → client), and SSE works transparently through nginx without special proxy configuration.

### 11.1 Libraries

| Layer | Library | Reason |
|---|---|---|
| Backend | [`sse-starlette`](https://github.com/sysid/sse-starlette) | SSE support for FastAPI/Starlette |
| Frontend | [`@microsoft/fetch-event-source`](https://github.com/Azure/fetch-event-source) | SSE over POST requests (native `EventSource` only supports GET) |

### 11.2 Streaming Endpoints

**Authenticated users:**
```
POST /chat/session/:id/message
Content-Type: application/json
Accept: text/event-stream
Authorization: Bearer <jwt>
```

**Widget (anonymous guests):**
```
POST /widget/session/message
Content-Type: application/json
Accept: text/event-stream
Authorization: Bearer <guest_jwt>
```

**Stop generation (both modes):**
```
DELETE /chat/session/:id/stream
DELETE /widget/session/stream
```

The response is `text/event-stream`. The connection stays open until the agent finishes or the client aborts. Stop generation cancels the MAF agent run and saves the partially generated message as-is.

**Authoritative run state (Issue #604):**
```
GET  /chat/runs? sessions=<id>[:<run_id>],...   # pollable run snapshot + finishes
GET  /chat/streams                     # multiplexed run-status SSE (kept for compatibility)
GET  /chat/session/:id/stream-status   # single-session snapshot
DELETE /chat/session/:id/stream?run_id=<id>
```

A session may have at most one live run. Sends, edits, regenerations and
autopilot resumes acquire a short Redis lease (`run:{session_id}`, 20 s TTL,
heartbeat every 2 s); a second request gets `409` with
`code="session_busy"` and the active `run_id` before anything is
persisted. The heartbeat starts when the run is **admitted**, not when its
background agent task starts, so the pre-stream work (auto-routing,
attachment validation, session promotion) is covered too. If the lease key
expires while the process is still working — an event-loop stall inside a
synchronous tool call, a Redis restart — the heartbeat re-creates the
**same** run id instead of letting a second run start in the same
conversation; if another run has taken the session by then it stops and logs
a warning.

The durable `chat_runs` row is a second, independent proof of life
(`last_heartbeat_at`, refreshed every 5 s). An unfinished row is only
resolved to `lost` when the lease is gone **and** that heartbeat is older
than `RUN_LOST_GRACE_SECONDS` (30 s), and the read path re-checks after
`RUN_LOST_CONFIRM_SECONDS` so a heartbeat resuming from a stall wins the
race. `GET /chat/runs`, the session/sidebar `running` flags and
`GET /chat/session/{id}/run-state` therefore keep reporting a live run as
`running`; a lease blip can no longer surface the "The run's lease expired
before a terminal state was recorded." banner for a live agent. A crashed
host still stops looking busy within the grace window instead of the old
five-minute `stream:active:*` TTL, and graceful shutdown stops the
heartbeats before releasing local leases.

Tool handlers that call synchronous libraries (yfinance, pdfplumber,
WeasyPrint, BeautifulSoup) run those calls through `asyncio.to_thread`,
because blocking the loop also blocks the lease heartbeat and every other
request.

Session/sidebar/search responses carry `running` and `run_id`, so every
client (including after a reload or in a second tab) can render the running
indicator.

`GET /chat/runs` is the browser's status source: it returns the caller's
active runs plus a `finished` list carrying the recorded `outcome` for any
run the client named in `?sessions=` that is no longer active. The web
client polls it (3 s visible, 15 s hidden) instead of holding a second SSE
connection per tab — under HTTP/1.1 a browser allows six connections per
origin, so three streaming tabs plus their status streams exhausted the
budget and every further request queued forever (the "third session hangs,
refresh fixes it" symptom). `GET /chat/streams` remains for clients that
prefer a push feed and is replica-safe (it polls the registry, no pub/sub).

**Resumable streams.** Every SSE event the bridge emits is stamped with an
`id` of the form `<run_id>:<seq>`, where `seq` is monotonic per run. A
client reconnects with `?since_seq=<n>&since_run=<run_id>` (or the standard
`Last-Event-ID` header) and receives only the events after its cursor, so a
resume never replays tokens the page already rendered. A cursor that has
fallen out of the bounded replay buffer (1000 events) yields a
`stream_resync` event instead of a silent hole; the client then reloads the
persisted message. A slow reader whose queue overflows is flagged the same
way rather than blocking the agent. `GET /chat/session/:id/stream` is the
resume endpoint; cross-replica live reconnect remains a follow-up because
the buffer is in-process.

The browser-side counterpart is a stall watchdog: a run that is alive emits
at least a heartbeat every 15 s, so 25 s of silence aborts the connection
and the tab resumes from its cursor instead of spinning until a manual
refresh.

**Terminal frame.** Every chat, regenerate and edit run ends with exactly one
`run_terminal` frame. The web client settles the visible turn from it (the
run-state machine's `run_terminal` input) even when the socket lingers, and
reconciles from `GET /chat/session/:id/run-state` when the frame was missed;
the polled run registry remains the authority for the sidebar. Autopilot and
workflow streams do not emit `run_terminal` and keep their close-based
settling.

The terminal path is built to survive a broken DB session (Issue #634).
Everything it reports about the model and the user is captured into
plain-value snapshots before the agent runs, because a tool that swallows a
write error can leave the shared session in `PendingRollback` and expire the
ORM instances — reading `cfg.model.id` there used to raise *before*
persistence and lose a fully streamed answer. A failed turn is retried once
against a fresh session, and the outcome distinguishes the two failure modes:
`empty_output` means the model produced nothing, while `persist_failed` means
the answer was produced but could not be stored (the client keeps the
streamed text on screen and offers a retry). Tool DB access for a turn is
serialized and a failed session is rolled back mid-run, so one bad tool write
cannot poison the rest of the turn.

`persisted=true` on `run_terminal` is the only evidence that an assistant row
exists; `outcome=completed` is never emitted without it.

### 11.3 SSE Event Types

| Event | Payload | When |
|---|---|---|
| `token` | `{ delta: "token text" }` | Each streamed token from the model. `<think>` tokens are stripped before emission. |
| `tool_start` | `{ tool_call_id, tool_name, arguments }` | Agent begins executing a tool call |
| `tool_result` | `{ tool_call_id, tool_name, success, result_summary }` | Tool call completes |
| `step_complete` | `{ step_index, total_steps_so_far }` | End of each MAF agent step |
| `step_limit_reached` | `{ step_index, max_steps, budget_source, steps, tool_calls, input_tokens, output_tokens, cache_hits }` | MAF step limit reached (Issue #579); emitted with the budget counters (Issue #595) |
| `budget_warning` | `{ kind, consumed, budget, percent, steps, tool_calls, input_tokens, output_tokens, cache_hits, budget_config }` | Emitted at `ceil(budget * AGENT_BUDGET_WARN_RATIO)` of a run budget (once per dimension) |
| `budget_exceeded` | `{ kind, consumed, budget, percent, steps, tool_calls, input_tokens, output_tokens, cache_hits, budget_config }` | Emitted at 100% of a run budget; the run stops, makes one tool-less wrap-up call, and appends a deterministic budget footer |
| `message_complete` | `{ total_tokens, tokens_in, tokens_out, input_tokens, output_tokens, cache_hits, steps, tool_calls, budget_exceeded, budget, model_id }` | Agent finishes; message persisted |
| `follow_up_questions` | `{ questions: [...] }` | After `message_complete` if follow-up questions are enabled |
| `summarized` | `{ summary, summarized_message_count, tokens_saved }` | Conversation history was auto-summarized |
| `warning` | `{ code, message, tool_id?, tool_name? }` | Non-fatal setup warning; the run continues. `code="subagent_delegate_build_failed"` means an enabled subagent persona could not be turned into a `delegate_to_*` tool (Issue #635). Workflow definitions may also emit this event with only `{ message }`. |
| `error` | `{ code, message }` | Non-recoverable error; connection closes after |
| `heartbeat` | `{}` | Every 15s on idle to keep connection alive |
| `stream_resync` | `{ reason: "buffer_gap" \| "slow_consumer", from_seq, oldest_seq, last_seq, run_id }` | The client's resume cursor predates the replay buffer (or the reader fell behind). Reload the persisted message instead of trusting the partial text. |
| `run_terminal` | `{ outcome: "completed" \| "failed" \| "cancelled" \| "lost", error_code, message, message_id, persisted, tokens_in, tokens_out, cache_hit_tokens }` | Always the last event of a chat, regenerate and edit run (Issue #608). Clients settle the turn from this frame; a closing socket is not evidence of success. |

**Error codes:** `model_timeout`, `model_error`, `tool_error`, `max_steps_exceeded`, `invalid_output`, `auth_error`, `internal_error`, `empty_output` (the run produced no answer), `persist_failed` (an answer was produced but could not be saved), `not_persisted` (a `completed` outcome arrived without a stored answer), `connection_lost`, `orphaned`

### 11.4 Backend Implementation (FastAPI)

```python
from sse_starlette.sse import EventSourceResponse

async def stream_agent_response(session_id, message_id, agent_stream):
    async def event_generator():
        async for maf_event in agent_stream:
            if isinstance(maf_event, TokenEvent):
                yield {"event": "token", "data": json.dumps({...})}
            # ... other event types
        yield {"event": "message_complete", "data": json.dumps({...})}
    return EventSourceResponse(event_generator())
```

### 11.5 Frontend Implementation

```typescript
import { fetchEventSource } from '@microsoft/fetch-event-source';

await fetchEventSource(`/api/chat/session/${sessionId}/message`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${jwt}` },
  body: JSON.stringify({ content: userMessage }),
  signal: abortController.signal,
  onmessage(event) {
    const payload = JSON.parse(event.data);
    switch (event.event) {
      case 'token': appendToken(payload.delta); break;
      case 'tool_start': showToolProgress(payload); break;
      case 'tool_result': updateToolProgress(payload); break;
      case 'step_complete': updateStepCount(payload); break;
      case 'message_complete': finalizeMessage(payload); break;
      case 'error': showError(payload); break;
      case 'heartbeat': break;
    }
  },
});
```

### 11.6 Nginx Configuration

SSE requires disabling response buffering in nginx:

```nginx
location /api/ {
  proxy_pass http://backend:8000/;
  proxy_http_version 1.1;
  proxy_buffering off;
  proxy_cache off;
  proxy_read_timeout 300s;
  proxy_set_header Connection '';
  chunked_transfer_encoding on;
}
```

Without `proxy_buffering off`, nginx buffers the entire response before sending it, defeating streaming entirely.
