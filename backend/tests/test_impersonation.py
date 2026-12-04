# =============================================================================
# PH Agent Hub — Impersonation API Tests (Issue #679)
# =============================================================================
# Covers the admin-only impersonation endpoint, the resulting token's claims
# and effective identity, target restrictions, audit rows, and per-action
# attribution during an impersonation session.
# =============================================================================

import uuid

import pytest
from sqlalchemy import select

from src.core.config import settings
from src.core.jwt import create_access_token, decode_token
from src.db.orm.audit_logs import AuditLog
from src.db.orm.users import User

pytestmark = [
    pytest.mark.security,
    pytest.mark.integration,
]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _start_impersonation(async_client, auth_headers, admin, target) -> dict:
    """Call the start endpoint and return the response body."""
    response = await async_client.post(
        f"/api/admin/users/{target.id}/impersonate",
        headers=auth_headers(admin),
    )
    assert response.status_code == 200, response.text
    return response.json()


class TestImpersonationStart:
    """Tests for POST /admin/users/{id}/impersonate."""

    async def test_admin_can_impersonate_user(
        self, async_client, auth_headers, admin_user, test_user
    ):
        """Verify the admin receives a token that acts as the target."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, test_user
        )

        assert data["token_type"] == "bearer"
        assert data["expires_in"] == settings.IMPERSONATION_TOKEN_TTL_SECONDS
        assert data["impersonated_user"]["id"] == test_user.id
        assert data["impersonated_user"]["email"] == test_user.email

        claims = decode_token(data["access_token"])
        assert claims["sub"] == test_user.id
        assert claims["tenant_id"] == test_user.tenant_id
        assert claims["role"] == test_user.role
        assert claims["imp"] is True
        assert claims["act"]["sub"] == admin_user.id
        assert claims["act"]["role"] == "admin"
        assert claims["exp"] - claims["iat"] == settings.IMPERSONATION_TOKEN_TTL_SECONDS

    async def test_impersonation_token_acts_as_target(
        self, async_client, auth_headers, admin_user, test_user
    ):
        """Verify API calls with the impersonation token resolve as the target."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, test_user
        )

        response = await async_client.get(
            "/api/users/me", headers=_bearer(data["access_token"])
        )
        assert response.status_code == 200, response.text
        assert response.json()["id"] == test_user.id
        assert response.json()["email"] == test_user.email

    async def test_impersonation_token_cannot_reach_admin_api(
        self, async_client, auth_headers, admin_user, test_user
    ):
        """Verify a target with the 'user' role cannot use admin endpoints."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, test_user
        )

        response = await async_client.get(
            "/api/admin/users", headers=_bearer(data["access_token"])
        )
        assert response.status_code == 403

    async def test_manager_cannot_impersonate(
        self, async_client, auth_headers, manager_user, test_user
    ):
        """Verify tenant managers are not allowed to impersonate."""
        response = await async_client.post(
            f"/api/admin/users/{test_user.id}/impersonate",
            headers=auth_headers(manager_user),
        )
        assert response.status_code == 403

    async def test_regular_user_cannot_impersonate(
        self, async_client, auth_headers, test_user, second_user
    ):
        """Verify a regular user cannot call the impersonation endpoint."""
        response = await async_client.post(
            f"/api/admin/users/{second_user.id}/impersonate",
            headers=auth_headers(test_user),
        )
        assert response.status_code == 403

    async def test_unknown_target_returns_404(
        self, async_client, auth_headers, admin_user
    ):
        """Verify a missing target is reported as not found."""
        response = await async_client.post(
            f"/api/admin/users/{uuid.uuid4()}/impersonate",
            headers=auth_headers(admin_user),
        )
        assert response.status_code == 404

    async def test_cannot_impersonate_self(
        self, async_client, auth_headers, admin_user
    ):
        """Verify an admin cannot impersonate themselves."""
        response = await async_client.post(
            f"/api/admin/users/{admin_user.id}/impersonate",
            headers=auth_headers(admin_user),
        )
        assert response.status_code == 422

    async def test_cannot_impersonate_inactive_user(
        self, async_client, auth_headers, admin_user, inactive_user
    ):
        """Verify inactive users cannot be impersonated."""
        response = await async_client.post(
            f"/api/admin/users/{inactive_user.id}/impersonate",
            headers=auth_headers(admin_user),
        )
        assert response.status_code == 422

    async def test_cannot_impersonate_another_admin(
        self, async_client, auth_headers, db_session, admin_user, test_tenant
    ):
        """Verify administrator accounts cannot be impersonated."""
        other_admin = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email=f"other-admin-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="not-used",
            display_name="Other Admin",
            role="admin",
            is_active=True,
        )
        db_session.add(other_admin)
        await db_session.flush()

        response = await async_client.post(
            f"/api/admin/users/{other_admin.id}/impersonate",
            headers=auth_headers(admin_user),
        )
        assert response.status_code == 403

    async def test_admin_can_impersonate_across_tenants(
        self, async_client, auth_headers, admin_user, second_user, second_tenant
    ):
        """Verify admins may impersonate users in another tenant."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, second_user
        )

        claims = decode_token(data["access_token"])
        assert claims["tenant_id"] == second_tenant.id

        response = await async_client.get(
            "/api/users/me", headers=_bearer(data["access_token"])
        )
        assert response.status_code == 200
        assert response.json()["tenant_id"] == second_tenant.id


class TestImpersonationSecurity:
    """Security boundaries for impersonation tokens."""

    async def test_malformed_act_claim_is_rejected(
        self, async_client, test_user
    ):
        """Verify a token with an unusable act claim is rejected."""
        token = create_access_token(
            {
                "sub": test_user.id,
                "tenant_id": test_user.tenant_id,
                "role": test_user.role,
                "act": {},
            }
        )
        response = await async_client.get("/api/users/me", headers=_bearer(token))
        assert response.status_code == 401

    async def test_target_promoted_to_admin_ends_session(
        self, async_client, auth_headers, db_session, admin_user, test_user
    ):
        """Verify a target promoted mid-session cannot carry admin privileges."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, test_user
        )

        test_user.role = "admin"
        await db_session.flush()

        response = await async_client.get(
            "/api/users/me", headers=_bearer(data["access_token"])
        )
        assert response.status_code == 401


class TestImpersonationAudit:
    """Audit trail for impersonation start/end and impersonated actions."""

    async def test_start_writes_audit_row(
        self, async_client, auth_headers, db_session, admin_user, test_user
    ):
        """Verify starting an impersonation records the admin and target."""
        await _start_impersonation(async_client, auth_headers, admin_user, test_user)

        rows = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.action == "user.impersonation_started",
                    AuditLog.target_id == test_user.id,
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        row = rows[0]
        assert row.actor_id == admin_user.id
        assert row.tenant_id == test_user.tenant_id
        assert row.payload["target_email"] == test_user.email
        assert row.payload["target_role"] == test_user.role
        assert row.payload["expires_in"] == settings.IMPERSONATION_TOKEN_TTL_SECONDS
        assert "access_token" not in row.payload

    async def test_stop_writes_audit_row(
        self, async_client, auth_headers, db_session, admin_user, test_user
    ):
        """Verify ending an impersonation records the end event."""
        response = await async_client.delete(
            f"/api/admin/users/{test_user.id}/impersonate",
            headers=auth_headers(admin_user),
        )
        assert response.status_code == 204

        rows = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.action == "user.impersonation_ended",
                    AuditLog.target_id == test_user.id,
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].actor_id == admin_user.id

    async def test_manager_cannot_write_stop_audit(
        self, async_client, auth_headers, manager_user, test_user
    ):
        """Verify managers cannot call the end-impersonation endpoint."""
        response = await async_client.delete(
            f"/api/admin/users/{test_user.id}/impersonate",
            headers=auth_headers(manager_user),
        )
        assert response.status_code == 403

    async def test_impersonated_action_is_attributed_to_admin(
        self, async_client, auth_headers, db_session, admin_user, test_user
    ):
        """Verify audited actions during impersonation include the real admin."""
        data = await _start_impersonation(
            async_client, auth_headers, admin_user, test_user
        )

        response = await async_client.post(
            "/api/memory",
            json={"key": f"impersonation-{uuid.uuid4().hex[:8]}", "value": "audited"},
            headers=_bearer(data["access_token"]),
        )
        assert response.status_code == 201, response.text
        memory_id = response.json()["id"]

        rows = (
            await db_session.execute(
                select(AuditLog).where(
                    AuditLog.action == "memory.created",
                    AuditLog.target_id == memory_id,
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        row = rows[0]
        assert row.actor_id == test_user.id
        assert row.payload["impersonated_by"]["id"] == admin_user.id
        assert row.payload["impersonated_by"]["role"] == "admin"
