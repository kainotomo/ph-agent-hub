# =============================================================================
# PH Agent Hub — Settings Registry (Issue #765)
# =============================================================================
"""Single source of truth for every environment-backed setting.

Every field of :class:`src.core.config.Settings` must appear in ``SPECS``
exactly once — ``tests/test_settings_registry.py`` fails the build otherwise,
and also checks that each ``default`` here still matches the field default in
``config.py``.  That guard is what keeps this inventory from rotting: adding a
``Settings`` field without classifying it is a test failure, not a silent
undocumented knob.

Each entry carries:

``key``
    The environment variable / ``Settings`` attribute name.
``category``
    Grouping id — see ``CATEGORIES``.
``label``
    Short human name (UI field label, documentation row title).
``description``
    One or two sentences.  Used as the UI tooltip **and** as the documentation
    text, so there is exactly one string to maintain.
``type``
    ``int`` | ``float`` | ``bool`` | ``str`` | ``csv`` | ``rate_limit``.
``default``
    Value used when neither the environment nor an ``app_settings`` row
    provides one.  ``None`` for the required boot variables.
``editable``
    ``True`` when an administrator may change the value in ``/admin/settings``.
    ``False`` means environment only, and ``reason`` explains why.
``restart_required``
    The value is captured at import time (or when a background loop starts), so
    a save only takes effect after a restart.  The UI shows a badge.

Precedence (Issue #765): **an explicitly configured environment variable wins;
the database overlay only fills the gaps.**  A key present in
``settings.model_fields_set`` was supplied by the environment (or ``.env``) and
is rendered read-only in the UI with a "set by environment" tag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

#: Editable value kinds understood by the UI and the coercion helper.
TYPE_INT = "int"
TYPE_FLOAT = "float"
TYPE_BOOL = "bool"
TYPE_STR = "str"
TYPE_CSV = "csv"
TYPE_RATE_LIMIT = "rate_limit"

#: slowapi limit syntax, e.g. ``5/minute`` or ``30/hour``.
_RATE_LIMIT_RE = re.compile(r"^\s*\d+\s*/\s*(second|minute|hour|day)\s*$")


class SettingValidationError(ValueError):
    """Raised when a submitted value cannot be coerced for a registry key."""

    def __init__(self, key: str, message: str) -> None:
        self.key = key
        self.message = message
        super().__init__(f"{key}: {message}")


@dataclass(frozen=True)
class CategorySpec:
    """A group of related settings, in documentation order."""

    id: str
    title: str
    description: str
    editable: bool = True


@dataclass(frozen=True)
class SettingSpec:
    """Metadata for one environment-backed setting."""

    key: str
    category: str
    label: str
    description: str
    type: str
    default: Any = None
    minimum: float | None = None
    maximum: float | None = None
    unit: str | None = None
    editable: bool = True
    restart_required: bool = False
    sensitive: bool = False
    deprecated: bool = False
    reason: str | None = None


# ---------------------------------------------------------------------------
# Categories (order = documentation order)
# ---------------------------------------------------------------------------

CATEGORIES: tuple[CategorySpec, ...] = (
    CategorySpec(
        "agent",
        "Agent loop",
        "Step, token and timeout budgets of the agent execution loop, plus the "
        "DeepSeek stabilizer switches.",
    ),
    CategorySpec(
        "context",
        "Tool output & context budget",
        "How much tool output reaches the model context, how much is stored in "
        "the transcript, and how oversized conversations are summarized.",
    ),
    CategorySpec(
        "memory",
        "Persistent memory",
        "Prompt budgeting, retrieval and retention of the persistent user "
        "memory entries.",
    ),
    CategorySpec(
        "subagents",
        "Sub-agents",
        "Delegated sub-agent timeouts, hop depth, fan-out and tree budgets.",
    ),
    CategorySpec(
        "sessions",
        "Sessions, autopilot & background tasks",
        "Session lifetimes, autopilot limits, background-task caps and "
        "notifications.",
    ),
    CategorySpec(
        "scheduler",
        "Background loops & scheduler",
        "Cadence and retention of the in-process background sweeps and the "
        "scheduled-task poller.",
    ),
    CategorySpec(
        "rate_limits",
        "Rate limits",
        "slowapi limits applied to HTTP endpoints.  These strings are captured "
        "when the routes are registered, so a change needs a restart.",
    ),
    CategorySpec(
        "uploads",
        "File uploads",
        "Size limit and MIME allowlist enforced by the upload service.",
    ),
    CategorySpec(
        "browser",
        "Interactive browser",
        "Endpoint, session lifetime and action budget of the interactive "
        "browser worker (Issue #783).  An empty worker URL disables the "
        "interactive verbs and leaves the read-only browser tools working.",
    ),
    CategorySpec(
        "workspace",
        "Remote workspaces",
        "SSH/SFTP timeouts, file API page sizes, helper install/update "
        "lifecycle, approval TTLs and search caps.",
    ),
    CategorySpec(
        "terminal",
        "Workspace terminal",
        "PTY allocation limits, input frame limits, replay buffer and the idle "
        "reaper.",
    ),
    CategorySpec(
        "a2a",
        "A2A protocol",
        "Agent Card organization fields and the resilience defaults used when "
        "an A2A server row leaves a column empty.",
    ),
    CategorySpec(
        "secrets",
        "Secrets & credentials",
        "Boot secrets and third-party credentials.  Never stored in the "
        "database, never returned by the API.",
        editable=False,
    ),
    CategorySpec(
        "infrastructure",
        "Infrastructure & storage",
        "Database, cache, object storage and deployment URLs.  Boot "
        "prerequisites.",
        editable=False,
    ),
    CategorySpec(
        "security",
        "Security & network policy",
        "Authentication lifetimes, cookies, CORS, host-file access and "
        "licensing policy.",
        editable=False,
    ),
    CategorySpec(
        "run_registry",
        "Run registry & stream liveness",
        "Lease, heartbeat and grace windows of the authoritative session run "
        "registry.  Coupled invariants — kept in the environment on purpose.",
        editable=False,
    ),
    CategorySpec(
        "deprecated",
        "Deprecated",
        "Declared in `Settings` but no longer read by any code.",
        editable=False,
    ),
)

CATEGORY_BY_ID: dict[str, CategorySpec] = {c.id: c for c in CATEGORIES}

# ---------------------------------------------------------------------------
# Helpers used while building SPECS
# ---------------------------------------------------------------------------

_SECRET_REASON = (
    "Secret — must stay in the environment; it is never stored in the database "
    "nor returned by the settings API."
)
_BOOT_REASON = (
    "Boot prerequisite — read before the database is available, so it cannot "
    "come from the database."
)
_RUN_REGISTRY_REASON = (
    "Liveness invariant (grace > lease > heartbeat): editing it from a form is "
    "how crash detection breaks."
)
_HELPER_REASON = (
    "Hub/helper identity — the hub and the installed phub-remote must agree; a "
    "mismatch fails closed."
)


def ui(
    key: str,
    category: str,
    label: str,
    description: str,
    type: str,
    default: Any = None,
    **kw: Any,
) -> SettingSpec:
    """Build an editable (UI) setting spec."""
    return SettingSpec(
        key=key,
        category=category,
        label=label,
        description=description,
        type=type,
        default=default,
        editable=True,
        **kw,
    )


def env_only(
    key: str,
    category: str,
    label: str,
    description: str,
    type: str,
    default: Any = None,
    reason: str | None = None,
    **kw: Any,
) -> SettingSpec:
    """Build an environment-only (documented, not editable) setting spec."""
    return SettingSpec(
        key=key,
        category=category,
        label=label,
        description=description,
        type=type,
        default=default,
        editable=False,
        reason=reason,
        **kw,
    )


_DEFAULT_UPLOAD_TYPES = (
    "text/plain,text/csv,text/markdown,application/pdf,"
    "application/json,image/png,image/jpeg,image/gif,image/webp,"
    "image/svg+xml,image/bmp,image/tiff,image/avif,"
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
    "application/vnd.openxmlformats-officedocument.presentationml.presentation,"
    "application/msword,"
    "application/vnd.ms-excel,application/vnd.ms-powerpoint"
)

# ---------------------------------------------------------------------------
# SPECS
# ---------------------------------------------------------------------------

_SPECS: list[SettingSpec] = [
    # =====================================================================
    # Agent loop
    # =====================================================================
    ui(
        "AGENT_MAX_STEPS",
        "agent",
        "Max steps",
        "Maximum number of tool-call rounds before the agent loop terminates; a "
        "parallel batch counts as one round.  This is the last-resort backstop: "
        "loop detection catches repeat loops much earlier.  A per-skill or "
        "per-template max_steps overrides this value.",
        TYPE_INT,
        50,
        minimum=1,
        unit="rounds",
    ),
    ui(
        "AGENT_MAX_INPUT_TOKENS",
        "agent",
        "Max input tokens",
        "Global fallback for the per-skill/template max_input_tokens budget: "
        "the maximum cumulative input tokens reported by the provider for one "
        "agent invocation.  0 disables the token budget.",
        TYPE_INT,
        0,
        minimum=0,
        unit="tokens",
    ),
    ui(
        "AGENT_BUDGET_WARN_RATIO",
        "agent",
        "Budget warning ratio",
        "Fraction of a run budget at which the agent loop emits a "
        "budget_warning stream event (0 < ratio < 1).  0.6 = 60%.",
        TYPE_FLOAT,
        0.6,
        minimum=0.05,
        maximum=0.99,
    ),
    ui(
        "AGENT_MAX_STEPS_CEILING",
        "agent",
        "Max steps ceiling",
        "Upper bound accepted for a per-skill/template max_steps override.  The "
        "global AGENT_MAX_STEPS is not clamped by this.",
        TYPE_INT,
        500,
        minimum=1,
        unit="rounds",
    ),
    ui(
        "AGENT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST",
        "agent",
        "Max consecutive tool errors",
        "Number of consecutive tool errors before the in-flight request is "
        "aborted.",
        TYPE_INT,
        3,
        minimum=1,
    ),
    ui(
        "AGENT_LOOP_DETECTION_ENABLED",
        "agent",
        "Loop detection",
        "When on, a turn is terminated early if the agent repeats the same tool "
        "call (identical name and arguments) consecutively.  This is the "
        "primary runaway guard.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "AGENT_LOOP_REPEAT_THRESHOLD",
        "agent",
        "Loop repeat threshold",
        "Number of consecutive identical tool calls that triggers loop "
        "detection.",
        TYPE_INT,
        4,
        minimum=2,
    ),
    ui(
        "AGENT_PARALLEL_TOOLS_ENABLED",
        "agent",
        "Parallel tool calls",
        "When on, the system prompt tells the model to batch independent tool "
        "calls into a single response so they execute concurrently.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "AUTO_SELECT_TOOLS_TOP_K",
        "agent",
        "Auto-selected tools",
        "Number of tools presented to the model when automatic tool selection "
        "is active.",
        TYPE_INT,
        8,
        minimum=1,
        maximum=100,
        unit="tools",
    ),
    ui(
        "AGENT_MAX_TURN_SECONDS",
        "agent",
        "Max turn duration",
        "Absolute wall-clock cap for one agent turn, independent of the step "
        "and token budgets.  0 disables the cap.",
        TYPE_INT,
        1800,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "AGENT_STREAM_IDLE_TIMEOUT_SECONDS",
        "agent",
        "Stream idle timeout",
        "How long the loop waits for the next event while the model is "
        "generating (no tool call in flight) before ending the turn with "
        "stream_end=idle_timeout.",
        TYPE_FLOAT,
        120.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "AGENT_TOOL_PHASE_TIMEOUT_SECONDS",
        "agent",
        "Tool phase timeout",
        "How long the loop waits for the next event while tool calls are "
        "executing.  Raised automatically above the configured per-tool "
        "timeouts and SUBAGENT_TIMEOUT.",
        TYPE_FLOAT,
        360.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "AGENT_WRAPUP_TIMEOUT_SECONDS",
        "agent",
        "Wrap-up timeout",
        "Timeout for the tool-less wrap-up model call that concludes a turn "
        "stopped early (budget, loop, interrupted stream, deadline).",
        TYPE_FLOAT,
        60.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "MCP_TOOL_TIMEOUT_SECONDS",
        "agent",
        "MCP tool timeout",
        "Per-request timeout passed to MCP tools.  When it expires the model "
        "receives a normal tool result and continues the turn.  0 leaves MCP "
        "requests unbounded (not recommended).",
        TYPE_INT,
        180,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "AGENT_CONTEXT_PRESSURE_MULTIPLIER",
        "agent",
        "Context pressure multiplier",
        "Multiple of the model context window at which one turn's cumulative "
        "input tokens emit a context_pressure event and warning.  Telemetry "
        "only, not enforcement.  0 disables it.",
        TYPE_FLOAT,
        20.0,
        minimum=0.0,
    ),
    ui(
        "DEEPSEEK_MAX_RETRIES",
        "agent",
        "DeepSeek retries",
        "Number of retries the DeepSeek stabilizer performs on a transient "
        "provider failure.",
        TYPE_INT,
        3,
        minimum=0,
        maximum=10,
    ),
    ui(
        "DEEPSEEK_STRIP_REASONING",
        "agent",
        "Strip DeepSeek reasoning",
        "Remove reasoning content echoed back by DeepSeek before the next "
        "request is assembled.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "DEEPSEEK_VALIDATE_TOOL_CALLS",
        "agent",
        "Validate DeepSeek tool calls",
        "Validate tool-call JSON produced by DeepSeek and drop malformed "
        "entries instead of failing the turn.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "DEEPSEEK_JSON_REPAIR",
        "agent",
        "Repair DeepSeek JSON",
        "Attempt to repair truncated or malformed JSON arguments from DeepSeek "
        "instead of discarding the tool call.",
        TYPE_BOOL,
        True,
    ),
    # =====================================================================
    # Tool output & context budget
    # =====================================================================
    ui(
        "TOOL_OUTPUT_CAP_MAX_CHARS",
        "context",
        "Tool output cap ceiling",
        "Absolute ceiling in characters for one tool result entering the model "
        "context, independent of the model's declared window.  0 disables the "
        "ceiling.",
        TYPE_INT,
        40000,
        minimum=0,
        unit="characters",
        restart_required=True,
    ),
    ui(
        "COMPACTION_TOKEN_CEILING",
        "context",
        "Compaction token ceiling",
        "Absolute ceiling for the mid-run compaction token budget, so a "
        "1M-token model does not get a budget that never fires.  0 restores the "
        "purely window-scaled behaviour.",
        TYPE_INT,
        150000,
        minimum=0,
        unit="tokens",
        restart_required=True,
    ),
    ui(
        "HISTORY_TOOL_RESULT_MAX_CHARS",
        "context",
        "History tool result budget",
        "Character budget for a tool result replayed into the prompt as "
        "conversation history on a later turn; head and tail are kept and the "
        "middle is replaced with a marker.  0 replays the whole stored result.",
        TYPE_INT,
        16000,
        minimum=0,
        unit="characters",
        restart_required=True,
    ),
    ui(
        "STORAGE_TOOL_OUTPUT_MAX_CHARS",
        "context",
        "Stored tool output cap",
        "Character budget for the tool-result text stored inside a persisted "
        "assistant message.  0 stores the output in full (the live "
        "model-context cap still applies).",
        TYPE_INT,
        64000,
        minimum=0,
        unit="characters",
        restart_required=True,
    ),
    ui(
        "CONTEXT_SUMMARY_INPUT_RATIO",
        "context",
        "Summary input ratio",
        "Fraction of the usable input window one summarization request may "
        "consume.  The conversation is split into as many batches as needed so "
        "no summary request can exceed the window.",
        TYPE_FLOAT,
        0.4,
        minimum=0.1,
        maximum=0.9,
    ),
    ui(
        "CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN",
        "context",
        "Max summary batches per turn",
        "Maximum summarization model calls made before a single turn starts; "
        "the rest are processed on later turns.  0 removes the cap.",
        TYPE_INT,
        4,
        minimum=0,
    ),
    ui(
        "CONTEXT_SUMMARY_TIMEOUT_SECONDS",
        "context",
        "Summary timeout",
        "Wall-clock budget for all summarization calls of one turn.  On expiry "
        "nothing is marked summarized and the turn continues with a bounded "
        "history.",
        TYPE_INT,
        180,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "CONTEXT_SUMMARY_SKIP_TTL_SECONDS",
        "context",
        "Summary failure memo TTL",
        "How long a context-length summarization failure is remembered for a "
        "given input, so the identical input is not retried from a new turn "
        "until the memo expires.",
        TYPE_INT,
        3600,
        minimum=0,
        unit="seconds",
    ),
    # =====================================================================
    # Persistent memory
    # =====================================================================
    ui(
        "MEMORY_PROMPT_MAX_ENTRIES",
        "memory",
        "Max memory entries in prompt",
        "Cap on memory entries fetched for the prompt block.",
        TYPE_INT,
        50,
        minimum=0,
        maximum=1000,
        unit="entries",
    ),
    ui(
        "MEMORY_PROMPT_MAX_CHARS",
        "memory",
        "Memory prompt budget",
        "Maximum characters the injected persistent-memory block may use.",
        TYPE_INT,
        8000,
        minimum=0,
        unit="characters",
    ),
    ui(
        "MEMORY_PROMPT_VALUE_TRUNCATE_CHARS",
        "memory",
        "Per-entry truncation",
        "Per-entry cap inside the prompt block (a context-tax control; the full "
        "value stays available to the model through list_memory).",
        TYPE_INT,
        1000,
        minimum=0,
        unit="characters",
    ),
    ui(
        "MEMORY_MAX_ENTRIES_PER_USER",
        "memory",
        "Max entries per user",
        "Global cap on memory entries a single user may accumulate.  0 "
        "disables the cap.",
        TYPE_INT,
        500,
        minimum=0,
        unit="entries",
    ),
    ui(
        "MEMORY_RETENTION_DAYS",
        "memory",
        "Memory retention",
        "Age-based retention for memory entries.  0 disables retention.",
        TYPE_INT,
        0,
        minimum=0,
        unit="days",
    ),
    ui(
        "MEMORY_TOOL_MAX_ENTRIES",
        "memory",
        "list_memory max entries",
        "Maximum entries the list_memory tool returns.",
        TYPE_INT,
        100,
        minimum=1,
        maximum=1000,
        unit="entries",
    ),
    ui(
        "MEMORY_TOOL_MAX_CHARS",
        "memory",
        "list_memory output budget",
        "Hard character budget for list_memory output so the response cannot "
        "be clipped by the runner tool-output cap.",
        TYPE_INT,
        20000,
        minimum=1000,
        unit="characters",
    ),
    ui(
        "MEMORY_PROMPT_SEMANTIC_RANKING",
        "memory",
        "Semantic ranking",
        "Rank memory entries by semantic relevance to the user message instead "
        "of newest-first.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "MEMORY_PROMPT_CANDIDATE_ENTRIES",
        "memory",
        "Ranking candidates",
        "Maximum entries fetched as ranking candidates before the best ones are "
        "selected for the prompt.",
        TYPE_INT,
        100,
        minimum=1,
        maximum=1000,
        unit="entries",
    ),
    env_only(
        "CROSS_SESSION_EMBEDDING_MODEL",
        "memory",
        "Embedding model (environment only)",
        "Embedding model used for RAG and cross-session memory vectors.",
        TYPE_STR,
        "text-embedding-3-small",
        "Changing the embedding model invalidates every stored vector, so it is "
        "a migration decision rather than a runtime knob.",
    ),
    # =====================================================================
    # Sub-agents
    # =====================================================================
    ui(
        "SUBAGENT_TIMEOUT",
        "subagents",
        "Sub-agent timeout",
        "Maximum wall-clock seconds a single delegated sub-agent run may take "
        "before it is aborted.",
        TYPE_INT,
        300,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "SUBAGENT_MAX_STEPS",
        "subagents",
        "Sub-agent max steps",
        "Maximum tool-call rounds a delegated sub-agent may perform, "
        "independent of AGENT_MAX_STEPS which governs the parent loop.",
        TYPE_INT,
        12,
        minimum=1,
        unit="rounds",
    ),
    ui(
        "SUBAGENT_MAX_DEPTH",
        "subagents",
        "Max delegation depth",
        "Maximum delegation hops from the root turn.  1 means a delegated child "
        "cannot delegate further; 0 disables delegation entirely.  A persona's "
        "max_depth can only tighten this ceiling.",
        TYPE_INT,
        1,
        minimum=0,
        maximum=5,
        unit="hops",
    ),
    ui(
        "SUBAGENT_MAX_CHILD_RUNS",
        "subagents",
        "Max child runs per tree",
        "Maximum delegated child runs one delegation tree (one root turn) may "
        "start, counted across every depth.  0 removes the cap.",
        TYPE_INT,
        8,
        minimum=0,
        unit="runs",
    ),
    ui(
        "SUBAGENT_TREE_MAX_INPUT_TOKENS",
        "subagents",
        "Tree input-token budget",
        "Tree-wide input-token budget; once the tree has spent it the next "
        "delegation is refused with tree_budget.  0 leaves it unlimited.",
        TYPE_INT,
        0,
        minimum=0,
        unit="tokens",
    ),
    ui(
        "SUBAGENT_MAX_CONCURRENT",
        "subagents",
        "Max concurrent children",
        "Maximum delegated children of one tree running at the same time; a "
        "larger fan-out queues instead of being refused.  0 leaves it "
        "unlimited.",
        TYPE_INT,
        3,
        minimum=0,
        maximum=100,
    ),
    # =====================================================================
    # Sessions, autopilot & background tasks
    # =====================================================================
    ui(
        "TEMPORARY_SESSION_TTL_SECONDS",
        "sessions",
        "Temporary session TTL",
        "How long an ephemeral (temporary) chat session is kept in the cache "
        "before it expires.",
        TYPE_INT,
        86400,
        minimum=60,
        unit="seconds",
    ),
    ui(
        "DEMO_SESSION_TTL_SECONDS",
        "sessions",
        "Demo session TTL",
        "How long an anonymous demo session is kept before it expires.",
        TYPE_INT,
        3600,
        minimum=60,
        unit="seconds",
    ),
    ui(
        "AUTOPILOT_MAX_TURNS",
        "sessions",
        "Autopilot max turns",
        "Maximum agent-invocation turns before the autopilot controller forces "
        "a summary; protects against runaway autonomous sessions that never "
        "call task_complete.",
        TYPE_INT,
        20,
        minimum=1,
        unit="turns",
    ),
    ui(
        "AUTOPILOT_MAX_TOKENS",
        "sessions",
        "Autopilot token budget",
        "Maximum cumulative tokens (input + output) before the autopilot stops. "
        "0 means no limit.",
        TYPE_INT,
        0,
        minimum=0,
        unit="tokens",
    ),
    ui(
        "MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER",
        "sessions",
        "Background tasks per user",
        "Maximum concurrent background tasks a single user may run.  0 means "
        "unlimited.",
        TYPE_INT,
        3,
        minimum=0,
    ),
    ui(
        "BACKGROUND_TASK_TIMEOUT_SECONDS",
        "sessions",
        "Background task timeout",
        "Maximum wall-clock time for a single background task before it is "
        "auto-cancelled.  0 disables the timeout.",
        TYPE_INT,
        3600,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "WORKFLOW_MAX_STEPS",
        "sessions",
        "Workflow max steps",
        "Maximum number of steps before a workflow terminates.",
        TYPE_INT,
        25,
        minimum=1,
        unit="steps",
    ),
    ui(
        "NOTIFY_MIN_COMPLETED_SECONDS",
        "sessions",
        "Notification threshold",
        "A run that completed with no subscribed browser becomes a server-side "
        "notification only when it lasted at least this many seconds.  Failures "
        "are always recorded.",
        TYPE_INT,
        60,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "IMPERSONATION_TOKEN_TTL_SECONDS",
        "sessions",
        "Impersonation token TTL",
        "Lifetime of an administrator impersonation token; these tokens are "
        "never refreshable.",
        TYPE_INT,
        1800,
        minimum=60,
        unit="seconds",
    ),
    # =====================================================================
    # Background loops & scheduler
    # =====================================================================
    ui(
        "WORKFLOW_CHECKPOINT_TTL_SECONDS",
        "scheduler",
        "Checkpoint retention",
        "How long workflow checkpoints are kept before the retention sweep "
        "removes them.  0 disables checkpoint expiry.",
        TYPE_INT,
        604800,
        minimum=0,
        unit="seconds",
        restart_required=True,
    ),
    ui(
        "WORKFLOW_CHECKPOINT_CLEANUP_INTERVAL_SECONDS",
        "scheduler",
        "Checkpoint cleanup interval",
        "Cadence of the background sweep that enforces checkpoint retention.",
        TYPE_INT,
        3600,
        minimum=60,
        unit="seconds",
    ),
    ui(
        "SCHEDULER_POLL_INTERVAL_SECONDS",
        "scheduler",
        "Scheduler poll interval",
        "How often the scheduler loop looks for due scheduled tasks.",
        TYPE_INT,
        30,
        minimum=5,
        unit="seconds",
        restart_required=True,
    ),
    ui(
        "SCHEDULER_CLAIM_TTL_SECONDS",
        "scheduler",
        "Scheduler claim TTL",
        "How far an atomic claim pushes next_run_at forward while a task "
        "executes; a crashed executor leaves the task due again after this "
        "window.",
        TYPE_INT,
        900,
        minimum=60,
        unit="seconds",
        restart_required=True,
    ),
    # =====================================================================
    # Rate limits (captured at import by slowapi decorators)
    # =====================================================================
    ui(
        "LOGIN_RATE_LIMIT",
        "rate_limits",
        "Login rate limit",
        "Per-IP limit for the login endpoint, e.g. 5/minute.",
        TYPE_RATE_LIMIT,
        "5/minute",
        restart_required=True,
    ),
    ui(
        "WIDGET_CONFIG_LIMIT",
        "rate_limits",
        "Widget config limit",
        "Per-IP limit for the widget bootstrap endpoint GET "
        "/widget/config/{token}.",
        TYPE_RATE_LIMIT,
        "30/hour",
        restart_required=True,
    ),
    ui(
        "WIDGET_MESSAGE_LIMIT",
        "rate_limits",
        "Widget message limit",
        "Per-guest short-window limit for POST /widget/session/message.",
        TYPE_RATE_LIMIT,
        "20/minute",
        restart_required=True,
    ),
    ui(
        "WIDGET_TOTAL_MESSAGE_LIMIT",
        "rate_limits",
        "Widget total message limit",
        "Per-guest long-window limit for POST /widget/session/message.",
        TYPE_RATE_LIMIT,
        "100/hour",
        restart_required=True,
    ),
    ui(
        "WIDGET_SESSION_READ_LIMIT",
        "rate_limits",
        "Widget session read limit",
        "Per-guest limit for reading the widget session, its messages and the "
        "stream endpoint.",
        TYPE_RATE_LIMIT,
        "60/minute",
        restart_required=True,
    ),
    ui(
        "WORKSPACE_TEST_RATE_LIMIT",
        "rate_limits",
        "Workspace test limit",
        "Limit for testing a workspace connection.",
        TYPE_RATE_LIMIT,
        "10/minute",
        restart_required=True,
    ),
    ui(
        "WORKSPACE_FOLDER_LIST_RATE_LIMIT",
        "rate_limits",
        "Folder browse limit",
        "Limit for listing folders on a workspace connection.",
        TYPE_RATE_LIMIT,
        "60/minute",
        restart_required=True,
    ),
    ui(
        "WORKSPACE_FILES_RATE_LIMIT",
        "rate_limits",
        "Session file API limit",
        "Limit for the session file API (list / stat / read / bytes).",
        TYPE_RATE_LIMIT,
        "240/minute",
        restart_required=True,
    ),
    # =====================================================================
    # File uploads
    # =====================================================================
    ui(
        "UPLOAD_MAX_SIZE_BYTES",
        "uploads",
        "Max upload size",
        "Largest file size accepted by the upload service.",
        TYPE_INT,
        104857600,
        minimum=1024,
        unit="bytes",
    ),
    ui(
        "UPLOAD_ALLOWED_TYPES",
        "uploads",
        "Allowed MIME types",
        "Comma-separated allowlist of MIME types accepted on upload.",
        TYPE_CSV,
        _DEFAULT_UPLOAD_TYPES,
    ),
    ui(
        "VISION_MAX_IMAGES_PER_TURN",
        "uploads",
        "Max images per turn",
        "How many image attachments one turn may send to a vision-capable "
        "model.  Attaching more is refused before the model is called.",
        TYPE_INT,
        8,
        minimum=1,
        maximum=100,
        unit="images",
    ),
    ui(
        "VISION_REPLAY_IMAGE_TURNS",
        "uploads",
        "Image context turns",
        "How many earlier image-bearing turns are re-attached with their "
        "images so a follow-up question can still refer to them.  0 re-attaches "
        "nothing and sends only the current turn's images.  Each re-attached "
        "image costs at most 1024 input tokens.",
        TYPE_INT,
        1,
        minimum=0,
        maximum=5,
        unit="turns",
    ),
    # =====================================================================
    # Interactive browser (Issue #783)
    # =====================================================================
    ui(
        "BROWSER_WORKER_URL",
        "browser",
        "Browser worker URL",
        "Base URL of the browser worker service (for example "
        "http://browser-worker:8100).  Empty disables the interactive browser "
        "verbs; the read-only browser tools keep working.",
        TYPE_STR,
        "",
    ),
    env_only(
        "BROWSER_WORKER_TOKEN",
        "browser",
        "Browser worker token",
        "Shared bearer token the hub presents to the browser worker.  Must "
        "match the worker's own BROWSER_WORKER_TOKEN.",
        TYPE_STR,
        "",
        reason=_SECRET_REASON,
        sensitive=True,
    ),
    ui(
        "BROWSER_SESSION_TTL_SECONDS",
        "browser",
        "Browser session TTL",
        "How long a browser session survives without an action before the "
        "worker closes its Chromium context.",
        TYPE_INT,
        300,
        minimum=30,
        unit="seconds",
    ),
    ui(
        "BROWSER_MAX_SESSIONS_PER_TENANT",
        "browser",
        "Max browser sessions per tenant",
        "Maximum live interactive browser sessions one tenant may hold at "
        "once.",
        TYPE_INT,
        3,
        minimum=1,
        maximum=100,
        unit="sessions",
    ),
    ui(
        "BROWSER_MAX_ACTIONS_PER_RUN",
        "browser",
        "Max browser actions per run",
        "Maximum interactive browser actions one agent run may perform before "
        "further actions are refused.",
        TYPE_INT,
        30,
        minimum=1,
        maximum=500,
        unit="actions",
    ),
    ui(
        "BROWSER_SNAPSHOT_MAX_CHARS",
        "browser",
        "Snapshot character cap",
        "Character cap on a returned DOM snapshot.  Snapshots are the biggest "
        "token sink of a browser loop, so keep it small.",
        TYPE_INT,
        8000,
        minimum=500,
        maximum=100000,
        unit="characters",
    ),
    # =====================================================================
    # Remote workspaces
    # =====================================================================
    ui(
        "WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS",
        "workspace",
        "SSH connect timeout",
        "Maximum wall-clock seconds for the SSH connection to a remote "
        "workspace.",
        TYPE_INT,
        10,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS",
        "workspace",
        "SSH probe timeout",
        "Maximum wall-clock seconds for the SSH probe used by connection tests.",
        TYPE_INT,
        20,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_FOLDER_CACHE_SECONDS",
        "workspace",
        "Folder listing cache",
        "How long a successful folder listing is cached in-process; an edit of "
        "the connection invalidates it immediately.  0 disables the cache.",
        TYPE_INT,
        60,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_FOLDER_LIST_MAX_ENTRIES",
        "workspace",
        "Folder listing page size",
        "Maximum number of sub-folders returned for one listing level.",
        TYPE_INT,
        500,
        minimum=1,
        unit="entries",
    ),
    ui(
        "WORKSPACE_FILES_LIST_MAX_ENTRIES",
        "workspace",
        "Directory listing page size",
        "Maximum entries returned for one directory listing level; a longer "
        "directory is cut and the response carries truncated: true.",
        TYPE_INT,
        2000,
        minimum=1,
        unit="entries",
    ),
    ui(
        "WORKSPACE_FILES_READ_MAX_BYTES",
        "workspace",
        "Text preview size limit",
        "Largest file the paged text preview loads in full; above it the "
        "endpoint answers too_large instead of a partial page.",
        TYPE_INT,
        2097152,
        minimum=1024,
        unit="bytes",
    ),
    ui(
        "WORKSPACE_FILES_READ_DEFAULT_LINES",
        "workspace",
        "Default page lines",
        "Lines returned by a text page when the caller does not pass limit.",
        TYPE_INT,
        500,
        minimum=1,
        unit="lines",
    ),
    ui(
        "WORKSPACE_FILES_READ_MAX_LINES",
        "workspace",
        "Max page lines",
        "Server page size: a larger limit is clamped, never refused.",
        TYPE_INT,
        2000,
        minimum=1,
        unit="lines",
    ),
    ui(
        "WORKSPACE_FILES_BYTES_MAX_BYTES",
        "workspace",
        "Raw download size limit",
        "Largest file the raw-bytes endpoint returns; above it the response is "
        "too_large.",
        TYPE_INT,
        8388608,
        minimum=1024,
        unit="bytes",
    ),
    ui(
        "WORKSPACE_FILES_CALL_TIMEOUT_SECONDS",
        "workspace",
        "File API call timeout",
        "Wall-clock deadline for one file API call (connect + SFTP work).",
        TYPE_INT,
        30,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_FILES_SEARCH_MAX_RESULTS",
        "workspace",
        "Search result cap",
        "Maximum matches returned by one workspace search; more matches set "
        "truncated: true.",
        TYPE_INT,
        500,
        minimum=1,
        unit="matches",
    ),
    ui(
        "WORKSPACE_FILES_SEARCH_MAX_ENTRIES",
        "workspace",
        "Search walk cap",
        "Maximum directory entries examined by one workspace search; hitting it "
        "sets incomplete: true.",
        TYPE_INT,
        20000,
        minimum=1,
        unit="entries",
    ),
    ui(
        "WORKSPACE_FILES_SEARCH_TIMEOUT_SECONDS",
        "workspace",
        "Search timeout",
        "Wall-clock budget for the directory walk of one workspace search; "
        "exhausting it returns the matches found so far.",
        TYPE_INT,
        20,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_FILES_SEARCH_IGNORE_MAX_BYTES",
        "workspace",
        "Ignore-file read cap",
        "Largest ignore file (.gitignore / .ignore / global git exclude) read "
        "during a search.",
        TYPE_INT,
        262144,
        minimum=0,
        unit="bytes",
    ),
    ui(
        "WORKSPACE_REMOTE_EXECUTION_ENABLED",
        "workspace",
        "Remote execution",
        "When on, a session bound to a workspace connection builds the remote "
        "phub-remote MCP tool over SSH stdio.  Off disables the execution plane "
        "without a code change.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "WORKSPACE_HELPER_AUTO_INSTALL",
        "workspace",
        "Automatic helper install",
        "When on, a session that uses a workspace connection installs or "
        "updates the remote phub-remote from the hub's pinned artifact before "
        "the first tool call.  Off restores manual installation.",
        TYPE_BOOL,
        True,
    ),
    ui(
        "WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS",
        "workspace",
        "Helper re-check interval",
        "How long a successful helper verification is trusted before the hub "
        "re-checks the remote version; a change of the hub's own artifact "
        "bypasses the interval.",
        TYPE_INT,
        3600,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_HELPER_RETRY_SECONDS",
        "workspace",
        "Helper retry interval",
        "How long a failed install is remembered before it is retried, so a "
        "broken remote does not cost an SSH round-trip on every turn.",
        TYPE_INT,
        300,
        minimum=0,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS",
        "workspace",
        "Helper install timeout",
        "Maximum wall-clock seconds for the push + install + verify sequence.",
        TYPE_INT,
        120,
        minimum=10,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_APPROVAL_TTL_SECONDS",
        "workspace",
        "Approval request TTL",
        "How long a paused chat run waits for an approval decision before the "
        "request expires (and is audited as approval_expired).",
        TYPE_INT,
        900,
        minimum=30,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_APPROVAL_TOKEN_TTL_SECONDS",
        "workspace",
        "Approval token TTL",
        "Lifetime of the short-lived Ed25519 approval token minted when a user "
        "approves a command.  The helper also enforces expiry and single use.",
        TYPE_INT,
        300,
        minimum=10,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_APPROVAL_SWEEP_SECONDS",
        "workspace",
        "Approval sweep interval",
        "Cadence of the background sweep that expires stale approval requests "
        "and audits them.",
        TYPE_INT,
        60,
        minimum=5,
        unit="seconds",
        restart_required=True,
    ),
    ui(
        "WORKSPACE_AUDIT_COMMAND_MAX_CHARS",
        "workspace",
        "Audited command length cap",
        "Maximum command length stored in the audit payload and shown in the "
        "approval UI.  A longer destructive command is refused because the user "
        "cannot review it.",
        TYPE_INT,
        4096,
        minimum=256,
        unit="characters",
    ),
    # =====================================================================
    # Workspace terminal
    # =====================================================================
    ui(
        "WORKSPACE_TERMINAL_MAX_PER_SESSION",
        "terminal",
        "Terminals per session",
        "Maximum live terminal sessions for one chat session; reattaching to an "
        "already live terminal does not consume another slot.",
        TYPE_INT,
        8,
        minimum=1,
    ),
    ui(
        "WORKSPACE_TERMINAL_MAX_PER_USER",
        "terminal",
        "Terminals per user",
        "Maximum live terminal sessions across all chat sessions for one user.",
        TYPE_INT,
        32,
        minimum=1,
    ),
    ui(
        "WORKSPACE_TERMINAL_MAX_COLS",
        "terminal",
        "Max terminal columns",
        "Largest PTY width a client may request; larger values are clamped.",
        TYPE_INT,
        500,
        minimum=20,
    ),
    ui(
        "WORKSPACE_TERMINAL_MAX_ROWS",
        "terminal",
        "Max terminal rows",
        "Largest PTY height a client may request; larger values are clamped.",
        TYPE_INT,
        200,
        minimum=5,
    ),
    ui(
        "WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES",
        "terminal",
        "Max input frame",
        "Maximum decoded bytes in one input control frame; a larger frame is "
        "answered with input_limit and the socket is closed.",
        TYPE_INT,
        65536,
        minimum=1024,
        unit="bytes",
    ),
    ui(
        "WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND",
        "terminal",
        "Input rate limit",
        "Maximum decoded input bytes accepted from one attachment per second; "
        "exceeding it closes the socket with input_limit.",
        TYPE_INT,
        1048576,
        minimum=1024,
        unit="bytes/second",
    ),
    ui(
        "WORKSPACE_TERMINAL_REPLAY_BUFFER_MAX_BYTES",
        "terminal",
        "Replay buffer size",
        "Size of the per-terminal output replay buffer kept so a reattaching "
        "client can restore its screen; oldest bytes are dropped past the cap.",
        TYPE_INT,
        1048576,
        minimum=0,
        unit="bytes",
    ),
    ui(
        "WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS",
        "terminal",
        "Attachment queue bound",
        "Per-attachment outbound queue bound in frames; a slow consumer is told "
        "slow_consumer and disconnected explicitly.",
        TYPE_INT,
        64,
        minimum=1,
        unit="frames",
    ),
    ui(
        "WORKSPACE_TERMINAL_IDLE_SECONDS",
        "terminal",
        "Terminal idle timeout",
        "How long a terminal with no attached client and no activity is kept "
        "before the idle reaper closes it.  An attached terminal is never "
        "reaped.",
        TYPE_INT,
        7200,
        minimum=60,
        unit="seconds",
    ),
    ui(
        "WORKSPACE_TERMINAL_REAP_INTERVAL_SECONDS",
        "terminal",
        "Idle reaper interval",
        "Cadence of the background sweep that closes idle detached terminals.",
        TYPE_INT,
        60,
        minimum=0.05,
        unit="seconds",
    ),
    # =====================================================================
    # A2A protocol
    # =====================================================================
    ui(
        "A2A_ORGANIZATION_NAME",
        "a2a",
        "Organization name",
        "Organization name shown in the Agent Card provider field.",
        TYPE_STR,
        "PH Agent Hub",
    ),
    ui(
        "A2A_ORGANIZATION_URL",
        "a2a",
        "Organization URL",
        "Organization URL shown in the Agent Card provider field.",
        TYPE_STR,
        "",
    ),
    ui(
        "A2A_DOCS_URL",
        "a2a",
        "Documentation URL",
        "Documentation URL shown in the Agent Card.",
        TYPE_STR,
        "",
    ),
    ui(
        "A2A_TASK_CANCEL_TTL_SECONDS",
        "a2a",
        "Cancel flag TTL",
        "TTL of the Redis cancellation flag an A2A task sets so the agent "
        "notices quickly.",
        TYPE_INT,
        120,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_RETRY_MAX_ATTEMPTS",
        "a2a",
        "Retry attempts",
        "Default maximum retry attempts for A2A transient errors, used when an "
        "A2A server row leaves the column empty.",
        TYPE_INT,
        3,
        minimum=0,
    ),
    ui(
        "A2A_DEFAULT_RETRY_BACKOFF_BASE_SECONDS",
        "a2a",
        "Retry backoff base",
        "Default exponential backoff base in seconds.",
        TYPE_FLOAT,
        1.0,
        minimum=0.0,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_RETRY_BACKOFF_MAX_SECONDS",
        "a2a",
        "Retry backoff cap",
        "Default exponential backoff cap in seconds.",
        TYPE_FLOAT,
        60.0,
        minimum=0.0,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_TIMEOUT_CONNECT_SECONDS",
        "a2a",
        "Connect timeout",
        "Default HTTP connect timeout in seconds.",
        TYPE_FLOAT,
        30.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_TIMEOUT_READ_SECONDS",
        "a2a",
        "Read timeout",
        "Default HTTP read timeout for non-streaming A2A calls.",
        TYPE_FLOAT,
        300.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_TIMEOUT_STREAM_SECONDS",
        "a2a",
        "Stream timeout",
        "Default HTTP read timeout for streaming A2A calls.",
        TYPE_FLOAT,
        600.0,
        minimum=1.0,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_CIRCUIT_BREAKER_THRESHOLD",
        "a2a",
        "Circuit breaker threshold",
        "Consecutive failures that trip the A2A circuit breaker.",
        TYPE_INT,
        5,
        minimum=1,
    ),
    ui(
        "A2A_DEFAULT_CIRCUIT_BREAKER_WINDOW_SECONDS",
        "a2a",
        "Circuit breaker window",
        "Window in seconds over which the failure count is accumulated.",
        TYPE_INT,
        60,
        minimum=1,
        unit="seconds",
    ),
    ui(
        "A2A_DEFAULT_CIRCUIT_BREAKER_COOLDOWN_SECONDS",
        "a2a",
        "Circuit breaker cooldown",
        "Cooldown in seconds before the circuit breaker allows a probe attempt.",
        TYPE_INT,
        300,
        minimum=1,
        unit="seconds",
    ),
    # =====================================================================
    # Secrets & credentials (env only)
    # =====================================================================
    env_only(
        "DATABASE_URL",
        "secrets",
        "Database URL",
        "SQLAlchemy connection URL of the MariaDB/MySQL database.",
        TYPE_STR,
        None,
        _BOOT_REASON,
        sensitive=True,
    ),
    env_only(
        "REDIS_URL",
        "secrets",
        "Redis URL",
        "Connection URL of the Redis instance used for cache, leases and "
        "cancellation flags.",
        TYPE_STR,
        None,
        _BOOT_REASON,
        sensitive=True,
    ),
    env_only(
        "MINIO_ENDPOINT",
        "secrets",
        "MinIO endpoint",
        "S3-compatible endpoint of the object store that keeps uploaded files.",
        TYPE_STR,
        None,
        _BOOT_REASON,
    ),
    env_only(
        "MINIO_ACCESS_KEY",
        "secrets",
        "MinIO access key",
        "Access key for the object store.",
        TYPE_STR,
        None,
        _BOOT_REASON,
        sensitive=True,
    ),
    env_only(
        "MINIO_SECRET_KEY",
        "secrets",
        "MinIO secret key",
        "Secret key for the object store.",
        TYPE_STR,
        None,
        _BOOT_REASON,
        sensitive=True,
    ),
    env_only(
        "MINIO_BUCKET_PREFIX",
        "secrets",
        "MinIO bucket prefix",
        "Prefix of the per-tenant bucket names.",
        TYPE_STR,
        None,
        _BOOT_REASON,
    ),
    env_only(
        "MINIO_PUBLIC_ENDPOINT",
        "secrets",
        "MinIO public endpoint",
        "Public base URL used when building download links; empty falls back to "
        "the internal endpoint.",
        TYPE_STR,
        "",
        _BOOT_REASON,
    ),
    env_only(
        "JWT_SECRET",
        "secrets",
        "JWT secret",
        "Signing secret for access and refresh tokens.",
        TYPE_STR,
        None,
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "ENCRYPTION_KEY",
        "secrets",
        "Encryption key",
        "Fernet key protecting stored credentials; the application refuses to "
        "start when it is empty.",
        TYPE_STR,
        None,
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "EMBED_GUEST_TOKEN_SECRET",
        "secrets",
        "Widget guest token secret",
        "Separate JWT secret for embeddable-widget guest tokens; empty disables "
        "the widget.",
        TYPE_STR,
        "",
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "OPENAI_API_KEY",
        "secrets",
        "Embedding API key",
        "API key for the OpenAI-compatible embedding endpoint used by RAG and "
        "cross-session memory.  Leave empty to fall back to TF-IDF embeddings.",
        TYPE_STR,
        "",
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "EMBEDDING_API_URL",
        "secrets",
        "Embedding API URL",
        "Override of the embedding endpoint URL (default: "
        "https://api.openai.com/v1/embeddings).",
        TYPE_STR,
        "",
        _SECRET_REASON,
    ),
    env_only(
        "GOOGLE_CLIENT_ID",
        "secrets",
        "Google OAuth client ID",
        "OAuth client ID for Gmail, Google Calendar and Google Tasks access.",
        TYPE_STR,
        "",
        _SECRET_REASON,
    ),
    env_only(
        "GOOGLE_CLIENT_SECRET",
        "secrets",
        "Google OAuth client secret",
        "OAuth client secret for Gmail, Google Calendar and Google Tasks "
        "access.",
        TYPE_STR,
        "",
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "MS_CLIENT_ID",
        "secrets",
        "Microsoft OAuth client ID",
        "OAuth client ID for Outlook, Outlook Calendar and Microsoft To Do "
        "access.",
        TYPE_STR,
        "",
        _SECRET_REASON,
    ),
    env_only(
        "MS_CLIENT_SECRET",
        "secrets",
        "Microsoft OAuth client secret",
        "OAuth client secret for Outlook, Outlook Calendar and Microsoft To Do "
        "access.",
        TYPE_STR,
        "",
        _SECRET_REASON,
        sensitive=True,
    ),
    env_only(
        "LICENSE_PUBLIC_KEY",
        "secrets",
        "License public key",
        "Base64-encoded Ed25519 public key used to verify Pro license keys; "
        "empty disables license verification.",
        TYPE_STR,
        "",
        _SECRET_REASON,
    ),
    # =====================================================================
    # Infrastructure & storage (env only)
    # =====================================================================
    env_only(
        "API_BASE_URL",
        "infrastructure",
        "API base URL",
        "Public-facing base URL of the API, used to build OAuth redirect URIs.",
        TYPE_STR,
        "http://localhost:8000",
        "Deployment topology — the redirect URIs registered at the OAuth "
        "provider must match it, and it is baked into generated links.",
    ),
    env_only(
        "FRONTEND_URL",
        "infrastructure",
        "Frontend URL",
        "Public-facing base URL of the frontend, used for OAuth redirect "
        "destinations.",
        TYPE_STR,
        "http://localhost:3000",
        "Deployment topology — the OAuth redirect destinations must match the "
        "browser origin.",
    ),
    # =====================================================================
    # Security & network policy (env only)
    # =====================================================================
    env_only(
        "JWT_EXPIRES_IN",
        "security",
        "Access token lifetime",
        "Lifetime in seconds of an access token.",
        TYPE_INT,
        3600,
        "Authentication policy — changing it from a web form would let a stolen "
        "session outlive the operator's intent, and it is not read per request "
        "consistently.",
        unit="seconds",
    ),
    env_only(
        "JWT_REFRESH_EXPIRES_IN",
        "security",
        "Refresh token lifetime",
        "Lifetime in seconds of a refresh token (also used as the cookie "
        "max_age).",
        TYPE_INT,
        2592000,
        "Authentication policy — see JWT_EXPIRES_IN.",
        unit="seconds",
    ),
    env_only(
        "COOKIE_SECURE",
        "security",
        "Secure cookies",
        "When on, the refresh cookie is marked Secure.  Must match the "
        "deployment scheme (HTTPS).",
        TYPE_BOOL,
        False,
        "Network policy — a wrong value either leaks the refresh cookie over "
        "HTTP or breaks login completely.",
    ),
    env_only(
        "CORS_ALLOWED_ORIGINS",
        "security",
        "CORS allowed origins",
        "Comma-separated list of origins allowed to call the API from a "
        "browser.",
        TYPE_STR,
        "http://localhost:3000",
        "Security boundary — read once when the CORS middleware is built.",
    ),
    env_only(
        "WORKSPACE_ROOTS",
        "security",
        "Host file reader roots",
        "Comma-separated allowlist of host directories the built-in read_file "
        "tool may read; empty disables host-file access.",
        TYPE_STR,
        "",
        "Host filesystem allowlist — a web form for it would turn an admin "
        "login into a local file read.",
    ),
    env_only(
        "MAX_FREE_TENANTS",
        "security",
        "Free tier tenant limit",
        "Maximum tenants allowed without a valid license.",
        TYPE_INT,
        3,
        "Licensing enforcement — editable from the UI it would let anyone lift "
        "the free-tier limit.",
    ),
    env_only(
        "SEED_ALLOW_WEAK_PASSWORD",
        "security",
        "Allow weak seed password",
        "When on, scripts/seed.py accepts the default 'admin' password.",
        TYPE_BOOL,
        False,
        "First-run switch read only by scripts/seed.py; not read by the "
        "application at all.",
    ),
    env_only(
        "TESTING",
        "security",
        "Testing mode",
        "When on, background scheduler loops and other lifespan tasks are "
        "skipped.",
        TYPE_BOOL,
        False,
        "Test-runner switch; must never be flippable by a running instance.",
    ),
    env_only(
        "LOG_LEVEL",
        "security",
        "Log level",
        "Root log level (DEBUG, INFO, WARNING, ...).",
        TYPE_STR,
        "INFO",
        "Read directly from os.environ at startup, before logging is "
        "configured.",
    ),
    # =====================================================================
    # Run registry & stream liveness (env only)
    # =====================================================================
    env_only(
        "RUN_LEASE_TTL_SECONDS",
        "run_registry",
        "Run lease TTL",
        "TTL of a per-session run lease; must stay comfortably larger than the "
        "heartbeat interval.",
        TYPE_INT,
        20,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_HEARTBEAT_INTERVAL_SECONDS",
        "run_registry",
        "Lease heartbeat interval",
        "How often a running agent task refreshes its run lease.",
        TYPE_FLOAT,
        2.0,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_DB_HEARTBEAT_INTERVAL_SECONDS",
        "run_registry",
        "Durable heartbeat interval",
        "How often the durable run row's last_heartbeat_at is refreshed; must "
        "be smaller than the grace window.",
        TYPE_FLOAT,
        5.0,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_LOST_GRACE_SECONDS",
        "run_registry",
        "Lost-run grace window",
        "How long an unfinished run row stays running without a lease before it "
        "is resolved to lost.",
        TYPE_INT,
        30,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_LOST_CONFIRM_SECONDS",
        "run_registry",
        "Lost-run confirm delay",
        "Short re-read delay before a run is resolved to lost on read.",
        TYPE_FLOAT,
        1.0,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_USER_INDEX_TTL_SECONDS",
        "run_registry",
        "User index TTL",
        "TTL of the per-user running-session index.",
        TYPE_INT,
        86400,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_LAST_MARKER_TTL_SECONDS",
        "run_registry",
        "Outcome marker TTL",
        "How long a completed run's outcome marker is kept so the status stream "
        "can distinguish a graceful finish from an expired lease.",
        TYPE_INT,
        90,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "RUN_STATUS_POLL_INTERVAL_SECONDS",
        "run_registry",
        "Status stream poll interval",
        "How often the multiplexed status SSE stream re-reads the registry.",
        TYPE_FLOAT,
        1.0,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    env_only(
        "STREAM_CANCEL_TTL_SECONDS",
        "run_registry",
        "Cancel flag TTL",
        "TTL of a stream cancellation flag, so a stale cancel can never outlive "
        "the run it was meant for.",
        TYPE_INT,
        60,
        _RUN_REGISTRY_REASON,
        unit="seconds",
    ),
    # =====================================================================
    # Helper/protocol identity + A2A server binding (env only)
    # =====================================================================
    env_only(
        "WORKSPACE_HELPER_BINARY",
        "workspace",
        "Helper binary name",
        "Name of the remote helper binary installed on workspace hosts.",
        TYPE_STR,
        "phub-remote",
        _HELPER_REASON,
    ),
    env_only(
        "WORKSPACE_HELPER_ARTIFACT_DIR",
        "workspace",
        "Helper artifact directory",
        "Directory holding the hub-pinned helper artifacts and VERSION file; "
        "empty or missing disables automatic install.",
        TYPE_STR,
        "/opt/phub-remote",
        _HELPER_REASON,
    ),
    env_only(
        "WORKSPACE_HELPER_PROTOCOL",
        "workspace",
        "Helper protocol",
        "Hub/helper protocol capability passed to phub-remote mcp; a helper "
        "that does not support it is refused and replaced.",
        TYPE_STR,
        "phub-remote/3",
        _HELPER_REASON,
    ),
    env_only(
        "A2A_SERVER_ENABLED",
        "a2a",
        "A2A server enabled",
        "When on, the A2A server routes and the agent-card endpoint are "
        "registered.",
        TYPE_BOOL,
        False,
        "Routes are registered at import time, so this is a deployment decision "
        "that also needs a restart.",
    ),
    env_only(
        "A2A_PUBLIC_URL",
        "a2a",
        "A2A public URL",
        "Public-facing base URL published in the Agent Card.",
        TYPE_STR,
        "",
        "Deployment topology — baked into the published Agent Card.",
    ),
    # =====================================================================
    # Deprecated / unused
    # =====================================================================
    env_only(
        "A2A_TASK_TTL_SECONDS",
        "deprecated",
        "A2A task TTL (unused)",
        "Declared in Settings but no code reads it; retained so existing "
        "deployment files keep parsing.",
        TYPE_INT,
        86400,
        "Deprecated — no code reads this value.",
        deprecated=True,
        unit="seconds",
    ),
]

# ---------------------------------------------------------------------------
# Indexes
# ---------------------------------------------------------------------------

SPECS: dict[str, SettingSpec] = {s.key: s for s in _SPECS}

SPECS_BY_CATEGORY: dict[str, tuple[SettingSpec, ...]] = {
    c.id: tuple(s for s in _SPECS if s.category == c.id) for c in CATEGORIES
}

EDITABLE_SPECS: tuple[SettingSpec, ...] = tuple(s for s in _SPECS if s.editable)


def get_spec(key: str) -> SettingSpec | None:
    """Return the spec for *key*, or ``None`` when it is not registered."""
    return SPECS.get(key)


def editable_keys() -> tuple[str, ...]:
    """Keys an administrator may change through the settings API."""
    return tuple(s.key for s in EDITABLE_SPECS)


# ---------------------------------------------------------------------------
# Coercion / validation
# ---------------------------------------------------------------------------

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def coerce_value(spec: SettingSpec, raw: Any) -> Any:
    """Coerce *raw* (a string from app_settings or the API) to the spec type.

    Raises :class:`SettingValidationError` with a human-readable message when
    the value is not acceptable.  The message is safe to show in the UI.
    """
    key = spec.key
    if spec.type == TYPE_BOOL:
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise SettingValidationError(key, "must be true or false")

    if spec.type in (TYPE_INT, TYPE_FLOAT):
        caster = int if spec.type == TYPE_INT else float
        if isinstance(raw, bool):
            raise SettingValidationError(key, f"must be a {spec.type}")
        try:
            value = caster(raw) if not isinstance(raw, float) else caster(raw)
        except (TypeError, ValueError):
            raise SettingValidationError(
                key, f"must be a {spec.type} (got {raw!r})"
            ) from None
        if spec.type == TYPE_INT and isinstance(raw, float) and raw != int(raw):
            raise SettingValidationError(key, "must be a whole number")
        if spec.minimum is not None and value < spec.minimum:
            raise SettingValidationError(
                key, f"must be at least {spec.minimum:g}"
            )
        if spec.maximum is not None and value > spec.maximum:
            raise SettingValidationError(
                key, f"must be at most {spec.maximum:g}"
            )
        return value

    if spec.type == TYPE_RATE_LIMIT:
        text = str(raw).strip()
        if not _RATE_LIMIT_RE.match(text):
            raise SettingValidationError(
                key, "must look like 5/minute, 30/hour or 100/day"
            )
        return text

    if spec.type == TYPE_CSV:
        text = str(raw).strip()
        items = [p.strip() for p in text.split(",") if p.strip()]
        if not items:
            raise SettingValidationError(key, "must contain at least one value")
        return ",".join(items)

    return str(raw)


def schema_entry(spec: SettingSpec) -> dict[str, Any]:
    """Serialisable metadata for one spec (no current value)."""
    return {
        "key": spec.key,
        "label": spec.label,
        "description": spec.description,
        "type": spec.type,
        "default": spec.default,
        "min": spec.minimum,
        "max": spec.maximum,
        "unit": spec.unit,
        "restart_required": spec.restart_required,
        "deprecated": spec.deprecated,
    }


def validate_updates(updates: dict[str, Any]) -> dict[str, Any]:
    """Validate a batch of ``{key: raw_value}`` for editable keys.

    Unknown keys are returned untouched (they are stored as-is, as before this
    registry existed) — only registered keys are type-checked.  Returns the
    coerced values; raises :class:`SettingValidationError` on the first
    invalid entry.
    """
    coerced: dict[str, Any] = {}
    for key, raw in updates.items():
        spec = SPECS.get(key)
        if spec is None or not spec.editable:
            coerced[key] = raw
            continue
        coerced[key] = coerce_value(spec, raw)
    return coerced
