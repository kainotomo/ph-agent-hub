# =============================================================================
# PH Agent Hub — Backend Entry Point
# =============================================================================
# Phase 1: FastAPI app with core utilities, ORM models, storage module,
# and API router stubs wired in.
# =============================================================================

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

from .api.admin import router as admin_router
from .api.a2a_oauth import router as a2a_oauth_router
from .api.auth import router as auth_router
from .api.background_tasks import router as background_tasks_router
from .api.chat import router as chat_router
from .api.credentials import router as credentials_router
from .api.demo import router as demo_router
from .api.memory import router as memory_router
from .api.models import router as models_router
from .api.notifications import router as notifications_router
from .api.prompts import router as prompts_router
from .api.scheduled_tasks import router as scheduled_tasks_router
from .api.skills import router as skills_router
from .api.templates import router as templates_router
from .api.users import router as users_router
from .api.widget import router as widget_router
from .api.workspace import router as workspace_router
from .core.build_info import get_app_version
from .core.config import settings

# Conditionally import A2A server router (requires a2a-sdk)
if settings.A2A_SERVER_ENABLED:
    try:
        from .api.a2a_server import router as a2a_server_router
    except ImportError:
        a2a_server_router = None
        import logging
        logging.getLogger(__name__).warning(
            "A2A_SERVER_ENABLED=True but a2a-sdk is not installed."
        )
else:
    a2a_server_router = None
from .core.exceptions import AppException, app_exception_handler
from .core.limiter import limiter, RateLimitExceeded


# ---------------------------------------------------------------------------
# Lifespan — startup / shutdown hooks
# ---------------------------------------------------------------------------


async def _cleanup_orphaned_temp_uploads() -> None:
    """Periodic background task: delete file uploads for expired temp sessions."""
    from .db.base import AsyncSessionLocal
    from .services.upload_service import delete_orphaned_temp_uploads

    interval = settings.TEMPORARY_SESSION_TTL_SECONDS  # same cadence as TTL
    while True:
        await asyncio.sleep(interval)
        try:
            async with AsyncSessionLocal() as db:
                await delete_orphaned_temp_uploads(db)
        except Exception:
            pass  # Best-effort: never let a cleanup failure crash the task


async def _cleanup_demo_temp_uploads() -> None:
    """Periodic background task: delete temp file uploads for the demo tenant.

    Runs every 6 hours to keep demo data from accumulating in MinIO and the
    DB.  This is more frequent than the general orphan cleanup (24h) because
    demo data is ephemeral and can build up quickly with anonymous usage.
    """
    from .db.base import AsyncSessionLocal
    from .services.upload_service import delete_demo_temp_uploads

    DEMO_CLEANUP_INTERVAL = 6 * 3600  # 6 hours
    while True:
        await asyncio.sleep(DEMO_CLEANUP_INTERVAL)
        try:
            async with AsyncSessionLocal() as db:
                await delete_demo_temp_uploads(db)
        except Exception:
            pass  # Best-effort: never let a cleanup failure crash the task


async def _timeout_background_tasks() -> None:
    """Periodic background task: auto-cancel background tasks that have
    exceeded the configured timeout (Issue #449).

    Checks every 5 minutes for EXECUTING background tasks whose
    ``created_at`` is older than ``BACKGROUND_TASK_TIMEOUT_SECONDS``.
    """
    from datetime import datetime, timezone, timedelta
    from .db.base import AsyncSessionLocal
    from .services.autopilot_service import get_executing_runs

    CHECK_INTERVAL = 300  # 5 minutes
    while True:
        await asyncio.sleep(CHECK_INTERVAL)
        try:
            timeout = settings.BACKGROUND_TASK_TIMEOUT_SECONDS
            if timeout <= 0:
                continue  # disabled
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=timeout)
            async with AsyncSessionLocal() as _db:
                runs = await get_executing_runs(_db)
                for run in runs:
                    if run.created_at and run.created_at < cutoff:
                        run.state = run.STATE_FAILED
                        run.error_message = (
                            f"Task timed out after {timeout}s"
                        )
                        import logging as _lg
                        _lg.getLogger(__name__).info(
                            "Timed out background task %s (session %s, "
                            "created %s, timeout=%ds)",
                            run.id, run.session_id,
                            run.created_at, timeout,
                        )
                if runs:
                    await _db.commit()
        except Exception:
            pass  # Best-effort


async def _expire_workflow_checkpoints() -> None:
    """Periodic background task: enforce workflow checkpoint retention."""
    from .agents.workflows.checkpoint_storage import enforce_checkpoint_retention

    ttl = settings.WORKFLOW_CHECKPOINT_TTL_SECONDS
    if ttl <= 0:
        return
    while True:
        await asyncio.sleep(settings.WORKFLOW_CHECKPOINT_CLEANUP_INTERVAL_SECONDS)
        try:
            await enforce_checkpoint_retention(ttl)
        except Exception:
            pass  # Best-effort: never let a cleanup failure crash the task


async def _run_scheduler_loop() -> None:
    """Periodic background task: poll for due scheduled tasks and execute
    them (Issue #297 — Scheduled & Recurring Agent Tasks).

    Runs every ``SCHEDULER_POLL_INTERVAL_SECONDS`` (default 30s).  Each
    candidate is claimed with an atomic compare-and-swap on ``next_run_at``
    before it is spawned, so two replicas (or two ticks) can never execute
    the same task.  The claim pushes ``next_run_at`` forward instead of
    clearing it: if the process dies mid-execution the task becomes due
    again after ``SCHEDULER_CLAIM_TTL_SECONDS`` instead of never running
    again.
    """
    from .db.base import AsyncSessionLocal
    from .services.scheduled_task_service import claim_due_task as _claim
    from .services.scheduled_task_service import get_due_tasks as _get_due

    interval = settings.SCHEDULER_POLL_INTERVAL_SECONDS
    claim_ttl = max(
        int(settings.SCHEDULER_CLAIM_TTL_SECONDS),
        int(interval) * 2,
    )
    while True:
        await asyncio.sleep(interval)
        try:
            async with AsyncSessionLocal() as _db:
                due_tasks = await _get_due(_db)

                for task in due_tasks:
                    task_id = task.id
                    expected = task.next_run_at
                    if not await _claim(_db, task_id, expected, claim_ttl_seconds=claim_ttl):
                        # Another replica won the claim, or the task changed
                        # between the read and the update.
                        continue

                    # Spawn execution — don't block the poll loop.
                    asyncio.create_task(
                        _execute_scheduled_task_wrapper(task_id)
                    )
        except Exception:
            import logging as _lg
            _lg.getLogger(__name__).exception(
                "Error in scheduler polling loop"
            )


async def _execute_scheduled_task_wrapper(task_id: str) -> None:
    """Wrapper that re-fetches the ScheduledTask and executes it.

    Re-fetched within a fresh DB session because the original ORM
    object may be stale or detached.
    """
    from .db.base import AsyncSessionLocal
    from .db.orm.scheduled_tasks import ScheduledTask
    from .services.scheduler_executor import execute_scheduled_task

    try:
        async with AsyncSessionLocal() as _fetch_db:
            task = await _fetch_db.get(ScheduledTask, task_id)
            if task is None:
                return
            # Re-check: state may have changed between poll and execution
            if task.state != ScheduledTask.STATE_ACTIVE:
                return
        await execute_scheduled_task(task)
    except Exception:
        import logging as _lg
        _lg.getLogger(__name__).exception(
            "Fatal error in scheduled task executor for task %s",
            task_id,
        )


async def _sweep_orphaned_chat_runs() -> None:
    """Periodic background task: resolve runs abandoned by a dead process.

    The startup sweep only covers a restart of *this* replica.  With more
    than one replica, a run owned by a crashed peer would otherwise keep
    ``finished_at IS NULL`` (and therefore look "running" to
    ``/chat/session/{id}/run-state``) until some process happened to
    restart.  Every replica runs this cheap sweep once a minute; live runs
    keep a fresh lease heartbeat and are skipped.
    """
    from .db.base import AsyncSessionLocal
    from .services.run_record import mark_orphan_runs_lost

    interval = 60
    while True:
        await asyncio.sleep(interval)
        try:
            async with AsyncSessionLocal() as run_db:
                lost = await mark_orphan_runs_lost(run_db)
                if lost:
                    logging.getLogger(__name__).info(
                        "Marked %d orphaned chat run(s) as lost", lost,
                    )
        except Exception:
            logging.getLogger(__name__).warning(
                "Orphaned chat run sweep failed", exc_info=True,
            )


async def _sweep_expired_workspace_approvals() -> None:
    """Periodic background task: expire and audit stale command approvals.

    Issue #694 — a paused run whose approval is never decided must not stay
    ``pending`` forever.  The sweep marks pending requests past their TTL and
    unused approved tokens past their expiry as ``expired``, writes the single
    audit row for the command and settles the paused run row.
    """

    from .db.base import AsyncSessionLocal
    from .services.workspace_approvals import expire_stale

    interval = int(settings.WORKSPACE_APPROVAL_SWEEP_SECONDS or 60)
    if interval <= 0:
        interval = 60
    while True:
        await asyncio.sleep(interval)
        try:
            async with AsyncSessionLocal() as approval_db:
                await expire_stale(approval_db)
        except Exception:
            logging.getLogger(__name__).warning(
                "Workspace approval expiry sweep failed", exc_info=True,
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: scan MAF registry, load agent identity, start cleanup task."""
    # Configure root logger so INFO/DEBUG logs from all modules
    # appear alongside uvicorn's own logging output.
    log_level = os.environ.get("LOG_LEVEL", settings.LOG_LEVEL).upper()
    level = getattr(logging, log_level, logging.INFO)
    logger = logging.getLogger()
    logger.setLevel(level)
    if not any(isinstance(h, logging.StreamHandler) for h in logger.handlers):
        handler = logging.StreamHandler()
        # Issue #608 — run-scoped lines are correlated by UTC timestamps, so
        # emit them explicitly in UTC with a trailing Z (the container may
        # not always run with TZ=UTC).
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%SZ",
        )
        formatter.converter = time.gmtime
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    from .agents.registry import startup_scan
    from .agents.runner import load_agent_identity
    from .db.base import AsyncSessionLocal

    load_agent_identity()

    async with AsyncSessionLocal() as db:
        await startup_scan(db)
        # Issue #765 — apply the DB overlay to the settings singleton before
        # anything reads a tunable.  A failure here must never block startup:
        # the environment values are still in effect.
        try:
            from .services.settings_runtime import refresh_settings_overlay
            applied = await refresh_settings_overlay(db)
            if applied:
                logger.info("Applied %d runtime setting(s) from app_settings", applied)
        except Exception:
            logger.warning("Failed to apply runtime settings overlay", exc_info=True)

    # Mark stale autopilot runs as FAILED (server restarted mid-execution)
    try:
        from .services.autopilot_service import fail_stale_runs as _ap_fail_stale
        async with AsyncSessionLocal() as ap_db:
            stale = await _ap_fail_stale(ap_db)
            if stale:
                logger.info(
                    "Marked %d stale autopilot run(s) as FAILED on startup",
                    len(stale),
                )
    except Exception:
        logger.warning("Failed to clean up stale autopilot runs on startup")

    # Issue #608 — the missing `lost` path.  A run row left without
    # `finished_at` by a killed process becomes `lost` on the next startup
    # (live runs on other replicas keep a fresh lease heartbeat and are
    # skipped).
    try:
        from .services.run_record import mark_orphan_runs_lost
        async with AsyncSessionLocal() as run_db:
            lost = await mark_orphan_runs_lost(run_db)
            if lost:
                logger.info(
                    "Marked %d orphaned chat run(s) as lost on startup", lost,
                )
    except Exception:
        logger.warning(
            "Failed to sweep orphaned chat runs on startup", exc_info=True,
        )

    # Start background cleanup for orphaned temp uploads
    orphan_cleanup_task = asyncio.create_task(_cleanup_orphaned_temp_uploads())

    # Start background task to expire workflow checkpoints
    checkpoint_cleanup_task = asyncio.create_task(_expire_workflow_checkpoints())

    # Start background cleanup for demo tenant temp uploads (every 6 hours)
    demo_cleanup_task = asyncio.create_task(_cleanup_demo_temp_uploads())

    # Start background task timeout cleanup (Issue #449)
    _bg_timeout_task = asyncio.create_task(_timeout_background_tasks())

    # Periodic `lost` sweep so a run orphaned by another replica is resolved
    # without waiting for a process restart.
    _orphan_sweep_task = asyncio.create_task(_sweep_orphaned_chat_runs())

    # Issue #765 — keep the runtime settings overlay in sync with the database
    # (another replica may have saved a value).  Skipped in tests.
    _settings_overlay_task = None
    if not settings.TESTING:
        from .services.settings_runtime import overlay_refresh_loop
        _settings_overlay_task = asyncio.create_task(overlay_refresh_loop())

    # Issue #694 — expire stale remote-command approvals (skip in tests).
    _approval_sweep_task = (
        asyncio.create_task(_sweep_expired_workspace_approvals())
        if not settings.TESTING
        else None
    )

    # Start scheduler polling loop (Issue #297) — skip in test mode
    if not settings.TESTING:
        _scheduler_task = asyncio.create_task(_run_scheduler_loop())
    else:
        _scheduler_task = None
        logger.info("Scheduler disabled (TESTING=True)")

    # Issue #737 — idle reaper for detached workspace terminals.  The
    # manager itself never crashes startup; a sweep failure is logged.
    from .services.workspace_terminals import terminal_manager

    terminal_manager.start_reaper()

    yield

    orphan_cleanup_task.cancel()
    checkpoint_cleanup_task.cancel()
    demo_cleanup_task.cancel()
    _bg_timeout_task.cancel()
    _orphan_sweep_task.cancel()
    if _settings_overlay_task is not None:
        _settings_overlay_task.cancel()
    if _approval_sweep_task is not None:
        _approval_sweep_task.cancel()
    if _scheduler_task is not None:
        _scheduler_task.cancel()

    # Issue #737 — close every live PTY shell on shutdown so no remote
    # process tree is left behind by a hub restart and no hub task survives.
    try:
        await terminal_manager.shutdown()
    except Exception:
        logger.warning(
            "Failed to close workspace terminals on shutdown", exc_info=True
        )

    # Issue #632 — stop this process's run heartbeats *before* releasing the
    # leases.  A heartbeat tick after the release would re-acquire the lease
    # and make a gracefully stopped process look busy again.
    try:
        from .services.run_heartbeat import stop_all_run_heartbeats
        await stop_all_run_heartbeats()
    except Exception:
        logger.warning("Failed to stop run heartbeats on shutdown", exc_info=True)

    # Issue #604 — release every run lease this process still owns so a
    # graceful restart does not leave sessions looking busy for the lease
    # TTL.  (A hard kill is still covered by the TTL.)
    try:
        from .services.run_registry import release_all_local_runs
        released = await release_all_local_runs()
        if released:
            logger.info("Released %d active run lease(s) on shutdown", released)
    except Exception:
        logger.warning("Failed to release run leases on shutdown", exc_info=True)


app = FastAPI(title="PH Agent Hub", version=get_app_version(), lifespan=lifespan)


# ---------------------------------------------------------------------------
# Run admission logging (Issue #608)
# ---------------------------------------------------------------------------
# A rejected send used to leave no trace at all (#607): the request died in
# auth/validation/lease handling before the handler logged anything.  The
# accepted path logs `PH-RUN-ADMIT` from the handler with the run id; this
# middleware records every rejection with its reason.
# ---------------------------------------------------------------------------

_ADMISSION_LOGGER = logging.getLogger(__name__)
_CHAT_MESSAGE_PATH = re.compile(
    r"^/api/chat/session/(?P<session_id>[^/]+)/message$"
)


def _rejection_reason(status_code: int) -> str:
    if status_code in (401, 403):
        return "auth"
    if status_code == 409:
        return "busy"
    if status_code in (400, 422):
        return "validation"
    if status_code == 429:
        return "limit"
    if status_code >= 500:
        return "provider"
    return "rejected"


@app.middleware("http")
async def _log_rejected_run_admissions(request, call_next):
    response = await call_next(request)
    if request.method == "POST":
        match = _CHAT_MESSAGE_PATH.match(request.url.path)
        if match and response.status_code >= 400:
            _ADMISSION_LOGGER.info(
                "PH-RUN-REJECT session_id=%s reason=%s status=%s",
                match.group("session_id"),
                _rejection_reason(response.status_code),
                response.status_code,
            )
    return response

# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS.split(","),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Issue #604 — the SSE send response exposes X-Run-Id so the client
    # can address stop/reconnect to the exact run.
    expose_headers=["X-Run-Id"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------
app.state.limiter = limiter

# ---------------------------------------------------------------------------
# Exception handlers
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)


async def unhandled_exception_handler(request: Request, exc: Exception):
    """Return JSON for any unhandled error instead of a plain-text 500.

    Without this, Starlette's fallback produces ``text/plain``
    ``Internal Server Error``, which embedded clients cannot parse.
    Exception text stays in the server log and is never exposed to clients.
    """
    logger.exception("Unhandled error %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "code": "internal_error"},
    )


app.add_exception_handler(Exception, unhandled_exception_handler)
app.add_exception_handler(AppException, app_exception_handler)
app.add_exception_handler(RateLimitExceeded, lambda req, exc: __import__("starlette.responses", fromlist=[""]).JSONResponse(
    status_code=429,
    content={"detail": "Too many requests. Please try again later."},
))

# ---------------------------------------------------------------------------
# API Routers
# ---------------------------------------------------------------------------
# A2A server router (/.well-known/agent-card.json, /message:send, etc.)
# mounted before /api routes so well-known path takes priority.
if settings.A2A_SERVER_ENABLED and a2a_server_router is not None:
    app.include_router(a2a_server_router)

app.include_router(auth_router, prefix="/api")
app.include_router(chat_router, prefix="/api")
app.include_router(users_router, prefix="/api")
app.include_router(memory_router, prefix="/api")
app.include_router(models_router, prefix="/api")
app.include_router(admin_router, prefix="/api")
app.include_router(a2a_oauth_router, prefix="/api")
app.include_router(templates_router, prefix="/api")
app.include_router(prompts_router, prefix="/api")
app.include_router(skills_router, prefix="/api")
app.include_router(widget_router, prefix="/api")
app.include_router(credentials_router, prefix="/api")
app.include_router(demo_router, prefix="/api")
app.include_router(background_tasks_router, prefix="/api")
app.include_router(notifications_router, prefix="/api")
app.include_router(scheduled_tasks_router, prefix="/api")
app.include_router(workspace_router, prefix="/api")


@app.get("/health")
async def health():
    return {"status": "ok", "version": get_app_version()}
