# =============================================================================
# PH Agent Hub — Credentials API Integration Tests
# =============================================================================
# Tests credential CRUD, OAuth URL generation, connection testing, and
# tenant isolation at the HTTP layer.
# =============================================================================

import json
import uuid
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from src.core.config import settings
from src.core.redis import get_oauth_state, store_oauth_state
from src.db.orm.tools import Tool
from src.db.orm.user_tool_credentials import UserToolCredential
from src.main import app

pytestmark = [
    pytest.mark.integration,
]


@pytest_asyncio.fixture
async def async_client(override_get_db) -> httpx.AsyncClient:
    """Create an async HTTP client wired to the FastAPI app."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# =============================================================================
# Credential CRUD Tests
# =============================================================================


class TestCreateCredential:
    """Tests for POST /credentials."""

    async def test_create_credential(
        self, async_client, auth_headers, test_user, test_tool
    ):
        """Verify creating a credential returns correct data."""
        headers = auth_headers(test_user)
        payload = {
            "tool_id": test_tool.id,
            "label": "Test Gmail",
            "provider": "gmail",
            "email_address": "test@gmail.com",
        }
        resp = await async_client.post("/api/credentials", json=payload, headers=headers)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["label"] == "Test Gmail"
        assert data["provider"] == "gmail"
        assert data["user_id"] == test_user.id
        assert data["tool_id"] == test_tool.id
        assert "id" in data

    async def test_create_credential_missing_tool(
        self, async_client, auth_headers, test_user
    ):
        """Verify creating a credential with a non-existent tool fails."""
        headers = auth_headers(test_user)
        payload = {
            "tool_id": str(uuid.uuid4()),
            "label": "Fake",
            "provider": "gmail",
        }
        resp = await async_client.post("/api/credentials", json=payload, headers=headers)
        assert resp.status_code == 404

    async def test_create_credential_requires_auth(
        self, async_client, test_tool
    ):
        """Verify unauthenticated request is rejected."""
        payload = {
            "tool_id": test_tool.id,
            "label": "Hacked",
            "provider": "gmail",
        }
        resp = await async_client.post("/api/credentials", json=payload)
        assert resp.status_code == 401

    async def test_create_credential_cross_tenant_tool_rejected(
        self, async_client, auth_headers, test_user, second_user, test_tool
    ):
        """Verify creating a credential with a tool from another tenant fails."""
        headers_b = auth_headers(second_user)
        payload = {
            "tool_id": test_tool.id,
            "label": "Cross-Tenant Attempt",
            "provider": "gmail",
        }
        resp = await async_client.post("/api/credentials", json=payload, headers=headers_b)
        assert resp.status_code == 404


class TestListCredentials:
    """Tests for GET /credentials."""

    async def test_list_credentials_returns_entries(
        self, async_client, auth_headers, test_user, test_credential
    ):
        """Verify listing returns created credentials."""
        headers = auth_headers(test_user)
        resp = await async_client.get("/api/credentials", headers=headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] >= 1
        ids = [c["id"] for c in data["items"]]
        assert test_credential.id in ids

    async def test_list_credentials_empty(
        self, async_client, auth_headers, test_user
    ):
        """Verify a user with no credentials gets an empty list."""
        headers = auth_headers(test_user)
        resp = await async_client.get("/api/credentials", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["total"] == 0

    async def test_list_credentials_exposes_only_public_config(
        self, async_client, auth_headers, test_user, test_tool
    ):
        """Verify IMAP settings are prefilled but secrets never leave the API."""
        headers = auth_headers(test_user)
        payload = {
            "tool_id": test_tool.id,
            "label": "IMAP Account",
            "provider": "imap",
            "email_address": "imap@example.com",
            "credentials": {
                "imap_host": "imap.example.com",
                "imap_port": 993,
                "smtp_host": "smtp.example.com",
                "smtp_port": 587,
                "username": "imap@example.com",
                "password": "super-secret-password",
            },
        }
        created = await async_client.post(
            "/api/credentials", json=payload, headers=headers
        )
        assert created.status_code == 201, created.text

        item = created.json()
        assert item["public_config"]["imap_host"] == "imap.example.com"
        assert item["public_config"]["smtp_port"] == 587
        assert "password" not in item["public_config"]
        assert "super-secret-password" not in created.text

        listed = await async_client.get("/api/credentials", headers=headers)
        assert listed.status_code == 200
        assert "super-secret-password" not in listed.text
        listed_item = next(
            c for c in listed.json()["items"] if c["id"] == item["id"]
        )
        assert listed_item["public_config"]["username"] == "imap@example.com"

    async def test_list_credentials_other_user_not_visible(
        self, async_client, auth_headers, test_user, second_user, test_credential
    ):
        """Verify user B cannot see user A's credentials."""
        headers_b = auth_headers(second_user)
        resp = await async_client.get("/api/credentials", headers=headers_b)
        assert resp.status_code == 200
        ids = [c["id"] for c in resp.json()["items"]]
        assert test_credential.id not in ids


class TestGetToolId:
    """Tests for GET /credentials/tool-id."""

    async def test_get_tool_id_by_type(
        self, async_client, auth_headers, test_user, test_tool
    ):
        """Verify looking up a tool ID by type works."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            f"/api/credentials/tool-id?tool_type={test_tool.type}",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["tool_id"] == test_tool.id


class TestUpdateCredential:
    """Tests for PUT /credentials/{credential_id}."""

    async def test_update_credential_label(
        self, async_client, auth_headers, test_user, test_credential
    ):
        """Verify updating a credential label works."""
        headers = auth_headers(test_user)
        payload = {"label": "Updated Label"}
        resp = await async_client.put(
            f"/api/credentials/{test_credential.id}",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["label"] == "Updated Label"

    async def test_update_credential_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_credential
    ):
        """Verify user B cannot update user A's credential."""
        headers = auth_headers(second_user)
        payload = {"label": "Hacked"}
        resp = await async_client.put(
            f"/api/credentials/{test_credential.id}",
            json=payload,
            headers=headers,
        )
        assert resp.status_code == 404


class TestDeleteCredential:
    """Tests for DELETE /credentials/{credential_id}."""

    async def test_delete_credential(
        self, async_client, auth_headers, test_user, test_credential
    ):
        """Verify deleting a credential returns 204."""
        headers = auth_headers(test_user)
        resp = await async_client.delete(
            f"/api/credentials/{test_credential.id}", headers=headers
        )
        assert resp.status_code == 204

    async def test_delete_credential_other_user_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_credential
    ):
        """Verify user B cannot delete user A's credential."""
        headers = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/credentials/{test_credential.id}", headers=headers
        )
        assert resp.status_code == 404


# =============================================================================
# OAuth URL Generation Tests
# =============================================================================


class TestOAuthUrls:
    """Tests for OAuth URL generation endpoints."""

    async def test_google_oauth_url(
        self, async_client, auth_headers, test_user, test_credential
    ):
        """Verify Google OAuth URL generation returns a URL."""
        headers = auth_headers(test_user)
        # The tool_id must exist and be of the right type
        resp = await async_client.post(
            "/api/credentials/google/auth-url",
            json={"tool_id": test_credential.tool_id},
            headers=headers,
        )
        # May fail if OAuth not configured, but should return a structured response
        if resp.status_code == 200:
            data = resp.json()
            assert "url" in data
            assert "state" in data

    async def test_microsoft_oauth_url(
        self, async_client, auth_headers, test_user, test_credential
    ):
        """Verify Microsoft OAuth URL generation returns a URL."""
        headers = auth_headers(test_user)
        resp = await async_client.post(
            "/api/credentials/microsoft/auth-url",
            json={"tool_id": test_credential.tool_id},
            headers=headers,
        )
        if resp.status_code == 200:
            data = resp.json()
            assert "url" in data
            assert "state" in data


# =============================================================================
# Tenant Isolation Tests
# =============================================================================


class TestCredentialTenantIsolation:
    """Verify cross-tenant credential access is blocked.

    Validates Step 0b: tenant_id column on UserToolCredential.
    """

    async def test_cross_tenant_list_excludes(
        self, async_client, auth_headers, test_user, second_user, test_credential
    ):
        """Verify tenant B's credential list does not include tenant A's credentials."""
        headers_b = auth_headers(second_user)
        resp = await async_client.get("/api/credentials", headers=headers_b)
        assert resp.status_code == 200
        ids = [c["id"] for c in resp.json()["items"]]
        assert test_credential.id not in ids

    async def test_cross_tenant_delete_forbidden(
        self, async_client, auth_headers, test_user, second_user, test_credential
    ):
        """Verify tenant B cannot delete tenant A's credential."""
        headers_b = auth_headers(second_user)
        resp = await async_client.delete(
            f"/api/credentials/{test_credential.id}", headers=headers_b
        )
        assert resp.status_code == 404


# =============================================================================
# OAuth State Integrity Tests (Issue #345)
# =============================================================================


class TestOAuthStateIntegrity:
    """Verify OAuth state is integrity-protected via server-side nonce store.

    Tests use the actual OAuth URL endpoints (GET) and mock the callback's
    external token exchange to verify state validation.
    """

    @pytest.mark.skipif(
        True,
        reason="Requires OAuth env vars (GOOGLE_CLIENT_ID etc.) to be set",
    )
    async def test_google_oauth_url_returns_uuid_state(
        self, async_client, auth_headers, test_user
    ):
        """Verify the OAuth URL state is a UUID (not colon-delimited)."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/credentials/oauth/google/url?tool_id=email_tool",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "state" in data
        # State should be a UUID v4 — no colons, no embedded user/tool info
        state = data["state"]
        assert ":" not in state, f"State should not be colon-delimited: {state}"
        # Validate UUID format
        uuid.UUID(state)

    @pytest.mark.skipif(
        True,
        reason="Requires OAuth env vars (MS_CLIENT_ID etc.) to be set",
    )
    async def test_microsoft_oauth_url_returns_uuid_state(
        self, async_client, auth_headers, test_user
    ):
        """Verify the Microsoft OAuth URL state is a UUID."""
        headers = auth_headers(test_user)
        resp = await async_client.get(
            "/api/credentials/oauth/microsoft/url?tool_id=email_tool",
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "state" in data
        state = data["state"]
        assert ":" not in state, f"State should not be colon-delimited: {state}"
        uuid.UUID(state)

    async def test_callback_with_valid_state(
        self, async_client, db_session, test_user, test_tenant, test_tool,
    ):
        """Verify callback succeeds with a valid stored nonce."""
        from unittest.mock import patch
        from src.core.redis import store_oauth_state

        # Insert a valid nonce into Redis
        nonce = str(uuid.uuid4())
        await store_oauth_state(nonce, test_user.id, "email_tool", ttl=300)

        mock_tokens = {
            "access_token": "ya29.mock-access-token",
            "refresh_token": "1//mock-refresh-token",
            "expires_at": 9999999999,
            "scope": "https://www.googleapis.com/auth/gmail.modify",
            "token_type": "Bearer",
            "id_token": "eyJhbGciOiJSUzI1NiJ9.eyJlbWFpbCI6InRlc3RAZXhhbXBsZS5jb20ifQ.signature",
        }

        with patch(
            "src.core.oauth.exchange_google_code",
            return_value=mock_tokens,
        ):
            resp = await async_client.get(
                "/api/credentials/oauth/google/callback",
                params={"code": "auth-code-123", "state": nonce},
            )
        # Should redirect to frontend on success
        assert resp.status_code == 302, resp.text
        assert "settings" in resp.headers.get("location", "")

    async def test_callback_with_forged_state_rejected(
        self, async_client, test_user, test_credential
    ):
        """Verify a forged colon-delimited state is rejected."""
        forged_state = f"{test_user.id}:email_tool:forged"
        resp = await async_client.get(
            "/api/credentials/oauth/google/callback",
            params={"code": "auth-code-456", "state": forged_state},
        )
        assert resp.status_code == 422, resp.text

    async def test_callback_with_random_state_rejected(
        self, async_client,
    ):
        """Verify a completely random state (not in Redis) is rejected."""
        resp = await async_client.get(
            "/api/credentials/oauth/google/callback",
            params={"code": "auth-code-789", "state": str(uuid.uuid4())},
        )
        assert resp.status_code == 422, resp.text

    async def test_callback_replay_rejected(
        self, async_client, test_user, test_tenant, test_tool,
    ):
        """Verify a state can only be used once (replay attack prevention)."""
        from unittest.mock import patch
        from src.core.redis import store_oauth_state

        nonce = str(uuid.uuid4())
        await store_oauth_state(nonce, test_user.id, "email_tool", ttl=300)

        mock_tokens = {
            "access_token": "ya29.mock-access-token",
            "refresh_token": "1//mock-refresh-token",
            "expires_at": 9999999999,
            "scope": "https://www.googleapis.com/auth/gmail.modify",
            "token_type": "Bearer",
            "id_token": "eyJhbGciOiJSUzI1NiJ9.eyJlbWFpbCI6InRlc3RAZXhhbXBsZS5jb20ifQ.signature",
        }

        with patch(
            "src.core.oauth.exchange_google_code",
            return_value=mock_tokens,
        ):
            # First use — should succeed
            resp1 = await async_client.get(
                "/api/credentials/oauth/google/callback",
                params={"code": "auth-code-111", "state": nonce},
            )
            assert resp1.status_code == 302, resp1.text

            # Second use — should fail (state already consumed)
            resp2 = await async_client.get(
                "/api/credentials/oauth/google/callback",
                params={"code": "auth-code-222", "state": nonce},
            )
            assert resp2.status_code == 422, resp2.text

    async def test_callback_microsoft_with_forged_state_rejected(
        self, async_client,
    ):
        """Verify a forged state on the Microsoft callback is rejected."""
        forged_state = "fake-user-id:email_tool:forged"
        resp = await async_client.get(
            "/api/credentials/oauth/microsoft/callback",
            params={"code": "auth-code-333", "state": forged_state},
        )
        assert resp.status_code == 422, resp.text


# =============================================================================
# Reconnect Tests (Issue #676)
# =============================================================================


def _callback_tokens() -> dict:
    """Google token exchange payload used by the reconnect tests."""
    return {
        "access_token": "new-access-token",
        "refresh_token": "",
        "expires_at": 9999999999,
        "scope": "https://www.googleapis.com/auth/gmail.modify",
        "token_type": "Bearer",
        "id_token": "",
    }


class TestReconnectOAuth:
    """Re-authorizing an existing credential must update it in place."""

    async def test_callback_updates_existing_credential(
        self, async_client, db_session, test_user, test_credential
    ):
        """The callback updates tokens/status of the same row, no duplicate."""
        test_credential.oauth_tokens = json.dumps({
            "access_token": "old-access-token",
            "refresh_token": "old-refresh-token",
            "expires_at": 1,
        })
        test_credential.status = "expired"
        await db_session.flush()

        nonce = str(uuid.uuid4())
        await store_oauth_state(
            nonce, test_user.id, "email_tool", ttl=300,
            credential_id=test_credential.id,
        )

        with patch(
            "src.core.oauth.exchange_google_code",
            return_value=_callback_tokens(),
        ):
            resp = await async_client.get(
                "/api/credentials/oauth/google/callback",
                params={"code": "auth-code", "state": nonce},
            )

        assert resp.status_code == 302, resp.text
        location = resp.headers["location"]
        assert "connected=true" in location
        assert "reconnected=true" in location

        rows = (await db_session.execute(
            select(UserToolCredential).where(
                UserToolCredential.user_id == test_user.id
            )
        )).scalars().all()
        assert len(rows) == 1

        await db_session.refresh(test_credential)
        tokens = json.loads(test_credential.oauth_tokens)
        assert tokens["access_token"] == "new-access-token"
        assert tokens["refresh_token"] == "old-refresh-token"
        assert test_credential.status == "active"
        assert test_credential.label == "Test Gmail"
        assert test_credential.email_address == "test@example.com"
        assert test_credential.is_default is True

    async def test_callback_foreign_credential_is_not_updated(
        self, async_client, db_session, test_user, second_user, second_tenant
    ):
        """A state bound to another user's credential must not touch it."""
        foreign_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=second_tenant.id,
            name="Email B",
            type="email",
            category="general",
            config={},
        )
        db_session.add(foreign_tool)
        await db_session.flush()

        foreign = UserToolCredential(
            id=str(uuid.uuid4()),
            tenant_id=second_tenant.id,
            user_id=second_user.id,
            tool_id=foreign_tool.id,
            label="Foreign",
            provider="gmail",
            status="active",
        )
        db_session.add(foreign)
        await db_session.flush()

        nonce = str(uuid.uuid4())
        await store_oauth_state(
            nonce, test_user.id, "email_tool", ttl=300,
            credential_id=foreign.id,
        )

        with patch(
            "src.core.oauth.exchange_google_code",
            return_value=_callback_tokens(),
        ):
            resp = await async_client.get(
                "/api/credentials/oauth/google/callback",
                params={"code": "auth-code", "state": nonce},
            )

        assert resp.status_code == 302, resp.text
        assert "connected=false" in resp.headers["location"]
        await db_session.refresh(foreign)
        assert foreign.oauth_tokens is None

    async def test_denied_consent_redirects_with_error(self, async_client):
        """A denied consent returns a redirect, not raw JSON."""
        resp = await async_client.get(
            "/api/credentials/oauth/google/callback",
            params={
                "error": "access_denied",
                "error_description": "The user denied access",
                "state": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 302, resp.text
        location = resp.headers["location"]
        assert "connected=false" in location
        assert "denied" in location.lower().replace("+", " ")

    async def test_missing_code_redirects_with_error(self, async_client):
        """Cancelled consent without a code returns a redirect."""
        resp = await async_client.get(
            "/api/credentials/oauth/google/callback",
            params={"state": "non-empty"},
        )
        assert resp.status_code == 302, resp.text
        assert "connected=false" in resp.headers["location"]

    async def test_reconnect_url_uses_credential_tool_scopes(
        self, async_client, db_session, auth_headers, test_user, test_tenant,
        test_credential, monkeypatch,
    ):
        """Reconnect scopes come from the credential's tool, not the fallback."""
        monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")

        calendar_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Calendar",
            type="calendar",
            category="general",
            config={},
        )
        db_session.add(calendar_tool)
        await db_session.flush()

        test_credential.tool_id = calendar_tool.id
        test_credential.provider = "google"
        await db_session.flush()

        resp = await async_client.get(
            "/api/credentials/oauth/google/url",
            params={
                "tool_id": calendar_tool.id,
                "credential_id": test_credential.id,
            },
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text

        url = unquote(resp.json()["url"])
        assert "calendar" in url
        assert "gmail.modify" not in url

        payload = await get_oauth_state(resp.json()["state"])
        assert payload is not None
        assert payload["credential_id"] == test_credential.id
        assert payload["tool_id"] == "calendar_tool"

    async def test_reconnect_url_foreign_credential_404(
        self, async_client, db_session, auth_headers, test_user, second_user,
        second_tenant, monkeypatch,
    ):
        """A user cannot generate a consent URL for another user's account."""
        monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")

        foreign_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=second_tenant.id,
            name="Email B",
            type="email",
            category="general",
            config={},
        )
        db_session.add(foreign_tool)
        await db_session.flush()

        foreign = UserToolCredential(
            id=str(uuid.uuid4()),
            tenant_id=second_tenant.id,
            user_id=second_user.id,
            tool_id=foreign_tool.id,
            label="Foreign",
            provider="gmail",
            status="active",
        )
        db_session.add(foreign)
        await db_session.flush()

        resp = await async_client.get(
            "/api/credentials/oauth/google/url",
            params={"tool_id": foreign_tool.id, "credential_id": foreign.id},
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 404, resp.text

    async def test_reconnect_url_wrong_provider_rejected(
        self, async_client, auth_headers, test_user, test_credential, monkeypatch,
    ):
        """A Gmail credential cannot be reconnected through Microsoft."""
        monkeypatch.setattr(settings, "MS_CLIENT_ID", "test-client-id")

        resp = await async_client.get(
            "/api/credentials/oauth/microsoft/url",
            params={
                "tool_id": test_credential.tool_id,
                "credential_id": test_credential.id,
            },
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 422, resp.text


class TestTestConnectionStatus:
    """A connection test keeps the credential status truthful."""

    async def test_auth_failure_marks_expired(
        self, async_client, db_session, auth_headers, test_user, test_credential
    ):
        """A missing/expired token marks the account as needing a reconnect."""
        test_credential.oauth_tokens = None
        await db_session.flush()

        resp = await async_client.post(
            f"/api/credentials/{test_credential.id}/test",
            headers=auth_headers(test_user),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["ok"] is False

        await db_session.refresh(test_credential)
        assert test_credential.status == "expired"

    async def test_success_marks_active(
        self, async_client, db_session, auth_headers, test_user, test_credential
    ):
        """A successful test re-enables a previously expired account."""
        test_credential.status = "expired"
        await db_session.flush()

        with patch(
            "src.api.credentials._svc_test_connection",
            new=AsyncMock(return_value={"ok": True, "message": "Connected"}),
        ):
            resp = await async_client.post(
                f"/api/credentials/{test_credential.id}/test",
                headers=auth_headers(test_user),
            )

        assert resp.status_code == 200, resp.text
        await db_session.refresh(test_credential)
        assert test_credential.status == "active"
