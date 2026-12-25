# =============================================================================
# PH Agent Hub — Interactive Browser Worker Client (Issue #783)
# =============================================================================
# The hub talks to the browser worker over HTTP; the worker owns the
# stateful Chromium contexts and Redis owns the chat-session -> worker-session
# mapping plus the per-run action counter.
#
# This module is the single choke point for an interactive browser action:
#   1. refuse when no worker is configured,
#   2. charge the per-run action budget,
#   3. resolve (or create) the worker session for this chat session,
#   4. call the worker and translate its error codes.
#
# Nothing here imports Playwright; the hub never launches a browser for the
# interactive verbs.
# =============================================================================

from __future__ import annotations

import logging
from typing import Any

import httpx

from ..core import redis as redis_mod
from ..core.config import settings

logger = logging.getLogger(__name__)

#: Interactive verbs the worker exposes (``close`` is handled separately
#: because it deletes the registry record instead of calling a verb route).
INTERACTIVE_VERBS: tuple[str, ...] = (
    "navigate",
    "snapshot",
    "click",
    "type",
    "select",
    "press",
    "scroll",
    "wait_for",
    "back",
    "screenshot",
    "tabs",
    "tab_select",
)

#: Worker route suffix per interactive verb.  The hub verb names are the
#: model-facing tool names (``browser_tab_select``); the worker routes are the
#: REST shapes below, so the two must be mapped explicitly.
VERB_ROUTES: dict[str, str] = {
    "navigate": "navigate",
    "snapshot": "snapshot",
    "click": "click",
    "type": "type",
    "select": "select",
    "press": "press",
    "scroll": "scroll",
    "wait_for": "wait_for",
    "back": "back",
    "screenshot": "screenshot",
    "tabs": "tabs",
    "tab_select": "tabs/select",
}

#: TTL of a per-run action counter, in seconds.  A run never lasts longer than
#: AGENT_MAX_TURN_SECONDS by default, so one hour is generous.
_ACTION_COUNTER_TTL = 3600


class BrowserWorkerError(Exception):
    """A structured failure translated into a tool result by the caller."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_result(self) -> dict:
        return {"error": self.code, "message": self.message}


# ---------------------------------------------------------------------------
# Low-level HTTP
# ---------------------------------------------------------------------------


def _worker_url() -> str:
    return str(getattr(settings, "BROWSER_WORKER_URL", "") or "").strip().rstrip("/")


def _worker_token() -> str:
    return str(getattr(settings, "BROWSER_WORKER_TOKEN", "") or "").strip()


async def _request(
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: float | None = None,
) -> dict:
    """Call one worker route and return its JSON body.

    Raises :class:`BrowserWorkerError` for a missing worker, a transport
    failure and any structured worker error.
    """
    base = _worker_url()
    if not base:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            "the interactive browser worker is not configured "
            "(BROWSER_WORKER_URL is empty); ask an administrator to set it, "
            "or use the read-only browser tools (take_screenshot, "
            "extract_text, extract_table).",
        )

    headers = {"Accept": "application/json"}
    token = _worker_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request_timeout = timeout if timeout is not None else 45.0

    try:
        async with httpx.AsyncClient(base_url=base, timeout=request_timeout) as client:
            response = await client.request(
                method, path, json=payload, headers=headers
            )
    except httpx.TimeoutException as exc:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            f"the browser worker did not answer in {request_timeout:.0f}s",
        ) from exc
    except httpx.RequestError as exc:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            f"the browser worker is unreachable ({exc.__class__.__name__})",
        ) from exc

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code == 401:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            "the browser worker rejected the shared token "
            "(check BROWSER_WORKER_TOKEN on both services)",
        )
    # Only a misconfigured worker (no shared token) is an "unavailable" case.
    # Any other structured error — e.g. 503 browser_crashed — keeps its own
    # code so the model is told to retry browser_navigate instead of hunting
    # for a network problem.
    if isinstance(body, dict) and body.get("error"):
        code = str(body["error"])
        message = str(body.get("message") or code)
        if code == "worker_misconfigured":
            raise BrowserWorkerError("browser_worker_unavailable", message)
        raise BrowserWorkerError(code, message)
    if response.status_code == 422:
        # FastAPI's own validation error has no ``error`` key: the hub sent a
        # body the worker's pydantic model refused.
        raise BrowserWorkerError(
            "invalid_request",
            "the browser worker rejected the request body (HTTP 422); check "
            "the verb's arguments.",
        )
    if response.status_code >= 400:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            f"the browser worker answered HTTP {response.status_code}",
        )
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# Session registry + action budget
# ---------------------------------------------------------------------------


def _session_key(tenant_id: str, session_id: str) -> str:
    return redis_mod.browser_session_key(tenant_id, session_id)


def _tenant_prefix(tenant_id: str) -> str:
    return f"{redis_mod.BROWSER_SESSION_PREFIX}{tenant_id}:"


async def _charge_action_budget(run_id: str, max_actions: int) -> None:
    """Refuse once *run_id* has spent its interactive-browser action budget."""
    if not run_id or max_actions <= 0:
        return
    try:
        used = await redis_mod.kv_incr(
            redis_mod.browser_actions_key(run_id), _ACTION_COUNTER_TTL
        )
    except Exception as exc:  # fail closed: no state, no actions
        logger.warning("browser action counter unavailable: %s", exc)
        raise BrowserWorkerError(
            "browser_state_unavailable",
            "the browser session store (Redis) is unreachable, so interactive "
            "browser actions are disabled for this run",
        ) from exc
    if used > max_actions:
        raise BrowserWorkerError(
            "action_budget_exhausted",
            f"this run has used its {max_actions} interactive browser actions; "
            "summarise what you have and continue without the browser.",
        )


async def _require_record(
    tenant_id: str,
    session_id: str,
    *,
    create_if_missing: bool,
    session_ttl: int,
    max_sessions: int,
) -> dict:
    """Return the registry record, optionally creating the worker session."""
    key = _session_key(tenant_id, session_id)
    try:
        record = await redis_mod.kv_get_json(key)
    except Exception as exc:
        logger.warning("browser session registry unavailable: %s", exc)
        raise BrowserWorkerError(
            "browser_state_unavailable",
            "the browser session store (Redis) is unreachable, so interactive "
            "browser actions are disabled for this run",
        ) from exc

    if record is not None:
        return record

    if not create_if_missing:
        raise BrowserWorkerError(
            "session_lost",
            "there is no browser session for this chat yet (it expired or the "
            "worker restarted); call browser_navigate to open a page first.",
        )

    if max_sessions > 0:
        try:
            existing = await redis_mod.kv_scan_count(_tenant_prefix(tenant_id))
        except Exception:
            existing = 0
        if existing >= max_sessions:
            raise BrowserWorkerError(
                "too_many_sessions",
                f"this tenant already has {existing} open browser session(s) "
                f"(limit {max_sessions}); call browser_close on a session you "
                "are done with and try again.",
            )

    created = await _request(
        "POST",
        "/sessions",
        {"tenant_id": tenant_id, "chat_session_id": session_id},
    )
    worker_sid = str(created.get("session_id") or "")
    if not worker_sid:
        raise BrowserWorkerError(
            "browser_worker_unavailable",
            "the browser worker did not return a session id",
        )
    record = {
        "browser_session_id": worker_sid,
        "instance_id": str(created.get("instance_id") or ""),
        "page_url": "",
        "title": "",
        "created_at": created.get("created_at"),
    }
    try:
        await redis_mod.kv_set_json(key, record, session_ttl)
    except Exception:
        logger.debug("could not persist browser session record", exc_info=True)
    return record


async def _refresh_record(
    tenant_id: str, session_id: str, record: dict, session_ttl: int
) -> None:
    try:
        await redis_mod.kv_set_json(
            _session_key(tenant_id, session_id), record, session_ttl
        )
    except Exception:
        logger.debug("could not refresh browser session record", exc_info=True)


async def _drop_record(tenant_id: str, session_id: str) -> None:
    try:
        await redis_mod.kv_delete(_session_key(tenant_id, session_id))
    except Exception:
        logger.debug("could not drop browser session record", exc_info=True)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def call_browser(
    verb: str,
    *,
    tenant_id: str,
    session_id: str,
    run_id: str = "",
    payload: dict | None = None,
    session_ttl: int = 300,
    max_sessions: int = 3,
    max_actions: int = 30,
    create_if_missing: bool = False,
    timeout: float | None = None,
) -> dict:
    """Run one interactive browser verb for *session_id* of *tenant_id*.

    Args:
        verb: One of :data:`INTERACTIVE_VERBS`, or ``"close"``.
        run_id: The live chat run id; charges the per-run action budget.
        create_if_missing: Only ``navigate`` may open a new worker session.
        timeout: Worker HTTP timeout (seconds); defaults to 45s.

    Raises:
        BrowserWorkerError: on any refusal, transport failure or worker error.
    """
    if verb not in INTERACTIVE_VERBS and verb != "close":
        raise BrowserWorkerError("invalid_request", f"unknown browser verb '{verb}'")
    route = VERB_ROUTES.get(verb, verb)

    if verb == "close":
        record = None
        try:
            record = await redis_mod.kv_get_json(_session_key(tenant_id, session_id))
        except Exception:
            record = None
        worker_sid = (record or {}).get("browser_session_id")
        if record is not None:
            result = await _request("DELETE", f"/sessions/{worker_sid}")
        else:
            # No registry record: the worker session is already gone (or the
            # store is unreachable).  Close is idempotent and never an error.
            result = {"closed": False, "session_id": session_id}
        await _drop_record(tenant_id, session_id)
        return {**result, "session_id": session_id, "closed_or_missing": True}

    await _charge_action_budget(run_id, max_actions)

    record = await _require_record(
        tenant_id,
        session_id,
        create_if_missing=create_if_missing,
        session_ttl=session_ttl,
        max_sessions=max_sessions,
    )
    worker_sid = str(record.get("browser_session_id") or "")

    try:
        result = await _request(
            "POST", f"/sessions/{worker_sid}/{route}", payload or {}, timeout=timeout
        )
    except BrowserWorkerError as exc:
        if exc.code == "session_not_found":
            await _drop_record(tenant_id, session_id)
            raise BrowserWorkerError(
                "session_lost",
                "the browser session expired or the worker restarted; call "
                "browser_navigate to open the page again.",
            ) from exc
        raise

    record["page_url"] = result.get("page_url", record.get("page_url", ""))
    record["title"] = result.get("title", record.get("title", ""))
    await _refresh_record(tenant_id, session_id, record, session_ttl)
    return result


async def describe_browser(tenant_id: str, session_id: str) -> dict:
    """Return the registry record for a chat session (no worker call)."""
    try:
        record = await redis_mod.kv_get_json(_session_key(tenant_id, session_id))
    except Exception as exc:
        raise BrowserWorkerError(
            "browser_state_unavailable", "the browser session store is unreachable"
        ) from exc
    return record or {}


async def worker_health(timeout: float = 5.0) -> dict[str, Any]:
    """Return the worker's ``/healthz`` payload, or ``{"available": False}``."""
    if not _worker_url():
        return {"available": False, "reason": "BROWSER_WORKER_URL is empty"}
    try:
        body = await _request("GET", "/healthz", timeout=timeout)
    except BrowserWorkerError as exc:
        return {"available": False, "reason": exc.message}
    return {"available": True, **body}
