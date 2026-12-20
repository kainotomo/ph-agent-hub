# =============================================================================
# PH Agent Hub — Sub-agent control tools (Issue #758)
# =============================================================================
# The model-facing side of continuable sub-agents.  Three tools are added to a
# session's pool next to the ``delegate_to_*`` personas:
#
#   ``send_to_subagent(child_id, message)`` — continue a child's conversation
#   ``interrupt_subagent(child_id)``        — stop one child (per-child flag)
#   ``list_subagents()``                    — list this session's children
#
# Authority is the owning parent session: a child id from another session or
# another tenant is refused (``unknown_child``) and never loaded, because the
# lookup is scoped by tenant + session in ``subagent_run_service.get_run``.
# =============================================================================

from __future__ import annotations

import json
import logging
from typing import Any

from agent_framework import FunctionInvocationContext, FunctionTool

from ..core.config import settings
from ..db.orm.tools import Tool

logger = logging.getLogger(__name__)

_TOOL_SEND = "send_to_subagent"
_TOOL_INTERRUPT = "interrupt_subagent"
_TOOL_LIST = "list_subagents"

_SEND_SCHEMA = {
    "type": "object",
    "properties": {
        "child_id": {
            "type": "string",
            "description": (
                "The child id reported when the sub-agent finished (the "
                "``child_id`` trailer on a delegate result, or the id from "
                "``list_subagents``)."
            ),
        },
        "message": {
            "type": "string",
            "description": "The follow-up message for the same sub-agent.",
        },
    },
    "required": ["child_id", "message"],
    "additionalProperties": False,
}

_INTERRUPT_SCHEMA = {
    "type": "object",
    "properties": {
        "child_id": {
            "type": "string",
            "description": "The child id to stop.",
        },
    },
    "required": ["child_id"],
    "additionalProperties": False,
}

_LIST_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _error(reason: str, message: str, child_id: str = "") -> str:
    """Render a named refusal the parent model can act on."""
    return json.dumps(
        {
            "error": message,
            "reason": reason,
            "child_id": child_id,
            "guidance": _GUIDANCE.get(reason, _GUIDANCE["control_error"]),
        }
    )


_GUIDANCE = {
    "unknown_child": (
        "No sub-agent with that id exists in this session. Use the child_id "
        "from a delegate result or from list_subagents."
    ),
    "child_busy": (
        "That sub-agent is still running. Wait for it to finish (or call "
        "interrupt_subagent) before sending it another message."
    ),
    "child_not_running": (
        "That sub-agent is not running, so there is nothing to stop; its "
        "recorded status is kept. Use list_subagents to check, or "
        "send_to_subagent to continue it."
    ),
    "persona_missing": (
        "The persona that ran this sub-agent no longer exists, so it cannot be "
        "continued. Delegate the work again to an active persona."
    ),
    "provider_not_continuable": (
        "That sub-agent ran on an external provider (Issue #760), which "
        "executes once and keeps no conversation the hub can continue. "
        "Delegate the work again instead."
    ),
    "control_error": "The sub-agent control call failed; see the error field.",
}


def build_subagent_control_tools(
    *,
    pool: list,
    tenant_id: str,
    session_id: str,
    session_data: dict | None = None,
    parent_temperature: float | None = None,
) -> list:
    """Build the three sub-agent control tools for one session (Issue #758).

    *pool* must be the session's resolved tool pool **without** any delegate
    tool: a continued child receives the same filtered copy a fresh child
    would (``_build_child_pool``), so continuing a child can never widen its
    capabilities.
    """
    temperature = (
        float(parent_temperature)
        if parent_temperature is not None
        else float((session_data or {}).get("temperature") or 0.7)
    )

    # ------------------------------------------------------------------
    # send_to_subagent
    # ------------------------------------------------------------------

    async def _send_to_subagent(
        ctx: FunctionInvocationContext, child_id: str, message: str
    ) -> str:
        """Continue a delegated sub-agent with a follow-up message."""
        from ..agents import workspace_gate
        from ..agents.child_run import ChildRun, resolve_max_depth
        from ..db.base import AsyncSessionLocal
        from ..services import subagent_run_service as run_svc
        from . import subagent as subagent_mod

        parent_call_id = str((ctx.metadata or {}).get("call_id") or "")
        try:
            async with AsyncSessionLocal() as ctl_db:
                row = await run_svc.get_run(ctl_db, tenant_id, session_id, child_id)
                if row is None:
                    return _error(
                        "unknown_child",
                        f"No sub-agent '{child_id}' in this session.",
                        child_id,
                    )
                if row.status == run_svc.STATUS_RUNNING:
                    return _error(
                        "child_busy",
                        f"Sub-agent '{child_id}' is still running.",
                        child_id,
                    )
                tool_row = await ctl_db.get(Tool, row.persona_tool_id)
                if tool_row is None:
                    return _error(
                        "persona_missing",
                        f"The persona for sub-agent '{child_id}' is gone.",
                        child_id,
                    )
                transcript = list(row.transcript or [])
                ancestry = tuple(row.ancestry or ())
                depth = int(row.depth or 1)
                persona_name = row.persona_name or getattr(tool_row, "name", "")
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("send_to_subagent lookup failed", exc_info=True)
            return _error("control_error", f"Sub-agent lookup failed: {exc}", child_id)

        config = dict(getattr(tool_row, "config", None) or {})
        # Issue #760 — an external provider executes once and keeps no
        # conversation the hub can continue, so a child that ran there is
        # refused instead of silently re-running on the in-process provider.
        from ..agents.subagent_providers import PROVIDER_HUB, normalise_provider

        run_provider = normalise_provider(
            getattr(row, "provider", None) or config.get("provider")
        )
        if run_provider != PROVIDER_HUB:
            return _error(
                "provider_not_continuable",
                f"Sub-agent '{child_id}' ran on the '{run_provider}' provider, "
                "which executes once and cannot be continued. Delegate the "
                "work again instead.",
                child_id,
            )
        grant = workspace_gate.resolve_child_grant_for_context(
            config.get("workspace_grant") or workspace_gate.DEFAULT_SUBAGENT_GRANT
        )
        selection = subagent_mod._build_child_pool(
            pool, config.get("tool_deny"), grant
        )
        ceiling = resolve_max_depth(config, settings)
        parent_ctx = workspace_gate.current_context()
        if parent_ctx is not None:
            ceiling = min(ceiling, int(parent_ctx.max_depth))

        child = ChildRun(
            child_id=child_id,
            parent_call_id=parent_call_id,
            parent_child_id=getattr(row, "parent_child_id", None),
            depth=depth,
            ancestry=ancestry,
            persona_tool_id=getattr(tool_row, "id", ""),
            persona_name=persona_name,
            max_depth=ceiling,
        )
        partial: list[str] = []
        bus = subagent_mod.get_bus(session_id)
        try:
            text, usage = await subagent_mod._run_child(
                tool=tool_row,
                delegate_name=_TOOL_SEND,
                config=config,
                task=message,
                child_pool=selection.tools,
                omitted=selection.omitted,
                session_id=session_id,
                tenant_id=tenant_id,
                session_data=session_data,
                parent_call_id=parent_call_id,
                bus=bus,
                parent_temperature=temperature,
                grant=grant,
                approval_withheld=selection.approval_withheld,
                partial_sink=partial,
                child=child,
                max_depth=ceiling,
                transcript_prefix=transcript,
                resume=True,
            )
        except Exception as exc:
            logger.warning(
                "send_to_subagent '%s' failed: %s", child_id, exc, exc_info=True
            )
            return _error(
                "control_error", f"Sub-agent failed: {exc}", child_id
            )
        if bus is not None and isinstance(usage, dict):
            bus.add_usage(usage.get("tokens_in"), usage.get("tokens_out"))
        return text or ""

    send_tool = FunctionTool(
        name=_TOOL_SEND,
        description=(
            "Send a follow-up message to a sub-agent that already ran in this "
            "conversation and return its new answer. The sub-agent keeps its "
            "earlier transcript, tool set and workspace access. Use the "
            "child_id reported with the sub-agent's answer."
        ),
        func=_send_to_subagent,
        input_model=_SEND_SCHEMA,
        approval_mode="never_require",
    )

    # ------------------------------------------------------------------
    # interrupt_subagent
    # ------------------------------------------------------------------

    async def _interrupt_subagent(
        ctx: FunctionInvocationContext, child_id: str
    ) -> str:
        """Ask one running sub-agent to stop, keeping its transcript."""
        from ..core.redis import set_subagent_cancel
        from ..db.base import AsyncSessionLocal
        from ..services import subagent_run_service as run_svc

        try:
            async with AsyncSessionLocal() as ctl_db:
                row = await run_svc.get_run(ctl_db, tenant_id, session_id, child_id)
                if row is None:
                    return _error(
                        "unknown_child",
                        f"No sub-agent '{child_id}' in this session.",
                        child_id,
                    )
                # Issue #777 — a finished child can never be stopped, and its
                # recorded outcome is final: refuse a terminal run instead of
                # overwriting it, and never leave a stale cancel flag that
                # would kill the next send_to_subagent.
                status = str(row.status or "").strip().lower()
                if status == run_svc.STATUS_INTERRUPTED:
                    # Idempotent: already interrupted, nothing to write.
                    return json.dumps(
                        {
                            "child_id": child_id,
                            "status": "interrupted",
                            "message": (
                                "The sub-agent was already interrupted; its "
                                "transcript is kept and it can be continued "
                                "later."
                            ),
                        }
                    )
                if status != run_svc.STATUS_RUNNING:
                    return _error(
                        "child_not_running",
                        (
                            f"Sub-agent '{child_id}' is not running "
                            f"(status: {status or 'unknown'}); nothing to stop."
                        ),
                        child_id,
                    )
                # Set the flag first: if Redis refuses, the row stays `running`
                # instead of claiming an interrupt the child will never see.
                try:
                    await set_subagent_cancel(child_id)
                except Exception:
                    logger.warning("interrupt flag could not be set", exc_info=True)
                    return _error(
                        "control_error",
                        "The interrupt flag could not be stored.",
                        child_id,
                    )
                row.status = run_svc.STATUS_INTERRUPTED
                await ctl_db.commit()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("interrupt_subagent lookup failed", exc_info=True)
            return _error("control_error", f"Sub-agent lookup failed: {exc}", child_id)

        return json.dumps(
            {
                "child_id": child_id,
                "status": "interrupted",
                "message": (
                    "The sub-agent will stop at its next step; its transcript "
                    "is kept and it can be continued later."
                ),
            }
        )

    interrupt_tool = FunctionTool(
        name=_TOOL_INTERRUPT,
        description=(
            "Stop one running sub-agent without cancelling the whole "
            "conversation. Its transcript is kept, so it can be continued "
            "later with send_to_subagent. A sub-agent that already finished "
            "is refused with child_not_running and keeps its recorded status."
        ),
        func=_interrupt_subagent,
        input_model=_INTERRUPT_SCHEMA,
        approval_mode="never_require",
    )

    # ------------------------------------------------------------------
    # list_subagents
    # ------------------------------------------------------------------

    async def _list_subagents(ctx: FunctionInvocationContext) -> str:
        """List the sub-agents this conversation has delegated to."""
        from ..db.base import AsyncSessionLocal
        from ..services import subagent_run_service as run_svc

        try:
            async with AsyncSessionLocal() as ctl_db:
                rows = await run_svc.list_runs(ctl_db, tenant_id, session_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("list_subagents failed", exc_info=True)
            return _error("control_error", f"Sub-agent listing failed: {exc}")
        return json.dumps(
            {"subagents": [run_svc.describe_run(row) for row in rows]}
        )

    list_tool = FunctionTool(
        name=_TOOL_LIST,
        description=(
            "List the sub-agents this conversation has delegated to, with each "
            "child id, persona, status, depth and last message."
        ),
        func=_list_subagents,
        input_model=_LIST_SCHEMA,
        approval_mode="never_require",
    )

    for tool_obj, marker in (
        (send_tool, "send"),
        (interrupt_tool, "interrupt"),
        (list_tool, "list"),
    ):
        tool_obj._subagent_control = marker
    # Issue #758 — the runner's output-cap wrapper extends the invocation
    # timeout for ``send_to_subagent`` like a delegate tool, because it runs a
    # whole child inside one call.
    send_tool._subagent_timeout_s = int(settings.SUBAGENT_TIMEOUT)
    return [send_tool, interrupt_tool, list_tool]
