# =============================================================================
# PH Agent Hub — Run Outcome Notification Tests (Issue #619)
# =============================================================================

from datetime import datetime, timedelta, timezone

import pytest

from src.db.orm.notifications import Notification
from src.services.run_notifications import (
    record_run_outcome,
    should_record_outcome,
)

pytestmark = [pytest.mark.integration]

# Five minutes in the past: any record created by this test is newer than
# the run start, which is what the duplicate guard compares against.
STARTED_AT = datetime.now(timezone.utc) - timedelta(minutes=5)

ALL_PREFS = {
    "enabled": True,
    "on_completion": True,
    "on_failure": True,
    "sound": False,
}


async def _set_prefs(db_session, user, **overrides):
    prefs = dict(ALL_PREFS)
    prefs.update(overrides)
    user.notification_prefs = prefs
    await db_session.flush()


class TestOutcomePolicy:
    def test_failed_always_records(self):
        assert should_record_outcome(
            "failed", duration_s=1, attached=True
        ) == Notification.TYPE_CHAT_RUN_FAILED

    def test_completed_attached_does_not_record(self):
        assert should_record_outcome(
            "completed", duration_s=600, attached=True
        ) is None

    def test_completed_unattached_short_does_not_record(self):
        assert should_record_outcome(
            "completed", duration_s=5, attached=False
        ) is None

    def test_completed_unattached_long_records(self):
        assert should_record_outcome(
            "completed", duration_s=600, attached=False
        ) == Notification.TYPE_CHAT_RUN_COMPLETED

    def test_cancelled_and_lost_never_record(self):
        for outcome in ("cancelled", "lost"):
            assert should_record_outcome(
                outcome, duration_s=600, attached=False
            ) is None


class TestRecordRunOutcome:
    async def test_failed_run_creates_session_notification(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="failed",
            duration_s=3,
            attached=True,
            started_at=STARTED_AT,
        )
        assert notification is not None
        assert notification.type == Notification.TYPE_CHAT_RUN_FAILED
        assert notification.reference_id == test_session.id
        assert notification.reference_type == "session"
        assert "Test Session" in (notification.body or "")

    async def test_completed_run_with_subscriber_is_ignored(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=True,
            started_at=STARTED_AT,
        )
        assert notification is None

    async def test_long_unwatched_run_creates_notification(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
        )
        assert notification is not None
        assert notification.type == Notification.TYPE_CHAT_RUN_COMPLETED

    async def test_same_run_is_recorded_once(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user)
        kwargs = dict(
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="failed",
            duration_s=3,
            attached=True,
            started_at=STARTED_AT,
        )
        first = await record_run_outcome(db_session, **kwargs)
        second = await record_run_outcome(db_session, **kwargs)
        assert first is not None
        assert second is None


class TestRunIdDedupe:
    """Issue #793 — the run id is the idempotency key for run records."""

    async def test_client_record_after_server_catch_up_is_a_noop(
        self, db_session, test_user, test_session
    ):
        """Server catch-up first, then the browser's POST — one record."""
        from src.services.run_notifications import record_notified_outcome

        await _set_prefs(db_session, test_user)
        first = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
            run_id="run-server-first",
        )
        second = await record_notified_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            started_at=STARTED_AT,
            run_id="run-server-first",
        )
        assert first is not None
        assert second is None

    async def test_server_catch_up_after_client_record_is_a_noop(
        self, db_session, test_user, test_session
    ):
        """Browser first, then the server teardown — one record."""
        from src.services.run_notifications import record_notified_outcome

        await _set_prefs(db_session, test_user)
        first = await record_notified_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            started_at=STARTED_AT,
            run_id="run-client-first",
        )
        second = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
            run_id="run-client-first",
        )
        assert first is not None
        assert second is None

    async def test_dedupes_without_a_started_at(
        self, db_session, test_user, test_session
    ):
        """The reported bug: the polling path sent no ``started_at``."""
        from src.services.run_notifications import record_notified_outcome

        await _set_prefs(db_session, test_user)
        first = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=None,
            run_id="run-no-timestamp",
        )
        second = await record_notified_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            started_at=None,
            run_id="run-no-timestamp",
        )
        assert first is not None
        assert second is None

    async def test_a_different_run_in_the_same_session_is_recorded(
        self, db_session, test_user, test_session
    ):
        """A second run in the same session must still notify."""
        await _set_prefs(db_session, test_user)
        first = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
            run_id="run-a",
        )
        second = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
            run_id="run-b",
        )
        assert first is not None
        assert second is not None
        assert first.id != second.id

    async def test_create_notification_with_a_duplicate_key_returns_none(
        self, db_session, test_user
    ):
        """The unique index decides the race; the session stays usable."""
        from src.services.notification_service import create_notification

        first = await create_notification(
            db_session,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            type=Notification.TYPE_CHAT_RUN_COMPLETED,
            title="Response ready",
            dedupe_key="chat_run:race",
        )
        second = await create_notification(
            db_session,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            type=Notification.TYPE_CHAT_RUN_COMPLETED,
            title="Response ready",
            dedupe_key="chat_run:race",
        )
        assert first is not None
        assert second is None

        # The savepoint rollback must not poison the caller's session.
        third = await create_notification(
            db_session,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            type=Notification.TYPE_CHAT_RUN_COMPLETED,
            title="Response ready",
            dedupe_key="chat_run:race-next",
        )
        assert third is not None


class TestUserPreferences:
    async def test_disabled_master_switch_records_nothing(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user, enabled=False)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="failed",
            duration_s=3,
            attached=True,
            started_at=STARTED_AT,
        )
        assert notification is None

    async def test_failure_toggle_off_records_nothing(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user, on_failure=False)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="failed",
            duration_s=3,
            attached=True,
            started_at=STARTED_AT,
        )
        assert notification is None

    async def test_completion_toggle_off_records_nothing(
        self, db_session, test_user, test_session
    ):
        await _set_prefs(db_session, test_user, on_completion=False)
        notification = await record_run_outcome(
            db_session,
            session_id=test_session.id,
            user_id=test_user.id,
            tenant_id=test_user.tenant_id,
            outcome="completed",
            duration_s=600,
            attached=False,
            started_at=STARTED_AT,
        )
        assert notification is None
