# =============================================================================
# PH Agent Hub — Configuration (Single Source of Truth)
# =============================================================================
# Loads all environment variables once at startup via Pydantic BaseSettings.
# Every other module imports `settings` from here.
# =============================================================================

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # --- Database ---
    DATABASE_URL: str

    # --- Cache ---
    REDIS_URL: str

    # --- Object Storage (MinIO) ---
    MINIO_ENDPOINT: str
    MINIO_ACCESS_KEY: str
    MINIO_SECRET_KEY: str
    MINIO_BUCKET_PREFIX: str
    MINIO_PUBLIC_ENDPOINT: str = ""

    # --- File Upload Limits ---
    UPLOAD_MAX_SIZE_BYTES: int = 104_857_600  # 100 MiB
    UPLOAD_ALLOWED_TYPES: str = (
        "text/plain,text/csv,text/markdown,application/pdf,"
        "application/json,image/png,image/jpeg,image/gif,image/webp,"
        "image/svg+xml,image/bmp,image/tiff,image/avif,"
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
        "application/vnd.openxmlformats-officedocument.presentationml.presentation,"
        "application/msword,"
        "application/vnd.ms-excel,"
        "application/vnd.ms-powerpoint"
    )

    # --- Vision: image attachments sent to the model (Issue #791) ---
    #: Most images one turn may send to a vision-capable model.
    VISION_MAX_IMAGES_PER_TURN: int = 8
    #: How many earlier image-bearing turns are re-attached as context.  0
    #: disables replay; the current turn's own images are always sent.
    VISION_REPLAY_IMAGE_TURNS: int = 1

    # --- Authentication (JWT) ---
    JWT_SECRET: str
    JWT_EXPIRES_IN: int = 3600
    JWT_REFRESH_EXPIRES_IN: int = 2_592_000
    IMPERSONATION_TOKEN_TTL_SECONDS: int = 1800

    # --- Encryption ---
    ENCRYPTION_KEY: str

    # --- DeepSeek Stabilizer ---
    DEEPSEEK_MAX_RETRIES: int = 3
    DEEPSEEK_STRIP_REASONING: bool = True
    DEEPSEEK_VALIDATE_TOOL_CALLS: bool = True
    DEEPSEEK_JSON_REPAIR: bool = True

    # --- Session ---
    TEMPORARY_SESSION_TTL_SECONDS: int = 86400  # 24 hours
    DEMO_SESSION_TTL_SECONDS: int = 3600  # 1 hour

    # Workflow checkpoint retention.  Checkpoints must not accumulate
    # unbounded in the database.  0 disables checkpoint expiry.
    WORKFLOW_CHECKPOINT_TTL_SECONDS: int = 604800  # 7 days
    WORKFLOW_CHECKPOINT_CLEANUP_INTERVAL_SECONDS: int = 3600  # hourly

    # --- Cross-session memory (Issue #229) ---
    CROSS_SESSION_EMBEDDING_MODEL: str = "text-embedding-3-small"

    # --- Persistent memory prompt budgeting ---
    MEMORY_PROMPT_MAX_ENTRIES: int = 50  # cap on fetched memory entries
    MEMORY_PROMPT_MAX_CHARS: int = 8000  # max chars for the memory block
    MEMORY_PROMPT_VALUE_TRUNCATE_CHARS: int = 1000  # per-entry cap inside the prompt block (a context-tax control; the full value stays available to the model through list_memory)
    MEMORY_MAX_ENTRIES_PER_USER: int = 500  # 0 disables the global-entry cap
    MEMORY_RETENTION_DAYS: int = 0  # 0 disables age-based retention
    MEMORY_TOOL_MAX_ENTRIES: int = 100  # max entries the list_memory tool returns
    MEMORY_TOOL_MAX_CHARS: int = 20000  # hard character budget for list_memory output
    MEMORY_PROMPT_SEMANTIC_RANKING: bool = True  # rank memory entries by relevance to the user message
    MEMORY_PROMPT_CANDIDATE_ENTRIES: int = 100  # max entries fetched as ranking candidates

    # --- Embedding API (RAG + cross-session memory) ---
    OPENAI_API_KEY: str = ""
    """API key for the embedding endpoint (OpenAI-compatible)."""
    EMBEDDING_API_URL: str = ""
    """Override embedding endpoint URL (default: https://api.openai.com/v1/embeddings)."""

    # --- Security ---
    COOKIE_SECURE: bool = False
    CORS_ALLOWED_ORIGINS: str = "http://localhost:3000"
    LOGIN_RATE_LIMIT: str = "5/minute"
    SEED_ALLOW_WEAK_PASSWORD: bool = False

    # --- Embeddable Widget ---
    EMBED_GUEST_TOKEN_SECRET: str = ""

    # --- Widget Rate Limiting (Issue #349) ---
    WIDGET_CONFIG_LIMIT: str = "30/hour"
    """Per-IP rate limit for GET /widget/config/{token} (bootstrap)."""
    WIDGET_MESSAGE_LIMIT: str = "20/minute"
    """Per-guest message rate limit for POST /widget/session/message (short window)."""
    WIDGET_TOTAL_MESSAGE_LIMIT: str = "100/hour"
    """Per-guest total message rate limit for POST /widget/session/message (long window)."""
    WIDGET_SESSION_READ_LIMIT: str = "60/minute"
    """Per-guest read rate limit for GET /widget/session, /widget/session/messages,
    and DELETE /widget/session/stream."""

    # --- Logging ---
    LOG_LEVEL: str = "INFO"

    # --- Auto tool selection (Issue #287, #439) ---
    AUTO_SELECT_TOOLS_TOP_K: int = 8

    # --- Agent execution (Issue #317) ---
    AGENT_MAX_STEPS: int = 50
    """Maximum number of tool-call rounds before the agent loop terminates.
    A parallel batch of tool calls counts as ONE round.  Prevents runaway
    agents that loop indefinitely on tool results.  MAF's own
    ``function_invocation_configuration['max_iterations']`` is aligned to this
    value (+1 for the final wrap-up call) in ``get_chat_client`` so the app cap
    is authoritative (Issue #579).  This is the *last-resort* backstop:
    ``AGENT_LOOP_DETECTION_ENABLED`` catches genuine repeat loops much earlier,
    and on early stop the agent is asked for a short tool-less wrap-up so the
    turn still finishes cleanly.  Per-skill/template ``max_steps`` in
    ``agent_config`` overrides this value (Issue #595)."""

    AGENT_MAX_INPUT_TOKENS: int = 0
    """Global fallback for the per-skill/template ``max_input_tokens`` budget:
    the maximum cumulative input tokens (as reported by the provider) for one
    agent invocation.  ``0`` disables the token budget.  Per-skill/template
    configuration overrides this (Issue #595)."""

    AGENT_BUDGET_WARN_RATIO: float = 0.6
    """Fraction of a run budget at which the agent loop emits a
    ``budget_warning`` stream event (0 < ratio < 1).  Default 0.6 = 60%
    (Issue #595)."""

    AGENT_MAX_STEPS_CEILING: int = 500
    """Upper bound accepted for a per-skill/template ``max_steps`` override.
    The global ``AGENT_MAX_STEPS`` is not clamped by this; it only bounds
    admin-supplied per-skill/template values (Issue #595)."""

    AGENT_MAX_CONSECUTIVE_ERRORS_PER_REQUEST: int = 3
    """MAF function-invocation: consecutive tool errors before the request is
    aborted.  Set explicitly (MAF's default is also 3) so it is a first-class
    knob rather than an implicit library default (Issue #579)."""

    AGENT_LOOP_DETECTION_ENABLED: bool = True
    """When True, terminate a turn early if the agent repeats the *same* tool
    call (identical name and arguments) ``AGENT_LOOP_REPEAT_THRESHOLD`` times
    consecutively.  This is the primary runaway guard; AGENT_MAX_STEPS is the
    hard backstop (Issue #579)."""

    AGENT_LOOP_REPEAT_THRESHOLD: int = 4
    """Number of consecutive identical tool calls that triggers loop detection."""

    # --- Stream liveness and turn-duration guards (Issue #645) ---
    AGENT_STREAM_IDLE_TIMEOUT_SECONDS: float = 120.0
    """How long the agent loop waits for the next event while the model itself
    is generating (no tool call is in flight).  A provider that stays silent
    past this point ends the turn with ``stream_end="idle_timeout"`` and the
    tool-less wrap-up, instead of hanging the stream.  Model-phase only: tool
    execution is covered by ``AGENT_TOOL_PHASE_TIMEOUT_SECONDS``."""

    AGENT_TOOL_PHASE_TIMEOUT_SECONDS: float = 360.0
    """How long the agent loop waits for the next event **while tool calls are
    executing**.  MAF runs a parallel batch through one ``asyncio.gather`` and
    emits the results only when the whole batch finishes, so a healthy but
    slow tool legitimately holds the stream silent for a long time.  This
    phase-specific budget keeps the model-phase watchdog from killing the
    turn mid-tool (Issue #645).  It is automatically raised above the
    configured per-tool timeouts and ``SUBAGENT_TIMEOUT``."""

    MCP_TOOL_TIMEOUT_SECONDS: int = 180
    """Per-request timeout passed to MAF's MCP tools (``request_timeout``).
    MCP tools do not get the 90s ``FunctionTool`` execution timeout — their
    output-cap wrapper deliberately adds no second, shorter wait (Issue #651)
    — so without this a hung MCP server keeps the stream silent until the
    tool-phase watchdog fires.  When the MCP request times out, MAF turns the
    exception into a normal function result and the model continues the turn.
    ``0`` leaves MCP requests unbounded (not recommended)."""

    AGENT_MAX_TURN_SECONDS: int = 1800
    """Absolute wall-clock cap for one agent turn, independent of the step and
    token budgets.  Prevents a turn that keeps producing events (slow tools,
    long tool chain) from running indefinitely.  On expiry the turn stops with
    ``stop_reason="turn_deadline"`` and the usual tool-less wrap-up.  ``0``
    disables the cap."""

    AGENT_WRAPUP_TIMEOUT_SECONDS: float = 60.0
    """Timeout for the tool-less wrap-up model call that concludes a turn
    stopped early (budget, loop, interrupted stream, deadline).  On timeout
    the canned termination message is used instead, so a dead provider can
    never extend the turn a second time."""

    # --- Tool output caps (Issue #584) ---
    STORAGE_TOOL_OUTPUT_MAX_CHARS: int = 64_000
    """Character budget for the tool-result text *stored* inside a persisted
    assistant message.  This is a storage/transcript budget, not the
    model-context cap (that one is ``_compute_tool_output_cap``).  Outputs over
    the budget are clipped with a marker that states what was dropped and how
    to fetch the rest.  ``0`` stores the output in full: the live
    model-context cap (``TOOL_OUTPUT_CAP_MAX_CHARS``) still applies, but the
    unbounded result would land in the message row, the Redis cache for
    temporary sessions, exports and the chat API."""

    HISTORY_TOOL_RESULT_MAX_CHARS: int = 16_000
    """Character budget for a tool result replayed into the prompt as
    conversation history on a later turn.  The head and tail are kept and the
    middle is replaced with a marker.  ``0`` replays the whole stored result,
    bounded only by the 60%-of-context history budget in
    ``_build_history_string``."""

    # --- Absolute context ceilings (Issue #652) ---
    TOOL_OUTPUT_CAP_MAX_CHARS: int = 40_000
    """Absolute ceiling (characters) for one tool result entering the model
    context.  The model-aware cap is 5 % of the window, which is meaningless
    on a 1M-token model; this ceiling keeps it bounded regardless of the
    declared window.  ``0`` disables the absolute ceiling (not recommended:
    the cap then scales only with ``context_length``).  The unknown-window
    fallback (``TOOL_OUTPUT_CAP_FALLBACK``) is intentionally unaffected, so
    models without a declared ``context_length`` keep the existing 100,000
    character budget."""

    COMPACTION_TOKEN_CEILING: int = 150_000
    """Absolute ceiling for the mid-run compaction token budget.  The budget
    is normally 70 % of the model window, so a 1M-token model would otherwise
    get a 700 000-token budget that never fires.  ``0`` disables the
    ceiling and restores the purely window-scaled behaviour."""

    # --- Context budget and summarization (Issue #681) ---
    CONTEXT_SUMMARY_INPUT_RATIO: float = 0.40
    """Fraction of the usable input window one summarization request may
    consume.  The summary prompt is bounded by this ratio and the conversation
    is split into as many batches as needed, so a summary request can never be
    the oversized request that deadlocked Issue #681.  Lower it for providers
    with a lower real limit than the declared ``context_length``."""

    CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN: int = 4
    """Maximum summarization model calls made before a single turn starts.
    When more batches are needed, the oldest ones are summarized and committed
    now and the rest are processed on later turns; the turn itself always
    continues with a bounded history.  ``0`` removes the cap."""

    CONTEXT_SUMMARY_TIMEOUT_SECONDS: int = 180
    """Wall-clock budget for all summarization calls of one turn.  On expiry
    the partial work is discarded, nothing is marked summarized, and the turn
    continues with a bounded history."""

    CONTEXT_SUMMARY_SKIP_TTL_SECONDS: int = 3600
    """How long a context-length summarization failure is remembered for a
    given input.  The identical input is not retried from a new turn until the
    memo expires or the messages change, so a provider limit lower than the
    declared window cannot be paid for repeatedly."""

    # --- Host file reader (Issue #658) ---
    WORKSPACE_ROOTS: str = ""
    """Comma-separated allowlist of host directories the built-in ``read_file``
    tool may read.  The tool is only registered when at least one existing
    directory is configured; an empty value (the default) leaves the hub
    without host-file access.  Paths outside these roots, ``..`` traversal,
    symlinks and non-regular files are refused with a named error.  Read the
    file through the tool instead of a shell/MCP call: it decodes explicitly
    (UTF-8 by default), pages by line with an exact ``continue_at`` and keeps
    every call under the model-context tool-output cap."""

    # --- Remote Workspaces (Issue #692) ---
    WORKSPACE_SSH_CONNECT_TIMEOUT_SECONDS: int = 10
    """Maximum wall-clock seconds for SSH connection to a remote workspace."""
    WORKSPACE_SSH_PROBE_TIMEOUT_SECONDS: int = 20
    """Maximum wall-clock seconds for SSH probe during workspace connection tests."""
    WORKSPACE_HELPER_BINARY: str = "phub-remote"
    """Helper binary name for remote workspace operations."""
    WORKSPACE_TEST_RATE_LIMIT: str = "10/minute"
    """Rate limit for workspace connection tests."""

    # --- Remote Workspaces — folder browsing (Issue #720) ---
    WORKSPACE_FOLDER_LIST_RATE_LIMIT: str = "60/minute"
    """Rate limit for listing folders on a workspace connection."""
    WORKSPACE_FOLDER_CACHE_SECONDS: int = 60
    """How long a successful folder listing is cached in-process.  The cache
    key includes the connection's and the credential's ``updated_at``, so an
    edit invalidates it immediately.  ``0`` disables the cache."""
    WORKSPACE_FOLDER_LIST_MAX_ENTRIES: int = 500
    """Maximum number of sub-folders returned for one listing level."""

    # --- Remote Workspaces — session file API (Issue #733) ---
    WORKSPACE_FILES_RATE_LIMIT: str = "240/minute"
    """Rate limit for the session file API (list / stat / read / bytes)."""
    WORKSPACE_FILES_LIST_MAX_ENTRIES: int = 2000
    """Maximum entries returned for one directory listing level.  A longer
    directory is cut and the response carries ``truncated: true``."""
    WORKSPACE_FILES_READ_MAX_BYTES: int = 2 * 1024 * 1024
    """Largest file the paged text preview loads in full; above it the
    endpoint answers ``too_large`` instead of a partial page."""
    WORKSPACE_FILES_READ_DEFAULT_LINES: int = 500
    """Lines returned by a text page when the caller does not pass ``limit``."""
    WORKSPACE_FILES_READ_MAX_LINES: int = 2000
    """Server page size: a ``limit`` above it is clamped, never refused."""
    WORKSPACE_FILES_BYTES_MAX_BYTES: int = 8 * 1024 * 1024
    """Largest file the raw-bytes endpoint returns; above it ``too_large``."""
    WORKSPACE_FILES_CALL_TIMEOUT_SECONDS: int = 30
    """Wall-clock deadline for one file API call (connect + SFTP work)."""

    # --- Remote Workspaces — workspace search (Issue #735) ---
    WORKSPACE_FILES_SEARCH_MAX_RESULTS: int = 500
    """Result cap for one workspace search.  The response carries this as
    ``limit``; more matches than this set ``truncated: true`` and the extra
    matches are not returned."""
    WORKSPACE_FILES_SEARCH_MAX_ENTRIES: int = 20000
    """Walk cap: maximum directory entries (files and directories, hidden or
    visible) examined by one workspace search.  Hitting it stops the walk and
    sets ``incomplete: true``; matches found so far are still returned."""
    WORKSPACE_FILES_SEARCH_TIMEOUT_SECONDS: int = 20
    """Wall-clock time budget for the directory walk of one workspace search.
    Exhausting it stops the walk and sets ``incomplete: true`` (the response is
    still 200 with the matches found so far), never a 500."""
    WORKSPACE_FILES_SEARCH_IGNORE_MAX_BYTES: int = 256 * 1024
    """Largest ignore file (``.gitignore`` / ``.ignore`` / global git exclude)
    read during a search.  Bytes past the cap are ignored; an unreadable or
    missing ignore file is skipped without failing the search."""

    # --- Remote Workspaces — terminal transport (Issue #737) ---
    WORKSPACE_TERMINAL_MAX_PER_SESSION: int = 8
    """Maximum live terminal sessions for one chat session.  A further
    allocation (or a reattach-only request without ``create=true``) is refused
    with the named ``terminal_limit`` error; reattaching to an already live
    terminal does not consume another slot."""
    WORKSPACE_TERMINAL_MAX_PER_USER: int = 32
    """Maximum live terminal sessions across all chat sessions for one user.
    Exceeding it is refused with the same ``terminal_limit`` error."""
    WORKSPACE_TERMINAL_MAX_COLS: int = 500
    """Largest PTY width (columns) a client may request.  Resize/allocate
    dimensions are clamped, never refused."""
    WORKSPACE_TERMINAL_MAX_ROWS: int = 200
    """Largest PTY height (rows) a client may request.  Clamped like columns."""
    WORKSPACE_TERMINAL_INPUT_MAX_FRAME_BYTES: int = 64 * 1024
    """Maximum decoded bytes in one ``input`` control frame.  A larger frame
    is answered with the named ``input_limit`` error and the socket is closed;
    nothing is forwarded to the PTY."""
    WORKSPACE_TERMINAL_INPUT_MAX_BYTES_PER_SECOND: int = 1024 * 1024
    """Maximum decoded input bytes accepted from one attachment in a
    one-second window.  Exceeding it closes the socket with ``input_limit``
    instead of buffering without bound."""
    WORKSPACE_TERMINAL_REPLAY_BUFFER_MAX_BYTES: int = 1024 * 1024
    """Size of the per-terminal output replay buffer kept so a reattaching
    client can restore its screen.  Oldest bytes are dropped past the cap."""
    WORKSPACE_TERMINAL_ATTACHMENT_QUEUE_MAX_CHUNKS: int = 64
    """Per-attachment outbound queue bound (frames).  A slow consumer whose
    queue overflows is told ``slow_consumer`` and disconnected explicitly; the
    server never buffers output for it without bound."""
    WORKSPACE_TERMINAL_IDLE_SECONDS: int = 7200
    """How long a terminal with no attached client and no activity is kept
    before the idle reaper closes it.  A terminal with an attached client is
    never reaped, however quiet it is."""
    WORKSPACE_TERMINAL_REAP_INTERVAL_SECONDS: int = 60
    """Cadence of the background sweep that closes idle detached terminals."""

    # --- Remote Workspaces — execution plane (Issue #693) ---
    WORKSPACE_REMOTE_EXECUTION_ENABLED: bool = True
    """When True, a session bound to a workspace connection builds the
    ``phub-remote`` MCP tool over SSH stdio.  Enabled by default; set it to
    ``false`` to disable the execution plane without a code change.  A missing
    helper, key, pin or hub ``openssh-client`` only leaves that session without
    workspace tools (the connection test reports ``helper_missing``); it never
    breaks the chat turn."""

    WORKSPACE_HELPER_PROTOCOL: str = "phub-remote/3"
    """Hub/helper protocol capability passed to ``phub-remote mcp``.  The
    helper refuses an unknown value with ``unsupported_hub_protocol`` instead
    of silently degrading.  ``phub-remote/3`` adds CAS file edits, reviewed
    plans and ``apply_plan`` on top of the ``/2`` approval token and local
    audit; an older helper refuses the connection (fail closed) rather than
    executing unapproved or unreviewed mutations."""

    # --- Remote Workspaces — helper install/update (Issue #697) ---
    WORKSPACE_HELPER_AUTO_INSTALL: bool = True
    """When True, a session that uses a workspace connection installs or
    updates the remote ``phub-remote`` from the hub's own pinned artifact
    before the first tool call of that connection.  Set it to ``false`` to
    restore manual installation (``remote/scripts/install.sh``): the session
    then behaves as before and a missing or stale helper is only reported."""

    WORKSPACE_HELPER_ARTIFACT_DIR: str = "/opt/phub-remote"
    """Directory holding the hub-pinned helper artifacts:
    ``phub-remote-linux-amd64``, ``phub-remote-linux-arm64``, ``SHA256SUMS``
    and ``VERSION``.  An empty value or a missing directory disables the
    automatic install with the named ``helper_artifact_missing`` error; it
    never breaks a chat turn."""

    WORKSPACE_HELPER_CHECK_INTERVAL_SECONDS: int = 3600
    """How long a successful helper verification is trusted before the hub
    re-checks the remote version.  A change of the hub's own artifact bypasses
    the interval immediately, so a hub upgrade is never served by a stale
    helper."""

    WORKSPACE_HELPER_RETRY_SECONDS: int = 300
    """How long a failed install is remembered before it is retried.  Keeps a
    broken or read-only remote from costing an SSH round-trip on every turn."""

    WORKSPACE_HELPER_INSTALL_TIMEOUT_SECONDS: int = 120
    """Maximum wall-clock seconds for the push + install + verify sequence."""

    WORKSPACE_APPROVAL_TTL_SECONDS: int = 900
    """How long a paused chat run waits for an approval decision before the
    request expires (and is audited as ``approval_expired``)."""

    WORKSPACE_APPROVAL_TOKEN_TTL_SECONDS: int = 300
    """Lifetime of the short-lived Ed25519 approval token minted when a user
    approves a command.  The helper also enforces the expiry and single use."""

    WORKSPACE_APPROVAL_SWEEP_SECONDS: int = 60
    """Cadence of the background sweep that expires stale approval requests
    and audits them."""

    WORKSPACE_AUDIT_COMMAND_MAX_CHARS: int = 4096
    """Maximum command length stored in the audit payload and shown in the
    approval UI.  A destructive command longer than this is refused before it
    can execute because the user cannot review it."""

    # --- Context-pressure telemetry (Issue #653) ---
    AGENT_CONTEXT_PRESSURE_MULTIPLIER: float = 20.0
    """Multiple of the model's context window at which one turn's *cumulative*
    provider-reported input tokens trigger a ``context_pressure`` stream event
    (and a warning log).  This is telemetry, not enforcement: it fires even
    when ``max_input_tokens`` is unlimited (``0``), so a turn that re-sends a
    ~300k-token context for 40 rounds becomes visible.  ``0`` disables it.
    Models without a declared ``context_length`` never fire it."""

    # --- Sub-agent delegation (Issue #574) ---
    SUBAGENT_TIMEOUT: int = 300
    """Maximum wall-clock seconds a single delegated sub-agent run may take
    before it is aborted. Sub-agent runs legitimately exceed the default
    90s per-tool timeout."""

    SUBAGENT_MAX_STEPS: int = 12
    """Maximum number of tool-call rounds a delegated sub-agent may perform.
    Bounds a runaway child independently of AGENT_MAX_STEPS, which only
    governs the parent loop."""

    # --- Delegation tree (Issue #757) ---
    SUBAGENT_MAX_DEPTH: int = 1
    """Maximum delegation hops from the root turn.  ``1`` (the default) is the
    pre-#757 behaviour — a delegated child cannot delegate further.  A
    persona's ``max_depth`` can only tighten this ceiling, never widen it;
    ``0`` disables delegation entirely."""

    SUBAGENT_MAX_CHILD_RUNS: int = 8
    """Maximum number of delegated child runs one delegation tree (one root
    turn) may start, counted across every depth.  ``0`` removes the cap."""

    SUBAGENT_TREE_MAX_INPUT_TOKENS: int = 0
    """Optional tree-wide input-token budget.  Child token usage is reported
    at the end of each child stream, so once the tree has spent this many
    input tokens the *next* delegation is refused with ``tree_budget``.
    ``0`` (the default) leaves the tree budget unlimited."""

    SUBAGENT_MAX_CONCURRENT: int = 3
    """Issue #759 — maximum number of delegated children of one tree that may
    run at the same time.  A fan-out above the limit queues instead of being
    refused: a fan-out of five with a limit of three runs three at a time.
    ``0`` leaves concurrency unlimited."""

    # --- Workflows ---
    WORKFLOW_MAX_STEPS: int = 25
    """Maximum number of steps before a workflow terminates.
    Prevents runaway workflows that loop indefinitely."""

    # --- Autopilot (Issue #446) ---
    AUTOPILOT_MAX_TURNS: int = 20
    """Maximum number of agent-invocation turns before the autopilot
    controller forces a summary.  Protects against runaway autonomous
    sessions that don't call ``task_complete``."""
    AUTOPILOT_MAX_TOKENS: int = 0
    """Maximum cumulative tokens (input + output) before the autopilot
    stops.  ``0`` means no limit (default)."""

    # --- Background tasks (Issue #449) ---
    MAX_CONCURRENT_BACKGROUND_TASKS_PER_USER: int = 3
    """Maximum number of concurrent background tasks a single user can run.
    Prevents accidental resource exhaustion. Set to 0 for unlimited."""
    BACKGROUND_TASK_TIMEOUT_SECONDS: int = 3600
    """Maximum wall-clock time for a single background task before it is
    auto-cancelled. 3600s = 1 hour."""

    # --- Parallel tool execution (Issue #447) ---
    AGENT_PARALLEL_TOOLS_ENABLED: bool = True
    """When True, injects system prompt guidance telling the LLM to batch
    independent tool calls into a single response.  The MAF framework
    already executes batched calls via asyncio.gather; this flag controls
    whether the agent is prompted to produce batched calls."""

    # --- Authoritative session run registry (Issue #604) ---
    RUN_LEASE_TTL_SECONDS: int = 20
    """TTL of a per-session run lease.  If the owning backend process dies
    without releasing it, the session looks idle again after this many
    seconds (seconds, not minutes — the old ``stream:active:*`` flag used
    300 s).  Must stay comfortably larger than the heartbeat interval: 20 s
    comfortably exceeds the 2 s heartbeat, so a single missed refresh never
    makes a live run look idle (Issue #632)."""
    RUN_HEARTBEAT_INTERVAL_SECONDS: float = 2.0
    """How often a running agent task refreshes its run lease."""
    RUN_DB_HEARTBEAT_INTERVAL_SECONDS: float = 5.0
    """How often the durable run row's ``last_heartbeat_at`` is refreshed.

    This is the durable proof of life used to distinguish a live run from a
    process that died, so it only has to be frequent enough that a read after
    a crash resolves within ``RUN_LOST_GRACE_SECONDS``.  It must be smaller
    than the grace window."""

    RUN_LOST_GRACE_SECONDS: int = 30
    """How long an unfinished run row stays ``running`` without a lease.

    A live run whose Redis lease key blips (event-loop stall, Redis restart)
    must not be declared dead on the first read.  The run is only resolved to
    ``lost`` after this many seconds without a matching lease *and* without a
    fresh durable heartbeat.  Must be larger than ``RUN_LEASE_TTL_SECONDS``
    and comfortably larger than ``RUN_DB_HEARTBEAT_INTERVAL_SECONDS``."""

    RUN_LOST_CONFIRM_SECONDS: float = 1.0
    """Short re-read delay before a run is resolved to ``lost`` on read.

    After an event-loop stall the heartbeat task and the read may resume in
    either order; waiting this long before the confirm read lets a pending
    re-acquire land first."""

    RUN_USER_INDEX_TTL_SECONDS: int = 86_400
    """TTL of the per-user running-session index (1 day, refreshed by
    every acquire and heartbeat)."""
    RUN_LAST_MARKER_TTL_SECONDS: int = 90
    """How long a completed run's outcome marker is kept so the status
    stream can distinguish a graceful finish from an expired lease."""
    RUN_STATUS_POLL_INTERVAL_SECONDS: float = 1.0
    """How often the multiplexed status SSE stream re-reads the registry.
    Every connected tab sees run transitions within about this interval."""
    STREAM_CANCEL_TTL_SECONDS: int = 60
    """TTL of a stream cancellation flag.  Auto-expires so a stale cancel
    can never outlive the run it was meant for."""

    # --- Completion notifications (Issue #619) ---
    NOTIFY_MIN_COMPLETED_SECONDS: int = 60
    """A successfully completed run becomes a server-side notification
    only when no browser was subscribed to it and it lasted at least this
    long.  Failures are recorded whenever the user's notifications are
    enabled; short successful runs are not."""

    # --- Scheduled tasks (Issue #297) ---
    SCHEDULER_POLL_INTERVAL_SECONDS: int = 30
    """How often the scheduler loop looks for due scheduled tasks.  This
    setting was referenced by the loop but missing from ``Settings``, which
    made the loop raise ``AttributeError`` on its first tick and silently
    never execute a single task."""
    SCHEDULER_CLAIM_TTL_SECONDS: int = 900
    """How far the atomic claim pushes ``next_run_at`` forward while a task
    executes.  A crashed executor leaves the task due again after this
    window (at-least-once) instead of silently disabling it forever."""

    # --- Testing ---
    TESTING: bool = False
    """When True, background scheduler loops and other lifespan tasks are
    skipped.  Set automatically by the test runner via environment variable,
    or explicitly in CI config."""

    # --- OAuth (Issue #312) ---
    GOOGLE_CLIENT_ID: str = ""
    """Google OAuth client ID for Gmail/Calendar/Tasks access."""
    GOOGLE_CLIENT_SECRET: str = ""
    """Google OAuth client secret."""
    MS_CLIENT_ID: str = ""
    """Microsoft OAuth client ID for Outlook/Calendar/Tasks access."""
    MS_CLIENT_SECRET: str = ""
    """Microsoft OAuth client secret."""
    API_BASE_URL: str = "http://localhost:8000"
    """Public-facing base URL of the API (for OAuth callbacks)."""
    FRONTEND_URL: str = "http://localhost:3000"
    """Public-facing base URL of the frontend (for OAuth redirect)."""

    # --- Licensing (Issue #243) ---
    MAX_FREE_TENANTS: int = 3
    LICENSE_PUBLIC_KEY: str = ""

    # --- A2A (Agent-to-Agent) Protocol Server (Issue #404) ---
    A2A_SERVER_ENABLED: bool = False
    """Enable A2A server endpoint (/.well-known/agent-card.json)."""
    A2A_PUBLIC_URL: str = ""
    """Public-facing base URL for the Agent Card (e.g. https://api.example.com)."""
    A2A_ORGANIZATION_NAME: str = "PH Agent Hub"
    """Organization name shown in the Agent Card provider field."""
    A2A_ORGANIZATION_URL: str = ""
    """Organization URL shown in the Agent Card provider field."""
    A2A_DOCS_URL: str = ""
    """Documentation URL shown in the Agent Card."""

    # --- A2A Task lifecycle (Issue #411) ---
    A2A_TASK_TTL_SECONDS: int = 86400
    """Default TTL for completed/canceled A2A task records (24h)."""
    A2A_TASK_CANCEL_TTL_SECONDS: int = 120
    """TTL for Redis cancellation flags (2 min — agent should notice fast)."""

    # --- A2A Resilience defaults (Issue #409) ---
    # These are used as fallbacks when per-server config columns are null.
    A2A_DEFAULT_RETRY_MAX_ATTEMPTS: int = 3
    """Default max retry attempts for A2A transient errors."""
    A2A_DEFAULT_RETRY_BACKOFF_BASE_SECONDS: float = 1.0
    """Default exponential backoff base in seconds."""
    A2A_DEFAULT_RETRY_BACKOFF_MAX_SECONDS: float = 60.0
    """Default exponential backoff cap in seconds."""
    A2A_DEFAULT_TIMEOUT_CONNECT_SECONDS: float = 30.0
    """Default HTTP connect timeout in seconds."""
    A2A_DEFAULT_TIMEOUT_READ_SECONDS: float = 300.0
    """Default HTTP read timeout for non-streaming in seconds."""
    A2A_DEFAULT_TIMEOUT_STREAM_SECONDS: float = 600.0
    """Default HTTP read timeout for streaming in seconds."""
    A2A_DEFAULT_CIRCUIT_BREAKER_THRESHOLD: int = 5
    """Default consecutive failures to trip circuit breaker."""
    A2A_DEFAULT_CIRCUIT_BREAKER_WINDOW_SECONDS: int = 60
    """Default window to reset failure count."""
    A2A_DEFAULT_CIRCUIT_BREAKER_COOLDOWN_SECONDS: int = 300
    """Default cooldown before probe attempt."""

    # --- Interactive browser (Issue #783) ---
    BROWSER_WORKER_URL: str = ""
    """Base URL of the browser worker service, e.g.
    ``http://browser-worker:8100``.  Empty disables the interactive browser
    verbs; the read-only browser tools keep working."""

    BROWSER_WORKER_TOKEN: str = ""
    """Shared bearer token the hub presents to the browser worker.  Must match
    the worker's ``BROWSER_WORKER_TOKEN``."""

    BROWSER_SESSION_TTL_SECONDS: int = 300
    """How long a browser session survives without an action before the worker
    closes its Chromium context."""

    BROWSER_MAX_SESSIONS_PER_TENANT: int = 3
    """Maximum live interactive browser sessions one tenant may hold at once."""

    BROWSER_MAX_ACTIONS_PER_RUN: int = 30
    """Maximum interactive browser actions one agent run may perform."""

    BROWSER_SNAPSHOT_MAX_CHARS: int = 8000
    """Character cap on a returned DOM snapshot."""

    model_config = {"env_file": ".env", "extra": "ignore"}

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if not self.ENCRYPTION_KEY:
            raise ValueError(
                "ENCRYPTION_KEY is required but empty. "
                "Generate one with: python -c "
                "\"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )


settings = Settings()
