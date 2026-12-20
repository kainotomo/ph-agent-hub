# =============================================================================
# PH Agent Hub — Subagent Run Service (Issue #758)
# =============================================================================
# Persistence for continuable sub-agents: the child's identity row, its bounded
# transcript, status and usage.  Every writer commits on its own, so a caller
# that is mid-agent-run (the parent request session is live inside
# ``agent.run()``) can use a short-lived session without touching it.
# =============================================================================

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.orm.subagent_runs import SubagentRun

logger = logging.getLogger(__name__)

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_INTERRUPTED = "interrupted"

#: Issue #777 — statuses a child never reports from again.  A control tool must
#: not rewrite one of these (the recorded outcome of a finished run is final).
TERMINAL_STATUSES = frozenset(
    {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED, STATUS_INTERRUPTED}
)


def is_terminal(status: Any) -> bool:
    """Return whether *status* is a terminal child-run status (Issue #777)."""

    return str(status or "").strip().lower() in TERMINAL_STATUSES

#: Cap on the transcript entries kept per child (the newest survive).
TRANSCRIPT_MAX_ENTRIES = 60
#: Cap on the text of one transcript entry.
TRANSCRIPT_MAX_CHARS = 4000

#: Transcript entry roles.
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


# ---------------------------------------------------------------------------
# Pure helpers (unit-testable without a database)
# ---------------------------------------------------------------------------


def clip_transcript(entries: Any) -> list[dict]:
    """Return a bounded, JSON-safe copy of *entries* (Issue #758).

    Only the documented keys survive (``role``, ``text``, ``name``), each
    ``text`` is clipped to :data:`TRANSCRIPT_MAX_CHARS` and only the newest
    :data:`TRANSCRIPT_MAX_ENTRIES` entries are kept, so a long child run can
    never grow the row without bound.
    """
    if not isinstance(entries, list):
        return []
    out: list[dict] = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").strip()
        if role not in (ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL):
            continue
        text = raw.get("text")
        text = "" if text is None else str(text)
        if len(text) > TRANSCRIPT_MAX_CHARS:
            text = text[:TRANSCRIPT_MAX_CHARS]
        entry: dict[str, Any] = {"role": role, "text": text}
        name = raw.get("name")
        if role == ROLE_TOOL and name:
            entry["name"] = str(name)[:128]
        out.append(entry)
    if len(out) > TRANSCRIPT_MAX_ENTRIES:
        out = out[-TRANSCRIPT_MAX_ENTRIES:]
    return out


def transcript_to_text(entries: Any) -> str:
    """Render a persisted transcript as the context block a follow-up sees.

    Returns ``""`` when there is nothing to replay.  The rendering is plain
    text, matching how the parent chat replays its own history: the child does
    not need a balanced MAF message list because it is a fresh ``Agent`` with a
    seeded system prompt, not a resumed thread.
    """
    lines: list[str] = []
    for entry in clip_transcript(entries):
        role = entry["role"]
        if role == ROLE_USER:
            lines.append(f"User: {entry['text']}")
        elif role == ROLE_ASSISTANT:
            lines.append(f"Assistant: {entry['text']}")
        else:
            name = entry.get("name") or "tool"
            lines.append(f"Tool {name}: {entry['text']}")
    if not lines:
        return ""
    return "\n\n".join(lines)


def new_run_id() -> str:
    """Return a fresh child-run id (32 hex characters)."""
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def build_run(
    *,
    child_id: str,
    tenant_id: str,
    user_id: str,
    session_id: str,
    run_id: str | None,
    parent_call_id: str,
    parent_child_id: str | None,
    persona_tool_id: str,
    persona_name: str,
    depth: int,
    ancestry: tuple[str, ...] | list[str] | None = None,
    provider: str = "hub",
    model_role: str = "",
    model_name: str = "",
    tools: list[str] | None = None,
) -> SubagentRun:
    """Build the ORM row for a child that is about to start."""
    return SubagentRun(
        id=child_id,
        tenant_id=tenant_id,
        user_id=user_id or "",
        session_id=session_id,
        run_id=run_id or None,
        parent_call_id=parent_call_id or "",
        parent_child_id=parent_child_id or None,
        persona_tool_id=persona_tool_id or "",
        persona_name=persona_name or "",
        depth=int(depth or 1),
        ancestry=list(ancestry or []),
        provider=provider or "hub",
        model_role=model_role or "",
        model_name=model_name or "",
        status=STATUS_RUNNING,
        transcript=[],
        tools=list(tools or []),
        tokens_in=0,
        tokens_out=0,
        steps=0,
    )


async def create_run(db: AsyncSession, run: SubagentRun) -> SubagentRun:
    """Persist a new child row and commit."""
    db.add(run)
    await db.commit()
    return run


async def mark_running(db: AsyncSession, child_id: str) -> bool:
    """Flip an existing child row back to ``running`` for a follow-up turn."""
    row = await db.get(SubagentRun, child_id)
    if row is None:
        return False
    row.status = STATUS_RUNNING
    row.error = None
    row.finished_at = None
    await db.commit()
    return True


async def finish_run(
    db: AsyncSession,
    child_id: str,
    *,
    status: str,
    error: str | None = None,
    transcript: Any = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    steps: int = 0,
) -> bool:
    """Record the terminal state of a child run and commit."""
    row = await db.get(SubagentRun, child_id)
    if row is None:
        return False
    entries = clip_transcript(transcript)
    if entries:
        row.transcript = entries
    row.status = status
    row.error = (error or None) and str(error)[:2000]
    row.tokens_in = int(row.tokens_in or 0) + int(tokens_in or 0)
    row.tokens_out = int(row.tokens_out or 0) + int(tokens_out or 0)
    row.steps = int(row.steps or 0) + int(steps or 0)
    row.finished_at = datetime.now(timezone.utc)
    await db.commit()
    return True


async def get_run(
    db: AsyncSession, tenant_id: str, session_id: str, child_id: str
) -> SubagentRun | None:
    """Return the child row for *child_id* owned by this tenant and session.

    Authority is the owning parent session: an id from another session or
    another tenant is not found, so a caller can neither read nor continue it.
    """
    if not child_id:
        return None
    result = await db.execute(
        select(SubagentRun).where(
            SubagentRun.id == child_id,
            SubagentRun.tenant_id == tenant_id,
            SubagentRun.session_id == session_id,
        )
    )
    return result.scalar_one_or_none()


async def list_runs(
    db: AsyncSession, tenant_id: str, session_id: str, limit: int = 20
) -> list[SubagentRun]:
    """Return this session's child rows, newest activity first."""
    result = await db.execute(
        select(SubagentRun)
        .where(
            SubagentRun.tenant_id == tenant_id,
            SubagentRun.session_id == session_id,
        )
        .order_by(SubagentRun.updated_at.desc(), SubagentRun.created_at.desc())
        .limit(max(1, int(limit or 20)))
    )
    return list(result.scalars().all())


async def delete_for_session(db: AsyncSession, session_id: str) -> int:
    """Remove every child row of a deleted session (mirrors the approvals sweep)."""
    result = await db.execute(
        delete(SubagentRun).where(SubagentRun.session_id == session_id)
    )
    await db.commit()
    return int(getattr(result, "rowcount", 0) or 0)


def describe_run(row: Any) -> dict:
    """Return the model-facing summary of one child row."""
    transcript = row.transcript if isinstance(row.transcript, list) else []
    return {
        "child_id": row.id,
        "name": row.persona_name or "",
        "status": row.status or "",
        "depth": int(row.depth or 0),
        "model_role": row.model_role or "",
        # Issue #760 — which provider ran the child ("hub" = in-process, the
        # only provider whose child can be continued with send_to_subagent).
        "provider": str(getattr(row, "provider", None) or "hub"),
        "tokens": int(row.tokens_in or 0) + int(row.tokens_out or 0),
        "steps": int(row.steps or 0),
        "last_message": _last_text(transcript),
    }


def _last_text(transcript: list) -> str:
    for entry in reversed(transcript):
        if isinstance(entry, dict) and entry.get("text"):
            text = str(entry["text"]).strip()
            if text:
                return text[:200]
    return ""


def dumps(value: Any) -> str:
    """``json.dumps`` with the module's default tolerance for odd payloads."""
    try:
        return json.dumps(value, default=str)
    except Exception:  # pragma: no cover - defensive
        return "{}"
