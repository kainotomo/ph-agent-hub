"""FastAPI surface of the browser worker (Issue #783).

Internal service: reachable only from the hub over ``browser-net`` and
protected by a shared bearer token (``BROWSER_WORKER_TOKEN``).  Every route
returns JSON; failures are ``{"error": "<code>", "message": "..."}``.

Verb routes are all ``POST /sessions/{sid}/<verb>``.  Bodies are validated by
pydantic; a malformed body yields FastAPI's 422 which the hub client maps to
``invalid_request``.
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .sessions import DEFAULT_TIMEOUT_MS, SessionManager, WorkerError

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, *aliases: str) -> int:
    """First candidate in ``(name, *aliases)`` that parses as an int wins.

    Blank values are skipped silently; a non-integer logs a warning and is
    skipped so the next alias (then ``default``) still applies.
    """
    for candidate in (name, *aliases):
        raw = (os.environ.get(candidate) or "").strip()
        if not raw:
            continue
        try:
            return int(raw)
        except ValueError:
            logger.warning("%s=%r is not an integer; ignoring", candidate, raw)
    return default


class CreateSessionBody(BaseModel):
    tenant_id: str = ""
    chat_session_id: str = ""


class NavigateBody(BaseModel):
    url: str
    timeout_ms: int = DEFAULT_TIMEOUT_MS


class ClickBody(BaseModel):
    ref: str
    timeout_ms: int = DEFAULT_TIMEOUT_MS


class TypeBody(BaseModel):
    ref: str
    text: str
    submit: bool = False


class SelectBody(BaseModel):
    ref: str
    value: str


class PressBody(BaseModel):
    key: str


class ScrollBody(BaseModel):
    direction: str = "down"
    amount: int = 800


class WaitForBody(BaseModel):
    selector: str | None = None
    ms: int | None = None
    timeout_ms: int = DEFAULT_TIMEOUT_MS


class ScreenshotBody(BaseModel):
    full_page: bool = True


class TabSelectBody(BaseModel):
    index: int


def create_app(manager: SessionManager | None = None, token: str | None = None) -> FastAPI:
    """Build the worker app.

    ``manager`` and ``token`` are injectable so tests can drive the routes
    with a fake manager and a known token.
    """
    resolved_token = os.environ.get("BROWSER_WORKER_TOKEN", "") if token is None else token
    built_from_env = manager is None
    mgr = manager or SessionManager(
        # Issue #801 — the documented BROWSER_* names win, the suffix-less
        # names stay accepted as a fallback (the image ENV / a host that
        # still routes them through compose interpolation).
        ttl_seconds=_env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS"),
        snapshot_max_chars=_env_int(
            "BROWSER_SNAPSHOT_MAX_CHARS", 8000, "SNAPSHOT_MAX_CHARS"
        ),
        max_sessions=_env_int("MAX_SESSIONS", 8),
        reap_interval_seconds=float(_env_int("REAP_INTERVAL_SECONDS", 30)),
    )
    if built_from_env:
        logger.info(
            "browser worker settings: ttl=%ss snapshot_max_chars=%s max_sessions=%s",
            mgr.ttl_seconds,
            mgr.snapshot_max_chars,
            mgr.max_sessions,
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mgr.start_reaper()
        try:
            yield
        finally:
            await mgr.shutdown()

    app = FastAPI(title="PH Agent Hub browser worker", version="1.0.0", lifespan=lifespan)
    app.state.manager = mgr
    app.state.token = resolved_token

    @app.middleware("http")
    async def _bearer_auth(request: Request, call_next):
        if request.url.path == "/healthz":
            return await call_next(request)
        expected = app.state.token or ""
        if not expected:
            return JSONResponse(
                {
                    "error": "worker_misconfigured",
                    "message": "BROWSER_WORKER_TOKEN is not set on the browser worker",
                },
                status_code=503,
            )
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if not supplied or not hmac.compare_digest(supplied, expected):
            return JSONResponse(
                {"error": "unauthorized", "message": "a valid bearer token is required"},
                status_code=401,
            )
        return await call_next(request)

    @app.exception_handler(WorkerError)
    async def _worker_error(request: Request, exc: WorkerError):
        return JSONResponse(
            {"error": exc.code, "message": exc.message}, status_code=exc.status
        )

    # ------------------------------------------------------------------
    # Health + session lifecycle
    # ------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "instance_id": app.state.manager.instance_id}

    @app.post("/sessions")
    async def create_session(body: CreateSessionBody):
        sess = await app.state.manager.create(body.tenant_id, body.chat_session_id)
        return {
            "session_id": sess.id,
            "instance_id": app.state.manager.instance_id,
            "created_at": sess.created_at,
        }

    @app.get("/sessions/{sid}")
    async def describe_session(sid: str):
        return app.state.manager.describe(sid)

    @app.delete("/sessions/{sid}")
    async def close_session(sid: str):
        return await app.state.manager.close(sid)

    # ------------------------------------------------------------------
    # Verbs
    # ------------------------------------------------------------------

    @app.post("/sessions/{sid}/navigate")
    async def navigate(sid: str, body: NavigateBody):
        return await app.state.manager.navigate(sid, body.url, body.timeout_ms)

    @app.post("/sessions/{sid}/snapshot")
    async def snapshot(sid: str):
        return await app.state.manager.snapshot(sid)

    @app.post("/sessions/{sid}/click")
    async def click(sid: str, body: ClickBody):
        return await app.state.manager.click(sid, body.ref, body.timeout_ms)

    @app.post("/sessions/{sid}/type")
    async def type_text(sid: str, body: TypeBody):
        return await app.state.manager.type_text(sid, body.ref, body.text, body.submit)

    @app.post("/sessions/{sid}/select")
    async def select(sid: str, body: SelectBody):
        return await app.state.manager.select(sid, body.ref, body.value)

    @app.post("/sessions/{sid}/press")
    async def press(sid: str, body: PressBody):
        return await app.state.manager.press(sid, body.key)

    @app.post("/sessions/{sid}/scroll")
    async def scroll(sid: str, body: ScrollBody):
        return await app.state.manager.scroll(sid, body.direction, body.amount)

    @app.post("/sessions/{sid}/wait_for")
    async def wait_for(sid: str, body: WaitForBody):
        return await app.state.manager.wait_for(
            sid, body.selector, body.ms, body.timeout_ms
        )

    @app.post("/sessions/{sid}/back")
    async def back(sid: str):
        return await app.state.manager.back(sid)

    @app.post("/sessions/{sid}/screenshot")
    async def screenshot(sid: str, body: ScreenshotBody | None = None):
        payload = body or ScreenshotBody()
        return await app.state.manager.screenshot(sid, payload.full_page)

    @app.get("/sessions/{sid}/tabs")
    @app.post("/sessions/{sid}/tabs")
    async def tabs(sid: str):
        # Both verbs are accepted: the hub client posts every verb route, while
        # GET /tabs is the natural REST shape for operators probing by hand.
        return await app.state.manager.tabs(sid)

    @app.post("/sessions/{sid}/tabs/select")
    async def select_tab(sid: str, body: TabSelectBody):
        return await app.state.manager.select_tab(sid, body.index)

    return app


def main() -> None:  # pragma: no cover - entrypoint
    import uvicorn

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    uvicorn.run(create_app(), host="0.0.0.0", port=_env_int("PORT", 8100))


if __name__ == "__main__":  # pragma: no cover
    main()
