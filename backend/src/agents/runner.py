# =============================================================================
# PH Agent Hub — Agent Runner
# =============================================================================
# Per-request MAF agent assembly and execution.
#
# Primary entry points:
#   ``run_agent()``        — non-streaming (Phase 6)
#   ``run_agent_stream()`` — SSE streaming (Phase 7)
#
# Resolution chain (model):
#   session.selected_model_id → user.default_model_id
#   → skill.default_model_id → first accessible enabled model → ValidationError
#
# System prompt construction:
#   template.system_prompt + memory injection
# =============================================================================

import asyncio
import hashlib
import inspect
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator
from textwrap import dedent as _dedent

from sqlalchemy import func, select
from sqlalchemy.exc import DatabaseError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_framework import (
    CharacterEstimatorTokenizer,
    TokenBudgetComposedStrategy,
    ToolResultCompactionStrategy,
)

from ..core.build_info import get_app_version
from ..core.config import settings
from ..core.exceptions import (
    ContextWindowExceededError,
    NotFoundError,
    ValidationError,
)
from ..core.tool_types import (
    CREDENTIAL_TOOL_TYPES,
    PERSONAL_ACCOUNT_TOOL_TYPES,
)
from .budget import RunBudget, budget_from_settings, resolve_run_budget
from .context_budget import (
    MIN_HISTORY_BUDGET_TOKENS,
    SUMMARIZE_THRESHOLD,
    PromptBudget,
    clip_text_to_tokens,
    compaction_token_budget,
    estimate_tokens_conservative,
    is_context_length_error,
    plan_batches,
    prompt_budget_for,
)
from .subagent_bus import SubagentBus, register_bus, remove_bus
from . import vision as _vision
from .vision import VISION_IMAGE_TOKENS
from . import workspace_gate
from .usage_buckets import usage_buckets
from .deepseek_patch import contains_dsml, strip_dsml_markers
from .subagent_events import (
    accumulate_subagent_event,
    get_payload_for_call,
    new_state as new_subagent_state,
)
from .turn_input import TurnInputPreservingCompaction, user_message_digest
from ..core.redis import (
    append_temp_message,
    check_stream_cancel,
    clear_live_usage,
    clear_stream_cancel,
    get_temp_messages,
    get_temp_session,
    replace_temp_messages,
    set_live_usage,
    store_follow_up_questions,
)
from ..db.orm.messages import Message
from ..db.orm.models import Model
from ..db.orm.sessions import Session, SessionActiveTool
from ..db.orm.skills import Skill, SkillAllowedTool
from ..db.orm.templates import Template
from ..db.orm.tools import Tool
from ..db.orm.users import User
from ..models.base import get_chat_client
from ..services.usage_service import write_usage_log
from ..services.balance_service import check_balance_or_raise, deduct_usage

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helper: strip read-only tools from a goal-based skill
# ---------------------------------------------------------------------------

_WRITE_TOOL_PREFIXES = (
    "create_", "update_", "delete_", "save_", "send_",
    "insert_", "submit_", "write_", "upload_", "remove_",
    "edit_", "modify_", "add_", "set_", "put_", "post_",
)
# Tools that survive the read_only strip even though their name looks like a
# write.  ``list_memory`` is a read.  ``propose_schedule`` / ``confirm_schedule``
# drive the scheduling confirmation flow and do not mutate tenant data.
#
# ``save_memory`` / ``delete_memory`` are deliberately NOT exempt (Issue #569):
# a read-only agent must not mutate the user's persistent memory either.  The
# memory guidance block that tells the model to call them is suppressed in
# ``_build_system_prompt`` (``memory_writes_allowed=False``) so the prompt never
# advertises a tool that has been stripped.
_EXEMPT_TOOLS = frozenset({
    "propose_schedule", "confirm_schedule", "list_memory",
})


def _strip_read_only_write_tools(
    tools: list,
    *,
    skill_title: str = "",
    reason: str = "",
) -> list:
    """Return a copy of *tools* with write-capable tools removed.

    Two callers need this filter: a goal-based skill carrying the
    ``read_only`` constraint (Issue #448), and **plan mode** on a single
    message (Issue #762) — a plan must not touch anything, so the pool is
    reduced rather than merely instructed.  This helper removes tools whose
    ``name`` starts with a write prefix, while preserving the
    read/scheduling tools listed in ``_EXEMPT_TOOLS`` (memory writes are
    *not* exempt).

    *reason* overrides the log label (plan mode is not a skill).
    """
    before = len(tools)
    filtered = [
        t for t in tools
        if not hasattr(t, "name")
        or not t.name.lower().startswith(_WRITE_TOOL_PREFIXES)
        or t.name in _EXEMPT_TOOLS
    ]
    removed = before - len(filtered)
    if removed:
        label = reason or f"goal_based skill '{skill_title}'"
        logger.info(
            "read_only filter (%s) removed %d write tool(s)",
            label, removed,
        )
    return filtered


#: The only workspace helper tools a plan-mode run may keep (Issue #762).
#: Everything else in the container can change something: ``exec`` and
#: ``run_start`` run a shell, ``write_file`` / ``edit_file`` / ``delete_file``
#: mutate files, ``run_cancel`` kills a run and ``state_reset`` resets the
#: helper's working directory.  An **allowlist** on purpose — a tool the helper
#: adds later stays out of plan mode until it is listed here.
_PLAN_MODE_WORKSPACE_TOOLS = frozenset({
    "read_file", "search", "git_status", "git_diff", "run_output",
})


def _restrict_workspace_tools_for_plan_mode(tools: list) -> list:
    """Keep only the read helpers of every workspace MCP container (Issue #762).

    :func:`_strip_read_only_write_tools` matches on the model-visible tool
    name, but a bound remote workspace reaches the model as **one**
    ``MCPStdioTool`` container (``workspace_<connection-id>``) whose individual
    tools are ``workspace_exec``, ``workspace_write_file``, … — none of them
    starts with a write prefix, and a shell is not a write at all yet can
    change anything.  Plan mode therefore prunes the container's ``_functions``
    list in place (the same list ``install_workspace_gate`` edits — the pool is
    rebuilt per run) down to :data:`_PLAN_MODE_WORKSPACE_TOOLS`.  A container
    with no function list at all cannot be pruned, so it is dropped: plan mode
    fails closed.
    """

    from .workspace_gate import remote_tool_name

    result: list = []
    for tool in tools:
        if not getattr(tool, "_phub_workspace_connection_id", None):
            result.append(tool)
            continue
        functions = getattr(tool, "_functions", None)
        if not isinstance(functions, list):
            logger.info(
                "plan mode dropped workspace container %s — its tool list "
                "cannot be restricted",
                getattr(tool, "name", "?"),
            )
            continue
        allowed = [
            fn for fn in functions
            if remote_tool_name(fn) in _PLAN_MODE_WORKSPACE_TOOLS
        ]
        removed = len(functions) - len(allowed)
        if removed:
            logger.info(
                "plan mode removed %d workspace helper tool(s) from %s "
                "(kept: %s)",
                removed,
                getattr(tool, "name", "?"),
                ", ".join(sorted(remote_tool_name(fn) for fn in allowed)) or "none",
            )
        functions[:] = allowed
        if allowed:
            result.append(tool)
    return result


# ---------------------------------------------------------------------------
# Session config resolution (shared by run_agent / run_agent_stream)
# ---------------------------------------------------------------------------


@dataclass
class SessionConfig:
    """Resolved configuration for a single agent run."""
    model: Model
    model_client: Any
    system_prompt: str
    skill: Skill | None
    active_tool_callables: list
    execution_type: str
    agent_name: str
    thinking_enabled: bool
    reasoning_effort: str | None = None
    temperature: float = 0.7
    tenant_name: str = ""
    cleanup_clients: list = field(default_factory=list)
    # Issue #595 — effective per-run step/token budget (skill → template → global).
    run_budget: RunBudget | None = None
    # Issue #635 — non-fatal setup warnings (e.g. a delegate build failure)
    # surfaced as `warning` SSE events by the streaming path.
    diagnostics: list[dict] = field(default_factory=list)


async def _resolve_session_config(
    db: AsyncSession,
    session_data: dict,
    tenant_id: str,
    user: User | None = None,
    file_ids: list[str] | None = None,
    user_message: str | None = None,
) -> SessionConfig:
    """Resolve model, system prompt, skill, tools, execution type, and agent name.

    Centralises the resolution chain shared by ``run_agent()``,
    ``run_agent_stream()``, and ``run_agent_assistant_only()``.
    """
    # 1. Resolve model
    model = await _resolve_model(db, session_data, user)

    # 2. Resolve skill (needed to determine read_only constraint BEFORE
    #    building the system prompt, so we can gate memory writes).
    skill = await _resolve_skill(db, session_data)

    # Issue #762 — plan mode is a per-message, request-scoped flag that makes
    # this one run read-only: a plan must not change anything, so it goes
    # through the same tool filter as a read_only goal-based skill.
    plan_mode = bool(session_data.get("_plan_mode"))

    read_only = bool(
        plan_mode
        or (
            skill
            and skill.execution_type == "goal_based"
            and skill.constraints
            and "read_only" in skill.constraints
        )
    )

    # 3. Build system prompt (includes cross-session memory retrieval if enabled)
    system_prompt = await _build_system_prompt(
        db, session_data, user=user, user_message=user_message,
        memory_writes_allowed=not read_only,
    )

    # 4. Resolve active tools
    context_length = getattr(model, "context_length", None)
    user_id = user.id if user else session_data.get("user_id", "")
    # Issue #635 — only report diagnostics from the path that actually builds
    # the final pool; auto-select replaces the manual pool below.
    manual_diagnostics: list[dict] = []
    active_tool_callables, cleanup_clients = await _resolve_tool_callables(
        db, session_data, tenant_id, file_ids=file_ids,
        context_length=context_length, user_id=user_id,
        diagnostics=manual_diagnostics,
    )

    # 4b. Auto-select Top-K shortlist if auto_select_tools is enabled
    diagnostics: list[dict] = manual_diagnostics
    if session_data.get("auto_select_tools", True):
        diagnostics = []
        active_tool_callables = await _auto_select_tools(
            db=db,
            session_data=session_data,
            tenant_id=tenant_id,
            user_message=user_message or "",
            current_callables=active_tool_callables,
            cleanup_clients=cleanup_clients,
            context_length=context_length,
            user_id=user_id,
            diagnostics=diagnostics,
        )

    # 5. Determine execution type and name
    execution_type = skill.execution_type if skill else "agent"
    # Normalize: workflow_based → workflow, prompt_based → agent, goal_based → agent
    if execution_type == "workflow_based":
        execution_type = "workflow"
    if execution_type in ("prompt_based", "goal_based"):
        execution_type = "agent"
    agent_name = skill.title if skill else "assistant"

    # 5b. Resolve the effective run budget (Issue #595): skill → template →
    #     global.  The template is resolved with the same chain as the system
    #     prompt, so a skill's template can carry a budget even when the
    #     session has no explicit template selected.
    template = await _resolve_config_template(db, session_data, skill)
    run_budget = resolve_run_budget(
        getattr(skill, "agent_config", None) if skill is not None else None,
        getattr(template, "agent_config", None) if template is not None else None,
        global_max_steps=getattr(settings, "AGENT_MAX_STEPS", 50),
        global_max_input_tokens=getattr(settings, "AGENT_MAX_INPUT_TOKENS", 0),
        warn_ratio=getattr(settings, "AGENT_BUDGET_WARN_RATIO", 0.6),
        step_ceiling=getattr(settings, "AGENT_MAX_STEPS_CEILING", 500),
    )
    logger.info(
        "Resolved run budget: session=%s skill=%s max_steps=%s (source=%s) "
        "max_input_tokens=%s (source=%s) warn_ratio=%s",
        session_data.get("id", "?"),
        getattr(skill, "title", None),
        run_budget.max_steps,
        run_budget.max_steps_source,
        run_budget.max_input_tokens,
        run_budget.max_input_tokens_source,
        run_budget.warn_ratio,
    )

    # 6. Resolve thinking_enabled: session override > model default
    thinking_enabled = session_data.get("thinking_enabled")
    if thinking_enabled is None:
        thinking_enabled = getattr(model, "thinking_enabled", False)

    # 7. Resolve reasoning_effort: session override > model default > None
    #    Only applies when thinking is enabled.
    reasoning_effort = session_data.get("reasoning_effort")
    if reasoning_effort is None:
        reasoning_effort = getattr(model, "reasoning_effort", None)
    # Normalize legacy/aliased effort values. DeepSeek accepts "medium" and
    # "xhigh" but maps both to "high" — collapse them so the request only
    # ever carries low/high/max.
    if reasoning_effort in ("medium", "xhigh"):
        reasoning_effort = "high"
    # Clear reasoning_effort if thinking is disabled (no effect)
    if not thinking_enabled:
        reasoning_effort = None

    # 8. Resolve temperature: message override > session override > model default
    temperature = session_data.get("_message_temperature")
    if temperature is None:
        temperature = session_data.get("temperature")
    if temperature is None:
        temperature = getattr(model, "temperature", 0.7)

    # Rebuild model_client with resolved thinking_enabled and reasoning_effort.
    # The per-run step budget is bound here so MAF's own function-invocation
    # loop can never outlive the app guard (Issue #595).
    model_client = get_chat_client(
        model,
        thinking_enabled=thinking_enabled,
        reasoning_effort=reasoning_effort,
        max_steps=run_budget.max_steps,
    )

    # Look up tenant name for denormalized usage logging
    tenant_name = ""
    try:
        from ..db.orm.tenants import Tenant as TenantORM
        tenant_result = await db.execute(
            select(TenantORM).where(TenantORM.id == tenant_id)
        )
        tenant_row = tenant_result.scalar_one_or_none()
        if tenant_row:
            tenant_name = tenant_row.name
    except Exception:
        logger.warning("Failed to resolve tenant name for tenant %s", tenant_id)

    # 6. Constraint-aware tool filtering (Goal-Based Skills, Issue #448) --
    # When a goal_based skill has a "read_only" constraint, strip write
    # tools so the agent cannot modify data.  Plan mode (Issue #762) uses
    # the same strip for a single message.
    if read_only:
        active_tool_callables = _strip_read_only_write_tools(
            active_tool_callables,
            skill_title=(skill.title or "") if skill is not None else "",
            reason="plan mode" if plan_mode else "",
        )

    # 6b. Plan mode inside a remote workspace (Issue #762) -- the workspace
    # tools live inside one MCP container whose tools no name prefix can
    # catch, so the container is pruned to the read helpers as well.  Applied
    # to plan mode only: a `read_only` goal-based skill keeps its shell
    # (Issue #448 behaviour unchanged).
    if plan_mode:
        active_tool_callables = _restrict_workspace_tools_for_plan_mode(
            active_tool_callables
        )

    # Issue #752 — announce the delegated sub-agents that survived the pool
    # filter, with the rule for using one.  Appended here because the prompt is
    # built before the tool pool is resolved.
    delegation_block = _build_delegation_block(active_tool_callables)
    if delegation_block:
        system_prompt = f"{system_prompt}\n\n{delegation_block}"

    return SessionConfig(
        model=model,
        model_client=model_client,
        system_prompt=system_prompt,
        skill=skill,
        active_tool_callables=active_tool_callables,
        execution_type=execution_type,
        agent_name=agent_name,
        thinking_enabled=thinking_enabled,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
        tenant_name=tenant_name,
        cleanup_clients=cleanup_clients,
        run_budget=run_budget,
        diagnostics=diagnostics,
    )


# ---------------------------------------------------------------------------
# Message summarization (Issue #29)
# ---------------------------------------------------------------------------

# Conservative estimate: ~4 characters per token. Works across all
# model families without requiring provider-specific tokenizers.
CHARS_PER_TOKEN_ESTIMATE = 4

# Fraction of context_length at which auto-summarization triggers.
SUMMARIZE_THRESHOLD = 0.75

# Number of most recent user/assistant message *pairs* to keep intact
# when summarizing. Older messages are compressed into a summary.
KEEP_RECENT_PAIRS = 3

# Maximum summary length in characters (to keep the summary itself
# from consuming too much context).
# This is a fallback used when model context_length is unknown.
SUMMARY_CAP_FALLBACK = 2000

# Fallback for tool result truncation when model context_length is unknown.
# Replaced by context-aware caps for models that have context_length set.
TOOL_OUTPUT_CAP_FALLBACK = 100_000

# Maximum fraction of context_length a single tool result may use.
# Prevents any one result from dominating the context window.
# Converted to chars via CHARS_PER_TOKEN_ESTIMATE.
TOOL_OUTPUT_CAP_RATIO = 0.05

# Absolute ceiling in chars for any single tool result, independent of the
# model window (Issue #652).  The ratio above is 5 % of the window, so a
# 1M-token model would otherwise accept a 200 000-char result per call —
# larger than the whole 128k turn that produced the report.  40 000 chars
# (≈10K tokens) is four times the storage cap's p99 use case and still leaves
# room for a full statement or a long file read.  Configurable via
# ``TOOL_OUTPUT_CAP_MAX_CHARS``; ``0`` disables the absolute ceiling.
TOOL_OUTPUT_CAP_CEILING = settings.TOOL_OUTPUT_CAP_MAX_CHARS

# Absolute ceiling for the mid-run compaction token budget (Issue #652).
# The budget is 70 % of the window, so a large window produced a 700K-token
# budget that could never fire in a 300K-token turn.  Configurable via
# ``COMPACTION_TOKEN_CEILING``; ``0`` disables the ceiling.
COMPACTION_TOKEN_CEILING = settings.COMPACTION_TOKEN_CEILING

# Maximum fraction of context_length for conversation summaries.
SUMMARY_CAP_RATIO = 0.005

# Maximum seconds a single tool execution can run before being cancelled.
# Prevents a hung tool (e.g., stalled HTTP request, blocking I/O) from
# freezing the entire agent loop indefinitely.  The agent receives an
# error result and can retry or report the failure.
# SEC filings tools (get_filing_section, get_filing_text) may need up
# to 90s for large documents with section extraction.
TOOL_EXECUTION_TIMEOUT = 90

# Maximum seconds the MAF streaming loop will wait for the next update from
# the model before giving up.  Prevents the agent from hanging indefinitely
# when DeepSeek stops sending data mid-stream (e.g., while generating a
# partial function call).  The effective value is
# ``AGENT_STREAM_IDLE_TIMEOUT_SECONDS`` (Issue #645); this constant is the
# historical default kept for callers that cannot read settings.
MAF_STREAM_IDLE_TIMEOUT = 120


def _model_phase_idle_timeout() -> float:
    """Seconds to wait for the next event while the model is generating.

    Issue #645 — split from the tool-phase budget: a silent provider is a
    dead stream, while a silent tool is often just a slow tool.
    """
    configured = float(
        getattr(settings, "AGENT_STREAM_IDLE_TIMEOUT_SECONDS", 0) or 0
    )
    return max(1.0, configured or float(MAF_STREAM_IDLE_TIMEOUT))


def _tool_phase_idle_timeout() -> float:
    """Seconds to wait for the next event while tool calls are executing.

    MAF executes a parallel batch with ``asyncio.gather`` and only yields the
    results once the whole batch finishes, so one slow tool can legitimately
    hold the stream silent for minutes.  The budget is therefore always at
    least the largest configured per-tool timeout plus a margin; otherwise the
    model-phase watchdog would kill a healthy turn mid-tool (Issue #645).
    """
    return max(
        1.0,
        float(getattr(settings, "AGENT_TOOL_PHASE_TIMEOUT_SECONDS", 0) or 0),
        float(TOOL_EXECUTION_TIMEOUT) + 30.0,
        float(getattr(settings, "MCP_TOOL_TIMEOUT_SECONDS", 0) or 0) + 30.0,
        float(getattr(settings, "SUBAGENT_TIMEOUT", 0) or 0) + 30.0,
    )


# Finish reasons that mean "the model completed its answer".
# Anything else (tool_calls, length, None, ...) means the round did not
# finish an answer, so an interrupted stream must still be concluded.
_ANSWER_FINISH_REASONS = frozenset({"stop", "end_turn", "stop_sequence"})


def _round_produced_answer(round_info: dict | None) -> bool:
    """True when *round_info* closed with visible answer text and a terminal reason.

    Issue #645 — an interrupted stream is concluded through the wrap-up unless
    the round that was cut short had already rendered text *and* the provider
    reported a normal stop for it.

    Follow-up to #579 — ``text_chars`` counts every character a delta
    contributed, including newlines and markup the sanitizer then removed.  A
    leaked DSML block can leave only whitespace behind, which must not be read
    as an answer.  ``visible_text_chars`` is the non-whitespace count; callers
    that predate it keep the old counter as a fallback.
    """
    if not round_info:
        return False
    visible = round_info.get("visible_text_chars")
    text_chars = int(
        visible if visible is not None else (round_info.get("text_chars") or 0)
    )
    finish = str(round_info.get("finish_reason") or "")
    return text_chars > 0 and finish in _ANSWER_FINISH_REASONS


def _usage_sample_is_absolute(content: Any) -> bool:
    """True when a streamed usage content is a run-cumulative snapshot.

    Issue #682 — MAF's function-invocation layer (core 1.22+, including the
    pinned 1.26) projects every usage sample from the second model round onward
    into a *cumulative outer-stream snapshot* and tags it
    ``merge_mode="replace"`` (see ``project_cumulative_usage`` /
    ``finish_usage_turn`` in MAF's ``_tools.py``).  The same tag also marks a
    first round's per-request total, which is trivially absolute from the
    attempt's zero baseline.  Core 1.21 and earlier have no ``merge_mode`` at
    all, so every sample there is a per-request increment.

    An absolute sample states the run's usage up to and including this round;
    it must replace the accounted total, never be added to it.
    """
    mode = getattr(content, "merge_mode", None)
    return isinstance(mode, str) and mode == "replace"


async def _close_abandoned_stream(stream: Any, session_id: str) -> None:
    """Best-effort close of a MAF stream that is no longer being consumed.

    Issue #645 — when the loop stops on a watchdog or a budget it stops
    pulling the stream, but MAF keeps the underlying run (and any in-flight
    tool) alive.  Closing the inner async iterator raises ``GeneratorExit``
    inside it, which cancels that work instead of letting it finish an orphan
    side effect after the turn has already been reported.
    """
    closer = getattr(stream, "aclose", None)
    if closer is None:
        # MAF 1.26's ``ResponseStream`` has no public close; the inner
        # iterator is an async generator in practice.
        iterator = getattr(stream, "_iterator", None)
        closer = getattr(iterator, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
        logger.info("Closed abandoned model stream for session %s", session_id)
    except Exception:
        logger.debug(
            "Failed to close abandoned model stream for session %s",
            session_id,
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Model-aware cap computation (Issue #207)
# ---------------------------------------------------------------------------


def _compute_tool_output_cap(context_length: int | None) -> int:
    """Compute a model-aware character cap for tool output truncation.

    Args:
        context_length: The model's total context window in tokens,
            or None if unknown.

    Returns:
        The maximum number of characters a single tool result may
        contribute to the agent context, bounded by the ceiling.
    """
    if not context_length:
        # Unknown window keeps the historical fallback (Issue #652 acceptance:
        # the fallback path must not change).
        return TOOL_OUTPUT_CAP_FALLBACK
    cap_tokens = max(int(context_length * TOOL_OUTPUT_CAP_RATIO), 25_000)
    cap_chars = cap_tokens * CHARS_PER_TOKEN_ESTIMATE
    if TOOL_OUTPUT_CAP_CEILING > 0:
        cap_chars = min(cap_chars, TOOL_OUTPUT_CAP_CEILING)
    return cap_chars


def _compute_summary_cap(context_length: int | None) -> int:
    """Compute a model-aware character cap for conversation summaries.

    Args:
        context_length: The model's total context window in tokens,
            or None if unknown.

    Returns:
        The maximum number of characters a summary may contain.
    """
    if not context_length:
        return SUMMARY_CAP_FALLBACK
    cap = int(context_length * CHARS_PER_TOKEN_ESTIMATE * SUMMARY_CAP_RATIO)
    return max(cap, SUMMARY_CAP_FALLBACK)


# ---------------------------------------------------------------------------
# Platform identity (Issue #83)
# ---------------------------------------------------------------------------
# Static identity text loaded once at startup. Injected as the first block
# of every system prompt so the agent knows what PH Agent Hub is and what
# features it provides.

_AGENT_IDENTITY: str = ""
_IDENTITY_PATH = Path(__file__).parent / "identity.txt"


def load_agent_identity() -> None:
    """Load the platform identity text file into the module-level variable.

    Called once from main.py's lifespan at startup. Gracefully degrades
    if the file is missing or unreadable.
    """
    global _AGENT_IDENTITY
    try:
        if _IDENTITY_PATH.exists():
            _AGENT_IDENTITY = _IDENTITY_PATH.read_text(encoding="utf-8").strip()
            msg = (
                f"[identity] Loaded agent identity from {_IDENTITY_PATH} "
                f"({len(_AGENT_IDENTITY)} chars)"
            )
            print(msg, flush=True)
            logger.info(msg)
        else:
            msg = f"[identity] WARNING: Agent identity file not found at {_IDENTITY_PATH}"
            print(msg, flush=True)
            logger.warning(msg)
    except Exception:
        msg = f"[identity] WARNING: Failed to load agent identity from {_IDENTITY_PATH}"
        print(msg, flush=True)
        logger.warning(msg)
        import traceback
        traceback.print_exc()


def _estimate_tokens(text: str) -> int:
    """Estimate token count from character length.

    Uses a conservative 4 chars/token ratio that slightly over-estimates
    for most models, ensuring we trigger summarization before truly
    running out of context.
    """
    if not text:
        return 0
    return max(1, len(text) // CHARS_PER_TOKEN_ESTIMATE)


# Cap on a stored tool result replayed into the prompt as history text
# (Issue #584).  The storage cap is larger; replay keeps the head *and* the
# tail of the payload — for JSON dumps the leading fields and the trailing
# records are the informative ends, and a bare prefix described the payload as
# if it were complete.
# Configurable via ``HISTORY_TOOL_RESULT_MAX_CHARS`` (0 = replay the whole
# stored result, bounded only by the 60%-of-context history budget in
# ``_build_history_string``).  The old 2,000 default kept replayed history at
# ~11% of that budget, but it collapsed a file read to the first and last ~17
# lines on the following turn; the default is 16,000 so the model can still
# answer questions about the file it just read.
HISTORY_TOOL_RESULT_MAX_CHARS = settings.HISTORY_TOOL_RESULT_MAX_CHARS


def _clip_for_history(text: str) -> str:
    """Clip a replayed tool result to ``HISTORY_TOOL_RESULT_MAX_CHARS``.

    Keeps the first half and the last half and states the real total, so a
    replayed payload cannot masquerade as a short one (Issue #584).
    """
    cap = HISTORY_TOOL_RESULT_MAX_CHARS
    if cap <= 0 or len(text) <= cap:
        return text
    half = cap // 2
    return (
        text[:half]
        + f"\n... [truncated: {cap:,} of {len(text):,} chars shown (head+tail)]\n"
        + text[-half:]
    )


def _extract_message_text(content: list | None) -> str:
    """Extract readable text from a message's JSON content array.

    Handles the structured content format used by _persist_assistant_message.
    """
    if not content or not isinstance(content, list):
        return ""

    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "")
        if item_type == "text":
            text = item.get("text", "")
            if text:
                parts.append(text)
        elif item_type == "function_call":
            name = item.get("name", "unknown")
            parts.append(f"[Used tool: {name}]")
        elif item_type == "function_result":
            name = item.get("name", "unknown")
            output = item.get("output", "")
            if isinstance(output, str) and output:
                parts.append(
                    f"[Tool result from {name}: {_clip_for_history(output)}]"
                )

    return "\n".join(parts)


def _msg_get(msg, attr: str, default=None):
    """Read an attribute from an ORM object or a key from a dict.

    Handles both Message ORM objects (DB) and message dicts (Redis).
    """
    if isinstance(msg, dict):
        return msg.get(attr, default)
    return getattr(msg, attr, default)


def _iter_history_items(
    messages: list,
    exclude_message_ids: set[str] | None = None,
):
    """Yield ``(message, sender, text)`` for every message replayed as history.

    These are exactly the messages ``_format_conversation_history`` puts in
    the replayed block: not summarized, carrying extractable text, and not
    excluded as the current turn's own user message.  Issue #681 — the
    streaming path persists that row before building context, so without the
    exclusion the prompt carried the request twice (once in the history block
    and once after ``Current message:``).
    """
    for msg in messages:
        if _msg_get(msg, "summarized", False):
            continue  # Compressed into the summary system message
        if exclude_message_ids:
            msg_id = _msg_get(msg, "id", "")
            if msg_id and str(msg_id) in exclude_message_ids:
                continue
        text = _extract_message_text(_msg_get(msg, "content"))
        if not text:
            continue
        yield msg, _msg_get(msg, "sender", ""), text


def _iter_history_entries(
    messages: list,
    exclude_message_ids: set[str] | None = None,
):
    """Yield ``(sender, text)`` for every message rendered into history."""
    for _msg, sender, text in _iter_history_items(
        messages, exclude_message_ids
    ):
        yield sender, text


def _count_history_messages(
    messages: list,
    exclude_message_ids: set[str] | None = None,
) -> int:
    """Count the stored messages that render into replayed history (Issue #661)."""
    return sum(1 for _ in _iter_history_entries(messages, exclude_message_ids))


def _render_history_entry(sender: str, text: str) -> str:
    """Render one history entry exactly as the replay block formats it.

    Shared by the replay builder and the summary chunker so the text the
    summarizer sees is the text the model would have replayed.
    """
    if sender == "user":
        return f"User: {text}"
    if sender == "assistant":
        return f"Assistant: {text}"
    if sender == "system":
        return f"[Summary of earlier conversation]\n{text}"
    return ""


def _format_conversation_history(
    messages: list,
    exclude_message_ids: set[str] | None = None,
) -> str:
    """Format a list of message dicts/ORMs into a readable history string.

    Used to inject past conversation into the model context.
    Summarized messages are skipped (replaced by the summary system message).
    """
    if not messages:
        return ""

    lines: list[str] = ["[Previous conversation]"]

    for sender, text in _iter_history_entries(messages, exclude_message_ids):
        rendered = _render_history_entry(sender, text)
        if rendered:
            lines.append(rendered)

    if len(lines) == 1:
        return ""  # Only the header, no actual messages

    return "\n\n".join(lines)


def _last_assistant_metrics(messages: list) -> dict:
    """Return the most recent assistant turn's persisted ``metrics`` part.

    Issue #681 — the context planner reads the provider-reported prompt size
    of the previous turn and the flags that say the previous turn hit the
    window.  Returns ``{}`` when no assistant metrics part exists.
    """
    for msg in reversed(list(messages or [])):
        if _msg_get(msg, "sender", "") != "assistant":
            continue
        content = _msg_get(msg, "content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "metrics":
                return part
        return {}
    return {}


#: Fallback replayed-history budget when the model declares no window.
HISTORY_BUDGET_FALLBACK_TOKENS = 8_000


def _history_budget_for(context_length: int | None) -> int:
    """Standalone history budget used by direct ``_build_history_string`` calls.

    Callers that know the system/tool/user overhead pass an explicit budget
    (the planner's ``history_budget``); this default mirrors the trigger
    threshold so a standalone call truncates at the same point.
    """
    if not context_length:
        return HISTORY_BUDGET_FALLBACK_TOKENS
    window = int(context_length)
    reserve = max(1024, min(4096, window // 4))
    hard_limit = max(window // 2, window - reserve)
    return max(MIN_HISTORY_BUDGET_TOKENS, int(hard_limit * SUMMARIZE_THRESHOLD))


def _build_history(
    messages: list,
    context_length: int | None,
    *,
    history_budget_tokens: int | None = None,
    exclude_message_ids: set[str] | None = None,
    rendered_ids_out: list[str] | None = None,
) -> tuple[str, int]:
    """Build the replayed history string and the number of messages replayed.

    Issue #681 — packs whole messages newest-first against a *token* budget
    measured by the conservative estimator, instead of slicing the tail of a
    character string.  When no truncation is needed the output is identical to
    ``_format_conversation_history``.  A single message larger than the whole
    budget keeps its head and tail, so the newest message is never lost.

    Issue #791 — *rendered_ids_out*, when given, is filled with the ids of the
    **user** messages that actually made it into the returned string, oldest
    first.  The vision path uses it to re-attach the images of the most recent
    image-bearing turns that were really replayed; a message dropped by the
    budget (or summarized away) must not cost image tokens.
    """
    rendered_entries: list[str] = []
    rendered_user_ids: list[str] = []
    for msg, sender, text in _iter_history_items(messages, exclude_message_ids):
        entry = _render_history_entry(sender, text)
        if not entry:
            continue
        rendered_entries.append(entry)
        rendered_user_ids.append(
            str(_msg_get(msg, "id", "") or "") if sender == "user" else ""
        )
    if not rendered_entries:
        return "", 0

    budget = (
        int(history_budget_tokens)
        if history_budget_tokens is not None
        else _history_budget_for(context_length)
    )
    budget = max(1, budget)

    header = "[Previous conversation]"
    omission = "...\n(earlier conversation omitted)\n\n"
    used = estimate_tokens_conservative(header) + estimate_tokens_conservative(
        omission
    )
    selected: list[tuple[str, int]] = []

    for index in range(len(rendered_entries) - 1, -1, -1):
        entry = rendered_entries[index]
        cost = estimate_tokens_conservative(entry) + 2  # blank-line separator
        if used + cost <= budget:
            selected.append((entry, index))
            used += cost
            continue
        if not selected:
            remaining = max(1, budget - used)
            clipped = clip_text_to_tokens(entry, remaining)
            if clipped:
                selected.append((clipped, index))
        break

    if not selected:
        return "", 0

    omitted = len(selected) < len(rendered_entries)
    prefix = header + "\n\n" + (omission if omitted else "")
    ordered = list(reversed(selected))
    if rendered_ids_out is not None:
        rendered_ids_out.clear()
        rendered_ids_out.extend(
            rendered_user_ids[index]
            for _entry, index in ordered
            if rendered_user_ids[index]
        )
    return prefix + "\n\n".join(entry for entry, _index in ordered), len(selected)


def _build_history_string(
    messages: list,
    context_length: int | None,
    *,
    history_budget_tokens: int | None = None,
    exclude_message_ids: set[str] | None = None,
) -> str:
    """Build conversation history for inclusion in the model context.

    Respects a token budget to avoid the history itself consuming too
    much of the context window.  Issue #681 — the budget is the planner's
    token budget, never ``characters / 4``.
    """
    text, _replayed = _build_history(
        messages,
        context_length,
        history_budget_tokens=history_budget_tokens,
        exclude_message_ids=exclude_message_ids,
    )
    return text


async def _get_messages_for_session(
    db: AsyncSession,
    session_id: str,
    is_temporary: bool,
    include_deleted: bool = False,
) -> list:
    """Retrieve ordered messages for a session.

    ``include_deleted`` is for lifetime usage aggregation: deleting a message
    from the transcript must not erase the tokens/turns it already consumed.
    Temporary sessions are Redis-backed and cannot recover deleted entries.
    """
    if is_temporary:
        raw = await get_temp_messages(session_id)
        return raw or []
    else:
        stmt = select(Message).where(Message.session_id == session_id)
        if not include_deleted:
            stmt = stmt.where(Message.is_deleted == False)  # noqa: E712
        result = await db.execute(stmt.order_by(Message.created_at))
        return list(result.scalars().all())


#: Redis-memo prefix for a deterministic context-length summarization failure
#: (Issue #681).  The same input is not paid for again while the memo lives.
SUMMARY_SKIP_PREFIX = "summary:skip:"

#: Conservative allowance for the prompt template around a summary batch.
SUMMARY_PROMPT_OVERHEAD_TOKENS = 512


def _summary_digest(messages_to_summarize: list) -> str:
    """Stable digest of exactly what a summarization run would consume."""
    hasher = hashlib.sha256()
    for msg in messages_to_summarize:
        hasher.update(
            str(_msg_get(msg, "id", "")).encode("utf-8", "surrogatepass")
        )
        hasher.update(b"\x00")
        hasher.update(
            _extract_message_text(_msg_get(msg, "content")).encode(
                "utf-8", "surrogatepass"
            )
        )
        hasher.update(b"\x1e")
    return hasher.hexdigest()[:32]


async def _summary_skip_is_memoized(session_id: str, digest: str) -> bool:
    """Best-effort Redis check; never fail a turn because Redis is down."""
    try:
        from ..core.redis import get_redis

        redis = await get_redis()
        return bool(
            await redis.exists(f"{SUMMARY_SKIP_PREFIX}{session_id}:{digest}")
        )
    except Exception:
        logger.debug(
            "Summary skip memo unavailable for session %s", session_id,
            exc_info=True,
        )
        return False


async def _memoize_summary_skip(session_id: str, digest: str) -> None:
    """Remember a deterministic context-length summary failure for this input."""
    try:
        from ..core.redis import get_redis

        ttl = int(
            getattr(settings, "CONTEXT_SUMMARY_SKIP_TTL_SECONDS", 3600) or 3600
        )
        redis = await get_redis()
        await redis.setex(
            f"{SUMMARY_SKIP_PREFIX}{session_id}:{digest}",
            max(60, ttl),
            "context_length_exceeded",
        )
    except Exception:
        logger.debug(
            "Could not memoize summary skip for session %s", session_id,
            exc_info=True,
        )


def _summary_merge_prompt(summaries: list[str], conversation: str) -> str:
    """Prompt for merging existing/partial summaries with newer messages."""
    summaries_block = "\n".join(f"- {summary}" for summary in summaries)
    if conversation:
        return (
            "You are maintaining a running conversation summary. "
            "Below are one or more EXISTING summaries of earlier parts "
            "of the conversation, followed by newer messages. "
            "Merge everything into a SINGLE concise summary.\n\n"
            "=== EXISTING SUMMARIES (merge these into your response) ===\n"
            f"{summaries_block}\n\n"
            "=== NEWER CONVERSATION ===\n"
            f"{conversation}\n\n"
            "Produce ONE consolidated summary. Focus on key topics, "
            "decisions, important facts, and pending questions. "
            "Write in plain English, no more than 200 words. "
            "Do NOT use meta-phrases like 'The conversation covered' — "
            "just state the facts directly as a compact record."
        )
    return (
        "Below are multiple conversation summaries. "
        "Merge them into a SINGLE concise summary.\n\n"
        "=== SUMMARIES TO MERGE ===\n"
        f"{summaries_block}\n\n"
        "Produce ONE consolidated summary. Focus on key topics, "
        "decisions, important facts, and pending questions. "
        "Write in plain English, no more than 200 words. "
        "Do NOT use meta-phrases — just state the facts directly."
    )


def _summary_standard_prompt(conversation: str) -> str:
    """Prompt for summarizing a batch that has no prior summary."""
    return (
        "Summarize the following conversation concisely. "
        "Focus on key topics discussed, decisions made, important facts shared, "
        "and any pending questions or action items. "
        "Write in plain English, no more than 200 words. "
        "Do NOT include phrases like 'The conversation covered' or 'The user and assistant discussed' — "
        "just state the facts directly as a compact record.\n\n"
        f"{conversation}"
    )


async def _generate_summary(
    model: Model,
    model_client: Any,
    messages_to_summarize: list,
    temperature: float = 0.3,
    *,
    budget: PromptBudget | None = None,
    progress_out: dict | None = None,
    session_id: str | None = None,
) -> str | None:
    """Summarize past messages in bounded batches (Issue #681).

    The old implementation formatted every selected message into one user
    message.  On the reported session that request was 1,470,392 tokens against
    a 1,048,576-token provider limit, so summarization could never succeed and
    the session deadlocked.  The conversation is now split into batches that
    each fit a fraction of the model window, summarized sequentially, and the
    running summary is merged into the next batch.

    Existing summary system messages are merged instead of treated as raw
    conversation, so summaries never accumulate.

    Args:
        budget: The model's ``PromptBudget``; derived from *model* when omitted.
        progress_out: Filled with the batching outcome:
            ``batches_planned``, ``batches_processed``, ``processed_message_ids``
            (``None`` on failure — nothing may be marked), ``code``,
            ``message`` and ``context_length_failure``.
        session_id: Used only for diagnostics.

    Returns:
        The consolidated summary, or ``None`` on any failure.  A failure never
        marks a message or writes a summary row; the caller falls back to a
        bounded history.
    """
    progress = progress_out if progress_out is not None else {}
    progress.setdefault("batches_planned", 0)
    progress.setdefault("batches_processed", 0)
    progress.setdefault("processed_message_ids", None)
    progress.setdefault("code", None)
    progress.setdefault("message", None)
    progress.setdefault("context_length_failure", False)

    if not messages_to_summarize:
        return None

    # Separate existing summary system messages from regular messages.
    existing_summaries: list[str] = []
    regular_messages: list = []
    summary_row_ids: list[str] = []
    for msg in messages_to_summarize:
        if _msg_get(msg, "sender", "") == "system":
            text = _extract_message_text(_msg_get(msg, "content"))
            if text:
                existing_summaries.append(text)
            msg_id = str(_msg_get(msg, "id", "") or "")
            if msg_id:
                summary_row_ids.append(msg_id)
        else:
            regular_messages.append(msg)

    blocks: list[str] = []
    block_ids: list[str] = []
    for msg in regular_messages:
        rendered = _render_history_entry(
            _msg_get(msg, "sender", ""),
            _extract_message_text(_msg_get(msg, "content")),
        )
        if rendered:
            blocks.append(rendered)
            block_ids.append(str(_msg_get(msg, "id", "") or ""))

    if not blocks and not existing_summaries:
        return None  # nothing to summarize

    effective_budget = budget or prompt_budget_for(
        model,
        summary_input_ratio=float(
            getattr(settings, "CONTEXT_SUMMARY_INPUT_RATIO", 0.40) or 0.40
        ),
        compaction_ceiling=COMPACTION_TOKEN_CEILING,
    )
    summary_text_budget = (
        effective_budget.summary_text_budget
        if effective_budget is not None
        else 4000
    )
    max_batches = int(
        getattr(settings, "CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN", 4) or 0
    )
    batches, total_planned = plan_batches(
        blocks, summary_text_budget, max_batches
    )
    progress["batches_planned"] = total_planned
    batch_ids: list[list[str]] = [
        [block_ids[index] for index in batch.indices] for batch in batches
    ]

    try:
        from ..models.base import get_chat_client

        fresh_client = get_chat_client(model, thinking_enabled=False)
    except Exception:
        logger.exception(
            "Could not build a summarization client for session %s", session_id
        )
        progress["code"] = "summarizer_error"
        progress["message"] = "Could not create the summarization client."
        return None

    try:
        model_max_tokens = int(getattr(model, "max_tokens", None) or 4096)
    except (TypeError, ValueError):
        model_max_tokens = 4096
    summary_max_tokens = max(300, min(model_max_tokens, 2000))

    timeout_s = float(
        getattr(settings, "CONTEXT_SUMMARY_TIMEOUT_SECONDS", 180) or 0
    )
    deadline = time.monotonic() + timeout_s if timeout_s > 0 else None
    hard_input_limit = (
        effective_budget.hard_input_limit
        if effective_budget is not None
        else 32_000
    )
    max_prompt_tokens = max(
        512, hard_input_limit - summary_max_tokens - SUMMARY_PROMPT_OVERHEAD_TOKENS
    )

    from agent_framework import Message as _MafMessage

    async def _call_model(prompt: str) -> str:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    "summarization time budget exhausted"
                )
        else:
            remaining = None
        response = await asyncio.wait_for(
            fresh_client.get_response(
                messages=[_MafMessage("user", [prompt])],
                options={
                    "temperature": temperature,
                    "max_tokens": summary_max_tokens,
                },
            ),
            timeout=remaining,
        )
        text = response.messages[-1].text if response.messages else ""
        text = (text or "").strip()
        if not text:
            raise RuntimeError("The model returned an empty summary.")
        return text

    def _build_prompt(conversation: str, summaries: list[str]) -> str:
        prompt = (
            _summary_merge_prompt(summaries, conversation)
            if summaries
            else _summary_standard_prompt(conversation)
        )
        if estimate_tokens_conservative(prompt) > max_prompt_tokens:
            # Defence in depth: the batch was planned within the budget, but a
            # provider with a lower real limit must never see an oversized
            # summary request.  Clip the conversation and rebuild the prompt.
            allowed = max(
                256,
                summary_text_budget - SUMMARY_PROMPT_OVERHEAD_TOKENS,
            )
            conversation = clip_text_to_tokens(conversation, allowed)
            prompt = (
                _summary_merge_prompt(summaries, conversation)
                if summaries
                else _summary_standard_prompt(conversation)
            )
        return prompt

    partials: list[str] = []
    processed_ids: list[str] = []
    try:
        if batches:
            for position, batch in enumerate(batches):
                conversation = "\n\n".join(batch.blocks)
                prompt = _build_prompt(
                    conversation, existing_summaries + partials
                )
                partials.append(await _call_model(prompt))
                processed_ids.extend(batch_ids[position])
        else:
            # Only existing summaries: one merge call, then the old rows are
            # replaced by the new consolidated one.
            prompt = _summary_merge_prompt(existing_summaries, "")
            partials.append(await _call_model(prompt))
    except Exception as exc:
        context_failure = is_context_length_error(exc)
        logger.exception(
            "Failed to generate conversation summary for session %s "
            "(%d batch(es) planned, %d done, context_length_failure=%s)",
            session_id, total_planned, len(partials), context_failure,
        )
        progress["code"] = (
            "context_length_exceeded" if context_failure else "summarizer_error"
        )
        progress["message"] = str(exc)[:500]
        progress["context_length_failure"] = context_failure
        progress["processed_message_ids"] = None
        progress["batches_processed"] = 0
        return None

    summary = (partials[-1] if partials else "").strip()
    summary_cap = _compute_summary_cap(getattr(model, "context_length", None))
    if summary and len(summary) > summary_cap:
        summary = summary[:summary_cap] + "..."

    progress["batches_processed"] = len(batches) if batches else 1
    progress["processed_message_ids"] = sorted(
        set(processed_ids + summary_row_ids)
    )
    return summary or None


async def _commit_summary(
    db: Any,
    *,
    session_id: str,
    is_temporary: bool,
    messages_to_mark: list,
    summary_text: str,
) -> bool:
    """Persist a summary and its ``summarized`` flags as one atomic state change.

    Issue #681 — the old code committed the flags first and appended the
    summary row afterwards, so a failure between the two left messages flagged
    as summarized with no summary to replace them.  DB sessions use one commit
    (rollback on failure); temporary sessions rewrite the whole list in one
    Redis SETEX.

    Returns True when the state was stored.
    """
    summary_content = [{"type": "text", "text": summary_text}]
    now = datetime.now(timezone.utc)

    try:
        if is_temporary:
            all_raw = await get_temp_messages(session_id)
            mark_ids = {
                str(_msg_get(msg, "id", "")) for msg in messages_to_mark
            }
            for raw in all_raw:
                if str(raw.get("id", "")) in mark_ids:
                    raw["summarized"] = True
            all_raw.append({
                "id": str(uuid.uuid4()),
                "sender": "system",
                "content": summary_content,
                "created_at": now.isoformat(),
            })
            await replace_temp_messages(session_id, all_raw)
        else:
            for msg in messages_to_mark:
                if hasattr(msg, "summarized"):
                    msg.summarized = True
            db.add(Message(
                id=str(uuid.uuid4()),
                session_id=session_id,
                sender="system",
                content=summary_content,
                created_at=now,
            ))
            await db.commit()
        return True
    except Exception:
        logger.exception(
            "Failed to commit summary for session %s; rolling back", session_id
        )
        try:
            await db.rollback()
        except Exception:
            logger.debug(
                "Summary rollback failed for session %s", session_id,
                exc_info=True,
            )
        return False


async def _vision_turn_uploads(
    db: AsyncSession,
    *,
    model: Any,
    tenant_id: str,
    file_ids: list[str] | None,
) -> list[Any]:
    """Load this turn's image attachments and check them against *model*.

    Issue #791 — the guard lives in the runner, not only at the HTTP layer,
    so the widget, the demo and any future entry point answer the same 422.
    The returned rows are handed to :func:`_vision_finish_turn_images` later
    so the bytes are not queried twice.
    """
    uploads = await _vision.load_image_uploads(
        db, file_ids=file_ids or [], tenant_id=tenant_id,
    )
    _vision.guard_image_attachments(model, uploads)
    return uploads


async def _vision_finish_turn_images(
    db: AsyncSession,
    *,
    model: Any,
    tenant_id: str,
    file_ids: list[str] | None,
    uploads: list[Any],
    replay_message_ids: list[str] | None,
    context_plan: dict | None = None,
    diagnostics: list[dict] | None = None,
) -> "_vision.TurnImages":
    """Build the turn's image parts and fold them into the context plan.

    Replay images are added to ``prompt_estimated_tokens`` here because the
    context planner ran before they were known; the current turn's images are
    already in that estimate (``image_count``).
    """
    turn_images = await _vision.build_turn_images(
        db,
        model=model,
        file_ids=file_ids or [],
        tenant_id=tenant_id,
        replay_message_ids=replay_message_ids or (),
        current_uploads=uploads,
    )
    if context_plan is not None and turn_images.replay:
        context_plan["prompt_estimated_tokens"] = int(
            context_plan.get("prompt_estimated_tokens") or 0
        ) + turn_images.replay_token_estimate
        context_plan["vision_replay_images"] = len(turn_images.replay)
    if turn_images.skipped and diagnostics is not None:
        diagnostics.append({
            "code": "images_skipped",
            **turn_images.skipped_payload(),
        })
    return turn_images


async def _maybe_summarize_and_build_context(
    db: AsyncSession,
    session_data: dict,
    cfg: "SessionConfig",
    user_message: str,
    context_stats: dict | None = None,
    *,
    tool_definition_tokens: int = 0,
    exclude_message_ids: set[str] | None = None,
    plan_out: dict | None = None,
    image_count: int = 0,
    replay_image_ids_out: list[str] | None = None,
) -> tuple[str, dict | None]:
    """Check if summarization is needed and build the contextualized message.

    Returns:
        A tuple of (contextualized_message, summary_info_or_None).
        summary_info is a dict with keys: summary_text, summarized_count,
        tokens_saved — used for the SSE summarized event.

    Issue #661 — *context_stats*, when given, is filled with ``history_messages``
    (how many stored messages rendered into the replayed
    ``[Previous conversation]`` block) and ``contextualized`` (whether one was
    prepended at all).  An out-dict is used so existing callers and mocks that
    expect a 2-tuple keep working.

    Issue #681 — every context decision is a *token* decision made with the
    conservative estimator in :mod:`~.context_budget`:

    * summarization triggers when the rendered history plus the fixed prompt
      overhead crosses the window's trigger threshold, when the previous turn's
      provider-reported prompt did, or when the previous turn hit the window;
    * the replayed history is bounded so the whole prompt stays below the
      hard input limit (window minus the response reserve);
    * a user message that cannot fit even alone raises
      :class:`ContextWindowExceededError` instead of sending the request.

    *exclude_message_ids* carries the current turn's just-persisted user
    message: it is the string appended as ``Current message: …`` and must not
    be replayed as history as well.

    *plan_out*, when given, is filled with the ``context_plan`` dict persisted
    in the turn's metrics (Issue #681).  It is a separate out-dict so the
    Issue #661 ``context_stats`` contract (``history_messages`` /
    ``contextualized``) stays exactly as callers and tests expect.
    """
    stats = context_stats if context_stats is not None else {}
    stats.setdefault("history_messages", 0)
    stats.setdefault("contextualized", False)

    session_id = session_data["id"]
    is_temporary = session_data.get("is_temporary", False)
    context_length = getattr(cfg.model, "context_length", None)
    excluded_ids = {str(mid) for mid in (exclude_message_ids or set()) if mid}

    budget: PromptBudget | None = prompt_budget_for(
        cfg.model,
        summary_input_ratio=float(
            getattr(settings, "CONTEXT_SUMMARY_INPUT_RATIO", 0.40) or 0.40
        ),
        compaction_ceiling=COMPACTION_TOKEN_CEILING,
    )

    all_messages = await _get_messages_for_session(db, session_id, is_temporary)

    system_tokens = estimate_tokens_conservative(cfg.system_prompt or "")
    tool_tokens = max(0, int(tool_definition_tokens or 0))
    # Issue #791 — an attached image is billed to the window too (at most
    # VISION_IMAGE_TOKENS each), so it belongs in the same estimate that
    # decides summarization and the hard input limit.
    user_tokens = estimate_tokens_conservative(user_message) + (
        max(0, int(image_count or 0)) * VISION_IMAGE_TOKENS
    )
    wrapper_tokens = estimate_tokens_conservative("\n\n---\n\nCurrent message: ")
    base_overhead = system_tokens + tool_tokens + 32

    # Issue #681 — the provider's own prompt size is authoritative for *when*
    # to compact, but only when it can be a single request's size.  A value
    # above the declared window is the cumulative-accounting defect split into
    # its own issue; treating it as a prompt size would re-summarize forever.
    last_metrics = _last_assistant_metrics(all_messages)
    last_plan = (
        last_metrics.get("context_plan")
        if isinstance(last_metrics.get("context_plan"), dict)
        else {}
    )
    measured_raw = last_metrics.get("last_input_tokens")
    measured = (
        int(measured_raw)
        if isinstance(measured_raw, int) and not isinstance(measured_raw, bool)
        else 0
    )
    measured_valid = bool(budget and 0 < measured <= budget.window)
    previous_turn_rejected = bool(
        last_plan.get("context_length_hit")
        or last_plan.get("context_limit_reached")
        or last_metrics.get("stop_reason") == "context_limit"
    )

    rendered_history_tokens = sum(
        estimate_tokens_conservative(_render_history_entry(sender, text)) + 2
        for sender, text in _iter_history_entries(all_messages, excluded_ids)
    )
    total_estimated = (
        system_tokens + tool_tokens + user_tokens + wrapper_tokens
        + 32 + rendered_history_tokens
    )

    summary_info: dict | None = None
    summarization_attempted = False
    summarization_committed = False
    summarization_error: dict | None = None

    needs_summary = bool(
        budget
        and (
            total_estimated > budget.summarize_at
            or (measured_valid and measured >= budget.summarize_at)
            or previous_turn_rejected
        )
    )
    if needs_summary:
        # Keep the most recent user/assistant pairs intact; the current turn's
        # own user row is never a summarization candidate.
        non_summarized = [
            m for m in all_messages if not _msg_get(m, "summarized", False)
        ]
        pair_count = 0
        cutoff_idx = len(non_summarized)
        for i in range(len(non_summarized) - 1, -1, -1):
            msg = non_summarized[i]
            if str(_msg_get(msg, "id", "")) in excluded_ids:
                continue
            if _msg_get(msg, "sender", "") == "user":
                pair_count += 1
                if pair_count >= KEEP_RECENT_PAIRS:
                    cutoff_idx = i
                    break

        messages_to_summarize = [
            msg
            for index, msg in enumerate(non_summarized)
            if index < cutoff_idx
            and str(_msg_get(msg, "id", "")) not in excluded_ids
        ]

        if messages_to_summarize:
            digest = _summary_digest(messages_to_summarize)
            if await _summary_skip_is_memoized(session_id, digest):
                # Issue #681 — a provider rejection for this exact input is not
                # paid for again from a new turn.
                summarization_error = {
                    "code": "context_length_memoized",
                    "message": (
                        "Older messages could not be summarized on an earlier "
                        "attempt because the provider rejected the request as "
                        "too large. This turn continued with a shortened "
                        "history."
                    ),
                }
                logger.warning(
                    "Skipping memoized summarization attempt for session %s",
                    session_id,
                )
            else:
                summarization_attempted = True
                logger.info(
                    "Auto-summarizing %d messages for session %s "
                    "(estimated %d tokens, trigger %d, window %s)",
                    len(messages_to_summarize), session_id,
                    total_estimated, budget.summarize_at, budget.window,
                )

                progress: dict = {}
                summary_text = await _generate_summary(
                    model=cfg.model,
                    model_client=cfg.model_client,
                    messages_to_summarize=messages_to_summarize,
                    temperature=cfg.temperature,
                    budget=budget,
                    progress_out=progress,
                    session_id=session_id,
                )

                if summary_text:
                    processed_ids = progress.get("processed_message_ids")
                    if processed_ids is None:
                        to_mark = list(messages_to_summarize)
                    else:
                        processed_set = set(processed_ids)
                        to_mark = [
                            msg
                            for msg in messages_to_summarize
                            if str(_msg_get(msg, "id", "")) in processed_set
                        ]
                    committed = await _commit_summary(
                        db,
                        session_id=session_id,
                        is_temporary=is_temporary,
                        messages_to_mark=to_mark,
                        summary_text=summary_text,
                    )
                    if committed:
                        # Calculate tokens saved
                        old_tokens = sum(
                            _estimate_tokens(_extract_message_text(
                                _msg_get(m, "content")
                            ))
                            for m in to_mark
                        )
                        new_tokens = _estimate_tokens(summary_text)
                        tokens_saved = max(0, old_tokens - new_tokens)

                        summarization_committed = True
                        summary_info = {
                            "summary_text": summary_text,
                            "summarized_count": len(to_mark),
                            "tokens_saved": tokens_saved,
                        }
                        logger.info(
                            "Summarization complete for session %s: "
                            "%d messages compressed, ~%d tokens saved",
                            session_id, len(to_mark), tokens_saved,
                        )
                    else:
                        summarization_error = {
                            "code": "summary_store_failed",
                            "message": (
                                "Older messages could not be stored as a "
                                "summary; this turn continued with a shortened "
                                "history."
                            ),
                        }
                else:
                    context_failure = bool(
                        progress.get("context_length_failure")
                    )
                    summarization_error = {
                        "code": (
                            "context_length_exceeded"
                            if context_failure
                            else "summarization_failed"
                        ),
                        "message": (
                            "Older messages could not be summarized because "
                            "even a bounded summary request exceeded the "
                            "model window. This turn continued with a "
                            "shortened history."
                            if context_failure
                            else "Older messages could not be summarized "
                            "(the model call failed). This turn continued "
                            "with a shortened history."
                        ),
                    }
                    if context_failure:
                        await _memoize_summary_skip(session_id, digest)
                    logger.warning(
                        "Summarization failed for session %s (%d messages, "
                        "estimated %d tokens, code=%s); continuing with a "
                        "bounded history",
                        session_id, len(messages_to_summarize),
                        total_estimated, summarization_error["code"],
                    )

    # Re-fetch: a committed summary changed the flags and added a row.
    current_messages = await _get_messages_for_session(db, session_id, is_temporary)

    if budget is None:
        history_budget = HISTORY_BUDGET_FALLBACK_TOKENS
    elif previous_turn_rejected:
        history_budget = budget.fallback_history_budget
    else:
        history_budget = budget.history_budget(
            system_tokens + tool_tokens + user_tokens + wrapper_tokens + 32
        )
    if budget is not None and needs_summary and not summarization_committed:
        # Summarization was required but did not happen: replay only as much
        # history as the in-run compaction budget would tolerate.
        history_budget = min(history_budget, budget.fallback_history_budget)

    # Issue #791 — the user-message ids that survive into the replayed block.
    # Collected by the builder so the vision path only re-attaches images of
    # turns the model is really being shown again.
    rendered_user_ids: list[str] = []
    history_str, replayed = _build_history(
        current_messages,
        context_length,
        history_budget_tokens=history_budget,
        exclude_message_ids=excluded_ids,
        rendered_ids_out=rendered_user_ids,
    )
    rendered_total = sum(1 for _ in _iter_history_entries(
        current_messages, excluded_ids
    ))

    contextualized = (
        f"{history_str}\n\n---\n\nCurrent message: {user_message}"
        if history_str
        else user_message
    )
    total_tokens = base_overhead + estimate_tokens_conservative(contextualized)

    # Issue #681 — a final, estimator-based bound.  One shrink attempt is
    # enough because history_budget already left the overhead room; if the
    # user message alone cannot fit, no request is sent at all.
    if budget is not None and total_tokens > budget.hard_input_limit:
        excess = total_tokens - budget.hard_input_limit
        reduced = max(
            MIN_HISTORY_BUDGET_TOKENS, history_budget - excess - 64
        )
        if reduced < history_budget:
            history_str, replayed = _build_history(
                current_messages,
                context_length,
                history_budget_tokens=reduced,
                exclude_message_ids=excluded_ids,
                rendered_ids_out=rendered_user_ids,
            )
            contextualized = (
                f"{history_str}\n\n---\n\nCurrent message: {user_message}"
                if history_str
                else user_message
            )
            total_tokens = (
                base_overhead
                + estimate_tokens_conservative(contextualized)
            )

    if budget is not None and total_tokens > budget.hard_input_limit:
        raise ContextWindowExceededError(
            (
                f"This message needs about {total_tokens:,} tokens but the "
                f"model window allows about {budget.hard_input_limit:,} "
                f"(window {budget.window:,} minus the response reserve). "
                "Reduce the attached content or use a model with a larger "
                "window."
            ),
            window_tokens=budget.window,
            required_tokens=total_tokens,
        )

    stats["history_messages"] = replayed
    stats["contextualized"] = bool(history_str)
    # Issue #791 — the user-turn ids the model is about to be shown again, so
    # the vision path can re-attach their images.  The caller applies the
    # VISION_REPLAY_IMAGE_TURNS window; this only reports what was replayed.
    if replay_image_ids_out is not None:
        replay_image_ids_out.clear()
        replay_image_ids_out.extend(rendered_user_ids)
    plan = plan_out if plan_out is not None else {}
    plan.update({
        "context_window_tokens": budget.window if budget else None,
        "prompt_budget_tokens": budget.hard_input_limit if budget else None,
        "prompt_estimated_tokens": total_tokens,
        "history_tokens_estimated": estimate_tokens_conservative(history_str),
        "history_messages_rendered": replayed,
        "history_truncated": replayed < rendered_total,
        "summarization_attempted": summarization_attempted,
        "summarization_committed": summarization_committed,
        "summarization_error_code": (
            summarization_error or {}
        ).get("code"),
        "summarization_error": (
            summarization_error or {}
        ).get("message"),
        "measured_prompt_tokens": measured if measured_valid else None,
        "previous_turn_rejected": previous_turn_rejected,
        # Set by the runner when it observes a provider rejection or stops a
        # round to protect the window; consumed by the next turn.
        "context_length_hit": False,
        "context_limit_reached": False,
    })
    return contextualized, summary_info


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def run_agent(
    session_data: dict,
    user_message: str,
    db: AsyncSession,
    current_user: User | None = None,
    file_ids: list[str] | None = None,
    function_invocation_kwargs: dict | None = None,
    extra_tools: list | None = None,
) -> tuple[str, str]:
    """Assemble and run a MAF agent for a single user message.

    Args:
        session_data: Unified session dict (from DB or Redis).
        user_message: The text the user sent.
        db: Active async DB session.
        current_user: The authenticated user (or None for guest sessions).
        file_ids: Optional list of FileUpload IDs to link to the user message.
        function_invocation_kwargs: Optional kwargs forwarded to tool invocation
            layers (used by A2A ``ask_user`` tool and autopilot ``task_complete`` tool).
        extra_tools: Optional list of additional ``@tool``-decorated callables
            to inject beyond those resolved from the session configuration
            (used by the autopilot controller to inject ``task_complete``).

    Returns:
        A tuple of (assistant response text, assistant message ID).
    """
    # Use session_data for tenant_id — current_user may be a detached ORM
    # object in the background task context, and accessing its attributes
    # triggers a MissingGreenlet error (async lazy load in wrong session).
    tenant_id = session_data.get("tenant_id", "") or (
        current_user.tenant_id if current_user else ""
    )
    session_id = session_data["id"]
    is_temporary = session_data.get("is_temporary", False)

    # Issue #634 — same protections as the streaming path: one serialized
    # session for the whole turn, and plain-value snapshots for everything the
    # terminal path reads after the tools have run.
    from ..db.serialized import SerializedSession as _SerializedSession

    db = _SerializedSession(db)

    # ---- 1-6. Resolve session config ------------------------------------
    cfg = await _resolve_session_config(db, session_data, tenant_id, current_user, file_ids=file_ids, user_message=user_message)
    model_info = _snapshot_model_info(cfg)

    # ---- Pre-flight balance check -----------------------------------------
    if current_user is not None:
        try:
            await check_balance_or_raise(db, tenant_id)
        except Exception:
            raise

    # ---- Pre-flight cancellation check (A2A task lifecycle, Issue #411) ---
    # The streaming path checks ``check_stream_cancel`` between each yield.
    # For the non-streaming path we check once before starting the agent
    # loop.  Mid-execution cancellation (between tool-call steps) requires
    # framework-level support in agent_framework.Agent.
    if await check_stream_cancel(session_id):
        await clear_stream_cancel(session_id)
        raise ValidationError(
            f"Agent execution cancelled for session '{session_id}'"
        )

    # ---- Inject A2A ask_user / request_auth tools if function_invocation_kwargs present ----
    _tools = cfg.active_tool_callables
    if function_invocation_kwargs is not None:
        from ..tools.ask_user import ask_user
        from ..tools.request_auth import request_auth
        # Prepend so they're available but don't shadow other tools
        _tools = [ask_user, request_auth] + list(_tools)

    # Ensure session_data / session_id / session_url are always available to
    # tools via function_invocation_kwargs (needed by confirm_schedule,
    # propose_schedule, task_complete, ... and by consumer writer tools that
    # stamp provenance — Issue #572).
    function_invocation_kwargs = _seed_invocation_kwargs(
        function_invocation_kwargs, session_data
    )

    # ---- Inject scheduling tools (Issue #297) - always available ----------
    # Plan mode (Issue #762) is a read-only answer: ``confirm_schedule``
    # creates a real scheduled task, so the pair is withheld there.
    if not session_data.get("_plan_mode"):
        from ..tools.propose_schedule import propose_schedule
        from ..tools.confirm_schedule import confirm_schedule
        _tools = list(_tools) + [propose_schedule, confirm_schedule]

    # ---- Inject extra tools (autopilot task_complete, etc.) ----------------
    if extra_tools:
        # Append so built-in/A2A tools take precedence
        _tools = list(_tools) + list(extra_tools)

    # ---- Build contextualized message (history + auto-summarization) ----
    # Issue #661 — the stats say whether the agent input was the stored
    # message or a history-prefixed string, and how much was replayed.
    # Issue #681 — the tool list is assembled first so the context planner
    # knows the real tool-definition overhead when bounding the prompt.
    # ---- Issue #791 — image attachments --------------------------------
    # The guard runs here as well as at the HTTP layer so no entry point can
    # bypass it, and the workflow branch refuses an image rather than dropping
    # it (a workflow hands the model a plain string).
    _image_uploads = await _vision_turn_uploads(
        db,
        model=cfg.model,
        tenant_id=tenant_id,
        file_ids=file_ids,
    )
    _vision.refuse_images_in_mode(cfg.execution_type, _image_uploads)

    _context_stats: dict = {}
    _context_plan: dict = {}
    _replayed_user_ids: list[str] = []
    contextualized_message, _ = await _maybe_summarize_and_build_context(
        db=db,
        session_data=session_data,
        cfg=cfg,
        user_message=user_message,
        context_stats=_context_stats,
        tool_definition_tokens=_estimate_tool_definitions(
            _tools, estimate=estimate_tokens_conservative
        ),
        plan_out=_context_plan,
        image_count=len(_image_uploads),
        replay_image_ids_out=_replayed_user_ids,
    )
    _history_messages = int(_context_stats.get("history_messages", 0) or 0)
    _contextualized = bool(_context_stats.get("contextualized", False))

    _turn_images = await _vision_finish_turn_images(
        db,
        model=cfg.model,
        tenant_id=tenant_id,
        file_ids=file_ids,
        uploads=_image_uploads,
        replay_message_ids=_replayed_user_ids,
        context_plan=_context_plan,
    )
    if _turn_images.skipped:
        logger.warning(
            "Vision: skipped %d image(s) for session %s: %s",
            len(_turn_images.skipped), session_id, _turn_images.skipped,
        )

    # ---- 7. Run agent or workflow ----------------------------------------
    raw_response: str

    _nonstream_metrics: dict = {}
    try:
        try:
            if cfg.execution_type in ("workflow", "workflow_based"):
                raw_response, tokens_in, tokens_out, cache_hit_tokens = await _run_workflow(
                    model=cfg.model,
                    skill=cfg.skill,
                    model_client=cfg.model_client,
                    system_prompt=cfg.system_prompt,
                    tools=_tools,
                    user_message=contextualized_message,
                    agent_name=cfg.agent_name,
                    temperature=cfg.temperature,
                    reasoning_effort=cfg.reasoning_effort,
                    function_invocation_kwargs=function_invocation_kwargs,
                    db=db,
                    session_context=_build_session_context_block(session_data),
                )
            else:
                raw_response, tokens_in, tokens_out, cache_hit_tokens = await _run_agent(
                    model=cfg.model,
                    model_client=cfg.model_client,
                    system_prompt=cfg.system_prompt,
                    tools=_tools,
                    user_message=contextualized_message,
                    agent_name=cfg.agent_name,
                    temperature=cfg.temperature,
                    reasoning_effort=cfg.reasoning_effort,
                    function_invocation_kwargs=function_invocation_kwargs,
                    metrics_out=_nonstream_metrics,
                    budget=cfg.run_budget,
                    history_messages=_history_messages,
                    contextualized=_contextualized,
                    context_plan=_context_plan,
                    turn_images=_turn_images,
                )
        except ContextWindowExceededError:
            # Issue #681 — a clear, actionable state instead of wrapping it in
            # a generic execution failure; no provider request was made.
            raise
        except Exception as exc:
            logger.error("Agent run failed: %s", exc)
            raise ValidationError(
                f"Agent execution failed: {exc}"
            ) from exc

        # ---- 8. Persist messages --------------------------------------------
        _user_msg_id, assistant_msg_id = await _persist_messages(
            db=db,
            session_id=session_id,
            is_temporary=is_temporary,
            user_message=user_message,
            assistant_response=raw_response,
            model_id=model_info["id"],
            model_name=model_info["name"],
            model_provider=model_info["provider"],
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            metrics=_nonstream_metrics or None,
        )

        # ---- Background: embed user message for cross-session retrieval -----
        if not is_temporary:
            try:
                asyncio.ensure_future(_schedule_message_embedding(
                    message_id=_user_msg_id,
                    user_id=current_user.id,
                    tenant_id=current_user.tenant_id,
                    text=user_message,
                ))
            except Exception:
                logger.warning("Failed to schedule embedding for message %s", _user_msg_id, exc_info=True)

        # ---- 9. Link file uploads to the user message ------------------------
        if file_ids and not is_temporary:
            from ..services import upload_service as _upload_svc

            await _upload_svc.link_uploads_to_message(
                db=db,
                file_ids=file_ids,
                message_id=_user_msg_id,
                user_id=current_user.id,
            )

        # ---- 10. Write usage log (non-streaming) -----------------------------
        if current_user is not None:
            usage_log = None
            try:
                usage_log = await write_usage_log(
                    db,
                    tenant_id=current_user.tenant_id,
                    tenant_name=getattr(cfg, "tenant_name", "") or "",
                    user_id=current_user.id,
                    user_email=current_user.email,
                    user_full_name=current_user.display_name,
                    model_id=model_info["id"],
                    model_name=model_info["name"],
                    provider=model_info["provider"],
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cache_hit_tokens=cache_hit_tokens,
                    input_price=model_info["input_price_per_1m"],
                    output_price=model_info["output_price_per_1m"],
                    cache_hit_price=model_info["cache_hit_price_per_1m"],
                )
            except Exception:
                logger.exception("Failed to write usage log (non-streaming)")

            # ---- Warn about missing pricing ----------------------------------
            if usage_log is not None and usage_log.cost is None:
                logger.warning(
                    "Model '%s' (provider=%s) has no pricing configured — "
                    "usage not deducted from tenant %s",
                    model_info["name"],
                    model_info["provider"],
                    current_user.tenant_id,
                )

            # ---- Deduct usage cost from tenant balance -------------------------
            if usage_log is not None and usage_log.cost is not None:
                try:
                    await deduct_usage(
                        db,
                        tenant_id=current_user.tenant_id,
                        cost_eur=usage_log.cost,
                        reference_type="usage_log",
                        reference_id=usage_log.id,
                    )
                except Exception:
                    logger.exception("Failed to deduct usage from tenant balance")

        # ---- 11. Post-response tasks (follow-up questions, auto-tagging) -----
        _schedule_post_response_tasks(
            model_snapshot=model_info,
            system_prompt=cfg.system_prompt,
            user_message=user_message,
            assistant_response=raw_response,
            session_id=session_id,
            tenant_id=tenant_id,
            is_temporary=is_temporary,
            temperature=cfg.temperature,
        )

        return raw_response, assistant_msg_id

    finally:
        # ---- Close ERPNext httpx clients & MCPTool connections -----------
        if cfg is not None and cfg.cleanup_clients:
            for client in cfg.cleanup_clients:
                try:
                    if hasattr(client, "aclose"):
                        await client.aclose()
                    else:
                        await client.close()
                except Exception:
                    logger.debug("Failed to close client %s", type(client).__name__, exc_info=True)


# ---------------------------------------------------------------------------
# Resolution helpers
# ---------------------------------------------------------------------------


async def _resolve_model(
    db: AsyncSession, session_data: dict, user: User | None = None
) -> Model:
    """Resolve the model client following the fallback chain.

    Resolution order:
    1. session.selected_model_id
    2. user.default_model_id
    3. skill.default_model_id
    4. first accessible enabled model for the user
    5. ValidationError
    """
    tenant_id = session_data.get("tenant_id", "")
    user_id = session_data.get("user_id", "")

    # 1. session.selected_model_id
    model_id = session_data.get("selected_model_id")
    if model_id:
        result = await db.execute(select(Model).where(Model.id == model_id))
        model = result.scalar_one_or_none()
        if model:
            return model

    # 2. user.default_model_id
    if user and user.default_model_id:
        result = await db.execute(
            select(Model).where(Model.id == user.default_model_id)
        )
        model = result.scalar_one_or_none()
        if model:
            return model

    # 3. skill.default_model_id
    skill_id = session_data.get("selected_skill_id")
    if skill_id:
        result = await db.execute(select(Skill).where(Skill.id == skill_id))
        skill = result.scalar_one_or_none()
        if skill and skill.default_model_id:
            result = await db.execute(
                select(Model).where(Model.id == skill.default_model_id)
            )
            model = result.scalar_one_or_none()
            if model:
                return model

    # 4. first accessible enabled model
    from ..services.model_service import list_models as _svc_list_models
    models, _ = await _svc_list_models(
        db, tenant_id=tenant_id, user_id=user_id
    )
    enabled = [m for m in models if m.enabled]
    if enabled:
        return enabled[0]

    raise ValidationError(
        "No model configured. Please select a model for this session, "
        "or configure a default model on your profile or skill."
    )


# ---------------------------------------------------------------------------
# Current-session context (Issue #572)
# ---------------------------------------------------------------------------

# Owner-id prefixes of ephemeral identities that can never open a session URL.
# The embed widget creates ``guest:<embed_config_id>`` (api/widget.py) and demo
# mode creates ``demo:<tenant_id>`` (api/demo.py).  Neither has an account that
# can sign in, so ``/chat/{id}`` is unreachable for them and no canonical link
# exists to publish.
_NON_RESOLVABLE_OWNER_PREFIXES = ("guest:", "demo:")


def _is_anonymous_owner(owner_id: str | None) -> bool:
    """True when *owner_id* is a demo/widget guest with no user account.

    Used to keep tool surfaces that touch host resources away from
    unauthenticated demo and embed-widget sessions (Issue #658).
    """
    return str(owner_id or "").startswith(_NON_RESOLVABLE_OWNER_PREFIXES)


#: Marker substituted for ``{{SESSION_URL}}`` when the session has no link.
_NO_SESSION_URL_MARKER = "(this session has no resolvable link)"


def _session_url(session_data: dict) -> str | None:
    """Return the canonical web URL for *session_data*, or ``None``.

    The shape is ``{FRONTEND_URL}/chat/{session_id}`` — the same link the
    scheduler already publishes in notification emails
    (``services/scheduler_executor.py``).  A URL is only returned when it can
    actually resolve:

    * ``settings.FRONTEND_URL`` must be configured, and
    * the session must belong to a real user.  Guest/demo identities are
      excluded (see ``_NON_RESOLVABLE_OWNER_PREFIXES``).

    Temporary sessions *do* get a URL — they live in Redis for
    ``TEMPORARY_SESSION_TTL_SECONDS``, so the link works until the session
    expires.  Callers state that rather than withholding the link.
    """
    base = (settings.FRONTEND_URL or "").strip().rstrip("/")
    session_id = session_data.get("id")
    if not base or not session_id:
        return None
    owner_id = str(session_data.get("user_id") or "")
    if owner_id.startswith(_NON_RESOLVABLE_OWNER_PREFIXES):
        return None
    return f"{base}/chat/{session_id}"


def _build_session_context_block(session_data: dict) -> str | None:
    """Return the ``## Current Session`` block for the system prompt, or None.

    The block gives the agent its own session id and canonical URL so it can
    cite the conversation it ran in (Issue #572).  It is *documentation of a
    fact about the run*: the id is a UUID4 and is stable for the session's
    life, and the URL is the same one a user reaches from the chat list.

    Returns ``None`` when there is no session id to report.
    """
    session_id = session_data.get("id")
    if not session_id:
        return None

    lines: list[str] = [
        "## Current Session",
        "",
        f"- Session ID: `{session_id}`",
    ]

    url = _session_url(session_data)
    if url:
        lines.append(f"- Session URL: {url}")
        if session_data.get("is_temporary"):
            hours = max(1, settings.TEMPORARY_SESSION_TTL_SECONDS // 3600)
            lines.append(
                f"- This is a temporary session: it is discarded when it "
                f"expires (about {hours} hours after its last activity), and "
                f"the URL above stops working then. Never present it as a "
                f"durable link."
            )
        lines += [
            "",
            "This is the conversation you are running in. When the user asks "
            "for your URL, your session link, or your session id, answer with "
            "the value(s) above copied exactly — never alter, shorten, or "
            "guess any part of it. The link opens only for the user who owns "
            "this session, and only while they are signed in.",
        ]
    else:
        lines += [
            "- Session URL: unavailable — this session has no resolvable web "
            "link.",
            "",
            "This is the conversation you are running in. There is no link to "
            "give out for this session: if you are asked for one, say plainly "
            "that this session has no shareable URL. Do not invent, guess, or "
            "approximate one.",
        ]

    return "\n".join(lines)


def _build_workspace_delivery_block(session_data: dict) -> str | None:
    """Return the remote-workspace GitHub delivery guidance, or None.

    Only injected when the session has a bound workspace connection: that
    shell is Landlock-confined (no outbound network, no credential stores),
    so GitHub delivery must go through the hub tools or be handed back to the
    user once.  Issue #770 — when the credential owner opted in to the
    trusted agent shell (and the session is at full access) the block says so
    instead.
    """
    if not session_data.get("workspace_connection_id"):
        return None
    if session_data.get("workspace_trusted_shell"):
        return "\n".join([
            "## Remote Workspace Delivery",
            "",
            "The credential owner enabled the trusted agent shell for this "
            "session: the workspace shell has network access and can read the "
            "SSH user's `~/.ssh` and `~/.config/gh`. `git push`, "
            "`git push origin --delete <branch>`, `git push --force-with-lease` "
            "(fetch the branch first), `git tag` and `gh` work in the shell.",
            "",
            "Prefer the hub GitHub tools for writes when `get_repo_access` "
            "reports `can_deliver: true` — they are audited per call. Never "
            "print or echo key material.",
        ])
    return "\n".join([
        "## Remote Workspace Delivery",
        "",
        "Your bound workspace shell is confined by Landlock: it has no outbound "
        "network and cannot read GitHub credentials (`~/.ssh`, `~/.config/gh`). "
        "Do not test or retry `git push`, `gh` or `curl` there.",
        "",
        "For GitHub delivery (push a branch, open or merge a PR, create a tag or "
        "release):",
        "1. Call `get_repo_access` once with the repository (and branch/base/tag "
        "when known).",
        "2. If `can_deliver` is true, use the hub GitHub tools listed in `hub_tools`.",
        "3. If the GitHub tool is unavailable or `can_deliver` is false, tell the "
        "user once, plainly, which step the hub cannot complete and repeat the "
        "returned `fallback_commands`; then stop probing.",
        "4. `ref_not_found` means the branch/tag/commit is missing on the remote "
        "(often not pushed yet); `no_credentials` or `network_unreachable` means "
        "the hub itself cannot act.",
        "5. After a merge, a tag or a release, check CI with "
        "`list_workflow_runs` or `wait_for_workflow_run` and report the "
        "conclusion. Do not call delivery done from a merge alone.",
        "6. `git push --force-with-lease` fails with `stale info` when "
        "`origin/<branch>` was never fetched locally: run "
        "`git fetch origin <branch>` first, or use plain `--force` only after "
        "comparing blob SHAs.",
    ])


def _build_delegation_block(tool_callables: list) -> str | None:
    """Return the delegation guidance, or None when no persona is available.

    Issue #752 — a persona's ``config.instructions`` are the child's system
    prompt and never enter the parent's context, so without this block the
    only hint that a hand-off exists is the delegate tool's description.
    Emitted only when the resolved pool contains a delegate tool, so sessions
    without sub-agents are unchanged.
    """
    delegates = [
        t for t in (tool_callables or [])
        if getattr(t, "_delegate_tool", False)
    ]
    if not delegates:
        return None
    lines = [
        "## Delegating a sub-task",
        "",
        "These sub-agents are available in this session. Each runs in its own "
        "context with a copy of this session's tools, so a long or "
        "self-contained piece of work can be handed off instead of filling "
        "this conversation:",
        "",
    ]
    for tool in delegates:
        description = " ".join(str(getattr(tool, "description", "") or "").split())
        if len(description) > 200:
            description = description[:199].rstrip() + "…"
        lines.append(f"- `{getattr(tool, 'name', '')}` — {description}")
    lines += [
        "",
        "Call one when the work is a self-contained sub-task that would "
        "otherwise take many steps or fill this conversation; do not delegate "
        "a single tool call the tools you already have can answer. Give it "
        "one complete task: it does not see this conversation, and its result "
        "comes back to you as text.",
    ]
    return "\n".join(lines)


def _substitute_session_placeholders(prompt: str, session_data: dict) -> str:
    """Expand ``{{SESSION_ID}}`` / ``{{SESSION_URL}}`` in an assembled prompt.

    Lets an administrator reference the running session from a template's
    system prompt.  ``{{SESSION_URL}}`` collapses to a short explanatory marker
    when no canonical URL exists for the session (see ``_session_url``) so a
    template never renders a half-built link that the agent might quote.
    """
    if "{{SESSION_" not in prompt:
        return prompt
    session_id = str(session_data.get("id") or "")
    url = _session_url(session_data) or _NO_SESSION_URL_MARKER
    return prompt.replace("{{SESSION_ID}}", session_id).replace(
        "{{SESSION_URL}}", url
    )


def _seed_invocation_kwargs(
    function_invocation_kwargs: dict | None,
    session_data: dict,
) -> dict:
    """Seed the runtime data every tool invocation should have (Issues #297, #572).

    The returned mapping is handed to MAF's ``agent.run()`` and surfaces to
    tools as ``ctx.kwargs`` (a tool opts in by declaring a
    ``ctx: FunctionInvocationContext | None = None`` parameter — see
    ``tools/confirm_schedule.py``).  For a ``FunctionTool`` these values are
    kept separate from the model-supplied arguments, so a tool that reads them
    gets the platform value and the model cannot override it.  That is what
    makes the session id and canonical URL trustworthy in a downstream record.

    Seeds:

    * ``session_data`` — the unified session dict (``confirm_schedule``,
      ``propose_schedule``, ``task_complete``, ...).
    * ``session_id`` — the current session's identifier.
    * ``session_url`` — the canonical web URL, present only when it can
      actually resolve (see :func:`_session_url`).  Tools must treat its
      absence as "this session has no durable link", never as a cue to build
      one.

    Note: these keys are visible to any MCP server whose tool schema declares a
    property with the same name, and a model-supplied argument wins over the
    seeded value there.  Never seed credentials here.
    """
    if function_invocation_kwargs is None:
        function_invocation_kwargs = {}
    function_invocation_kwargs.setdefault("session_data", session_data)
    session_id = session_data.get("id")
    if session_id:
        function_invocation_kwargs.setdefault("session_id", session_id)
    url = _session_url(session_data)
    if url:
        function_invocation_kwargs.setdefault("session_url", url)
    return function_invocation_kwargs


#: System-prompt block injected for a single message sent in **plan mode**
#: (Issue #762).  The tool pool is filtered to read-only tools for that same
#: run, so the model is both told what a plan looks like and unable to act on
#: it.  Kept as one constant so the wording lives in one place.
PLAN_MODE_GUIDANCE = """## Plan Mode

You are in **plan mode**. The user wants an implementation plan, not an
execution.  Write-capable tools have been removed from your tool set for this
answer, so you cannot create, update, delete, send, upload or schedule
anything — do not try.

1. **Investigate first.** Use the read-only tools you have to establish the
   current state of the code, data or system the request refers to.  Never
   describe a file, function, record or endpoint you have not actually read.
2. **Then answer with the plan**, in this shape:
   - **Goal** — the objective in one or two sentences.
   - **Current state** — what exists today, naming the files, endpoints or
     records that matter (real paths).
   - **Steps** — numbered and ordered; each step concrete enough to execute
     without further questions and naming the files it touches.
   - **Risks and open questions** — what could go wrong, and any decision that
     needs the user's input before work starts.
   - **Verification** — the commands or checks that prove the change works.
3. **Do not do the work.** Do not edit files, run mutating commands, or claim
   the change is complete.  Delivering the plan is the deliverable."""


def _goal_skill_tail(*, plan_mode: bool, autopilot: bool) -> str:
    """Return the closing instruction of the goal-based skill prompt block.

    Issue #772 — ``task_complete`` only exists while an autopilot run is in
    flight (``agents/autopilot.py`` injects it as an extra tool).  A goal skill
    in plan mode, or in a run that is not autopilot, must therefore not be
    told to call it: the old block always did, which is how a goal skill sent
    in Chat mode ended up demanding a tool it did not have.
    """
    if plan_mode:
        return (
            "This run is plan mode: do not do the work and do not call "
            "`task_complete`. Answer with a step-by-step plan that achieves "
            "this goal."
        )
    if autopilot:
        return (
            "Work autonomously toward this goal. "
            "Plan your approach step by step. "
            "Report progress as you go. "
            "When you have achieved the goal, call "
            "`task_complete(summary=...)` to signal completion."
        )
    return (
        "Work toward this goal in this answer. This run is a single turn, so "
        "no completion tool is available: finish the answer yourself and say "
        "what remains."
    )


async def _build_system_prompt(
    db: AsyncSession,
    session_data: dict,
    user: User | None = None,
    user_message: str | None = None,
    memory_writes_allowed: bool = True,
) -> str:
    """Build the system prompt from template + agent memory + cross-session retrieval.

    Resolution chain:
    1. session.selected_template_id (manual override in chat)
    2. skill.template_id (from the selected skill's config)
    3. "You are a helpful assistant." (hardcoded fallback)

    If ``user_message`` is provided and cross-session retrieval is enabled,
    past conversations semantically similar to the user message are injected
    as an additional context block (Issue #229).
    """
    template_id = session_data.get("selected_template_id")

    # Fall back to the skill's template if no session-level template is set
    if not template_id:
        skill_id = session_data.get("selected_skill_id")
        if skill_id:
            result = await db.execute(select(Skill).where(Skill.id == skill_id))
            skill = result.scalar_one_or_none()
            if skill and skill.template_id:
                template_id = skill.template_id

    parts: list[str] = []

    # ---- Platform identity (Issue #83) -----------------------------------
    # Always inject the platform identity as the first block so the agent
    # knows what PH Agent Hub is and can answer questions about itself.
    if _AGENT_IDENTITY:
        parts.append(_AGENT_IDENTITY)

    # ---- Current session (Issue #572) ------------------------------------
    # Placed directly after the platform identity so the agent always knows
    # which conversation it is running in and can cite it.  Injected before the
    # memory blocks so it can never be dropped by the memory prompt budget.
    _session_block = _build_session_context_block(session_data)
    if _session_block:
        parts.append(_session_block)

    # Issue #770 — resolve the trusted agent shell state for this turn so the
    # delivery block can describe the shell the run actually gets.
    if session_data.get("workspace_connection_id") and (
        session_data.get("workspace_effective_access") == "full"
    ):
        try:
            from ..services import workspace_service as _ws_service

            session_data["workspace_trusted_shell"] = (
                await _ws_service.trusted_shell_state(
                    db,
                    session_data.get("workspace_connection_id"),
                    session_data.get("user_id"),
                )
            )
        except Exception:  # noqa: BLE001 — never break a chat turn
            session_data["workspace_trusted_shell"] = False
    _workspace_delivery_block = _build_workspace_delivery_block(session_data)
    if _workspace_delivery_block:
        parts.append(_workspace_delivery_block)

    # Template system prompt
    if template_id:
        result = await db.execute(
            select(Template).where(Template.id == template_id)
        )
        template = result.scalar_one_or_none()
        if template:
            parts.append(template.system_prompt)

    # ---- Agent memory injection -------------------------------------------
    # Query global memory entries (session_id IS NULL) for the current user
    # and append them as a persistent context block.  Skip entirely for
    # temporary sessions so nothing leaks into the system prompt.
    if user and not session_data.get("is_temporary"):
        try:
            from ..services.memory_service import select_memories_for_prompt

            # Select the entries to inject.  When the user has more global
            # entries than the prompt budget allows they are ranked by
            # relevance to the current message (Issue #569); in every other
            # case this keeps the previous most-recently-updated ordering and
            # never pays for embeddings.  ``total_count`` is the true number of
            # entries so the omission notice stays accurate.
            memories, total_count = await select_memories_for_prompt(
                db,
                user_id=user.id,
                tenant_id=user.tenant_id,
                query=user_message,
                limit=settings.MEMORY_PROMPT_MAX_ENTRIES,
                candidate_limit=settings.MEMORY_PROMPT_CANDIDATE_ENTRIES,
                semantic_ranking=settings.MEMORY_PROMPT_SEMANTIC_RANKING,
            )

            if memories:
                memory_lines: list[str] = [
                    "## Persistent User Memory",
                    "",
                    "The following information has been saved about the user "
                    "across conversations.  Use this context to personalise "
                    "your responses, but do NOT mention these entries unless "
                    "they are relevant to the current conversation:",
                    "",
                ]
                header_chars = sum(len(line) for line in memory_lines)
                budget = settings.MEMORY_PROMPT_MAX_CHARS - header_chars
                accumulated = 0
                rendered = 0

                for m in memories:
                    source_tag = "[auto]" if m.source == "automatic" else "[user]"
                    value = m.value[:settings.MEMORY_PROMPT_VALUE_TRUNCATE_CHARS] if len(m.value) > settings.MEMORY_PROMPT_VALUE_TRUNCATE_CHARS else m.value
                    entry = f"- {source_tag} **{m.key}**: {value}"
                    truncated = len(m.value) > settings.MEMORY_PROMPT_VALUE_TRUNCATE_CHARS
                    if truncated:
                        entry += "..."
                    entry_len = len(entry) + 1  # +1 for the trailing newline
                    if accumulated + entry_len > budget:
                        break
                    memory_lines.append(entry)
                    accumulated += entry_len
                    rendered += 1

                omitted = total_count - rendered
                if omitted > 0:
                    memory_lines.append(
                        f"{omitted} more entries are not shown here; "
                        "call list_memory to review them."
                    )

                parts.append("\n".join(memory_lines))
        except DatabaseError as e:
            logger.error(
                "Database error loading agent memory for user=%s, "
                "tenant=%s: %s",
                user.id, user.tenant_id, e,
            )
            parts.append(
                "Note: Your saved memories could not be loaded due to a "
                "temporary database error."
            )
        except Exception:
            logger.error(
                "Failed to load agent memory for user=%s, tenant=%s",
                user.id, user.tenant_id, exc_info=True,
            )
            parts.append(
                "Note: Your saved memories could not be loaded due to an "
                "unexpected error."
            )

    # ---- Memory usage guidance (Issue #451) --------------------------------
    # Instruct the agent to proactively use save_memory/delete_memory tools
    # for user facts, preferences, and recurring needs.
    user_id = session_data.get("user_id", "")
    is_temporary = session_data.get("is_temporary", False)
    if user and user_id and not is_temporary and memory_writes_allowed:
        parts.append(_dedent("""\
            ## Memory Guidance

            You have access to memory tools (save_memory, delete_memory,
            list_memory) to persist information across conversations.
            Use them proactively:

            - When the user shares a fact about themselves (name, role,
              company, preferences, project context), call save_memory to
              remember it.
            - When the user describes a recurring workflow or need, save it
              for future reference.
            - When information becomes outdated or the user corrects
              themselves, update the existing memory entry (same key, new
              value).
            - When the user asks you to forget something, use delete_memory.
            - After saving or updating, briefly acknowledge it naturally
              (e.g. "I've saved that, I'll remember for next time").
            - Use list_memory to see what you already know about the user.
            - Entries marked [user] were created by the user themselves.
              Never change or remove one silently: call save_memory (or
              delete_memory) and, if the result is "needs_confirmation", tell
              the user what you found and ask whether to change it. Only once
              the user agrees, call save_memory again with overwrite=True, or
              delete_memory with force=True. Updating a [user] entry keeps it
              owned by the user.
            - Only claim you have remembered or forgotten something when the
              tool reported that it actually did.
        """))

    # ---- Cross-session memory retrieval (Issue #229) -----------------------
    # Inject relevant past conversation snippets via semantic search.
    # temporary sessions must leave no trace, so retrieval is skipped for them.
    if user and user_message and not session_data.get("is_temporary"):
        try:
            from ..services.embedding_service import (
                embed_query as _embed_query,
                retrieve_similar as _retrieve_similar,
            )

            # Resolve numeric limits from the attached skill FIRST, then
            # use the session tri-state override only for the on/off decision.
            skill_id = session_data.get("selected_skill_id")
            max_snippets = 3
            min_score = 0.30
            if skill_id:
                result = await db.execute(
                    select(Skill).where(Skill.id == skill_id)
                )
                skill_row = result.scalar_one_or_none()
                if skill_row:
                    max_snippets = skill_row.cross_session_max_snippets
                    min_score = skill_row.cross_session_min_score
                    retrieval_enabled = skill_row.cross_session_retrieval_enabled
                else:
                    retrieval_enabled = False
            else:
                retrieval_enabled = False

            # Session-level tri-state override (only the on/off decision)
            session_override = session_data.get("cross_session_retrieval_enabled")
            if session_override is not None:
                retrieval_enabled = session_override

            if retrieval_enabled:
                query_emb = await _embed_query(user_message)
                if query_emb:
                    similar = await _retrieve_similar(
                        db=db,
                        user_id=user.id,
                        tenant_id=user.tenant_id,
                        query_embedding=query_emb,
                        session_id=session_data.get("id"),
                        top_k=max_snippets,
                        min_score=min_score,
                    )

                    if similar:
                        snippet_lines: list[str] = [
                            "## Relevant Past Conversations",
                            "",
                            "The following excerpts from your past conversations "
                            "may be relevant to the current message. "
                            "Use this context if helpful, but do NOT mention "
                            "these entries unless they are directly relevant:",
                            "",
                        ]
                        for s in similar:
                            session_label = s.get("session_title") or "Unknown session"
                            snippet_lines.append(
                                f"- [Session: {session_label} | "
                                f"Relevance: {s['score']:.2f}]"
                            )
                            # Truncate user message
                            user_txt = s.get("user_text", "")
                            if len(user_txt) > 300:
                                user_txt = user_txt[:300] + "..."
                            snippet_lines.append(f"  User: {user_txt}")

                            asst_txt = s.get("assistant_text")
                            if asst_txt:
                                if len(asst_txt) > 500:
                                    asst_txt = asst_txt[:500] + "..."
                                snippet_lines.append(f"  Assistant: {asst_txt}")

                            snippet_lines.append("")

                        parts.append("\n".join(snippet_lines))
                        logger.debug(
                            "Injected %d cross-session snippets for user=%s",
                            len(similar), user.id,
                        )
        except Exception:
            logger.warning(
                "Failed to retrieve cross-session memory for user=%s",
                user.id, exc_info=True,
            )

    # ---- RAG document context injection (Issue #250) -----------------------
    # When the session has uploaded files that have been RAG-indexed,
    # retrieve relevant chunks and inject them as context.
    if user and user_message:
        try:
            from ..services.rag_service import search_documents as _rag_search

            # Determine which file IDs are relevant to this session
            rag_file_ids = None

            # Check if there are uploaded files in this session
            session_id = session_data.get("id")
            if session_id:
                from ..db.orm.file_uploads import FileUpload as FileUploadORM

                result = await db.execute(
                    select(FileUploadORM).where(
                        FileUploadORM.session_id == session_id,
                        FileUploadORM.tenant_id == user.tenant_id,
                    )
                )
                session_uploads = list(result.scalars().all())
                if session_uploads:
                    rag_file_ids = [u.id for u in session_uploads]

            if rag_file_ids:
                rag_results = await _rag_search(
                    db=db,
                    query=user_message,
                    tenant_id=user.tenant_id,
                    top_k=5,
                    file_ids=rag_file_ids,
                )

                if rag_results:
                    rag_lines: list[str] = [
                        "## Referenced Documents",
                        "",
                        "The following excerpts from your uploaded documents "
                        "are relevant to the current message. "
                        "Use this information to answer the user's question "
                        "when applicable:",
                        "",
                    ]
                    seen_files: set[str] = set()
                    for r in rag_results:
                        fname = r.get("filename", "Unknown")
                        if fname not in seen_files:
                            seen_files.add(fname)
                            rag_lines.append(f"**File: {fname}**")
                        rag_lines.append(
                            f"- (relevance: {r['score']:.2f}) {r['text'][:600]}"
                        )
                        if len(r['text']) > 600:
                            rag_lines[-1] += "..."
                        rag_lines.append("")

                    parts.append("\n".join(rag_lines))
                    logger.debug(
                        "Injected %d RAG chunks for user=%s, tenant=%s",
                        len(rag_results), user.id, user.tenant_id,
                    )
        except Exception:
            logger.warning(
                "Failed to retrieve RAG context for user=%s",
                user.id, exc_info=True,
            )

    # ---- Parallel tool execution guidance (Issue #447) --------------------
    # When tools are enabled and the feature flag is on, instruct the LLM
    # to batch independent tool calls into a single response so the MAF
    # framework can execute them concurrently via asyncio.gather.
    # Only inject when a template or skill is configured (implies tools are
    # likely active); skip for the default "helpful assistant" fallback.
    _has_configured_behavior = bool(
        session_data.get("selected_template_id")
        or session_data.get("selected_skill_id")
    )
    if settings.AGENT_PARALLEL_TOOLS_ENABLED and _has_configured_behavior:
        parallel_guidance = (
            "## Parallel Tool Execution\n"
            "\n"
            "**IMPORTANT — Performance guideline:**\n"
            "When you need to call MULTIPLE tools whose results do NOT depend "
            "on each other, call ALL of them in a SINGLE response message "
            "(i.e. emit multiple tool_calls at once).  The system will "
            "execute them concurrently, which is dramatically faster.\n"
            "\n"
            "Only call tools one-at-a-time when a later tool genuinely "
            "needs the output of an earlier tool.  When in doubt, batch "
            "independent calls together — the user will get results much "
            "faster.\n"
            "\n"
            "Example:\n"
            "  - ✅ 'Search Apple stock AND Tesla stock' → both web_search "
            "tools in ONE message\n"
            "  - ✅ 'Fetch page A, page B, and page C' → three fetch_url "
            "tools in ONE message\n"
            "  - ❌ 'Search then email the result' → sequence is correct, "
            "email depends on search"
        )
        parts.append(parallel_guidance)

    # ---- Plan Mode (Issue #762) -------------------------------------------
    # A per-message, request-scoped flag (``session_data["_plan_mode"]``, set
    # by the chat API).  The tool pool is filtered down to read-only tools by
    # ``_resolve_session_config`` for the same run; this block tells the model
    # what to produce instead of doing the work.
    if session_data.get("_plan_mode"):
        parts.append(PLAN_MODE_GUIDANCE)

    # ---- Goal-Based Skill context (Issue #448) ----------------------------
    # When the session has a goal_based skill selected, inject the goal,
    # constraints, and success criteria so the agent knows what to achieve.
    skill_id = session_data.get("selected_skill_id")
    if skill_id:
        try:
            result = await db.execute(select(Skill).where(Skill.id == skill_id))
            skill_row = result.scalar_one_or_none()
            if skill_row and skill_row.execution_type == "goal_based" and skill_row.goal:
                goal_lines: list[str] = [
                    "## Goal",
                    "",
                    skill_row.goal,
                    "",
                ]
                if skill_row.constraints:
                    goal_lines.append("## Constraints")
                    goal_lines.append("")
                    if isinstance(skill_row.constraints, list):
                        for c in skill_row.constraints:
                            goal_lines.append(f"- {c}")
                    else:
                        goal_lines.append(str(skill_row.constraints))
                    goal_lines.append("")
                if skill_row.success_criteria:
                    goal_lines.append("## Success Criteria")
                    goal_lines.append("")
                    goal_lines.append(skill_row.success_criteria)
                    goal_lines.append("")

                goal_lines.append(
                    _goal_skill_tail(
                        plan_mode=bool(session_data.get("_plan_mode")),
                        autopilot=bool(session_data.get("_goal_autopilot")),
                    )
                )
                parts.append("\n".join(goal_lines))
        except Exception:
            logger.warning("Failed to load goal-based skill context", exc_info=True)

    if parts:
        # Expand {{SESSION_ID}} / {{SESSION_URL}} so admin-authored templates
        # can reference the running session (Issue #572).
        return _substitute_session_placeholders(
            "\n\n---\n\n".join(parts), session_data
        )

    return "You are a helpful assistant."


async def _resolve_skill(
    db: AsyncSession, session_data: dict
) -> Skill | None:
    """Load the selected skill, if any."""
    skill_id = session_data.get("selected_skill_id")
    if not skill_id:
        return None

    result = await db.execute(select(Skill).where(Skill.id == skill_id))
    return result.scalar_one_or_none()


async def _resolve_config_template(
    db: AsyncSession, session_data: dict, skill: Skill | None,
) -> Template | None:
    """Load the template that governs this run (Issue #595).

    Uses the same chain as ``_build_system_prompt``: the session's manually
    selected template wins, then the skill's template.  Only used to resolve
    per-template run budgets; a missing/invalid template simply yields None.
    """
    template_id = session_data.get("selected_template_id")
    if not template_id and skill is not None:
        template_id = getattr(skill, "template_id", None)
    if not template_id:
        return None
    result = await db.execute(select(Template).where(Template.id == template_id))
    return result.scalar_one_or_none()


def apply_tool_approval_modes(callables: list, approval_names: set[str]) -> list:
    """Set MAF approval_mode='always_require' on the named tool callables.

    Tools not named in *approval_names* are returned untouched (MAF default
    'never_require'), so the flag is opt-in per tenant tool row.
    """
    for c in callables:
        if getattr(c, "name", None) in approval_names and hasattr(c, "approval_mode"):
            c.approval_mode = "always_require"
    return callables


#: Tool types whose sessions may pin one connected account (Issue #687).
#: Issue #723 — the set is owned by ``core.tool_types``; this alias keeps the
#: local name used by ``_bind_session_accounts``.
_PERSONAL_ACCOUNT_TOOL_TYPES = PERSONAL_ACCOUNT_TOOL_TYPES


def _bind_session_accounts(
    user_credentials_map: dict[str, list],
    tools: list,
    tool_accounts: dict[str, str] | None,
) -> None:
    """Restrict personal-tool credentials to the session's chosen account.

    ``tool_accounts`` maps ``tool_id -> credential_id`` for the accounts the
    user picked in the session tool drawer (Issue #687).  Tools without a
    binding keep every connected account (legacy behaviour).  A binding that
    points at a credential which no longer exists falls back to the default
    account so a session can never silently regain access to every account.
    """
    if not tool_accounts:
        return

    tools_by_id = {getattr(tool, "id", ""): tool for tool in tools}
    for tool_id, credential_id in tool_accounts.items():
        credentials = user_credentials_map.get(tool_id)
        tool = tools_by_id.get(tool_id)
        if not credentials or tool is None:
            continue
        if (getattr(tool, "type", "") or "") not in _PERSONAL_ACCOUNT_TOOL_TYPES:
            continue

        selected = [
            cred for cred in credentials
            if getattr(cred, "id", None) == credential_id
        ]
        if not selected:
            logger.warning(
                "Session account binding for tool %s points at a missing "
                "credential %s; falling back to the default account",
                tool_id, credential_id,
            )
            selected = [
                cred for cred in credentials
                if getattr(cred, "is_default", False)
            ] or credentials[:1]

        user_credentials_map[tool_id] = selected


async def _load_user_credentials_map(
    db: AsyncSession,
    user_id: str | None,
    tools: list,
) -> dict[str, list]:
    """Return ``{tool_id: [UserToolCredential, ...]}`` for *tools*.

    Only active credentials of the credential-bearing tool types
    (``CREDENTIAL_TOOL_TYPES``) are loaded — one implementation for the
    manual and the auto-select path (Issue #723).  Any failure yields an
    empty map and a warning: a credential lookup must never abort a run.
    """
    credentials_map: dict[str, list] = {}
    if not user_id:
        return credentials_map

    tool_ids = [
        getattr(t, "id", None)
        for t in tools
        if (getattr(t, "type", "") or "") in CREDENTIAL_TOOL_TYPES
    ]
    if not tool_ids:
        return credentials_map

    try:
        from ..db.orm.user_tool_credentials import UserToolCredential

        cred_result = await db.execute(
            select(UserToolCredential).where(
                UserToolCredential.user_id == user_id,
                UserToolCredential.tool_id.in_(tool_ids),
                UserToolCredential.status == "active",
            )
        )
        for cred in cred_result.scalars().all():
            credentials_map.setdefault(cred.tool_id, []).append(cred)
    except Exception:
        logger.warning(
            "Failed to load user credentials for tools (user=%s)",
            user_id, exc_info=True,
        )
    return credentials_map


async def _resolve_tool_callables(
    db: AsyncSession,
    session_data: dict,
    tenant_id: str,
    file_ids: list[str] | None = None,
    context_length: int | None = None,
    user_id: str | None = None,
    *,
    diagnostics: list[dict] | None = None,
) -> tuple[list, list]:
    """Resolve active tools into MAF tool callables.

    When a ``user_id`` is provided, per-user credentials for
    credential-bearing tools (``core.tool_types.CREDENTIAL_TOOL_TYPES``) are
    loaded and passed to the appropriate tool factory (Issue #312).

    Args:
        diagnostics: Optional list that receives non-fatal setup warnings
            (Issue #635); the streaming path turns them into ``warning``
            events.

    Returns:
        A tuple of (callables, cleanup_clients) where cleanup_clients is a
        list of httpx.AsyncClient instances that must be closed after the
        agent run completes.

    Resolution chain:
    1. session_active_tools (manually activated by user in chat)
    2. skill.tool_ids (from the selected skill's config, if no session tools)
    """
    session_id = session_data["id"]
    cleanup_clients: list = []
    is_temporary = session_data.get("is_temporary", False)
    # Issue #626 — tools with a ``save_to`` need an uploader for the
    # ``file_uploads`` row.  Falls back to the session owner when the caller
    # did not pass an authenticated user id.
    session_user_id = user_id or session_data.get("user_id") or ""

    # Load Tool ORM records
    tools: list[Tool] = []

    if is_temporary:
        # Temp session: use active_tool_ids from the Redis blob
        tool_ids = session_data.get("active_tool_ids") or []
        if tool_ids:
            result = await db.execute(
                select(Tool).where(
                    Tool.id.in_(tool_ids),
                    Tool.tenant_id == tenant_id,
                    Tool.enabled == True,  # noqa: E712
                )
            )
            tools = list(result.scalars().all())
    else:
        # Permanent session: query the join table
        result = await db.execute(
            select(Tool)
            .join(SessionActiveTool, SessionActiveTool.tool_id == Tool.id)
            .where(
                SessionActiveTool.session_id == session_id,
                Tool.tenant_id == tenant_id,
                Tool.enabled == True,  # noqa: E712
            )
        )
        tools = list(result.scalars().all())

    # ---- Fall back to skill's tools if no session tools are active ----
    if not tools:
        skill_id = session_data.get("selected_skill_id")
        if skill_id:
            skill = await db.execute(select(Skill).where(Skill.id == skill_id))
            skill = skill.scalar_one_or_none()
            if skill:
                # Load tools from skill_allowed_tools join table
                skill_tool_result = await db.execute(
                    select(Tool)
                    .join(SkillAllowedTool, SkillAllowedTool.tool_id == Tool.id)
                    .where(
                        SkillAllowedTool.skill_id == skill_id,
                        Tool.tenant_id == tenant_id,
                        Tool.enabled == True,  # noqa: E712
                    )
                )
                tools = list(skill_tool_result.scalars().all())
                if tools:
                    logger.info(
                        "Using %d tool(s) from skill '%s' (no session tools active)",
                        len(tools), skill.title,
                    )

    # ---- Include tools with connected user credentials (Issue #312) ----
    # If the user has connected accounts for any credential-bearing tool type
    # (``core.tool_types.CREDENTIAL_TOOL_TYPES``), ensure the corresponding
    # tools are in the active set so their credentials can be used — even when
    # auto-select is disabled or the user hasn't manually added the tool to
    # their session.
    if user_id and not is_temporary:
        try:
            from ..db.orm.user_tool_credentials import UserToolCredential

            # Get all tool types that the user has credentials for
            cred_result = await db.execute(
                select(UserToolCredential.tool_id, Tool.type)
                .join(Tool, Tool.id == UserToolCredential.tool_id)
                .where(
                    UserToolCredential.user_id == user_id,
                    UserToolCredential.status == "active",
                    Tool.type.in_(CREDENTIAL_TOOL_TYPES),
                    Tool.tenant_id == tenant_id,
                )
            )
            cred_rows = cred_result.all()
            existing_tool_ids = {t.id for t in tools}
            for cred_tool_id, tool_type in cred_rows:
                if cred_tool_id not in existing_tool_ids:
                    # Fetch the full tool record
                    tool_result = await db.execute(
                        select(Tool).where(Tool.id == cred_tool_id)
                    )
                    cred_tool = tool_result.scalar_one_or_none()
                    if cred_tool:
                        tools.append(cred_tool)
                        existing_tool_ids.add(cred_tool_id)
        except Exception:
            logger.warning(
                "Failed to load credential-linked tools (user=%s)", user_id,
                exc_info=True,
            )

    # ---- Load per-user credentials for credential-bearing tools (Issue #312) ----
    # Credentials are loaded once and passed to the tool factories that
    # support them (``CREDENTIAL_TOOL_TYPES``). Tools without user credentials
    # fall back to tenant-level tool.config.
    user_credentials_map = await _load_user_credentials_map(db, user_id, tools)

    # Issue #687 — apply the session's per-tool account bindings.
    _bind_session_accounts(
        user_credentials_map, tools, session_data.get("tool_accounts")
    )

    # Build callables for each tool, deduplicating MCP tools by server_id
    # to avoid opening multiple connections to the same server.
    callables: list = []
    approval_names: set[str] = set()
    mcp_by_server: dict[str, list[Tool]] = {}
    subagent_rows: list[Tool] = []
    for tool in tools:
        if tool.type == "subagent":
            # Issue #574 — built in a second pass, once the whole session
            # pool is known, because the child inherits that pool.
            subagent_rows.append(tool)
            continue
        if tool.type == "mcp":
            server_id = (tool.config or {}).get("mcp_server_id")
            if server_id:
                mcp_by_server.setdefault(server_id, []).append(tool)
            else:
                # No server reference — build individually (will log warning)
                tc = await _build_tool_callables(
                    db, tool, tenant_id,
                    session_id=session_id,
                    user_id=session_user_id,
                    is_temporary=is_temporary,
                    cleanup_clients=cleanup_clients,
                    user_credentials=user_credentials_map.get(tool.id),
                )
                callables.extend(tc)
                if tool.approval_required:
                    approval_names.add(tool.name)
        else:
            tc = await _build_tool_callables(
                db, tool, tenant_id,
                session_id=session_id,
                user_id=session_user_id,
                is_temporary=is_temporary,
                cleanup_clients=cleanup_clients,
                user_credentials=user_credentials_map.get(tool.id),
            )
            callables.extend(tc)
            if tool.approval_required:
                approval_names.add(tool.name)

    # Build ONE callable per MCP server, filtering to only the tools
    # that are active in this session.
    for server_id, server_tools in mcp_by_server.items():
        # Use the first tool record as the primary, but restrict to only
        # the tool names the user actually activated.
        tool_names = [
            (t.config or {}).get("tool_name", "")
            for t in server_tools
            if (t.config or {}).get("tool_name")
        ]
        primary = server_tools[0]
        # Pass the active tool names explicitly so resolving tools never
        # mutates the shared Tool row (Issue #613).
        tc = await _build_tool_callables(
            db, primary, tenant_id,
            session_id=session_id,
            user_id=session_user_id,
            is_temporary=is_temporary,
            cleanup_clients=cleanup_clients,
            mcp_allowed_tool_names=tool_names,
        )
        callables.extend(tc)
        # Check approval_required for each MCP server tool record
        for record in server_tools:
            if getattr(record, "approval_required", False):
                approval_names.add(record.name)

    # ---- Built-in tool: list_uploaded_files (always available) ----------
    # This discovery tool lets the agent see what files are attached to
    # the session without polluting the user message with injected text.
    try:
        from ..tools.file_list import build_file_list_tool
        file_list_tools = build_file_list_tool(
            db, session_id, tenant_id,
            is_temporary=is_temporary,
            uploaded_file_ids=session_data.get("uploaded_file_ids"),
            # Issue #635 — the runner's session holds a REPEATABLE READ
            # snapshot taken before a save_to commit on another session.
            fresh_session_reads=True,
        )
        callables.extend(file_list_tools)
    except Exception:
        logger.warning(
            "Failed to build file_list tool for session %s", session_id, exc_info=True
        )

    # ---- Built-in tool: read_file (host files, Issue #658) ---------------
    # Registered only when WORKSPACE_ROOTS names an existing directory;
    # build_read_file_tool() returns [] otherwise.  Anonymous demo/widget
    # guests never get host filesystem access.
    if not _is_anonymous_owner(session_user_id):
        try:
            from ..tools.read_file import build_read_file_tool
            callables.extend(build_read_file_tool())
        except Exception:
            logger.warning(
                "Failed to build read_file tool for session %s", session_id,
                exc_info=True,
            )

    # ---- Built-in tool: memory (always available, except temp) ----------
    # Gives the agent persistent memory: save, delete, and list entries.
    # Skipped for temporary sessions — they should leave no DB trace.
    user_id = session_data.get("user_id", "")
    if user_id and not is_temporary:
        try:
            from ..tools.memory import build_memory_tools
            memory_tools = build_memory_tools(db, user_id, tenant_id)
            callables.extend(memory_tools)
        except Exception:
            logger.warning(
                "Failed to build memory tools for user=%s", user_id, exc_info=True
            )

    # ---- Delegated sub-agent tools (Issue #574) --------------------------
    _append_subagent_delegates(
        callables,
        subagent_rows,
        tenant_id=tenant_id,
        session_id=session_id,
        session_data=session_data,
        diagnostics=diagnostics,
    )

    # ---- Sub-agent control tools (Issue #758) ---------------------------
    _append_subagent_control_tools(
        callables,
        subagent_rows,
        tenant_id=tenant_id,
        session_id=session_id,
        session_data=session_data,
    )

    # ---- Cap tool output size to prevent context overflow (Issue #206) ----
    # Wrap every FunctionTool with a truncation wrapper that caps
    # oversized results before they enter the MAF agent context.
    callables = _wrap_tools_with_output_cap(callables, context_length=context_length)

    # ---- Connect MCPTool instances -----------------------------------------
    # MCP tools (from MCP servers) need an active connection before the
    # agent can invoke them.  Connect now and register them for cleanup
    # so they are disconnected after the agent run completes.
    from agent_framework import MCPStreamableHTTPTool, MCPStdioTool, MCPWebsocketTool

    _MCP_TYPES = (MCPStreamableHTTPTool, MCPStdioTool, MCPWebsocketTool)

    for item in callables[:]:  # iterate over a copy so we can remove items
        if isinstance(item, _MCP_TYPES):
            # Issue #693 — a workspace callable retained from the manual pool
            # is already connected and registered for cleanup.
            if item in cleanup_clients:
                continue
            try:
                await item.connect()
                cleanup_clients.append(item)
                _extra_cleanup = getattr(item, "_phub_cleanup", None)
                if _extra_cleanup is not None:
                    cleanup_clients.append(_extra_cleanup)
                # Issue #651 — MCP exposes no ``.func`` until it is connected,
                # so its FunctionTools are wrapped here, before the agent run.
                if getattr(item, "_phub_workspace_connection_id", None):
                    workspace_gate.install_workspace_gate(item)
                _wrap_mcp_tool_output(item, context_length=context_length)
                logger.info("Connected MCP tool '%s'", getattr(item, "name", "unknown"))
            except Exception:
                _extra_cleanup = getattr(item, "_phub_cleanup", None)
                if _extra_cleanup is not None:
                    try:
                        await _extra_cleanup.close()
                    except Exception:
                        logger.debug(
                            "Failed to clean workspace temp files", exc_info=True
                        )
                logger.warning(
                    "Failed to connect MCP tool '%s'; removing from agent tools",
                    getattr(item, "name", "unknown"),
                    exc_info=True,
                )
                callables.remove(item)

    callables = apply_tool_approval_modes(callables, approval_names)

    return callables, cleanup_clients


async def _auto_select_tools(
    db: AsyncSession,
    session_data: dict,
    tenant_id: str,
    user_message: str,
    current_callables: list,
    cleanup_clients: list,
    context_length: int | None = None,
    user_id: str | None = None,
    *,
    diagnostics: list[dict] | None = None,
) -> list:
    """Auto-select tool shortlist for the current user message.

    Called when ``session_data["auto_select_tools"]`` is true.
    Builds a candidate pool from tenant-approved enabled tools, using
    session-selected and skill-preselected tools as ranking priors, then
    applies a heuristic relevance ranker to produce a Top-K shortlist.

    When ``user_id`` is provided, per-user credentials for
    credential-bearing tools (``core.tool_types.CREDENTIAL_TOOL_TYPES``) are
    loaded and passed to the tool factories (Issue #312).

    Args:
        db: Active DB session.
        session_data: Unified session dict (from DB or Redis).
        tenant_id: Resolved tenant ID.
        user_message: The current user message text.
        current_callables: Tools already resolved by _resolve_tool_callables
            (manual selection or skill fallback).
        cleanup_clients: Client list for cleanup registration.
        context_length: Model context length for output cap.
        user_id: User ID for loading per-user credentials.
        diagnostics: Optional list that receives non-fatal setup warnings
            (Issue #635); the streaming path turns them into ``warning``
            events.

    Returns:
        Shortlisted list of callables to pass to the agent.
    """
    session_id = session_data["id"]
    is_temporary = session_data.get("is_temporary", False)
    # Issue #626 — see ``_resolve_tool_callables``.
    session_user_id = user_id or session_data.get("user_id") or ""

    # ── Step 1: Build candidate pool ────────────────────────────────────
    # Issue #635 — reuse ``list_tools`` so auto-select applies exactly the
    # same access rule as the session drawer / ``/session/tools/available``:
    # public, or assigned to a group the user belongs to.  Without a known
    # user (guest/internal temp sessions) no per-user filter is applied,
    # preserving the previous behaviour.
    from ..services.tool_service import list_tools

    candidate_tools, _ = await list_tools(
        db,
        tenant_id=tenant_id,
        user_id=user_id or None,
        enabled=True,
    )

    if not candidate_tools:
        # No accessible tenant tools — fall back to current callables
        return current_callables

    # ── Step 2: Identify selected tool IDs (manual + skill) as priors ──
    selected_tool_ids: set[str] = set()

    # Manually activated tools for this session
    if is_temporary:
        raw_ids = session_data.get("active_tool_ids") or []
        selected_tool_ids.update(raw_ids)
    else:
        sa_result = await db.execute(
            select(SessionActiveTool.tool_id).where(
                SessionActiveTool.session_id == session_id
            )
        )
        selected_tool_ids.update(row[0] for row in sa_result.all())

    # Skill-preselected tools
    skill_id = session_data.get("selected_skill_id")
    if skill_id:
        sk_result = await db.execute(
            select(SkillAllowedTool.tool_id).where(
                SkillAllowedTool.skill_id == skill_id
            )
        )
        selected_tool_ids.update(row[0] for row in sk_result.all())

    # ── Step 3: Score candidates ────────────────────────────────────────
    # Multi-signal heuristic: exact match, intent keywords, word overlap,
    # category/type match, and prior-selection boost.
    message_lower = (user_message or "").lower()
    message_words = set(message_lower.split())

    # Intent-to-tool keyword map: common user intents → tool name/type hints
    INTENT_KEYWORDS: dict[str, list[str]] = {
        "datetime": ["time", "date", "clock", "today", "now", "current"],
        "weather": ["weather", "temperature", "forecast", "rain", "sunny"],
        "calculator": ["calculate", "calc", "math", "sum", "plus", "minus", "multiply", "divide"],
        "web_search": ["search", "find", "look up", "google", "browse"],
        "fetch_url": ["url", "website", "webpage", "page", "http", "fetch"],
        "stock_data": ["stock", "price", "ticker", "market", "share", "aapl", "msft", "nvda"],
        "stock_screener": ["screener", "screen", "filter stocks", "find stocks", "search stocks", "criteria", "discover"],
        "sec_filings": ["sec", "filing", "10-k", "10-q", "edgar", "financial"],
        "wikipedia": ["wikipedia", "wiki", "encyclopedia"],
        "currency_exchange": ["currency", "exchange rate", "convert", "usd", "eur"],
        "email": ["email", "mail", "inbox", "send", "message"],
        "calendar": ["calendar", "schedule", "meeting", "appointment", "event"],
        "tasks": ["task", "todo", "to-do", "remind", "deadline"],
        "rag_search": ["rag", "document", "knowledge", "search my"],
        # Issue #635 — a delegation request should rank subagent personas
        # even before the force-retain step below.
        "subagent": [
            "delegate", "delegation", "subagent", "sub-agent",
            "sub agent", "another agent",
        ],
        # Issue #723 — a repository/GitHub request should rank the github tool
        # even before the credential force-include step.  The matcher is a
        # substring test, so short tokens that hide inside ordinary words
        # ("pr" in "prompt") are deliberately omitted.
        "github": [
            "github", "repo", "repository", "pull request", "pull_request",
            "branch", "commit", "issue", "gitlab", "merge request",
        ],
    }

    scored: list[tuple[Tool, float]] = []
    for tool in candidate_tools:
        score = 0.0

        # Prior boost: tools already selected or skill-associated
        if tool.id in selected_tool_ids:
            score += 5.0

        tool_name_lower = (tool.name or "").lower()
        tool_type_lower = (tool.type or "").lower()
        category_lower = (tool.category or "").lower()

        # Build combined identifier for keyword matching
        combined_id = f"{tool_name_lower} {tool_type_lower} {category_lower}"

        # Intent keyword match: if any intent keyword appears in the message
        # AND the tool matches that intent key, give strong boost
        for intent_key, intent_words in INTENT_KEYWORDS.items():
            if intent_key in combined_id:
                for word in intent_words:
                    if word in message_lower:
                        score += 4.0
                        break  # one boost per matching intent group

        # Name match: tool name found verbatim in user message
        if tool_name_lower and tool_name_lower in message_lower:
            score += 3.0

        # Category match: category keyword found in message
        if category_lower and category_lower in message_lower:
            score += 2.0

        # Category words (split by underscore) match message words
        for cat_part in category_lower.split("_"):
            if cat_part in message_words:
                score += 1.5

        # Type match: tool type keyword found in message
        if tool_type_lower in message_words:
            score += 1.5

        # Keyword overlap: common words between tool name and message
        name_words = set(tool_name_lower.split()) if tool_name_lower else set()
        overlap = len(name_words & message_words)
        score += overlap * 1.0

        scored.append((tool, score))

    # Sort descending by score
    scored.sort(key=lambda x: -x[1])

    # ── Step 4: Deduplicate by (name, type) before Top-K ───────────────
    # Prevents duplicate tool records (e.g., two "Weather" tools) from
    # confusing the MAF Agent — duplicates cause empty response streams.
    seen_names: set[str] = set()
    deduped: list[tuple[Tool, float]] = []
    for tool, score in scored:
        key = f"{tool.name}|{tool.type}"
        if key not in seen_names:
            seen_names.add(key)
            deduped.append((tool, score))

    # ── Step 4b: Cap instance-type tools (keep only highest-scored per type) ──
    # Tool types that produce identically-named internal functions (e.g.,
    # ERPNext tools all produce get_doc, get_list, ...).  Including more
    # than one instance of these types causes tool name collisions that
    # confuse the model and can produce empty response streams.
    _INSTANCE_TOOL_TYPES = {"erpnext"}
    capped_types: dict[str, int] = {}
    type_capped: list[tuple[Tool, float]] = []
    for tool, score in deduped:
        tt = tool.type or ""
        if tt in _INSTANCE_TOOL_TYPES:
            if tt not in capped_types:
                capped_types[tt] = 1
                type_capped.append((tool, score))
            else:
                capped_types[tt] += 1
        else:
            type_capped.append((tool, score))
    for tt, dropped in capped_types.items():
        if dropped > 1:
            logger.info(
                "Auto-select: capped %s tools from %d to 1",
                tt, dropped,
            )
    deduped = type_capped

    # ── Step 5: Deterministic filter (Top-K) ───────────────────────────
    top_k = getattr(settings, "AUTO_SELECT_TOOLS_TOP_K", 5)
    shortlisted_tools = [t for t, _ in deduped[:top_k]]

    # ── Step 5b: Ensure credential-bearing tools with user credentials are always included ──
    # If the user has connected accounts for a credential-bearing tool type
    # (``CREDENTIAL_TOOL_TYPES``), the corresponding tool must be available
    # even when the current message doesn't contain intent keywords (Issue #312).
    if user_id:
        try:
            from ..db.orm.user_tool_credentials import UserToolCredential
            cred_tool_ids = set()
            for t_type in CREDENTIAL_TOOL_TYPES:
                for t in candidate_tools:
                    if t.type == t_type:
                        cred_tool_ids.add(t.id)
            if cred_tool_ids:
                cred_result = await db.execute(
                    select(UserToolCredential.tool_id)
                    .where(
                        UserToolCredential.user_id == user_id,
                        UserToolCredential.tool_id.in_(cred_tool_ids),
                        UserToolCredential.status == "active",
                    )
                    .distinct()
                )
                active_cred_tool_ids = {row[0] for row in cred_result.all()}
                # Prepend tools with active credentials (preserve rank order)
                kept = []
                for t in shortlisted_tools:
                    if t.id in active_cred_tool_ids:
                        kept.append(t)
                # Also add any candidate tool with creds not yet in shortlist,
                # but ONLY if the tool is already in selected_tool_ids (user
                # explicitly activated it).  Avoids re-adding tools the user
                # explicitly removed from the session (Issue #345).
                seen_ids = {t.id for t in shortlisted_tools}
                for t in candidate_tools:
                    if (
                        t.id in active_cred_tool_ids
                        and t.id not in seen_ids
                        and t.id in selected_tool_ids
                    ):
                        kept.append(t)
                        seen_ids.add(t.id)
                # Prepend kept tools to the shortlist
                if kept:
                    existing = [t for t in shortlisted_tools if t.id not in active_cred_tool_ids]
                    shortlisted_tools = kept + existing
                    logger.debug(
                        "Auto-select: kept %d personal tool(s) with active credentials",
                        len(kept),
                    )
        except Exception:
            logger.warning("Failed to check credentials for auto-select retention", exc_info=True)

    # ── Step 5c: Forcibly include session-active tools (always-on) ──────
    # Tools that the user manually activated or set as always-on must
    # never be dropped by the Top-K filter.  These are non-negotiable.
    #
    # Use session_data["active_tool_ids"] when available (already loaded
    # by _load_session) instead of re-querying the DB — avoids a fragile
    # second query that could fail transiently (Issue #439).
    active_ids: set[str] = set()
    if is_temporary:
        active_ids.update(session_data.get("active_tool_ids") or [])
    else:
        # Prefer the already-loaded list from _load_session
        loaded_ids = session_data.get("active_tool_ids")
        if loaded_ids is not None:
            active_ids.update(loaded_ids)
        else:
            # Fallback: re-query DB (should not happen under normal flow)
            logger.warning(
                "Step 5c: active_tool_ids not in session_data — querying DB for session %s",
                session_id,
            )
            try:
                sa_result = await db.execute(
                    select(SessionActiveTool.tool_id).where(
                        SessionActiveTool.session_id == session_id
                    )
                )
                active_ids.update(row[0] for row in sa_result.all())
            except Exception:
                logger.warning(
                    "Step 5c: Failed to query session active tools for session %s",
                    session_id,
                    exc_info=True,
                )

    if active_ids:
        seen_ids = {t.id for t in shortlisted_tools}
        kept_active = []
        for t in candidate_tools:
            if t.id in active_ids and t.id not in seen_ids:
                kept_active.append(t)
                seen_ids.add(t.id)
        if kept_active:
            shortlisted_tools = kept_active + shortlisted_tools
            logger.info(
                "Auto-select: forcibly retained %d always-on tool(s): %s",
                len(kept_active),
                [t.name for t in kept_active],
            )

    # ── Step 5d: Force-retain accessible subagent personas (Issue #635) ──
    # A subagent row scores ~0 against the user message, so Top-K would hide
    # it even when the admin created and enabled it.  Personas are cheap to
    # expose (the child's pool is the session's own pool) and are retained
    # regardless of Top-K, like always-on tools.
    accessible_subagents = [
        t for t in candidate_tools if t.type == "subagent"
    ]
    if accessible_subagents or user_id:
        # Diagnostic query: enabled subagents the access filter removed, so
        # an operator can tell "not created" from "not accessible".
        all_subagents, _ = await list_tools(
            db,
            tenant_id=tenant_id,
            user_id=None,
            type="subagent",
            enabled=True,
        )
        accessible_ids = {t.id for t in accessible_subagents}
        excluded_subagents = [
            t for t in all_subagents if t.id not in accessible_ids
        ]
        already_selected = {t.id for t in shortlisted_tools}
        forced_subagents = [
            t for t in accessible_subagents if t.id not in already_selected
        ]
        if forced_subagents:
            shortlisted_tools = forced_subagents + shortlisted_tools
        logger.info(
            "Auto-select: subagent personas retained=%s forced=%s "
            "excluded_by_access=%s",
            [t.name for t in accessible_subagents],
            [t.name for t in forced_subagents],
            [t.name for t in excluded_subagents],
        )

    if not shortlisted_tools:
        return current_callables

    logger.info(
        "Auto-select: pool=%d, selected_priors=%d, top_k=%d, selected=%s",
        len(candidate_tools),
        len(selected_tool_ids),
        top_k,
        [t.name for t in shortlisted_tools],
    )

    # ── Step 5: Build callables for shortlisted tools ──────────────────
    # Reuse the existing _build_tool_callables dispatch.

    # ── Load per-user credentials for credential-bearing tools (Issue #312) ──
    user_credentials_map = await _load_user_credentials_map(
        db, user_id, shortlisted_tools
    )

    # Issue #687 — apply the session's per-tool account bindings.
    _bind_session_accounts(
        user_credentials_map,
        shortlisted_tools,
        session_data.get("tool_accounts"),
    )

    callables: list = []
    mcp_by_server: dict[str, list[Tool]] = {}
    subagent_rows: list[Tool] = []

    for tool in shortlisted_tools:
        if tool.type == "subagent":
            # Issue #574 — built below, against the final shortlisted pool.
            subagent_rows.append(tool)
            continue
        if tool.type == "mcp":
            server_id = (tool.config or {}).get("mcp_server_id")
            if server_id:
                mcp_by_server.setdefault(server_id, []).append(tool)
            else:
                tc = await _build_tool_callables(
                    db, tool, tenant_id,
                    session_id=session_id,
                    user_id=session_user_id,
                    is_temporary=is_temporary,
                    cleanup_clients=cleanup_clients,
                    user_credentials=user_credentials_map.get(tool.id),
                )
                callables.extend(tc)
        else:
            tc = await _build_tool_callables(
                db, tool, tenant_id,
                session_id=session_id,
                user_id=session_user_id,
                is_temporary=is_temporary,
                cleanup_clients=cleanup_clients,
                user_credentials=user_credentials_map.get(tool.id),
            )
            callables.extend(tc)

    # Build ONE callable per MCP server
    for server_id, server_tools in mcp_by_server.items():
        tool_names = [
            (t.config or {}).get("tool_name", "")
            for t in server_tools
            if (t.config or {}).get("tool_name")
        ]
        primary = server_tools[0]
        # Pass the active tool names explicitly so resolving tools never
        # mutates the shared Tool row (Issue #613).
        tc = await _build_tool_callables(
            db, primary, tenant_id,
            session_id=session_id, cleanup_clients=cleanup_clients,
            user_credentials=user_credentials_map.get(primary.id),
            mcp_allowed_tool_names=tool_names,
        )
        callables.extend(tc)

    # Issue #693 — a bound workspace tool is not in the auto-select candidate
    # pool (the managed Tool row is not public/group-visible), so retain the
    # already-connected callable instead of dropping it from the final pool.
    workspace_connection_id = session_data.get("workspace_connection_id")
    if workspace_connection_id:
        for candidate in current_callables:
            if getattr(candidate, "_phub_workspace_connection_id", None) != workspace_connection_id:
                continue
            if candidate not in callables:
                callables.append(candidate)
                logger.info(
                    "Retained bound workspace tool for connection %s",
                    workspace_connection_id,
                )
            break

    # ── Step 6: Add always-available built-in tools ────────────────────
    # file_list and memory tools (same logic as _resolve_tool_callables)
    try:
        from ..tools.file_list import build_file_list_tool
        file_list_tools = build_file_list_tool(
            db, session_id, tenant_id,
            is_temporary=is_temporary,
            uploaded_file_ids=session_data.get("uploaded_file_ids"),
            # Issue #635 — the runner's session holds a REPEATABLE READ
            # snapshot taken before a save_to commit on another session.
            fresh_session_reads=True,
        )
        callables.extend(file_list_tools)
    except Exception:
        logger.warning("Failed to build file_list tool for session %s", session_id, exc_info=True)

    # Issue #658 — host file reader, only when WORKSPACE_ROOTS is configured
    # and the session belongs to a real user (never a demo/widget guest).
    if not _is_anonymous_owner(session_user_id):
        try:
            from ..tools.read_file import build_read_file_tool
            callables.extend(build_read_file_tool())
        except Exception:
            logger.warning("Failed to build read_file tool", exc_info=True)

    user_id = session_data.get("user_id", "")
    if user_id and not is_temporary:
        try:
            from ..tools.memory import build_memory_tools
            memory_tools = build_memory_tools(db, user_id, tenant_id)
            callables.extend(memory_tools)
        except Exception:
            logger.warning("Failed to build memory tools for user=%s", user_id, exc_info=True)

    # ── Step 7: Connect MCP tools ──────────────────────────────────────
    from agent_framework import MCPStreamableHTTPTool, MCPStdioTool, MCPWebsocketTool
    _MCP_TYPES = (MCPStreamableHTTPTool, MCPStdioTool, MCPWebsocketTool)

    for item in callables[:]:
        if isinstance(item, _MCP_TYPES):
            # Issue #693 — a workspace callable retained from the manual pool
            # is already connected and registered for cleanup.
            if item in cleanup_clients:
                continue
            try:
                await item.connect()
                cleanup_clients.append(item)
                _extra_cleanup = getattr(item, "_phub_cleanup", None)
                if _extra_cleanup is not None:
                    cleanup_clients.append(_extra_cleanup)
                # Issue #651 — wrap the MCP-discovered FunctionTools before
                # the agent run can invoke them.
                if getattr(item, "_phub_workspace_connection_id", None):
                    workspace_gate.install_workspace_gate(item)
                _wrap_mcp_tool_output(item, context_length=context_length)
                logger.info("Connected MCP tool '%s'", getattr(item, "name", "unknown"))
            except Exception:
                _extra_cleanup = getattr(item, "_phub_cleanup", None)
                if _extra_cleanup is not None:
                    try:
                        await _extra_cleanup.close()
                    except Exception:
                        logger.debug(
                            "Failed to clean workspace temp files", exc_info=True
                        )
                logger.warning(
                    "Failed to connect MCP tool '%s'; removing from agent tools",
                    getattr(item, "name", "unknown"),
                    exc_info=True,
                )
                callables.remove(item)

    # ---- Delegated sub-agent tools (Issue #574) --------------------------
    _append_subagent_delegates(
        callables,
        subagent_rows,
        tenant_id=tenant_id,
        session_id=session_id,
        session_data=session_data,
        diagnostics=diagnostics,
    )

    # ---- Sub-agent control tools (Issue #758) ---------------------------
    _append_subagent_control_tools(
        callables,
        subagent_rows,
        tenant_id=tenant_id,
        session_id=session_id,
        session_data=session_data,
    )

    # ---- Cap tool output size to prevent context overflow (Issue #206) ----
    callables = _wrap_tools_with_output_cap(callables, context_length=context_length)

    return callables


async def _build_tool_callables(
    db: AsyncSession,
    tool: Tool,
    tenant_id: str,
    session_id: str = "",
    user_id: str = "",
    is_temporary: bool = False,
    cleanup_clients: list | None = None,
    user_credentials: list | None = None,
    mcp_allowed_tool_names: list[str] | None = None,
) -> list:
    """Dispatch on tool.type to the appropriate factory.

    Args:
        user_id: Uploader recorded on documents saved via ``save_to``
            (Issue #626).
        is_temporary: Whether the session is temporary, forwarded to the
            ``save_to``-capable tools so they can track the file in Redis
            instead of the DB.
        user_credentials: Optional list of ``UserToolCredential`` ORM
            instances for credential-bearing tools
            (``core.tool_types.CREDENTIAL_TOOL_TYPES``).
            When provided, the tool factory uses per-user auth instead
            of the tenant-level ``tool.config`` (Issue #312).
        mcp_allowed_tool_names: Active MCP tool names for this session,
            forwarded to ``build_mcp_tool_callables`` so the shared
            ``Tool`` row is never mutated (Issue #613).
    """
    if tool.type == "erpnext":
        return await _build_erpnext_callables(
            db, tool, tenant_id,
            session_id=session_id,
            cleanup_clients=cleanup_clients,
            user_credentials=user_credentials,
        )
    elif tool.type == "membrane":
        from ..tools.membrane import build_membrane_tools
        return build_membrane_tools(tool.config or {})
    elif tool.type == "custom":
        from ..tools.custom_tool_executor import build_custom_tool_from_code
        if tool.code:
            return build_custom_tool_from_code(tool.code, tool.config or {})
        logger.warning("Custom tool %s has no code", tool.id)
        return []
    elif tool.type == "datetime":
        from ..tools.datetime import build_datetime_tools
        return build_datetime_tools(tool.config or {})
    elif tool.type == "web_search":
        from ..tools.web_search import build_web_search_tools
        return build_web_search_tools(tool.config or {})
    elif tool.type == "fetch_url":
        from ..tools.fetch_url import build_fetch_url_tools
        return build_fetch_url_tools(
            tool.config or {},
            db=db,
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            is_temporary=is_temporary,
        )
    elif tool.type == "weather":
        from ..tools.weather import build_weather_tools
        return build_weather_tools(tool.config or {})
    elif tool.type == "calculator":
        from ..tools.calculator import build_calculator_tools
        return build_calculator_tools(tool.config or {})
    elif tool.type == "wikipedia":
        from ..tools.wikipedia import build_wikipedia_tools
        return build_wikipedia_tools(tool.config or {})
    elif tool.type == "rss_feed":
        from ..tools.rss_feed import build_rss_feed_tools
        return build_rss_feed_tools(tool.config or {})
    elif tool.type == "currency_exchange":
        from ..tools.currency_exchange import build_currency_exchange_tools
        return build_currency_exchange_tools(tool.config or {})
    elif tool.type == "market_overview":
        from ..tools.market_overview import build_market_overview_tools
        return build_market_overview_tools(tool.config or {})
    elif tool.type == "etf_data":
        from ..tools.etf_data import build_etf_data_tools
        return build_etf_data_tools(tool.config or {})
    elif tool.type == "stock_data":
        from ..tools.stock_data import build_stock_data_tools
        return build_stock_data_tools(tool.config or {})
    elif tool.type == "stock_screener":
        from ..tools.stock_screener import build_stock_screener_tools
        return build_stock_screener_tools(tool.config or {})
    elif tool.type == "portfolio":
        from ..tools.portfolio import build_portfolio_tools
        return build_portfolio_tools(tool.config or {})
    elif tool.type == "sec_filings":
        from ..tools.sec_filings import build_sec_filings_tools
        return build_sec_filings_tools(tool.config or {})
    elif tool.type == "code_interpreter":
        from ..tools.code_interpreter import build_code_interpreter_tools
        return build_code_interpreter_tools(tool.config or {})
    elif tool.type == "sql_query":
        from ..tools.sql_query import build_sql_query_tools
        return build_sql_query_tools(tool.config or {})
    elif tool.type == "document_generation":
        from ..tools.document_generation import build_document_generation_tools
        return build_document_generation_tools(
            tool.config or {}, tenant_id=tenant_id
        )
    elif tool.type == "browser":
        from ..tools.browser import build_browser_tools
        return build_browser_tools(
            tool.config or {},
            tenant_id=tenant_id,
            # Issue #783 — the interactive verbs need the chat session (to key
            # the browser session), the acting user (audit) and the DB session.
            db=db,
            session_id=session_id,
            user_id=user_id,
            is_temporary=is_temporary,
        )
    elif tool.type == "pdf_extractor":
        from ..tools.pdf_extractor import build_pdf_extractor_tools
        return build_pdf_extractor_tools(
            tool.config or {},
            db=db,
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            is_temporary=is_temporary,
        )
    elif tool.type == "rag_search":
        from ..tools.rag_search import build_rag_search_tools
        return build_rag_search_tools(
            tool.config or {}, db=db, tenant_id=tenant_id
        )
    elif tool.type == "github":
        from ..tools.github import build_github_tools
        return build_github_tools(
            tool.config or {},
            user_credentials=user_credentials,
        )
    elif tool.type == "calendar":
        from ..tools.calendar import build_calendar_tools
        return await build_calendar_tools(
            tool.config or {},
            user_credentials=user_credentials,
            db=db,
        )
    elif tool.type == "tasks":
        from ..tools.tasks import build_tasks_tools
        return build_tasks_tools(
            tool.config or {},
            user_credentials=user_credentials,
            db=db,
        )
    elif tool.type == "image_generation":
        from ..tools.image_generation import build_image_generation_tools
        return build_image_generation_tools(
            tool.config or {}, tenant_id=tenant_id
        )
    elif tool.type == "slack":
        from ..tools.slack import build_slack_tools
        return build_slack_tools(tool.config or {})
    elif tool.type == "email":
        from ..tools.email import build_email_tools
        return build_email_tools(
            tool.config or {},
            user_credentials=user_credentials,
            db=db,
        )
    elif tool.type == "mcp":
        from ..tools.mcp import build_mcp_tool_callables
        return await build_mcp_tool_callables(
            db, tool, tenant_id,
            session_id=session_id,
            cleanup_clients=cleanup_clients,
            allowed_tool_names=mcp_allowed_tool_names,
            user_id=user_id,
        )
    elif tool.type == "a2a":
        from ..tools.a2a import build_a2a_tool_callables
        return await build_a2a_tool_callables(
            db, tool, tenant_id,
            session_id=session_id,
            cleanup_clients=cleanup_clients,
        )
    else:
        logger.warning("Unknown tool type '%s' for tool %s", tool.type, tool.id)
        return []


async def _build_erpnext_callables(
    db: AsyncSession,
    tool: Tool,
    tenant_id: str,
    session_id: str = "",
    cleanup_clients: list | None = None,
    user_credentials: list | None = None,
) -> list:
    """Build ERPNext tool callables for a given Tool record.

    Credentials are resolved in this order:
    1. Per-user ``user_credentials`` (when provided) — first active credential wins.
    2. Fall back to ``tool.config`` (tenant-level config).

    Queries ALL FileUpload records for the session so the
    ``upload_file`` tool can access files uploaded in any
    message — the built-in ``list_uploaded_files`` tool
    acts as the discovery guard against misuse.

    Creates a shared ``httpx.AsyncClient`` that is registered
    on *cleanup_clients* so the caller can close it after the
    agent run completes.
    """
    import json as _json
    import httpx
    from ..tools.erpnext import build_erpnext_tools, _resolve_erpnext_credentials

    config = tool.config or {}

    # Resolve credentials — per-user takes precedence over tenant config
    resolved = _resolve_erpnext_credentials(
        tool_config=config,
        user_credentials=user_credentials,
    )
    base_url = resolved.get("base_url", "")
    api_key = resolved.get("api_key", "")
    api_secret = resolved.get("api_secret", "")

    if not all([base_url, api_key, api_secret]):
        raise NotFoundError(
            f"ERPNext tool '{tool.name}' has no valid credentials. "
            "Either configure base_url, api_key, and api_secret in the "
            "tool config, or add per-user credentials via Account Settings."
        )

    # Build the shared httpx client — caller is responsible for closing it
    auth_header = {"Authorization": f"token {api_key}:{api_secret}"}
    erpnext_client = httpx.AsyncClient(
        base_url=base_url.rstrip("/"),
        headers=auth_header,
        timeout=30.0,
    )
    if cleanup_clients is not None:
        cleanup_clients.append(erpnext_client)

    # Resolve file infos from ALL session file uploads
    file_infos: list[dict] | None = None
    if session_id:
        from ..db.orm.file_uploads import FileUpload
        result = await db.execute(
            select(FileUpload).where(
                FileUpload.session_id == session_id,
                FileUpload.tenant_id == tenant_id,
            )
        )
        uploads = list(result.scalars().all())
        if uploads:
            file_infos = [
                {
                    "id": u.id,
                    "storage_key": u.storage_key,
                    "bucket": u.bucket,
                    "original_filename": u.original_filename,
                    "content_type": u.content_type,
                }
                for u in uploads
            ]

    return build_erpnext_tools(
        base_url=base_url,
        api_key=api_key,
        api_secret=api_secret,
        httpx_client=erpnext_client,
        file_infos=file_infos,
        tool_name=tool.name,
        user_credentials=user_credentials,
    )


# ---------------------------------------------------------------------------
# Mid-run compaction (Issue #199 — prevents context overflow on tool-heavy runs)
# ---------------------------------------------------------------------------

# Keys whose dict form carries error semantics.  Unwrapping these would turn
# ``{"error": "Permission denied"}`` into bare text and lose both the marker
# ``_is_tool_error`` looks for and the key that tells the model what failed
# (Issue #654).
_TOOL_RESULT_ERROR_KEYS = frozenset({"error", "exc", "exc_type", "exception"})

# Envelope keys recognised inside a JSON-encoded string.  MCP tools return
# ``list[Content]`` whose text is often ``{"result": "..."}``; the observed
# PowerShell server does exactly that.  Only these keys are unwrapped from
# text so a tool that legitimately returns ``{"ticker": "BAC"}`` keeps its
# structure (Issue #654 follow-up).
_TOOL_RESULT_TEXT_ENVELOPE_KEYS = frozenset({"result", "output"})


def _unwrap_single_value_result(result: Any) -> Any:
    """Unwrap a single-string-key tool-result envelope (Issue #654).

    A custom/bound tool commonly returns ``{"result": "<text>"}``.  MAF
    serialises the dict, so the model reads the wrapper, every ``\\r\\n``
    escape and (for PowerShell-style tools) a trailing status line, and the
    wrapper is re-sent with the rest of the history on every round.  A dict
    with exactly one string value carries no information a bare string does
    not, so send the value itself.  Multi-key dicts and error-shaped dicts
    are returned unchanged.
    """
    if isinstance(result, dict) and len(result) == 1:
        key, value = next(iter(result.items()))
        if isinstance(key, str) and isinstance(value, str):
            if key not in _TOOL_RESULT_ERROR_KEYS:
                return value
    return result


def _unwrap_json_text_envelope(text: str) -> str:
    """Unwrap a JSON-encoded single-key envelope string (Issue #654 follow-up).

    MCP ``Content.text`` is a string, not a dict, so the dict-level unwrap
    above never saw the PowerShell server's ``{"result": "Response: ..."}``:
    the model and the transcript kept the wrapper, the escaped ``\\r\\n``
    sequences and the status line.  Only the known envelope keys are
    unwrapped, and only when the string is a complete JSON object, so
    structured payloads (``{"ticker": "BAC"}``) are left alone.
    """
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return text
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text
    if isinstance(parsed, dict) and len(parsed) == 1:
        key, value = next(iter(parsed.items()))
        if (
            isinstance(key, str)
            and key in _TOOL_RESULT_TEXT_ENVELOPE_KEYS
            and isinstance(value, str)
        ):
            return value
    return text


def _normalise_tool_result(result: Any, max_chars: int) -> Any:
    """Apply the tool-result boundary rules in one place (Issues #651/#654).

    Order matters: unwrap the envelope first so the cap applies to the text
    the model will actually read, not to its escaped JSON form.
    """
    result = _unwrap_single_value_result(result)
    if isinstance(result, str):
        result = _unwrap_json_text_envelope(result)
    return _truncate_tool_output(result, max_chars=max_chars)


def _wrap_tool_with_output_cap(
    tool_obj: Any,
    context_length: int | None = None,
    timeout: float | None = TOOL_EXECUTION_TIMEOUT,
) -> Any:
    """Wrap a MAF FunctionTool to cap its output size before it enters the agent context.

    Patches ``FunctionTool.func`` with an async wrapper that normalises and
    truncates oversized results via ``_normalise_tool_result``.  Preserves
    original function metadata so MAF tool detection, schema generation, and
    logging continue to work correctly.

    The cap is derived from the model's ``context_length`` when available,
    falling back to ``TOOL_OUTPUT_CAP_FALLBACK`` when unknown.

    Args:
        tool_obj: The MAF FunctionTool to wrap.
        context_length: The model's context window in tokens, or None.
        timeout: Seconds before the invocation is abandoned.  Delegate
            tools pass a larger value (Issue #574); ``None`` waits without
            adding a second, shorter timeout (MCP tools, Issue #651).

    Returns:
        The same ``FunctionTool`` object (mutated), or *tool_obj* unchanged
        when it has no callable implementation to wrap.
    """
    if not hasattr(tool_obj, "func") or not callable(tool_obj.func):
        return tool_obj  # Declaration-only or non-FunctionTool, skip
    if getattr(tool_obj, "_ph_output_cap_wrapped", False):
        return tool_obj  # already wrapped (e.g. MCP reconnect path)

    original_func = tool_obj.func
    max_chars = _compute_tool_output_cap(context_length)

    async def capped_func(*args: Any, **kwargs: Any) -> Any:
        tool_name = getattr(original_func, '__name__', 'unknown')
        try:
            result = original_func(*args, **kwargs)
            if inspect.isawaitable(result):
                if timeout is not None:
                    result = await asyncio.wait_for(result, timeout=timeout)
                else:
                    result = await result
        except asyncio.TimeoutError:
            return {"error": f"Tool '{tool_name}' timed out after {timeout}s"}
        return _normalise_tool_result(result, max_chars=max_chars)

    # Preserve function identity so MAF introspection (name, schema, docs)
    # still works after we replace ``func``.
    capped_func.__name__ = getattr(original_func, "__name__", "unknown")
    capped_func.__doc__ = getattr(original_func, "__doc__", None)
    capped_func.__module__ = getattr(original_func, "__module__", "__main__")
    capped_func.__qualname__ = getattr(original_func, "__qualname__", capped_func.__name__)

    tool_obj.func = capped_func
    tool_obj._ph_output_cap_wrapped = True
    return tool_obj


def _wrap_tools_with_output_cap(
    callables: list, context_length: int | None = None,
) -> list:
    """Apply the output cap to every callable (Issue #206).

    Delegate tools (Issue #574) get a longer invocation timeout than the
    default so the child's own timeout fires first and can report a clean
    error instead of a generic "tool timed out" message.
    """
    wrapped: list = []
    for t in callables:
        # Issue #758 — ``send_to_subagent`` runs a whole child inside one tool
        # call, so it gets the same extended timeout a delegate tool has.
        if getattr(t, "_delegate_tool", False) or (
            getattr(t, "_subagent_control", "") == "send"
        ):
            timeout = float(
                getattr(t, "_subagent_timeout_s", settings.SUBAGENT_TIMEOUT)
            ) + 30.0
        else:
            timeout = float(TOOL_EXECUTION_TIMEOUT)
        wrapped.append(
            _wrap_tool_with_output_cap(
                t, context_length=context_length, timeout=timeout,
            )
        )
    return wrapped


def _wrap_mcp_tool_output(
    mcp_tool: Any,
    context_length: int | None = None,
) -> int:
    """Cap the results of the tools an MCP server exposes (Issue #651).

    An ``MCPTool`` has no ``.func``, so the FunctionTool wrapper skipped it
    entirely and the model-context cap never applied to exactly the tools most
    likely to dump text.  After ``connect()`` the server materialises one
    ``FunctionTool`` per remote tool in ``_functions``; those are the objects
    the Agent invokes, so wrapping them is the choke point where the result
    can still be capped *before* MAF appends it to the conversation.

    The MCP request timeout already bounds a hung server (Issue #645), so the
    wrapper adds no second, shorter timeout.

    Returns:
        The number of FunctionTools wrapped (0 when the server exposed none).
    """
    wrapped = 0
    for fn in list(getattr(mcp_tool, "_functions", None) or []):
        before = getattr(fn, "func", None)
        _wrap_tool_with_output_cap(
            fn, context_length=context_length, timeout=None,
        )
        if getattr(fn, "func", None) is not before:
            wrapped += 1
    if wrapped:
        logger.info(
            "Capped MCP tool output: server=%s tools=%d cap_chars=%d",
            getattr(mcp_tool, "name", "unknown"),
            wrapped,
            _compute_tool_output_cap(context_length),
        )
    return wrapped


def _append_subagent_delegates(
    callables: list,
    subagent_rows: list,
    *,
    tenant_id: str,
    session_id: str,
    session_data: dict,
    diagnostics: list[dict] | None = None,
) -> None:
    """Append one delegate FunctionTool per active ``subagent`` tool row.

    The child's tool set is derived from *callables* as it stands at this
    point — the session's resolved pool.  The snapshot is taken *before*
    any delegate is appended, so at the root level no delegate ever sees
    itself or a sibling through inherited tools.  Since Issue #757 the loop
    itself lives in :func:`~..tools.subagent.build_delegate_tools`, because a
    delegated child below the depth ceiling builds its own delegate tools for
    the sibling personas the same way (never itself, never an ancestor).

    A failure to build a delegate is recorded in *diagnostics* (and logged
    at ERROR) instead of disappearing into a log line (Issue #635).
    """
    if not subagent_rows:
        return

    from ..tools.subagent import build_delegate_tools

    pool = list(callables)
    callables.extend(
        build_delegate_tools(
            subagent_rows,
            pool=pool,
            tenant_id=tenant_id,
            session_id=session_id,
            session_data=session_data,
            parent_temperature=float(session_data.get("temperature") or 0.7),
            used_names={getattr(c, "name", "") for c in callables},
            diagnostics=diagnostics,
        )
    )


def _append_subagent_control_tools(
    callables: list,
    subagent_rows: list,
    *,
    tenant_id: str,
    session_id: str,
    session_data: dict,
) -> None:
    """Append the sub-agent control tools (Issue #758).

    ``send_to_subagent`` / ``interrupt_subagent`` / ``list_subagents`` are only
    offered when the session has at least one subagent persona, and they are
    built from the pre-delegate pool (``callables`` minus any delegate or
    control tool) so continuing a child gives it exactly the tools a fresh
    child would get.
    """
    if not subagent_rows:
        return

    from ..tools.subagent_control import build_subagent_control_tools

    pool = [
        t
        for t in callables
        if not getattr(t, "_delegate_tool", False)
        and not getattr(t, "_subagent_control", None)
    ]
    callables.extend(
        build_subagent_control_tools(
            pool=pool,
            tenant_id=tenant_id,
            session_id=session_id,
            session_data=session_data,
        )
    )


def _build_compaction_strategy(
    model: Model,
    model_client: Any,
    tools: list,
) -> tuple[Any, Any] | tuple[None, None]:
    """Build a compaction strategy and tokenizer for tool-heavy agent runs.

    Only applies when tools are active (tool-less runs don't need compaction).
    Uses a two-layer defence:

    1. **ToolResultCompactionStrategy** — collapses older tool-call groups
       into compact summary messages, keeping the 3 most recent tool groups
       intact.  Signal is preserved (tool names + results), structural
       overhead is reclaimed.

    2. **TokenBudgetComposedStrategy** — enforces a hard token budget at
       70 % of the model's configured context length, with a 32K floor and
       the absolute ``COMPACTION_TOKEN_CEILING`` applied on top (Issue #652),
       so a large declared window cannot make the budget unreachable.
       If the budget is exceeded after step 1, the built-in fallback
       excludes the oldest message groups.

    Issue #661 — the composed strategy is
    :class:`~.turn_input.TurnInputPreservingCompaction`, which re-includes
    the turn's user message after MAF's pass: the fallback keeps only the last
    non-system group, and the model must never receive a conversation without
    the request the turn is about.  Its ``compacted_rounds`` counter feeds the
    ``context_compacted`` metric.

    Returns:
        A tuple of ``(compaction_strategy, tokenizer)``, or ``(None, None)``
        when no tools are active.
    """
    if not tools:
        return None, None

    try:
        tokenizer = CharacterEstimatorTokenizer()

        # Budget: 70 % of model context length, floor 32K, absolute ceiling
        # (Issue #652).  Without the ceiling a 1M-token window gets a 700K
        # token budget, so compaction never fires in a 300K-token turn.
        context_length = getattr(model, "context_length", None) or 128_000
        token_budget = max(32_000, int(context_length * 0.7))
        if COMPACTION_TOKEN_CEILING > 0:
            token_budget = min(token_budget, COMPACTION_TOKEN_CEILING)

        strategies = [
            # Step 1: collapse old tool results into compact summaries
            ToolResultCompactionStrategy(keep_last_tool_call_groups=3),
        ]

        compaction = TurnInputPreservingCompaction(
            token_budget=token_budget,
            tokenizer=tokenizer,
            strategies=strategies,
            early_stop=True,
        )

        logger.debug(
            "Compaction enabled: budget=%d tokens, context=%d, tools=%d",
            token_budget,
            context_length,
            len(tools),
        )
        return compaction, tokenizer

    except Exception:
        logger.warning(
            "Failed to build compaction strategy — running without compaction",
            exc_info=True,
        )
        return None, None


# ---------------------------------------------------------------------------
# Agent / Workflow execution
# ---------------------------------------------------------------------------


async def _run_agent(
    model: Model,
    model_client: Any,
    system_prompt: str,
    tools: list,
    user_message: str,
    agent_name: str,
    temperature: float = 0.7,
    reasoning_effort: str | None = None,
    function_invocation_kwargs: dict | None = None,
    metrics_out: dict | None = None,
    budget: RunBudget | None = None,
    history_messages: int = 0,
    contextualized: bool = False,
    context_plan: dict | None = None,
    turn_images: "_vision.TurnImages | None" = None,
) -> tuple[str, int, int, int]:
    """Run a simple MAF Agent.

    Args:
        function_invocation_kwargs: Forwarded to ``agent.run()`` for tool
            invocation layers (A2A ``ask_user`` tool uses ``task_id``).
        metrics_out: If not None, a dict that will be updated with
            per-turn timing and context-breakdown metrics.
        budget: Effective per-run step/input-token budget (Issue #595).
            Step enforcement on this path is delegated to MAF's
            ``max_iterations`` (bound when the client is built); a token
            overage is reported after the run because a non-streaming call
            cannot be interrupted mid-loop.
        history_messages: Messages replayed into the contextualized input
            (Issue #661), recorded in the turn's metrics.
        contextualized: Whether the input carried a replayed history block
            (Issue #661).

    Returns:
        A tuple of (response_text, tokens_in, tokens_out, cache_hit_tokens).
    """
    from agent_framework import Agent

    budget = budget or budget_from_settings(settings)

    default_options: dict = {"temperature": temperature}
    if reasoning_effort:
        default_options["reasoning_effort"] = reasoning_effort
    if getattr(model, "max_tokens", 0) and model.max_tokens > 0:
        default_options["max_tokens"] = model.max_tokens
    # Issue #447 — allow the LLM provider to return multiple tool_calls
    # in a single response so MAF can execute them concurrently.
    if settings.AGENT_PARALLEL_TOOLS_ENABLED and tools:
        default_options["allow_multiple_tool_calls"] = True

    compaction_strategy, tokenizer = _build_compaction_strategy(
        model, model_client, tools,
    )

    agent = Agent(
        client=model_client,
        name=agent_name,
        instructions=system_prompt,
        tools=tools,
        default_options=default_options,
        compaction_strategy=compaction_strategy,
        tokenizer=tokenizer,
    )

    _turn_start_s = time.monotonic()
    # Issue #791 — an image-bearing turn hands the model a content list (text
    # plus the images) instead of a plain string; a text-only turn is
    # byte-identical to before.
    run_input: Any = (
        _vision.build_user_input(user_message, turn_images)
        if turn_images is not None and turn_images.has_images
        else user_message
    )
    result = await agent.run(
        run_input,
        function_invocation_kwargs=function_invocation_kwargs,
    )
    _turn_end_s = time.monotonic()
    # Issue #661 — did in-run compaction rewrite the model's conversation?
    _context_compacted = bool(getattr(compaction_strategy, "compacted_rounds", 0))

    # Extract token counts (best-effort)
    tokens_in, tokens_out, cache_hit = _extract_token_counts(result)
    tool_calls = _count_result_tool_calls(result)
    # Issue #595 — a non-streaming run cannot be stopped mid-loop, so report a
    # token-budget overage after the fact instead of silently exceeding it.
    budget_exceeded = bool(
        budget.max_input_tokens > 0
        and tokens_in >= budget.max_input_tokens
    )
    if budget_exceeded:
        logger.warning(
            "Non-streaming run reached input-token budget (%d, source=%s) "
            "after %d input tokens / %d tool calls",
            budget.max_input_tokens, budget.max_input_tokens_source,
            tokens_in, tool_calls,
        )

    # Populate metrics if requested
    if metrics_out is not None:
        metrics_out.update(_compute_turn_metrics(
            turn_start_s=_turn_start_s,
            turn_end_s=_turn_end_s,
            first_token_at_s=None,
            tool_durations_s=[],
            steps=0,
            cache_hit_tokens=cache_hit,
            timing_model="none",
            system_prompt_tokens=_estimate_tokens(system_prompt or ""),
            tool_definition_tokens=_estimate_tool_definitions(tools),
            tokens_in=tokens_in,
            tool_calls=tool_calls,
            budget=budget.to_dict(),
            budget_exceeded=budget_exceeded,
            budget_kind="input_tokens" if budget_exceeded else None,
            budget_enforced=True,
            # Issue #661 — the digest is of the exact string handed to
            # ``agent.run`` above, not of the stored row.
            user_message=user_message,
            history_messages=history_messages,
            contextualized=contextualized,
            context_compacted=_context_compacted,
            context_plan=context_plan,
        ))

    # result could be a string or a structured object
    if isinstance(result, str):
        response_text, cache_out = result, cache_hit
    elif hasattr(result, "final_output"):
        # MAF may return an object with a .final_output attribute
        response_text, cache_out = str(result.final_output), cache_hit
    elif hasattr(result, "content"):
        response_text, cache_out = str(result.content), 0
    else:
        response_text, cache_out = str(result), 0

    if budget_exceeded:
        response_text += _budget_notice(
            budget,
            steps=0,
            tool_calls=tool_calls,
            input_tokens=tokens_in,
        )

    return response_text, tokens_in, tokens_out, cache_out


async def _run_workflow(
    model: Model,
    skill: Skill,
    model_client: Any,
    system_prompt: str,
    tools: list,
    user_message: str,
    agent_name: str,
    temperature: float = 0.7,
    reasoning_effort: str | None = None,
    function_invocation_kwargs: dict | None = None,
    db: AsyncSession | None = None,
    session_context: str | None = None,
) -> tuple[str, int, int, int]:
    """Run a MAF Workflow via the registry.

    No fallback to single-agent execution — raises on any error.

    Args:
        function_invocation_kwargs: Forwarded to ``agent.run()`` for tool
            invocation layers (A2A ``ask_user`` tool uses ``task_id``).
        db: Database session for resolving model records and tools.
        session_context: Optional current-session block (Issue #572) appended to
            every step's instructions.

    Returns:
        A tuple of (response_text, tokens_in, tokens_out, cache_hit_tokens).

    Raises:
        ValidationError: If the skill has no maf_target_key or the workflow
            definition is invalid.
        NotFoundError: If the workflow module is not registered.
    """
    from ..agents.workflows.engine import (
        build_workflow,
        run_workflow as engine_run_workflow,
        _extract_token_counts_from_workflow,
    )
    from ..services.workflow_definition_resolver import (
        load_definition,
        ensure_definition_enabled,
    )

    if skill is None or not skill.maf_target_key:
        raise ValidationError("Workflow execution requires a skill with a maf_target_key")

    # Build the workflow (requires DB session to resolve Model records)
    if db is None:
        from ..db.base import AsyncSessionLocal
        db = AsyncSessionLocal()
        need_close = True
    else:
        need_close = False

    try:
        resolved = await load_definition(db, skill.tenant_id, skill.maf_target_key)
        await ensure_definition_enabled(db, skill.tenant_id, skill.maf_target_key)
        defn = resolved.definition

        # Durable checkpointing is enabled for this run.  This non-streaming
        # path is used by autopilot / scheduled execution, which has no chat
        # session, so session_id and message_id stay None: these checkpoints
        # are addressable only by tenant and workflow name.
        from ..agents.workflows.checkpoint_storage import MariaDBCheckpointStorage

        checkpoint_storage = MariaDBCheckpointStorage(
            tenant_id=skill.tenant_id,
            session_id=None,
            message_id=None,
        )
        workflow = await build_workflow(
            defn=defn,
            db=db,
            tenant_id=skill.tenant_id,
            extra_tools=tools,
            base_temperature=temperature,
            base_reasoning_effort=reasoning_effort,
            default_model_id=skill.default_model_id,
            checkpoint_storage=checkpoint_storage,
            session_context=session_context,
        )

        # Execute the workflow
        output_text, result = await engine_run_workflow(
            workflow=workflow,
            message=user_message,
            function_invocation_kwargs=function_invocation_kwargs,
            checkpoint_storage=checkpoint_storage,
        )

        # Extract token counts
        tokens_in, tokens_out, cache_hit = _extract_token_counts_from_workflow(result)

        return output_text, tokens_in, tokens_out, cache_hit

    finally:
        if need_close:
            await db.close()


# ---------------------------------------------------------------------------
# Fresh DB session helper (for background fire-and-forget tasks)
# ---------------------------------------------------------------------------


async def _fresh_db_session() -> AsyncSession:
    """Create a new async DB session independent of the current request.

    Used by ``asyncio.ensure_future`` background tasks (e.g. embedding)
    that outlive the request-response cycle and therefore can't reuse
    the request-scoped ``db`` session.
    """
    from ..db.base import AsyncSessionLocal
    return AsyncSessionLocal()


async def _schedule_message_embedding(**kwargs: Any) -> None:
    """Embed one message in the background, owning (and closing) its session.

    Issue #634 — the session used to be created by the caller and handed to a
    fire-and-forget task that never closed it; on any error the connection
    stayed checked out and the pool leaked.
    """
    db = await _fresh_db_session()
    try:
        from ..services.embedding_service import embed_message as _embed_msg

        await _embed_msg(db=db, **kwargs)
    except Exception:
        logger.warning(
            "Failed to embed message %s", kwargs.get("message_id"), exc_info=True
        )
    finally:
        try:
            await db.close()
        except Exception:
            logger.debug("Failed to close embedding DB session", exc_info=True)


# ---------------------------------------------------------------------------
# Message persistence
# ---------------------------------------------------------------------------


async def _persist_user_message(
    db: AsyncSession,
    session_id: str,
    is_temporary: bool,
    user_message: str,
) -> str:
    """Persist just the user message, returning its ID.

    Used by the streaming path so the user message is visible even if
    the agent run fails."""
    content = [{"type": "text", "text": user_message}]
    user_msg_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    if is_temporary:
        await append_temp_message(
            session_id,
            {
                "id": user_msg_id,
                "sender": "user",
                "content": content,
                "created_at": now.isoformat(),
            },
        )
    else:
        msg = Message(
            id=user_msg_id,
            session_id=session_id,
            sender="user",
            content=content,
            created_at=now,
        )
        db.add(msg)
        await db.commit()

    return user_msg_id


async def _persist_assistant_message(
    db: AsyncSession,
    session_id: str,
    is_temporary: bool,
    assistant_response: str,
    model_id: str,
    model_name: str | None = None,
    model_provider: str | None = None,
    content_segments: list[dict] | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    message_id: str = "",
    metrics: dict | None = None,
) -> str:
    """Persist just the assistant message, returning its ID.

    If message_id is provided, it is reused as the persisted row ID;
    otherwise a new UUID is generated.

    *content_segments* is the caller-closed, chronological list of
    ``reasoning`` / ``function_call`` / ``function_result`` parts
    (Issue #537).  Array position is the order.
    """
    content: list[dict] = list(content_segments or [])

    # Always append the final text response, stripped of any leaked
    # <function_calls> XML (DeepSeek thinking-mode artifact).  Issue #640 —
    # `_strip_raw_tool_xml` now preserves whitespace when no markup was
    # removed, so the final answer is trimmed here (only the answer, never the
    # reasoning segments).
    clean_text = _strip_raw_tool_xml(assistant_response).strip()
    if clean_text:
        content.append({"type": "text", "text": clean_text})

    # Issue #531 — session usage metrics (last element).
    if metrics:
        content.append({"type": "metrics", **metrics})
    assistant_msg_id = message_id or str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    if is_temporary:
        await append_temp_message(
            session_id,
            {
                "id": assistant_msg_id,
                "sender": "assistant",
                "content": content,
                "model_id": model_id,
                "model_name": model_name,
                "model_provider": model_provider,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "created_at": now.isoformat(),
            },
        )
    else:
        msg = Message(
            id=assistant_msg_id,
            session_id=session_id,
            sender="assistant",
            content=content,
            model_id=model_id,
            tokens_in=tokens_in if tokens_in > 0 else None,
            tokens_out=tokens_out if tokens_out > 0 else None,
            created_at=now,
        )
        db.add(msg)
        await db.commit()

    return assistant_msg_id


async def _persist_messages(
    db: AsyncSession,
    session_id: str,
    is_temporary: bool,
    user_message: str,
    assistant_response: str,
    model_id: str,
    model_name: str | None = None,
    model_provider: str | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    metrics: dict | None = None,
) -> tuple[str, str]:
    """Persist the user message and assistant response.

    Returns:
        A tuple of (user_message_id, assistant_message_id).
    """
    user_msg_content = [{"type": "text", "text": user_message}]
    clean_response = _strip_raw_tool_xml(assistant_response).strip()
    assistant_msg_content = [{"type": "text", "text": clean_response}]

    # Issue #531 — session usage metrics (last element).
    if metrics:
        assistant_msg_content.append({"type": "metrics", **metrics})

    if is_temporary:
        # Store in Redis
        user_msg_id = str(uuid.uuid4())
        assistant_msg_id = str(uuid.uuid4())
        await append_temp_message(
            session_id,
            {
                "id": user_msg_id,
                "sender": "user",
                "content": user_msg_content,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        await append_temp_message(
            session_id,
            {
                "id": assistant_msg_id,
                "sender": "assistant",
                "content": assistant_msg_content,
                "model_id": model_id,
                "model_name": model_name,
                "model_provider": model_provider,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return user_msg_id, assistant_msg_id
    else:
        # Store in MariaDB
        now = datetime.now(timezone.utc)
        user_msg_id = str(uuid.uuid4())
        user_msg = Message(
            id=user_msg_id,
            session_id=session_id,
            sender="user",
            content=user_msg_content,
            created_at=now,
        )
        db.add(user_msg)
        await db.flush()

        assistant_msg_id = str(uuid.uuid4())
        assistant_msg = Message(
            id=assistant_msg_id,
            session_id=session_id,
            sender="assistant",
            content=assistant_msg_content,
            model_id=model_id,
            tokens_in=tokens_in if tokens_in > 0 else None,
            tokens_out=tokens_out if tokens_out > 0 else None,
            created_at=datetime.now(timezone.utc),
        )
        db.add(assistant_msg)
        await db.commit()

        return user_msg_id, assistant_msg_id


# =============================================================================
# Phase 7 — Streaming Agent Runner
# =============================================================================


def _snapshot_model_info(cfg: Any) -> dict:
    """Plain-value model metadata captured before tools can poison ``db``.

    Issue #634 — the terminal path used to read ``cfg.model.id`` (etc.) after
    the agent had run.  A tool that swallowed a DB error leaves the shared
    session in ``PendingRollback`` and expires the ORM model instance, so that
    read raised and the produced answer was never persisted.  Everything the
    terminal path needs is captured here, while the session is still healthy.
    """
    if cfg is None:
        return {
            "id": "unknown",
            "name": None,
            "model_id": None,
            "provider": None,
            "base_url": None,
            "api_key": None,
            "follow_up_questions_enabled": False,
            "input_price_per_1m": None,
            "output_price_per_1m": None,
            "cache_hit_price_per_1m": None,
        }
    model = getattr(cfg, "model", None)
    return {
        "id": str(getattr(model, "id", "") or "unknown"),
        "name": getattr(model, "name", None),
        "model_id": getattr(model, "model_id", None),
        "provider": getattr(model, "provider", None),
        "base_url": getattr(model, "base_url", None),
        "api_key": getattr(model, "api_key", None),
        "follow_up_questions_enabled": bool(
            getattr(model, "follow_up_questions_enabled", False) or False
        ),
        "input_price_per_1m": getattr(model, "input_price_per_1m", None),
        "output_price_per_1m": getattr(model, "output_price_per_1m", None),
        "cache_hit_price_per_1m": getattr(model, "cache_hit_price_per_1m", None),
    }


async def _heal_shared_db_session(db: Any) -> None:
    """Roll back a shared session left in a failed transaction (Issue #634).

    Tools catch their own DB errors and return an error payload, but a failed
    flush leaves the shared ``AsyncSession`` in ``PendingRollback`` for the
    rest of the turn.  Healing it here means one bad tool write cannot poison
    the remaining tool calls.  Never raises.
    """
    try:
        healer = getattr(db, "rollback_if_failed", None)
        if healer is not None:
            if await healer():
                logger.warning(
                    "Rolled back a failed shared agent DB session; the turn continues"
                )
        elif not getattr(db, "is_active", True):
            await db.rollback()
            logger.warning(
                "Rolled back a failed shared agent DB session; the turn continues"
            )
    except Exception:
        logger.debug("Could not heal the shared agent DB session", exc_info=True)


async def run_agent_stream(
    session_data: dict,
    user_message: str,
    db: AsyncSession,
    current_user: User | None = None,
    message_id: str = "",
    file_ids: list[str] | None = None,
    extra_tools: list | None = None,
    function_invocation_kwargs: dict | None = None,
    skip_user_persist: bool = False,
    run_id: str | None = None,
    approval_resume: dict | None = None,
) -> AsyncIterator[dict]:
    """Assemble and run a MAF agent, yielding typed SSE event dicts.

    Each yielded dict has the shape ``{"event": str, "data": str}``
    where ``data`` is a JSON-encoded string matching the schema in
    ``docs/streaming-protocol.md §5``.

    Args:
        session_data: Unified session dict (from DB or Redis).
        user_message: The text the user sent.
        db: Active async DB session.
        current_user: The authenticated user (or None for guest sessions).
        message_id: Pre-generated UUID for the assistant message (used
            for client-side correlation across all events AND, when provided,
            reused as the persisted assistant row id so the frontend can
            reconcile the streaming bubble against the DB row without an
            id-swap — Issue #515).
        file_ids: Optional list of FileUpload IDs to link to the user message.
        extra_tools: Optional list of additional ``@tool``-decorated callables
            to inject beyond those resolved from the session configuration.
        function_invocation_kwargs: Optional kwargs forwarded to tool invocation
            layers (used by autopilot ``task_complete`` tool).
        skip_user_persist: When True, skip persisting the user message to
            the DB.  Used by the autopilot controller on turn 1 when the
            user's original message was already persisted by the caller
            (``_handle_streaming_autopilot``) before the background task
            started.
        run_id: Issue #694 — the authoritative chat run id.  Passed to the
            helper as ``--run-id`` and used to bind approval tokens.  When
            absent (widget/demo/autopilot) a destructive command is refused
            with ``approval_unavailable`` instead of pausing.
        approval_resume: Issue #694 — the plain-dict grant built after the
            user approved a paused command.  When set, the run executes that
            exact command once and continues the model from its result.

    Yields:
        Dicts with ``event`` and ``data`` keys suitable for
        ``EventSourceResponse``.
    """
    # Issue #634 — serialize this turn's DB access.  MAF runs a tool batch
    # with ``asyncio.gather`` against this single session; concurrent use
    # leaves it in ``PendingRollback`` and used to take the answer with it.
    from ..db.serialized import SerializedSession as _SerializedSession

    db = _SerializedSession(db)

    # Use session_data for tenant_id — current_user may be a detached ORM
    # object in the background task context (MissingGreenlet fix).
    tenant_id = session_data.get("tenant_id", "") or (
        current_user.tenant_id if current_user else ""
    )
    session_id = session_data["id"]
    is_temporary = session_data.get("is_temporary", False)

    # Issue #634 — snapshot the authenticated user's fields too.  The terminal
    # path used to read them off the ORM instance, which raises once a failed
    # tool flush has expired it (see ``_snapshot_model_info``).
    user_info = {
        "tenant_id": getattr(current_user, "tenant_id", "") or "",
        "id": getattr(current_user, "id", "") or "",
        "email": getattr(current_user, "email", "") or "",
        "full_name": getattr(current_user, "display_name", "") or "",
    }

    # Issue #694 — the gate context is set at the top of the try below so the
    # workspace tool builder sees the run id; reset in the finally.
    _gate_token = None
    if approval_resume is not None:
        skip_user_persist = True

    accumulated_text: str = ""
    accumulated_reasoning: str = ""
    accumulated_segments: list[dict] = []
    segments_to_persist: list[dict] = []
    step_index: int = 0
    _stream_token_info: dict = {}  # mutated by _run_agent_stream to propagate token counts
    cfg = None

    # Issue #608 — the producer reports how the run ended.  These are set by
    # the paths below and turned into exactly one `run_terminal` frame after
    # the persistence `finally`, so `_run_agent_background` never has to
    # infer "completed" from "the generator ended normally".
    terminal_outcome: str | None = None
    terminal_error_code: str | None = None
    terminal_error_message: str | None = None
    cancelled_by_flag = False
    assistant_persisted = False
    persisted_message_id: str | None = None
    # Issue #634 — plain-value model metadata captured before tools run, so the
    # terminal path never reads an ORM attribute that a poisoned session has
    # expired.  ``persistence_error`` is the reason a produced answer could not
    # be saved (None when it was saved or nothing was produced).
    model_info: dict = _snapshot_model_info(None)
    persistence_error: str | None = None

    # Persist the user message immediately so it's always visible,
    # even if the agent run fails.
    # Can be skipped when the caller already persisted it (autopilot
    # turn 1 — see ``_handle_streaming_autopilot``).
    if skip_user_persist:
        user_msg_id = ""
    else:
        user_msg_id = await _persist_user_message(
            db=db,
            session_id=session_id,
            is_temporary=is_temporary,
            user_message=user_message,
        )

    # Issue #756 — a ``history_mode: prefix`` fork replays the conversation up
    # to, but not including, this turn: the just-persisted user message is the
    # one the chat is being asked to answer, so it must not appear inside the
    # child's context block as well.
    session_data["_in_flight_message_id"] = user_msg_id or ""

    # Link file uploads to the user message
    if file_ids and not is_temporary and current_user is not None:
        from ..services import upload_service as _upload_svc

        await _upload_svc.link_uploads_to_message(
            db=db,
            file_ids=file_ids,
            message_id=user_msg_id,
            user_id=current_user.id,
        )

    # ---- Background: embed user message for cross-session retrieval -----
    if not is_temporary and current_user is not None:
        try:
            asyncio.ensure_future(_schedule_message_embedding(
                message_id=user_msg_id,
                user_id=current_user.id,
                tenant_id=current_user.tenant_id,
                text=user_message,
            ))
        except Exception:
            logger.warning("Failed to schedule embedding for message %s", user_msg_id, exc_info=True)

    # Issue #574 — initialised before the try so the finally block can always
    # drain the sub-agent side channel, even when setup fails early.
    subagent_bus: SubagentBus | None = None
    subagent_state: dict = new_subagent_state()
    accumulated_segments: list[dict] = []
    accumulated_reasoning = ""
    accumulated_text = ""

    try:
        # Issue #711 — the session's effective workspace access level and
        # directory.  The ceiling is resolved from the freshly loaded
        # connection; the workspace tool builder applies it again per launch so
        # a stale session value can never widen one.
        from ..services import workspace_service as _workspace_svc

        _workspace_access = session_data.get("workspace_effective_access") or (
            _workspace_svc.effective_session_access(
                session_data.get("workspace_access"),
                session_data.get("workspace_max_access"),
            )
        )
        _gate_token = workspace_gate.set_run_context(
            run_id=run_id,
            session_id=session_id,
            user_id=user_info["id"] or session_data.get("user_id", ""),
            tenant_id=tenant_id,
            is_temporary=bool(is_temporary),
            user_message=user_message,
            # Issue #762 — a plan-mode run is read-only for anything that asks
            # the gate (delegated sub-agents resolve their grant against this
            # level, so a child cannot be handed the shell a plan run lacks).
            access="read_only" if session_data.get("_plan_mode") else _workspace_access,
            workspace_path=session_data.get("workspace_path"),
        )
        # ---- 1-6. Resolve session config --------------------------------
        cfg = await _resolve_session_config(db, session_data, tenant_id, current_user, file_ids=file_ids, user_message=user_message)
        # Issue #634 — read every model attribute the terminal path needs now,
        # while the session is healthy (see ``_snapshot_model_info``).
        model_info = _snapshot_model_info(cfg)

        # Issue #635 — surface non-fatal setup problems (e.g. a subagent
        # delegate that could not be built) to the client instead of only
        # leaving them in the log.
        for _warning_event in _diagnostic_events(
            cfg.diagnostics,
            session_id=session_id,
            message_id=message_id,
        ):
            yield _warning_event

        # ---- Assemble the streaming tool list ------------------------------
        # Issue #681 — built before context assembly so the planner can size
        # the real tool-definition overhead of the request.
        _stream_tools = cfg.active_tool_callables
        # Ensure session_data / session_id / session_url are always available to
        # tools (Issues #297, #572)
        function_invocation_kwargs = _seed_invocation_kwargs(
            function_invocation_kwargs, session_data
        )

        # Plan mode (Issue #762) withholds the scheduling pair: it is a
        # read-only answer and ``confirm_schedule`` creates a real task.
        if not session_data.get("_plan_mode"):
            from ..tools.propose_schedule import propose_schedule
            from ..tools.confirm_schedule import confirm_schedule
            _stream_tools = list(_stream_tools) + [propose_schedule, confirm_schedule]
        if extra_tools:
            _stream_tools = list(_stream_tools) + list(extra_tools)

        # ---- Build contextualized message (history + auto-summarization) --
        # Issue #661 — record whether the agent input is the stored message or
        # a history-prefixed string, and how much was replayed.
        # Issue #681 — the row persisted for this turn is the same string that
        # is appended as ``Current message: …``, so it is excluded from the
        # replayed history instead of appearing twice.
        # Issue #791 — image attachments.  The guard runs here as well as at
        # the HTTP layer so no entry point can bypass it, and a workflow run
        # refuses an image instead of dropping it.
        _image_uploads = await _vision_turn_uploads(
            db,
            model=cfg.model,
            tenant_id=tenant_id,
            file_ids=file_ids,
        )
        _vision.refuse_images_in_mode(cfg.execution_type, _image_uploads)
        _vision_diagnostics: list[dict] = []

        _context_stats: dict = {}
        _context_plan: dict = {}
        _replayed_user_ids: list[str] = []
        input_messages = None
        summary_info = None
        if approval_resume is not None:
            # Issue #694 — execute the approved command once, then hand the
            # model a fabricated tool-call/result pair to continue from.
            input_messages, _resume_events = await workspace_gate.prepare_resume(
                approval_resume,
                active_tool_callables=cfg.active_tool_callables,
                cap_chars=_compute_tool_output_cap(
                    getattr(cfg.model, "context_length", None)
                ),
            )
            for _resume_event in _resume_events:
                yield _resume_event
            contextualized_message = "(resumed after an approved command)"
            _history_messages = 0
            _contextualized = False
        else:
            contextualized_message, summary_info = await _maybe_summarize_and_build_context(
                db=db,
                session_data=session_data,
                cfg=cfg,
                user_message=user_message,
                context_stats=_context_stats,
                tool_definition_tokens=_estimate_tool_definitions(
                    _stream_tools, estimate=estimate_tokens_conservative
                ),
                exclude_message_ids={user_msg_id} if user_msg_id else None,
                plan_out=_context_plan,
                image_count=len(_image_uploads),
                replay_image_ids_out=_replayed_user_ids,
            )
            _history_messages = int(_context_stats.get("history_messages", 0) or 0)
            _contextualized = bool(_context_stats.get("contextualized", False))

        # Issue #791 — build the image parts now that the replayed user turns
        # are known.  A skipped image is reported, an unusable set fails the
        # turn before any provider call.  The approval-resume input carries no
        # images: it is a fabricated tool-result conversation.
        _turn_images = await _vision_finish_turn_images(
            db,
            model=cfg.model,
            tenant_id=tenant_id,
            file_ids=file_ids,
            uploads=_image_uploads,
            replay_message_ids=(
                [] if approval_resume is not None else _replayed_user_ids
            ),
            context_plan=_context_plan,
            diagnostics=_vision_diagnostics,
        )
        for _warning_event in _diagnostic_events(
            _vision_diagnostics,
            session_id=session_id,
            message_id=message_id,
        ):
            yield _warning_event
        _stream_token_info["context_plan"] = _context_plan
        if (
            approval_resume is None
            and getattr(cfg, "execution_type", "") in ("workflow", "workflow_based")
        ):
            # Issue #694 — workflow runs keep their own approval machinery;
            # the workspace gate refuses rather than pausing mid-workflow.
            _gate_context = workspace_gate.current_context()
            if _gate_context is not None:
                _gate_context.pauses_allowed = False

        # ---- Pre-flight balance check -----------------------------------------
        if current_user is not None:
            try:
                await check_balance_or_raise(db, tenant_id)
            except Exception:
                raise

        # Emit summarized event if auto-summarization happened
        if summary_info:
            yield {
                "event": "summarized",
                "data": json.dumps({
                    "session_id": session_id,
                    "message_id": message_id,
                    "summary": summary_info["summary_text"],
                    "summarized_message_count": summary_info["summarized_count"],
                    "tokens_saved": summary_info["tokens_saved"],
                }),
            }

        # Issue #681 — a failed/partial summarization is not silent: the turn
        # continues with a bounded history, and the user is told.
        if _context_plan.get("summarization_error"):
            yield _sse_event("warning", {
                "code": "summarization_failed",
                "message": _context_plan["summarization_error"],
            }, session_id=session_id, message_id=message_id)

        # ---- 7. Run agent or workflow (streaming) ------------------------
        logger.info(
            "Stream execution: type=%s, skill=%s",
            cfg.execution_type,
            getattr(cfg.skill, "name", None) if cfg.skill else None,
        )

        # Issue #595 — expose the effective budget on every agent turn,
        # including runs that finish normally without crossing a threshold.
        # Workflow runs do not enforce the per-skill budget, so do not
        # advertise one there.
        if (
            cfg.run_budget is not None
            and cfg.execution_type not in ("workflow", "workflow_based")
        ):
            _stream_token_info["budget"] = cfg.run_budget.to_dict()

        if cfg.execution_type in ("workflow", "workflow_based"):
            stream = _run_workflow_stream(
                model=cfg.model,
                skill=cfg.skill,
                model_client=cfg.model_client,
                system_prompt=cfg.system_prompt,
                tools=_stream_tools,
                user_message=contextualized_message,
                agent_name=cfg.agent_name,
                session_id=session_id,
                message_id=message_id,
                token_counts=_stream_token_info,
                temperature=cfg.temperature,
                reasoning_effort=cfg.reasoning_effort,
                function_invocation_kwargs=function_invocation_kwargs,
                db=db,
                session_context=_build_session_context_block(session_data),
                history_messages=_history_messages,
                contextualized=_contextualized,
            )
        else:
            stream = _run_agent_stream(
                model=cfg.model,
                model_client=cfg.model_client,
                system_prompt=cfg.system_prompt,
                tools=_stream_tools,
                user_message=contextualized_message,
                agent_name=cfg.agent_name,
                session_id=session_id,
                message_id=message_id,
                token_counts=_stream_token_info,
                temperature=cfg.temperature,
                reasoning_effort=cfg.reasoning_effort,
                function_invocation_kwargs=function_invocation_kwargs,
                budget=cfg.run_budget,
                history_messages=_history_messages,
                contextualized=_contextualized,
                input_messages=input_messages,
                # Issue #661 — the wrap-up call needs the user's actual
                # request, not the history-prefixed agent input.
                original_user_message=user_message,
                # Issue #791 — the images this turn attaches to its user message.
                turn_images=_turn_images if input_messages is None else None,
            )
        # Issue #574 — side channel for delegated sub-agent progress.  Created
        # before the stream is consumed so delegate tools can find it.
        subagent_bus = SubagentBus(session_id=session_id)
        register_bus(session_id, subagent_bus)

        event_count = 0
        async for event_dict in _multiplex_with_subagents(stream, subagent_bus):
            event_count += 1

            # Delegated sub-agent events fold into the nested payload and are
            # forwarded verbatim; they never carry parent text/tool state.
            if accumulate_subagent_event(event_dict, subagent_state):
                yield event_dict
                continue

            # Check for cancellation before each yield
            if await check_stream_cancel(session_id):
                await clear_stream_cancel(session_id)
                cancelled_by_flag = True
                logger.warning(
                    "Stream cancelled for session %s — partial content will be persisted",
                    session_id,
                )
                # Persist whatever we have so far
                accumulated_segments, accumulated_reasoning, accumulated_text = _accumulate_stream_state(
                    event_dict, accumulated_segments, accumulated_reasoning, accumulated_text,
                )
                break

            # Accumulate text from token events
            accumulated_segments, accumulated_reasoning, accumulated_text = _accumulate_stream_state(
                event_dict, accumulated_segments, accumulated_reasoning, accumulated_text,
            )

            # Issue #634 — a tool that swallowed a DB error leaves the shared
            # session in a failed transaction; heal it before the next step so
            # one bad write cannot poison the rest of the turn.
            if not getattr(db, "is_active", True):
                await _heal_shared_db_session(db)

            # A delegate result must not be attached before the child's own
            # events have been folded in, so drain the bus here first.
            if event_dict.get("event") == "tool_result":
                for extra in subagent_bus.drain_nowait():
                    accumulate_subagent_event(extra, subagent_state)
                    yield extra
                _attach_subagent_payloads(accumulated_segments, subagent_state)
                # Issue #721 — a gate failure that left a gated workspace
                # action unexecuted (the approval row could not be persisted)
                # becomes a `warning` SSE event the chat UI shows as a toast,
                # instead of only a log line and a tool result the model may
                # paraphrase away.  The drain is destructive, so the warning
                # is emitted once and never replayed on reconnect.
                for _gate_warning in _workspace_gate_warning_events(
                    session_id=session_id,
                    message_id=message_id,
                ):
                    yield _gate_warning

            yield event_dict

    except Exception as exc:
        # Ignore the harmless httpx ContextVar cleanup error that always
        # fires at stream end — it should NOT prevent normal completion
        # (message_complete, follow-ups, auto-tags, etc.).
        err_str = str(exc)
        if "inner_response_telemetry_captured_fields" in err_str:
            logger.debug("Ignoring httpx ContextVar error at stream end")
        else:
            # Issue #608 — the cause must survive even when no client is
            # attached.  Previously it existed only inside the SSE frame, so
            # the silent production failure (#607) left no trace anywhere.
            logger.exception(
                "run_agent_stream failed session_id=%s message_id=%s",
                session_id, message_id,
            )
            terminal_outcome = "failed"
            terminal_error_code = _exc_to_error_code(exc)
            terminal_error_message = err_str[:1000]
            yield {
                "event": "error",
                "data": json.dumps({
                    "session_id": session_id,
                    "message_id": message_id,
                    "code": terminal_error_code,
                    "message": err_str,
                }),
            }
            # Do NOT return: the finally must still persist partial output,
            # and the producer must still emit its single terminal frame.

    finally:
        # ---- Ensure partial results are ALWAYS persisted, even when the
        #      client disconnects (GeneratorExit skips post-finally code).
        #      We must NOT yield during GeneratorExit — it raises
        #      RuntimeError and causes "ASGI callable returned without
        #      completing response".  Persistence-only here. (Issue #206) --
        # IMPORTANT: every step below gets its own try and its own fresh
        # session, because the ``db`` session passed from
        # ``_handle_streaming_message`` may be rolled back or closed by the
        # outer generator's cleanup, and a tool may have left it in a failed
        # transaction (Issue #634).
        # ---- 1/4. Sub-agent drain (best effort — never blocks persistence) --
        try:
            # Issue #574 — fold in any child events that arrived after the
            # last parent event so their payloads are still persisted, then
            # release the per-run bus.
            if subagent_bus is not None:
                for _extra in subagent_bus.drain_nowait():
                    accumulate_subagent_event(_extra, subagent_state)
                _attach_subagent_payloads(accumulated_segments, subagent_state)
                # Child tokens are billed with the turn (Issue #574).  The
                # parent's own counts were written by _run_agent_stream before
                # the multiplexer returned, so adding here keeps them together.
                _fold_subagent_usage(_stream_token_info, subagent_bus)
                remove_bus(session_id)
        except Exception:
            logger.exception(
                "Failed to drain sub-agent events on stream close session_id=%s",
                session_id,
            )

        # Snapshot AFTER the fold, so the persisted row, usage log, and
        # ``message_complete`` all report the same child-inclusive totals.
        segments_to_persist = _flush_reasoning_segment(
            accumulated_segments, accumulated_reasoning
        )
        tokens_in = _stream_token_info.get("in", 0) or 0
        tokens_out = _stream_token_info.get("out", 0) or 0
        cache_hit_tokens_stream = _stream_token_info.get("cache_hit", 0) or 0
        metrics_payload: dict | None = _stream_token_info.get("metrics")

        # ---- 2/4. Heal a poisoned shared session (Issue #634) ---------------
        await _heal_shared_db_session(db)

        # ---- 3/4. Persist the answer (critical) -----------------------------
        # Every ORM value comes from the plain-value snapshots: reading
        # ``cfg.model.*`` / ``current_user.*`` after the agent ran could raise
        # (expired instance on a poisoned session) and lose a produced answer.
        from ..db.base import AsyncSessionLocal as _AsyncSessionLocal

        if accumulated_text or segments_to_persist:
            for _attempt in (1, 2):
                try:
                    async with _AsyncSessionLocal() as _persist_db:
                        persisted_message_id = await _persist_assistant_message(
                            db=_persist_db,
                            session_id=session_id,
                            is_temporary=is_temporary,
                            assistant_response=accumulated_text,
                            model_id=model_info["id"],
                            model_name=model_info["name"],
                            model_provider=model_info["provider"],
                            content_segments=segments_to_persist,
                            tokens_in=tokens_in,
                            tokens_out=tokens_out,
                            message_id=message_id,
                            metrics=metrics_payload,
                        )
                    assistant_persisted = True
                    persistence_error = None
                    break
                except Exception as exc:
                    persistence_error = f"{type(exc).__name__}: {exc}"[:500]
                    logger.exception(
                        "Failed to persist assistant message (attempt %d/2) "
                        "session_id=%s message_id=%s chars=%d",
                        _attempt, session_id, message_id,
                        len(accumulated_text),
                    )
            if assistant_persisted:
                logger.info(
                    "Persisted assistant message %s for session %s (%d chars)",
                    persisted_message_id, session_id, len(accumulated_text),
                )

        # The persisted row is authoritative now; drop the live overlay so a
        # subsequent /usage read cannot count this turn twice.
        if not getattr(settings, "TESTING", False):
            try:
                await asyncio.wait_for(
                    clear_live_usage(session_id), timeout=1.0
                )
            except Exception:
                logger.debug(
                    "Live usage clear failed for session %s",
                    session_id,
                    exc_info=True,
                )

        # ---- 4/4. Usage log + tenant balance (best effort, own session) -----
        if cfg is not None and current_user is not None:
            try:
                async with _AsyncSessionLocal() as _usage_db:
                    usage_log = await write_usage_log(
                        db=_usage_db,
                        tenant_id=user_info["tenant_id"],
                        tenant_name=getattr(cfg, "tenant_name", "") or "",
                        user_id=user_info["id"],
                        user_email=user_info["email"],
                        user_full_name=user_info["full_name"],
                        model_id=model_info["id"],
                        model_name=model_info["name"],
                        provider=model_info["provider"],
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cache_hit_tokens=cache_hit_tokens_stream,
                        input_price=model_info["input_price_per_1m"],
                        output_price=model_info["output_price_per_1m"],
                        cache_hit_price=model_info["cache_hit_price_per_1m"],
                    )
                    # ---- Warn about missing pricing -------------------------
                    if usage_log is not None and usage_log.cost is None:
                        logger.warning(
                            "Model '%s' (provider=%s) has no pricing configured — "
                            "usage not deducted from tenant %s",
                            model_info["name"],
                            model_info["provider"],
                            user_info["tenant_id"],
                        )
                    # ---- Deduct usage cost from tenant balance ---------------
                    if usage_log is not None and usage_log.cost is not None:
                        try:
                            await deduct_usage(
                                _usage_db,
                                tenant_id=user_info["tenant_id"],
                                cost_eur=usage_log.cost,
                                reference_type="usage_log",
                                reference_id=usage_log.id,
                            )
                        except Exception:
                            logger.exception(
                                "Failed to deduct usage from tenant balance (streaming)"
                            )
            except Exception:
                logger.exception("Failed to write usage log (streaming)")

        # ---- Close ERPNext httpx clients & MCPTool connections -----------
        if cfg is not None and cfg.cleanup_clients:
            for client in cfg.cleanup_clients:
                try:
                    if hasattr(client, "aclose"):
                        await client.aclose()
                    else:
                        await client.close()
                except Exception:
                    logger.debug("Failed to close client %s", type(client).__name__, exc_info=True)

        if _gate_token is not None:
            workspace_gate.reset_run_context(_gate_token)

    # ---- Issue #608: exactly one producer-reported terminal state -------
    # Reached on every path that is not a GeneratorExit.  `completed` is
    # only claimable when an assistant message was actually persisted;
    # otherwise the run is a failure that the durable record can explain.
    _approval_pending = bool(_stream_token_info.get("approval_pending"))
    if terminal_outcome is None:
        if _approval_pending and assistant_persisted:
            # Issue #694 — the run ended its turn waiting for a command
            # approval.  The run row is terminal (`paused`) so a decision can
            # start a fresh resume run; the pending request lives in
            # chat_run_approvals and survives a reload.
            terminal_outcome = "paused"
        elif cancelled_by_flag:
            terminal_outcome = "cancelled"
        elif assistant_persisted and accumulated_text.strip():
            terminal_outcome = "completed"
        elif assistant_persisted:
            # Issue #642 — a row exists, but it carries no answer text (only
            # reasoning or tool segments were persisted).  Reporting this as
            # ``completed`` left the user with an empty bubble and no retry.
            terminal_outcome = "failed"
            terminal_error_code = "empty_output"
            terminal_error_message = (
                "The run ended without producing an answer. Please try again."
            )
            logger.error(
                "Run for session %s message_id=%s persisted a message with no "
                "answer text (%d reasoning/segment chars, stop_reason=%s, "
                "stream_end=%s)",
                session_id, message_id, len(accumulated_reasoning or ""),
                (_stream_token_info.get("metrics") or {}).get("stop_reason"),
                (_stream_token_info.get("metrics") or {}).get("stream_end"),
            )
        elif accumulated_text or segments_to_persist:
            # Issue #634 — the answer was produced and streamed to the user,
            # but the row could not be written.  That is a different failure
            # from "the model said nothing": the client keeps the produced
            # text visible and offers a retry.
            terminal_outcome = "failed"
            terminal_error_code = "persist_failed"
            terminal_error_message = (
                "The answer was produced but could not be saved. "
                "Copy it before leaving; retry the turn to regenerate it."
            )
            logger.error(
                "Run for session %s message_id=%s produced %d chars but could "
                "not persist them (last error: %s)",
                session_id, message_id, len(accumulated_text), persistence_error,
            )
        else:
            terminal_outcome = "failed"
            terminal_error_code = "empty_output"
            terminal_error_message = (
                "The run ended without producing or persisting an answer."
            )

    # ---- Only reached on normal completion (no GeneratorExit) ----------
    if terminal_outcome != "failed" and (
        accumulated_text or segments_to_persist
    ):
        tokens_in = _stream_token_info.get("in", 0) or 0
        tokens_out = _stream_token_info.get("out", 0) or 0
        logger.info(
            "Stream complete for session %s: tokens_in=%s, tokens_out=%s, _stream_token_info=%s",
            session_id, tokens_in, tokens_out, _stream_token_info,
        )
        yield {
            "event": "message_complete",
            "data": json.dumps(_build_message_complete_payload(
                session_id=session_id,
                message_id=message_id,
                token_info=_stream_token_info,
                cfg=cfg,
                model_info=model_info,
            )),
        }

    # The terminal frame is always last and carries everything the durable
    # run record and the client state machine need.
    yield {
        "event": "run_terminal",
        "data": json.dumps({
            "session_id": session_id,
            "outcome": terminal_outcome,
            "error_code": terminal_error_code,
            "message": terminal_error_message,
            "message_id": persisted_message_id if assistant_persisted else None,
            "persisted": assistant_persisted,
            "tokens_in": _stream_token_info.get("in", 0) or 0,
            "tokens_out": _stream_token_info.get("out", 0) or 0,
            "cache_hit_tokens": _stream_token_info.get("cache_hit", 0) or 0,
        }),
    }

    if cfg is not None and terminal_outcome not in ("failed", "paused"):
        # Issue #634 — reuse the pre-run snapshot: the ORM Model instance may
        # be expired (or detached) by the time the background task runs, so
        # it must never be read here.  Issue #694 — a paused turn has no
        # answer to generate follow-ups/tags from.
        _schedule_post_response_tasks(
            model_snapshot=model_info,
            system_prompt=cfg.system_prompt,
            user_message=user_message,
            assistant_response=accumulated_text,
            session_id=session_id,
            tenant_id=tenant_id,
            is_temporary=is_temporary,
            temperature=cfg.temperature,
        )


# ---------------------------------------------------------------------------
# Post-response background tasks (Issue #126)
# ---------------------------------------------------------------------------


def _schedule_post_response_tasks(
    model_snapshot: dict,
    system_prompt: str,
    user_message: str,
    assistant_response: str,
    session_id: str,
    tenant_id: str,
    is_temporary: bool,
    temperature: float = 0.7,
) -> None:
    """Launch follow-up generation and auto-tagging as background tasks.

    These used to block the SSE stream; now they run independently so the
    stream can close immediately after ``message_complete``, freeing the
    user to send their next message right away.
    """

    async def _run() -> None:
        # Build a lightweight model surrogate so downstream helpers
        # (``_generate_follow_up_questions``, ``_auto_tag_session``) can
        # access ``.name``, ``.id`` etc. without hitting the detached-ORM
        # issue in a background task.
        from types import SimpleNamespace

        _m = SimpleNamespace(**model_snapshot)

        # -- Follow-up questions -------------------------------------------
        if _m.follow_up_questions_enabled:
            logger.info(
                "Scheduling follow-up question generation for session %s (model=%s)",
                session_id,
                _m.name,
            )
            try:
                questions = await _generate_follow_up_questions(
                    model=_m,
                    system_prompt=system_prompt,
                    user_message=user_message,
                    assistant_response=assistant_response,
                    temperature=temperature,
                )
                if questions:
                    await store_follow_up_questions(tenant_id, session_id, questions)
            except Exception:
                logger.exception(
                    "Failed to generate follow-up questions for session %s",
                    session_id,
                )
        else:
            logger.info(
                "Skipping follow-up questions for session %s — "
                "model '%s' has follow_up_questions_enabled=False",
                session_id,
                _m.name,
            )

        # -- Auto-tagging --------------------------------------------------
        if not is_temporary and assistant_response:
            try:
                from ..db.base import AsyncSessionLocal

                async with AsyncSessionLocal() as tag_db:
                    tag_count_result = await tag_db.execute(
                        select(Message).where(
                            Message.session_id == session_id,
                            Message.sender == "assistant",
                        )
                    )
                    assistant_count = len(
                        list(tag_count_result.scalars().all())
                    )

                    if assistant_count == 1:
                        tag_names = await _auto_tag_session(
                            model=_m,
                            system_prompt=system_prompt,
                            user_message=user_message,
                            assistant_response=assistant_response,
                            session_id=session_id,
                            tenant_id=tenant_id,
                            temperature=temperature,
                        )
                        if tag_names:
                            from ..services import session_service as _tag_svc

                            for tag_name in tag_names:
                                try:
                                    tag = await _tag_svc.get_or_create_tag(
                                        tag_db, tenant_id, tag_name
                                    )
                                    await _tag_svc.add_tag_to_session(
                                        tag_db, session_id, tag.id
                                    )
                                except Exception:
                                    logger.warning(
                                        "Failed to persist tag '%s' for session %s",
                                        tag_name,
                                        session_id,
                                        exc_info=True,
                                    )
            except Exception:
                logger.exception(
                    "Failed to auto-tag session %s", session_id
                )

    asyncio.create_task(_run())


# ---------------------------------------------------------------------------
# Streaming agent / workflow execution helpers
# ---------------------------------------------------------------------------


async def _run_agent_stream(
    model: Model,
    model_client: Any,
    system_prompt: str,
    tools: list,
    user_message: str,
    agent_name: str,
    session_id: str,
    message_id: str,
    token_counts: dict | None = None,
    temperature: float = 0.7,
    reasoning_effort: str | None = None,
    function_invocation_kwargs: dict | None = None,
    budget: RunBudget | None = None,
    history_messages: int = 0,
    contextualized: bool = False,
    original_user_message: str | None = None,
    input_messages: Any | None = None,
    turn_images: "_vision.TurnImages | None" = None,
) -> AsyncIterator[dict]:
    """Run a MAF Agent in streaming mode, yielding SSE event dicts.

    .. note::

        MAF streams tool-call arguments incrementally (character by
        character).  We aggregate partial *function_call* updates by
        ``call_id`` and only emit a single ``tool_start`` SSE event
        once the call is complete (when *function_result* arrives).

    Issue #595 — *budget* is the effective per-run step/input-token budget
    (resolved by ``_resolve_session_config``).  When omitted (direct calls and
    legacy tests) it is derived from the global settings.  Provider-reported
    usage is accumulated from the streamed ``usage`` contents, so the token
    budget is enforced during the run and the per-turn totals are available
    even when ``get_final_response()`` is unavailable.

    Issue #682 — the streamed samples are either per-request increments (MAF
    core ≤1.21, Anthropic ``append`` mode) or run-cumulative snapshots that
    MAF's function-invocation layer tags ``merge_mode="replace"`` from the
    second model round onward.  Both are normalized to one increment per model
    request before they reach ``usage_logs.tokens_in`` and
    ``metrics.cumulative_input_tokens``; see ``_merge_usage_buckets``.

    Issue #661 — *user_message* is the exact string handed to ``agent.run``
    and is what the metrics digest describes.  *history_messages* and
    *contextualized* say how it was assembled.  *original_user_message* is the
    user's own message (before history was prepended); the early-stop wrap-up
    call uses it so that conclusion is about the real request.
    """
    from agent_framework import Agent

    budget = budget or budget_from_settings(settings)
    logger.info(
        "Agent stream start: session=%s max_steps=%d (source=%s) "
        "max_input_tokens=%d (source=%s) warn_ratio=%s",
        session_id, budget.max_steps, budget.max_steps_source,
        budget.max_input_tokens, budget.max_input_tokens_source,
        budget.warn_ratio,
    )

    default_options: dict = {"temperature": temperature}
    if reasoning_effort:
        default_options["reasoning_effort"] = reasoning_effort
    if getattr(model, "max_tokens", 0) and model.max_tokens > 0:
        default_options["max_tokens"] = model.max_tokens
    # Issue #447 — allow the LLM provider to return multiple tool_calls
    # in a single response so MAF can execute them concurrently.
    if settings.AGENT_PARALLEL_TOOLS_ENABLED and tools:
        default_options["allow_multiple_tool_calls"] = True

    compaction_strategy, tokenizer = _build_compaction_strategy(
        model, model_client, tools,
    )

    agent = Agent(
        client=model_client,
        name=agent_name,
        instructions=system_prompt,
        tools=tools,
        default_options=default_options,
        compaction_strategy=compaction_strategy,
        tokenizer=tokenizer,
    )

    step_index = 0
    # Timing: measure per-turn wall-clock and tool durations.
    turn_start_s = time.monotonic()
    # Issue #645 — phase-specific stream budgets plus an absolute turn cap.
    # A silent model is a dead stream; a silent tool is usually a slow tool.
    model_idle_timeout = _model_phase_idle_timeout()
    tool_phase_timeout = _tool_phase_idle_timeout()
    max_turn_seconds = int(getattr(settings, "AGENT_MAX_TURN_SECONDS", 0) or 0)
    turn_deadline_s = (
        turn_start_s + float(max_turn_seconds) if max_turn_seconds > 0 else None
    )
    first_token_at_s: float | None = None
    tool_started_at_s: dict[str, float] = {}
    tool_durations_s: list[float] = []
    # Aggregate streaming tool calls: call_id -> {name, args_str}
    pending_calls: dict[str, dict] = {}
    # Issue #645 — True between a round's tool calls and their results.
    awaiting_tool_results = False
    # Issue #579 — keys of recent tool calls, for runaway-loop detection.
    recent_call_keys: list[str] = []
    # Issue #579 — human-readable notes of the tool calls taken this turn,
    # used to build a model-authored wrap-up when the loop stops early.
    turn_notes: list[str] = []
    # Set when the stream is terminated early (step cap / detected loop).
    stop_reason: str | None = None
    # Issue #694 — set when a workspace tool paused for a command approval.
    approval_requested: dict | None = None
    # Issue #595 — run-budget accounting.  ``tool_calls`` counts individual
    # executions (a parallel batch is N calls but one step); ``stream_usage_*``
    # accumulate the provider-reported usage of every model round-trip.
    tool_calls = 0
    stream_usage_in = 0
    stream_last_in = 0
    stream_usage_out = 0
    stream_cache_hit = 0
    stream_cache_write = 0
    # Session-statistics v2 — provider-normalized usage is accumulated per
    # round with latest-sample replacement, then committed at round close.
    # Keeping the committed/current split lets budget checks see the in-flight
    # round without counting a repeated sample twice.
    #
    # Issue #682 — the samples are not uniform across MAF versions.  From core
    # 1.22 the function-invocation layer projects every sample after the first
    # model round as a *run-cumulative* snapshot (``merge_mode="replace"``), so
    # the current round's contribution is its difference from what the attempt
    # already reported.  ``attempt_base_*`` is the turn total when the current
    # ``agent.run`` attempt started: a reasoning-only retry begins a fresh
    # cumulative series, so the baseline must be per attempt.
    committed_in = 0
    committed_out = 0
    committed_cache_read = 0
    committed_cache_write = 0
    round_in = 0
    round_out = 0
    round_cache_read = 0
    round_cache_write = 0
    round_is_absolute = False
    attempt_base_in = 0
    attempt_base_out = 0
    attempt_base_cache_read = 0
    attempt_base_cache_write = 0
    absolute_sample_clamped = False
    # Per-round wall time, first-token latency, and decode time.  A round that
    # never assembles a message (aborted/idle) counts as a step (``rounds``)
    # but contributes no timing, matching DSH's cancelled-step behaviour.
    round_start_s = turn_start_s
    round_first_token_s: float | None = None
    round_first_text_s: float | None = None
    round_out_tokens = 0
    round_llm_ms = 0
    round_ttft_ms = 0
    round_ttft_steps = 0
    round_decode_ms = 0
    round_decode_tokens = 0
    usage_seen = False
    warned_steps = False
    warned_tokens = False
    budget_exceeded = False
    budget_kind: str | None = None
    step_warn_at = _budget_warn_threshold(budget.max_steps, budget.warn_ratio)
    token_warn_at = _budget_warn_threshold(
        budget.max_input_tokens, budget.warn_ratio,
    )
    usage_missing_logged = False
    # Issue #653 — the first and last prompt sizes of the turn show how much
    # the context grew; without them the final metrics only know the total.
    stream_first_in = 0
    context_window = getattr(model, "context_length", None)
    if isinstance(context_window, bool) or not isinstance(context_window, (int, float)):
        context_window = None
    else:
        context_window = int(context_window) or None
    context_pressure_multiplier = float(
        getattr(settings, "AGENT_CONTEXT_PRESSURE_MULTIPLIER", 0) or 0
    )
    context_pressure_threshold = (
        int(context_window * context_pressure_multiplier)
        if context_window and context_pressure_multiplier > 0
        else 0
    )
    context_pressure_reported = False
    # Issue #672 — the cumulative input that tripped the pressure threshold.
    # Persisted with the turn so an export can prove the event instead of
    # inferring it from ``tokens_in``, which #595 may overwrite with the final
    # round's usage.
    context_pressure_at_input_tokens: int | None = None

    # ---- Issue #681 — per-request context guard --------------------------
    # ``prompt_budget`` bounds a *single* request (window minus the response
    # reserve).  ``preflight_estimate`` is the size of the request this turn is
    # about to send; after each tool batch the guard projects the next round's
    # prompt and stops the turn before it can cross the window.  A provider
    # rejection is recorded so the next turn compacts instead of retrying.
    prompt_budget = prompt_budget_for(
        model,
        summary_input_ratio=float(
            getattr(settings, "CONTEXT_SUMMARY_INPUT_RATIO", 0.40) or 0.40
        ),
        compaction_ceiling=COMPACTION_TOKEN_CEILING,
    )
    context_plan: dict = dict((token_counts or {}).get("context_plan") or {})
    preflight_estimate = int(
        context_plan.get("prompt_estimated_tokens") or 0
    ) or (
        estimate_tokens_conservative(system_prompt or "")
        + estimate_tokens_conservative(user_message)
        + 256
    )
    context_length_hit = False
    context_limit_reached = False

    # ---- Issue #639 — one retry for a reasoning-only round ---------------
    # A round that produced tokens but no text and no tool call cannot
    # continue the turn: there is nothing to render and nothing to follow.    # It used to be accepted as the natural end, which surfaced as
    # ``empty_output`` with no retry and no ``finish_reason`` recorded.
    # Such a round is now retried once with a directive nudge, and a second
    # degenerate round falls back to the #579 wrap-up instead of an empty
    # answer.
    attempt = 0
    if input_messages is not None:
        run_inputs: Any = input_messages
    elif turn_images is not None and turn_images.has_images:
        # Issue #791 — a content list (text + images) instead of a string.
        run_inputs = _vision.build_user_input(user_message, turn_images)
    else:
        run_inputs = user_message
    # Provider-reported reason the last model round ended (Issue #639).
    # Issue #642 — reset per round (in ``_close_round``) so a value from an
    # earlier round can never be attributed to the round that ended the turn.
    finish_reason: str | None = None
    reasoning_only_retried = False
    stream_exhausted_cleanly = False
    # Issue #642 — answer text produced anywhere in the turn, across rounds and
    # retry attempts.  A turn that ends with none of it must never be reported
    # as a completed answer.
    turn_text_chars = 0
    # Follow-up to #579 — the same count restricted to non-whitespace text.
    # A leaked DSML delta can leave only newlines behind; those are not an
    # answer even though they contributed characters.
    turn_visible_text_chars = 0
    # Issue #642 — how the model stream ended: ``clean``, ``abort``,
    # ``idle_timeout``, ``loop``, ``budget`` or ``turn_deadline`` (Issue #645).
    stream_end = "clean"
    # Issue #661 follow-up — the exception behind an ``abort`` (type, message,
    # SSE code), persisted in the turn's metrics.  The turn is concluded with
    # the wrap-up, so without this the cause existed only in the server log.
    stream_error: dict | None = None
    # Issue #642 — model rounds seen in this turn (one per finish_reason
    # chunk, plus the trailing partial round).
    rounds = 0
    # Per-round accounting: counters for the round currently streaming.
    # A round ends on the chunk carrying the provider's finish_reason; the
    # counters are then snapshotted into ``last_round`` and reset.
    round_text_chars = 0
    # Follow-up to #579 — see ``_round_produced_answer``.  Whitespace-only
    # deltas (the tail of a stripped DSML block) must not look like an answer.
    round_visible_text_chars = 0
    round_reasoning_chars = 0
    round_tool_activity = 0
    round_tool_results = 0
    last_round: dict | None = None

    def _close_round(round_finish_reason: str | None) -> None:
        """Snapshot the round that just ended and start a fresh one."""
        nonlocal last_round, round_text_chars, round_visible_text_chars
        nonlocal round_reasoning_chars, round_tool_activity
        nonlocal round_tool_results, rounds, finish_reason
        nonlocal round_start_s, round_first_token_s, round_first_text_s
        nonlocal round_llm_ms, round_ttft_ms
        nonlocal round_ttft_steps, round_decode_ms, round_decode_tokens

        round_end_s = time.monotonic()
        # A cancelled/aborted trailing round is a closed step (DSH counts it)
        # but contributes no partial wall, first-token, or decode time.
        count_time = round_finish_reason is not None or stream_end == "clean"
        if count_time and round_start_s is not None:
            round_llm_ms += max(
                0, int(round((round_end_s - round_start_s) * 1000))
            )
            if round_first_token_s is not None:
                round_ttft_ms += max(
                    0, int(round((round_first_token_s - round_start_s) * 1000))
                )
                round_ttft_steps += 1
                if round_out_tokens > 0:
                    round_decode_ms += max(
                        0,
                        int(round((round_end_s - round_first_token_s) * 1000)),
                    )
                    round_decode_tokens += round_out_tokens

        last_round = {
            "text_chars": round_text_chars,
            "visible_text_chars": round_visible_text_chars,
            "reasoning_chars": round_reasoning_chars,
            "tool_activity": round_tool_activity,
            "tool_results": round_tool_results,
            "finish_reason": round_finish_reason,
            "llm_ms": int(round((round_end_s - round_start_s) * 1000))
            if count_time and round_start_s is not None
            else 0,
            "first_token_ms": int(
                round((round_first_token_s - round_start_s) * 1000)
            )
            if count_time
            and round_start_s is not None
            and round_first_token_s is not None
            else None,
        }
        rounds += 1
        # Issue #642 — the finish reason belongs to the round that just
        # closed, not to the attempt.
        finish_reason = round_finish_reason

        # Commit this round's normalized usage; the next round starts at zero.
        _commit_round_usage()
        round_text_chars = 0
        round_visible_text_chars = 0
        round_reasoning_chars = 0
        round_tool_activity = 0
        round_tool_results = 0
        round_start_s = round_end_s
        round_first_token_s = None
        round_first_text_s = None

    def _merge_usage_buckets(buckets: dict, *, absolute: bool = False) -> None:
        """Merge one normalized provider usage sample into the round totals.

        Two shapes reach this method (Issue #682):

        * **Increment samples** (MAF core ≤1.21 without ``merge_mode``, and
          Anthropic's ``append``-mode increments): the sample is this
          request's usage.  Providers repeat their per-request snapshot and
          Anthropic splits input (``message_start``) from output
          (``message_delta``), so the newest non-zero bucket replaces the
          round's value.
        * **Absolute samples** (``merge_mode="replace"``): MAF's
          function-invocation layer projects the run-cumulative usage from the
          second model round onward, so the sample already contains the earlier
          rounds of this ``agent.run`` attempt.  The round's contribution is
          therefore ``sample - (committed - attempt_base)``; committing it
          later with ``committed += round`` reproduces the snapshot exactly.

        ``stream_usage_*`` stays ``committed_* + round_*`` for both shapes, and
        ``stream_last_in``/``stream_first_in``/``round_out_tokens`` use the
        per-request increment, so a cumulative sample cannot inflate the
        final-prompt or decode-token telemetry.
        """
        nonlocal round_in, round_out, round_cache_read, round_cache_write
        nonlocal round_out_tokens, stream_usage_in, stream_usage_out
        nonlocal stream_cache_hit, stream_cache_write
        nonlocal stream_last_in, stream_first_in, round_is_absolute
        nonlocal absolute_sample_clamped

        if absolute:
            base_in = committed_in - attempt_base_in
            base_out = committed_out - attempt_base_out
            base_read = committed_cache_read - attempt_base_cache_read
            base_write = committed_cache_write - attempt_base_cache_write
            round_in = max(0, buckets["total_input"] - base_in)
            round_out = max(0, buckets["output"] - base_out)
            round_cache_read = max(0, buckets["cache_read"] - base_read)
            round_cache_write = max(0, buckets["cache_write"] - base_write)
            if (
                buckets["total_input"] < base_in
                or buckets["output"] < base_out
            ) and not absolute_sample_clamped:
                absolute_sample_clamped = True
                logger.warning(
                    "Absolute usage sample for session %s is behind the "
                    "accounted total (input %d < %d, output %d < %d); "
                    "clamping. Did the provider restart its cumulative series?",
                    session_id,
                    buckets["total_input"], base_in,
                    buckets["output"], base_out,
                )
            round_is_absolute = True
        elif round_is_absolute:
            # A partial increment after an absolute snapshot is already
            # covered by that snapshot; adding it would double count.
            return
        else:
            if buckets["total_input"] > 0:
                round_in = buckets["total_input"]
            if buckets["output"] > 0:
                round_out = buckets["output"]
            if buckets["cache_read"] > 0:
                round_cache_read = buckets["cache_read"]
            if buckets["cache_write"] > 0:
                round_cache_write = buckets["cache_write"]

        if buckets["total_input"] > 0:
            stream_last_in = round_in
            if not stream_first_in:
                stream_first_in = round_in
        round_out_tokens = round_out
        stream_usage_in = committed_in + round_in
        stream_usage_out = committed_out + round_out
        stream_cache_hit = committed_cache_read + round_cache_read
        stream_cache_write = committed_cache_write + round_cache_write

    def _commit_round_usage() -> None:
        """Move the current round's latest usage sample into the totals.

        Also called when a tool-result batch starts the next round: some
        providers close a round without a finish_reason chunk, and the budget
        and context-pressure counters must still see each round's prompt.
        An absolute sample becomes exactly the provider's snapshot here because
        ``round_*`` holds its difference from the attempt's accounted total.
        """
        nonlocal committed_in, committed_out
        nonlocal committed_cache_read, committed_cache_write
        nonlocal round_in, round_out, round_cache_read, round_cache_write
        nonlocal round_out_tokens, round_is_absolute
        nonlocal stream_usage_in, stream_usage_out
        nonlocal stream_cache_hit, stream_cache_write

        committed_in += round_in
        committed_out += round_out
        committed_cache_read += round_cache_read
        committed_cache_write += round_cache_write
        stream_usage_in = committed_in
        stream_usage_out = committed_out
        stream_cache_hit = committed_cache_read
        stream_cache_write = committed_cache_write
        round_in = 0
        round_out = 0
        round_cache_read = 0
        round_cache_write = 0
        round_out_tokens = 0
        round_is_absolute = False

    async def _publish_live_usage() -> None:
        """Refresh the in-flight usage overlay; never fail the turn on Redis."""
        if getattr(settings, "TESTING", False):
            return
        payload = {
            "message_id": message_id,
            "updated_at": time.time(),
            "turns": 1,
            "steps": rounds,
            "tool_steps": step_index,
            "tool_calls": tool_calls,
            "tokens_in": committed_in + round_in,
            "tokens_out": committed_out + round_out,
            "cached_input_tokens": committed_cache_read + round_cache_read,
            "cache_write_tokens": committed_cache_write + round_cache_write,
            "llm_ms": round_llm_ms,
            "tool_ms": int(round(sum(tool_durations_s) * 1000)),
            "ttft_ms": round_ttft_ms,
            "ttft_steps": round_ttft_steps,
            "decode_ms": round_decode_ms,
            "decode_tokens": round_decode_tokens,
            "timing_model": "round",
        }
        try:
            await asyncio.wait_for(
                set_live_usage(session_id, payload),
                timeout=1.0,
            )
        except Exception:
            logger.debug(
                "Live usage publish failed for session %s",
                session_id,
                exc_info=True,
            )

    await _publish_live_usage()

    while True:
        attempt += 1
        # Issue #682 — every attempt is a fresh ``agent.run``, so MAF restarts
        # its run-cumulative usage series.  Flush anything still pending from
        # the previous attempt and measure absolute samples against this
        # attempt's starting total.
        _commit_round_usage()
        attempt_base_in = committed_in
        attempt_base_out = committed_out
        attempt_base_cache_read = committed_cache_read
        attempt_base_cache_write = committed_cache_write
        stream_exhausted_cleanly = False
        finish_reason = None
        if function_invocation_kwargs is not None:
            response_stream = agent.run(
                run_inputs, stream=True,
                function_invocation_kwargs=function_invocation_kwargs,
            )
        else:
            response_stream = agent.run(run_inputs, stream=True)
        logger.info(
            "Agent.run returned (attempt %d): type=%s",
            attempt,
            type(response_stream).__module__ + "." + type(response_stream).__qualname__,
        )

        inner_event_count = 0
        last_update = None
        response_iter = response_stream.__aiter__()
        while True:
            # Issue #645 — the idle budget depends on the phase: tool execution
            # is expected to be silent for much longer than a model round, and
            # the absolute turn deadline bounds both.
            phase_timeout = (
                tool_phase_timeout if awaiting_tool_results else model_idle_timeout
            )
            remaining_s: float | None = None
            timeout_s = phase_timeout
            if turn_deadline_s is not None:
                remaining_s = turn_deadline_s - time.monotonic()
                if remaining_s <= 0:
                    stream_end = "turn_deadline"
                    stop_reason = "turn_deadline"
                    logger.warning(
                        "Turn for session %s reached its %ss deadline after "
                        "%d step(s) — concluding",
                        session_id, max_turn_seconds, step_index,
                    )
                    break
                timeout_s = min(phase_timeout, remaining_s)
            try:
                # Regression from #645 — do NOT wrap ``__anext__`` in
                # ``asyncio.wait_for`` on Python 3.11: it runs the awaitable
                # in a new Task with a *copy* of the current context, while
                # MAF's observability finalizer stores a ContextVar token
                # across ``__anext__`` calls and resets it in the next call's
                # context.  The reset then raises ``ValueError: ... was
                # created in a different Context``, masking a clean
                # ``StopAsyncIteration`` as an aborted stream (the run ended
                # with a bogus "interrupted" wrap-up).  ``asyncio.timeout``
                # (3.11+) enforces the same deadline without leaving the
                # current context.
                async with asyncio.timeout(timeout_s):
                    update = await response_iter.__anext__()
            except StopAsyncIteration:
                stream_exhausted_cleanly = True
                stream_end = "clean"
                break
            except asyncio.TimeoutError:
                if remaining_s is not None and remaining_s <= phase_timeout:
                    # The wait was capped by the turn deadline, not by the
                    # phase watchdog.
                    stream_end = "turn_deadline"
                    stop_reason = "turn_deadline"
                    logger.warning(
                        "Turn for session %s reached its %ss deadline after "
                        "%d step(s) — concluding",
                        session_id, max_turn_seconds, step_index,
                    )
                else:
                    stream_end = "idle_timeout"
                    logger.warning(
                        "Agent stream idle timeout (%ss, %s phase) for session "
                        "%s after %d events",
                        round(timeout_s, 1),
                        "tool" if awaiting_tool_results else "model",
                        session_id,
                        inner_event_count,
                    )
                break
            except Exception as exc:
                # Stream exhausted or error — log it (Issue #579: this used to be
                # swallowed silently) then break so post-loop code can run.
                # Issue #642 — record the unclean end so the turn cannot be
                # reported as a completed answer.  Issue #661 follow-up — keep
                # the cause, which otherwise only reached the server log.
                # Issue #681 — a context-length rejection is not a generic
                # abort: record it so the next turn compacts instead of
                # retrying the identical oversized request.
                context_hit = is_context_length_error(exc)
                if context_hit:
                    context_length_hit = True
                    stream_end = "context_limit"
                    stop_reason = "context_limit"
                else:
                    stream_end = "abort"
                stream_error = {
                    "type": type(exc).__name__,
                    "message": str(exc)[:500],
                    "code": (
                        "context_length_exceeded"
                        if context_hit
                        else _exc_to_error_code(exc)
                    ),
                }
                logger.exception(
                    "Agent stream raised for session %s after %d events "
                    "(context_length_hit=%s)",
                    session_id, inner_event_count, context_hit,
                )
                break
            last_update = update
            inner_event_count += 1
            if inner_event_count <= 5 or inner_event_count % 20 == 0:
                content_types = [getattr(c, "type", "?") for c in (update.contents if hasattr(update, 'contents') else [])]

            # Issue #639 — the provider reports why a model round ended on the
            # chunk that closes it (which may also carry text).  ``isinstance``
            # keeps lightweight test doubles, whose auto-created attributes are
            # not strings, from looking like a real finish reason.
            update_finish_reason = getattr(update, "finish_reason", None)
            if isinstance(update_finish_reason, str) and update_finish_reason:
                finish_reason = update_finish_reason

            # Issue #595 — accumulate provider-reported usage for every model
            # round-trip so the input-token budget can bind during the run.  The
            # OpenAI-compatible clients receive ``stream_options={"include_usage":
            # True}``, so each round's final chunk carries a ``usage`` content.
            # Issue #682 — how a sample is accumulated depends on its shape: MAF
            # 1.22+ tags run-cumulative snapshots with merge_mode="replace".
            update_usage_seen = False
            for content in update.contents:
                if getattr(content, "type", None) != "usage":
                    continue
                buckets = usage_buckets(
                    getattr(content, "usage_details", None),
                    provider=getattr(model, "provider", None),
                )
                if buckets is None:
                    continue
                _merge_usage_buckets(
                    buckets,
                    absolute=_usage_sample_is_absolute(content),
                )
                update_usage_seen = True
            if not update_usage_seen:
                # Some clients attach usage directly to the update instead of
                # emitting a usage content.  Never count both shapes.  That
                # shape carries no merge-mode contract, so it is an increment.
                buckets = usage_buckets(
                    getattr(update, "usage_details", None),
                    provider=getattr(model, "provider", None),
                )
                if buckets is not None and (
                    buckets["total_input"]
                    or buckets["output"]
                    or buckets["cache_read"]
                    or buckets["cache_write"]
                ):
                    _merge_usage_buckets(buckets)
                    update_usage_seen = True
            if update_usage_seen:
                usage_seen = True

            # Issue #653 — cumulative context pressure is independent of the
            # ``max_input_tokens`` budget dimension: with the default ``0``
            # (unlimited) a turn could re-send a ~300k-token context for 40
            # rounds (9.66M input tokens) and end completely silently.  Fires
            # once per turn, not once per round, and only when the model
            # declares a window.
            if (
                update_usage_seen
                and not context_pressure_reported
                and context_pressure_threshold > 0
                and stream_usage_in >= context_pressure_threshold
            ):
                context_pressure_reported = True
                context_pressure_at_input_tokens = stream_usage_in
                logger.warning(
                    "Agent context pressure for session %s: cumulative input "
                    "%d tokens is %dx the %d-token model window "
                    "(threshold %d) after %d steps / %d tool calls",
                    session_id, stream_usage_in,
                    context_pressure_multiplier, context_window,
                    context_pressure_threshold, step_index, tool_calls,
                )
                yield _sse_event("context_pressure", {
                    "kind": "context_pressure",
                    "context_length": context_window,
                    "multiplier": context_pressure_multiplier,
                    "threshold": context_pressure_threshold,
                    **_budget_usage_counters(
                        step_index=step_index,
                        tool_calls=tool_calls,
                        input_tokens=stream_usage_in,
                        output_tokens=stream_usage_out,
                        cache_hits=stream_cache_hit,
                    ),
                }, session_id=session_id, message_id=message_id)

            # Issue #447 — detect parallel tool batches.
            # MAF yields all function_results from an asyncio.gather batch in
            # a single ChatResponseUpdate.  Group them so the frontend can
            # display parallel execution and we count the batch as ONE step.
            func_results_in_update: list[Any] = []
            for content in update.contents:
                if getattr(content, "type", None) in ("function_result", "tool_result"):
                    func_results_in_update.append(content)

            is_parallel_batch = len(func_results_in_update) > 1
            batch_id = str(uuid.uuid4()) if is_parallel_batch else None

            # Check each content item in the update
            for content in update.contents:
                content_type = getattr(content, "type", None)

                if content_type == "text":
                    delta = getattr(content, "text", "")
                    if delta:
                        # Issue #579 — strip leaked DeepSeek DSML special-token
                        # markup so it never reaches the UI or the database.
                        if contains_dsml(delta):
                            logger.warning(
                                "Stripped leaked tool-call markup from agent text "
                                "(session %s)", session_id,
                            )
                            delta = strip_dsml_markers(delta)
                    if delta:
                        # Follow-up to #579 — whitespace left behind by a
                        # stripped marker is not answer text.
                        visible_chars = len(delta.strip())
                        round_text_chars += len(delta)
                        turn_text_chars += len(delta)
                        round_visible_text_chars += visible_chars
                        turn_visible_text_chars += visible_chars
                        # Issue #645 — text means the model is generating again,
                        # not waiting on tool results.
                        awaiting_tool_results = False
                        _now = time.monotonic()
                        if round_first_token_s is None:
                            round_first_token_s = _now
                        if round_first_text_s is None:
                            round_first_text_s = _now
                        if first_token_at_s is None:
                            first_token_at_s = _now
                        yield _sse_event("token", {
                            "delta": delta,
                        }, session_id=session_id, message_id=message_id)
                elif content_type == "text_reasoning":
                    delta = getattr(content, "text", "")
                    if delta:
                        # Issue #579 — same sanitising for the reasoning stream.
                        # Issue #640 — only when markup is actually present: a
                        # per-delta sanitise pass used to strip the leading/
                        # trailing whitespace of every streamed reasoning token,
                        # fusing the persisted reasoning into one run-on string.
                        if contains_dsml(delta):
                            logger.warning(
                                "Stripped leaked tool-call markup from agent "
                                "reasoning (session %s)", session_id,
                            )
                            delta = strip_dsml_markers(delta)
                    if delta:
                        round_reasoning_chars += len(delta)
                        if round_first_token_s is None:
                            round_first_token_s = time.monotonic()
                        yield _sse_event("reasoning_token", {
                            "delta": delta,
                        }, session_id=session_id, message_id=message_id)
                elif content_type in ("function_call", "tool_call"):
                    round_tool_activity += 1
                    if round_first_token_s is None:
                        round_first_token_s = time.monotonic()
                    # Issue #645 — from here until the results arrive the
                    # stream is expected to be silent while MAF executes the
                    # batch, so the longer tool-phase budget applies.
                    awaiting_tool_results = True
                    call_id = getattr(content, "call_id", None)
                    if call_id:
                        tool_started_at_s[call_id] = time.monotonic()
                    _handle_streaming_function_call(content, pending_calls)
                elif content_type == "function_approval_request":
                    # Issue #694 — MAF surfaced the approval request created
                    # by the workspace gate.  Emit the governed event and end
                    # the turn in the paused state.
                    pending = workspace_gate.pop_pending()
                    if pending is None:
                        logger.warning(
                            "function_approval_request for session %s has no "
                            "pending workspace approval row; ignoring",
                            session_id,
                        )
                    else:
                        for _approval_event in _workspace_approval_events(
                            pending, session_id=session_id, message_id=message_id
                        ):
                            yield _approval_event
                        approval_requested = pending
                        stop_reason = "approval_pending"
                        stream_end = "approval"
                        pending_calls.clear()
                elif content_type in ("function_result", "tool_result"):
                    round_tool_activity += 1
                    round_tool_results += 1
                    # Issue #645 — results are in; the next round is the model
                    # generating again.
                    awaiting_tool_results = False
                    tool_calls += 1
                    tool_call_id = getattr(content, "call_id", None) or ""
                    started = tool_started_at_s.pop(tool_call_id, None)
                    if started is not None:
                        tool_durations_s.append(time.monotonic() - started)
                    tool_name = getattr(content, "name", "unknown")
                    output = getattr(content, "output", None) or getattr(content, "result", None)
                    success = not _is_tool_error(output)
                    result_summary = _summarise_tool_result(output)

                    # Resolve the final tool name and arguments from pending calls
                    resolved_args = None
                    if tool_call_id and tool_call_id in pending_calls:
                        pending = pending_calls.pop(tool_call_id)
                        if pending.get("name"):
                            tool_name = pending["name"]
                        resolved_args = _resolve_tool_arguments(
                            pending.get("args_str", ""), output
                        )
                    # Issue #694 — never persist/SSE workspace env VALUES.
                    resolved_args = workspace_gate.redact_tool_arguments(
                        tool_name, resolved_args
                    )

                    # Issue #579 — record the call for runaway-loop detection and
                    # for the early-stop wrap-up prompt.
                    recent_call_keys.append(_tool_call_key(tool_name, resolved_args))
                    try:
                        _args_preview = (
                            json.dumps(resolved_args, ensure_ascii=False, default=str)[:200]
                            if resolved_args is not None
                            else ""
                        )
                    except (TypeError, ValueError):
                        _args_preview = ""
                    turn_notes.append(f"{tool_name}({_args_preview})")

                    # Build the tool event payloads with batch_id for Issue #447
                    tool_start_payload: dict = {
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "arguments": resolved_args,
                    }
                    tool_result_payload: dict = {
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "success": success,
                        "result_summary": result_summary,
                        "output": output,
                    }
                    if batch_id:
                        tool_start_payload["batch_id"] = batch_id
                        tool_result_payload["batch_id"] = batch_id

                    # Yield a single consolidated tool_start event
                    yield _sse_event("tool_start", tool_start_payload,
                                     session_id=session_id, message_id=message_id)

                    # Yield the tool_result event
                    yield _sse_event("tool_result", tool_result_payload,
                                     session_id=session_id, message_id=message_id)

                    # ── Memory updated event (Issue #451) ──────────────────────
                    # When memory tools complete, emit a dedicated event so the
                    # frontend can show "Memory updated" notifications.
                    if tool_name in ("save_memory", "delete_memory"):
                        # Derive the action from the tool's own returned value
                        raw_action = None
                        memory_key = None
                        if isinstance(output, dict):
                            raw_action = output.get("action")
                            memory_key = output.get("key")
                        elif isinstance(output, str):
                            # Fallback: parse JSON string
                            import json as _json
                            try:
                                parsed = _json.loads(output)
                                if isinstance(parsed, dict):
                                    raw_action = parsed.get("action")
                                    memory_key = parsed.get("key")
                            except (_json.JSONDecodeError, TypeError):
                                pass
                        # Map raw tool action → SSE action
                        if raw_action in ("created", "updated"):
                            memory_action = "saved"
                        elif raw_action == "deleted":
                            memory_action = "deleted"
                        else:
                            # Pass through needs_confirmation, error, not_found, or None
                            memory_action = raw_action
                        yield _sse_event("memory_updated", {
                            "tool_name": tool_name,
                            "action": memory_action,
                            "key": memory_key,
                            "success": success,
                        }, session_id=session_id, message_id=message_id)

            # Issue #694 — a pending approval ends the turn after this update.
            if approval_requested is not None:
                break

            # Issue #639 — a chunk carrying finish_reason closes a model round.
            # Snapshot its counters so the round that ends the stream can be
            # classified (text vs reasoning-only vs tool-calls) afterwards.
            if isinstance(update_finish_reason, str) and update_finish_reason:
                # Issue #645 — a round that ends on tool calls hands over to
                # tool execution; the stream will be silent until the batch
                # results arrive.
                if update_finish_reason == "tool_calls":
                    awaiting_tool_results = True
                _close_round(update_finish_reason)
                await _publish_live_usage()

            # ── Step completion (Issue #447 — parallel batches count as 1) ──
            # Issue #579 — this block MUST sit outside the per-content loop so it
            # runs once per update (not once per content item) and so the ``break``
            # below actually terminates the stream loop.  Previously it was nested
            # inside ``for content in update.contents`` and the guard silently did
            # nothing: steps were double-counted and the run continued to MAF's own
            # 40-iteration limit.
            if func_results_in_update:
                # The next model round starts after this batch's results land;
                # the tool-execution time belongs to tool time, not the next
                # round's LLM wall time.  Commit any usage that arrived in the
                # same update (some providers do not send finish_reason).
                _commit_round_usage()
                round_start_s = time.monotonic()
                round_first_token_s = None
                round_first_text_s = None
                round_out_tokens = 0
                step_index += 1
                step_payload: dict = {
                    "step_index": step_index,
                    "total_steps_so_far": step_index,
                }
                if batch_id:
                    step_payload["batch_id"] = batch_id
                    step_payload["batch_size"] = len(func_results_in_update)
                yield _sse_event("step_complete", step_payload,
                                 session_id=session_id, message_id=message_id)
                await _publish_live_usage()

                # ── Step budget: warn at 60 %, stop at 100 % (Issue #595) ──
                if not warned_steps and step_index >= step_warn_at:
                    warned_steps = True
                    yield _sse_event("budget_warning", _budget_event_payload(
                        kind="steps",
                        consumed=step_index,
                        limit=budget.max_steps,
                        step_index=step_index,
                        tool_calls=tool_calls,
                        input_tokens=stream_usage_in,
                        output_tokens=stream_usage_out,
                        cache_hits=stream_cache_hit,
                        budget=budget,
                    ), session_id=session_id, message_id=message_id)
                if step_index >= budget.max_steps:
                    logger.warning(
                        "Agent step budget reached (%d, source=%s) for session %s "
                        "after %d tool calls and %d input tokens — terminating stream",
                        budget.max_steps, budget.max_steps_source, session_id,
                        tool_calls, stream_usage_in,
                    )
                    counters = _budget_usage_counters(
                        step_index=step_index,
                        tool_calls=tool_calls,
                        input_tokens=stream_usage_in,
                        output_tokens=stream_usage_out,
                        cache_hits=stream_cache_hit,
                    )
                    # Keep the legacy event name/payload for existing consumers,
                    # then emit the unified budget event (Issue #595).
                    yield _sse_event("step_limit_reached", {
                        "step_index": step_index,
                        "max_steps": budget.max_steps,
                        "budget_source": budget.max_steps_source,
                        **counters,
                    }, session_id=session_id, message_id=message_id)
                    yield _sse_event("budget_exceeded", _budget_event_payload(
                        kind="steps",
                        consumed=step_index,
                        limit=budget.max_steps,
                        step_index=step_index,
                        tool_calls=tool_calls,
                        input_tokens=stream_usage_in,
                        output_tokens=stream_usage_out,
                        cache_hits=stream_cache_hit,
                        budget=budget,
                    ), session_id=session_id, message_id=message_id)
                    pending_calls.clear()
                    stop_reason = "step_limit"
                    stream_end = "budget"
                    budget_exceeded = True
                    budget_kind = "steps"
                    break

                # ── Context window guard (Issue #681) ──────────────────────
                # MAF issues the next round right after these results.  Project
                # its prompt from the provider-reported size of the round that
                # just finished plus the text and tool output added since, and
                # stop before the request can cross the window.  This is what
                # converts "the session deadlocks at 1,049,821 tokens" into a
                # clean stop with a next step.
                if prompt_budget is not None:
                    base_prompt = stream_last_in or preflight_estimate
                    # Per-round overhead allowance, scaled down for small
                    # windows so the guard cannot fire on the floor alone.
                    growth = max(
                        64,
                        min(2048, prompt_budget.hard_input_limit // 20),
                    )
                    if last_round is not None:
                        growth += int(
                            (
                                (last_round.get("text_chars") or 0)
                                + (last_round.get("reasoning_chars") or 0)
                            ) / 3
                        )
                    for result_content in func_results_in_update:
                        result_output = (
                            getattr(result_content, "output", None)
                            or getattr(result_content, "result", None)
                        )
                        if result_output is not None:
                            growth += estimate_tokens_conservative(
                                str(result_output)
                            )
                    projected_tokens = base_prompt + growth
                    # A guard that fires on the floor alone would stop every
                    # turn on a small or misdeclared window; only a meaningful
                    # amount of new context justifies stopping before the
                    # provider is asked.  A rejected request is still caught
                    # and classified by the except block below.
                    growth_floor = max(
                        256, prompt_budget.hard_input_limit // 20
                    )
                    if (
                        growth >= growth_floor
                        and projected_tokens >= prompt_budget.hard_input_limit
                    ):
                        logger.warning(
                            "Context window guard for session %s: the next "
                            "round would need ~%d tokens (prompt %d + growth "
                            "%d) against a %d-token limit after %d step(s) — "
                            "stopping instead of sending it",
                            session_id, projected_tokens, base_prompt,
                            growth, prompt_budget.hard_input_limit,
                            step_index,
                        )
                        pending_calls.clear()
                        context_limit_reached = True
                        stop_reason = "context_limit"
                        stream_end = "context_limit"
                        break

            # ── Input-token budget (Issue #595) ─────────────────────────────
            # Checked after every update (not only tool-result updates) because a
            # usage content can arrive with or without a batch.  Best-effort: the
            # round that crosses the budget has already been paid for, so the stop
            # happens before the next model call.
            if budget.max_input_tokens > 0:
                if usage_seen:
                    if not warned_tokens and stream_usage_in >= token_warn_at:
                        warned_tokens = True
                        yield _sse_event("budget_warning", _budget_event_payload(
                            kind="input_tokens",
                            consumed=stream_usage_in,
                            limit=budget.max_input_tokens,
                            step_index=step_index,
                            tool_calls=tool_calls,
                            input_tokens=stream_usage_in,
                            output_tokens=stream_usage_out,
                            cache_hits=stream_cache_hit,
                            budget=budget,
                        ), session_id=session_id, message_id=message_id)
                    if stream_usage_in >= budget.max_input_tokens:
                        logger.warning(
                            "Agent input-token budget reached (%d, source=%s) for "
                            "session %s after %d steps / %d tool calls — "
                            "terminating stream",
                            budget.max_input_tokens,
                            budget.max_input_tokens_source, session_id,
                            step_index, tool_calls,
                        )
                        yield _sse_event("budget_exceeded", _budget_event_payload(
                            kind="input_tokens",
                            consumed=stream_usage_in,
                            limit=budget.max_input_tokens,
                            step_index=step_index,
                            tool_calls=tool_calls,
                            input_tokens=stream_usage_in,
                            output_tokens=stream_usage_out,
                            cache_hits=stream_cache_hit,
                            budget=budget,
                        ), session_id=session_id, message_id=message_id)
                        pending_calls.clear()
                        stop_reason = "input_budget"
                        stream_end = "budget"
                        budget_exceeded = True
                        budget_kind = "input_tokens"
                        break
                elif (
                    not usage_missing_logged
                    and step_index >= 3
                    and step_index > 0
                ):
                    # The provider never reported usage mid-stream, so the token
                    # budget cannot bind.  Say so once instead of pretending.
                    usage_missing_logged = True
                    logger.warning(
                        "Provider reported no streamed usage for session %s after "
                        "%d steps; max_input_tokens=%d cannot be enforced mid-run "
                        "(per-turn totals may still be available at the end)",
                        session_id, step_index, budget.max_input_tokens,
                    )

            # ── Runaway tool-loop detection (Issue #579) ────────────────────
            # The same tool call repeated N times in a row means the model is
            # stuck; stop early instead of grinding to the step cap (and burning
            # tokens) like the PowerShell loop in the original report.
            if (
                settings.AGENT_LOOP_DETECTION_ENABLED
                and len(recent_call_keys) >= settings.AGENT_LOOP_REPEAT_THRESHOLD
            ):
                tail = recent_call_keys[-settings.AGENT_LOOP_REPEAT_THRESHOLD:]
                if len(set(tail)) == 1:
                    logger.warning(
                        "Agent loop detected for session %s: identical tool call "
                        "repeated %d times — terminating stream",
                        session_id, settings.AGENT_LOOP_REPEAT_THRESHOLD,
                    )
                    yield _sse_event("loop_detected", {
                        "repeat_count": settings.AGENT_LOOP_REPEAT_THRESHOLD,
                        "step_index": step_index,
                    }, session_id=session_id, message_id=message_id)
                    pending_calls.clear()
                    stop_reason = "loop"
                    stream_end = "loop"
                    break

        # Issue #694 — some MAF versions only surface the approval request in
        # the final response, not as a streaming update.  Consume the gate's
        # pending slot here so the run still pauses instead of retrying.
        if approval_requested is None:
            pending = workspace_gate.pop_pending()
            if pending is not None:
                for _approval_event in _workspace_approval_events(
                    pending, session_id=session_id, message_id=message_id
                ):
                    yield _approval_event
                approval_requested = pending
                if stop_reason is None:
                    stop_reason = "approval_pending"
                    stream_end = "approval"
                    pending_calls.clear()
        if approval_requested is not None and token_counts is not None:
            token_counts["approval_pending"] = True

        # ---- Issue #645 — never leave an abandoned run executing ----------
        # The loop stopped pulling but MAF may still be running the model call
        # or an in-flight tool.  Close what we own so no side effect lands
        # after the turn is reported.
        if not stream_exhausted_cleanly:
            await _close_abandoned_stream(response_stream, session_id)

        # ---- Issue #639 — was the round that ended the stream an answer? --
        # The trailing counters describe the last round when the provider did
        # not send a finish_reason chunk for it.  Snapshot even a
        # zero-token stream so the diagnostic below still fires.
        if (
            round_text_chars
            or round_reasoning_chars
            or round_tool_activity
            or last_round is None
        ):
            _close_round(None)
            await _publish_live_usage()

        # Issue #639 — a round with no text and no tool call is a diagnostic
        # event in its own right: record which model did it, why the provider
        # says it ended, and the output budget it ran under.
        if last_round["text_chars"] == 0 and last_round["tool_activity"] == 0:
            logger.warning(
                "Model %s produced a round with no text and no tool call for "
                "session %s (attempt %d): finish_reason=%s, %d reasoning chars, "
                "effective max_tokens=%s",
                getattr(model, "model_id", None) or getattr(model, "name", None),
                session_id,
                attempt,
                last_round["finish_reason"] or finish_reason,
                last_round["reasoning_chars"],
                default_options.get("max_tokens"),
            )

        # Issue #642 — a round that asked for a tool and never received a
        # result is as dead as a reasoning-only round: there is nothing to
        # follow, so the turn cannot continue on its own.  Log it separately
        # so a stalled tool execution is visible in the server log.
        if (
            last_round["text_chars"] == 0
            and last_round["tool_activity"] > 0
            and last_round["tool_results"] == 0
        ):
            logger.warning(
                "Model %s asked for %d tool call(s) in a round that never "
                "produced a tool result for session %s (attempt %d): "
                "finish_reason=%s, %d reasoning chars",
                getattr(model, "model_id", None) or getattr(model, "name", None),
                last_round["tool_activity"],
                session_id,
                attempt,
                last_round["finish_reason"] or finish_reason,
                last_round["reasoning_chars"],
            )

        if stop_reason is not None:
            # A budget/loop stop: never retry.
            break

        if not stream_exhausted_cleanly:
            # Issue #642 — the stream ended without the provider finishing the
            # round (provider error, idle timeout, client disconnect).  Do not
            # re-drive the model here: the aborted round may have been
            # mid-write, so a nudge retry could repeat a side effect.  Never
            # leave the turn empty either — fall through to the tool-less
            # #579 wrap-up, which only writes text.
            logger.warning(
                "Stream for session %s ended %s after %d step(s) without "
                "finishing the turn (%d answer chars, %d round(s), %d tool "
                "call(s)) — concluding instead of retrying",
                session_id, stream_end, step_index, turn_text_chars, rounds,
                tool_calls,
            )
            # Issue #645 — the #642 guard only fired when the turn had rendered
            # *zero* text.  A one-line preamble ("I'll start by reading…")
            # defeated it: the user then got that line and nothing else while
            # the run was reported as completed.  What matters is whether the
            # round that was cut short had rendered its answer, not whether the
            # turn ever produced any text.
            # Issue #681 — a classified context-length rejection already set
            # ``stop_reason``; only an unclassified abort becomes a generic
            # stream interruption.
            if stop_reason is None and not _round_produced_answer(last_round):
                stop_reason = "stream_interrupted"
            break

        # Only a round that actually produced tokens is retried.  A genuinely
        # empty response (zero tokens, Issue #317) is left to the terminal
        # ``empty_output`` path: there is nothing to nudge.
        # Issue #642 — a dead tool call counts as degenerate too: the round
        # ended with `finish_reason=tool_calls` but no tool result ever
        # followed, so the loop has nothing left to continue from.
        degenerate_round = bool(
            last_round["text_chars"] == 0
            and last_round["tool_results"] == 0
            and (
                last_round["reasoning_chars"] > 0
                or last_round["tool_activity"] > 0
            )
        )
        if not degenerate_round:
            break

        if attempt >= 2:
            # The retry was also reasoning-only: do not end on an empty
            # answer — fall back to the #579 wrap-up below.
            logger.warning(
                "The reasoning-only retry for session %s produced no answer "
                "either; falling back to the wrap-up", session_id,
            )
            stop_reason = "empty_round"
            break

        logger.info(
            "Degenerate round for session %s (finish_reason=%s, %d reasoning "
            "chars, %d tool call(s) with no result, effective max_tokens=%s) "
            "— retrying once with a directive nudge",
            session_id,
            last_round["finish_reason"] or finish_reason,
            last_round["reasoning_chars"],
            last_round["tool_activity"],
            default_options.get("max_tokens"),
        )

        retry_messages = await _reasoning_only_retry_messages(response_stream)
        if retry_messages is None:
            # Issue #642 — the nudge cannot be built.  For a reasoning-only
            # round the #639 wording still applies; for a dead tool call the
            # turn simply never produced an answer, so say that instead.
            logger.warning(
                "No conversation to nudge for session %s after a degenerate "
                "round (finish_reason=%s, %d tool call(s) with no result); "
                "falling back to the wrap-up",
                session_id,
                last_round["finish_reason"] or finish_reason,
                last_round["tool_activity"],
            )
            stop_reason = (
                "empty_round" if last_round["reasoning_chars"] > 0
                else "no_answer"
            )
            break

        reasoning_only_retried = True
        run_inputs = retry_messages

    # ---- Issue #642 — a turn may never end with zero answer text ----------
    # Any path that reaches here with nothing rendered (a degenerate round, a
    # round that only executed tools, a stream that never produced text) is
    # concluded through the tool-less wrap-up instead of being persisted as an
    # empty assistant message.
    # Follow-up to #579 — count visible text, not raw delta length: a leaked
    # DSML block can strip down to newlines and still leave turn_text_chars > 0.
    if stop_reason is None and turn_visible_text_chars == 0:
        logger.warning(
            "Turn for session %s ended with no visible answer text (%d round(s), "
            "%d tool call(s), stream_end=%s) — generating the fallback "
            "conclusion",
            session_id, rounds, tool_calls, stream_end,
        )
        stop_reason = "no_answer"

    # ---- Graceful early-termination wrap-up (Issue #579) ------------------
    # When we stop early, ask the model for a short, tool-less conclusion so a
    # capped turn still reads as "finished" (mirroring MAF's own final no-tools
    # response).  Falls back to a canned line if that call fails.  Either way it
    # flows through the normal ``token`` path, so it is streamed AND persisted.
    if stop_reason is not None:
        if first_token_at_s is None:
            first_token_at_s = time.monotonic()
        wrapup_usage: dict = {}
        wrapup_text = await _generate_stop_wrapup(
            model=model,
            model_client=model_client,
            system_prompt=system_prompt,
            user_message=user_message,
            turn_notes=turn_notes,
            stop_reason=stop_reason,
            steps=step_index,
            budget=budget if budget_kind is not None else None,
            tool_calls=tool_calls,
            input_tokens=stream_usage_in,
            # Issue #661 — the wrap-up must describe the user's request, not
            # the first 2,000 characters of the contextualized prompt.
            original_request=original_user_message,
            usage_out=wrapup_usage,
        )
        # The wrap-up is a real model call: count it as one more round and add
        # its wall time and tokens.  It has no first-token/decode timestamps
        # (the call is non-streaming), so it must not enter the TTFT/TPS
        # averages; its output still belongs in the token totals.
        if wrapup_usage:
            wrap_in = int(wrapup_usage.get("total_input", 0) or 0)
            wrap_out = int(wrapup_usage.get("output", 0) or 0)
            wrap_read = int(wrapup_usage.get("cache_read", 0) or 0)
            wrap_write = int(wrapup_usage.get("cache_write", 0) or 0)
            committed_in += wrap_in
            committed_out += wrap_out
            committed_cache_read += wrap_read
            committed_cache_write += wrap_write
            stream_usage_in = committed_in
            stream_usage_out = committed_out
            stream_cache_hit = committed_cache_read
            stream_cache_write = committed_cache_write
            round_llm_ms += int(wrapup_usage.get("duration_ms", 0) or 0)
            rounds += 1
            usage_seen = True
        # The budget footer is deterministic so the final message always
        # states the budget and the consumed amount, even when the model
        # authored the conclusion (Issue #595).
        if budget_kind is not None:
            wrapup_text += _budget_footer(
                budget,
                steps=step_index,
                tool_calls=tool_calls,
                input_tokens=stream_usage_in,
            )
        yield _sse_event("token", {
            "delta": wrapup_text,
        }, session_id=session_id, message_id=message_id)

    # ---- Token extraction -------------------------------------------------
    # After the stream is exhausted, attempt to collect usage metadata.
    # Approach (defensive):
    #   1. Seed the totals from the usage accumulated during the stream so a
    #      missing final response never loses the per-turn numbers (Issue #595).
    #   2. Try the cached _final_result on the ResponseStream (avoids
    #      re-awaiting consumed coroutines on wrapped/inner streams).
    #   3. If unavailable, fall back to get_final_response().
    #   4. If all else fails, keep the streamed totals.
    if token_counts is not None:
        token_counts["in"] = stream_usage_in
        token_counts["last_in"] = stream_last_in
        token_counts["out"] = stream_usage_out
        token_counts["cache_hit"] = stream_cache_hit
        token_counts["cache_write"] = stream_cache_write
        token_counts["tool_calls"] = tool_calls
        token_counts["budget"] = budget.to_dict()
        token_counts["budget_exceeded"] = budget_exceeded
        token_counts["budget_kind"] = budget_kind
        token_counts["budget_enforced"] = (
            budget.max_input_tokens <= 0 or usage_seen
        )
        # Issue #681 — the guard/rejection outcome belongs to the turn and is
        # read by the next turn to compact before retrying.
        context_plan.update({
            "context_length_hit": context_length_hit,
            "context_limit_reached": context_limit_reached,
        })
        token_counts["context_plan"] = context_plan

        final = getattr(response_stream, "_final_result", None)
        if final is None:
            try:
                final = await response_stream.get_final_response()
            except RuntimeError:
                logger.warning(
                    "Token extraction skipped for session %s: "
                    "get_final_response() unavailable after stream exhaustion",
                    session_id,
                )
                final = None
            except Exception:
                logger.warning(
                    "Token extraction via get_final_response failed for "
                    "session %s",
                    session_id, exc_info=True,
                )
                final = None

        if final is not None:
            usage = getattr(final, "usage_details", None)
            logger.info(
                "Token extraction for session %s: final type=%s, usage=%s",
                session_id, type(final).__name__, usage,
            )
            # The streamed totals are authoritative for the turn: the final
            # response aggregates the rounds of the *last* attempt only, while
            # the turn may also have earlier retry attempts and a wrap-up call.
            # Use the final response only when the provider never streamed a
            # usage sample (Issue #682 keeps the streamed accumulation exact).
            if (
                usage
                and isinstance(usage, dict)
                and not usage_seen
            ):
                buckets = usage_buckets(
                    usage, provider=getattr(model, "provider", None)
                )
                if buckets is not None:
                    token_counts["in"] = buckets["total_input"]
                    token_counts["out"] = buckets["output"]
                    token_counts["cache_hit"] = buckets["cache_read"]
                    token_counts["cache_write"] = buckets["cache_write"]
                    # Keep the metrics' cumulative counter and live view in
                    # step with the fallback totals.
                    stream_usage_in = buckets["total_input"]
                    stream_usage_out = buckets["output"]
                    stream_cache_hit = buckets["cache_read"]
                    stream_cache_write = buckets["cache_write"]
                    if buckets["total_input"] > 0:
                        token_counts["last_in"] = buckets["total_input"]
                        stream_last_in = buckets["total_input"]

        # Issue #682 — the run's own final response is MAF's authoritative
        # aggregate for the attempt.  It is not used to overwrite the totals
        # (it excludes earlier attempts and the wrap-up call, and a downward
        # correction could contradict an already-recorded context_pressure_at
        # value), so this is a tripwire: with the pinned MAF the two totals are
        # equal, and a large disagreement means a provider changed its streamed
        # usage semantics and the accountant needs another look.
        if (
            usage_seen
            and final is not None
            and attempt == 1
            and stop_reason is None
        ):
            final_usage = getattr(final, "usage_details", None)
            final_buckets = usage_buckets(
                final_usage, provider=getattr(model, "provider", None)
            )
            if (
                final_buckets is not None
                and final_buckets["total_input"] > 0
            ):
                mismatch = abs(
                    stream_usage_in - final_buckets["total_input"]
                )
                if mismatch > max(1000, final_buckets["total_input"] // 100):
                    logger.warning(
                        "Usage reconciliation mismatch for session %s: "
                        "streamed input is %d tokens but the run's final "
                        "response reports %d — a provider changed its usage "
                        "sample semantics (Issue #682)?",
                        session_id,
                        stream_usage_in,
                        final_buckets["total_input"],
                    )

        # Hand off timing/metrics to the caller via token_counts["metrics"].
        if token_counts is not None:
            token_counts["metrics"] = _compute_turn_metrics(
                turn_start_s=turn_start_s,
                turn_end_s=time.monotonic(),
                first_token_at_s=first_token_at_s,
                tool_durations_s=tool_durations_s,
                steps=step_index,
                cache_hit_tokens=token_counts.get("cache_hit", 0) or 0,
                cache_write_tokens=token_counts.get("cache_write", 0) or 0,
                round_llm_ms=round_llm_ms,
                round_ttft_ms=round_ttft_ms,
                round_ttft_steps=round_ttft_steps,
                round_decode_ms=round_decode_ms,
                round_decode_tokens=round_decode_tokens,
                timing_model="round",
                system_prompt_tokens=_estimate_tokens(system_prompt or ""),
                tool_definition_tokens=_estimate_tool_definitions(tools),
                tokens_in=token_counts.get("in", 0) or 0,
                last_input_tokens=stream_last_in or None,
                first_input_tokens=stream_first_in or None,
                context_pressure=context_pressure_reported,
                context_pressure_threshold=context_pressure_threshold or None,
                # Issue #672 — the counter the threshold is compared against
                # and the value it had when it fired, so an export proves the
                # event instead of leaving it to inference.
                cumulative_input_tokens=stream_usage_in,
                context_pressure_at_input_tokens=context_pressure_at_input_tokens,
                tool_calls=tool_calls,
                budget=token_counts.get("budget"),
                budget_exceeded=budget_exceeded,
                budget_kind=budget_kind,
                budget_enforced=token_counts.get("budget_enforced", True),
                # Issue #639 — why the turn-ending model round stopped, the
                # provider usage behind these totals, and whether a
                # reasoning-only round forced the retry.  Issue #642 — the
                # round-level answer shape and how the stream ended.
                finish_reason=(
                    (last_round or {}).get("finish_reason")
                    or finish_reason
                    or getattr(final, "finish_reason", None)
                ),
                final_round_finish_reason=(last_round or {}).get("finish_reason"),
                stream_end=stream_end,
                rounds=rounds,
                attempts=attempt,
                pending_tool_calls_at_end=len(pending_calls),
                stop_reason=stop_reason,
                provider_usage={
                    "input_token_count": token_counts.get("in", 0) or 0,
                    "output_token_count": token_counts.get("out", 0) or 0,
                    "cache_read_input_token_count": token_counts.get("cache_hit", 0) or 0,
                    "cache_write_input_token_count": token_counts.get("cache_write", 0) or 0,
                },
                reasoning_only_retried=reasoning_only_retried,
                # Issue #661 — the digest is of ``user_message``, which is the
                # string this generator handed to ``agent.run`` (attempt 1).
                user_message=user_message,
                history_messages=history_messages,
                contextualized=contextualized,
                # Issue #661 — true when compaction rewrote the conversation
                # during this turn (the model then saw less than the transcript).
                context_compacted=bool(
                    getattr(compaction_strategy, "compacted_rounds", 0)
                ),
                stream_error=stream_error,
                context_plan=context_plan,
            )


async def _run_workflow_stream(
    model: Model,
    skill: Skill,
    model_client: Any,
    system_prompt: str,
    tools: list,
    user_message: str,
    agent_name: str,
    session_id: str,
    message_id: str,
    token_counts: dict | None = None,
    temperature: float = 0.7,
    reasoning_effort: str | None = None,
    function_invocation_kwargs: dict | None = None,
    db: AsyncSession | None = None,
    session_context: str | None = None,
    history_messages: int = 0,
    contextualized: bool = False,
) -> AsyncIterator[dict]:
    """Run a MAF Workflow in streaming mode, yielding SSE event dicts.

    No fallback to agent streaming — raises on any error.

    SSE event types:
        ``workflow_step``  — per-step lifecycle (started/completed/failed)
        ``token``          — delta text from individual steps
        ``error``          — workflow-level errors
        ``warning``        — non-fatal warnings
        ``message_complete`` — final completion with token counts

    Args:
        function_invocation_kwargs: Forwarded to ``agent.run()`` for tool
            invocation layers (A2A ``ask_user`` tool uses ``task_id``).
        db: Database session for resolving model records and tools.
        session_context: Optional current-session block (Issue #572) appended to
            every step's instructions.
        history_messages: Messages replayed into the contextualized workflow
            input (Issue #661), recorded in the turn's metrics.
        contextualized: Whether the workflow input carried a replayed history
            block (Issue #661).

    Raises:
        ValidationError: If the skill has no maf_target_key.
        NotFoundError: If the workflow module is not registered.
    """
    from ..agents.workflows.engine import (
        build_workflow,
        iter_workflow_sse,
    )
    from ..services.workflow_definition_resolver import (
        load_definition,
        ensure_definition_enabled,
    )

    if skill is None or not skill.maf_target_key:
        raise ValidationError(
            "Workflow execution requires a skill with a maf_target_key"
        )

    # Build the workflow (requires DB session to resolve Model records)
    if db is None:
        from ..db.base import AsyncSessionLocal
        db = AsyncSessionLocal()
        need_close = True
    else:
        need_close = False

    try:
        resolved = await load_definition(db, skill.tenant_id, skill.maf_target_key)
        await ensure_definition_enabled(db, skill.tenant_id, skill.maf_target_key)
        defn = resolved.definition

        # Durable checkpointing is enabled for this run, bound to the chat
        # session and message so a paused run can be located and resumed.
        from ..agents.workflows.checkpoint_storage import MariaDBCheckpointStorage

        checkpoint_storage = MariaDBCheckpointStorage(
            tenant_id=skill.tenant_id,
            session_id=session_id,
            message_id=message_id,
        )
        # Run-guardrail state.  ``build_workflow`` publishes the effective
        # ceilings and per-step prices into this dict, and ``iter_workflow_sse``
        # records each step's spend into it so a streaming run can be stopped
        # at a step boundary.
        budget_state: dict = {}

        workflow = await build_workflow(
            defn=defn,
            db=db,
            tenant_id=skill.tenant_id,
            extra_tools=tools,
            base_temperature=temperature,
            base_reasoning_effort=reasoning_effort,
            default_model_id=skill.default_model_id,
            checkpoint_storage=checkpoint_storage,
            budget_state=budget_state,
            session_context=session_context,
        )

        # Stream the workflow via the engine's SSE iterator
        async for event_dict in iter_workflow_sse(
            workflow=workflow,
            message=user_message,
            session_id=session_id,
            message_id=message_id,
            token_counts=token_counts,
            function_invocation_kwargs=function_invocation_kwargs,
            system_prompt=system_prompt,
            tools=tools,
            checkpoint_storage=checkpoint_storage,
            budget_state=budget_state,
            history_messages=history_messages,
            contextualized=contextualized,
        ):
            yield event_dict

    finally:
        if need_close:
            await db.close()


# ---------------------------------------------------------------------------
# Streaming helpers
# ---------------------------------------------------------------------------


def _sse_event(
    event: str,
    payload: dict,
    session_id: str | None = None,
    message_id: str | None = None,
) -> dict:
    """Build a standard SSE event dict.

    *session_id* and *message_id* are injected into *payload* if not
    already present (they are set by the caller in most cases).
    """
    if session_id is not None and "session_id" not in payload:
        payload["session_id"] = session_id
    if message_id is not None and "message_id" not in payload:
        payload["message_id"] = message_id
    return {"event": event, "data": json.dumps(payload)}


def _workspace_approval_events(
    pending: dict,
    *,
    session_id: str,
    message_id: str,
) -> list[dict]:
    """Build the ``tool_start`` + ``chat_approval_required`` pair (Issue #694)."""

    tool_call_id = pending.get("tool_call_id") or pending.get("request_id") or ""
    tool_name = pending.get("tool_name") or "workspace_exec"
    if pending.get("plan_id"):
        arguments: dict[str, Any] = {
            "path": pending.get("path"),
            "operation": pending.get("operation"),
            "additions": pending.get("additions"),
            "deletions": pending.get("deletions"),
        }
    else:
        arguments = {
            "command": pending.get("command"),
            "cwd": pending.get("cwd"),
        }
        env_keys = pending.get("env_keys") or []
        if env_keys:
            arguments["env"] = {str(key): "***" for key in env_keys}
    approval_payload = {
        **pending,
        "type": "function_approval_request",
    }
    return [
        _sse_event(
            "tool_start",
            {
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "arguments": arguments,
            },
            session_id=session_id,
            message_id=message_id,
        ),
        _sse_event(
            "chat_approval_required",
            approval_payload,
            session_id=session_id,
            message_id=message_id,
        ),
    ]


def _workspace_gate_warning_events(
    *, session_id: str, message_id: str,
) -> list[dict]:
    """Issue #721 — drain in-run gate warnings into ``warning`` SSE events."""

    return _diagnostic_events(
        workspace_gate.drain_warnings(),
        session_id=session_id,
        message_id=message_id,
    )


def _diagnostic_events(
    diagnostics: list[dict] | None,
    *,
    session_id: str,
    message_id: str,
) -> list[dict]:
    """Turn setup diagnostics into non-fatal ``warning`` SSE events (#635)."""
    return [
        _sse_event(
            "warning",
            dict(diagnostic),
            session_id=session_id,
            message_id=message_id,
        )
        for diagnostic in (diagnostics or [])
    ]


# ---------------------------------------------------------------------------
# Run-budget helpers (Issue #595)
# ---------------------------------------------------------------------------


def _usage_token_fields(
    usage: Any,
    provider: str | None = None,
) -> tuple[int, int, int]:
    """Extract normalized ``(total_input, output, cache_read)`` from usage.

    Returns zeros for anything that is not a mapping so MagicMock stream
    objects in tests (and providers without usage) never raise.  Provider
    differences (Anthropic's cache-qualified keys and its input that excludes
    cache traffic, OpenAI's cached subset, MAF's standard keys) are resolved by
    :func:`usage_buckets`; this wrapper preserves the historical tuple shape.
    """
    buckets = usage_buckets(usage, provider=provider)
    if buckets is None:
        return 0, 0, 0
    return (
        buckets["total_input"],
        buckets["output"],
        buckets["cache_read"],
    )


def _budget_warn_threshold(limit: int, warn_ratio: float) -> int:
    """Return the consumed amount at which a budget warning is emitted."""
    if limit <= 0:
        return 0
    try:
        ratio = float(warn_ratio)
    except (TypeError, ValueError):
        ratio = 0.6
    if not 0 < ratio < 1:
        ratio = 0.6
    return max(1, math.ceil(limit * ratio))


def _budget_usage_counters(
    *,
    step_index: int,
    tool_calls: int,
    input_tokens: int,
    output_tokens: int,
    cache_hits: int,
) -> dict:
    """The consumed-side counters shared by budget events and final events."""
    return {
        "steps": step_index,
        "tool_calls": tool_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_hits": cache_hits,
    }


def _budget_event_payload(
    *,
    kind: str,
    consumed: int,
    limit: int,
    step_index: int,
    tool_calls: int,
    input_tokens: int,
    output_tokens: int,
    cache_hits: int,
    budget: RunBudget,
) -> dict:
    """Payload for ``budget_warning`` / ``budget_exceeded`` (Issue #595)."""
    percent = round(consumed / limit * 100, 1) if limit > 0 else None
    return {
        "kind": kind,
        "consumed": consumed,
        "budget": limit,
        "percent": percent,
        "budget_config": budget.to_dict(),
        **_budget_usage_counters(
            step_index=step_index,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_hits=cache_hits,
        ),
    }


def _format_int(value: int) -> str:
    """Format an integer with thousands separators (never raises)."""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def _budget_footer(
    budget: RunBudget,
    *,
    steps: int,
    tool_calls: int,
    input_tokens: int,
) -> str:
    """Deterministic budget/consumed footer appended to a stop message."""
    budget_bits = [f"{budget.max_steps} steps"]
    if budget.max_input_tokens > 0:
        budget_bits.append(
            f"{_format_int(budget.max_input_tokens)} input tokens"
        )
    used = (
        f"{steps} steps, {tool_calls} tool calls, "
        f"{_format_int(input_tokens)} input tokens"
    )
    return (
        "\n\n_Budget: " + " / ".join(budget_bits)
        + f" · Used: {used}_"
    )


def _budget_notice(
    budget: RunBudget,
    *,
    steps: int,
    tool_calls: int,
    input_tokens: int,
) -> str:
    """Standalone notice for non-streaming runs that exceeded a budget."""
    return (
        "\n\nI stopped because this turn reached its run budget: "
        f"{_format_int(budget.max_input_tokens)} input tokens "
        f"(used {_format_int(input_tokens)})."
        + _budget_footer(
            budget,
            steps=steps,
            tool_calls=tool_calls,
            input_tokens=input_tokens,
        )
    )


def _count_result_tool_calls(result: Any) -> int:
    """Count individual tool executions in a non-streaming MAF result."""
    total = 0
    try:
        messages = getattr(result, "messages", None) or []
        for message in messages:
            for content in getattr(message, "contents", None) or []:
                if getattr(content, "type", None) in (
                    "function_call", "tool_call",
                ):
                    total += 1
    except Exception:
        logger.debug("Could not count tool calls from result", exc_info=True)
    return total


def _build_message_complete_payload(
    *,
    session_id: str,
    message_id: str,
    token_info: dict,
    cfg: Any,
    model_info: dict | None = None,
) -> dict:
    """Build the ``message_complete`` payload including Issue #595 telemetry.

    Pure helper so the payload shape is unit-testable without a DB/session.

    *model_info* (Issue #634) is the plain-value snapshot taken before the
    agent ran; when supplied it is authoritative and ``cfg.model`` is never
    touched (the ORM instance may be expired by a failed tool flush).
    """
    tokens_in = token_info.get("in", 0) or 0
    tokens_out = token_info.get("out", 0) or 0
    metrics = token_info.get("metrics") or {}
    budget = token_info.get("budget") or (
        cfg.run_budget.to_dict()
        if getattr(cfg, "run_budget", None) is not None
        else None
    )
    if model_info is not None:
        model_id: str | None = model_info.get("id") or "unknown"
        model_name = model_info.get("name")
        model_provider = model_info.get("provider")
    else:
        model_id = cfg.model.id if cfg else "unknown"
        model_name = cfg.model.name if cfg else None
        model_provider = cfg.model.provider if cfg else None
    return {
        "session_id": session_id,
        "message_id": message_id,
        "total_tokens": tokens_in + tokens_out,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        # Issue #595 — per-turn telemetry (proposal #4) under the requested
        # names, alongside the historical tokens_in/tokens_out keys.
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "cache_hits": token_info.get("cache_hit", 0) or 0,
        "steps": metrics.get("steps", 0) or 0,
        "tool_calls": metrics.get(
            "tool_calls", token_info.get("tool_calls", 0) or 0
        ) or 0,
        "budget_exceeded": bool(
            token_info.get("budget_exceeded")
            or metrics.get("budget_exceeded")
        ),
        "budget": budget,
        "model_id": model_id,
        "model_name": model_name,
        "model_provider": model_provider,
    }


def _maybe_accumulate_text(event_dict: dict, current: str) -> str:
    """If *event_dict* is a ``token`` event, append its delta to *current*."""
    if event_dict.get("event") != "token":
        return current
    try:
        payload = json.loads(event_dict["data"])
        delta = payload.get("delta", "")
        return current + delta
    except (json.JSONDecodeError, KeyError):
        return current


def _maybe_accumulate_reasoning(event_dict: dict, current: str) -> str:
    """If *event_dict* is a ``reasoning_token`` event, append its delta to *current*."""
    if event_dict.get("event") != "reasoning_token":
        return current
    try:
        payload = json.loads(event_dict["data"])
        delta = payload.get("delta", "")
        return current + delta
    except (json.JSONDecodeError, KeyError):
        return current


def _flush_reasoning_segment(segments: list[dict], pending: str) -> list[dict]:
    """Close the open reasoning segment (Issue #537).

    Appends *pending* as a reasoning part when it has non-whitespace text;
    an empty/whitespace-only segment is dropped.  Returns a new list
    (the existing accumulate helpers are also non-mutating).
    """
    if pending and pending.strip():
        return segments + [{"type": "reasoning", "text": pending}]
    return segments


def _attach_subagent_payloads(segments: list[dict], state: dict) -> None:
    """Attach completed sub-agent payloads to their tool-result parts.

    Sub-agent state is keyed by the parent's MAF ``call_id``, which is also
    stored on the persisted ``function_result`` part (Issue #574).
    """
    for seg in segments:
        if seg.get("type") != "function_result" or "subagent" in seg:
            continue
        payload = get_payload_for_call(state, seg.get("id") or "")
        if payload:
            seg["subagent"] = payload


def _fold_subagent_usage(token_info: dict, bus: Any) -> None:
    """Add delegated sub-agent token usage into the turn's totals (Issue #574).

    Child tokens are billed with the parent turn; the per-sub-agent breakdown
    is kept separately in the nested transcript payload.
    """
    if bus is None:
        return
    usage_in = getattr(bus, "usage_in", 0) or 0
    usage_out = getattr(bus, "usage_out", 0) or 0
    if not usage_in and not usage_out:
        return
    token_info["in"] = (token_info.get("in", 0) or 0) + usage_in
    token_info["out"] = (token_info.get("out", 0) or 0) + usage_out


async def _multiplex_with_subagents(
    stream: AsyncIterator[dict], bus: SubagentBus,
) -> AsyncIterator[dict]:
    """Interleave the parent agent stream with delegated sub-agent events.

    ``_run_agent_stream`` is suspended for the entire duration of a delegate
    tool call, so child events cannot flow through it.  They are published to
    *bus* instead and merged here, which keeps a single downstream pipeline
    for both live streaming and persistence (Issue #574).
    """
    parent_task: asyncio.Task | None = None
    bus_task: asyncio.Task | None = None
    parent_done = False
    try:
        while True:
            if parent_task is None and not parent_done:
                parent_task = asyncio.ensure_future(stream.__anext__())
            if bus_task is None:
                bus_task = asyncio.ensure_future(bus.get())

            pending = [t for t in (parent_task, bus_task) if t is not None]
            if not pending:
                break

            done, _ = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED,
            )

            # Prefer child events so a completed sub-agent is fully folded in
            # before its parent tool_result is processed.
            if bus_task is not None and bus_task in done:
                yield bus_task.result()
                bus_task = None
                continue

            if parent_task is not None and parent_task in done:
                try:
                    event = parent_task.result()
                except StopAsyncIteration:
                    parent_done = True
                    parent_task = None
                    # Flush anything still queued, then finish.
                    for extra in bus.drain_nowait():
                        yield extra
                    break
                parent_task = None
                yield event
    finally:
        for task in (parent_task, bus_task):
            if task is not None and not task.done():
                task.cancel()


def _accumulate_stream_state(
    event_dict: dict,
    segments: list[dict],
    pending_reasoning: str,
    text: str,
) -> tuple[list[dict], str, str]:
    """Fold one SSE event into the ordered segment list and open reasoning.

    Ordering rule (Issue #537): a tool event closes the open reasoning
    segment — the pending reasoning is emitted immediately before the tool
    part — and starts a fresh one.

    Returns ``(segments, pending_reasoning, text)``.
    """
    text = _maybe_accumulate_text(event_dict, text)
    pending_reasoning = _maybe_accumulate_reasoning(event_dict, pending_reasoning)
    tool_parts = _maybe_accumulate_tool_events(event_dict, [])
    if tool_parts:
        segments = _flush_reasoning_segment(segments, pending_reasoning)
        pending_reasoning = ""
        segments = segments + tool_parts
    return segments, pending_reasoning, text


def _strip_raw_tool_xml(text: str) -> str:
    """Strip leaked DeepSeek tool-call markup from text.

    Handles two families of markup:

    * MAF ``<function_calls>`` / ``<...tool_calls...>`` ASCII tags.
    * Native DSML special-token markup using the fullwidth vertical line
      (U+FF5C), e.g. ``<｜tool_calls｜>`` or the bare ``｜｜DSML｜｜`` sentinel.

    Issue #579 — delegate to the shared :func:`strip_dsml_markers` so every
    variant (and unclosed blocks) is removed, not just ASCII ``tool_calls``
    tags as before.
    """
    return strip_dsml_markers(text)


def _tool_call_key(name: str, args: Any) -> str:
    """Build a stable key for runaway-loop detection (Issue #579).

    Normalises *args* (dict key order, JSON string vs dict) so that
    semantically identical calls produce the same key.
    """
    try:
        if isinstance(args, dict):
            args_norm = json.dumps(args, sort_keys=True, default=str)
        elif isinstance(args, str):
            args_norm = args.strip()
        else:
            args_norm = json.dumps(args, sort_keys=True, default=str)
    except (TypeError, ValueError):
        args_norm = str(args)
    return f"{name}\x00{args_norm}"


# Issue #639 — directive nudge used for the single retry of a round that
# produced reasoning but neither text nor a tool call.
REASONING_ONLY_RETRY_NUDGE = (
    "Your previous response contained only reasoning — no text and no tool "
    "call — so the turn could not continue. Do not explain or repeat your "
    "reasoning. Make the next tool call now; if the task is already complete, "
    "write the final answer."
)


async def _reasoning_only_retry_messages(
    response_stream: Any,
) -> list | None:
    """Build the continuation messages for the Issue #639 retry.

    The final ``AgentResponse`` of a streamed MAF run carries the whole
    conversation of the run (assistant rounds, tool results and the
    reasoning-only reply).  Passing those messages back to ``agent.run`` with
    one user nudge appended resumes the turn where the model stopped, instead
    of restarting the task from the original prompt.  Returns ``None`` when no
    conversation can be recovered, in which case the caller falls back to the
    #579 wrap-up.
    """
    from agent_framework import Message as _MafMessage

    final = getattr(response_stream, "_final_result", None)
    if final is None:
        try:
            final = await response_stream.get_final_response()
        except Exception:
            logger.debug(
                "Reasoning-only retry could not read the run's final response",
                exc_info=True,
            )
            return None

    messages = list(getattr(final, "messages", None) or [])
    if not messages:
        return None
    messages.append(_MafMessage("user", [REASONING_ONLY_RETRY_NUDGE]))
    return messages


# Follow-up to #579 — the interrupted-turn wrap-up must always end on this
# actionable line.  The model-authored part can vary; the next step cannot:
# the saved state is resumed by sending another message, never by re-running
# the prompt from the top.
CONTINUE_FOOTER = (
    "\n\nSend another message and I'll continue from where I stopped."
)


def _termination_message(
    stop_reason: str,
    steps: int,
    *,
    budget: RunBudget | None = None,
    tool_calls: int = 0,
    input_tokens: int = 0,
) -> str:
    """Synthesize the final assistant text when the loop stops early
    (Issue #579 / #595).  Keeps the turn from ending on an empty bubble and
    states the budget/consumed amount for budget stops."""
    if stop_reason == "loop":
        return (
            "\n\nI stopped because I noticed I was repeating the same tool call "
            "without making progress. Please give me more direction, or rephrase "
            "the request, and I'll continue."
        )
    if stop_reason == "input_budget" and budget is not None:
        return (
            f"\n\nI stopped after reaching the "
            f"{_format_int(budget.max_input_tokens)}-input-token budget for "
            f"this turn (used {_format_int(input_tokens)} input tokens across "
            f"{steps} tool steps and {tool_calls} tool calls). "
            "Send another message if you'd like me to continue."
        )
    if stop_reason == "no_answer":
        # Issue #642 — the turn consumed its rounds without rendering text.
        return (
            "\n\nI could not finish a written answer in this turn. Send "
            "another message and I'll continue from where I stopped."
        )
    if stop_reason == "stream_interrupted":
        # Issue #642 — the model stream broke mid-round.
        return (
            "\n\nMy response was interrupted before it finished. Send "
            "another message and I'll continue from there."
        )
    if stop_reason == "turn_deadline":
        # Issue #645 — the absolute per-turn wall-clock cap was reached.
        return (
            "\n\nI stopped because this turn reached its time limit. Send "
            "another message and I'll continue from where I stopped."
        )
    if stop_reason == "empty_round":
        # Issue #639 — the model kept answering with reasoning only, so the
        # turn could not continue on its own.  Say that instead of claiming a
        # budget stop that never happened.
        return (
            "\n\nI stopped because my last response contained only reasoning, "
            "with no answer and no tool call. Send another message and I'll "
            "continue from there."
        )
    if stop_reason == "context_limit":
        # Issue #681 — the conversation reached the model's context window.
        # The next turn compacts it, so the action is "send another message",
        # never "restart the prompt".
        return (
            "\n\nI stopped because this conversation reached the model's "
            "context window. Send another message and I'll compact the "
            "conversation before continuing from where I stopped."
        )
    return (
        f"\n\nI stopped after {steps} tool steps to avoid running away. "
        "Send another message if you'd like me to continue."
    )


async def _generate_stop_wrapup(
    *,
    model: Any = None,
    model_client: Any,
    system_prompt: str,
    user_message: str,
    turn_notes: list[str],
    stop_reason: str,
    steps: int,
    budget: RunBudget | None = None,
    tool_calls: int = 0,
    input_tokens: int = 0,
    original_request: str | None = None,
    usage_out: dict | None = None,
) -> str:
    """Issue #579 — model-authored conclusion when the loop stops early.

    Makes a single tool-less model call so a capped or loop-stopped turn still
    ends with a coherent summary instead of an abrupt cut.  Returns text that
    begins with a blank-line separator, or the canned ``_termination_message``
    fallback when the model call fails or returns nothing.

    Issue #661 — *original_request* is the user's stored message (or the
    file-injected variant), NOT the contextualized string: the wrap-up is a
    separate model call, and handing it the first 2,000 characters of a
    history-prefixed prompt meant that on a long conversation the actual
    request — the thing the conclusion is supposed to be about — was past the
    cut.  It is clipped head+tail instead, so both ends survive.

    Issue #595 — for a budget stop the reason includes the budget and the
    consumed amount, and the caller appends a deterministic footer so those
    numbers always reach the final message.
    """
    from agent_framework import Message as _MafMessage

    if stop_reason == "loop":
        reason = "because it was repeating the same tool call without progress"
        nudge = "Point out that progress stalled and suggest how to proceed differently."
    elif stop_reason == "empty_round":
        # Issue #639 — the model produced reasoning but neither an answer nor a
        # tool call, twice.  Ask for the best answer available from the work
        # already done instead of a budget-style wrap-up.
        reason = (
            "because its last two responses contained only reasoning, with no "
            "answer and no tool call"
        )
        nudge = (
            "Give the best answer you can from the work already done and state "
            "the single next step the user should take."
        )
    elif stop_reason == "no_answer":
        # Issue #642 — the loop ran out of rounds without ever rendering an
        # answer (for example the last round only executed tools).  Ask for
        # the answer from the work already done, not for a budget summary.
        reason = (
            "because its rounds produced no answer text, only reasoning or "
            "tool calls"
        )
        nudge = (
            "Give the answer to the original request from the work already "
            "done, as directly as possible, and state the single next step."
        )
    elif stop_reason == "stream_interrupted":
        # Issue #642 — the provider stream ended mid-round (error, idle
        # timeout, disconnect).  Say so, then answer from what was gathered.
        # Follow-up to #579 — do not let the conclusion deny work that exists
        # (the model cannot see the tool results) or send the user back to the
        # start; the next turn resumes from the saved state.
        reason = "because the model stream was interrupted before it finished"
        nudge = (
            "Say in one sentence that the response was interrupted. Do not "
            "claim that no work was done or that nothing was established — you "
            "cannot see the tool results, so such a claim may be false. Then "
            "tell the user to send another message to continue from the saved "
            "state; never tell them to re-run the prompt or start over."
        )
    elif stop_reason == "input_budget" and budget is not None:
        reason = (
            "because it reached this turn's "
            f"{_format_int(budget.max_input_tokens)}-input-token budget "
            f"(used {_format_int(input_tokens)} input tokens across "
            f"{steps} steps and {tool_calls} tool calls)"
        )
        nudge = (
            "Summarise what was accomplished, state the budget that was "
            "reached, and state the single next step to continue."
        )
    elif stop_reason == "turn_deadline":
        # Issue #645 — the absolute per-turn wall-clock cap was reached.
        max_turn_seconds = int(
            getattr(settings, "AGENT_MAX_TURN_SECONDS", 0) or 0
        )
        reason = (
            f"because this turn reached its {_format_int(max_turn_seconds)}-"
            "second time limit"
            if max_turn_seconds > 0
            else "because this turn reached its time limit"
        )
        nudge = (
            "Summarise what was accomplished so far, state that the time "
            "limit was reached, and state the single next step to continue."
        )
    elif stop_reason == "context_limit":
        # Issue #681 — the turn stopped to protect the model window.
        reason = "because this conversation reached the model's context window"
        nudge = (
            "Say in one sentence that the conversation reached the model's "
            "context window. Summarise what was accomplished and state the "
            "single next step. Tell the user to send another message so the "
            "conversation can be compacted and continued; never tell them to "
            "restart the prompt."
        )
    else:
        reason = (
            f"after reaching the {steps}-step tool budget for this turn "
            f"({tool_calls} tool calls, {_format_int(input_tokens)} input tokens used)"
            if budget is not None
            else f"after reaching the {steps}-step tool budget for this turn"
        )
        nudge = "Summarise what was accomplished and state the single next step to continue."

    notes = "\n".join(f"- {n}" for n in turn_notes[-20:]) or "(no tool calls recorded)"
    instruction = (
        "You were working on a long, tool-using task that has now been stopped "
        f"{reason}. Do NOT call any tools. In at most 6 sentences, {nudge}\n\n"
        f"Original request:\n{_clip_for_history(original_request or user_message)}\n\n"
        f"Tool calls attempted:\n{notes[:2000]}"
    )

    # Issue #681 — never send the wrap-up into the same wall the turn hit.
    wrapup_budget = prompt_budget_for(model) if model is not None else None
    if wrapup_budget is not None:
        intended = (
            estimate_tokens_conservative(system_prompt or "")
            + estimate_tokens_conservative(instruction)
        )
        if intended > wrapup_budget.hard_input_limit:
            logger.warning(
                "Skipping the stop wrap-up for %s: it would need ~%d tokens "
                "against a %d-token limit",
                stop_reason, intended, wrapup_budget.hard_input_limit,
            )
            return _termination_message(
                stop_reason,
                steps,
                budget=budget,
                tool_calls=tool_calls,
                input_tokens=input_tokens,
            )

    try:
        # Issue #645 — the wrap-up is a model call too; bound it so a dead
        # provider cannot extend the turn a second time after the watchdog.
        wrapup_timeout = float(
            getattr(settings, "AGENT_WRAPUP_TIMEOUT_SECONDS", 0) or 60.0
        )
        wrapup_started_s = time.monotonic()
        response = await asyncio.wait_for(
            model_client.get_response(
                messages=[
                    _MafMessage(
                        "system",
                        [system_prompt or "You are a helpful assistant."],
                    ),
                    _MafMessage("user", [instruction]),
                ],
                options={"temperature": 0.3, "max_tokens": 512},
            ),
            timeout=max(1.0, wrapup_timeout),
        )
        if usage_out is not None:
            buckets = usage_buckets(getattr(response, "usage_details", None))
            if buckets is not None:
                usage_out.update(buckets)
                usage_out["duration_ms"] = int(
                    round((time.monotonic() - wrapup_started_s) * 1000)
                )
        text = (response.messages[-1].text or "").strip()
        if text:
            conclusion = "\n\n" + text
            # Follow-up to #579 — deterministic next step, independent of what
            # the model chose to write.  The canned fallback below already
            # carries the same instruction, so only the model-authored path
            # needs it appended.
            if stop_reason == "stream_interrupted":
                conclusion += CONTINUE_FOOTER
            return conclusion
    except Exception:
        logger.warning(
            "Stop wrap-up model call failed; using canned fallback", exc_info=True
        )

    return _termination_message(
        stop_reason,
        steps,
        budget=budget,
        tool_calls=tool_calls,
        input_tokens=input_tokens,
    )


def _estimate_tool_definitions(
    tools: list | None,
    *,
    estimate=_estimate_tokens,
) -> int:
    """Estimate token count for tool definitions.

    Sums ``estimate(json.dumps(t.to_json_schema_spec(), default=str))`` over
    *tools*, with a per-tool ``try/except`` falling back to
    ``estimate(f"{getattr(t,'name','')} {getattr(t,'description','')}")``
    (MCP/A2A tools may lack the method).  Returns 0 for ``None``/empty.

    Issue #681 — *estimate* defaults to the legacy display estimator; the
    context planner passes :func:`estimate_tokens_conservative` so the prompt
    bound uses the same upper bound as the rest of the budget.
    """
    if not tools:
        return 0
    total = 0
    for t in tools:
        try:
            total += estimate(json.dumps(t.to_json_schema_spec(), default=str))
        except Exception:
            total += estimate(f"{getattr(t, 'name', '')} {getattr(t, 'description', '')}")
    return total


def _compute_turn_metrics(
    *,
    turn_start_s: float,
    turn_end_s: float,
    first_token_at_s: float | None,
    tool_durations_s: list[float],
    steps: int,
    cache_hit_tokens: int,
    cache_write_tokens: int = 0,
    round_llm_ms: int | None = None,
    round_ttft_ms: int = 0,
    round_ttft_steps: int = 0,
    round_decode_ms: int = 0,
    round_decode_tokens: int = 0,
    timing_model: str = "turn",
    system_prompt_tokens: int,
    tool_definition_tokens: int,
    tokens_in: int,
    last_input_tokens: int | None = None,
    first_input_tokens: int | None = None,
    context_pressure: bool = False,
    context_pressure_threshold: int | None = None,
    cumulative_input_tokens: int | None = None,
    context_pressure_at_input_tokens: int | None = None,
    tool_calls: int = 0,
    budget: dict | None = None,
    budget_exceeded: bool = False,
    budget_kind: str | None = None,
    budget_enforced: bool = True,
    finish_reason: str | None = None,
    provider_usage: dict | None = None,
    reasoning_only_retried: bool = False,
    final_round_finish_reason: str | None = None,
    stream_end: str = "clean",
    rounds: int = 0,
    attempts: int = 0,
    pending_tool_calls_at_end: int = 0,
    stop_reason: str | None = None,
    user_message: str | None = None,
    history_messages: int = 0,
    contextualized: bool = False,
    context_compacted: bool = False,
    stream_error: dict | None = None,
    context_plan: dict | None = None,
) -> dict:
    """Compute per-turn timing and context-breakdown metrics.

    Returns a dict with keys:
        ``llm_ms``, ``tool_ms``, ``ttft_ms``, ``steps``,
        ``cache_hit_tokens``, ``system_prompt_tokens``,
        ``tool_definition_tokens``, ``messages_tokens``, plus the Issue #595
        telemetry keys ``tool_calls``, ``budget``, ``budget_exceeded``,
        ``budget_kind``, ``budget_enforced`` and, from Issue #639,
        ``finish_reason`` (why the final model round ended), ``provider_usage``
        (the provider-reported totals for the turn — one increment per model
        request, not the sum of whatever shape the stream carried, Issue #682),
        ``reasoning_only_retried`` and, from Issue #642, ``stream_end``
        (``clean`` / ``abort`` / ``idle_timeout`` / ``loop`` / ``budget`` /
        ``turn_deadline``),
        ``rounds``, ``attempts``, ``pending_tool_calls_at_end``,
        ``final_round_finish_reason`` and ``stop_reason``.  Issue #653 adds
        ``avg_input_tokens_per_step`` (cumulative input ÷ tool steps, or ÷
        model rounds when the turn made no tool call) and ``context_growth``
        (last prompt size minus first prompt size, in tokens), plus
        ``context_pressure`` / ``context_pressure_threshold`` so a turn that
        crossed the cumulative-input multiple is identifiable after the fact.
        Issue #661 adds the input digest — ``user_message_chars``,
        ``user_message_sha256``, ``user_message_head``, ``user_message_tail``,
        ``history_messages`` and ``contextualized`` — computed from
        *user_message*, which must be the exact string the turn passed to
        ``agent.run(...)`` (post-contextualization), never the stored row.  A
        caller that does not supply it gets the keys with null/zero values, so
        every stored ``metrics`` part has the same shape.  ``context_compacted``
        is true when MAF's in-run compaction changed the conversation during
        the turn — the case in which the model's context and the stored
        transcript can legitimately differ.

    Issue #672 adds the provenance a triager cannot otherwise recover:
    ``app_version`` (the build that *recorded* this turn, as opposed to the
    export's top-level ``app_version``, which names the build that exported
    it, Issue #659), ``cumulative_input_tokens`` (the counter the pressure
    threshold and the input-token budget are enforced against) and
    ``context_pressure_at_input_tokens`` (its value when the pressure event
    fired).  The last two make ``context_pressure`` verifiable: a turn can no
    longer report the flag beside a ``tokens_in`` that never reached the
    threshold, which is what made the Issue #672 export unreadable.
    ``cumulative_input_tokens`` falls back to ``tokens_in`` when a caller
    cannot supply the streamed counter (the non-streaming path has a single
    round, so its reported usage is the turn's).

    Issue #681 adds ``context_plan``: the model window, the prompt budget and
    the preflight estimate, how much history was replayed, whether it was
    truncated, the summarization outcome and the ``context_length_hit`` /
    ``context_limit_reached`` flags.  It is present on the zero-token branch
    too, because a request rejected before any usage was reported still has to
    prove it hit the window so the next turn can compact.

    Issue #661 follow-up — ``stream_error`` records the exception that killed
    the model stream (``{"type", "message", "code"}`` or ``None``).  Such a
    turn is concluded through the tool-less wrap-up, so the outer producer
    never sees an exception and the cause used to survive only in the server
    log; an export now carries it.

    ``ttft_ms`` measures from the start of the turn to the first streamed
    **text** delta, not to the first model token.  It therefore includes any
    tool execution and reasoning that happened before that text, so it is not
    model latency and may legitimately be larger than ``llm_ms`` (which
    excludes tool time).  The key keeps its historical name so stored metrics
    stay compatible; the UI labels it "time to first text".

    ``last_input_tokens`` is the size of the final prompt of the turn
    (``None`` when the caller cannot measure it).  It drives the message
    share of the breakdown, while ``tokens_in`` keeps the cumulative total
    for billing.

    Session-statistics v2 — the streaming caller also supplies per-round
    aggregates.  ``model_llm_ms`` is the sum of measured model-round wall time,
    ``model_ttft_ms``/``model_ttft_steps`` accumulate first-token latency,
    ``decode_ms``/``decode_tokens`` cover the decode-only TPS denominator, and
    ``timing_model`` names the source (``round``, ``workflow_executor``, or
    ``turn`` for legacy).  ``llm_ms`` and ``ttft_ms`` keep their historical
    turn-based meaning for old readers and old messages.  ``tokens_in`` is the
    provider-normalized total prompt, so ``uncached_input_tokens`` is simply
    ``tokens_in - cache_hit_tokens - cache_write_tokens``.
    """
    tool_ms = int(round(sum(tool_durations_s) * 1000))
    turn_wall_ms = int(round((turn_end_s - turn_start_s) * 1000))
    llm_ms = max(0, turn_wall_ms - tool_ms)
    # Time to first *text*: tool time before the first visible delta counts.
    ttft_ms = None if first_token_at_s is None else int(round((first_token_at_s - turn_start_s) * 1000))
    # Issue #653 — per-step cost and prompt growth.  A "step" is a tool batch;
    # a turn with no tool call still has model rounds, so fall back to those
    # rather than reporting nothing.
    denominator = steps or rounds
    # Issue #672 — prefer the cumulative counter the budget enforces against
    # (``stream_usage_in``) over ``tokens_in``, which #595 may have replaced
    # with the final round's usage.  Without this, a turn that hit the
    # override reports a per-step cost of a few thousand tokens instead of
    # the ~111K the provider actually charged.
    cumulative_in = (
        cumulative_input_tokens
        if cumulative_input_tokens is not None
        else tokens_in
    )
    avg_input_tokens_per_step = (
        int(round(cumulative_in / denominator))
        if denominator > 0 and cumulative_in > 0
        else None
    )
    context_growth = (
        last_input_tokens - first_input_tokens
        if (last_input_tokens or 0) > 0 and (first_input_tokens or 0) > 0
        else None
    )
    # Provider-normalized buckets and the v2 timing aggregates.  The legacy
    # ``llm_ms``/``ttft_ms`` above stay untouched for old readers.
    normalized_meta: dict[str, Any] = {
        "cache_write_tokens": cache_write_tokens,
        "uncached_input_tokens": max(
            0, tokens_in - cache_hit_tokens - cache_write_tokens
        ),
        "timing_model": timing_model,
    }
    if round_llm_ms is not None:
        normalized_meta.update({
            "model_llm_ms": round_llm_ms,
            "model_ttft_ms": round_ttft_ms,
            "model_ttft_steps": round_ttft_steps,
            "decode_ms": round_decode_ms,
            "decode_tokens": round_decode_tokens,
        })
    budget_meta = {
        # Issue #595 — per-turn tool/token telemetry persisted with the
        # message so it is available without exporting the session.
        "tool_calls": tool_calls,
        "budget": budget,
        "budget_exceeded": budget_exceeded,
        "budget_kind": budget_kind,
        "budget_enforced": budget_enforced,
        # Issue #639 — the shape of the round that ended the turn is the
        # evidence needed to triage an empty or truncated answer later.
        "finish_reason": finish_reason,
        "provider_usage": provider_usage,
        "reasoning_only_retried": reasoning_only_retried,
        # Issue #642 — how the round that ended the turn actually looked, and
        # how the stream itself ended.  Together with ``finish_reason`` these
        # answer "why is this message empty?" from the export alone.
        "final_round_finish_reason": final_round_finish_reason,
        "stream_end": stream_end,
        "rounds": rounds,
        "attempts": attempts,
        "pending_tool_calls_at_end": pending_tool_calls_at_end,
        "stop_reason": stop_reason,
        # Issue #653 — cumulative-input telemetry for tool-heavy turns.
        "avg_input_tokens_per_step": avg_input_tokens_per_step,
        "context_growth": context_growth,
        "context_pressure": context_pressure,
        "context_pressure_threshold": context_pressure_threshold,
        # Issue #672 — the evidence for the two flags above, and the build
        # that wrote this turn.  ``context_pressure`` true without a value
        # here is a contradiction a reader can now detect; ``app_version``
        # names the recording build, while the export's top-level
        # ``app_version`` names the exporting build (Issue #659).
        "context_pressure_at_input_tokens": context_pressure_at_input_tokens,
        "cumulative_input_tokens": cumulative_in,
        "app_version": get_app_version(),
    }
    # Issue #661 — prove what the model was given.  The digest is of the exact
    # string this turn handed to ``agent.run(...)``; for a turn with no
    # replayed history that is the stored message itself.
    turn_input_meta = user_message_digest(
        user_message,
        history_messages=history_messages,
        contextualized=contextualized,
    )

    if tokens_in == 0:
        return {
            "llm_ms": llm_ms,
            "tool_ms": tool_ms,
            "ttft_ms": ttft_ms,
            "steps": steps,
            "cache_hit_tokens": cache_hit_tokens,
            "system_prompt_tokens": None,
            "tool_definition_tokens": None,
            "messages_tokens": None,
            "last_input_tokens": None,
            **budget_meta,
            **normalized_meta,
            **turn_input_meta,
            "context_compacted": bool(context_compacted),
            "stream_error": stream_error,
            # Issue #681 — the context budget evidence for the turn.  Kept on
            # the zero-token branch too: a request rejected before any usage
            # was reported still has to prove it hit the window so the next
            # turn can compact instead of retrying it.
            "context_plan": context_plan,
        }

    last_in = last_input_tokens if (last_input_tokens or 0) > 0 else None
    effective_in = last_in or tokens_in
    messages_tokens = max(0, effective_in - system_prompt_tokens - tool_definition_tokens)
    return {
        "llm_ms": llm_ms,
        "tool_ms": tool_ms,
        "ttft_ms": ttft_ms,
        "steps": steps,
        "cache_hit_tokens": cache_hit_tokens,
        "system_prompt_tokens": system_prompt_tokens,
        "tool_definition_tokens": tool_definition_tokens,
        "messages_tokens": messages_tokens,
        "last_input_tokens": last_in,
        **budget_meta,
        **normalized_meta,
        **turn_input_meta,
        "context_compacted": bool(context_compacted),
        "stream_error": stream_error,
        # Issue #681 — see the zero-token branch above.
        "context_plan": context_plan,
    }


def _maybe_accumulate_tool_events(
    event_dict: dict, current: list[dict]
) -> list[dict]:
    """If *event_dict* is a tool_start or tool_result event,
    append it to *current* for later persistence."""
    event_name = event_dict.get("event", "")
    if event_name not in ("tool_start", "tool_result"):
        return current
    try:
        payload = json.loads(event_dict["data"])
    except (json.JSONDecodeError, KeyError):
        return current

    if event_name == "tool_start":
        return current + [{
            "type": "function_call",
            "name": payload.get("tool_name", "unknown"),
            "arguments": payload.get("arguments", {}),
            "id": payload.get("tool_call_id", ""),
        }]
    else:
        # tool_result
        return current + [{
            "type": "function_result",
            "name": payload.get("tool_name", "unknown"),
            "output": _format_tool_output_for_storage(payload.get("output")),
            "is_error": not payload.get("success", True),
            # Issue #574 — keeps the sub-agent payload attachable by call id.
            "id": payload.get("tool_call_id", ""),
        }]


# Cap on the tool output text stored inside a persisted message (Issue #584).
# This is a *storage* budget, not a model-context budget: it entered with #33
# (web search) so one large dump could not bloat the stored assistant
# message.  The model-context caps are TOOL_OUTPUT_CAP_* above; the two are
# separate on purpose, and this one is the one that must stay legible.
#
# Configurable via ``STORAGE_TOOL_OUTPUT_MAX_CHARS`` (0 = store the output in
# full).  MCP results now pass the live cap too (Issue #651 wraps the
# FunctionTools the server exposes), but that cap bounds the *model context*,
# not the stored row: disabling this one lets one unbounded MCP result — e.g.
# ``Get-Content -Raw`` on a large log — land in the JSON message row, the
# Redis cache for temporary sessions, exports and the chat API.
#
# Raised 4,000 -> 16,000 (Issue #584) on production evidence: 31% of tool
# results were clipped in a 30-day window, hitting the data tools hardest
# (get_financials 95%, get_stock_snapshot 82%, extract_pdf 82%,
# get_filing_text 80%), and ~90% of the clipped payloads were single-line JSON
# objects, not page text.  16,000 holds a full quarterly statement (8 periods
# x ~50 line items, ~14-16 KB) and is 4x the observed p99 of 3,859 chars while
# staying at ~1/6 of the live TOOL_OUTPUT_CAP.  The default is now 64,000 so a
# file read arrives whole or close to it, and the clip marker tells the model
# how to fetch the rest.
STORAGE_TOOL_OUTPUT_MAX_CHARS = settings.STORAGE_TOOL_OUTPUT_MAX_CHARS

# Don't clip unless doing so actually saves space.  A payload barely over the
# cap (16,108 chars in production) loses a key for a handful of characters and
# gains nothing; anything up to this multiple of the cap is stored whole.
STORAGE_TOOL_OUTPUT_SLACK_RATIO = 1.1


def _records_fitting(items: list, budget: int) -> int:
    """Count the leading whole records of *items* that fit in *budget* chars.

    Accumulates per-record ``json.dumps`` sizes (array brackets plus ", "
    separators) so the count uses the same unit the clip uses — serialized
    characters — and stays cheap on very long lists.
    """
    used = 1  # the opening "["
    shown = 0
    for item in items:
        try:
            size = len(json.dumps(item, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            size = len(json.dumps(str(item), ensure_ascii=False))
        cost = size + (2 if shown else 0)  # ", " between records
        if used + cost > budget:
            break
        used += cost
        shown += 1
    return shown


def _storage_clip_notice(
    text: str,
    cap: int,
    records: tuple[int, int] | None = None,
    line_oriented: bool = False,
) -> str:
    """Build the marker stating exactly what the storage clip dropped.

    Issue #584 — the old ``...(truncated)`` was indistinguishable from a
    complete payload, so the first 5 rows of a 12-row table read as
    "this list has 5 entries" instead of "this list was cut".  The marker also
    tells the model how to fetch the remainder, so an oversized read is a
    paging prompt rather than a dead end.
    """
    kept = text[:cap]
    parts = [f"{cap:,} of {len(text):,} chars shown"]
    hint = "re-read with an offset/line range for the rest"
    if records is not None:
        shown, total = records
        parts.append(f"{shown:,} of {total:,} records")
        hint = "request the next page (offset/limit) for the rest"
    elif line_oriented and text.count("\n") >= 1:
        # Line-oriented payloads (e.g. PowerShell Format-List): what matters
        # is how many rows arrived, not just how many bytes.
        parts.append(f"{kept.count(chr(10)):,} of {text.count(chr(10)) + 1:,} lines")
    if line_oriented and kept and text[cap - 1] != "\n":
        parts.append("cut mid-line")
    parts.append(hint)
    return "\n... [truncated: " + ", ".join(parts) + "]"


def _format_tool_output_for_storage(output: Any) -> str | None:
    """Format a tool output value for JSON storage in message content.

    Returns a string representation suitable for display.  Limits the size of
    very large outputs to avoid bloated message content, and (Issue #584)
    reports what the limit dropped: characters, and lines for line-oriented
    text or records for list payloads.  A payload within
    ``STORAGE_TOOL_OUTPUT_SLACK_RATIO`` of the cap is stored whole: clipping
    has to save something to be worth losing a key.

    The cap comes from ``STORAGE_TOOL_OUTPUT_MAX_CHARS``; ``0`` stores the
    output in full (no clipping, no marker).
    """
    if output is None:
        return None
    cap = STORAGE_TOOL_OUTPUT_MAX_CHARS

    records: tuple[int, int] | None = None
    line_oriented = isinstance(output, str)

    if line_oriented:
        text = output
    else:
        try:
            text = json.dumps(output, ensure_ascii=False, default=str)
            serialized_ok = True
        except (TypeError, ValueError):
            text = str(output)
            serialized_ok = False
        if serialized_ok and isinstance(output, list) and cap > 0:
            records = (_records_fitting(output, cap), len(output))

    if cap <= 0 or len(text) <= cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO:
        return text
    return text[:cap] + _storage_clip_notice(
        text, cap, records=records, line_oriented=line_oriented,
    )


# ---------------------------------------------------------------------------
# Streaming-specific: think-filter wrapper
# ---------------------------------------------------------------------------


def _handle_streaming_function_call(
    content: Any,
    pending_calls: dict[str, dict],
) -> None:
    """Accumulate a streaming *function_call* content into *pending_calls*.

    MAF may yield multiple partial function_call updates for the same
    call_id — the first carries the tool name, subsequent ones carry
    fragments of the JSON arguments string.
    """
    call_id = getattr(content, "call_id", None) or str(uuid.uuid4())
    tool_name = getattr(content, "name", None) or ""
    arguments = getattr(content, "arguments", None)

    if call_id not in pending_calls:
        pending_calls[call_id] = {"name": "", "args_str": ""}

    pending = pending_calls[call_id]

    # Update name if we got a real one
    if tool_name and tool_name != "unknown":
        pending["name"] = tool_name

    # Accumulate argument fragments
    if arguments is not None:
        if isinstance(arguments, str):
            pending["args_str"] = (pending["args_str"] or "") + arguments
        else:
            # Already a dict/list — store directly
            pending["args_str"] = arguments


def _resolve_tool_arguments(
    args_str: Any,
    output: Any,
) -> dict | None:
    """Try to parse accumulated streaming arguments into a dict.

    Returns the parsed arguments dict, or None if parsing fails.
    """
    if args_str is None:
        return None
    if isinstance(args_str, dict):
        return args_str
    if isinstance(args_str, str) and args_str.strip():
        try:
            parsed = json.loads(args_str)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return None


def _is_tool_error(output: Any) -> bool:
    """Detect whether a tool output indicates an error.

    MAF surfaces errors via separate content types, but DeepSeek's DSML
    format sometimes returns errors as plain output text.  This inspects
    the output content to infer whether the tool call actually succeeded.
    """
    if output is None:
        return False
    if isinstance(output, dict):
        # e.g. {"error": "Permission denied"} or {"exc_type": "..."}
        if "error" in output or "exc_type" in output:
            return True
        # ERPNext sometimes returns {"exc": "..."} in the message field
        if output.get("exc"):
            return True
        return False
    if isinstance(output, str):
        lower = output.strip().lower()
        if lower.startswith("error:") or lower.startswith("argument parsing failed"):
            return True
        return False
    return False


def _summarise_tool_result(output: Any) -> str:
    """Create a short human-readable summary of a tool result for SSE events.

    This only affects the event sent to the frontend; it does NOT limit
    what enters the agent context.  Context-level truncation for oversized
    results is handled by ``_truncate_tool_output`` (applied earlier in
    ``_resolve_tool_callables``).
    """
    if output is None:
        return "(no output)"
    text = str(output)
    if len(text) > 200:
        return text[:197] + "..."
    return text


# Issue #657 — the live-context marker must say *where* the cut is, not just
# how much was dropped, so the model can continue a large read with arithmetic
# instead of probing and grepping for the boundary.  The marker is a handful of
# numbers, so its own length is bounded by this constant (tests assert it).
TRUNCATION_MARKER_MAX_CHARS = 240

# Issue #672 — a line-oriented result is paged forward, not read once: the
# model continues at the offset the marker names.  Under a half/half split the
# tail kept at the end of every window is text the model already has, so a
# 176,825-char read delivered ~20,000 chars of duplicate tail per page (1.77x
# the source for that document).  A small tail keeps what Issue #657 added it
# for — the end of a report is visible on the first read — while leaving the
# first ~95 % of the budget contiguous, so a forward page advances instead of
# repeating.  Caps at or below the floor keep the historical half split.
TRUNCATION_TAIL_MIN_CHARS = 2_000
TRUNCATION_TAIL_RATIO = 0.05


def _truncation_split(text: str, max_chars: int) -> tuple[int, int]:
    """Return the 0-based ``(head_end, tail_start)`` cut points for a truncation.

    The head is kept from offset 0, the tail from ``tail_start`` to the end,
    and everything in between is replaced by a marker.  For line-oriented
    text both cut points are moved to line boundaries, so the kept slices
    contain whole lines and the line numbers in the marker are exact.  The
    character ranges the marker reports are derived from the returned
    indices, not from ``max_chars``, which is what makes reconstructing the
    original from them possible.

    Issue #672 — the tail gets a small, fixed share of the budget instead of
    half of it when the text is line-oriented (see
    ``TRUNCATION_TAIL_MIN_CHARS``): a forward page then carries new text
    rather than the tail the previous page already delivered.  Single-line
    payloads keep the half/half split, where the end of the blob is as
    informative as the start and paging by offset is not how they are read.
    """
    total = len(text)
    half = max(1, max_chars // 2)
    line_oriented = "\n" in text
    tail_chars = half
    if line_oriented:
        tail_chars = min(
            max(
                TRUNCATION_TAIL_MIN_CHARS,
                int(max_chars * TRUNCATION_TAIL_RATIO),
            ),
            half,
        )
    head_budget = max(1, max_chars - tail_chars)
    head_end = head_budget
    tail_start = total - tail_chars

    if line_oriented:
        newline = text.rfind("\n", 0, head_budget)
        if newline != -1:
            head_end = newline + 1
        # Advance the tail cut to the start of a line (just after a newline).
        while tail_start < total and text[tail_start - 1] != "\n":
            tail_start += 1

    # A one-line file, an all-newline tail, or a tiny cap can leave no tail
    # at all: fall back to the plain character split, which always leaves
    # half the text on each side for ``total > max_chars``.
    if tail_start >= total or tail_start <= head_end:
        head_end = half
        tail_start = total - half
    return head_end, tail_start


def _truncation_marker(text: str, head_end: int, tail_start: int) -> str:
    """Build the live-context marker naming both kept ranges and both cuts.

    Issue #657 — the previous marker (``[... N characters truncated ...]``)
    only said how much was lost.  A file read then had to be paged by probing
    for the boundary.  The replacement reports the total, both kept ranges,
    the first dropped character and (for line-oriented text) both lines, so
    the next call is arithmetic.  `head_end` and `tail_start` are 0-based;
    the numbers in the marker are 1-based character/line positions, matching
    how ``read_file_content`` numbers its lines.
    """
    total = len(text)
    dropped = tail_start - head_end
    parts = [
        f"{dropped:,} of {total:,} characters truncated",
        f"kept 1\u2013{head_end:,} and {tail_start + 1:,}\u2013{total:,}",
        f"continue at char {head_end + 1:,}",
        f"resume at char {tail_start + 1:,}",
    ]
    if "\n" in text:
        head_line = text.count("\n", 0, head_end) + 1
        tail_line = text.count("\n", 0, tail_start) + 1
        total_lines = text.count("\n") + (0 if text.endswith("\n") else 1)
        parts[2] += f" (line {head_line:,})"
        parts[3] += f" (line {tail_line:,})"
        parts.append(f"{total_lines:,} lines total")
    return "\n\n[... " + "; ".join(parts) + " ...]\n\n"


def _truncate_tool_output(
    output: Any,
    max_chars: int = TOOL_OUTPUT_CAP_FALLBACK,
) -> Any:
    """Truncate oversized tool outputs before they enter the agent context.

    For dict results (the common case), truncates each string value
    exceeding ``max_chars``.  For plain strings, truncates directly.
    Lists of MAF ``Content`` items (the shape MCP tools return, Issue #651)
    have each text item capped in place; non-text items pass through.
    Non-string values pass through unchanged.

    Truncation keeps the head and a tail of the text, replacing the middle
    with a marker naming the total length, both kept ranges and the exact
    continuation offsets (Issue #657).  This preserves important context from
    both the beginning (titles, headers, summaries) and end (financial
    figures, conclusions), and turns an oversized read into a paging prompt
    instead of a dead end.  Issue #672 — line-oriented text keeps a small
    tail and a contiguous head, so the next page advances through the
    document instead of re-delivering the tail the previous page already
    carried.
    """
    if isinstance(output, dict):
        result = {}
        for key, value in output.items():
            if isinstance(value, str) and len(value) > max_chars:
                head_end, tail_start = _truncation_split(value, max_chars)
                result[key] = (
                    value[:head_end]
                    + _truncation_marker(value, head_end, tail_start)
                    + value[tail_start:]
                )
            else:
                result[key] = value
        return result
    if isinstance(output, list):
        # Issue #651 — MCP call_tool returns list[Content]; capping the raw
        # string is what the old FunctionTool-only wrapper could never see.
        # Issue #654 — the text may itself be a JSON ``{"result": ...}``
        # envelope, so unwrap it before measuring or truncating.
        for item in output:
            text = getattr(item, "text", None)
            if getattr(item, "type", None) == "text" and isinstance(text, str):
                normalised = _unwrap_json_text_envelope(text)
                if len(normalised) > max_chars:
                    normalised = _truncate_tool_output(
                        normalised, max_chars=max_chars,
                    )
                if normalised != text:
                    try:
                        item.text = normalised
                    except (AttributeError, TypeError):
                        # Immutable content item: leave it for the next layer.
                        logger.debug("Could not normalise immutable Content item")
        return output
    if isinstance(output, str) and len(output) > max_chars:
        head_end, tail_start = _truncation_split(output, max_chars)
        return (
            output[:head_end]
            + _truncation_marker(output, head_end, tail_start)
            + output[tail_start:]
        )
    return output


def _exc_to_error_code(exc: Exception) -> str:
    """Map an exception to an SSE error code string."""
    name = type(exc).__name__.lower()
    msg = str(exc).lower()

    # Issue #681 — an oversized prompt is its own class of failure: the client
    # should compact/continue, not treat it as an internal or invalid-output
    # error.  Checked first so "maximum context length" can never fall through
    # to the generic mappings.
    if isinstance(exc, ContextWindowExceededError) or is_context_length_error(
        exc
    ):
        return "context_length_exceeded"
    if "timeout" in name or "timeout" in msg:
        return "model_timeout"
    if "auth" in name or "jwt" in name or "unauthorized" in msg:
        return "auth_error"
    if "tool" in name:
        return "tool_error"
    if "max" in name and "step" in name:
        return "max_steps_exceeded"
    if "invalid" in name or "output" in name or "parse" in name:
        return "invalid_output"
    return "internal_error"


# ---------------------------------------------------------------------------
# Follow-up questions generation (Phase 10+)
# ---------------------------------------------------------------------------


async def _generate_follow_up_questions(
    model: Model,
    system_prompt: str,
    user_message: str,
    assistant_response: str,
    temperature: float = 0.7,
) -> list[str]:
    """Generate 3 follow-up questions based on the conversation context.

    Creates a fresh non-thinking model client and makes a quick
    non-streaming call. Returns an empty list on failure.
    """
    prompt = (
        "Based on the conversation above, generate exactly 3 concise follow-up "
        "questions that the user might want to ask next. The questions should be "
        "relevant to the topic discussed and help the user explore further.\n\n"
        "Rules:\n"
        "- Return ONLY a JSON array of 3 strings, nothing else.\n"
        "- Each question should be a single sentence, no more than 100 characters.\n"
        "- Do not number the questions.\n"
        '- Example format: ["Question one?", "Question two?", "Question three?"]'
    )

    text = ""
    try:
        # Create a fresh client (non-thinking mode for simpler output)
        from ..models.base import get_chat_client

        fresh_client = get_chat_client(model, thinking_enabled=False)

        logger.info("Follow-up: created %s client", type(fresh_client).__name__)

        # Use MAF's standard get_response() instead of accessing .client
        from agent_framework import Message as MafMessage

        maf_messages = [
            MafMessage("system", [system_prompt]),
            MafMessage("user", [user_message]),
            MafMessage("assistant", [assistant_response]),
            MafMessage("user", [prompt]),
        ]
        response = await fresh_client.get_response(
            messages=maf_messages,
            options={"temperature": temperature, "max_tokens": 200},
        )
        text = response.messages[-1].text if response.messages else ""

        logger.info(
            "Follow-up raw response (first 200 chars): %s",
            (text or "")[:200],
        )

        # Parse the JSON array from the response
        text = (text or "").strip()
        # Remove markdown code fences if present
        if text.startswith("```"):
            lines = text.split("\n")
            text = "\n".join(lines[1:]) if len(lines) > 1 else text
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

        questions = json.loads(text)
        if isinstance(questions, list) and all(isinstance(q, str) for q in questions):
            logger.info(
                "Generated %d follow-up questions for session",
                len(questions[:3]),
            )
            return questions[:3]

    except (json.JSONDecodeError, Exception) as exc:
        logger.exception(
            "Failed to generate follow-up questions (type=%s): %s",
            type(exc).__name__,
            exc,
        )

    return []


async def _auto_tag_session(
    model: Model,
    system_prompt: str,
    user_message: str,
    assistant_response: str,
    session_id: str,
    tenant_id: str,
    temperature: float = 0.5,
) -> list[str]:
    """Generate 3–5 concise lowercase tags based on the conversation.

    Creates a fresh non-thinking model client and makes a quick
    non-streaming call. Returns a list of tag name strings (or []).
    Never raises — failures are logged and swallowed.
    """
    prompt = (
        "Based on the conversation above, generate 3-5 concise tags "
        "that describe the main topics, tools used, or domain areas.\n\n"
        "Rules:\n"
        "- Return ONLY a JSON array of strings, nothing else.\n"
        "- Each tag should be 1-3 words, lowercase, no special characters.\n"
        "- Tags should capture the essence: e.g. programming, invoices, data analysis.\n"
        '- Example format: ["invoice", "erpnext", "payment reconciliation"]'
    )

    try:
        from ..models.base import get_chat_client
        from agent_framework import Message as MafMessage

        fresh_client = get_chat_client(model, thinking_enabled=False)

        maf_messages = [
            MafMessage("system", [system_prompt]),
            MafMessage("user", [user_message]),
            MafMessage("assistant", [assistant_response]),
            MafMessage("user", [prompt]),
        ]
        response = await fresh_client.get_response(
            messages=maf_messages,
            options={"temperature": temperature, "max_tokens": 300},
        )
        text = response.messages[-1].text if response.messages else ""
        text = (text or "").strip()

        # Remove markdown code fences if present
        if text.startswith("```"):
            lines = text.split("\n")
            text = "\n".join(lines[1:]) if len(lines) > 1 else text
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()

        # Try standard JSON parse first
        try:
            tags = json.loads(text)
            if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
                cleaned = []
                seen = set()
                for t in tags:
                    t = t.strip().lower()
                    if t and t not in seen and len(t) <= 50:
                        cleaned.append(t)
                        seen.add(t)
                return cleaned[:5]
        except json.JSONDecodeError:
            pass

        # Fallback: try to salvage truncated JSON arrays
        # e.g. ["tag1", "tag2", "tag3 — missing closing bracket
        if not text.endswith("]") and "[" in text:
            # Append "]" if it looks like a truncated array
            text = text.rstrip().rstrip(",") + "]"

        tags = json.loads(text)
        if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
            cleaned = []
            seen = set()
            for t in tags:
                t = t.strip().lower()
                if t and t not in seen and len(t) <= 50:
                    cleaned.append(t)
                    seen.add(t)
            return cleaned[:5]

    except (json.JSONDecodeError, Exception) as exc:
        logger.warning("Failed to auto-tag session %s: %s", session_id, exc)

    return []


# =============================================================================
# Token-count helpers
# =============================================================================


# ---------------------------------------------------------------------------
# Phase 9 — Token extraction helper
# ---------------------------------------------------------------------------


def _extract_token_counts(result: Any) -> tuple[int, int, int]:
    """Best-effort extraction of token counts from a MAF response.

    Returns:
        A tuple of (tokens_in, tokens_out, cache_hit_tokens), defaulting to
        (0, 0, 0).  ``tokens_in`` is the provider-normalized total prompt
        (uncached + cache read + cache write) so it can be priced and summed
        across providers without double counting.
    """
    try:
        usage = getattr(result, "usage_details", None)
        if usage is None:
            # Some MAF versions attach usage_details inside a dict
            if isinstance(result, dict) and "usage_details" in result:
                usage = result["usage_details"]
        buckets = usage_buckets(usage)
        if buckets is not None:
            return (
                buckets["total_input"],
                buckets["output"],
                buckets["cache_read"],
            )
    except Exception:
        pass
    return 0, 0, 0
