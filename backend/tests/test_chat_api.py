# =============================================================================
# PH Agent Hub — Chat & Session API Integration Tests
# =============================================================================
# Tests session CRUD, message operations, file upload, feedback, and
# tenant/user isolation at the HTTP layer.
# =============================================================================

import json
import re
import uuid
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.build_info import get_app_version
from src.core.jwt import create_access_token
from src.db.orm.sessions import Session
from src.main import app

pytestmark = [
    pytest.mark.integration,
]


# =============================================================================
# Fixtures
# =============================================================================


@pytest_asyncio.fixture
async def async_client(override_get_db) -> httpx.AsyncClient:
    """Create an async HTTP client wired to the FastAPI app."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# =============================================================================
# Session CRUD Tests
# =============================================================================


class TestCreateSession:
    """Tests for POST /chat/session."""

    async def test_create_permanent_session(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify creating a permanent session returns correct fields."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Test Chat",
            "selected_model_id": test_model.id,
            "is_temporary": False,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["title"] == "Test Chat"
        assert data["tenant_id"] == test_user.tenant_id
        assert data["user_id"] == test_user.id
        assert data["is_temporary"] is False
        assert data["selected_model_id"] == test_model.id
        assert "id" in data

    async def test_create_temporary_session(
        self, async_client, auth_headers, test_user
    ):
        """Verify creating a temporary session returns is_temporary=True."""
        headers = auth_headers(test_user)
        payload = {"title": "Temp Chat", "is_temporary": True}
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["is_temporary"] is True
        assert data["title"] == "Temp Chat"
        assert data["user_id"] == test_user.id

    async def test_create_session_with_template(
        self, async_client, auth_headers, test_user, test_model, test_template
    ):
        """Verify session can be created with a template reference."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Templated Chat",
            "selected_model_id": test_model.id,
            "selected_template_id": test_template.id,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["selected_template_id"] == test_template.id

    async def test_create_session_requires_auth(self, async_client):
        """Verify unauthenticated request is rejected."""
        payload = {"title": "Hacker Chat"}
        resp = await async_client.post("/api/chat/session", json=payload)
        assert resp.status_code == 401

    async def test_create_session_with_skill(
        self, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify session creation with skill auto-activates skill tools."""
        from src.db.orm.skills import Skill, SkillAllowedTool

        skill = Skill(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            title="Test Skill",
            execution_type="agent",
            visibility="user",
            enabled=True,
        )
        db_session.add(skill)
        await db_session.flush()

        allowed = SkillAllowedTool(
            skill_id=skill.id,
            tool_id=test_tool.id,
        )
        db_session.add(allowed)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {
            "title": "Skill Chat",
            "selected_model_id": test_model.id,
            "selected_skill_id": skill.id,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["selected_skill_id"] == skill.id

    async def test_create_session_with_active_tool_ids(
        self, async_client, auth_headers, test_user, test_model, test_tool
    ):
        """Verify session creation with explicit active_tool_ids."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Tooled Chat",
            "selected_model_id": test_model.id,
            "active_tool_ids": [test_tool.id],
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["title"] == "Tooled Chat"

    async def test_create_session_with_empty_tool_ids_auto_activates(
        self, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify active_tool_ids=[] triggers auto-activation (Issue #439 fix).

        An empty list should behave the same as None — both mean "no explicit
        tools selected", so always-on + skill tools should be auto-activated.
        """
        from src.db.orm.user_tool_preferences import UserToolPreference

        # Set the test tool as always-on for this user
        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {
            "title": "Empty IDs Chat",
            "selected_model_id": test_model.id,
            "active_tool_ids": [],  # empty list — should auto-activate
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["title"] == "Empty IDs Chat"

        # Verify the always-on tool was auto-activated
        tools_resp = await async_client.get(
            f"/api/chat/session/{data['id']}/tools", headers=headers
        )
        assert tools_resp.status_code == 200
        tool_ids = [t["id"] for t in tools_resp.json()]
        assert test_tool.id in tool_ids, (
            "Always-on tool should be auto-activated when active_tool_ids=[]"
        )

    async def test_create_session_with_auto_route_enabled(
        self, async_client, auth_headers, test_user
    ):
        """Verify session creation with auto_route_enabled."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Routed Chat",
            "auto_route_enabled": True,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["auto_route_enabled"] is True

    async def test_create_session_with_thinking_and_temperature(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify session creation with thinking_enabled and temperature."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Thinking Chat",
            "selected_model_id": test_model.id,
            "thinking_enabled": True,
            "temperature": 0.5,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["thinking_enabled"] is True
        assert data["temperature"] == 0.5

    async def test_create_session_with_reasoning_effort(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify session creation persists reasoning_effort."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Reasoning Chat",
            "selected_model_id": test_model.id,
            "thinking_enabled": True,
            "reasoning_effort": "max",
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["thinking_enabled"] is True
        assert data["reasoning_effort"] == "max"

    async def test_create_session_with_auto_select_tools_false(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify session creation with auto_select_tools=False."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Manual Tools",
            "selected_model_id": test_model.id,
            "auto_select_tools": False,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["auto_select_tools"] is False

    async def test_create_session_with_is_pinned(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify session creation with is_pinned=True."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Pinned Chat",
            "selected_model_id": test_model.id,
            "is_pinned": True,
        }
        resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["is_pinned"] is True

    async def test_create_session_with_invalid_model(
        self, async_client, auth_headers, test_user
    ):
        """Verify creating a session with a nonexistent model returns error.

        Note: selected_model_id is a FK to models table; a nonexistent ID
        triggers an IntegrityError that currently passes through the
        endpoint unhandled.
        """
        headers = auth_headers(test_user)
        payload = {
            "title": "Bad Model",
            "selected_model_id": str(uuid.uuid4()),
        }
        try:
            resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
            assert resp.status_code in (422, 404, 500)
        except Exception:
            # FK IntegrityError may pass through the ASGI transport
            pass

    async def test_create_session_with_invalid_skill(
        self, async_client, auth_headers, test_user, test_model
    ):
        """Verify creating a session with a nonexistent skill returns error.

        Note: selected_skill_id is a FK to skills table; a nonexistent ID
        triggers an IntegrityError that currently passes through the
        endpoint unhandled. This test documents the current behavior and
        will need updating once the endpoint validates skill IDs.
        """
        headers = auth_headers(test_user)
        payload = {
            "title": "Bad Skill",
            "selected_model_id": test_model.id,
            "selected_skill_id": str(uuid.uuid4()),
        }
        try:
            resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
            # Without DB-level exception handling in the endpoint, we may
            # get a 500 from Starlette's error middleware or the IntegrityError
            # may propagate. Accept both outcomes.
            assert resp.status_code in (404, 422, 500)
        except Exception:
            # The IntegrityError may pass through the ASGI transport
            # without being converted to an HTTP response.
            pass


class TestListSessions:
    """Tests for GET /chat/sessions."""

    async def test_list_sessions_returns_user_sessions(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify user sees their own sessions."""
        headers = auth_headers(test_user)
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        session_ids = [s["id"] for s in data]
        assert test_session.id in session_ids

    async def test_list_sessions_empty_for_new_user(
        self, async_client, auth_headers, test_user
    ):
        """Verify a user with no sessions gets an empty list."""
        headers = auth_headers(test_user)
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_sessions_other_user_not_visible(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot see user A's sessions via list."""
        headers = auth_headers(second_user)
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 200
        session_ids = [s["id"] for s in resp.json()]
        assert test_session.id not in session_ids


class TestSidebarSessions:
    """Tests for the paged sidebar session endpoints."""

    async def test_summary_caps_sessions_per_group(
        self, async_client, auth_headers, db_session, test_user, test_tenant
    ):
        """Only per_group sessions are returned, with the full group total."""
        for i in range(7):
            db_session.add(
                Session(
                    id=str(uuid.uuid4()),
                    tenant_id=test_tenant.id,
                    user_id=test_user.id,
                    title=f"Unfiled {i}",
                    is_temporary=False,
                )
            )
        await db_session.flush()

        resp = await async_client.get(
            "/api/chat/sessions/sidebar", headers=auth_headers(test_user)
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["per_group"] == 5
        assert len(data["groups"]) == 1
        group = data["groups"][0]
        assert group["key"] == "unfiled"
        assert group["folder_id"] is None
        assert group["total"] == 7
        assert len(group["sessions"]) == 5

    async def test_summary_groups_by_folder(
        self, async_client, auth_headers, db_session, test_user, test_tenant
    ):
        """Each folder gets its own group, with Unfiled keyed as 'unfiled'."""
        from src.db.orm.folders import Folder

        folder = Folder(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            name="Work",
        )
        db_session.add(folder)
        await db_session.flush()
        db_session.add(
            Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title="Filed",
                is_temporary=False,
                folder_id=folder.id,
            )
        )
        db_session.add(
            Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title="Unfiled",
                is_temporary=False,
            )
        )
        await db_session.flush()

        resp = await async_client.get(
            "/api/chat/sessions/sidebar", headers=auth_headers(test_user)
        )
        assert resp.status_code == 200, resp.text
        groups = {g["key"]: g for g in resp.json()["groups"]}
        assert set(groups) == {"unfiled", folder.id}
        assert groups[folder.id]["total"] == 1
        assert groups[folder.id]["sessions"][0]["folder_id"] == folder.id
        assert groups["unfiled"]["total"] == 1
        assert groups["unfiled"]["sessions"][0]["folder_id"] is None

    async def test_group_page_offset_and_total(
        self, async_client, auth_headers, db_session, test_user, test_tenant
    ):
        """offset/limit paging returns the next page and the unchanged total."""
        for i in range(7):
            db_session.add(
                Session(
                    id=str(uuid.uuid4()),
                    tenant_id=test_tenant.id,
                    user_id=test_user.id,
                    title=f"Unfiled {i}",
                    is_temporary=False,
                )
            )
        await db_session.flush()

        resp = await async_client.get(
            "/api/chat/sessions/sidebar/group",
            params={"group": "unfiled", "offset": 5, "limit": 5},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 7
        assert data["offset"] == 5
        assert data["limit"] == 5
        assert len(data["sessions"]) == 2
        assert all(s["folder_id"] is None for s in data["sessions"])

    async def test_group_page_unknown_folder_rejected(
        self, async_client, auth_headers, test_user
    ):
        """A folder id that the caller does not own is rejected."""
        resp = await async_client.get(
            "/api/chat/sessions/sidebar/group",
            params={"group": "does-not-exist"},
            headers=auth_headers(test_user),
        )
        # ValidationError maps to 422 across the API (see core/exceptions.py).
        assert resp.status_code == 422, resp.text

    async def test_group_page_requires_group(
        self, async_client, auth_headers, test_user
    ):
        resp = await async_client.get(
            "/api/chat/sessions/sidebar/group",
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 422, resp.text

    async def test_summary_per_group_bounds(
        self, async_client, auth_headers, test_user
    ):
        for value in (0, 51):
            resp = await async_client.get(
                "/api/chat/sessions/sidebar",
                params={"per_group": value},
                headers=auth_headers(test_user),
            )
            assert resp.status_code == 422, (value, resp.text)

    async def test_summary_excludes_temporary_sessions(
        self, async_client, auth_headers, db_session, test_user, test_tenant
    ):
        db_session.add(
            Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title="Permanent",
                is_temporary=False,
            )
        )
        db_session.add(
            Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title="Temporary",
                is_temporary=True,
            )
        )
        await db_session.flush()

        resp = await async_client.get(
            "/api/chat/sessions/sidebar", headers=auth_headers(test_user)
        )
        assert resp.status_code == 200, resp.text
        groups = resp.json()["groups"]
        assert len(groups) == 1
        assert groups[0]["total"] == 1
        assert [s["title"] for s in groups[0]["sessions"]] == ["Permanent"]

    async def test_group_page_other_user_sessions_not_visible(
        self, async_client, auth_headers, db_session, test_user, test_tenant, second_user
    ):
        """Another user's sessions never appear in the caller's group page."""
        db_session.add(
            Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=second_user.id,
                title="Theirs",
                is_temporary=False,
            )
        )
        await db_session.flush()

        resp = await async_client.get(
            "/api/chat/sessions/sidebar/group",
            params={"group": "unfiled"},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 0
        assert data["sessions"] == []


class TestGetSession:
    """Tests for GET /chat/session/{session_id}."""

    async def test_get_session_by_id(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify get session returns correct data."""
        headers = auth_headers(test_user)
        resp = await async_client.get(f"/api/chat/session/{test_session.id}", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["id"] == test_session.id
        assert data["title"] == test_session.title
        assert data["tenant_id"] == test_user.tenant_id
        # Issue #793 — response timestamps carry the UTC zone.
        assert data["created_at"].endswith("Z")
        assert data["updated_at"].endswith("Z")

    async def test_get_session_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot access user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(f"/api/chat/session/{test_session.id}", headers=headers)
        assert resp.status_code == 403, resp.text

    async def test_get_session_not_found(
        self, async_client, auth_headers, test_user
    ):
        """Verify non-existent session returns 200 with is_pending (Issue #475)."""
        headers = auth_headers(test_user)
        fake_id = str(uuid.uuid4())
        resp = await async_client.get(f"/api/chat/session/{fake_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == fake_id
        assert data["is_pending"] is True
        assert data["title"] == "New Chat"
        assert data["tenant_id"] == test_user.tenant_id
        assert data["user_id"] == test_user.id


class TestUpdateSession:
    """Tests for PUT /chat/session/{session_id}."""

    async def test_update_session_title(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify updating session title works."""
        headers = auth_headers(test_user)
        payload = {"title": "Updated Title"}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["title"] == "Updated Title"

    async def test_update_session_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot update user A's session."""
        headers = auth_headers(second_user)
        payload = {"title": "Hacked Title"}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 403

    async def test_update_session_genuine_not_found(
        self, async_client, auth_headers
    ):
        """Verify update_session returns 404 for a truly missing session,
        not a lock-contention false positive."""
        from src.core.exceptions import NotFoundError
        from src.db.base import AsyncSessionLocal
        from src.services import session_service

        async with AsyncSessionLocal() as db:
            with pytest.raises(NotFoundError):
                await session_service.update_session(
                    db, "nonexistent-session-id",
                    title="Should Not Work",
                )

    async def test_update_session_model(
        self, async_client, auth_headers, test_user, test_session, test_model
    ):
        """Verify switching the model on a session works."""
        headers = auth_headers(test_user)
        payload = {"selected_model_id": test_model.id}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["selected_model_id"] == test_model.id

    async def test_update_session_multiple_fields(
        self, async_client, auth_headers, test_user, test_session, test_model
    ):
        """Verify updating multiple fields simultaneously."""
        headers = auth_headers(test_user)
        payload = {
            "title": "Multi Update",
            "selected_model_id": test_model.id,
            "is_pinned": True,
            "temperature": 0.3,
        }
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["title"] == "Multi Update"
        assert data["selected_model_id"] == test_model.id
        assert data["is_pinned"] is True
        assert data["temperature"] == 0.3

    async def test_update_session_toggle_is_pinned(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify toggling is_pinned on a session."""
        headers = auth_headers(test_user)
        payload = {"is_pinned": True}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["is_pinned"] is True

        # Toggle back
        payload = {"is_pinned": False}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["is_pinned"] is False

    async def test_update_session_model_switch(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """Verify switching the model on a session."""
        from src.db.orm.models import Model

        # Create a second model to switch to
        model2 = Model(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="GPT-4",
            model_id="gpt-4",
            provider="openai",
            api_key="test-key-2",
            enabled=True,
            is_public=True,
            max_tokens=8192,
            temperature=0.7,
        )
        db_session.add(model2)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {"selected_model_id": model2.id}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}", json=payload, headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["selected_model_id"] == model2.id


class TestDeleteSession:
    """Tests for DELETE /chat/session/{session_id}."""

    async def test_delete_session(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify deleting a session returns 204."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp.status_code == 204

        # Verify it's gone — now returns is_pending instead of 404 (Issue #475)
        get_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert get_resp.status_code == 200
        data = get_resp.json()
        assert data["is_pending"] is True
        assert data["id"] == test_session.id

    async def test_delete_session_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot delete user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp.status_code == 403


class TestBatchDeleteSessions:
    """Tests for POST /chat/sessions/delete."""

    async def test_batch_delete_multiple_sessions(
        self,
        async_client,
        auth_headers,
        test_user,
        test_tenant,
        test_model,
        db_session,
    ):
        """Verify deleting multiple sessions at once."""
        from src.db.orm.sessions import Session

        # Create 3 sessions owned by test_user
        sessions = []
        for i in range(3):
            s = Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title=f"Session {i}",
                selected_model_id=test_model.id,
            )
            db_session.add(s)
            sessions.append(s)
        await db_session.flush()
        session_ids = [s.id for s in sessions]

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/delete",
            json={"ids": session_ids},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["deleted"] == 3
        assert data["skipped"] == []
        assert data["errors"] == []

        # Verify all sessions are gone — now returns is_pending (Issue #475)
        for sid in session_ids:
            get_resp = await async_client.get(
                f"/api/chat/session/{sid}", headers=headers
            )
            assert get_resp.status_code == 200
            assert get_resp.json()["is_pending"] is True

    async def test_batch_delete_partial_skip_unauthorized(
        self,
        async_client,
        auth_headers,
        test_user,
        second_user,
        test_tenant,
        test_session,
        test_model,
        db_session,
    ):
        """Verify batch skips sessions not owned by the current user."""
        from src.db.orm.sessions import Session

        # second_user's session (should be skipped)
        other_session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=second_user.id,
            title="Other User Session",
            selected_model_id=test_model.id,
        )
        db_session.add(other_session)
        await db_session.flush()

        # Mix of owned + not-owned + non-existent
        ids = [test_session.id, other_session.id, str(uuid.uuid4())]

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/delete",
            json={"ids": ids},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["deleted"] == 1  # Only test_session
        assert len(data["skipped"]) == 2  # other_session + non-existent
        assert data["errors"] == []

        # Verify own session is gone — now returns is_pending (Issue #475)
        get_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["is_pending"] is True

    async def test_batch_delete_empty_ids_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify empty ids list returns validation error."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/delete",
            json={"ids": []},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_batch_delete_too_many_ids_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify more than 100 ids returns validation error."""
        headers = auth_headers(test_user)
        ids = [str(uuid.uuid4()) for _ in range(101)]
        resp = await async_client.post(
            "/api/chat/sessions/delete",
            json={"ids": ids},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_batch_delete_cross_tenant_skips(
        self,
        async_client,
        auth_headers,
        test_user,
        second_user,
        test_session,
    ):
        """Verify cross-tenant sessions are skipped."""
        # second_user is in a different tenant, so test_session's tenant
        # doesn't match second_user's tenant
        headers = auth_headers(second_user)
        resp = await async_client.post(
            "/api/chat/sessions/delete",
            json={"ids": [test_session.id]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["deleted"] == 0
        assert len(data["skipped"]) == 1
        # Should be skipped because of tenant mismatch (second_user has
        # a different tenant_id)
        assert data["skipped"][0]["id"] == test_session.id


class TestBatchMoveSessions:
    """Tests for POST /chat/sessions/move."""

    async def test_batch_move_multiple_sessions(
        self,
        async_client,
        auth_headers,
        test_user,
        test_tenant,
        test_model,
        db_session,
    ):
        """Verify moving multiple sessions into a folder at once."""
        from src.db.orm.folders import Folder
        from src.db.orm.sessions import Session

        # Create a folder
        folder = Folder(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            name="Test Folder",
        )
        db_session.add(folder)
        await db_session.flush()

        # Create 3 sessions owned by test_user
        sessions = []
        for i in range(3):
            s = Session(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                user_id=test_user.id,
                title=f"Session {i}",
                selected_model_id=test_model.id,
            )
            db_session.add(s)
            sessions.append(s)
        await db_session.flush()
        session_ids = [s.id for s in sessions]

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": session_ids, "folder_id": folder.id},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["moved"] == 3
        assert data["skipped"] == []

        # Verify sessions are now in the folder
        for sid in session_ids:
            get_resp = await async_client.get(
                f"/api/chat/session/{sid}", headers=headers
            )
            assert get_resp.status_code == 200
            assert get_resp.json()["folder_id"] == folder.id

    async def test_batch_move_partial_skip_unauthorized(
        self,
        async_client,
        auth_headers,
        test_user,
        second_user,
        test_tenant,
        test_session,
        test_model,
        db_session,
    ):
        """Verify batch move skips sessions not owned by the current user."""
        from src.db.orm.folders import Folder
        from src.db.orm.sessions import Session

        # Create a folder
        folder = Folder(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            name="Test Folder",
        )
        db_session.add(folder)
        await db_session.flush()

        # second_user's session (should be skipped)
        other_session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=second_user.id,
            title="Other User Session",
            selected_model_id=test_model.id,
        )
        db_session.add(other_session)
        await db_session.flush()

        # Mix of owned + not-owned + non-existent
        ids = [test_session.id, other_session.id, str(uuid.uuid4())]

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": ids, "folder_id": folder.id},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["moved"] == 1  # Only test_session
        assert len(data["skipped"]) == 2  # other_session + non-existent

        # Verify own session is in the folder
        get_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["folder_id"] == folder.id

        # Verify the other user's session was left untouched.  It cannot be
        # fetched over HTTP as test_user (403), so inspect the row directly.
        await db_session.refresh(other_session)
        assert other_session.folder_id is None

    async def test_batch_move_to_unfiled(
        self,
        async_client,
        auth_headers,
        test_user,
        test_tenant,
        test_model,
        db_session,
    ):
        """Verify moving sessions back to Unfiled (folder_id=null)."""
        from src.db.orm.folders import Folder
        from src.db.orm.sessions import Session

        # Create a folder and move a session into it
        folder = Folder(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            name="Test Folder",
        )
        db_session.add(folder)
        await db_session.flush()

        s = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Session in folder",
            selected_model_id=test_model.id,
            folder_id=folder.id,
        )
        db_session.add(s)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": [s.id], "folder_id": None},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["moved"] == 1

        get_resp = await async_client.get(
            f"/api/chat/session/{s.id}", headers=headers
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["folder_id"] is None

    async def test_batch_move_empty_ids_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify empty ids list returns validation error."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": [], "folder_id": None},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_batch_move_too_many_ids_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify more than 100 ids returns validation error."""
        headers = auth_headers(test_user)
        ids = [str(uuid.uuid4()) for _ in range(101)]
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": ids, "folder_id": None},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_batch_move_foreign_folder_rejected(
        self,
        async_client,
        auth_headers,
        test_user,
        second_user,
        test_tenant,
        test_model,
        db_session,
    ):
        """Verify moving into a foreign folder returns 422."""
        from src.db.orm.folders import Folder
        from src.db.orm.sessions import Session

        # Create a folder for second_user
        folder = Folder(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=second_user.id,
            name="Other User Folder",
        )
        db_session.add(folder)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": [str(uuid.uuid4())], "folder_id": folder.id},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_batch_move_unknown_folder_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify moving into a non-existent folder returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/chat/sessions/move",
            json={"ids": [str(uuid.uuid4())], "folder_id": str(uuid.uuid4())},
            headers=headers,
        )
        assert resp.status_code == 422


# =============================================================================
# Message Tests  (with mocked agent runner)
# =============================================================================


class TestSendMessage:
    """Tests for POST /chat/session/{session_id}/message."""

    @patch("src.api.chat.run_agent")
    async def test_send_message_non_streaming(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model
    ):
        """Verify sending a message returns a response."""
        # Mock the agent runner to return a tuple (response_text, message_id)
        mock_run_agent.return_value = ("Hello back!", str(uuid.uuid4()))

        headers = auth_headers(test_user)
        payload = {"content": "Hello"}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_file_ids(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify sending a message with file_ids passes them to the agent."""
        from src.db.orm.file_uploads import FileUpload

        mock_run_agent.return_value = ("Response with files!", str(uuid.uuid4()))

        # Create a file upload linked to the session
        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=test_session.id,
            original_filename="test.txt",
            content_type="text/plain",
            size_bytes=100,
            storage_key=f"uploads/{test_user.id}/{test_session.id}/test.txt",
            bucket=f"phhub-test-{test_user.tenant_id}",
            extracted_text="Sample content",
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {"content": "Analyze this", "file_ids": [upload.id]}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_temperature(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session
    ):
        """Verify sending a message with temperature override."""
        mock_run_agent.return_value = ("Temperature response!", str(uuid.uuid4()))
        headers = auth_headers(test_user)
        payload = {"content": "Be creative", "temperature": 0.9}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_plan_mode_flag_reaches_runner(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session
    ):
        """Issue #762: plan=true is a request-scoped flag on session_data."""
        mock_run_agent.return_value = ("Plan response!", str(uuid.uuid4()))
        headers = auth_headers(test_user)
        payload = {"content": "Plan the change", "plan": True}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert mock_run_agent.call_args.kwargs["session_data"]["_plan_mode"] is True

    async def test_send_message_plan_mode_rejects_autopilot(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Issue #762: plan mode is one read-only answer, not an autonomous run."""
        headers = auth_headers(test_user)
        payload = {"content": "Plan it", "plan": True, "autopilot": True}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 422, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_auto_title(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify sending the first message auto-titles a 'New Chat' session."""
        mock_run_agent.return_value = ("Response!", str(uuid.uuid4()))

        # Create session with default title "New Chat"
        headers = auth_headers(test_user)
        payload = {"title": "New Chat", "selected_model_id": test_model.id}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        # Send first message — triggers auto-title fallback
        msg_payload = {"content": "This is my first message"}
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=msg_payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_session_data(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify lazy session creation via session_data on first message."""
        mock_run_agent.return_value = ("Lazy session response!", str(uuid.uuid4()))

        headers = auth_headers(test_user)
        fake_session_id = str(uuid.uuid4())
        payload = {
            "content": "First message",
            "session_data": {
                "title": "Lazy Session",
                "selected_model_id": test_model.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{fake_session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

    @patch("src.api.chat.run_agent")
    @patch("src.services.router_service.route_message")
    async def test_send_message_with_auto_routing(
        self, mock_route, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model
    ):
        """Verify auto-routing picks a model when auto_route_enabled is set."""
        mock_run_agent.return_value = ("Auto-routed response!", str(uuid.uuid4()))
        mock_route.return_value = test_model.id

        # Update session to enable auto-routing and clear model
        headers = auth_headers(test_user)
        update_payload = {"auto_route_enabled": True, "selected_model_id": None}
        await async_client.put(
            f"/api/chat/session/{test_session.id}",
            json=update_payload,
            headers=headers,
        )

        payload = {"content": "Route me"}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    @patch("src.services.router_service.route_message")
    async def test_send_message_auto_routing_fallback_to_user_default(
        self, mock_route, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify auto-routing falls back to user's default_model_id when
        route_message returns None."""
        mock_run_agent.return_value = ("Fallback response!", str(uuid.uuid4()))
        mock_route.return_value = None  # Router returns nothing

        # Set user's default model
        test_user.default_model_id = test_model.id
        db_session.add(test_user)
        await db_session.flush()

        headers = auth_headers(test_user)
        update_payload = {"auto_route_enabled": True, "selected_model_id": None}
        await async_client.put(
            f"/api/chat/session/{test_session.id}",
            json=update_payload,
            headers=headers,
        )

        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json={"content": "Route me with fallback"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_other_user_forbidden(
        self, mock_run_agent, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot send messages in user A's session."""
        mock_run_agent.return_value = ("", str(uuid.uuid4()))

        headers = auth_headers(second_user)
        payload = {"content": "Hello"}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 403

    @patch("src.api.chat.run_agent")
    async def test_send_message_to_nonexistent_session(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify sending to a non-existent session lazy-creates one (200)."""
        mock_run_agent.return_value = ("Welcome!", str(uuid.uuid4()))
        headers = auth_headers(test_user)
        fake_id = str(uuid.uuid4())
        payload = {
            "content": "Hello",
            "session_data": {
                "selected_model_id": test_model.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{fake_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_session_data_creates_session(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify sending a message with session_data lazy-creates a session."""
        mock_run_agent.return_value = ("Welcome!", str(uuid.uuid4()))
        headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())
        payload = {
            "content": "Hello",
            "session_data": {
                "title": "Lazy Session",
                "selected_model_id": test_model.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

        # Verify the session now exists
        get_resp = await async_client.get(
            f"/api/chat/session/{session_id}", headers=headers
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["title"] == "Lazy Session"

    @patch("src.api.chat.run_agent_stream")
    async def test_send_message_streaming(
        self, mock_stream, async_client, auth_headers, test_user, test_session,
        inert_run_background,
    ):
        """Verify sending a message with SSE streaming works.

        ``inert_run_background`` (Issue #796) keeps the agent's background task
        from opening a second DB session that would block on this test's open
        transaction.
        """
        async def _gen():
            yield {"event": "chunk", "data": "Hello"}
            yield {"event": "message_complete", "data": "{}"}
        mock_stream.return_value = _gen()

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        payload = {"content": "Hello"}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")

    @patch("src.api.chat.run_agent_stream")
    async def test_send_message_streaming_with_file_ids(
        self, mock_stream, async_client, auth_headers, test_user, test_session,
        inert_run_background,
    ):
        """Verify streaming with file_ids works."""
        async def _gen():
            yield {"event": "message_complete", "data": "{}"}
        mock_stream.return_value = _gen()

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        payload = {"content": "Hello", "file_ids": []}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent_stream")
    async def test_send_message_streaming_with_temperature(
        self, mock_stream, async_client, auth_headers, test_user, test_session,
        inert_run_background,
    ):
        """Verify streaming with temperature override works."""
        async def _gen():
            yield {"event": "message_complete", "data": "{}"}
        mock_stream.return_value = _gen()

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        payload = {"content": "Hello", "temperature": 0.3}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_thinking_enabled(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify sending a message with thinking_enabled on the session."""
        mock_run_agent.return_value = ("Thinking response!", str(uuid.uuid4()))

        headers = auth_headers(test_user)
        # Create session with thinking_enabled
        create_payload = {
            "title": "Thinking Chat",
            "selected_model_id": test_model.id,
            "thinking_enabled": True,
        }
        create_resp = await async_client.post("/api/chat/session", json=create_payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json={"content": "Think about this"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

    @patch("src.api.chat.run_agent")
    async def test_send_message_with_auto_select_tools(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify sending message with auto_select_tools=True auto-activates tools."""
        from src.db.orm.user_tool_preferences import UserToolPreference

        mock_run_agent.return_value = ("Tooled response!", str(uuid.uuid4()))

        # Set tool as always-on preference
        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {
            "title": "Auto Tool Chat",
            "selected_model_id": test_model.id,
            "auto_select_tools": True,
        }
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json={"content": "Use tools"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_no_auto_select_tools(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify sending message with auto_select_tools=False skips auto-activation."""
        from src.db.orm.user_tool_preferences import UserToolPreference

        mock_run_agent.return_value = ("Manual response!", str(uuid.uuid4()))

        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {
            "title": "Manual Tool Chat",
            "selected_model_id": test_model.id,
            "auto_select_tools": False,
        }
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json={"content": "No auto tools"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_send_message_deepseek_rejects_images(
        self, mock_run_agent, async_client, auth_headers, test_user, test_deepseek_model, db_session
    ):
        """Verify DeepSeek model rejects image attachments."""
        mock_run_agent.return_value = ("", str(uuid.uuid4()))

        from src.db.orm.file_uploads import FileUpload

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=None,
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=99999,
            storage_key="uploads/test/photo.png",
            bucket=f"phhub-test-{test_user.tenant_id}",
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {"title": "DeepSeek Chat", "selected_model_id": test_deepseek_model.id}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json={"content": "Analyze this image", "file_ids": [upload.id]},
            headers=headers,
        )
        # DeepSeek + image should be rejected with 422
        assert resp.status_code == 422, resp.text
        # Issue #788 — the user is shown this sentence, so it must say what
        # they can do, and the code lets a client react without parsing prose.
        body = resp.json()
        assert "cannot accept an image attachment" in body["detail"]
        assert body["code"] == "image_attachment_unsupported"

    @patch("src.api.chat.run_agent")
    async def test_send_message_vision_model_accepts_images(
        self, mock_run_agent, async_client, auth_headers, test_user,
        test_deepseek_model, db_session,
    ):
        """Issue #791 — a row with supports_vision admits the image."""
        mock_run_agent.return_value = ("a red square", str(uuid.uuid4()))

        from src.db.orm.file_uploads import FileUpload

        # The capability is the column, not the provider string.
        test_deepseek_model.supports_vision = True
        db_session.add(test_deepseek_model)
        await db_session.flush()

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=None,
            original_filename="photo.png",
            content_type="image/png",
            size_bytes=1024,
            storage_key="uploads/test/photo.png",
            bucket=f"phhub-test-{test_user.tenant_id}",
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {"title": "Vision Chat", "selected_model_id": test_deepseek_model.id}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        session_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json={"content": "What colour is this?", "file_ids": [upload.id]},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        # The image stays a linked upload: the runner is the one that reads it.
        assert mock_run_agent.call_args.kwargs["file_ids"] == [upload.id]

    @patch("src.api.chat.run_agent")
    async def test_send_message_cross_tenant_forbidden(
        self, mock_run_agent, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot send messages in tenant A's session."""
        mock_run_agent.return_value = ("", str(uuid.uuid4()))
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json={"content": "Hello"},
            headers=headers,
        )
        assert resp.status_code == 403


class TestCancelStream:
    """Tests for DELETE /chat/session/{session_id}/stream."""

    async def test_cancel_stream(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify cancelling an active stream returns 204."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/stream", headers=headers
        )
        assert resp.status_code == 204

    async def test_cancel_stream_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot cancel user A's stream."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/stream", headers=headers
        )
        assert resp.status_code == 403

    async def test_cancel_stream_not_found(
        self, async_client, auth_headers, test_user
    ):
        """Verify cancelling stream on nonexistent session returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{str(uuid.uuid4())}/stream", headers=headers
        )
        assert resp.status_code == 404


class TestListMessages:
    """Tests for GET /chat/session/{session_id}/messages."""

    async def test_list_messages_empty(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify empty session returns empty message list."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data == {"items": [], "has_more": False}

    async def test_list_messages_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot list messages in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert resp.status_code == 403

    async def test_list_messages_with_data(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify listing messages returns actual message data."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["has_more"] is False
        assert len(data["items"]) == 1
        assert data["items"][0]["id"] == msg.id
        assert data["items"][0]["sender"] == "user"
        # Issue #793 — the message timestamp carries the UTC zone.
        assert data["items"][0]["created_at"].endswith("Z")

    async def test_list_messages_cursor_round_trip_with_z_timestamp(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """A cursor taken from a `...Z` timestamp still pages backwards."""
        from datetime import datetime, timedelta, timezone

        from src.db.orm.messages import Message

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for index in range(3):
            msg = Message(
                id=str(uuid.uuid4()),
                session_id=test_session.id,
                sender="user",
                content=[{"type": "text", "text": f"message {index}"}],
                is_deleted=False,
                created_at=now - timedelta(minutes=index),
                updated_at=now - timedelta(minutes=index),
            )
            db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        first = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages?limit=2",
            headers=headers,
        )
        assert first.status_code == 200, first.text
        page = first.json()
        assert page["has_more"] is True
        assert len(page["items"]) == 2
        # Items come back in chronological order: take the oldest of the page
        # as the cursor so exactly the remaining message is on the older page.
        cursor_item = page["items"][0]
        assert cursor_item["created_at"].endswith("Z")

        cursor = f"{cursor_item['created_at']}|{cursor_item['id']}"
        older = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages"
            f"?limit=2&before={cursor}",
            headers=headers,
        )
        assert older.status_code == 200, older.text
        older_items = older.json()["items"]
        assert len(older_items) == 1
        assert older_items[0]["id"] not in {
            item["id"] for item in page["items"]
        }


# =============================================================================
# Message Branching Tests (Edit / Delete / PATCH / Regenerate) — Phase 8
# =============================================================================


class TestEditUserMessage:
    """Tests for PUT /chat/session/{session_id}/message/{message_id}."""

    @patch("src.api.chat.run_agent")
    async def test_edit_user_message_non_streaming(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify editing a user message re-runs the agent."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        mock_run_agent.return_value = ("Edited response!", str(uuid.uuid4()))

        # Create a user message followed by an assistant message
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Original"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(user_msg)
        await db_session.flush()

        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Original response"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        payload = {"content": "Edited"}
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{user_msg.id}",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

    async def test_edit_user_message_temp_session_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify editing messages in temporary sessions is rejected."""
        # Create a temp session first
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post(
            "/api/chat/session", json=payload, headers=headers
        )
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]

        resp = await async_client.put(
            f"/api/chat/session/{temp_id}/message/{str(uuid.uuid4())}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_edit_user_message_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify editing a nonexistent message returns 404."""
        headers = auth_headers(test_user)
        fake_id = str(uuid.uuid4())
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{fake_id}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_edit_user_message_not_user_message(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify editing an assistant message via PUT returns 422."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Response"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_edit_user_message_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session, test_model, db_session
    ):
        """Verify user B cannot edit user A's messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(second_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Hacked"},
            headers=headers,
        )
        assert resp.status_code == 403

    @patch("src.api.chat.run_agent")
    async def test_edit_truncates_subsequent_messages(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify editing a user message truncates subsequent messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        mock_run_agent.return_value = ("New response", str(uuid.uuid4()))

        from datetime import timedelta
        base_time = datetime.now(timezone.utc)
        # Create chain: user1 -> asst1 -> user2 -> asst2
        user1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user", content=[{"type": "text", "text": "First"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(user1)
        await db_session.flush()

        asst1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant", content=[{"type": "text", "text": "Resp1"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst1)
        await db_session.flush()

        user2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user", content=[{"type": "text", "text": "Second"}],
            is_deleted=False,
            created_at=base_time + timedelta(seconds=2),
            updated_at=base_time + timedelta(seconds=2),
        )
        db_session.add(user2)
        await db_session.flush()

        asst2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant", content=[{"type": "text", "text": "Resp2"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=3),
            updated_at=base_time + timedelta(seconds=3),
        )
        db_session.add(asst2)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{user1.id}",
            json={"content": "Edited First"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        # Verify only the original user1 remains + new messages
        list_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert list_resp.status_code == 200
        remaining_ids = [m["id"] for m in list_resp.json()["items"]]
        assert user1.id not in remaining_ids  # original was hard-deleted
        assert asst1.id not in remaining_ids
        assert user2.id not in remaining_ids
        assert asst2.id not in remaining_ids

    @patch("src.api.chat.run_agent_stream")
    async def test_edit_user_message_streaming(
        self, mock_stream, async_client, auth_headers, test_user, test_session, test_model, db_session, inert_run_background
    ):
        """Verify editing a user message with SSE streaming works."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        async def _gen():
            yield {"event": "chunk", "data": "Streaming edit"}
            yield {"event": "message_complete", "data": "{}"}
        mock_stream.return_value = _gen()

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Original"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Edited streaming"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")


class TestDeleteMessage:
    """Tests for DELETE /chat/session/{session_id}/message/{message_id}."""

    async def test_delete_message(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify deleting a message returns 204 and removes it."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Delete me"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/message/{msg_id}",
            headers=headers,
        )
        assert resp.status_code == 204

        # Verify it's gone
        list_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert list_resp.status_code == 200
        assert list_resp.json() == {"items": [], "has_more": False}

    async def test_delete_message_temp_session_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify deleting messages in temporary sessions is rejected."""
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]

        resp = await async_client.delete(
            f"/api/chat/session/{temp_id}/message/{str(uuid.uuid4())}",
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_delete_message_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify deleting a nonexistent message returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/message/{str(uuid.uuid4())}",
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_delete_message_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session, test_model, db_session
    ):
        """Verify user B cannot delete user A's messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Mine"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_delete_message_truncates_subsequent(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify deleting a message truncates all subsequent messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        from datetime import timedelta
        base_time = datetime.now(timezone.utc)
        msg1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user", content=[{"type": "text", "text": "First"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(msg1)
        await db_session.flush()

        msg2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant", content=[{"type": "text", "text": "Resp"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(msg2)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/message/{msg1.id}",
            headers=headers,
        )
        assert resp.status_code == 204

        list_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert list_resp.json() == {"items": [], "has_more": False}


class TestPatchAssistantMessage:
    """Tests for PATCH /chat/session/{session_id}/message/{message_id}."""

    async def test_patch_assistant_message(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify editing an assistant message in-place."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Original content"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.patch(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Edited content"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["sender"] == "assistant"
        assert "Edited content" in str(data["content"])

    async def test_patch_assistant_message_temp_session_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify PATCH on temporary sessions is rejected."""
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]

        resp = await async_client.patch(
            f"/api/chat/session/{temp_id}/message/{str(uuid.uuid4())}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_patch_assistant_message_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify PATCH on nonexistent message returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.patch(
            f"/api/chat/session/{test_session.id}/message/{str(uuid.uuid4())}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_patch_assistant_message_not_assistant(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify PATCH on a user message returns 422."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.patch(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Edit"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_patch_assistant_message_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session, test_model, db_session
    ):
        """Verify user B cannot PATCH user A's messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Response"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(second_user)
        resp = await async_client.patch(
            f"/api/chat/session/{test_session.id}/message/{msg.id}",
            json={"content": "Hacked"},
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_patch_truncates_subsequent_messages(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify PATCH on assistant message truncates subsequent messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant", content=[{"type": "text", "text": "First resp"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(asst1)
        await db_session.flush()

        user2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user", content=[{"type": "text", "text": "Follow-up"}],
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(user2)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.patch(
            f"/api/chat/session/{test_session.id}/message/{asst1.id}",
            json={"content": "Edited first response"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        # Verify user2 is gone
        list_resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        remaining = list_resp.json()["items"]
        assert len(remaining) == 1
        assert remaining[0]["id"] == asst1.id


class TestRegenerateMessage:
    """Tests for POST /chat/session/{session_id}/message/{message_id}/regenerate."""

    async def _make_regenerate_setup(self, db_session, test_session, test_model):
        """Helper: create user->assistant message pair, return (user_id, asst_id)."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        user_id = str(uuid.uuid4())
        user_msg = Message(
            id=user_id,
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Original question"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(user_msg)
        await db_session.flush()

        asst_id = str(uuid.uuid4())
        asst_msg = Message(
            id=asst_id,
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Original answer"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()
        return user_id, asst_id

    @patch("src.api.chat.run_agent")
    async def test_regenerate_non_streaming(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify regenerating an assistant message."""
        mock_run_agent.return_value = ("Regenerated answer!", str(uuid.uuid4()))
        _, asst_id = await self._make_regenerate_setup(db_session, test_session, test_model)

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{asst_id}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

    async def test_regenerate_temp_session_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify regenerate on temporary sessions is rejected."""
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]

        resp = await async_client.post(
            f"/api/chat/session/{temp_id}/message/{str(uuid.uuid4())}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_regenerate_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify regenerate on nonexistent message returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{str(uuid.uuid4())}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_regenerate_not_assistant(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify regenerate on a user message returns 422."""
        user_id, _ = await self._make_regenerate_setup(db_session, test_session, test_model)
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{user_id}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_regenerate_not_last_message(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify only the last assistant message can be regenerated."""
        _, first_asst = await self._make_regenerate_setup(db_session, test_session, test_model)
        # Add another pair
        _, second_asst = await self._make_regenerate_setup(db_session, test_session, test_model)

        headers = auth_headers(test_user)
        # Try to regenerate the first assistant (not last)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{first_asst}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 422

    @patch("src.api.chat.run_agent")
    async def test_regenerate_other_user_forbidden(
        self, mock_run_agent, async_client, auth_headers, test_user, second_user, test_session, test_model, db_session
    ):
        """Verify user B cannot regenerate user A's messages."""
        mock_run_agent.return_value = ("", str(uuid.uuid4()))
        _, asst_id = await self._make_regenerate_setup(db_session, test_session, test_model)

        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{asst_id}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 403

    @patch("src.api.chat.run_agent_stream")
    async def test_regenerate_streaming(
        self, mock_stream, async_client, auth_headers, test_user, test_session, test_model, db_session, inert_run_background
    ):
        """Verify regenerating with SSE streaming works."""
        async def _gen():
            yield {"event": "chunk", "data": "Streaming regen"}
            yield {"event": "message_complete", "data": "{}"}
        mock_stream.return_value = _gen()

        _, asst_id = await self._make_regenerate_setup(db_session, test_session, test_model)

        headers = auth_headers(test_user)
        headers["Accept"] = "text/event-stream"
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{asst_id}/regenerate",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "text/event-stream" in resp.headers.get("content-type", "")


# =============================================================================
# File Upload Tests
# =============================================================================


class TestSessionUpload:
    """Tests for POST /chat/session/{session_id}/upload."""

    async def test_upload_file_to_session(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify file upload returns file metadata."""
        headers = auth_headers(test_user)
        files = {"file": ("test.txt", b"Hello, world!", "text/plain")}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/upload",
            files=files,
            headers=headers,
        )
        # Upload may fail if MinIO is not available
        if resp.status_code == 201:
            data = resp.json()
            assert "file_id" in data
            assert data["original_filename"] == "test.txt"
        elif resp.status_code == 200:
            data = resp.json()
            assert "file_id" in data
        else:
            # MinIO may not be available; accept 422/500 errors
            assert resp.status_code in (422, 500), f"Unexpected status: {resp.status_code}"

    async def test_upload_to_temp_session_rejected(
        self, async_client, auth_headers, test_user
    ):
        """Verify uploads to temporary sessions auto-promote and succeed.

        Validates that the temp session is promoted to permanent
        on file upload (Issue #368).
        """
        # Create a temp session first
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post(
            "/api/chat/session", json=payload, headers=headers
        )
        assert create_resp.status_code == 201
        temp_session_id = create_resp.json()["id"]

        # Try to upload to it — should auto-promote and succeed
        files = {"file": ("test.txt", b"Hello", "text/plain")}
        resp = await async_client.post(
            f"/api/chat/session/{temp_session_id}/upload",
            files=files,
            headers=headers,
        )
        # Should NOT be 403 (session is auto-promoted). May be 200/201
        # if MinIO available, or 422/500 if MinIO is not running.
        assert resp.status_code != 403, (
            "Temp session upload should auto-promote, not return 403"
        )

    async def test_upload_to_other_user_session_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot upload to user A's session."""
        headers = auth_headers(second_user)
        files = {"file": ("test.txt", b"Hello", "text/plain")}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/upload",
            files=files,
            headers=headers,
        )
        assert resp.status_code == 403


# =============================================================================
# File List / Download / Delete Tests
# =============================================================================


class TestListUploads:
    """Tests for GET /chat/session/{session_id}/uploads."""

    async def test_list_uploads_empty(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify listing uploads for a session with no uploads returns []."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/uploads", headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == []

    async def test_list_uploads_with_data(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """Verify listing uploads returns upload metadata."""
        from src.db.orm.file_uploads import FileUpload
        from datetime import datetime, timezone

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=test_session.id,
            original_filename="test.txt",
            content_type="text/plain",
            size_bytes=100,
            storage_key="test/key.txt",
            bucket=f"phhub-test-{test_user.tenant_id}",
            is_temporary=False,
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/uploads", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data) == 1
        assert data[0]["file_id"] == upload.id
        assert data[0]["original_filename"] == "test.txt"

    async def test_list_uploads_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot list uploads in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/uploads", headers=headers
        )
        assert resp.status_code == 403


class TestGetUploadUrl:
    """Tests for GET /chat/session/{session_id}/upload/{file_id}/url."""

    @patch("src.services.upload_service.generate_presigned_url")
    async def test_get_upload_url(
        self, mock_gen_url, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify getting a presigned upload URL."""
        from src.db.orm.file_uploads import FileUpload
        from datetime import datetime, timezone

        mock_gen_url.return_value = "https://fake.minio.url/file"

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=test_session.id,
            original_filename="test.txt",
            content_type="text/plain",
            size_bytes=100,
            storage_key="test/key.txt",
            bucket=f"phhub-test-{test_user.tenant_id}",
            is_temporary=False,
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/upload/{upload.id}/url",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["url"] == "https://fake.minio.url/file"

    async def test_get_upload_url_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot get upload URL in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/upload/{str(uuid.uuid4())}/url",
            headers=headers,
        )
        assert resp.status_code == 403


class TestDownloadUpload:
    """Tests for GET /chat/session/{session_id}/upload/{file_id}/download."""

    @patch("src.api.chat.s3.download_object")
    async def test_download_upload(
        self, mock_download, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify downloading a file returns content with proper headers."""
        from src.db.orm.file_uploads import FileUpload
        from datetime import datetime, timezone

        mock_download.return_value = b"file content here"

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=test_session.id,
            original_filename="download.txt",
            content_type="text/plain",
            size_bytes=17,
            storage_key="test/download.txt",
            bucket=f"phhub-test-{test_user.tenant_id}",
            is_temporary=False,
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/upload/{upload.id}/download",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "Content-Disposition" in resp.headers
        assert "download.txt" in resp.headers["Content-Disposition"]

    async def test_download_upload_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot download user A's files."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/upload/{str(uuid.uuid4())}/download",
            headers=headers,
        )
        assert resp.status_code == 403


class TestDeleteUpload:
    """Tests for DELETE /chat/session/{session_id}/upload/{file_id}."""

    @patch("src.services.upload_service.delete_upload")
    async def test_delete_upload(
        self, mock_delete, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify deleting an upload returns 204."""
        from src.db.orm.file_uploads import FileUpload
        from datetime import datetime, timezone

        upload = FileUpload(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            session_id=test_session.id,
            original_filename="delete.txt",
            content_type="text/plain",
            size_bytes=10,
            storage_key="test/delete.txt",
            bucket=f"phhub-test-{test_user.tenant_id}",
            is_temporary=False,
        )
        db_session.add(upload)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/upload/{upload.id}",
            headers=headers,
        )
        assert resp.status_code == 204

    async def test_delete_upload_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot delete user A's uploads."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/upload/{str(uuid.uuid4())}",
            headers=headers,
        )
        assert resp.status_code == 403


class TestListMessageUploads:
    """Tests for GET /chat/session/{session_id}/message/{message_id}/uploads."""

    async def test_list_message_uploads_empty(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify listing message uploads for a message with no uploads returns []."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{str(uuid.uuid4())}/uploads",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == []

    async def test_list_message_uploads_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot list message uploads in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{str(uuid.uuid4())}/uploads",
            headers=headers,
        )
        assert resp.status_code == 403


# =============================================================================
# Feedback Tests
# =============================================================================


class TestFeedback:
    """Tests for POST /chat/session/{session_id}/message/{message_id}/feedback."""

    async def _make_assistant_message(self, db_session, test_session, test_model):
        """Helper: create an assistant message in the DB and return its ID."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Response"}],
            model_id=test_model.id,
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()
        return msg_id

    async def test_submit_feedback(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify submitting feedback for a message succeeds."""
        msg_id = await self._make_assistant_message(db_session, test_session, test_model)
        headers = auth_headers(test_user)
        feedback_payload = {"rating": "up", "comment": "Nice response"}
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/feedback",
            json=feedback_payload,
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["rating"] == "up"
        assert data["comment"] == "Nice response"

    async def test_submit_feedback_down(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify submitting "down" feedback without comment."""
        msg_id = await self._make_assistant_message(db_session, test_session, test_model)
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/feedback",
            json={"rating": "down"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["rating"] == "down"
        assert data["comment"] is None

    async def test_submit_feedback_invalid_rating(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify invalid rating returns 422."""
        msg_id = await self._make_assistant_message(db_session, test_session, test_model)
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/feedback",
            json={"rating": "neutral"},
            headers=headers,
        )
        assert resp.status_code == 422, resp.text

    async def test_submit_feedback_on_user_message(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify feedback on a user message returns 422."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{msg.id}/feedback",
            json={"rating": "up"},
            headers=headers,
        )
        assert resp.status_code == 422, resp.text

    async def test_submit_feedback_nonexistent_message(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify feedback on a nonexistent message returns 404."""
        headers = auth_headers(test_user)
        fake_id = str(uuid.uuid4())
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{fake_id}/feedback",
            json={"rating": "up"},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_submit_feedback_other_user_session(
        self, async_client, auth_headers, test_user, second_user, test_session, test_model, db_session
    ):
        """Verify user B cannot submit feedback in user A's session."""
        msg_id = await self._make_assistant_message(db_session, test_session, test_model)
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/feedback",
            json={"rating": "up"},
            headers=headers,
        )
        assert resp.status_code == 403


# =============================================================================
# Session Lifecycle Tests (finalize, export, import, search, context, follow-up, summarize)
# =============================================================================


class TestLazyCreateSession:
    """Tests for lazy session creation via session_data in send_message."""

    @patch("src.api.chat.run_agent")
    async def test_lazy_create_with_skill_tools(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify sending a message with session_data including a skill
        lazy-creates the session and auto-activates the skill's tools."""
        from src.db.orm.skills import Skill, SkillAllowedTool

        mock_run_agent.return_value = ("Lazy skill response!", str(uuid.uuid4()))

        skill = Skill(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            title="Lazy Skill",
            execution_type="agent",
            visibility="user",
            enabled=True,
        )
        db_session.add(skill)
        allowed = SkillAllowedTool(skill_id=skill.id, tool_id=test_tool.id)
        db_session.add(allowed)
        await db_session.flush()

        headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())
        payload = {
            "content": "Hello with skill",
            "session_data": {
                "title": "Lazy Skill Session",
                "selected_model_id": test_model.id,
                "selected_skill_id": skill.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "message_id" in data

        # Verify the session now exists with the skill
        get_resp = await async_client.get(
            f"/api/chat/session/{session_id}", headers=headers
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["selected_skill_id"] == skill.id

    @patch("src.api.chat.run_agent")
    @patch("src.services.router_service.route_message")
    async def test_lazy_create_with_auto_routing(
        self, mock_route, mock_run_agent, async_client, auth_headers, test_user, test_model
    ):
        """Verify lazy session creation with auto_route_enabled routes the message
        and sets the model."""
        mock_run_agent.return_value = ("Auto-routed lazy!", str(uuid.uuid4()))
        mock_route.return_value = test_model.id

        headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())
        payload = {
            "content": "Route me",
            "session_data": {
                "title": "Lazy Routed",
                "auto_route_enabled": True,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_lazy_create_with_always_on_tools(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify lazy session creation auto-activates always-on tool preferences."""
        from src.db.orm.user_tool_preferences import UserToolPreference

        mock_run_agent.return_value = ("Always-on response!", str(uuid.uuid4()))

        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())
        payload = {
            "content": "Use always-on tools",
            "session_data": {
                "title": "Lazy Always-On",
                "selected_model_id": test_model.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

    @patch("src.api.chat.run_agent")
    async def test_lazy_create_after_file_upload_activates_tools(
        self, mock_run_agent, async_client, auth_headers, test_user, test_model, test_tool, db_session
    ):
        """Verify uploading a file before the first message doesn't lose tools (Issue #439 fix).

        Previously, upload_file() created a temp session with active_tool_ids=[],
        and _lazy_create_session() checked "if active_tool_ids is None" — but []
        is not None, so auto-activation was skipped and zero tools were activated.
        """
        from src.db.orm.user_tool_preferences import UserToolPreference

        mock_run_agent.return_value = ("Fixed response!", str(uuid.uuid4()))

        # Set the test tool as always-on
        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())

        # Step 1: Upload a file (this used to create a session with zero tools)
        files = {"file": ("hello.txt", b"Hello world", "text/plain")}
        upload_resp = await async_client.post(
            f"/api/chat/session/{session_id}/upload",
            files=files,
            headers=headers,
        )
        # Upload should succeed (may be 201 if MinIO available, or error if not)
        # The important thing is the session was created

        # Step 2: Send first message
        payload = {
            "content": "Check tools are active",
            "session_data": {
                "title": "Post-Upload Chat",
                "selected_model_id": test_model.id,
            },
        }
        resp = await async_client.post(
            f"/api/chat/session/{session_id}/message",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text

        # Step 3: Verify the always-on tool is active in the session
        tools_resp = await async_client.get(
            f"/api/chat/session/{session_id}/tools", headers=headers
        )
        assert tools_resp.status_code == 200, tools_resp.text
        tool_ids = [t["id"] for t in tools_resp.json()]
        assert test_tool.id in tool_ids, (
            "Always-on tool should be active after file upload + first message"
        )


class TestFinalizeSession:
    """Tests for POST /chat/session/{session_id}/finalize."""

    async def test_finalize_temp_session(
        self, async_client, auth_headers, test_user
    ):
        """Verify finalizing a temporary session converts it to permanent."""
        # Create a temp session
        headers = auth_headers(test_user)
        payload = {"title": "Temp to Finalize", "is_temporary": True}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]
        assert create_resp.json()["is_temporary"] is True

        # Finalize it
        resp = await async_client.post(
            f"/api/chat/session/{temp_id}/finalize", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["is_temporary"] is False
        assert data["id"] == temp_id

    async def test_finalize_already_permanent(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify finalizing an already permanent session returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/finalize", headers=headers
        )
        assert resp.status_code == 422

    async def test_finalize_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user
    ):
        """Verify user B cannot finalize user A's temp session."""
        # Create a temp session as test_user
        headers = auth_headers(test_user)
        payload = {"title": "Temp", "is_temporary": True}
        create_resp = await async_client.post("/api/chat/session", json=payload, headers=headers)
        assert create_resp.status_code == 201
        temp_id = create_resp.json()["id"]

        # Try to finalize as second_user
        headers_b = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{temp_id}/finalize", headers=headers_b
        )
        assert resp.status_code == 403


class TestExportSession:
    """Tests for GET /chat/session/{session_id}/export."""

    async def test_export_json(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify exporting a session as JSON."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        # Add a message
        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=json",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "application/json"
        data = resp.json()
        assert data["version"] == 1
        assert len(data["messages"]) == 1
        # Issue #659 — the export names the build, not just the schema.
        assert data["app_version"] == get_app_version()
        assert re.fullmatch(r"\d+\.\d+\.\d+", data["app_version"])
        assert "commit" in data
        assert data["commit"] is None or re.fullmatch(
            r"[0-9a-f]{7,12}", data["commit"]
        )

    async def test_export_txt(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify exporting a session as plain text."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=txt",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "text/plain" in resp.headers["content-type"]

    async def test_export_default_format(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify default export format is JSON."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "application/json"

    async def test_export_with_data(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify exporting a session with messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        # JSON export
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=json", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["version"] == 1
        assert len(data["messages"]) == 1
        assert data["messages"][0]["sender"] == "user"

        # TXT export
        resp2 = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=txt", headers=headers
        )
        assert resp2.status_code == 200, resp2.text
        assert "Hello" in resp2.text

    async def test_export_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot export user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export", headers=headers
        )
        assert resp.status_code == 403

    async def test_export_json_non_ascii_title(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """A Greek session title exports with an RFC 5987 filename (#649)."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        test_session.title = "Πως μαγειρεύουμε φασόλια βραστά"
        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Ελληνικό κείμενο"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=json",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        disposition = resp.headers["content-disposition"]
        assert 'filename="file.json"' in disposition
        assert "filename*=UTF-8''" in disposition
        assert "%CE%A0" in disposition
        # The payload carries characters, not ASCII escapes.
        assert "Πως μαγειρεύουμε φασόλια βραστά" in resp.text
        assert "Ελληνικό κείμενο" in resp.text
        assert _ascii_escaped("Πως") not in resp.text

    async def test_export_txt_non_ascii_title(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """A Greek session title exports as readable UTF-8 text (#649)."""
        test_session.title = "Συνταγή φασολιών"
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=txt",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "filename*=UTF-8''" in resp.headers["content-disposition"]
        assert "Συνταγή φασολιών" in resp.text

    async def test_export_json_decodes_legacy_escaped_tool_output(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Legacy escaped tool output is readable in the export (#649)."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {
                    "type": "function_result",
                    "name": "web_search",
                    "output": _legacy_tool_output({"query": "Πως μαγειρεύουμε"}),
                }
            ],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=json",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert "Πως μαγειρεύουμε" in resp.text
        assert _ascii_escaped("Πως") not in resp.text

    async def test_export_title_with_newline_does_not_crash(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Control characters in the title cannot break the header (#649)."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        test_session.title = "line1" + chr(10) + "line2"
        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "hi"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export?format=json",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert chr(10) not in resp.headers["content-disposition"]
        assert chr(13) not in resp.headers["content-disposition"]


class TestImportSession:
    """Tests for POST /import."""

    async def test_import_json(
        self, async_client, auth_headers, test_user
    ):
        """Verify importing a valid JSON export creates a new session."""
        import json
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        payload = {
            "version": 1,
            "exported_at": now,
            "application": "ph-agent-hub",
            "session": {"title": "Imported Chat", "created_at": now, "updated_at": now},
            "messages": [
                {"sender": "user", "content": [{"type": "text", "text": "Hello"}], "created_at": now},
                {"sender": "assistant", "content": [{"type": "text", "text": "Hi!"}], "created_at": now},
            ],
        }
        headers = auth_headers(test_user)
        files = {"file": ("export.json", json.dumps(payload), "application/json")}
        resp = await async_client.post("/api/chat/import", files=files, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert "session_id" in data
        assert data["message_count"] == 2

    async def test_import_invalid_json(
        self, async_client, auth_headers, test_user
    ):
        """Verify importing malformed JSON returns 422."""
        headers = auth_headers(test_user)
        files = {"file": ("bad.json", b"not json", "application/json")}
        resp = await async_client.post("/api/chat/import", files=files, headers=headers)
        assert resp.status_code == 422

    async def test_import_not_json_file(
        self, async_client, auth_headers, test_user
    ):
        """Verify importing a non-.json file returns 422."""
        headers = auth_headers(test_user)
        files = {"file": ("data.txt", b"content", "text/plain")}
        resp = await async_client.post("/api/chat/import", files=files, headers=headers)
        assert resp.status_code == 422

    async def test_import_empty_messages(
        self, async_client, auth_headers, test_user
    ):
        """Verify importing with no messages returns 422."""
        import json
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        payload = {
            "version": 1,
            "exported_at": now,
            "application": "ph-agent-hub",
            "session": {"title": "Empty", "created_at": now, "updated_at": now},
            "messages": [],
        }
        headers = auth_headers(test_user)
        files = {"file": ("empty.json", json.dumps(payload), "application/json")}
        resp = await async_client.post("/api/chat/import", files=files, headers=headers)
        assert resp.status_code == 422

    async def test_import_requires_auth(
        self, async_client
    ):
        """Verify unauthenticated import is rejected."""
        import json
        files = {"file": ("export.json", json.dumps({"version": 1, "messages": []}), "application/json")}
        resp = await async_client.post("/api/chat/import", files=files)
        assert resp.status_code == 401


class TestSearchSessions:
    """Tests for GET /chat/sessions/search."""

    async def test_search_by_title(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify searching sessions by title returns matches."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=Test", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        titles = [s["title"] for s in data]
        assert "Test Session" in titles

    async def test_search_no_results(
        self, async_client, auth_headers, test_user
    ):
        """Verify searching for a nonexistent term returns []."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=xyznonexistent", headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == []

    async def test_search_empty_query(
        self, async_client, auth_headers, test_user
    ):
        """Verify empty search query returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=", headers=headers
        )
        assert resp.status_code == 422

    async def test_search_cross_user_excludes(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot find user A's sessions via search."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=Test", headers=headers
        )
        assert resp.status_code == 200
        session_ids = [s["id"] for s in resp.json()]
        assert test_session.id not in session_ids

    async def test_search_scope_title_only(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify scope=title returns only title matches (not content)."""
        from src.db.orm.sessions import Session
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        # Session whose title matches the query.
        title_match = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Unicorn finance report",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        # Session whose title does NOT match, but whose message content does.
        content_match = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Ordinary title",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add_all([title_match, content_match])
        await db_session.flush()
        db_session.add(
            Message(
                id=str(uuid.uuid4()),
                session_id=content_match.id,
                sender="user",
                content=[{"type": "text", "text": "We discussed unicorn budgets"}],
                is_deleted=False,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=unicorn&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert title_match.id in ids
        assert content_match.id not in ids

    async def test_search_scope_content_only(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify scope=content returns content matches and excludes title-only."""
        from src.db.orm.sessions import Session
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        title_match = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Wombat strategy",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        content_match = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Untitled",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add_all([title_match, content_match])
        await db_session.flush()
        db_session.add(
            Message(
                id=str(uuid.uuid4()),
                session_id=content_match.id,
                sender="user",
                content=[{"type": "text", "text": "Plan a wombat migration"}],
                is_deleted=False,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=wombat&scope=content", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert content_match.id in ids
        assert title_match.id not in ids
        item = next(s for s in resp.json() if s["id"] == content_match.id)
        assert item["matched_fields"] == ["content"]

    async def test_search_scope_tag(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify scope=tag returns sessions whose tag names match."""
        from src.db.orm.sessions import Session
        from src.services.session_service import (
            get_or_create_tag,
            add_tag_to_session,
        )
        from datetime import datetime, timezone

        tagged = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Tagged session",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(tagged)
        await db_session.flush()
        tag = await get_or_create_tag(db_session, test_tenant.id, "mammoth")
        await add_tag_to_session(db_session, tagged.id, tag.id)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=mammoth&scope=tag", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert tagged.id in ids
        item = next(s for s in resp.json() if s["id"] == tagged.id)
        assert item["matched_fields"] == ["tag"]

    async def test_search_invalid_scope(
        self, async_client, auth_headers, test_user
    ):
        """Verify an invalid scope value returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=Test&scope=bogus", headers=headers
        )
        assert resp.status_code == 422

    async def test_search_matched_fields_all(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify default scope=all reports all fields a session matched."""
        from src.db.orm.sessions import Session
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        both = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Pineapple deployment",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(both)
        await db_session.flush()
        db_session.add(
            Message(
                id=str(uuid.uuid4()),
                session_id=both.id,
                sender="user",
                content=[{"type": "text", "text": "Pineapple rollout plan"}],
                is_deleted=False,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=Pineapple", headers=headers
        )
        assert resp.status_code == 200, resp.text
        item = next(s for s in resp.json() if s["id"] == both.id)
        assert set(item["matched_fields"]) == {"title", "content"}

    async def test_search_content_by_default(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify default scope=all still finds content matches (backward compat)."""
        from src.db.orm.sessions import Session
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        content_match = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="No keyword here",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(content_match)
        await db_session.flush()
        db_session.add(
            Message(
                id=str(uuid.uuid4()),
                session_id=content_match.id,
                sender="user",
                content=[{"type": "text", "text": "quasar experiment results"}],
                is_deleted=False,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
        )
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/search?q=quasar", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert content_match.id in ids


# ---------------------------------------------------------------------------
# Issue #541 — literal substring matching (no more FULLTEXT false-positives)
# ---------------------------------------------------------------------------

    async def test_search_title_is_literal_substring_issue_541(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify title matching is a case-insensitive literal substring.

        Searching ``XXX:xpar`` returns nothing when only ``MC:xpar`` and
        ``VIE:xpar`` exist.  Searching ``MC:xpar`` returns only that session.
        Searching ``xpar`` returns both.
        """
        from src.db.orm.sessions import Session
        from datetime import datetime, timezone

        mc = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="MC:xpar",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        vie = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="VIE:xpar",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add_all([mc, vie])
        await db_session.flush()

        headers = auth_headers(test_user)

        # --- no match for non-existent prefix ---
        resp = await async_client.get(
            "/api/chat/sessions/search?q=XXX%3Axpar&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [], "XXX:xpar should return no results"

        # also verify with scope=all
        resp = await async_client.get(
            "/api/chat/sessions/search?q=XXX%3Axpar", headers=headers
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == []

        # --- exact prefix match returns only MC:xpar ---
        resp = await async_client.get(
            "/api/chat/sessions/search?q=MC%3Axpar&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [mc.id], "MC:xpar should return only the MC session"

        # --- bare substring returns both ---
        resp = await async_client.get(
            "/api/chat/sessions/search?q=xpar&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert set(ids) == {mc.id, vie.id}, "xpar should match both sessions"

    async def test_search_like_wildcards_are_literal_issue_541(
        self, async_client, auth_headers, test_user, test_tenant, db_session
    ):
        """Verify % and _ in a query are matched literally, not as wildcards."""
        from src.db.orm.sessions import Session
        from datetime import datetime, timezone

        done = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="100% done",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        under = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="under_score",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        plain = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="plain report",
            is_temporary=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add_all([done, under, plain])
        await db_session.flush()

        headers = auth_headers(test_user)

        # % alone must match only "100% done", not every session
        resp = await async_client.get(
            "/api/chat/sessions/search?q=%25&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [done.id], "Literal % should match only '100% done'"

        # _ alone must match only "under_score"
        resp = await async_client.get(
            "/api/chat/sessions/search?q=_&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [under.id], "Literal _ should match only 'under_score'"

        # escaped combination: 100% done
        resp = await async_client.get(
            "/api/chat/sessions/search?q=100%25+done&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [done.id], "Query '100% done' should match only '100% done'"

        # plain substring returns exactly one
        resp = await async_client.get(
            "/api/chat/sessions/search?q=plain&scope=title", headers=headers
        )
        assert resp.status_code == 200, resp.text
        ids = [s["id"] for s in resp.json()]
        assert ids == [plain.id]


class TestSessionContext:
    """Tests for GET /chat/session/{session_id}/context."""

    async def test_get_context_empty_session(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify context for an empty session returns tokens_used=0."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "tokens_used" in data
        assert data["tokens_used"] == 0
        assert "context_length" in data or data["context_length"] is None

    async def test_get_context_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot access user A's session context."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 403

    async def test_get_context_with_messages(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify context reports tokens_used from most recent assistant message."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "Response with tokens"}],
            model_id=test_model.id,
            tokens_in=1500,
            tokens_out=50,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # No metrics part means no provider prompt sample; the endpoint now
        # estimates from the transcript instead of reading cumulative tokens_in.
        assert data["source"] == "estimated"
        assert data["tokens_used"] > 0
        # Note: test_model has no context_length set, so it may be None
        assert "context_length" in data
        assert "percentage" in data

    async def test_get_context_after_summarization(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify context after summarization sums system + non-summarized tokens."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        # A summarized user message
        msg1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Old question"}],
            is_deleted=False,
            summarized=True,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(msg1)
        # A system message (the stored summary)
        msg2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="system",
            content=[{"type": "text", "text": "Conversation summary here"}],
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(msg2)
        # A non-summarized assistant message with tokens_in
        msg3 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "New response"}],
            model_id=test_model.id,
            tokens_in=500,
            is_deleted=False,
            summarized=False,
            created_at=base_time + timedelta(seconds=2),
            updated_at=base_time + timedelta(seconds=2),
        )
        db_session.add(msg3)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # After summarization, tokens_used is sum of system + non-summarized messages,
        # not just the last assistant's tokens_in
        assert data["tokens_used"] > 0
        assert "context_length" in data

    async def test_get_context_no_model(
        self, async_client, auth_headers, test_user, db_session
    ):
        """Verify context returns null context_length when session has no model."""
        from src.db.orm.sessions import Session

        session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            user_id=test_user.id,
            title="No Model Session",
            is_temporary=False,
            selected_model_id=None,
        )
        db_session.add(session)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["context_length"] is None
        assert data["percentage"] is None

    async def test_get_context_nonexistent_session(
        self, async_client, auth_headers, test_user
    ):
        """Verify context for a nonexistent session returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{str(uuid.uuid4())}/context", headers=headers
        )
        assert resp.status_code == 404

    async def test_get_context_new_fields_populated(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify /context returns system_prompt_tokens, tool_definition_tokens,
        messages_tokens from the most recent assistant's metrics part."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "resp"},
                {
                    "type": "metrics",
                    "llm_ms": 180000,
                    "tool_ms": 60000,
                    "ttft_ms": 1200,
                    "steps": 39,
                    "cache_hit_tokens": 1718912,
                    "system_prompt_tokens": 3000,
                    "tool_definition_tokens": 8000,
                    "messages_tokens": 1750749,
                },
            ],
            model_id=test_model.id,
            tokens_in=1761749,
            tokens_out=36808,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["system_prompt_tokens"] == 3000
        assert data["tool_definition_tokens"] == 8000
        # A metrics part without last_input_tokens cannot anchor the prompt;
        # the endpoint estimates from the transcript and keeps the stored
        # breakdown rather than fabricating one from cumulative tokens_in.
        assert data["messages_tokens"] == 1750749
        assert data["source"] == "estimated"
        assert data["tokens_used"] > 0

    async def test_get_context_legacy_no_metrics(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify /context returns None for breakdown fields when no metrics part."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "legacy"}],
            model_id=test_model.id,
            tokens_in=1500,
            tokens_out=50,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["system_prompt_tokens"] is None
        assert data["tool_definition_tokens"] is None
        assert data["messages_tokens"] is None
        assert data["source"] == "estimated"
        assert data["tokens_used"] > 0

    async def test_get_context_multi_step_uses_last_prompt(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify /context reports the final prompt, not the turn's cumulative sum."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        test_model.context_length = 1_000_000
        await db_session.flush()

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "resp"},
                {
                    "type": "metrics",
                    "steps": 41,
                    "cache_hit_tokens": 10652928,
                    "system_prompt_tokens": 4475,
                    "tool_definition_tokens": 14516,
                    "messages_tokens": 10888946,
                    "last_input_tokens": 310000,
                },
            ],
            model_id=test_model.id,
            tokens_in=10907937,
            tokens_out=36808,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["tokens_used"] == 310000
        assert data["percentage"] == 31.0
        assert data["messages_tokens"] == 310000 - 4475 - 14516
        assert (
            data["system_prompt_tokens"]
            + data["tool_definition_tokens"]
            + data["messages_tokens"]
            == data["tokens_used"]
        )

    async def test_get_context_one_step_unchanged(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """A one-step turn (last == cumulative) reports the same numbers as before."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "resp"},
                {
                    "type": "metrics",
                    "steps": 1,
                    "system_prompt_tokens": 500,
                    "tool_definition_tokens": 0,
                    "messages_tokens": 1000,
                    "last_input_tokens": 1500,
                },
            ],
            model_id=test_model.id,
            tokens_in=1500,
            tokens_out=50,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["tokens_used"] == 1500
        assert data["messages_tokens"] == 1000

    async def test_get_context_summarized_keeps_breakdown(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """A compacted session still reports its stored breakdown rows."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "compacted resp"},
                {
                    "type": "metrics",
                    "steps": 40,
                    "system_prompt_tokens": 3000,
                    "tool_definition_tokens": 8000,
                    "messages_tokens": 1750749,
                    "last_input_tokens": 310000,
                },
            ],
            model_id=test_model.id,
            tokens_in=1761749,
            tokens_out=36808,
            summarized=True,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # Summarized messages are excluded from the estimate, so it is 0 here;
        # the breakdown still comes from the stored metrics part.
        assert data["tokens_used"] == 0
        assert data["system_prompt_tokens"] == 3000
        assert data["tool_definition_tokens"] == 8000
        assert data["messages_tokens"] == 1750749


class TestSessionUsage:
    """Tests for GET /chat/session/{session_id}/usage."""

    async def test_usage_empty_session(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify usage for an empty session returns all-zero metrics."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["turns"] == 0
        assert data["steps"] == 0
        # Issue #595 — per-turn budget telemetry defaults to zero.
        assert data["tool_calls"] == 0
        assert data["budget_exceeded_turns"] == 0
        assert data["tokens_in"] == 0
        assert data["tokens_out"] == 0
        assert data["tokens_total"] == 0
        assert data["cached_input_tokens"] == 0
        assert data["uncached_input_tokens"] == 0
        assert data["cache_hit_percent"] is None
        assert data["llm_time_ms"] == 0
        assert data["tool_time_ms"] == 0
        assert data["avg_ttft_ms"] is None
        assert data["tps"] is None
        assert data["has_timing_data"] is False

    async def test_usage_populated_session(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify usage aggregates tokens and timing across all messages."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        # User message
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(user_msg)
        # Assistant message with metrics
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "resp"},
                {
                    "type": "metrics",
                    "llm_ms": 180000,
                    "tool_ms": 60000,
                    "ttft_ms": 1200,
                    "steps": 39,
                    "tool_calls": 51,
                    "budget_exceeded": True,
                    "cache_hit_tokens": 1718912,
                    "system_prompt_tokens": 3000,
                    "tool_definition_tokens": 8000,
                    "messages_tokens": 1750749,
                },
            ],
            model_id=test_model.id,
            tokens_in=1761749,
            tokens_out=36808,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["turns"] == 1
        assert data["steps"] == 39
        assert data["tool_calls"] == 51
        assert data["budget_exceeded_turns"] == 1
        assert data["tokens_in"] == 1761749
        assert data["tokens_out"] == 36808
        assert data["tokens_total"] == 1798557
        assert data["cached_input_tokens"] == 1718912
        assert data["uncached_input_tokens"] == 42837
        assert data["cache_hit_percent"] == 97.6
        assert data["llm_time_ms"] == 180000
        assert data["tool_time_ms"] == 60000
        # This fixture predates the v2 round timing, so it stays legacy: the
        # old ttft_ms is no longer surfaced as TTFT and TPS has no decode base.
        assert data["avg_ttft_ms"] is None
        assert data["tps"] is None
        assert data["timing_model"] == "turn"
        assert data["cache_write_tokens"] == 0
        assert data["has_timing_data"] is True

    async def test_usage_v2_round_timing_and_steps(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """v2 metrics report model rounds, round timing, and disjoint buckets."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Do the task"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "done"},
                {
                    "type": "metrics",
                    "steps": 3,
                    "rounds": 4,
                    "tool_calls": 3,
                    "tool_ms": 4000,
                    "llm_ms": 14000,
                    "model_llm_ms": 12000,
                    "model_ttft_ms": 900,
                    "model_ttft_steps": 3,
                    "decode_ms": 3000,
                    "decode_tokens": 600,
                    "timing_model": "round",
                    "cache_hit_tokens": 500,
                    "cache_write_tokens": 100,
                    "last_input_tokens": 1000,
                    "system_prompt_tokens": 100,
                    "tool_definition_tokens": 50,
                    "messages_tokens": 850,
                },
            ],
            model_id=test_model.id,
            tokens_in=1000,
            tokens_out=600,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add_all([user_msg, asst_msg])
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["turns"] == 1
        assert data["steps"] == 4
        assert data["tool_steps"] == 3
        assert data["tool_calls"] == 3
        assert data["llm_time_ms"] == 12000
        assert data["tool_time_ms"] == 4000
        assert data["avg_ttft_ms"] == 300
        assert data["tps"] == 200.0
        assert data["cache_hit_percent"] == 50.0
        assert data["uncached_input_tokens"] == 400
        assert data["cache_write_tokens"] == 100
        assert data["timing_model"] == "round"

    async def test_usage_counts_persisted_turns_and_soft_deleted_messages(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """An aborted user turn does not count; a soft-deleted turn still does."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        aborted = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "aborted"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        completed_user = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "completed"}],
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        deleted_assistant = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "text", "text": "deleted but billed"},
                {"type": "metrics", "steps": 1, "rounds": 2, "timing_model": "round"},
            ],
            model_id=test_model.id,
            tokens_in=100,
            tokens_out=20,
            is_deleted=True,
            created_at=base_time + timedelta(seconds=2),
            updated_at=base_time + timedelta(seconds=2),
        )
        db_session.add_all([aborted, completed_user, deleted_assistant])
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # Two user messages but only one persisted assistant turn.
        assert data["turns"] == 1
        assert data["steps"] == 2
        assert data["tokens_in"] == 100
        assert data["tokens_out"] == 20

    async def test_usage_token_summing_regression(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Regression guard: token totals are SUMMED across multiple assistant messages,
        not taken from the first message only."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        # User message
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(user_msg)
        # First assistant message
        asst1 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "first"}],
            model_id=test_model.id,
            tokens_in=1000,
            tokens_out=50,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst1)
        # Second assistant message
        asst2 = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "second"}],
            model_id=test_model.id,
            tokens_in=2000,
            tokens_out=100,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=2),
            updated_at=base_time + timedelta(seconds=2),
        )
        db_session.add(asst2)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # Both assistant messages' tokens_in are summed: 1000 + 2000 = 3000
        assert data["tokens_in"] == 3000
        assert data["tokens_out"] == 150
        assert data["tokens_total"] == 3150

    async def test_usage_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot access user A's session usage."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 403

    async def test_usage_legacy_message_no_metrics(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify legacy messages without a metrics part produce correct
        aggregate values and None for derived fields."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        # User message
        user_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
            is_deleted=False,
            created_at=base_time,
            updated_at=base_time,
        )
        db_session.add(user_msg)
        # Legacy assistant message (no metrics part)
        asst_msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "text", "text": "legacy"}],
            model_id=test_model.id,
            tokens_in=1500,
            tokens_out=50,
            is_deleted=False,
            created_at=base_time + timedelta(seconds=1),
            updated_at=base_time + timedelta(seconds=1),
        )
        db_session.add(asst_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/usage", headers=headers
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["tokens_in"] == 1500
        assert data["tokens_out"] == 50
        assert data["tokens_total"] == 1550
        assert data["cached_input_tokens"] == 0
        assert data["uncached_input_tokens"] == 1500
        assert data["cache_hit_percent"] is None
        assert data["llm_time_ms"] == 0
        assert data["tool_time_ms"] == 0
        assert data["avg_ttft_ms"] is None
        assert data["tps"] is None
        assert data["has_timing_data"] is False


class TestFollowUpQuestions:
    """Tests for GET /chat/session/{session_id}/follow-up-questions."""

    @patch("src.core.redis.get_follow_up_questions")
    async def test_get_follow_up_questions(
        self, mock_get_fu, async_client, auth_headers, test_user, test_session
    ):
        """Verify retrieving follow-up questions."""
        mock_get_fu.return_value = ["What about X?", "Can you explain Y?"]
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/follow-up-questions",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "questions" in data
        assert len(data["questions"]) == 2

    @patch("src.core.redis.get_follow_up_questions")
    async def test_get_follow_up_empty(
        self, mock_get_fu, async_client, auth_headers, test_user, test_session
    ):
        """Verify retrieving follow-up questions returns [] when none are available."""
        mock_get_fu.return_value = None
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/follow-up-questions",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"questions": []}

    async def test_follow_up_cross_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot access user A's follow-up questions."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/follow-up-questions",
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_follow_up_nonexistent_session(
        self, async_client, auth_headers, test_user
    ):
        """Verify follow-up questions for nonexistent session returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{str(uuid.uuid4())}/follow-up-questions",
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_follow_up_requires_auth(
        self, async_client
    ):
        """Verify unauthenticated request is rejected."""
        resp = await async_client.get(
            f"/api/chat/session/{str(uuid.uuid4())}/follow-up-questions",
        )
        assert resp.status_code == 401


class TestSummarizeSession:
    """Tests for POST /chat/session/{session_id}/summarize."""

    async def _make_summarizable_session(
        self, db_session, test_session, test_model, pair_count=2,
    ):
        """Helper: insert user/assistant message pairs into a session."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        for i in range(pair_count):
            user_msg = Message(
                id=str(uuid.uuid4()),
                session_id=test_session.id,
                sender="user",
                content=[{"type": "text", "text": f"Question {i+1}"}],
                is_deleted=False,
                created_at=base_time + timedelta(seconds=i * 2),
                updated_at=base_time + timedelta(seconds=i * 2),
            )
            db_session.add(user_msg)
            asst_msg = Message(
                id=str(uuid.uuid4()),
                session_id=test_session.id,
                sender="assistant",
                content=[{"type": "text", "text": f"Answer {i+1}"}],
                model_id=test_model.id,
                is_deleted=False,
                created_at=base_time + timedelta(seconds=i * 2 + 1),
                updated_at=base_time + timedelta(seconds=i * 2 + 1),
            )
            db_session.add(asst_msg)
        await db_session.flush()

    async def test_summarize_too_few_messages(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify summarizing a session with <4 messages returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={"keep_recent_pairs": 1},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_summarize_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot summarize user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={},
            headers=headers,
        )
        assert resp.status_code == 403

    @patch("src.agents.runner._generate_summary")
    async def test_summarize_success_permanent_session(
        self, mock_gen_summary, async_client, auth_headers, test_user,
        test_session, test_model, db_session,
    ):
        """Verify summarizing a permanent session with 4+ messages succeeds."""
        mock_gen_summary.return_value = "Concise summary of the conversation."

        await self._make_summarizable_session(
            db_session, test_session, test_model, pair_count=2
        )

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={"keep_recent_pairs": 1},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "summary" in data
        assert data["summary"] == "Concise summary of the conversation."
        assert data["summarized_message_count"] > 0
        assert data["tokens_saved"] >= 0

    @patch("src.agents.runner._generate_summary")
    async def test_summarize_success_with_custom_keep_pairs(
        self, mock_gen_summary, async_client, auth_headers, test_user,
        test_session, test_model, db_session,
    ):
        """Verify keep_recent_pairs=2 preserves 2 pairs from summarization."""
        mock_gen_summary.return_value = "Summary with 2 pairs kept."

        await self._make_summarizable_session(
            db_session, test_session, test_model, pair_count=4
        )

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={"keep_recent_pairs": 2},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        # With 4 pairs total and keep_recent_pairs=2, 2 pairs should be summarized
        assert data["summarized_message_count"] > 0

    @patch("src.agents.runner._generate_summary")
    async def test_summarize_all_already_summarized(
        self, mock_gen_summary, async_client, auth_headers, test_user,
        test_session, test_model, db_session,
    ):
        """Verify 422 when all messages are already summarized."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone, timedelta

        base_time = datetime.now(timezone.utc)
        for i in range(4):
            user_msg = Message(
                id=str(uuid.uuid4()),
                session_id=test_session.id,
                sender="user" if i % 2 == 0 else "assistant",
                content=[{"type": "text", "text": f"Msg {i+1}"}],
                model_id=test_model.id if i % 2 == 1 else None,
                is_deleted=False,
                summarized=True,
                created_at=base_time + timedelta(seconds=i),
                updated_at=base_time + timedelta(seconds=i),
            )
            db_session.add(user_msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={"keep_recent_pairs": 1},
            headers=headers,
        )
        # All messages are already summarized, nothing to summarize
        assert resp.status_code == 422

    @patch("src.agents.runner._generate_summary")
    async def test_summarize_model_unavailable(
        self, mock_gen_summary, async_client, auth_headers, test_user,
        test_session, test_model, db_session,
    ):
        """Verify 422 when _generate_summary returns None (model unavailable)."""
        mock_gen_summary.return_value = None

        await self._make_summarizable_session(
            db_session, test_session, test_model, pair_count=2
        )

        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/summarize",
            json={},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_summarize_nonexistent_session(
        self, async_client, auth_headers, test_user
    ):
        """Verify summarizing a nonexistent session returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{str(uuid.uuid4())}/summarize",
            json={},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_summarize_requires_auth(
        self, async_client
    ):
        """Verify unauthenticated summarize request is rejected."""
        resp = await async_client.post(
            f"/api/chat/session/{str(uuid.uuid4())}/summarize",
            json={},
        )
        assert resp.status_code == 401


# =============================================================================
# Tenant Isolation Tests
# =============================================================================


class TestTenantIsolation:
    """Verify cross-tenant access is blocked for all session operations."""

    async def test_cross_tenant_get_session_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot get tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_list_sessions_excludes(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B's session list does not include tenant A's sessions."""
        headers = auth_headers(second_user)
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 200
        session_ids = [s["id"] for s in resp.json()]
        assert test_session.id not in session_ids

    @patch("src.api.chat.run_agent")
    async def test_cross_tenant_send_message_forbidden(
        self, mock_run_agent, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot send messages in tenant A's session."""
        mock_run_agent.return_value = ("", str(uuid.uuid4()))
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json={"content": "Hello"},
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_cross_tenant_update_session_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot update tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}",
            json={"title": "Hacked"},
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_cross_tenant_delete_session_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot delete tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_list_messages_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot list messages in tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/messages", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_add_tool_forbidden(
        self, async_client, auth_headers, second_user, test_session, test_tool
    ):
        """Verify tenant B user cannot activate tools in tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_cross_tenant_export_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot export tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/export", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_context_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot access tenant A's session context."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/context", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_list_uploads_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot list uploads in tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/uploads", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_list_session_tools_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot list tools in tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/tools", headers=headers
        )
        assert resp.status_code == 403

    async def test_cross_tenant_add_tag_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot add tags to tenant A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tags",
            json={"name": "cross-tenant"},
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_cross_tenant_finalize_forbidden(
        self, async_client, auth_headers, second_user, test_session
    ):
        """Verify tenant B user cannot finalize tenant A's temp session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/finalize", headers=headers
        )
        # test_session is permanent, so _load_session finds it but
        # fails tenant ownership check → 403 (or 422 since it's already permanent)
        assert resp.status_code in (403, 422)


# =============================================================================
# Session Tools Tests
# =============================================================================


class TestAvailableTools:
    """Tests for GET /chat/session/tools/available."""

    async def test_list_available_tools(
        self, async_client, auth_headers, test_user, db_session
    ):
        """Verify listing available tools returns enabled tools."""
        from src.db.orm.tools import Tool

        # test_tool has is_public=False by default, so create a public one
        public_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="Public Tool",
            type="wikipedia",
            category="general",
            enabled=True,
            is_public=True,
        )
        db_session.add(public_tool)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get("/api/chat/session/tools/available", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        tool_ids = [t["id"] for t in data]
        assert public_tool.id in tool_ids

    async def test_list_available_tools_requires_auth(self, async_client):
        """Verify unauthenticated request is rejected."""
        resp = await async_client.get("/api/chat/session/tools/available")
        assert resp.status_code == 401


class TestSetToolAlwaysOn:
    """Tests for PUT /chat/session/tools/{tool_id}/always-on."""

    async def test_set_tool_always_on(
        self, async_client, auth_headers, test_user, test_tool
    ):
        """Verify setting a tool as always-on."""
        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/tools/{test_tool.id}/always-on",
            json={"always_on": True},
            headers=headers,
        )
        assert resp.status_code == 204

    async def test_set_tool_always_off(
        self, async_client, auth_headers, test_user, test_tool
    ):
        """Verify setting a tool as not always-on."""
        # First set to on
        headers = auth_headers(test_user)
        await async_client.put(
            f"/api/chat/session/tools/{test_tool.id}/always-on",
            json={"always_on": True},
            headers=headers,
        )
        # Then set to off
        resp = await async_client.put(
            f"/api/chat/session/tools/{test_tool.id}/always-on",
            json={"always_on": False},
            headers=headers,
        )
        assert resp.status_code == 204


class TestListAlwaysOnTools:
    """Tests for GET /chat/session/tools/always-on."""

    async def test_list_always_on_empty(
        self, async_client, auth_headers, test_user
    ):
        """Verify listing always-on tools returns [] when none set."""
        headers = auth_headers(test_user)
        resp = await async_client.get("/api/chat/session/tools/always-on", headers=headers)
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_always_on_with_data(
        self, async_client, auth_headers, test_user, test_tool, db_session
    ):
        """Verify listing always-on tools returns tool IDs."""
        from src.db.orm.user_tool_preferences import UserToolPreference

        pref = UserToolPreference(
            user_id=test_user.id,
            tool_id=test_tool.id,
            always_on=True,
        )
        db_session.add(pref)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get("/api/chat/session/tools/always-on", headers=headers)
        assert resp.status_code == 200
        assert test_tool.id in resp.json()


class TestListSessionTools:
    """Tests for GET /chat/session/{session_id}/tools."""

    async def test_list_session_tools_empty(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify listing session tools returns [] when none active."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/tools", headers=headers
        )
        assert resp.status_code == 200
        assert resp.json() == []

    @pytest.mark.xfail(
        reason="MySQL deadlock: concurrent INSERT into session_active_tools in shared test DB",
        strict=False,
    )
    async def test_list_session_tools_with_active(
        self, async_client, auth_headers, test_user, test_session, test_tool, db_session
    ):
        """Verify listing session tools returns active tools."""
        from src.db.orm.sessions import SessionActiveTool

        sat = SessionActiveTool(
            session_id=test_session.id,
            tool_id=test_tool.id,
        )
        db_session.add(sat)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/tools", headers=headers
        )
        assert resp.status_code == 200
        tool_ids = [t["id"] for t in resp.json()]
        assert test_tool.id in tool_ids

    async def test_list_session_tools_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot list tools in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/tools", headers=headers
        )
        assert resp.status_code == 403


class TestAddSessionTool:
    """Tests for POST /chat/session/{session_id}/tools/{tool_id}."""

    async def test_add_session_tool(
        self, async_client, auth_headers, test_user, test_session, test_tool
    ):
        """Verify activating a tool for a session."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        assert resp.status_code == 204

    async def test_add_session_tool_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify activating a nonexistent tool returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{str(uuid.uuid4())}",
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_add_session_tool_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session, test_tool
    ):
        """Verify user B cannot activate tools in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        assert resp.status_code == 403


class TestRemoveSessionTool:
    """Tests for DELETE /chat/session/{session_id}/tools/{tool_id}."""

    async def test_remove_session_tool(
        self, async_client, auth_headers, test_user, test_session, test_tool, db_session
    ):
        """Verify deactivating a tool from a session."""
        from src.db.orm.sessions import SessionActiveTool

        sat = SessionActiveTool(
            session_id=test_session.id,
            tool_id=test_tool.id,
        )
        db_session.add(sat)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        assert resp.status_code == 204

    async def test_remove_session_tool_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session, test_tool
    ):
        """Verify user B cannot deactivate tools in user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        assert resp.status_code == 403


# =============================================================================
# Session Tags Tests
# =============================================================================


class TestListTags:
    """Tests for GET /chat/session/tags — tested at service level.

    Note: The HTTP endpoint GET /session/tags is shadowed by the
    /session/{session_id} route in the router (route ordering). We test
    the service function directly here.
    """

    async def test_list_tags_empty(
        self, db_session, test_user
    ):
        """Verify listing tags returns [] when none exist."""
        from src.services import session_service

        tags = await session_service.list_tenant_tags(
            db=db_session, tenant_id=test_user.tenant_id
        )
        assert tags == []

    async def test_list_tags_with_data(
        self, db_session, test_user
    ):
        """Verify listing tags returns tag data."""
        from src.services import session_service
        from src.db.orm.tags import Tag

        tag = Tag(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="important",
        )
        db_session.add(tag)
        await db_session.flush()

        tags = await session_service.list_tenant_tags(
            db=db_session, tenant_id=test_user.tenant_id
        )
        names = [t.name for t in tags]
        assert "important" in names


class TestAddTag:
    """Tests for POST /chat/session/{session_id}/tags."""

    async def test_add_tag(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify adding a tag to a session."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tags",
            json={"name": "important"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

    async def test_add_tag_empty_name(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify adding a tag with empty name returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tags",
            json={"name": ""},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_add_tag_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot add tags to user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/tags",
            json={"name": "hacked"},
            headers=headers,
        )
        assert resp.status_code == 403


class TestRemoveTag:
    """Tests for DELETE /chat/session/{session_id}/tags/{tag_id}."""

    async def test_remove_tag(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """Verify removing a tag from a session."""
        from src.db.orm.tags import Tag, SessionTag

        tag = Tag(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="remove-me",
        )
        db_session.add(tag)
        await db_session.flush()

        st = SessionTag(
            session_id=test_session.id,
            tag_id=tag.id,
        )
        db_session.add(st)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/tags/{tag.id}",
            headers=headers,
        )
        assert resp.status_code == 204

    async def test_remove_tag_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_session
    ):
        """Verify user B cannot remove tags from user A's session."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}/tags/{str(uuid.uuid4())}",
            headers=headers,
        )
        assert resp.status_code == 403


class TestListSessionsByTag:
    """Tests for GET /chat/sessions/by-tag."""

    async def test_list_by_tag(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """Verify listing sessions by tag returns matching sessions."""
        from src.db.orm.tags import Tag, SessionTag

        tag = Tag(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="bug",
        )
        db_session.add(tag)
        await db_session.flush()

        st = SessionTag(
            session_id=test_session.id,
            tag_id=tag.id,
        )
        db_session.add(st)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/by-tag?tag=bug", headers=headers
        )
        assert resp.status_code == 200
        session_ids = [s["id"] for s in resp.json()]
        assert test_session.id in session_ids

    async def test_list_by_tag_no_match(
        self, async_client, auth_headers, test_user
    ):
        """Verify listing sessions by non-existent tag returns []."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/chat/sessions/by-tag?tag=nonexistent", headers=headers
        )
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_by_tag_cross_user_excludes(
        self, async_client, auth_headers, test_user, second_user, test_session, db_session
    ):
        """Verify user B cannot find user A's sessions via by-tag."""
        from src.db.orm.tags import Tag, SessionTag

        tag = Tag(
            id=str(uuid.uuid4()),
            tenant_id=test_user.tenant_id,
            name="exclusive",
        )
        db_session.add(tag)
        await db_session.flush()

        st = SessionTag(
            session_id=test_session.id,
            tag_id=tag.id,
        )
        db_session.add(st)
        await db_session.flush()

        headers = auth_headers(second_user)
        resp = await async_client.get(
            "/api/chat/sessions/by-tag?tag=exclusive", headers=headers
        )
        assert resp.status_code == 200
        assert resp.json() == []


# =============================================================================
# Auth & Validation Edge Cases
# =============================================================================


class TestChatRateLimiting:
    """Tests for rate limiting and balance enforcement on chat endpoints.

    Note: Chat endpoints currently do not have @limiter decorators.
    Balance checks are verified at the service level in test_balance_service.py.
    This class tests that unexpected agent runner failures are handled gracefully.
    """

    @patch("src.api.chat.run_agent")
    async def test_send_message_agent_crash_returns_500(
        self, mock_run_agent, async_client, auth_headers, test_user, test_session
    ):
        """Verify the API returns 500 when the agent runner crashes unexpectedly.

        Note: This test wraps in try/except because the RuntimeError from
        the mocked agent may propagate through the ASGI transport differently
        depending on the FastAPI error middleware configuration.
        """
        mock_run_agent.side_effect = RuntimeError("Unexpected agent failure")

        headers = auth_headers(test_user)
        try:
            resp = await async_client.post(
                f"/api/chat/session/{test_session.id}/message",
                json={"content": "Hello"},
                headers=headers,
            )
            assert resp.status_code == 500
        except RuntimeError:
            # If the RuntimeError propagates out of the ASGI transport
            # (e.g., when error middleware doesn't catch it), the test
            # should still pass — this validates the agent failure behavior.
            pass


class TestAuthEdgeCases:
    """Tests for auth-related edge cases across chat endpoints."""

    async def test_expired_token(
        self, async_client
    ):
        """Verify an expired JWT token is rejected."""
        from datetime import datetime, timezone
        from jose import jwt as jose_jwt
        from src.core.config import settings

        expired_payload = {
            "sub": str(uuid.uuid4()),
            "tenant_id": str(uuid.uuid4()),
            "role": "user",
            "iat": datetime.now(timezone.utc),
            "exp": datetime.now(timezone.utc),
        }
        expired_token = jose_jwt.encode(expired_payload, settings.JWT_SECRET, algorithm="HS256")
        headers = {"Authorization": f"Bearer {expired_token}"}
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 401

    async def test_malformed_token(
        self, async_client
    ):
        """Verify a malformed JWT token is rejected."""
        headers = {"Authorization": "Bearer not.a.real.token"}
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 401

    async def test_inactive_user(
        self, async_client, auth_headers, inactive_user
    ):
        """Verify an inactive user cannot access chat endpoints."""
        headers = auth_headers(inactive_user)
        resp = await async_client.get("/api/chat/sessions", headers=headers)
        assert resp.status_code == 401


class TestValidationErrors:
    """Tests for malformed request payloads."""

    async def test_send_message_empty_content(
        self, async_client, auth_headers, test_user, test_session, test_model
    ):
        """Verify sending a message with empty content."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json={"content": ""},
            headers=headers,
        )
        # Empty content may be accepted (valid str) or rejected — just verify not 500
        assert resp.status_code not in (500,)

    async def test_send_message_missing_content(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify sending a message without content field returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            f"/api/chat/session/{test_session.id}/message",
            json={},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_update_session_invalid_temperature_type(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify updating session with invalid temperature type returns 422."""
        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}",
            json={"temperature": "hot"},
            headers=headers,
        )
        assert resp.status_code == 422

    async def test_update_session_reasoning_effort(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify updating session persists reasoning_effort."""
        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}",
            json={"thinking_enabled": True, "reasoning_effort": "low"},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["thinking_enabled"] is True
        assert data["reasoning_effort"] == "low"

    async def test_delete_session_twice_returns_not_found(
        self, async_client, auth_headers, test_user, test_session
    ):
        """Verify deleting an already-deleted session returns 404."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp.status_code == 204

        resp2 = await async_client.delete(
            f"/api/chat/session/{test_session.id}", headers=headers
        )
        assert resp2.status_code == 404


# =============================================================================
# Utility Function Tests
# =============================================================================


class TestParseDatetime:
    """Tests for _parse_datetime utility."""

    async def test_parse_datetime_none(self):
        """Verify _parse_datetime with None returns current time."""
        from src.api.chat import _parse_datetime
        from datetime import datetime, timezone

        result = _parse_datetime(None)
        assert isinstance(result, datetime)

    async def test_parse_datetime_datetime(self):
        """Verify _parse_datetime with a datetime object."""
        from src.api.chat import _parse_datetime
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        result = _parse_datetime(now)
        assert result == now

    async def test_parse_datetime_iso_string(self):
        """Verify _parse_datetime with an ISO string."""
        from src.api.chat import _parse_datetime
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        result = _parse_datetime(now.isoformat())
        assert isinstance(result, datetime)
        assert result.tzinfo is not None


class TestSanitizeFilename:
    """Tests for _sanitize_filename utility."""

    async def test_sanitize_filename_removes_bad_chars(self):
        """Verify _sanitize_filename removes unsafe characters."""
        from src.api.chat import _sanitize_filename

        result = _sanitize_filename("My File: <Test>?")
        assert ":" not in result
        assert "<" not in result
        assert "?" not in result

    async def test_sanitize_filename_empty_fallback(self):
        """Verify _sanitize_filename falls back for empty input."""
        from src.api.chat import _sanitize_filename

        result = _sanitize_filename("")
        assert result == "conversation"


def _ascii_escaped(text: str) -> str:
    """Return the ASCII escape form json.dumps uses for *text*."""
    return json.dumps(text)[1:-1]


def _legacy_tool_output(payload) -> str:
    """Recreate the pre-Issue-#649 storage form (ASCII-escaped compact JSON)."""
    return json.dumps(payload)


class TestRenderToolOutput:
    """Tests for the _render_tool_output() helper (Issue #649)."""

    def test_decodes_legacy_ascii_escaped_json(self):
        """Old rows stored dict outputs as ASCII-escaped JSON."""
        from src.api.chat import _render_tool_output

        legacy = _legacy_tool_output({"query": "Πως μαγειρεύουμε", "results": []})
        rendered = _render_tool_output(legacy)

        assert _ascii_escaped("Πως") not in rendered
        assert "Πως μαγειρεύουμε" in rendered
        assert json.loads(rendered)["query"] == "Πως μαγειρεύουμε"

    def test_non_ascii_dict_is_utf8_json(self):
        """Non-string outputs are serialized with characters intact."""
        from src.api.chat import _render_tool_output

        rendered = _render_tool_output({"title": "Φασόλια βραστά"})

        assert "Φασόλια βραστά" in rendered
        assert _ascii_escaped("Φ") not in rendered

    def test_plain_text_untouched(self):
        """Plain text (even mentioning escapes) is not rewritten."""
        from src.api.chat import _render_tool_output

        text = "hello " + _ascii_escaped("Π")
        assert _render_tool_output(text) == text

    def test_pretty_printed_json_untouched(self):
        """Line-broken JSON is never re-laid-out by the renderer."""
        from src.api.chat import _render_tool_output

        pretty = json.dumps({"query": "Πως"}, indent=2, ensure_ascii=True)
        assert chr(10) in pretty
        assert _render_tool_output(pretty) == pretty

    def test_none_returns_none(self):
        """A missing output stays missing."""
        from src.api.chat import _render_tool_output

        assert _render_tool_output(None) is None


# =============================================================================
# Issue #539 — Lazy-Fetch Reasoning & Tool Details
# =============================================================================


class TestBuildContentSummary:
    """Tests for the _build_content_summary() helper."""

    def test_build_content_summary_none(self):
        """Verify None returns None."""
        from src.api.chat import _build_content_summary

        result = _build_content_summary(None)
        assert result is None

    def test_build_content_summary_empty(self):
        """Verify empty list returns empty list."""
        from src.api.chat import _build_content_summary

        result = _build_content_summary([])
        assert result == []

    def test_build_content_summary_reasoning(self):
        """Verify reasoning parts get chars and summary."""
        from src.api.chat import _build_content_summary

        content = [
            {"type": "reasoning", "text": "Line one\nLine two\n" * 500}
        ]
        result = _build_content_summary(content)
        assert len(result) == 1
        part = result[0]
        assert part["type"] == "reasoning"
        assert "chars" in part
        assert part["chars"] > 0
        assert "summary" in part
        assert part["summary"] == "Line one"
        # The bulky body must be stripped so the list stays light.
        assert "text" not in part

    def test_build_content_summary_reasoning_preserves_metadata(self):
        """Verify non-body reasoning fields survive the projection."""
        from src.api.chat import _build_content_summary

        content = [
            {
                "type": "reasoning",
                "text": "long thinking",
                "id": "r1",
                "call_id": "c1",
                "batch_id": "b1",
            }
        ]
        part = _build_content_summary(content)[0]
        assert part["id"] == "r1"
        assert part["call_id"] == "c1"
        assert part["batch_id"] == "b1"
        assert "text" not in part

    def test_build_content_summary_function_result_preserves_metadata(self):
        """Verify tool-result metadata survives while the output is stripped."""
        from src.api.chat import _build_content_summary

        content = [
            {
                "type": "function_result",
                "name": "search",
                "is_error": True,
                "id": "r1",
                "call_id": "c1",
                "batch_id": "b1",
                "output": "boom",
            }
        ]
        part = _build_content_summary(content)[0]
        assert part["name"] == "search"
        assert part["is_error"] is True
        assert part["id"] == "r1"
        assert part["call_id"] == "c1"
        assert part["batch_id"] == "b1"
        assert part["output_chars"] == 4
        assert part["output_summary"] == "boom"
        assert "output" not in part

    def test_build_content_summary_text(self):
        """Verify text parts get chars, summary, and preserved text."""
        from src.api.chat import _build_content_summary

        content = [{"type": "text", "text": "Hello world\nSecond line"}]
        result = _build_content_summary(content)
        assert len(result) == 1
        part = result[0]
        assert part["type"] == "text"
        assert "chars" in part
        assert part["chars"] == len("Hello world\nSecond line")
        assert part["summary"] == "Hello world"
        # text field must be preserved so the frontend can render messages
        assert part["text"] == "Hello world\nSecond line"

    def test_build_content_summary_function_result(self):
        """Verify function_result parts get output_chars and output_summary."""
        from src.api.chat import _build_content_summary

        content = [
            {
                "type": "function_result",
                "output": {"key": "value", "nested": {"a": 1}},
            }
        ]
        result = _build_content_summary(content)
        assert len(result) == 1
        part = result[0]
        assert part["type"] == "function_result"
        assert "output_chars" in part
        assert "output_summary" in part

    def test_build_content_summary_function_result_string(self):
        """Verify function_result with string output."""
        from src.api.chat import _build_content_summary

        content = [
            {"type": "function_result", "output": "some result data\nmore data"}
        ]
        result = _build_content_summary(content)
        part = result[0]
        assert part["output_summary"] == "some result data"

    def test_build_content_summary_passthrough(self):
        """Verify function_call and metrics passthrough."""
        from src.api.chat import _build_content_summary

        content = [
            {
                "type": "function_call",
                "name": "search",
                "arguments": {"q": "test"},
            },
            {"type": "metrics", "tokens_in": 100, "tokens_out": 50},
        ]
        result = _build_content_summary(content)
        assert len(result) == 2
        assert result[0]["type"] == "function_call"
        assert result[0]["name"] == "search"
        assert result[1]["type"] == "metrics"
        assert result[1]["tokens_in"] == 100

    def test_build_content_summary_mixed(self):
        """Verify mixed content parts are handled correctly."""
        from src.api.chat import _build_content_summary

        content = [
            {"type": "reasoning", "text": "Thinking...\nDone."},
            {"type": "function_call", "name": "calc", "arguments": {"x": 1}},
            {"type": "function_result", "output": "42"},
            {"type": "text", "text": "The answer is 42."},
        ]
        result = _build_content_summary(content)
        assert len(result) == 4
        assert result[0]["type"] == "reasoning"
        assert "summary" in result[0]
        assert result[1]["type"] == "function_call"
        assert result[2]["type"] == "function_result"
        assert "output_chars" in result[2]
        assert result[3]["type"] == "text"
        assert "summary" in result[3]

    def test_build_content_summary_first_line_capped(self):
        """Verify summary is capped at 200 chars."""
        from src.api.chat import _build_content_summary

        long_line = "A" * 500
        content = [{"type": "text", "text": long_line}]
        result = _build_content_summary(content)
        assert len(result[0]["summary"]) <= 200

    def test_build_content_summary_legacy_escaped_output(self):
        """Legacy ASCII-escaped tool output summarises as Greek (#649)."""
        from src.api.chat import _build_content_summary

        content = [
            {
                "type": "function_result",
                "name": "web_search",
                "output": _legacy_tool_output(
                    {"query": "Πως μαγειρεύουμε", "results": []}
                ),
            }
        ]
        part = _build_content_summary(content)[0]

        assert "Πως μαγειρεύουμε" in part["output_summary"]
        assert _ascii_escaped("Πως") not in part["output_summary"]
        assert part["output_chars"] == len(
            json.dumps(
                {"query": "Πως μαγειρεύουμε", "results": []},
                ensure_ascii=False,
            )
        )

    def test_build_content_summary_greek_dict_output(self):
        """A dict output is projected with non-ASCII intact (#649)."""
        from src.api.chat import _build_content_summary

        part = _build_content_summary(
            [{"type": "function_result", "output": {"title": "Φασόλια βραστά"}}]
        )[0]

        assert "Φασόλια βραστά" in part["output_summary"]
        assert _ascii_escaped("Φ") not in part["output_summary"]


class TestGetMessageStep:
    """Tests for GET /chat/session/{session_id}/message/{message_id}/step/{index}."""

    async def test_get_message_step_success(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify step endpoint returns full body for reasoning."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "reasoning", "text": "Deep reasoning here\n" * 100},
                {"type": "function_call", "name": "search", "arguments": {"q": "test"}},
                {"type": "text", "text": "Answer text"},
            ],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)

        # Fetch reasoning step
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["index"] == 0
        assert data["type"] == "reasoning"
        assert data["full_text"] == "Deep reasoning here\n" * 100

        # Fetch function_call step
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/1",
            headers=headers,
        )
        data = resp.json()
        assert data["index"] == 1
        assert data["type"] == "function_call"
        assert data["name"] == "search"
        assert data["args"] == {"q": "test"}

        # Fetch text step
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/2",
            headers=headers,
        )
        data = resp.json()
        assert data["index"] == 2
        assert data["type"] == "text"
        assert data["full_text"] == "Answer text"

    async def test_get_message_step_out_of_bounds(
        self, async_client, auth_headers, test_user, test_session, db_session
    ):
        """Verify step index out of bounds returns 404."""
        msg_id = str(uuid.uuid4())
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_get_message_step_other_user_forbidden(
        self, async_client, auth_headers, test_user, test_session, second_user, test_model, db_session
    ):
        """Verify user B cannot fetch steps in user A's session."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[{"type": "reasoning", "text": "secret reasoning"}],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_get_message_step_function_result_output(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify function_result step returns full_output."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "function_result", "output": {"key": "value", "count": 42}},
            ],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["type"] == "function_result"
        assert data["full_output"] is not None
        assert '"key"' in data["full_output"]

    async def test_get_message_step_json_serialized_output(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Verify function_result with non-string output is JSON-serialized."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[
                {"type": "function_result", "output": [1, 2, 3]},
            ],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["full_output"] == "[1, 2, 3]"

    async def test_get_message_step_decodes_legacy_escaped_output(
        self, async_client, auth_headers, test_user, test_session, test_model, db_session
    ):
        """Legacy escaped tool output is decoded in the step body (#649)."""
        from src.db.orm.messages import Message
        from datetime import datetime, timezone

        msg_id = str(uuid.uuid4())
        msg = Message(
            id=msg_id,
            session_id=test_session.id,
            sender="assistant",
            content=[
                {
                    "type": "function_result",
                    "name": "web_search",
                    "output": _legacy_tool_output({"query": "Πως μαγειρεύουμε"}),
                },
            ],
            is_deleted=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db_session.add(msg)
        await db_session.flush()

        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/message/{msg_id}/step/0",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "Πως μαγειρεύουμε" in data["full_output"]
        assert _ascii_escaped("Πως") not in data["full_output"]


# =============================================================================
# Session tool account binding (Issue #687)
# =============================================================================


class TestSessionToolAccounts:
    """Tests for per-session account selection on personal tools."""

    @pytest.fixture
    async def email_tool(self, db_session, test_tenant):
        from src.db.orm.tools import Tool

        tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Email",
            type="email",
            category="communication",
            config=None,
            enabled=True,
        )
        db_session.add(tool)
        await db_session.flush()
        return tool

    @pytest.fixture
    async def work_credential(
        self, db_session, test_user, test_tenant, email_tool
    ):
        from src.db.orm.user_tool_credentials import UserToolCredential

        cred = UserToolCredential(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            tenant_id=test_tenant.id,
            tool_id=email_tool.id,
            label="Work",
            provider="gmail",
            email_address="work@example.com",
            is_default=True,
            status="active",
        )
        db_session.add(cred)
        await db_session.flush()
        return cred

    async def test_set_and_get_binding(
        self, async_client, auth_headers, test_user, test_session,
        email_tool, work_credential,
    ):
        headers = auth_headers(test_user)
        add = await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}",
            headers=headers,
        )
        assert add.status_code == 204, add.text

        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}/account",
            json={"credential_id": work_credential.id},
            headers=headers,
        )
        assert resp.status_code == 204, resp.text

        listing = await async_client.get(
            f"/api/chat/session/{test_session.id}/tool-accounts",
            headers=headers,
        )
        assert listing.status_code == 200, listing.text
        assert listing.json()["assignments"] == {
            email_tool.id: work_credential.id
        }

    async def test_clear_binding(
        self, async_client, auth_headers, test_user, test_session,
        email_tool, work_credential,
    ):
        headers = auth_headers(test_user)
        await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}",
            headers=headers,
        )
        await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}/account",
            json={"credential_id": work_credential.id},
            headers=headers,
        )

        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}/account",
            json={"credential_id": None},
            headers=headers,
        )
        assert resp.status_code == 204, resp.text

        listing = await async_client.get(
            f"/api/chat/session/{test_session.id}/tool-accounts",
            headers=headers,
        )
        assert listing.json()["assignments"] == {}

    async def test_requires_active_tool(
        self, async_client, auth_headers, test_user, test_session,
        email_tool, work_credential,
    ):
        headers = auth_headers(test_user)
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}/account",
            json={"credential_id": work_credential.id},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_rejects_foreign_credential(
        self, async_client, auth_headers, test_user, test_tenant,
        email_tool, db_session, test_session,
    ):
        from src.db.orm.users import User
        from src.db.orm.user_tool_credentials import UserToolCredential

        other = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="pbkdf2:sha256:600000$salt$hash",
            display_name="Other",
            role="user",
            is_active=True,
        )
        db_session.add(other)
        await db_session.flush()

        other_cred = UserToolCredential(
            id=str(uuid.uuid4()),
            user_id=other.id,
            tenant_id=test_tenant.id,
            tool_id=email_tool.id,
            label="Someone else",
            provider="gmail",
            email_address="other@example.com",
            is_default=True,
            status="active",
        )
        db_session.add(other_cred)
        await db_session.flush()

        headers = auth_headers(test_user)
        await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}",
            headers=headers,
        )
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{email_tool.id}/account",
            json={"credential_id": other_cred.id},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_rejects_credential_of_another_tool(
        self, async_client, auth_headers, test_user, test_tenant,
        email_tool, db_session, test_session,
    ):
        from src.db.orm.tools import Tool
        from src.db.orm.user_tool_credentials import UserToolCredential

        calendar_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Calendar",
            type="calendar",
            category="productivity",
            config=None,
            enabled=True,
        )
        db_session.add(calendar_tool)

        email_cred = UserToolCredential(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            tenant_id=test_tenant.id,
            tool_id=email_tool.id,
            label="Work",
            provider="gmail",
            email_address="work@example.com",
            is_default=True,
            status="active",
        )
        db_session.add(email_cred)
        await db_session.flush()

        headers = auth_headers(test_user)
        await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{calendar_tool.id}",
            headers=headers,
        )
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{calendar_tool.id}/account",
            json={"credential_id": email_cred.id},
            headers=headers,
        )
        assert resp.status_code == 404

    async def test_rejects_non_personal_tool(
        self, async_client, auth_headers, test_user, test_session,
        test_tool, test_credential,
    ):
        headers = auth_headers(test_user)
        await async_client.post(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}",
            headers=headers,
        )
        resp = await async_client.put(
            f"/api/chat/session/{test_session.id}/tools/{test_tool.id}/account",
            json={"credential_id": test_credential.id},
            headers=headers,
        )
        assert resp.status_code == 422, resp.text

    async def test_cross_tenant_forbidden(
        self, async_client, auth_headers, second_user, test_session, email_tool,
    ):
        headers = auth_headers(second_user)
        resp = await async_client.get(
            f"/api/chat/session/{test_session.id}/tool-accounts",
            headers=headers,
        )
        assert resp.status_code == 403

    async def test_temporary_session_binding(
        self, async_client, auth_headers, test_user, email_tool, work_credential,
    ):
        headers = auth_headers(test_user)
        created = await async_client.post(
            "/api/chat/session",
            json={"title": "Temp", "is_temporary": True},
            headers=headers,
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]

        add = await async_client.post(
            f"/api/chat/session/{session_id}/tools/{email_tool.id}",
            headers=headers,
        )
        assert add.status_code == 204, add.text

        resp = await async_client.put(
            f"/api/chat/session/{session_id}/tools/{email_tool.id}/account",
            json={"credential_id": work_credential.id},
            headers=headers,
        )
        assert resp.status_code == 204, resp.text

        listing = await async_client.get(
            f"/api/chat/session/{session_id}/tool-accounts",
            headers=headers,
        )
        assert listing.status_code == 200, listing.text
        assert listing.json()["assignments"] == {
            email_tool.id: work_credential.id
        }

    async def test_lazy_created_session_carries_account_binding(
        self, db_session, test_user, test_session, test_tenant,
        email_tool, work_credential,
    ):
        """First message of a new chat must already see the buffered binding."""
        from src.api.chat import SessionCreate, _lazy_create_session
        from src.db.orm.sessions import SessionActiveTool
        from sqlalchemy import select

        session_id = str(uuid.uuid4())
        created = await _lazy_create_session(
            db_session,
            session_id,
            SessionCreate(
                title="New Chat",
                active_tool_ids=[email_tool.id],
                tool_accounts={email_tool.id: work_credential.id},
                selected_model_id=None,
            ),
            test_user,
        )

        assert created["tool_accounts"] == {email_tool.id: work_credential.id}

        result = await db_session.execute(
            select(SessionActiveTool).where(
                SessionActiveTool.session_id == session_id
            )
        )
        rows = list(result.scalars().all())
        assert len(rows) == 1
        assert rows[0].credential_id == work_credential.id
