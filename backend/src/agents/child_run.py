# =============================================================================
# PH Agent Hub — Delegated child-run identity and tree budget (Issue #757)
# =============================================================================
# Pure module: it imports nothing from ``runner`` or ``workspace_gate`` so both
# can use it without an import cycle (the same discipline as
# ``subagent_events``).
#
# One ``ChildRun`` record identifies a single delegated child — where it sits
# in the delegation tree (depth, persona ancestry) and the ids that the SSE
# events, persistence (Issue #758), per-child cancellation (Issue #759) and
# out-of-process child providers (Issue #760) all key on.
#
# Depth convention (fixed here, used everywhere):
#   * ``ChildRun.depth`` is the number of delegation hops from the root turn:
#     a direct child of the chat agent is depth 1, its own child depth 2, …
#   * ``SUBAGENT_MAX_DEPTH`` / a persona's ``max_depth`` is the largest hop
#     count a subtree may reach (1 = today's one-level behaviour).
#   * the ``depth`` field of the ``subagent_*`` SSE events is the *display*
#     depth — ``ChildRun.depth - 1`` — so a direct child keeps emitting 0 and
#     the UI badge only appears for grandchildren.
# =============================================================================

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field
from typing import Any

#: Provider name of the hub's own in-process MAF child (Issue #760 adds the
#: external providers on top of this default).
PROVIDER_HUB = "hub"

#: Fallback depth ceiling when ``SUBAGENT_MAX_DEPTH`` is missing or invalid.
DEFAULT_MAX_DEPTH = 1

#: Fallback cap on the number of child runs one tree may start.
DEFAULT_MAX_CHILD_RUNS = 8

#: Fallback cap on children of one tree running at the same time (Issue #759).
DEFAULT_MAX_CONCURRENT = 3


def new_child_id() -> str:
    """Return a fresh child-run id (32 hex characters)."""
    return uuid.uuid4().hex


@dataclass(frozen=True)
class ChildRun:
    """Identity of one delegated child run inside a delegation tree."""

    child_id: str
    #: MAF call id of the delegating tool call in the parent's stream — the
    #: key the transcript fold (``subagent_events``) already uses.
    parent_call_id: str
    #: ``child_id`` of the delegating child, or ``None`` for a direct child
    #: of the chat agent.
    parent_child_id: str | None
    #: Delegation hops from the root turn (a direct child is 1).
    depth: int
    #: Persona tool-row ids from the root down to and including this child's
    #: own persona — the cycle guard the child pool reads.
    ancestry: tuple[str, ...]
    persona_tool_id: str
    persona_name: str = ""
    provider: str = PROVIDER_HUB
    #: ``SUBAGENT_MAX_DEPTH``-capped ceiling this subtree may reach.
    max_depth: int = DEFAULT_MAX_DEPTH

    @property
    def display_depth(self) -> int:
        """Depth as the ``subagent_*`` SSE events report it (child = 0)."""
        return max(0, int(self.depth) - 1)

    def to_event_fields(self) -> dict[str, Any]:
        """Identity fields every ``subagent_*`` SSE payload carries."""
        return {
            "child_id": self.child_id,
            "parent_child_id": self.parent_child_id,
            "depth": self.display_depth,
        }


@dataclass
class TreeBudget:
    """Tree-wide guard shared **by reference** down a delegation tree.

    Nesting times fan-out is a multiplicative cost multiplier: every child
    bills the parent turn, so one counter guards the whole tree instead of
    each level.  ``max_child_runs == 0`` and ``max_input_tokens == 0`` both
    mean "no limit" (the defaults keep the pre-#757 behaviour).

    Issue #759 — the same object also bounds how many children of the tree may
    run **at the same time**: :attr:`max_concurrent` slots are handed out by
    :meth:`concurrency_slot`, which queues a caller above the limit instead of
    refusing it.  Because the budget is shared by reference from the root run,
    a nested child competes for the same slots as its siblings.
    """

    max_child_runs: int = 0
    max_input_tokens: int = 0
    max_concurrent: int = 0
    child_runs: int = 0
    input_tokens: int = 0
    #: Number of children currently holding a concurrency slot.
    active_children: int = 0
    _semaphore: Any = field(default=None, repr=False, compare=False)

    def _slot_limit(self) -> int:
        """The effective concurrent-child limit (0 means unlimited)."""
        if self.max_concurrent and self.max_concurrent > 0:
            return int(self.max_concurrent)
        return 0

    def _get_semaphore(self):
        """Lazily build the concurrency semaphore.

        Built on first use, never in ``__post_init__``: a ``Semaphore`` binds
        to the running event loop, and a ``TreeBudget`` may be constructed
        (or settings-read) outside one.
        """
        limit = self._slot_limit()
        if limit <= 0:
            return None
        if self._semaphore is None:
            import asyncio

            self._semaphore = asyncio.Semaphore(limit)
        return self._semaphore

    @contextlib.asynccontextmanager
    async def concurrency_slot(self):
        """Hold one concurrent-child slot for the duration of a child run.

        A caller above ``max_concurrent`` waits for a sibling to finish rather
        than failing: a fan-out of five against a limit of three runs three at
        a time.  ``max_concurrent == 0`` means no bound — the context manager
        still counts :attr:`active_children` so tests can observe the overlap.
        """
        sem = self._get_semaphore()
        if sem is None:
            self.active_children += 1
            try:
                yield True
            finally:
                self.active_children = max(0, self.active_children - 1)
            return
        async with sem:
            self.active_children += 1
            try:
                yield True
            finally:
                self.active_children = max(0, self.active_children - 1)

    def refusal_reason(self) -> str | None:
        """Why another child must not start, or ``None`` when it may."""
        if self.max_child_runs and self.child_runs >= self.max_child_runs:
            return "child_runs"
        if self.max_input_tokens and self.input_tokens >= self.max_input_tokens:
            return "input_tokens"
        return None

    def try_start_child(self) -> bool:
        """Reserve one child run, or return ``False`` when the tree is spent."""
        if self.refusal_reason() is not None:
            return False
        self.child_runs += 1
        return True

    def add_input_tokens(self, tokens: Any) -> None:
        """Count *tokens* of child input usage against the tree."""
        try:
            value = int(tokens or 0)
        except (TypeError, ValueError):
            return
        if value > 0:
            self.input_tokens += value

    def to_dict(self) -> dict[str, int]:
        return {
            "max_child_runs": self.max_child_runs,
            "max_input_tokens": self.max_input_tokens,
            "max_concurrent": self.max_concurrent,
            "child_runs": self.child_runs,
            "input_tokens": self.input_tokens,
            "active_children": self.active_children,
        }


def _coerce_int(value: Any) -> int | None:
    """Return *value* as ``int`` when it is a real integer (not a bool)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def global_max_depth(settings_obj: Any = None) -> int:
    """Return ``SUBAGENT_MAX_DEPTH`` from *settings_obj* (default 1).

    ``0`` is valid and disables delegation entirely; a missing or malformed
    value falls back to :data:`DEFAULT_MAX_DEPTH`.
    """
    raw = _coerce_int(getattr(settings_obj, "SUBAGENT_MAX_DEPTH", None))
    if raw is None or raw < 0:
        return DEFAULT_MAX_DEPTH
    return raw


def resolve_max_depth(config: Any, settings_obj: Any = None) -> int:
    """Return the depth ceiling a persona's subtree may reach.

    A persona's own ``max_depth`` can only tighten the global
    ``SUBAGENT_MAX_DEPTH`` — never widen it (the ``max_steps`` pattern).  An
    absent, malformed or out-of-range persona value falls back to the global
    ceiling.
    """
    ceiling = global_max_depth(settings_obj)
    raw = config.get("max_depth") if isinstance(config, dict) else None
    value = _coerce_int(raw)
    if value is None or value < 1:
        return ceiling
    return min(value, ceiling)


def may_delegate(depth: Any, max_depth: Any) -> bool:
    """Whether an agent at *depth* may start another delegated child.

    *depth* is the caller's ``WorkspaceRunContext.delegation_depth`` (0 at the
    root turn) and *max_depth* the subtree ceiling; an agent may delegate when
    it has not yet used the whole budget.
    """
    current = _coerce_int(depth)
    ceiling = _coerce_int(max_depth)
    if current is None or ceiling is None:
        return False
    return current < ceiling


def tree_budget_from_settings(settings_obj: Any = None) -> TreeBudget:
    """Build the root ``TreeBudget`` from the global settings."""
    max_runs = _coerce_int(
        getattr(settings_obj, "SUBAGENT_MAX_CHILD_RUNS", None)
    )
    if max_runs is None or max_runs < 0:
        max_runs = DEFAULT_MAX_CHILD_RUNS
    max_tokens = _coerce_int(
        getattr(settings_obj, "SUBAGENT_TREE_MAX_INPUT_TOKENS", None)
    )
    if max_tokens is None or max_tokens < 0:
        max_tokens = 0
    # Issue #759 — concurrent children in one tree (0 = unlimited).
    max_concurrent = _coerce_int(
        getattr(settings_obj, "SUBAGENT_MAX_CONCURRENT", None)
    )
    if max_concurrent is None or max_concurrent < 0:
        max_concurrent = DEFAULT_MAX_CONCURRENT
    return TreeBudget(
        max_child_runs=max_runs,
        max_input_tokens=max_tokens,
        max_concurrent=max_concurrent,
    )
