# =============================================================================
# PH Agent Hub — Remote Workspace Approval Gate (Issue #694)
# =============================================================================
# This module is the hub half of the destructive-command governance:
#
#   * the helper is the policy authority and refuses a destructive command
#     with a structured ``approval_required`` error before executing it;
#   * the gate wraps the workspace MCP FunctionTools, catches that error,
#     persists a ``chat_run_approvals`` row and raises MAF's
#     ``UserInputRequiredException`` so the model loop ends with a visible
#     ``function_approval_request``;
#   * the runner turns that pause into the ``chat_approval_required`` SSE
#     event and a ``paused`` run;
#   * after the user approves, ``prepare_resume`` executes exactly the stored
#     command with the hub-minted token and builds the fabricated
#     function_call/function_result pair the model continues from.
#
# Every workspace command invocation (exec/run_start/write_file) is audited by
# this gate — exactly one row per invocation.  A command that pauses is audited
# only at its later terminal decision (approved/denied/cancelled/expired), so
# the "exactly one row" invariant holds.
# =============================================================================

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import inspect
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from agent_framework import Content, UserInputRequiredException
from agent_framework.exceptions import ToolExecutionException

from ..core.config import settings
from ..services import workspace_approvals, workspace_audit, workspace_tokens
from .child_run import TreeBudget, global_max_depth, tree_budget_from_settings

logger = logging.getLogger(__name__)

#: MCP FunctionTools that need the gate.  Other workspace tools are read-only
#: or state-only.
GATED_REMOTE_TOOLS = frozenset(
    {"exec", "run_start", "write_file", "edit_file", "delete_file"}
)
EXEC_TOOLS = frozenset({"exec", "run_start"})
#: Issue #695 — file mutations audited as workspace.write and, when the
#: connection's review mode asks for it, paused for approval.
WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete_file"})
#: Helper tools the model must never see.  The hub calls apply_plan itself.
INTERNAL_WORKSPACE_TOOLS = frozenset({"apply_plan"})

#: Issue #706 — a delegated sub-agent may run under a standing ``grant``
#: configured on its persona.  The grant decides which approval-gated
#: workspace tools it may execute; covered calls are resolved by the hub
#: (an approved ``chat_run_approvals`` row + audit) instead of pausing the
#: run, which a child stream can never do.
GRANT_INHERIT = "inherit"
GRANT_OFF = "off"
GRANT_WRITE = "write"
GRANT_FULL = "full"
GRANT_VALUES = (GRANT_INHERIT, GRANT_OFF, GRANT_WRITE, GRANT_FULL)
#: Issue #730 — the grant a persona has when its config names none: the child
#: inherits the session's unattended authority (:func:`unattended_grant`), so
#: a session the human already allowed to write or run commands delegates
#: seamlessly.  An explicit ``off``/``write``/``full`` on the persona keeps its
#: #706 meaning: the operator's deliberate restriction.  Issue #778 — it can
#: only narrow that authority, never exceed it (a session at ``ask`` delegates
#: no standing grant at all, whatever the persona says).
DEFAULT_SUBAGENT_GRANT = GRANT_INHERIT
#: The grants a child can actually run under.  ``inherit`` is resolved by
#: :func:`resolve_child_grant` before it reaches the gate, so it is never one
#: of these and can never appear in an approval row's policy.
RESOLVED_GRANTS = (GRANT_OFF, GRANT_WRITE, GRANT_FULL)

#: Issue #711 — the access level chosen for the session itself.  ``ask`` is
#: the pre-#711 behaviour (every state-changing action pauses for a human);
#: the concrete levels run the session's actions without asking, and the
#: helper's Landlock ruleset confines them to the matching tree:
#:
#:   read_only  — nothing inside the connection root may be written
#:   workspace  — only the session workspace may be written
#:   full       — the whole connection root may be written
SESSION_ACCESS_ASK = "ask"
SESSION_ACCESS_READ_ONLY = "read_only"
SESSION_ACCESS_WORKSPACE = "workspace"
SESSION_ACCESS_FULL = "full"
SESSION_ACCESS_VALUES = (
    SESSION_ACCESS_ASK,
    SESSION_ACCESS_READ_ONLY,
    SESSION_ACCESS_WORKSPACE,
    SESSION_ACCESS_FULL,
)
#: Levels that resolve an approval without a human pause.
SESSION_ACCESS_AUTO = (SESSION_ACCESS_WORKSPACE, SESSION_ACCESS_FULL)
#: Short aliases used by the #711 design document.
ACCESS_ASK = SESSION_ACCESS_ASK
ACCESS_READ_ONLY = SESSION_ACCESS_READ_ONLY
ACCESS_WORKSPACE = SESSION_ACCESS_WORKSPACE
ACCESS_FULL = SESSION_ACCESS_FULL

_APPROVAL_STATE_KEY = "phub_approval_id"

#: Issue #721 — a failed pending-approval insert is retried once after this
#: bounded delay; a recovered retry is silent, a terminal failure is named in
#: the tool result and surfaced as a ``warning`` SSE event.
_PENDING_RETRY_DELAY_S = 0.25
#: Issue #721 — the ``warning`` SSE event code for a gate failure that left
#: a gated workspace action unexecuted.
_WARNING_CODE_APPROVAL_STATE = "workspace_approval_state_error"
#: Issue #721 — cap on the exception text carried in the audit payload, the
#: tool result and the warning event.
_ERROR_DETAIL_MAX_CHARS = 300

#: Issue #741 — how a failed approval persist/approve is classified, so the
#: tool result and the user warning can say whether an identical retry can
#: ever succeed.  Deterministic kinds are ``retryable=false``; connection,
#: lock, timeout and unclassified failures stay ``retryable=true`` (the
#: Issue #721 behaviour) because a later attempt may really work.
KIND_SCHEMA_DRIFT = "schema_drift"
KIND_CONSTRAINT = "constraint"
KIND_DATA_INVALID = "data_invalid"
KIND_ENCRYPTION = "encryption"
KIND_PROGRAMMING = "programming"
KIND_CONNECTION = "connection"
KIND_LOCK = "lock"
KIND_TIMEOUT = "timeout"
KIND_UNKNOWN = "unknown"

#: Issue #741 — kinds an identical retry can never fix.
_DETERMINISTIC_KINDS = frozenset(
    {
        KIND_SCHEMA_DRIFT,
        KIND_CONSTRAINT,
        KIND_DATA_INVALID,
        KIND_ENCRYPTION,
        KIND_PROGRAMMING,
    }
)

#: Issue #741 — MySQL/MariaDB error numbers (``OperationalError.orig.args[0]``).
#: SQLAlchemy maps them to different classes (1054 arrives as
#: ``OperationalError``, 1146 as ``ProgrammingError``, 1406 as ``DataError``),
#: so the number, not the class, is the primary signal.
_ERRNO_KINDS: dict[int, str] = {
    1049: KIND_SCHEMA_DRIFT,  # Unknown database
    1051: KIND_SCHEMA_DRIFT,  # Unknown table
    1054: KIND_SCHEMA_DRIFT,  # Unknown column
    1064: KIND_SCHEMA_DRIFT,  # SQL syntax error
    1109: KIND_SCHEMA_DRIFT,  # Unknown table in multi-table statement
    1146: KIND_SCHEMA_DRIFT,  # Table doesn't exist
    1048: KIND_CONSTRAINT,  # Column cannot be null
    1062: KIND_CONSTRAINT,  # Duplicate entry
    1169: KIND_CONSTRAINT,  # Duplicate entry in unique index
    1364: KIND_CONSTRAINT,  # Field doesn't have a default value
    1451: KIND_CONSTRAINT,  # FK constraint on delete/update
    1452: KIND_CONSTRAINT,  # FK constraint fails on insert
    1264: KIND_DATA_INVALID,  # Out of range value
    1265: KIND_DATA_INVALID,  # Data truncated
    1292: KIND_DATA_INVALID,  # Incorrect datetime value
    1366: KIND_DATA_INVALID,  # Incorrect string value
    1406: KIND_DATA_INVALID,  # Data too long for column
    1040: KIND_CONNECTION,  # Too many connections
    1045: KIND_CONNECTION,  # Access denied (credentials/grants)
    1053: KIND_CONNECTION,  # Server shutdown in progress
    2003: KIND_CONNECTION,  # Can't connect to MySQL server
    2006: KIND_CONNECTION,  # Server has gone away
    2013: KIND_CONNECTION,  # Lost connection during query
    2026: KIND_CONNECTION,  # SSL connection error
    1205: KIND_LOCK,  # Lock wait timeout exceeded
    1213: KIND_LOCK,  # Deadlock found
}

#: Issue #741 — deterministic exception class names, used when no errno is
#: available (driver/ORM/encryption layers above the DBAPI).
_DETERMINISTIC_EXC_NAMES: dict[str, str] = {
    "ProgrammingError": KIND_PROGRAMMING,
    "IntegrityError": KIND_CONSTRAINT,
    "DataError": KIND_DATA_INVALID,
    "InvalidToken": KIND_ENCRYPTION,  # cryptography.fernet.InvalidToken
    "InvalidSignature": KIND_ENCRYPTION,
    "TypeError": KIND_PROGRAMMING,
    "AttributeError": KIND_PROGRAMMING,
    "KeyError": KIND_PROGRAMMING,
    "NameError": KIND_PROGRAMMING,
    "UndefinedColumn": KIND_SCHEMA_DRIFT,
    "UndefinedTable": KIND_SCHEMA_DRIFT,
    "UniqueViolation": KIND_CONSTRAINT,
    "StringDataRightTruncation": KIND_DATA_INVALID,
}

#: Issue #741 — transient exception class names (pool/connection trouble).
_TRANSIENT_EXC_NAMES: dict[str, str] = {
    "TimeoutError": KIND_TIMEOUT,  # sqlalchemy.exc.TimeoutError / asyncio
    "InterfaceError": KIND_CONNECTION,
    "DisconnectionError": KIND_CONNECTION,
    "InternalError": KIND_CONNECTION,
}

#: Issue #741 — last-resort message heuristics for wrapped errors that carry
#: neither an errno nor a recognisable class.
_TEXT_KINDS: tuple[tuple[str, str], ...] = (
    ("unknown column", KIND_SCHEMA_DRIFT),
    ("undefined column", KIND_SCHEMA_DRIFT),
    ("unknown table", KIND_SCHEMA_DRIFT),
    ("doesn't exist", KIND_SCHEMA_DRIFT),
    ("does not exist", KIND_SCHEMA_DRIFT),
    ("no such column", KIND_SCHEMA_DRIFT),
    ("no such table", KIND_SCHEMA_DRIFT),
    ("duplicate entry", KIND_CONSTRAINT),
    ("unique constraint", KIND_CONSTRAINT),
    ("cannot be null", KIND_CONSTRAINT),
    ("doesn't have a default value", KIND_CONSTRAINT),
    ("data too long", KIND_DATA_INVALID),
    ("out of range", KIND_DATA_INVALID),
    ("incorrect string value", KIND_DATA_INVALID),
    ("value too long", KIND_DATA_INVALID),
    ("fernet key", KIND_ENCRYPTION),
    ("invalidtoken", KIND_ENCRYPTION),
    ("decryption failed", KIND_ENCRYPTION),
    ("deadlock", KIND_LOCK),
    ("lock wait timeout", KIND_LOCK),
    ("gone away", KIND_CONNECTION),
    ("lost connection", KIND_CONNECTION),
    ("can't connect", KIND_CONNECTION),
    ("too many connections", KIND_CONNECTION),
)

_EXEC_HEADER_RE = re.compile(
    r"\[exit_code=(-?\d+) cwd=(.*?) duration_ms=(\d+)"
    r"(?: output_bytes=(\d+) truncated=(\w+))?\]"
)
_RUN_START_HEADER_RE = re.compile(
    r"\[started handle=(\S+) pid=(\d+) pgid=(\d+)\]"
)
_WRITE_HEADER_RE = re.compile(
    r"\[(write_file|edit_file|delete_file) path=(.+?) op=(\w+) bytes=(\d+) "
    r"mode=(\S*) before_sha256=(\S*) after_sha256=(\S*) "
    r"additions=(\d+) deletions=(\d+) diff_truncated=(true|false)\]"
)
_APPLY_PLAN_HEADER_RE = re.compile(
    r"\[apply_plan plan=(\S+) path=(.+?) op=(\w+) "
    r"before_sha256=(\S*) after_sha256=(\S*) additions=(\d+) deletions=(\d+)\]"
)


# ---------------------------------------------------------------------------
# Per-run context (visible to tool tasks through a ContextVar)
# ---------------------------------------------------------------------------


@dataclass
class WorkspaceRunContext:
    run_id: str | None
    session_id: str
    user_id: str
    tenant_id: str
    is_temporary: bool
    user_message: str
    pending: dict[str, Any] | None = None
    pauses_allowed: bool = True
    #: Issue #706 — standing grant carried by a delegated child run.
    grant: str = GRANT_OFF
    #: Issue #711 — the access level the session runs under.
    access: str = SESSION_ACCESS_ASK
    #: Issue #711 — the session workspace relative to the connection root.
    workspace_path: str | None = None
    #: Issue #721 — in-run warnings drained by the runner into `warning`
    #: SSE events.  A delegated child shares its parent's list.
    warnings: list[dict[str, Any]] = field(default_factory=list)
    #: Issue #741 — fingerprints of the gated actions whose approval request
    #: already failed to persist in this run, so a second failure for the same
    #: action is reported as terminal instead of asking for another retry.
    #: A delegated child shares its parent's list, like `warnings`.
    approval_failures: list[str] = field(default_factory=list)
    #: Issue #757 — delegation hops from the root turn: 0 for the session's
    #: own agent, 1 for a direct child, 2 for its child, …  A delegated child
    #: may start another child only while ``delegation_depth < max_depth``.
    delegation_depth: int = 0
    #: Issue #757 — subagent persona tool-row ids from the root down to and
    #: including this agent's own persona (empty at the root).  The cycle
    #: guard: a persona in this tuple is never offered again.
    ancestry: tuple[str, ...] = ()
    #: Issue #757 — the deepest delegation hop this subtree may reach
    #: (``SUBAGENT_MAX_DEPTH`` at the root, a persona's capped ``max_depth``
    #: below it).  1 means "no further delegation".
    max_depth: int = 1
    #: Issue #757 — monotonic deadline shared down the tree: a nested child's
    #: timeout is clamped to what is left of its parent's, it never restarts.
    deadline: float | None = None
    #: Issue #757 — tree-wide child-run / input-token budget, shared by
    #: reference like ``warnings`` so every level counts against one budget.
    tree_budget: TreeBudget | None = None
    #: Issue #757 — identity of this delegated child run (``None`` at the
    #: root).  A :class:`~.child_run.ChildRun` record; kept untyped here so
    #: this module stays import-light.
    child: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_current_context: contextvars.ContextVar[WorkspaceRunContext | None] = (
    contextvars.ContextVar("workspace_run_context", default=None)
)


def normalise_session_access(value: Any) -> str:
    """Return a known session access level, defaulting to ``ask``."""

    text = str(value or SESSION_ACCESS_ASK).strip().lower()
    return text if text in SESSION_ACCESS_VALUES else SESSION_ACCESS_ASK


#: Public alias used by the launch/gate contract (§6.3).
normalise_access = normalise_session_access


def effective_access(requested: Any, connection_meta: Any) -> str:
    """Resolve a session level against a connection's ceiling (§2.2).

    Pure and unit-testable; the same table is used by the service layer and
    the workspace tool builder.
    """

    chosen = normalise_session_access(requested)
    if chosen == SESSION_ACCESS_ASK:
        return SESSION_ACCESS_ASK
    if isinstance(connection_meta, dict):
        ceiling_value = connection_meta.get("max_session_access")
    else:
        ceiling_value = getattr(connection_meta, "max_session_access", None)
    ceiling = str(ceiling_value or "workspace").strip().lower()
    if ceiling not in SESSION_ACCESS_AUTO and ceiling != SESSION_ACCESS_READ_ONLY:
        ceiling = "workspace"
    order = (
        SESSION_ACCESS_READ_ONLY,
        SESSION_ACCESS_WORKSPACE,
        SESSION_ACCESS_FULL,
    )
    return order[min(order.index(chosen), order.index(ceiling))]


def access_covers_tools(access: Any) -> bool:
    """Whether the level auto-approves every approval-gated workspace tool."""

    return normalise_session_access(access) in SESSION_ACCESS_AUTO


def _effective_connection_access(
    connection: dict[str, Any], context: WorkspaceRunContext | None
) -> str:
    """The level the helper was launched under, or the context fallback."""

    return normalise_session_access(
        connection.get("access")
        or (context.access if context is not None else SESSION_ACCESS_ASK)
    )


def set_run_context(
    *,
    run_id: str | None,
    session_id: str,
    user_id: str,
    tenant_id: str,
    is_temporary: bool,
    user_message: str,
    access: str = SESSION_ACCESS_ASK,
    workspace_path: str | None = None,
    max_depth: int | None = None,
) -> contextvars.Token:
    """Install the run-scoped workspace context for one agent run.

    Issue #757 — the context also carries the root of the delegation tree: its
    depth ceiling (the global ``SUBAGENT_MAX_DEPTH`` unless *max_depth* is
    given) and one fresh :class:`~.child_run.TreeBudget` that every delegated
    child shares by reference.
    """
    context = WorkspaceRunContext(
        run_id=run_id,
        session_id=str(session_id),
        user_id=str(user_id or ""),
        tenant_id=str(tenant_id or ""),
        is_temporary=bool(is_temporary),
        user_message=str(user_message or ""),
        access=normalise_session_access(access),
        workspace_path=workspace_path or None,
        max_depth=(
            global_max_depth(settings) if max_depth is None else int(max_depth)
        ),
        tree_budget=tree_budget_from_settings(settings),
    )
    return _current_context.set(context)


def reset_run_context(token: contextvars.Token) -> None:
    try:
        _current_context.reset(token)
    except (ValueError, RuntimeError):
        # A reset in a different context is harmless for a finished run.
        pass


def begin_child_run(
    grant: str = DEFAULT_SUBAGENT_GRANT,
    child: Any = None,
    *,
    max_depth: int | None = None,
    deadline: float | None = None,
) -> contextvars.Token | None:
    """Give a delegated child run its own non-pausable workspace context.

    The child inherits the parent's run/session/actor identity so audit rows
    and approval tokens stay attributed to the same run, but it can never
    pause and it carries its persona's standing ``grant``, resolved against
    the parent session's access level (Issue #730 — ``inherit`` means "as the
    main chat", capped by it).  Returns ``None`` when no parent context exists
    (tool used outside a run, unit tests).

    Issue #757 — the child also takes its place in the delegation tree: its
    *child* identity record (a :class:`~.child_run.ChildRun`, ``None`` for the
    plain grant-only call sites), one hop more than its parent, the parent's
    ancestry, the subtree's *max_depth* ceiling and a *deadline* that is
    clamped to the parent's remaining time.  The tree budget is shared by
    reference, like the warning lists, so nesting and fan-out count against
    one budget.
    """
    parent = _current_context.get()
    if parent is None:
        return None
    depth = (
        int(child.depth)
        if child is not None
        else int(parent.delegation_depth) + 1
    )
    ancestry = (
        tuple(child.ancestry) if child is not None else tuple(parent.ancestry)
    )
    ceiling = parent.max_depth if max_depth is None else max(0, int(max_depth))
    child_deadline = deadline
    if parent.deadline is not None and (
        child_deadline is None or parent.deadline < child_deadline
    ):
        child_deadline = parent.deadline
    subtree = WorkspaceRunContext(
        run_id=parent.run_id,
        session_id=parent.session_id,
        user_id=parent.user_id,
        tenant_id=parent.tenant_id,
        is_temporary=parent.is_temporary,
        user_message=parent.user_message,
        pauses_allowed=False,
        grant=resolve_child_grant(grant, parent.access),
        access=parent.access,
        workspace_path=parent.workspace_path,
        warnings=parent.warnings,
        approval_failures=parent.approval_failures,
        delegation_depth=depth,
        ancestry=ancestry,
        max_depth=ceiling,
        deadline=child_deadline,
        tree_budget=parent.tree_budget,
        child=child,
    )
    return _current_context.set(subtree)


#: Issue #778 — grant strength order: a narrower grant can never exceed a
#: wider one.  :func:`narrower_grant` takes the minimum of the two ranks, so a
#: persona's explicit grant can only ever restrict what the session itself may
#: execute unattended.
GRANT_ORDER = (GRANT_OFF, GRANT_WRITE, GRANT_FULL)


def grant_rank(grant: Any) -> int:
    """Return the position of *grant* in :data:`GRANT_ORDER` (``off`` = 0)."""

    value = normalise_grant(grant)
    return GRANT_ORDER.index(value) if value in GRANT_ORDER else 0


def narrower_grant(first: Any, second: Any) -> str:
    """Return the weaker of two resolved grants (Issue #778)."""

    return GRANT_ORDER[min(grant_rank(first), grant_rank(second))]


def unattended_grant(access: Any) -> str:
    """Return the grant a session level may execute **without a human pause**.

    Issue #778 — this is the single authority table shared by the root turn
    and a delegated child, so parent and child cannot disagree about what the
    same session level may do unattended::

        read_only  -> off
        ask        -> off   (the root pauses for a human; a child cannot)
        workspace  -> full
        full       -> full
    """

    chosen = normalise_session_access(access)
    if chosen in SESSION_ACCESS_AUTO:
        return GRANT_FULL
    return GRANT_OFF


def resolve_child_grant(persona_grant: Any, parent_access: Any) -> str:
    """Return the grant a delegated child actually runs under (Issues #730, #752, #778).

    Issue #778 — a child gets the parent session's *unattended* authority
    (:func:`unattended_grant`) and nothing more: the session level is the
    ceiling and an explicit persona grant can only narrow it.  ``inherit``
    (the default) means "as the main chat": the child gets the same workspace
    tools the session itself may execute without a pause.  Since Issue #752
    that includes the shell at ``workspace`` access as well as at ``full`` —
    the child runs inside the parent's helper, its Landlock root and the same
    session folder.

    The result is always one of ``off`` / ``write`` / ``full``: ``inherit``
    never escapes this function, so :func:`grant_covers` and the approval
    audit policy never see an unresolved value.  Resolution table::

        session access  persona grant        resolved
        --------------  -------------        --------
        read_only       any                  off
        ask             any                  off
        workspace       inherit              full
        workspace       off / write / full   as written
        full            inherit              full
        full            off / write / full   as written

    ``ask`` resolves every persona grant to ``off`` because a child stream
    cannot pause for the human approval an ``ask`` session asks for, so the
    session itself executes nothing unattended either (Issue #778): the
    authority is identical to the parent's, only the mechanism (pause vs
    refuse) differs.
    """

    access = normalise_session_access(parent_access)
    persona = normalise_grant(persona_grant)
    allowed = unattended_grant(access)
    if persona == GRANT_INHERIT:
        return allowed
    return narrower_grant(allowed, persona)


def resolve_child_grant_for_context(persona_grant: Any) -> str:
    """Resolve *persona_grant* against the live parent run's access level.

    The delegate tool builder (Issue #730) calls this before it builds the
    child's tool pool, so the pool, the child's capability instructions and
    the grant the child later executes under are decided from one value.
    With no parent context (a bare unit test) the session level is ``ask``.
    """

    parent = _current_context.get()
    access = parent.access if parent is not None else SESSION_ACCESS_ASK
    return resolve_child_grant(persona_grant, access)


def _clamp_child_grant(parent_access: str, grant: str) -> str:
    """Issue #711 — a child may never exceed its parent session's level.

    Kept as the old name for the same table; the public name is
    :func:`resolve_child_grant` (note its argument order: grant first).
    """

    return resolve_child_grant(grant, parent_access)


def end_child_run(token: contextvars.Token | None) -> None:
    """Restore the parent's workspace context after a child run."""

    if token is not None:
        reset_run_context(token)


def current_context() -> WorkspaceRunContext | None:
    return _current_context.get()


def pop_pending() -> dict[str, Any] | None:
    """Take (and clear) the pending approval, if the gate created one."""

    context = current_context()
    if context is None or context.pending is None:
        return None
    pending = context.pending
    context.pending = None
    return pending


def drain_warnings(
    context: WorkspaceRunContext | None = None,
) -> list[dict[str, Any]]:
    """Take (and clear) the warnings recorded since the last drain (Issue #721)."""

    ctx = context or current_context()
    if ctx is None or not ctx.warnings:
        return []
    drained, ctx.warnings = ctx.warnings, []
    return drained


# ---------------------------------------------------------------------------
# Argument/result helpers
# ---------------------------------------------------------------------------


def redact_tool_arguments(tool_name: str, arguments: Any) -> Any:
    """Replace workspace environment VALUES with ``***`` in display payloads.

    The exact values remain only in the encrypted approval row.  Applied to
    emitted/persisted ``tool_start`` events so a secret placed in ``env`` never
    lands in a message row or the UI.
    """

    if not str(tool_name or "").startswith("workspace_"):
        return arguments
    if not isinstance(arguments, dict):
        return arguments
    env = arguments.get("env")
    if not isinstance(env, dict):
        return arguments
    redacted = dict(arguments)
    redacted["env"] = {str(key): "***" for key in env}
    return redacted


def _display_arguments(args: dict[str, Any]) -> dict[str, Any]:
    display = dict(args)
    env = display.get("env")
    if isinstance(env, dict):
        display["env"] = {str(key): "***" for key in env}
    return {key: value for key, value in display.items() if value is not None}


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        parts = []
        for item in result:
            if isinstance(item, Content):
                if item.type == "text":
                    parts.append(item.text or "")
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    return str(result)


def _parse_helper_error(exc: BaseException) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    text = str(exc)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    error = parsed.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if not isinstance(code, str):
        return None
    data = error.get("data")
    return code, error, data if isinstance(data, dict) else {}


#: Issue #779 — one actionable sentence appended to a named helper refusal, so
#: a small local child model can choose another route instead of retrying the
#: same call until its step cap.  Codes not listed here get no hint.
WORKSPACE_ERROR_HINTS: dict[str, str] = {
    "not_a_directory": (
        "path must be a directory; use the parent directory or "
        "workspace_read_file"
    ),
    "path_not_found": (
        "that path does not exist in the workspace; check workspace_list_dir "
        "or the path spelling"
    ),
    "not_a_regular_file": "that path is not a regular file",
    "path_not_allowed": "that path is refused by the workspace confinement",
    "path_traversal": "a path may never leave the workspace root",
    "outside_workspace": "a path may never leave the workspace root",
    "path_permission_denied": "the workspace helper cannot access that path",
    "stale_patch": (
        "re-read the file with workspace_read_file and retry with its current "
        "sha256"
    ),
    "invalid_pattern": "the pattern is not a valid Go regular expression",
    "invalid_glob": "the glob is not a valid path pattern",
    "approval_required": (
        "the workspace gate did not recognise this request; do not retry it"
    ),
    "internal_error": "the workspace helper failed unexpectedly",
}


def helper_error_text(exc: BaseException) -> str:
    """Render one helper/workspace refusal in the gate's own error grammar.

    Issue #779 — MAF turns any exception raised by a FunctionTool into the
    opaque ``"Error: Function failed."``, so the named helper code was lost.
    Every workspace refusal therefore reaches the model as the same
    ``Error: <code> - <sentence>[. <hint>]`` text the gate itself returns, and
    an unparsable payload is still named (``tool_error``) rather than dropped.
    Never raises.
    """

    parsed = _parse_helper_error(exc)
    if parsed is not None:
        code, error, _data = parsed
        message = str(error.get("message") or "").strip().rstrip(".")
        text = f"Error: {code}"
        if message:
            text = f"{text} - {message}"
        hint = WORKSPACE_ERROR_HINTS.get(code)
        if hint:
            text = f"{text}. {hint}"
        return text
    return f"Error: tool_error - {_exception_detail(exc)}"


def install_error_surface(mcp_tool: Any) -> int:
    """Make every workspace tool return its refusal as text (Issue #779).

    The helper answers a refusal as an MCP ``isError`` result carrying
    ``{"error": {"code", "message"}}``; MAF's MCP client converts that into a
    ``ToolExecutionException``, and MAF renders any exception raised out of a
    FunctionTool as ``"Error: Function failed."``.  Installing this surface
    *outside* the gate (and outside every ungated tool such as ``search`` or
    ``read_file``) converts that exception back into the named error text.

    Returns the number of tools wrapped.  Never touches a tool already wrapped
    (``_phub_error_surface``), so a reconnect cannot double-wrap.
    """

    wrapped = 0
    for function_tool in list(getattr(mcp_tool, "_functions", None) or []):
        if getattr(function_tool, "_phub_error_surface", False):
            continue
        original = getattr(function_tool, "func", None)
        if not callable(original):
            continue

        async def surfaced(
            *args: Any,
            _original: Any = original,
            **kwargs: Any,
        ) -> Any:
            try:
                result = _original(*args, **kwargs)
                if inspect.isawaitable(result):
                    result = await result
                return result
            except (UserInputRequiredException, asyncio.CancelledError):
                raise
            except ToolExecutionException as exc:
                return helper_error_text(exc)

        surfaced.__name__ = getattr(original, "__name__", "workspace_tool")
        surfaced.__doc__ = getattr(original, "__doc__", None)
        surfaced.__module__ = getattr(original, "__module__", __name__)
        surfaced.__qualname__ = getattr(original, "__qualname__", surfaced.__name__)
        function_tool.func = surfaced
        function_tool._phub_error_surface = True
        wrapped += 1

    if wrapped:
        logger.info(
            "Installed workspace error surface on %d tool(s) for connection %s",
            wrapped,
            _connection_meta(mcp_tool).get("id"),
        )
    return wrapped


def _connection_meta(mcp_tool: Any) -> dict[str, Any]:
    meta = getattr(mcp_tool, "_phub_workspace_meta", None)
    if isinstance(meta, dict) and meta.get("id"):
        return meta
    connection_id = getattr(mcp_tool, "_phub_workspace_connection_id", None)
    return {"id": connection_id, "name": getattr(mcp_tool, "name", None)}


def remote_tool_name(function_tool: Any) -> str:
    properties = getattr(function_tool, "additional_properties", None) or {}
    remote = properties.get("_mcp_remote_name")
    if isinstance(remote, str) and remote:
        return remote
    name = str(getattr(function_tool, "name", "") or "")
    return name[len("workspace_"):] if name.startswith("workspace_") else name


def normalise_grant(value: Any) -> str:
    """Return a known grant value, defaulting to ``off``.

    ``inherit`` is a known value (Issue #730) and is returned as-is; it must
    be resolved by :func:`resolve_child_grant` before it decides anything.
    """

    text = str(value or GRANT_OFF)
    return text if text in GRANT_VALUES else GRANT_OFF


def grant_covers(remote_tool: str, grant: str | None) -> bool:
    """Return whether *grant* permits *remote_tool* without a human pause.

    ``write`` covers the file-mutation tools; ``full`` additionally covers the
    shell tools.  Tools the gate does not govern are always allowed.  ``off``
    and an unresolved ``inherit`` cover nothing (Issue #730 resolves the grant
    before it reaches the gate).
    """

    value = normalise_grant(grant)
    if remote_tool in WRITE_TOOLS:
        return value in (GRANT_WRITE, GRANT_FULL)
    if remote_tool in EXEC_TOOLS:
        return value == GRANT_FULL
    return True


def _header_metadata(remote_tool: str, text: str) -> dict[str, Any]:
    if remote_tool == "exec":
        match = _EXEC_HEADER_RE.search(text)
        if match:
            return {
                "exit_code": int(match.group(1)),
                "duration_ms": int(match.group(3)),
                "output_bytes": int(match.group(4)) if match.group(4) is not None else None,
                "truncated": (match.group(5) or "").lower() == "true",
            }
    elif remote_tool == "run_start":
        match = _RUN_START_HEADER_RE.search(text)
        if match:
            return {"handle": match.group(1)}
    elif remote_tool in WRITE_TOOLS:
        match = _WRITE_HEADER_RE.search(text)
        if match:
            return {
                "tool": match.group(1),
                "path": match.group(2),
                "operation": match.group(3),
                "bytes_written": int(match.group(4)),
                "mode": match.group(5) or None,
                "before_sha256": match.group(6) or None,
                "after_sha256": match.group(7) or None,
                "additions": int(match.group(8)),
                "deletions": int(match.group(9)),
                "diff_truncated": match.group(10) == "true",
            }
    elif remote_tool == "apply_plan":
        match = _APPLY_PLAN_HEADER_RE.search(text)
        if match:
            return {
                "plan_id": match.group(1),
                "path": match.group(2),
                "operation": match.group(3),
                "before_sha256": match.group(4) or None,
                "after_sha256": match.group(5) or None,
                "additions": int(match.group(6)),
                "deletions": int(match.group(7)),
            }
    return {}


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def install_workspace_gate(mcp_tool: Any) -> int:
    """Wrap the gated workspace FunctionTools after ``connect()``.

    Internal helper tools (currently ``apply_plan``) are removed from the
    model-visible function list first; the hub still calls them by name.
    Returns the number of gated tools wrapped.  Every remaining model-visible
    workspace tool (gated or not) also gets the error surface of
    :func:`install_error_surface` (Issue #779), so a helper refusal reaches the
    model as the named ``Error: <code> - …`` text.  The output-cap wrapper is
    installed afterwards by the runner (gate and surface inside, cap outside).
    """

    functions = getattr(mcp_tool, "_functions", None)
    if isinstance(functions, list):
        hidden = [
            fn
            for fn in functions
            if remote_tool_name(fn) in INTERNAL_WORKSPACE_TOOLS
        ]
        for fn in hidden:
            functions.remove(fn)
        if hidden:
            logger.info(
                "Hid %d internal workspace tool(s) for connection %s",
                len(hidden),
                _connection_meta(mcp_tool).get("id"),
            )

    wrapped = 0
    connection = _connection_meta(mcp_tool)
    for function_tool in list(getattr(mcp_tool, "_functions", None) or []):
        remote_tool = remote_tool_name(function_tool)
        if remote_tool not in GATED_REMOTE_TOOLS:
            continue
        if getattr(function_tool, "_phub_workspace_gate", False):
            continue
        original = getattr(function_tool, "func", None)
        if not callable(original):
            continue

        async def gated(
            *args: Any,
            _original: Any = original,
            _function_tool: Any = function_tool,
            _remote_tool: str = remote_tool,
            _connection: dict[str, Any] = connection,
            _container: Any = mcp_tool,
            **kwargs: Any,
        ) -> Any:
            return await _invoke(
                original=_original,
                function_tool=_function_tool,
                connection=_connection,
                remote_tool=_remote_tool,
                container=_container,
                args=args,
                kwargs=kwargs,
            )

        gated.__name__ = getattr(original, "__name__", "workspace_tool")
        gated.__doc__ = getattr(original, "__doc__", None)
        gated.__module__ = getattr(original, "__module__", __name__)
        gated.__qualname__ = getattr(original, "__qualname__", gated.__name__)
        function_tool.func = gated
        function_tool._phub_workspace_gate = True
        #: Issue #706 — the tool can request approval at runtime iff review
        #: mode is not ``off``.  The subagent pool filter reads this marker;
        #: a missing review mode is treated as ``destructive`` (fail safe).
        function_tool._phub_approval_capable = (
            str(connection.get("review_mode") or "destructive") != "off"
        )
        wrapped += 1

    if wrapped:
        logger.info(
            "Installed workspace approval gate on %d tool(s) for connection %s",
            wrapped,
            _connection_meta(mcp_tool).get("id"),
        )
    # Issue #779 — the error surface goes outside the gate so that a helper
    # refusal the gate re-raises (or any refusal from an ungated workspace
    # tool) still reaches the model as the named error text, never as MAF's
    # opaque "Error: Function failed.".
    install_error_surface(mcp_tool)
    return wrapped


# ---------------------------------------------------------------------------
# Invocation
# ---------------------------------------------------------------------------


def _context_for_audit(context: WorkspaceRunContext | None, connection: dict[str, Any]) -> dict[str, Any]:
    """Connection identity for the audit payload."""

    snapshot: dict[str, Any] = {
        "id": connection.get("id"),
        "name": connection.get("name"),
        "host": connection.get("host"),
        "root_path": connection.get("root_path"),
    }
    # Issue #711 — which session-level authority allowed the action, and the
    # session workspace it was confined to.  The tool builder reports the
    # effective level (after the connection ceiling); fall back to the run
    # context for gates built before #711.
    access = connection.get("access") or (
        context.access if context is not None else None
    )
    if access:
        snapshot["access"] = access
    workspace_path = connection.get("workspace_path") or (
        context.workspace_path if context is not None else None
    )
    if workspace_path:
        snapshot["workspace_path"] = workspace_path
    # Issue #770 — trusted agent shell state, when the tool builder
    # reported one, so an approval row can never look confined.
    trusted = connection.get("trusted_shell")
    if trusted:
        snapshot["trusted_shell"] = trusted
    return snapshot


def _exception_detail(exc: BaseException) -> str:
    """Single-line, capped exception text for audit rows and tool results."""

    text = f"{type(exc).__name__}: {exc}".replace("\n", " ").strip()
    return text[:_ERROR_DETAIL_MAX_CHARS]


def _action_label(remote_tool: str) -> str:
    """Name the gated workspace action unambiguously (Issue #721)."""

    kind = "file change" if remote_tool in WRITE_TOOLS else "shell command"
    return f"workspace {kind} (workspace_{remote_tool})"


def _persist_exception_chain(exc: BaseException | None) -> list[BaseException]:
    """Walk the cause/orig chain of a persistence failure (Issue #741)."""

    chain: list[BaseException] = []
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen and len(chain) < 8:
        seen.add(id(current))
        chain.append(current)
        following = None
        for attr in ("cause", "orig", "__cause__", "__context__"):
            candidate = getattr(current, attr, None)
            if isinstance(candidate, BaseException):
                following = candidate
                break
        current = following
    return chain


def _classify_persist_error(
    exc: BaseException | None,
) -> tuple[str, bool]:
    """Classify an approval persistence/approval failure (Issue #741).

    Returns ``(kind, retryable)``.  The MySQL error number carried by the
    driver exception is the primary signal (SQLAlchemy maps the same failure
    to different classes), then the exception class name, then the message.
    Deterministic causes are ``retryable=False``; connection, lock, timeout and
    unclassified failures stay ``retryable=True``.
    """

    chain = _persist_exception_chain(exc)
    names = {type(item).__name__ for item in chain}
    errnos: list[int] = []
    lowered = ""
    for item in chain:
        lowered += " " + str(item).lower()
        for candidate in (item, getattr(item, "orig", None)):
            args = getattr(candidate, "args", None)
            if args and isinstance(args[0], int) and not isinstance(args[0], bool):
                errnos.append(args[0])

    for errno in errnos:
        kind = _ERRNO_KINDS.get(errno)
        if kind is not None:
            return kind, kind not in _DETERMINISTIC_KINDS
    for name in sorted(names):
        kind = _DETERMINISTIC_EXC_NAMES.get(name)
        if kind is not None:
            return kind, False
        kind = _TRANSIENT_EXC_NAMES.get(name)
        if kind is not None:
            return kind, True
    for needle, kind in _TEXT_KINDS:
        if needle in lowered:
            return kind, kind not in _DETERMINISTIC_KINDS
    return KIND_UNKNOWN, True


def _action_fingerprint(
    remote_tool: str,
    arguments: dict[str, Any],
    error_data: dict[str, Any] | None,
) -> str:
    """Identify one gated action across persist attempts (Issue #741)."""

    if isinstance(error_data, dict):
        for key in ("command_hash", "plan_sha256"):
            value = error_data.get(key)
            if isinstance(value, str) and value:
                return f"{remote_tool}:{key}:{value}"
    command = arguments.get("command")
    if isinstance(command, str) and command:
        digest = hashlib.sha256(command.encode("utf-8")).hexdigest()
        return f"{remote_tool}:command:{digest}"
    return f"{remote_tool}:path:{arguments.get('path') or ''}"


def _note_approval_failure(
    context: WorkspaceRunContext, action_key: str
) -> bool:
    """Record one terminal persist failure; return whether it repeats (#741)."""

    repeated = action_key in context.approval_failures
    context.approval_failures.append(action_key)
    return repeated


def _approval_failure_copy(
    *,
    remote_tool: str,
    stage: str,
    kind: str,
    retryable: bool,
    detail: str,
    error_type: str | None = None,
    attempts: int | None = None,
    repeated: bool = False,
) -> dict[str, Any]:
    """Wording for the tool result and the ``warning`` event (Issue #741).

    One builder decides the text for the model and for the user, so the two
    surfaces can never disagree about whether an identical retry makes sense.
    """

    label = _action_label(remote_tool)
    if stage == "persist":
        what = "its approval request could not be saved"
        if attempts:
            what += f" after {attempts} attempt(s)"
        noun = "storage failure"
    else:
        what = "its approval grant could not be approved"
        noun = "failure"

    cause = detail
    if error_type and not detail.startswith(error_type):
        cause = f"{error_type}: {detail}"

    if repeated:
        tool_tail = (
            "retryable=false - this action already failed to persist earlier "
            "in this run, so an identical call will fail again: do not retry "
            "it; report the failure to the user."
        )
        warning_tail = (
            "This action already failed earlier in this run, so an identical "
            "call will fail again — do not retry it; report this to the user."
        )
    elif retryable:
        tool_tail = (
            f"retryable=true - this is a transient hub {noun}, not a "
            "permission decision: retry the identical call."
        )
        warning_tail = (
            "This is a transient hub error — the action can be retried."
        )
    else:
        tool_tail = (
            f"retryable=false - this is a deterministic hub error ({kind}), "
            "not a permission decision and not a transient failure: do not "
            "retry the identical call; report the failure to the user."
        )
        warning_tail = (
            f"This is a deterministic hub error ({kind}) — do not retry it; "
            "report this to the user."
        )

    return {
        "tool_result": (
            f"Error: approval_state_error - the {label} was not executed "
            f"because {what}. {tool_tail} Underlying error: {detail}"
        ),
        "message": (
            f"The {label} did not run: {what}, so the run skipped it. "
            f"{warning_tail} Cause: {cause}"
        ),
        "retryable": bool(retryable),
        "terminal": not retryable,
        "error_kind": kind,
        "error_type": error_type,
    }


def _record_warning(
    context: WorkspaceRunContext,
    *,
    stage: str,
    remote_tool: str,
    tool_call_id: str | None,
    detail: str,
    kind: str = KIND_UNKNOWN,
    retryable: bool = True,
    error_type: str | None = None,
    repeated: bool = False,
    attempts: int | None = None,
) -> dict[str, Any]:
    """Queue the ``warning`` SSE payload for a gate failure (Issues #721, #741).

    The payload carries the classification (``error_kind``, ``error_type``,
    ``retryable``, ``terminal``) and a ``message`` built from it, so the UI can
    show *why* a gated action did not run instead of always claiming a
    transient hub error.
    """

    copy = _approval_failure_copy(
        remote_tool=remote_tool,
        stage=stage,
        kind=kind,
        retryable=retryable,
        detail=detail,
        error_type=error_type,
        attempts=attempts,
        repeated=repeated,
    )
    payload = {
        "code": _WARNING_CODE_APPROVAL_STATE,
        "stage": stage,
        "tool": f"workspace_{remote_tool}",
        "tool_call_id": tool_call_id,
        "retryable": copy["retryable"],
        "terminal": copy["terminal"],
        "error_kind": copy["error_kind"],
        "error_type": copy["error_type"],
        "detail": detail,
        "message": copy["message"],
    }
    context.warnings.append(payload)
    return copy


async def _audit_failure(
    *,
    context: WorkspaceRunContext | None,
    connection: dict[str, Any],
    remote_tool: str,
    arguments: dict[str, Any],
    error_code: str,
    result: str = "failed",
    cancelled: bool = False,
    error_detail: str | None = None,
) -> None:
    if context is None:
        return
    if remote_tool in WRITE_TOOLS:
        content = arguments.get("content")
        digest = (
            hashlib.sha256(str(content).encode("utf-8")).hexdigest()
            if isinstance(content, str)
            else None
        )
        await workspace_audit.record_write(
            actor_user_id=context.user_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=context.run_id,
            connection=_context_for_audit(context, connection),
            path=arguments.get("path") or None,
            bytes_written=(
                len(str(content).encode("utf-8")) if isinstance(content, str) else None
            ),
            mode=arguments.get("mode") or None,
            sha256=digest,
            result=result,
            error_code=error_code,
            error_detail=error_detail,
            tool=f"workspace_{remote_tool}",
        )
        return
    await workspace_audit.record_command(
        actor_user_id=context.user_id,
        tenant_id=context.tenant_id,
        session_id=context.session_id,
        run_id=context.run_id,
        connection=_context_for_audit(context, connection),
        tool_name=f"workspace_{remote_tool}",
        remote_tool=remote_tool,
        command=arguments.get("command"),
        cwd=arguments.get("cwd"),
        result=result,
        error_code=error_code,
        cancelled=cancelled,
        error_detail=error_detail,
    )


async def _create_pending(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    function_tool: Any,
    remote_tool: str,
    arguments: dict[str, Any],
    error_data: dict[str, Any],
    request_id: str,
    tool_call_id: str,
    grant: str | None = None,
    access: str | None = None,
) -> dict[str, Any]:
    if error_data.get("kind") == "write" or remote_tool in WRITE_TOOLS:
        return await _create_pending_write(
            context=context,
            connection=connection,
            function_tool=function_tool,
            remote_tool=remote_tool,
            error_data=error_data,
            request_id=request_id,
            tool_call_id=tool_call_id,
            grant=grant,
            access=access,
        )
    findings = error_data.get("findings")
    policy = findings if isinstance(findings, list) else []
    if normalise_grant(grant) in (GRANT_WRITE, GRANT_FULL):
        policy = [*policy, {"rule": "delegation_grant", "match": str(grant)}]
    if access:
        policy = [*policy, {"rule": "session_access", "match": str(access)}]
    command_hash = error_data.get("command_hash")
    if not isinstance(command_hash, str) or not re.match(r"^[0-9a-f]{64}$", command_hash):
        raise ValueError("approval_required without a valid command hash")
    env = arguments.get("env")
    env_keys = sorted(str(key) for key in env.keys()) if isinstance(env, dict) else []
    command = str(arguments.get("command") or "")
    cwd = arguments.get("cwd")
    exact_arguments = {
        "command": command,
        "cwd": str(cwd) if cwd else "",
        "env": {str(key): str(value) for key, value in env.items()}
        if isinstance(env, dict)
        else {},
        "timeout_seconds": int(arguments.get("timeout_seconds") or 0),
    }

    from ..db.base import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        approval = await workspace_approvals.create_pending(
            db,
            request_id=request_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=str(context.run_id),
            user_id=context.user_id,
            connection=connection,
            tool_name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
            remote_tool=remote_tool,
            tool_call_id=tool_call_id,
            arguments=exact_arguments,
            command=command,
            cwd=str(cwd) if cwd else None,
            command_hash=command_hash,
            policy=policy,
            env_keys=env_keys,
            context_excerpt=context.user_message[:4000],
        )
    return workspace_approvals.display_payload(approval)


async def _create_pending_write(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    function_tool: Any,
    remote_tool: str,
    error_data: dict[str, Any],
    request_id: str,
    tool_call_id: str,
    grant: str | None = None,
    access: str | None = None,
) -> dict[str, Any]:
    """Persist a reviewed file change from the helper's plan metadata.

    No file content enters the hub: the helper keeps the exact plan and the
    hub stores the plan id/hashes plus the bounded diff preview.
    """

    plan_id = error_data.get("plan_id")
    plan_sha256 = error_data.get("plan_sha256")
    expected_sha256 = error_data.get("expected_sha256")
    command_hash = error_data.get("command_hash")
    if not isinstance(plan_id, str) or not re.match(r"^[0-9a-f]{32}$", plan_id):
        raise ValueError("review request without a valid plan id")
    for value in (plan_sha256, expected_sha256):
        if value is not None and not isinstance(value, str):
            raise ValueError("review request with an invalid hash")
        if value and not re.match(r"^[0-9a-f]{64}$", value):
            raise ValueError("review request with an invalid hash")
    if not isinstance(command_hash, str) or not re.match(r"^[0-9a-f]{64}$", command_hash):
        raise ValueError("review request without a valid command hash")
    computed = workspace_tokens.canonical_apply_plan_hash(
        plan_id,
        str(plan_sha256 or ""),
        str(expected_sha256 or ""),
    )
    if computed != command_hash:
        raise ValueError("review request hash does not match its plan")

    path = str(error_data.get("path") or "")
    operation = str(error_data.get("operation") or "update")
    additions = int(error_data.get("additions") or 0)
    deletions = int(error_data.get("deletions") or 0)
    diff = error_data.get("diff")
    diff_text = str(diff) if isinstance(diff, str) else None
    command = f"{remote_tool} {path} (+{additions}/-{deletions})"
    exact_arguments = {
        "plan_id": plan_id,
        "path": path,
        "operation": operation,
        "plan_sha256": str(plan_sha256 or ""),
        "expected_sha256": str(expected_sha256 or ""),
    }
    policy = [
        {
            "rule": "review_mode",
            "match": str(error_data.get("review_mode") or "destructive"),
        }
    ]
    if normalise_grant(grant) in (GRANT_WRITE, GRANT_FULL):
        policy = [*policy, {"rule": "delegation_grant", "match": str(grant)}]
    if access:
        policy = [*policy, {"rule": "session_access", "match": str(access)}]

    from ..db.base import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        approval = await workspace_approvals.create_pending(
            db,
            request_id=request_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=str(context.run_id),
            user_id=context.user_id,
            connection=connection,
            tool_name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
            remote_tool=remote_tool,
            tool_call_id=tool_call_id,
            arguments=exact_arguments,
            command=command,
            cwd=None,
            command_hash=computed,
            policy=policy,
            env_keys=[],
            context_excerpt=context.user_message[:4000],
            plan_id=plan_id,
            plan_sha256=str(plan_sha256 or ""),
            expected_sha256=str(expected_sha256 or ""),
            path=path,
            operation=operation,
            diff_text=diff_text,
            diff_truncated=bool(error_data.get("diff_truncated")),
            additions=additions,
            deletions=deletions,
        )
    return workspace_approvals.display_payload(approval)


class ApprovalPersistenceError(RuntimeError):
    """The pending approval row could not be created or recovered.

    Issue #741 — carries the underlying exception so the failure can be
    classified (deterministic vs transient) and named in the warning.
    """

    def __init__(
        self,
        detail: str,
        attempts: int,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.attempts = attempts
        self.cause = cause


async def _existing_pending_payload(
    *,
    request_id: str,
    context: WorkspaceRunContext,
    remote_tool: str,
) -> dict[str, Any] | None:
    """Return the display payload when the row already landed (Issue #721)."""

    from ..db.base import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            approval = await workspace_approvals.get_by_request_id(db, request_id)
    except Exception:  # noqa: BLE001 - the probe must not mask the insert cause
        logger.debug(
            "Approval idempotency probe failed for %s", request_id, exc_info=True
        )
        return None
    if approval is None:
        return None
    # A hit must be the gate's own row, never a stranger's with the same id.
    if (str(approval.tenant_id), str(approval.session_id)) != (
        context.tenant_id,
        context.session_id,
    ) or str(approval.remote_tool) != remote_tool:
        return None
    return workspace_approvals.display_payload(approval)


async def _persist_pending(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    function_tool: Any,
    remote_tool: str,
    arguments: dict[str, Any],
    error_data: dict[str, Any],
    request_id: str,
    tool_call_id: str,
    grant: str | None = None,
    access: str | None = None,
) -> dict[str, Any]:
    """Create the pending approval row with one bounded retry (Issue #721).

    A retry reuses the same ``request_id`` (the row primary key), so a first
    attempt that actually committed surfaces as an error here and is recovered
    by the idempotency probe instead of failing the call.
    """

    for attempt in (1, 2):
        try:
            return await _create_pending(
                context=context,
                connection=connection,
                function_tool=function_tool,
                remote_tool=remote_tool,
                arguments=arguments,
                error_data=error_data,
                request_id=request_id,
                tool_call_id=tool_call_id,
                grant=grant,
                access=access,
            )
        except ValueError:
            # The gate's own validation (bad plan id/hash): never retried.
            raise
        except Exception as exc:  # noqa: BLE001 - retried once, then named
            recovered = await _existing_pending_payload(
                request_id=request_id, context=context, remote_tool=remote_tool
            )
            if recovered is not None:
                logger.warning(
                    "Approval %s persisted despite an error (%s); reusing the row",
                    request_id,
                    type(exc).__name__,
                )
                return recovered
            if attempt == 1:
                logger.warning(
                    "Retrying the workspace approval insert after %s "
                    "(session=%s run=%s tool=%s)",
                    _exception_detail(exc),
                    context.session_id,
                    context.run_id,
                    remote_tool,
                    exc_info=True,
                )
                await asyncio.sleep(_PENDING_RETRY_DELAY_S)
                continue
            raise ApprovalPersistenceError(
                _exception_detail(exc), attempts=2, cause=exc
            ) from exc


async def _pending_persist_failed(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    remote_tool: str,
    arguments: dict[str, Any],
    tool_call_id: str | None,
    exc: BaseException,
    detail: str,
    attempts: int,
    action_key: str | None = None,
) -> str:
    """Audit, warn and format a pending-approval persistence failure.

    Issue #741 — the failure is classified first, so the tool result and the
    ``warning`` event say whether an identical retry can work, name the
    exception class and carry the real cause.  A second failure for the same
    action in one run is terminal: the model is told not to retry.
    """

    cause = (
        getattr(exc, "cause", None)
        or getattr(exc, "__cause__", None)
        or exc
    )
    kind, retryable = _classify_persist_error(cause)
    repeated = False
    if action_key:
        repeated = _note_approval_failure(context, action_key)
        if repeated:
            retryable = False

    await _audit_failure(
        context=context,
        connection=connection,
        remote_tool=remote_tool,
        arguments=arguments,
        error_code="approval_state_error",
        result="failed",
        error_detail=detail,
    )
    copy = _record_warning(
        context,
        stage="persist",
        remote_tool=remote_tool,
        tool_call_id=tool_call_id,
        detail=detail,
        kind=kind,
        retryable=retryable,
        error_type=type(cause).__name__,
        repeated=repeated,
        attempts=attempts,
    )
    logger.error(
        "Failed to persist workspace approval request after %d attempt(s) "
        "(session=%s run=%s tool=%s kind=%s retryable=%s repeated=%s): %s",
        attempts,
        context.session_id,
        context.run_id,
        remote_tool,
        kind,
        copy["retryable"],
        repeated,
        detail,
        exc_info=getattr(exc, "__cause__", None) or exc,
    )
    return copy["tool_result"]


async def _mark_failed(request_id: str, error_code: str) -> None:
    """Best-effort: settle an approval row that could not be approved."""

    from ..db.base import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            await workspace_approvals.mark_failed(
                db, request_id=request_id, error_code=error_code
            )
    except Exception:
        logger.debug(
            "Failed to mark approval %s failed", request_id, exc_info=True
        )


async def _approve_as_grant(
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    request_id: str,
) -> dict[str, Any]:
    """Approve a pending row as the session user under the delegation grant.

    Mirrors the human approve endpoint (API chat.py): load the connection and
    actor, mint a single-use token bound to this run and command hash, mark
    the row approved and return the resume grant the execution core consumes.
    """

    from ..db.base import AsyncSessionLocal
    from ..db.orm.users import User as UserORM
    from ..db.orm.workspace_connections import WorkspaceConnection

    async with AsyncSessionLocal() as db:
        workspace_connection = await db.get(
            WorkspaceConnection, connection.get("id")
        )
        if workspace_connection is None:
            raise LookupError("workspace connection not found")
        user = await db.get(UserORM, context.user_id)
        if user is None:
            raise LookupError("approval actor not found")
        approval = await workspace_approvals.get_by_request_id(db, request_id)
        if approval is None:
            raise LookupError("approval request not found")
        private_key, _public = await workspace_tokens.get_or_create_approval_keypair(
            workspace_connection
        )
        try:
            approval_arguments = json.loads(approval.arguments_encrypted or "{}")
        except (TypeError, ValueError):
            raise ValueError("the approval request arguments are unreadable")
        minted = workspace_tokens.mint_approval_token(
            workspace_connection,
            private_key=private_key,
            run_id=str(context.run_id),
            tool="apply_plan" if approval.plan_id else approval.remote_tool,
            args=approval_arguments,
            command_hash=approval.command_hash,
        )
        decided = await workspace_approvals.approve(
            db,
            request_id=request_id,
            user=user,
            resume_run_id=str(context.run_id),
            token_id=minted.token_id,
            token_expires_at=minted.expires_at,
        )
        grant = workspace_approvals.to_resume_grant(decided, token=minted.token)
        if "access" in connection or "workspace_path" in connection:
            grant["connection"] = {
                **(grant.get("connection") or {}),
                "access": connection.get("access"),
                "workspace_path": connection.get("workspace_path"),
            }
        return grant


async def _auto_approve_granted(
    *,
    context: WorkspaceRunContext,
    connection: dict[str, Any],
    container: Any,
    function_tool: Any,
    remote_tool: str,
    arguments: dict[str, Any],
    error_data: dict[str, Any],
    access: str | None = None,
    grant: str | None = None,
    policy_rule: str = "delegation_grant",
) -> str:
    """Resolve a covered approval requirement for a delegated child run.

    Issue #706 — the persona's standing grant replaces the pause: the hub
    records a pending request, approves it as the session user, mints a
    single-use token bound to this run and executes the action exactly once
    through the same core as a human-approved resume.  Any failure becomes a
    named tool result for the child; it never raises into the child stream.

    Issue #711 — the same path resolves an approval for a session whose own
    access level is ``workspace`` or ``full``; *access* labels the approval
    row's policy so the audit trail shows which authority authorised it.
    """

    if not context.run_id or not context.user_id:
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="approval_unavailable",
            result="unavailable",
        )
        return (
            "Error: approval_unavailable - the delegated workspace action was "
            "refused because this run has no auditable run/actor."
        )
    if container is None:
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="workspace_unavailable",
            result="failed",
        )
        return (
            "Error: workspace_unavailable - the delegated workspace action was "
            "refused because the workspace connection is unavailable."
        )

    request_id = str(uuid.uuid4())
    tool_call_id = "phub" + request_id.replace("-", "")
    effective_grant = grant if grant is not None else context.grant
    pending_grant = (
        None if policy_rule == "session_access" else effective_grant
    )
    pending_access = (
        access or context.access if policy_rule == "session_access" else None
    )
    try:
        async with context.lock:
            await _persist_pending(
                context=context,
                connection=connection,
                function_tool=function_tool,
                remote_tool=remote_tool,
                arguments=arguments,
                error_data=error_data,
                request_id=request_id,
                tool_call_id=tool_call_id,
                grant=pending_grant,
                access=pending_access,
            )
    except ValueError as exc:
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="approval_state_invalid",
            result="failed",
            error_detail=str(exc),
        )
        return (
            f"Error: approval_state_invalid - the {_action_label(remote_tool)} "
            "was not executed because its approval request was invalid."
        )
    except ApprovalPersistenceError as exc:
        return await _pending_persist_failed(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            tool_call_id=tool_call_id,
            exc=exc,
            detail=exc.detail,
            attempts=exc.attempts,
            action_key=_action_fingerprint(remote_tool, arguments, error_data),
        )
    except Exception as exc:  # noqa: BLE001 - defensive: same named failure
        return await _pending_persist_failed(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            tool_call_id=tool_call_id,
            exc=exc,
            detail=_exception_detail(exc),
            attempts=1,
            action_key=_action_fingerprint(remote_tool, arguments, error_data),
        )

    try:
        grant = await _approve_as_grant(context, connection, request_id)
    except Exception as exc:  # noqa: BLE001 - named tool result for the model
        detail = _exception_detail(exc)
        kind, retryable = _classify_persist_error(exc)
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="approval_state_error",
            result="failed",
            error_detail=detail,
        )
        copy = _record_warning(
            context,
            stage="approve",
            remote_tool=remote_tool,
            tool_call_id=tool_call_id,
            detail=detail,
            kind=kind,
            retryable=retryable,
            error_type=type(exc).__name__,
        )
        logger.error(
            "Failed to auto-approve workspace action "
            "(session=%s run=%s tool=%s kind=%s retryable=%s): %s",
            context.session_id,
            context.run_id,
            remote_tool,
            kind,
            copy["retryable"],
            detail,
            exc_info=exc,
        )
        await _mark_failed(request_id, "approval_state_error")
        return copy["tool_result"]

    result_text, _outcome = await _execute_grant(
        grant, mcp_tool=container, cap_chars=None
    )
    return result_text


async def _invoke(
    *,
    original: Any,
    function_tool: Any,
    connection: dict[str, Any],
    remote_tool: str,
    container: Any = None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    context = current_context()
    call_context = kwargs.get("ctx")
    arguments = dict(getattr(call_context, "arguments", None) or {})
    # Never let a model-supplied approval token reach the helper.
    arguments.pop("approval_token", None)
    kwargs.pop("approval_token", None)

    # The original MCP callable is invoked with the unmodified kwargs; the
    # validated arguments are already there and ctx is passed through.
    async def _call():
        return await original(*args, **kwargs)

    if remote_tool not in EXEC_TOOLS and remote_tool not in WRITE_TOOLS:
        return await _call()

    # Issue #711 — the helper was launched with the effective level (the
    # session's choice after the connection ceiling).  A read-only session
    # never sends a file mutation to the helper: it is refused here and
    # audited as unavailable, so no approval card can appear.
    access = _effective_connection_access(connection, context)
    if (
        context is not None
        and access == SESSION_ACCESS_READ_ONLY
        and remote_tool in WRITE_TOOLS
    ):
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="session_read_only",
            result="unavailable",
        )
        logger.warning(
            "Refusing file mutation in a read-only session "
            "(session=%s run=%s tool=%s)",
            context.session_id,
            context.run_id,
            remote_tool,
        )
        return "Error: session_read_only - this session is read-only."

    started = time.monotonic()
    try:
        result = await _call()
    except asyncio.CancelledError:
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code="cancelled",
            result="cancelled",
            cancelled=True,
        )
        raise
    except ToolExecutionException as exc:
        parsed = _parse_helper_error(exc)
        if parsed is not None and parsed[0] == "approval_required":
            logger.info(
                "Helper requires approval (session=%s run=%s tool=%s)",
                (context.session_id if context else "?"),
                (context.run_id if context else None),
                remote_tool,
            )
            if context is not None and grant_covers(remote_tool, context.grant):
                return await _auto_approve_granted(
                    context=context,
                    connection=connection,
                    container=container,
                    function_tool=function_tool,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_data=parsed[2],
                )
            if (
                context is not None
                and normalise_grant(context.grant) != GRANT_OFF
                and not grant_covers(remote_tool, context.grant)
            ):
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_outside_grant",
                    result="unavailable",
                )
                logger.warning(
                    "Refusing delegated workspace action outside grant "
                    "(session=%s run=%s tool=%s grant=%s)",
                    context.session_id,
                    context.run_id,
                    remote_tool,
                    context.grant,
                )
                return (
                    "Error: approval_outside_grant - the delegated agent's "
                    "workspace grant does not allow this tool."
                )
            # Issue #711 — a read-only session answers any remaining
            # approval_required refusal itself and never pauses.  Shell writes
            # are already refused by the kernel; file mutations were refused
            # before the helper was called.
            if context is not None and access == SESSION_ACCESS_READ_ONLY:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="session_read_only",
                    result="unavailable",
                )
                logger.warning(
                    "Refusing approval-gated action in a read-only session "
                    "(session=%s run=%s tool=%s)",
                    context.session_id,
                    context.run_id,
                    remote_tool,
                )
                return "Error: session_read_only - this session is read-only."
            # Issue #711 / #778 — a session that chose workspace-write or full
            # access resolves the approval without a human pause, in chat,
            # autopilot and workflow runs alike.  This reuses the delegated-
            # grant path: a real approval row is created, approved as the
            # session user, a single-use token is minted and the action
            # executes exactly once, audited under the session user.
            #
            # Issue #778 — the decision is the session's *unattended*
            # authority (`access_covers_tools`), NOT `pauses_allowed`: a
            # non-pausable run (Goal/autopilot, workflow) was the one case in
            # which the parent was refused while its delegated child — which
            # runs under `resolve_child_grant` = `unattended_grant(access)` —
            # auto-approved the same action.  Parent and child now read the
            # same authority table; an `ask` session still pauses when it can
            # and is refused when it cannot, and its child is refused too.
            if context is not None and access_covers_tools(access):
                return await _auto_approve_granted(
                    context=context,
                    connection=connection,
                    container=container,
                    function_tool=function_tool,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_data=parsed[2],
                    access=access,
                    grant=GRANT_FULL,
                    policy_rule="session_access",
                )
            if context is None or not context.run_id or context.is_temporary or not context.pauses_allowed:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_unavailable",
                    result="unavailable",
                )
                logger.warning(
                    "Refusing destructive workspace command without a pausable "
                    "run context (session=%s run=%s tool=%s)",
                    (context.session_id if context else "?"),
                    (context.run_id if context else None),
                    remote_tool,
                )
                return (
                    "Error: approval_unavailable - the workspace command was "
                    "refused because this run cannot pause for approval."
                )
            if not context.user_id:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_unavailable",
                    result="unavailable",
                )
                return (
                    "Error: approval_unavailable - the workspace command was "
                    "refused because the run has no audit actor."
                )

            request_id = str(uuid.uuid4())
            tool_call_id = "phub" + request_id.replace("-", "")
            try:
                async with context.lock:
                    if context.pending is not None:
                        await _audit_failure(
                            context=context,
                            connection=connection,
                            remote_tool=remote_tool,
                            arguments=arguments,
                            error_code="approval_batch_unsupported",
                            result="unavailable",
                        )
                        logger.warning(
                            "Refusing a second destructive workspace command in "
                            "one batch (session=%s run=%s)",
                            context.session_id,
                            context.run_id,
                        )
                        return (
                            "Error: approval_batch_unsupported - only one "
                            "approval-gated command may run per tool batch."
                        )
                    display = await _persist_pending(
                        context=context,
                        connection=connection,
                        function_tool=function_tool,
                        remote_tool=remote_tool,
                        arguments=arguments,
                        error_data=parsed[2],
                        request_id=request_id,
                        tool_call_id=tool_call_id,
                    )
                    context.pending = {**display, "tool_call_id": tool_call_id}
            except ValueError as exc:
                await _audit_failure(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    error_code="approval_state_invalid",
                    result="failed",
                    error_detail=str(exc),
                )
                logger.warning(
                    "Workspace approval request rejected (session=%s run=%s tool=%s)",
                    context.session_id,
                    context.run_id,
                    remote_tool,
                )
                return (
                    f"Error: approval_state_invalid - the {_action_label(remote_tool)} "
                    "was not executed because its approval request was invalid."
                )
            except ApprovalPersistenceError as exc:
                # The approval row is the durable proof the user can decide
                # on.  Never turn a persistence failure into a silent generic
                # "Function failed": audit it, warn the user, and tell the
                # model whether a retry can work (Issues #721, #741).
                return await _pending_persist_failed(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    tool_call_id=tool_call_id,
                    exc=exc,
                    detail=exc.detail,
                    attempts=exc.attempts,
                    action_key=_action_fingerprint(
                        remote_tool, arguments, parsed[2]
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - defensive: same named failure
                return await _pending_persist_failed(
                    context=context,
                    connection=connection,
                    remote_tool=remote_tool,
                    arguments=arguments,
                    tool_call_id=tool_call_id,
                    exc=exc,
                    detail=_exception_detail(exc),
                    attempts=1,
                    action_key=_action_fingerprint(
                        remote_tool, arguments, parsed[2]
                    ),
                )

            if remote_tool in WRITE_TOOLS:
                # Never duplicate the proposed file body into the approval
                # event; the UI gets the bounded diff from the row instead.
                display_arguments = {
                    "path": arguments.get("path"),
                    "operation": parsed[2].get("operation"),
                    "additions": parsed[2].get("additions"),
                    "deletions": parsed[2].get("deletions"),
                }
            else:
                display_arguments = _display_arguments(arguments)
            function_call = Content.from_function_call(
                call_id=tool_call_id,
                name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
                arguments=display_arguments,
            )
            approval_content = Content.from_function_approval_request(
                id=request_id,
                function_call=function_call,
                additional_properties={_APPROVAL_STATE_KEY: request_id},
            )
            raise UserInputRequiredException(
                [approval_content],
                message="The command requires user approval before it can run.",
            ) from exc

        code = parsed[0] if parsed is not None else "tool_error"
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code=code,
            result=(
                "cancelled"
                if code == "cancelled"
                else "stale"
                if code == "stale_patch"
                else "failed"
            ),
            cancelled=code == "cancelled",
        )
        raise
    except Exception as exc:  # noqa: BLE001 - audit then preserve the error
        await _audit_failure(
            context=context,
            connection=connection,
            remote_tool=remote_tool,
            arguments=arguments,
            error_code=type(exc).__name__,
            result="failed",
        )
        raise

    text = _result_text(result)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if remote_tool in WRITE_TOOLS:
        metadata = _header_metadata(remote_tool, text)
        content = arguments.get("content")
        fallback_bytes = (
            len(str(content).encode("utf-8"))
            if remote_tool == "write_file" and isinstance(content, str)
            else None
        )
        fallback_sha = (
            hashlib.sha256(str(content).encode("utf-8")).hexdigest()
            if remote_tool == "write_file" and isinstance(content, str)
            else None
        )
        if context is not None:
            await workspace_audit.record_write(
                actor_user_id=context.user_id,
                tenant_id=context.tenant_id,
                session_id=context.session_id,
                run_id=context.run_id,
                connection=_context_for_audit(context, connection),
                path=metadata.get("path") or arguments.get("path") or None,
                bytes_written=metadata.get("bytes_written", fallback_bytes),
                mode=metadata.get("mode") or arguments.get("mode") or None,
                sha256=metadata.get("after_sha256") or fallback_sha,
                result="executed",
                tool=f"workspace_{remote_tool}",
                operation=metadata.get("operation"),
                before_sha256=metadata.get("before_sha256"),
                after_sha256=metadata.get("after_sha256") or fallback_sha,
                additions=metadata.get("additions"),
                deletions=metadata.get("deletions"),
            )
        return result

    metadata = _header_metadata(remote_tool, text)
    if context is not None:
        await workspace_audit.record_command(
            actor_user_id=context.user_id,
            tenant_id=context.tenant_id,
            session_id=context.session_id,
            run_id=context.run_id,
            connection=_context_for_audit(context, connection),
            tool_name=str(getattr(function_tool, "name", f"workspace_{remote_tool}")),
            remote_tool=remote_tool,
            command=arguments.get("command"),
            cwd=arguments.get("cwd"),
            result="started" if remote_tool == "run_start" else "executed",
            exit_code=metadata.get("exit_code"),
            duration_ms=metadata.get("duration_ms", elapsed_ms),
            output_bytes=metadata.get("output_bytes"),
            truncated=bool(metadata.get("truncated")),
        )
    return result


# ---------------------------------------------------------------------------
# Resume
# ---------------------------------------------------------------------------


def _resume_instruction(grant: dict[str, Any], outcome: str) -> str:
    excerpt = (grant.get("context_excerpt") or "").strip()
    command = grant.get("command") or ""
    remote_tool = grant.get("remote_tool") or "exec"
    prefix = (
        f"Original user request (excerpt):\n{excerpt}\n\n"
        if excerpt
        else ""
    )
    path = grant.get("path") or "the file"
    operation = grant.get("operation") or "change"
    if grant.get("plan_id"):
        if outcome == "executed":
            return (
                f"{prefix}The user approved the pending file {operation} for "
                f"`{path}` and it has already been applied.\n\n"
                "Use the tool result below to continue the task. Do not repeat "
                "the change; it is already on disk."
            )
        return (
            f"{prefix}The user approved the pending file {operation} for "
            f"`{path}`, but it could not be applied safely.\n\n"
            "The file may have changed after review. Re-read it, then propose "
            "the change again; do not force a stale write."
        )
    if outcome == "executed":
        return (
            f"{prefix}The user approved the pending `{remote_tool}` command and it "
            f"has already been executed:\n\n{command}\n\n"
            "Use the tool result below to continue the task. Do not repeat the "
            "command; it already ran."
        )
    return (
        f"{prefix}The user approved the pending `{remote_tool}` command, but it "
        f"could not be executed:\n\n{command}\n\n"
        "Explain the failure to the user. Do not retry the command without a new "
        "approval."
    )


async def _execute_grant(
    grant: dict[str, Any],
    *,
    mcp_tool: Any,
    cap_chars: int | None,
) -> tuple[str, str]:
    """Execute one approved or grant-resolved action once and record it.

    Returns ``(result_text, outcome)`` where ``outcome`` is ``"executed"`` or
    ``"failed"``.  Never raises for a command failure: the model receives the
    named error as a tool result so it can explain it.  Issue #706 — shared
    by the parent's human-approved resume and the delegated child's
    grant-resolved execution so both audit and settle the row identically.
    """

    from ..db.base import AsyncSessionLocal

    connection = grant.get("connection") or {}
    remote_tool = grant.get("remote_tool") or "exec"
    resume_tool = grant.get("resume_tool") or remote_tool
    is_write = remote_tool in WRITE_TOOLS
    tool_name = grant.get("tool_name") or f"workspace_{remote_tool}"
    arguments = dict(grant.get("arguments") or {})
    token = grant.get("token") or ""
    approved_by = grant.get("approved_by") or {}

    result_text = ""
    outcome = "failed"
    error_code: str | None = None
    exit_code: int | None = None
    duration_ms: int | None = None
    output_bytes: int | None = None
    truncated = False
    after_sha: str | None = None
    started = time.monotonic()

    if mcp_tool is None:
        error_code = "workspace_unavailable"
        result_text = (
            "Error: the workspace connection is no longer available; the "
            "approved command was not executed."
        )
    else:
        try:
            if resume_tool == "apply_plan":
                call_args = {
                    "plan_id": grant.get("plan_id"),
                    "plan_sha256": grant.get("plan_sha256"),
                    "expected_sha256": grant.get("expected_sha256"),
                    "approval_token": token,
                }
            else:
                call_args = {**arguments, "approval_token": token}
            raw = await mcp_tool.call_tool(resume_tool, **call_args)
            result_text = _result_text(raw)
            elapsed = int((time.monotonic() - started) * 1000)
            metadata = _header_metadata(resume_tool, result_text)
            if is_write:
                apply_meta = _header_metadata("apply_plan", result_text)
                output_bytes = None
                truncated = False
                duration_ms = elapsed
                after_sha = apply_meta.get("after_sha256")
            else:
                exit_code = metadata.get("exit_code")
                duration_ms = metadata.get("duration_ms", elapsed)
                output_bytes = metadata.get("output_bytes")
                truncated = bool(metadata.get("truncated"))
                after_sha = None
            outcome = "executed"
        except ToolExecutionException as exc:
            parsed = _parse_helper_error(exc)
            code = parsed[0] if parsed is not None else "tool_error"
            error_code = code
            # Issue #779 — the fabricated function-result pair carries the
            # named refusal in the gate's own error grammar (the resume
            # instruction above already explains that the command did not run).
            result_text = helper_error_text(exc)
        except Exception as exc:  # noqa: BLE001 - resume must continue
            error_code = type(exc).__name__
            result_text = (
                "Error: the approved command could not be executed "
                f"({error_code})."
            )
            logger.warning(
                "Approved workspace command failed on resume (request=%s)",
                grant.get("request_id"),
                exc_info=True,
            )

    # Cap what enters the model context; never cap the audit.  A delegated
    # child's result is capped by the outer MCP output wrapper instead.
    if cap_chars is not None:
        try:
            from .runner import _normalise_tool_result

            result_text = _normalise_tool_result(
                result_text, max_chars=max(cap_chars, 1000)
            )
        except Exception:  # pragma: no cover - defensive
            pass

    audit_result = outcome if outcome == "executed" else "failed"
    if is_write:
        if error_code == "stale_patch":
            audit_result = "stale"
        elif str(error_code or "").startswith("approval_token_"):
            audit_result = "token_rejected"
    elif audit_result == "executed" and remote_tool == "run_start":
        audit_result = "started"
    elif audit_result not in ("executed", "started") and str(error_code or "").startswith(
        "approval_token_"
    ):
        audit_result = "token_rejected"

    async with AsyncSessionLocal() as db:
        if is_write:
            await workspace_audit.record_write(
                actor_user_id=approved_by.get("user_id"),
                tenant_id=grant.get("tenant_id"),
                session_id=grant.get("session_id"),
                run_id=grant.get("resume_run_id"),
                connection=connection,
                path=grant.get("path"),
                bytes_written=None,
                mode=None,
                sha256=after_sha,
                result=audit_result,
                error_code=error_code,
                tool=tool_name,
                operation=grant.get("operation"),
                before_sha256=grant.get("expected_sha256"),
                after_sha256=after_sha,
                additions=grant.get("additions"),
                deletions=grant.get("deletions"),
                approved_by_user_id=approved_by.get("user_id"),
                approved_by_email=approved_by.get("email"),
                approved_by_name=approved_by.get("name"),
                approval_id=grant.get("request_id"),
                token_id=grant.get("token_id"),
            )
        else:
            await workspace_audit.record_command(
                actor_user_id=approved_by.get("user_id"),
                tenant_id=grant.get("tenant_id"),
                session_id=grant.get("session_id"),
                run_id=grant.get("resume_run_id"),
                connection=connection,
                tool_name=tool_name,
                remote_tool=remote_tool,
                command=grant.get("command"),
                cwd=grant.get("cwd"),
                result=audit_result,
                exit_code=exit_code,
                duration_ms=duration_ms,
                output_bytes=output_bytes,
                truncated=truncated,
                error_code=error_code,
                approved_by_user_id=approved_by.get("user_id"),
                approved_by_email=approved_by.get("email"),
                approved_by_name=approved_by.get("name"),
                approval_id=grant.get("request_id"),
                token_id=grant.get("token_id"),
            )
        if outcome == "executed":
            await workspace_approvals.mark_consumed(
                db, request_id=grant.get("request_id")
            )
        else:
            await workspace_approvals.mark_failed(
                db,
                request_id=grant.get("request_id"),
                error_code=error_code or "resume_failed",
            )

    return result_text, outcome


async def prepare_resume(
    grant: dict[str, Any],
    *,
    active_tool_callables: list,
    cap_chars: int,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Execute the approved command once and build the resume messages/events.

    Returns ``(messages, events)``.  Never raises for a command failure: the
    model receives the named error as a tool result so it can explain it.
    """

    from agent_framework import Message

    connection = grant.get("connection") or {}
    connection_id = connection.get("id")
    remote_tool = grant.get("remote_tool") or "exec"
    is_write = remote_tool in WRITE_TOOLS
    tool_name = grant.get("tool_name") or f"workspace_{remote_tool}"
    tool_call_id = grant.get("tool_call_id") or "phubresume"
    arguments = dict(grant.get("arguments") or {})
    display_args = (
        {
            "path": grant.get("path"),
            "operation": grant.get("operation"),
        }
        if is_write
        else _display_arguments(arguments)
    )

    mcp_tool = None
    for candidate in active_tool_callables or []:
        if getattr(candidate, "_phub_workspace_connection_id", None) == connection_id:
            mcp_tool = candidate
            break

    result_text, outcome = await _execute_grant(
        grant, mcp_tool=mcp_tool, cap_chars=cap_chars
    )
    instruction = _resume_instruction(
        grant, "executed" if outcome == "executed" else "failed"
    )
    messages = [
        Message("user", [instruction]),
        Message(
            "assistant",
            [
                Content.from_function_call(
                    call_id=tool_call_id,
                    name=tool_name,
                    arguments=display_args,
                )
            ],
        ),
        Message(
            "tool",
            [
                Content.from_function_result(
                    call_id=tool_call_id,
                    result=result_text,
                )
            ],
        ),
    ]
    events = [
        {
            "event": "tool_start",
            "data": json.dumps(
                {
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "arguments": display_args,
                }
            ),
        },
        {
            "event": "tool_result",
            "data": json.dumps(
                {
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "success": outcome == "executed",
                    "result_summary": (
                        "Change applied."
                        if is_write and outcome == "executed"
                        else "Change failed."
                        if is_write
                        else "Command executed."
                        if outcome == "executed"
                        else "Command failed."
                    ),
                    "output": result_text,
                }
            ),
        },
    ]
    return messages, events
