# =============================================================================
# PH Agent Hub — Pydantic Schemas: Notifications
# =============================================================================

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from ..core.schemas import UtcDatetime


class NotificationResponse(BaseModel):
    id: str
    type: str
    title: str
    body: str | None = None
    reference_id: str | None = None
    reference_type: str | None = None
    is_read: bool
    created_at: UtcDatetime

    model_config = {"from_attributes": True}


class NotificationListResponse(BaseModel):
    items: list[NotificationResponse]
    total: int


class UnreadCountResponse(BaseModel):
    count: int


class DeleteReadNotificationsResponse(BaseModel):
    status: str = "ok"
    deleted: int


class RecordRunNotificationRequest(BaseModel):
    """A finished run the browser already notified the user about."""

    session_id: str
    outcome: Literal["completed", "failed"]
    started_at: UtcDatetime | None = None
    run_id: str | None = None
    """The run that finished (``chat_runs.id``) — the idempotency key."""


class RecordRunNotificationResponse(BaseModel):
    status: str = "ok"
    created: bool
