# =============================================================================
# PH Agent Hub — Async Redis Client (JTI Denylist)
# =============================================================================
# Single-module rule: ONLY this file imports `redis.asyncio`.
# =============================================================================

import asyncio

import redis.asyncio as aioredis

from .config import settings

# ---------------------------------------------------------------------------
# Lazy singleton Redis connection
# ---------------------------------------------------------------------------
_redis: aioredis.Redis | None = None
_redis_lock: asyncio.Lock | None = None


async def get_redis() -> aioredis.Redis:
    """Return a connected async Redis client (lazy singleton)."""
    global _redis, _redis_lock
    if _redis_lock is None:
        _redis_lock = asyncio.Lock()
    async with _redis_lock:
        if _redis is None:
            _redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        return _redis


# ---------------------------------------------------------------------------
# Denylist helpers — JTI revocation for refresh tokens
# ---------------------------------------------------------------------------
DENYLIST_PREFIX = "jti_denylist:"


async def add_to_denylist(jti: str, ttl_seconds: int) -> None:
    """Add a JWT JTI to the Redis denylist with an absolute TTL."""
    r = await get_redis()
    await r.setex(f"{DENYLIST_PREFIX}{jti}", ttl_seconds, "1")


async def is_denylisted(jti: str) -> bool:
    """Check whether a JTI is present in the Redis denylist."""
    r = await get_redis()
    return await r.exists(f"{DENYLIST_PREFIX}{jti}") > 0


# ---------------------------------------------------------------------------
# Temporary session helpers — Redis-backed session storage
# ---------------------------------------------------------------------------
TEMP_SESSION_PREFIX = "session:tmp:"


async def store_temp_session(
    session_id: str, data: dict, ttl: int | None = None
) -> None:
    """Store a temporary session JSON blob in Redis.

    Args:
        session_id: The session UUID.
        data: JSON-serialisable dict of session fields.
        ttl: TTL in seconds (defaults to settings.TEMPORARY_SESSION_TTL_SECONDS).
    """
    import json

    r = await get_redis()
    key = f"{TEMP_SESSION_PREFIX}{session_id}"
    ttl = ttl if ttl is not None else settings.TEMPORARY_SESSION_TTL_SECONDS
    await r.setex(key, ttl, json.dumps(data))


async def get_temp_session(session_id: str) -> dict | None:
    """Retrieve a temporary session JSON blob from Redis.

    Returns None if the key does not exist.
    """
    import json

    r = await get_redis()
    key = f"{TEMP_SESSION_PREFIX}{session_id}"
    raw = await r.get(key)
    if raw is None:
        return None
    return json.loads(raw)


async def delete_temp_session(session_id: str) -> None:
    """Delete a temporary session and its messages from Redis."""
    r = await get_redis()
    key = f"{TEMP_SESSION_PREFIX}{session_id}"
    msg_key = f"{TEMP_SESSION_PREFIX}{session_id}:messages"
    await r.delete(key, msg_key)


async def append_temp_message(session_id: str, msg: dict) -> None:
    """Append a message dict to the temporary session's message list.

    Messages are stored as a JSON list at ``session:tmp:{id}:messages``.
    The session TTL is refreshed on each append.
    """
    import json

    r = await get_redis()
    msg_key = f"{TEMP_SESSION_PREFIX}{session_id}:messages"
    session_key = f"{TEMP_SESSION_PREFIX}{session_id}"

    # Atomically append and refresh TTL
    pipe = r.pipeline()
    pipe.get(msg_key)
    pipe.ttl(session_key)
    existing_raw, ttl = await pipe.execute()

    messages: list[dict] = json.loads(existing_raw) if existing_raw else []
    messages.append(msg)

    ttl = ttl if ttl and ttl > 0 else settings.TEMPORARY_SESSION_TTL_SECONDS
    pipe2 = r.pipeline()
    pipe2.setex(msg_key, ttl, json.dumps(messages))
    # Refresh the session blob TTL too so it doesn't expire before messages
    pipe2.expire(session_key, ttl)
    await pipe2.execute()


async def get_temp_messages(session_id: str) -> list[dict]:
    """Retrieve all messages for a temporary session.

    Returns an empty list if no messages exist.
    """
    import json

    r = await get_redis()
    msg_key = f"{TEMP_SESSION_PREFIX}{session_id}:messages"
    raw = await r.get(msg_key)
    if raw is None:
        return []
    return json.loads(raw)


async def replace_temp_messages(session_id: str, messages: list[dict]) -> None:
    """Replace a temporary session's whole message list in one write.

    Issue #681 — a summary commit must set the ``summarized`` flags and append
    the summary row together.  The old two-write sequence could persist the
    flags without the summary (or the reverse) when the process died between
    them.  The session TTL is reused so a rewrite cannot shorten it.
    """
    import json

    r = await get_redis()
    msg_key = f"{TEMP_SESSION_PREFIX}{session_id}:messages"
    session_key = f"{TEMP_SESSION_PREFIX}{session_id}"

    ttl = await r.ttl(session_key)
    ttl = ttl if ttl and ttl > 0 else settings.TEMPORARY_SESSION_TTL_SECONDS
    pipe = r.pipeline()
    pipe.setex(msg_key, ttl, json.dumps(messages))
    # Keep the session blob alive at least as long as its messages.
    pipe.expire(session_key, ttl)
    await pipe.execute()


# ---------------------------------------------------------------------------
# Stream cancellation helpers — used by the SSE streaming endpoint to
# signal an in-progress agent run that it should abort.
#
# Issue #604: the stored value is the targeted ``run_id`` (or ``"1"`` for
# legacy callers that only address the session).  Runs are serialized per
# session, so a session-scoped flag is equivalent to a run-scoped flag; the
# value lets an older run avoid clearing a newer run's cancellation.
# ---------------------------------------------------------------------------
STREAM_CANCEL_PREFIX = "stream:cancel:"


async def set_stream_cancel(
    session_id: str,
    ttl: int = 60,
    run_id: str | None = None,
) -> None:
    """Set a stream cancellation flag for *session_id*.

    The flag auto-expires after *ttl* seconds to prevent stale keys.
    """
    r = await get_redis()
    await r.setex(f"{STREAM_CANCEL_PREFIX}{session_id}", ttl, run_id or "1")


async def get_stream_cancel_run(session_id: str) -> str | None:
    """Return the ``run_id`` stored in the cancellation flag, if any."""
    r = await get_redis()
    return await r.get(f"{STREAM_CANCEL_PREFIX}{session_id}")


async def check_stream_cancel(session_id: str) -> bool:
    """Return True if a cancellation has been requested for *session_id*."""
    r = await get_redis()
    return await r.exists(f"{STREAM_CANCEL_PREFIX}{session_id}") > 0


async def clear_stream_cancel(
    session_id: str,
    run_id: str | None = None,
) -> None:
    """Remove the stream cancellation flag for *session_id*.

    When *run_id* is given, the flag is only cleared if it still belongs
    to that run (compare-and-delete via Lua).
    """
    r = await get_redis()
    key = f"{STREAM_CANCEL_PREFIX}{session_id}"
    if run_id is None:
        await r.delete(key)
        return

    script = (
        "if redis.call('GET', KEYS[1]) == ARGV[1] then "
        "return redis.call('DEL', KEYS[1]) end return 0"
    )
    # ``eval`` is async but returning the coroutine keeps this helper
    # cheap; awaiting it inline is clearer.
    await r.eval(script, 1, key, run_id)


# ---------------------------------------------------------------------------
# Per-child cancellation (Issue #758)
# ---------------------------------------------------------------------------
SUBAGENT_CANCEL_PREFIX = "subagent:cancel:"


async def set_subagent_cancel(child_id: str, ttl: int = 3600) -> None:
    """Ask one delegated child to stop (``interrupt_subagent``).

    The flag is keyed by the child id rather than the session, so one child of
    a fan-out can be interrupted without cancelling its parent or siblings.
    It auto-expires so a stale flag can never stop a later follow-up turn.
    """
    r = await get_redis()
    await r.setex(f"{SUBAGENT_CANCEL_PREFIX}{child_id}", ttl, "1")


async def check_subagent_cancel(child_id: str) -> bool:
    """Return True when an interrupt has been requested for *child_id*."""
    r = await get_redis()
    return await r.exists(f"{SUBAGENT_CANCEL_PREFIX}{child_id}") > 0


async def clear_subagent_cancel(child_id: str) -> None:
    """Remove the interrupt flag for *child_id* (the child stopped)."""
    r = await get_redis()
    await r.delete(f"{SUBAGENT_CANCEL_PREFIX}{child_id}")


async def consume_subagent_cancel(child_id: str) -> bool:
    """Return True and remove the flag when an interrupt was requested (#777).

    The flag is single-use for the run it stops: observing it consumes it, so
    a later ``send_to_subagent`` on the same child starts with a clean slate
    instead of dying on its first step.  Uses ``GETDEL`` when the client
    offers it, otherwise ``EXISTS`` + ``DELETE``.
    """
    r = await get_redis()
    key = f"{SUBAGENT_CANCEL_PREFIX}{child_id}"
    getdel = getattr(r, "getdel", None)
    if callable(getdel):
        return bool(await getdel(key))
    present = await r.exists(key) > 0
    if present:
        await r.delete(key)
    return present


# ---------------------------------------------------------------------------
# Stream active flag helpers — DEPRECATED (Issue #604).
#
# The old ``stream:active:{session_id}`` TTL flag (300 s) has been replaced
# by the authoritative run registry in ``services/run_registry.py``.  The
# helpers below are intentionally removed; any status consumer must read
# the registry so a crashed host is detected in seconds, not minutes.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# A2A task cancellation helpers — bridge A2A task IDs to the existing
# stream-level cancellation mechanism.
# ---------------------------------------------------------------------------
A2A_CANCEL_PREFIX = "a2a:cancel:"


async def set_a2a_cancel(
    task_id: str, session_id: str, ttl: int | None = None
) -> None:
    """Set a cancellation flag for an A2A *task_id*.

    Internally writes two Redis keys:

    - ``a2a:cancel:{task_id}`` — maps task ID to session ID (TTL=120 s)
    - ``stream:cancel:{session_id}`` — the existing flag the agent runner checks

    This lets both the A2A cancel endpoint and the streaming cancellation
    mechanism work together.
    """
    from ..core.config import settings

    r = await get_redis()
    ttl = ttl if ttl is not None else settings.A2A_TASK_CANCEL_TTL_SECONDS
    pipe = r.pipeline()
    pipe.setex(f"{A2A_CANCEL_PREFIX}{task_id}", ttl, session_id)
    pipe.setex(f"{STREAM_CANCEL_PREFIX}{session_id}", ttl, "1")
    await pipe.execute()


async def check_a2a_cancel(task_id: str) -> str | None:
    """Return the *session_id* if the A2A *task_id* has been cancelled.

    Returns None if no cancellation flag exists.
    """
    r = await get_redis()
    session_id = await r.get(f"{A2A_CANCEL_PREFIX}{task_id}")
    return session_id  # None if key does not exist


async def clear_a2a_cancel(task_id: str) -> None:
    """Remove the A2A cancellation flag and its corresponding stream flag."""
    r = await get_redis()
    session_id = await r.get(f"{A2A_CANCEL_PREFIX}{task_id}")
    if session_id:
        pipe = r.pipeline()
        pipe.delete(f"{A2A_CANCEL_PREFIX}{task_id}")
        pipe.delete(f"{STREAM_CANCEL_PREFIX}{session_id}")
        await pipe.execute()


# ---------------------------------------------------------------------------
# A2A ask_user helpers — used by the ``ask_user`` tool to communicate
# "agent needs more info" from the agent runner back to the A2A task
# lifecycle layer.  The tool stores the question under a task-scoped key
# and the A2A background processor checks it after ``agent.run()``.
# ---------------------------------------------------------------------------
ASK_USER_PREFIX = "ask_user:"
ASK_USER_TTL_SECONDS = 3600


async def store_a2a_question(task_id: str, question: str) -> None:
    """Store an agent question for an A2A *task_id*.

    The A2A task lifecycle layer checks this flag after the agent returns;
    if present, the task transitions to ``INPUT_REQUIRED`` with the
    question as the ``status_message``.
    """
    r = await get_redis()
    await r.setex(f"{ASK_USER_PREFIX}{task_id}", ASK_USER_TTL_SECONDS, question)


async def get_a2a_question(task_id: str) -> str | None:
    """Return the agent question for an A2A *task_id*, or None."""
    r = await get_redis()
    val = await r.get(f"{ASK_USER_PREFIX}{task_id}")
    return val  # None if key does not exist


async def clear_a2a_question(task_id: str) -> None:
    """Remove the agent question for an A2A *task_id*."""
    r = await get_redis()
    await r.delete(f"{ASK_USER_PREFIX}{task_id}")


# ---------------------------------------------------------------------------
# A2A auth_request helpers — used by the ``request_auth`` tool to
# communicate "agent needs credentials" from the agent runner back to
# the A2A task lifecycle layer.  The tool stores an auth info dict under
# a task-scoped key and the A2A processor checks it after ``agent.run()``.
# ---------------------------------------------------------------------------
AUTH_REQUEST_PREFIX = "auth_request:"
AUTH_REQUEST_TTL_SECONDS = 3600


async def store_a2a_auth_request(task_id: str, auth_info: dict) -> None:
    """Store an authentication request for an A2A *task_id*.

    The A2A task lifecycle layer checks this flag after the agent returns;
    if present, the task transitions to ``AUTH_REQUIRED`` with the auth
    info as ``status_message``.
    """
    import json

    r = await get_redis()
    await r.setex(
        f"{AUTH_REQUEST_PREFIX}{task_id}",
        AUTH_REQUEST_TTL_SECONDS,
        json.dumps(auth_info),
    )


async def get_a2a_auth_request(task_id: str) -> dict | None:
    """Return the auth request info for an A2A *task_id*, or None."""
    import json

    r = await get_redis()
    val = await r.get(f"{AUTH_REQUEST_PREFIX}{task_id}")
    if val is None:
        return None
    return json.loads(val)


async def clear_a2a_auth_request(task_id: str) -> None:
    """Remove the auth request for an A2A *task_id*."""
    r = await get_redis()
    await r.delete(f"{AUTH_REQUEST_PREFIX}{task_id}")


# ---------------------------------------------------------------------------
# Follow-up questions helpers — stored in Redis so the frontend can fetch
# them via a lightweight REST endpoint after the SSE stream closes.
# ---------------------------------------------------------------------------
FOLLOW_UP_PREFIX = "follow_up:"


async def store_follow_up_questions(
    tenant_id: str, session_id: str, questions: list[str], ttl: int = 60
) -> None:
    """Store follow-up questions for a tenant-scoped session with a short TTL.

    The short TTL ensures stale questions don't linger if the user
    navigates away before fetching them.
    """
    import json

    r = await get_redis()
    key = f"{FOLLOW_UP_PREFIX}{tenant_id}:{session_id}"
    await r.setex(key, ttl, json.dumps(questions))


async def get_follow_up_questions(tenant_id: str, session_id: str) -> list[str] | None:
    """Retrieve follow-up questions from Redis, scoped by tenant.

    Returns None if the key does not exist (questions not yet generated
    or already expired).
    """
    import json

    r = await get_redis()
    key = f"{FOLLOW_UP_PREFIX}{tenant_id}:{session_id}"
    raw = await r.get(key)
    if raw is None:
        return None
    return json.loads(raw)


# ---------------------------------------------------------------------------
# OAuth state helpers — server-side nonce store for OAuth state integrity
# (Issue #345).  State values are single-use and auto-expire.
# ---------------------------------------------------------------------------
OAUTH_STATE_PREFIX = "oauth_state:"
OAUTH_STATE_TTL = 600  # 10 minutes

# A2A OAuth state prefix (Issue #418) — separate namespace from credential OAuth
A2A_OAUTH_STATE_PREFIX = "a2a_oauth_state:"
A2A_OAUTH_STATE_TTL = 600  # 10 minutes


async def store_oauth_state(
    nonce: str,
    user_id: str,
    tool_id: str,
    ttl: int = OAUTH_STATE_TTL,
    *,
    credential_id: str | None = None,
) -> None:
    """Store an OAuth state nonce in Redis with a TTL.

    Args:
        nonce: A random UUID v4 — the ``state`` parameter sent to the OAuth provider.
        user_id: The authenticated user who initiated the OAuth flow.
        tool_id: The tool type being connected (e.g. ``email_tool``).
        ttl: TTL in seconds (default 600 = 10 minutes).
        credential_id: When reconnecting an existing credential, its id, so
            the callback can update that row instead of creating a new one.
    """
    import json
    import time

    r = await get_redis()
    payload_data = {
        "user_id": user_id,
        "tool_id": tool_id,
        "created_at": time.time(),
    }
    if credential_id:
        payload_data["credential_id"] = credential_id
    payload = json.dumps(payload_data)
    await r.setex(f"{OAUTH_STATE_PREFIX}{nonce}", ttl, payload)


async def get_oauth_state(nonce: str) -> dict | None:
    """Retrieve and **delete** an OAuth state nonce (atomic get-delete).

    Returns the parsed payload dict on first retrieval, or ``None`` if the
    key does not exist (unknown, expired, or already consumed — one-time use).
    """
    import json

    r = await get_redis()
    key = f"{OAUTH_STATE_PREFIX}{nonce}"
    raw = await r.getdel(key)
    if raw is None:
        return None
    return json.loads(raw)


# ---------------------------------------------------------------------------
# A2A OAuth state helpers (Issue #418)
# ---------------------------------------------------------------------------


async def store_a2a_oauth_state(
    nonce: str,
    server_id: str,
    user_id: str,
    ttl: int = A2A_OAUTH_STATE_TTL,
) -> None:
    """Store an A2A OAuth state nonce in Redis with a TTL.

    Args:
        nonce: A random UUID v4 — the ``state`` parameter sent to the OAuth provider.
        server_id: The A2A server being authorized.
        user_id: The admin user who initiated the flow.
        ttl: TTL in seconds (default 600 = 10 minutes).
    """
    import json
    import time

    r = await get_redis()
    payload = json.dumps({
        "server_id": server_id,
        "user_id": user_id,
        "created_at": time.time(),
    })
    await r.setex(f"{A2A_OAUTH_STATE_PREFIX}{nonce}", ttl, payload)


async def get_a2a_oauth_state(nonce: str) -> dict | None:
    """Retrieve and **delete** an A2A OAuth state nonce (atomic get-delete).

    Returns the parsed payload dict on first retrieval, or ``None`` if the
    key does not exist (unknown, expired, or already consumed).
    """
    import json

    r = await get_redis()
    key = f"{A2A_OAUTH_STATE_PREFIX}{nonce}"
    raw = await r.getdel(key)
    if raw is None:
        return None
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Live session-usage overlay helpers
# ---------------------------------------------------------------------------
# The assistant row is persisted only when the turn ends, so the session
# statistics endpoint would otherwise show the previous turn for the whole
# duration of a long run.  The runner refreshes a small JSON blob after every
# model round; ``GET /chat/session/{id}/usage`` merges it while the turn is
# still in flight and skips it once the same message id is persisted.
LIVE_USAGE_PREFIX = "session:live_usage:"
LIVE_USAGE_TTL_SECONDS = 3600


async def set_live_usage(
    session_id: str,
    payload: dict,
    ttl: int = LIVE_USAGE_TTL_SECONDS,
) -> None:
    """Store the in-flight turn's usage counters for *session_id*.

    Best-effort: callers treat Redis failures as non-fatal, because the
    persisted assistant row remains the authoritative record once the turn
    completes.
    """
    import json

    r = await get_redis()
    await r.setex(
        f"{LIVE_USAGE_PREFIX}{session_id}",
        ttl,
        json.dumps(payload),
    )


async def get_live_usage(session_id: str) -> dict | None:
    """Return the in-flight usage payload for *session_id*, if any."""
    import json

    r = await get_redis()
    raw = await r.get(f"{LIVE_USAGE_PREFIX}{session_id}")
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def clear_live_usage(session_id: str) -> None:
    """Remove the in-flight usage payload for *session_id*."""
    r = await get_redis()
    await r.delete(f"{LIVE_USAGE_PREFIX}{session_id}")


# ---------------------------------------------------------------------------
# Interactive browser state (Issue #783)
# ---------------------------------------------------------------------------
# The browser worker owns the Chromium contexts; Redis owns the mapping from
# a chat session to its worker session plus the per-run action counter.  The
# keys are documented in docs/browser-tool.md.
BROWSER_SESSION_PREFIX = "browser:sess:"
BROWSER_ACTIONS_PREFIX = "browser:actions:"


def browser_session_key(tenant_id: str, session_id: str) -> str:
    """Redis key of the browser session bound to a chat session."""
    return f"{BROWSER_SESSION_PREFIX}{tenant_id}:{session_id}"


def browser_actions_key(run_id: str) -> str:
    """Redis key of the per-run interactive-browser action counter."""
    return f"{BROWSER_ACTIONS_PREFIX}{run_id}"


async def kv_set_json(key: str, value: dict, ttl: int) -> None:
    """Store *value* as JSON at *key* with a TTL in seconds."""
    import json

    r = await get_redis()
    await r.setex(key, max(1, int(ttl)), json.dumps(value))


async def kv_get_json(key: str) -> dict | None:
    """Return the JSON object at *key*, or ``None``."""
    import json

    r = await get_redis()
    raw = await r.get(key)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def kv_delete(key: str) -> None:
    """Delete *key* (no-op when absent)."""
    r = await get_redis()
    await r.delete(key)


async def kv_scan_count(prefix: str) -> int:
    """Count the keys that start with *prefix* (never loads them)."""
    r = await get_redis()
    total = 0
    async for _ in r.scan_iter(match=f"{prefix}*", count=200):
        total += 1
    return total


async def kv_incr(key: str, ttl: int) -> int:
    """Increment *key* and (re)set its TTL; return the new counter value."""
    r = await get_redis()
    value = int(await r.incr(key))
    await r.expire(key, max(1, int(ttl)))
    return value
