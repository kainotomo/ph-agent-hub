# =============================================================================
# PH Agent Hub — Scheduled Task Executor
# =============================================================================
# Regression tests for Issue #782: ``execute_scheduled_task()`` initialised the
# run status with ``ScheduledTask.STATE_FAILED`` before its own try/except.
# ``ScheduledTask`` defines only the lifecycle states ACTIVE/PAUSED/DELETED, so
# every due task raised AttributeError and nothing ran: no session, no
# autopilot run, no recorded result, no notification.
# =============================================================================

import uuid

import pytest
from sqlalchemy import select

from src.db.orm.notifications import Notification
from src.db.orm.scheduled_tasks import ScheduledTask
from src.db.orm.sessions import Session
from src.services import scheduler_executor
from src.services.scheduled_task_service import create_scheduled_task

pytestmark = [pytest.mark.integration, pytest.mark.regression]


class _SharedSession:
    """Stand-in for ``AsyncSessionLocal`` that yields the test session.

    ``execute_scheduled_task()`` opens its own session(s); the test session is
    already inside a transaction that is rolled back at the end, so every
    block has to share it.
    """

    def __init__(self, session):
        self._session = session

    def __call__(self):
        return self

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc_info):
        return False


async def _no_email_notification(*args, **kwargs):
    """Keep the test hermetic — no real email leaves the process."""
    return None


async def _make_task(db_session, test_user) -> ScheduledTask:
    return await create_scheduled_task(
        db_session,
        tenant_id=test_user.tenant_id,
        user_id=test_user.id,
        goal="Summarise the open issues",
        schedule_description="every day at 9am",
        cron_expression="0 9 * * *",
        timezone="UTC",
    )


def _patch_executor(monkeypatch, db_session, run_autopilot):
    monkeypatch.setattr(
        scheduler_executor, "AsyncSessionLocal", _SharedSession(db_session),
    )
    monkeypatch.setattr(
        scheduler_executor,
        "_send_email_notification",
        _no_email_notification,
    )
    monkeypatch.setattr("src.agents.autopilot.run_autopilot", run_autopilot)


class TestExecuteScheduledTask:
    async def test_success_is_recorded(
        self, db_session, test_user, monkeypatch,
    ):
        task = await _make_task(db_session, test_user)
        calls = []

        async def _fake_autopilot(**kwargs):
            calls.append(kwargs)
            return ("All done.", str(uuid.uuid4()))

        _patch_executor(monkeypatch, db_session, _fake_autopilot)

        await scheduler_executor.execute_scheduled_task(task)

        assert len(calls) == 1
        assert calls[0]["goal"] == task.goal

        await db_session.refresh(task)
        assert task.last_run_status == "SUCCESS"
        assert task.last_run_error is None
        assert task.run_count == 1
        assert task.last_run_at is not None
        assert task.next_run_at is not None

        session = await db_session.get(Session, task.last_run_session_id)
        assert session is not None
        assert session.title.startswith("[Scheduled]")

        notification = (await db_session.execute(
            select(Notification).where(
                Notification.reference_id == task.last_run_session_id,
                Notification.type == Notification.TYPE_TASK_SCHEDULED_COMPLETED,
            )
        )).scalar_one_or_none()
        assert notification is not None

    async def test_failure_is_recorded(
        self, db_session, test_user, monkeypatch,
    ):
        task = await _make_task(db_session, test_user)

        async def _failing_autopilot(**kwargs):
            raise RuntimeError("model unavailable")

        _patch_executor(monkeypatch, db_session, _failing_autopilot)

        await scheduler_executor.execute_scheduled_task(task)

        await db_session.refresh(task)
        assert task.last_run_status == "FAILED"
        assert task.run_count == 1
        assert "model unavailable" in (task.last_run_error or "")

        notification = (await db_session.execute(
            select(Notification).where(
                Notification.reference_id == task.last_run_session_id,
                Notification.type == Notification.TYPE_TASK_SCHEDULED_FAILED,
            )
        )).scalar_one_or_none()
        assert notification is not None
