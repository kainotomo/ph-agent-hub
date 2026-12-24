# =============================================================================
# PH Agent Hub — Workspace Connection API Tests (Issue #692)
# =============================================================================
# HTTP-level coverage for CRUD, per-user keys, shared visibility, the named
# connection test, enable/disable, session binding and secret absence.
# =============================================================================

import json
import logging
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from src.core.redis import delete_temp_session
from src.db.orm.audit_logs import AuditLog
from src.main import app
from src.services import workspace_helper
from src.services.workspace_ssh import WorkspaceProbeResult

pytestmark = [pytest.mark.integration]


@pytest_asyncio.fixture
async def async_client(override_get_db) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture(autouse=True)
def _offline_folder_check(monkeypatch):
    """Issue #720 — the remote folder check never leaves the test process.

    Every test that writes a ``workspace_path`` would otherwise open an SSH
    connection to the fixture host.  The patch sits on the transport boundary
    (``workspace_folders.check_folder``) so the service-level mapping
    (definitive refusal vs inconclusive warning) still runs for real; tests
    that exercise a failure override it with their own ``monkeypatch``.
    """
    from src.services import workspace_folders

    async def _ok_check(*args, **kwargs):
        return workspace_folders.FolderListing(ok=True, path=kwargs.get("path") or "")

    monkeypatch.setattr(workspace_folders, "check_folder", _ok_check)
    workspace_folders.clear_folder_cache()


async def _create_connection(
    client: httpx.AsyncClient, headers: dict, **overrides
) -> dict:
    payload = {
        "name": "Dev box",
        "host": "dev.example.com",
        "port": 2222,
        "ssh_user": "dev",
        "root_path": "/srv/app",
    }
    payload.update(overrides)
    response = await client.post(
        "/api/workspace/connections", json=payload, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _add_generated_key(
    client: httpx.AsyncClient, headers: dict, connection_id: str
) -> dict:
    response = await client.put(
        f"/api/workspace/connections/{connection_id}/credential",
        json={"generate": True},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _create_permanent_session(
    client: httpx.AsyncClient, headers: dict
) -> dict:
    response = await client.post(
        "/api/chat/session",
        json={"title": "Workspace chat"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# CRUD and key handling
# ---------------------------------------------------------------------------


class TestConnectionApi:
    async def test_create_list_and_read(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)

        assert created["name"] == "Dev box"
        assert created["shared"] is False
        assert created["has_credential"] is False
        assert created["can_manage"] is True
        assert created["enabled"] is True
        assert "private_key" not in json.dumps(created)
        assert "passphrase" not in json.dumps(created)

        listing = await async_client.get(
            "/api/workspace/connections", headers=headers
        )
        assert listing.status_code == 200, listing.text
        assert listing.json()["total"] == 1
        assert listing.json()["items"][0]["id"] == created["id"]

        single = await async_client.get(
            f"/api/workspace/connections/{created['id']}", headers=headers
        )
        assert single.status_code == 200
        assert single.json()["id"] == created["id"]

    async def test_connection_reports_the_expected_helper_build(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        """Issue #732 — the rail can tell a stale helper without an SSH probe."""

        from types import SimpleNamespace

        from src.core.config import settings

        monkeypatch.setattr(
            workspace_helper,
            "load_artifact",
            lambda *args, **kwargs: SimpleNamespace(version="9.9.9"),
        )

        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)

        assert created["helper_expected_version"] == "9.9.9"
        assert created["helper_expected_protocol"] == settings.WORKSPACE_HELPER_PROTOCOL

        single = await async_client.get(
            f"/api/workspace/connections/{created['id']}", headers=headers
        )
        assert single.status_code == 200, single.text
        assert single.json()["helper_expected_version"] == "9.9.9"
        assert single.json()["helper_expected_protocol"] == settings.WORKSPACE_HELPER_PROTOCOL

    async def test_missing_helper_artifact_reports_no_expected_build(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        """A hub with no shipped artifact must not claim an expected helper."""

        def _missing(*args, **kwargs):
            raise workspace_helper.HelperInstallError(
                "helper_artifact_missing", "No artifact directory"
            )

        monkeypatch.setattr(workspace_helper, "load_artifact", _missing)

        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        assert created["helper_expected_version"] is None
        assert created["helper_expected_protocol"] is None

        single = await async_client.get(
            f"/api/workspace/connections/{created['id']}", headers=headers
        )
        assert single.status_code == 200, single.text
        assert single.json()["helper_expected_version"] is None
        assert single.json()["helper_expected_protocol"] is None

    async def test_review_mode_is_editable_and_shared_off_is_rejected(
        self, async_client, auth_headers, test_user, admin_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(
            async_client, headers, review_mode="always"
        )
        assert created["review_mode"] == "always"

        updated = await async_client.patch(
            f"/api/workspace/connections/{created['id']}",
            json={"review_mode": "off"},
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["review_mode"] == "off"

        forbidden = await async_client.post(
            "/api/workspace/connections",
            json={
                "name": "Shared",
                "host": "shared.example.com",
                "ssh_user": "dev",
                "root_path": "/srv/shared",
                "review_mode": "off",
                "shared": True,
            },
            headers=auth_headers(admin_user),
        )
        assert forbidden.status_code == 422, forbidden.text

    async def test_max_session_access_crud(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(
            async_client, headers, max_session_access="full"
        )
        assert created["max_session_access"] == "full"

        updated = await async_client.patch(
            f"/api/workspace/connections/{created['id']}",
            json={"max_session_access": "read_only"},
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["max_session_access"] == "read_only"

        listing = await async_client.get(
            "/api/workspace/connections", headers=headers
        )
        assert listing.json()["items"][0]["max_session_access"] == "read_only"

        invalid = await async_client.patch(
            f"/api/workspace/connections/{created['id']}",
            json={"max_session_access": "bogus"},
            headers=headers,
        )
        assert invalid.status_code == 422

    async def test_generate_key_only_returns_public_material(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)

        key = await _add_generated_key(
            async_client, headers, connection["id"]
        )
        assert key["public_key"].startswith("ssh-ed25519 ")
        assert key["fingerprint"].startswith("SHA256:")
        assert "PRIVATE KEY" not in json.dumps(key)
        assert "passphrase" not in key

        read = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/credential",
            headers=headers,
        )
        assert read.status_code == 200
        assert read.json()["fingerprint"] == key["fingerprint"]
        assert "PRIVATE KEY" not in json.dumps(read.json())

        listing = await async_client.get(
            "/api/workspace/connections", headers=headers
        )
        item = listing.json()["items"][0]
        assert item["has_credential"] is True
        assert item["credential_fingerprint"] == key["fingerprint"]

    async def test_key_never_appears_in_logs_or_audit(
        self, async_client, auth_headers, test_user, db_session, caplog
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        caplog.set_level(logging.DEBUG)

        key = await _add_generated_key(
            async_client, headers, connection["id"]
        )
        fake = WorkspaceProbeResult(
            ok=True,
            code=None,
            message="Connection ready.",
            checks={
                "handshake": True,
                "host_key": True,
                "auth": True,
                "root": True,
                "helper": False,
            },
            helper_present=False,
            warnings=["helper_missing"],
        )
        with patch(
            "src.services.workspace_ssh.probe_connection",
            return_value=fake,
        ):
            target = await async_client.post(
                f"/api/workspace/connections/{connection['id']}/test",
                json={},
                headers=headers,
            )
        assert target.status_code == 200

        rendered = json.dumps(
            {"key": key, "test": target.json()}, default=str
        )
        assert "BEGIN OPENSSH PRIVATE KEY" not in rendered
        assert "BEGIN OPENSSH PRIVATE KEY" not in caplog.text
        assert "PRIVATE KEY" not in caplog.text

        result = await db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == connection["id"]
            )
        )
        for entry in result.scalars().all():
            payload = entry.payload or {}
            assert "private_key" not in payload
            assert "passphrase" not in payload
            assert "PRIVATE KEY" not in json.dumps(payload)

    async def test_trusted_shell_defaults_off(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        key = await _add_generated_key(async_client, headers, connection["id"])
        assert key["trusted_agent_shell"] is False

        listing = await async_client.get(
            "/api/workspace/connections", headers=headers
        )
        item = listing.json()["items"][0]
        assert item["credential_trusted_agent_shell"] is False

    async def test_trusted_shell_toggle_is_persisted_and_audited(
        self, async_client, auth_headers, test_user, db_session
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])

        on = await async_client.patch(
            f"/api/workspace/connections/{connection['id']}/credential/trusted-shell",
            json={"trusted_agent_shell": True},
            headers=headers,
        )
        assert on.status_code == 200, on.text
        assert on.json()["trusted_agent_shell"] is True
        assert "PRIVATE KEY" not in json.dumps(on.json())

        listing = await async_client.get(
            "/api/workspace/connections", headers=headers
        )
        item = listing.json()["items"][0]
        assert item["credential_trusted_agent_shell"] is True

        read = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/credential",
            headers=headers,
        )
        assert read.json()["trusted_agent_shell"] is True

        off = await async_client.patch(
            f"/api/workspace/connections/{connection['id']}/credential/trusted-shell",
            json={"trusted_agent_shell": False},
            headers=headers,
        )
        assert off.status_code == 200, off.text
        assert off.json()["trusted_agent_shell"] is False

        result = await db_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == connection["id"],
                AuditLog.action == "workspace.credential_trusted_shell",
            )
        )
        rows = result.scalars().all()
        assert len(rows) == 2
        # Issue #794 — the query has no ORDER BY and ``audit_logs.id`` is a
        # random UUID, so the two rows come back in arbitrary order (and
        # ``created_at`` has one-second resolution, so it cannot break the
        # tie).  Compare the multiset instead of the sequence: what is being
        # pinned is that both toggles were audited with the right value.
        assert sorted(
            row.payload["trusted_agent_shell"] for row in rows
        ) == [False, True]

    async def test_trusted_shell_requires_a_stored_key(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        response = await async_client.patch(
            f"/api/workspace/connections/{connection['id']}/credential/trusted-shell",
            json={"trusted_agent_shell": True},
            headers=headers,
        )
        assert response.status_code == 422, response.text

    async def test_trusted_shell_other_user_gets_404(
        self, async_client, auth_headers, test_user, second_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])

        other = await async_client.patch(
            f"/api/workspace/connections/{connection['id']}/credential/trusted-shell",
            json={"trusted_agent_shell": True},
            headers=auth_headers(second_user),
        )
        assert other.status_code == 404, other.text

    async def test_patch_and_pin_clear_on_host_change(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(
            async_client,
            headers,
            host_key_fingerprint="SHA256:abc123",
        )
        assert created["host_key_fingerprint"] == "SHA256:abc123"

        updated = await async_client.patch(
            f"/api/workspace/connections/{created['id']}",
            json={"name": "Renamed", "host": "new.example.com"},
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["name"] == "Renamed"
        assert updated.json()["host"] == "new.example.com"
        assert updated.json()["host_key_fingerprint"] is None

    async def test_validation_errors(self, async_client, auth_headers, test_user):
        headers = auth_headers(test_user)
        bad_port = await async_client.post(
            "/api/workspace/connections",
            json={
                "name": "x",
                "host": "example.com",
                "port": 0,
                "ssh_user": "dev",
                "root_path": "/srv",
            },
            headers=headers,
        )
        assert bad_port.status_code == 422

        relative_root = await async_client.post(
            "/api/workspace/connections",
            json={
                "name": "x",
                "host": "example.com",
                "ssh_user": "dev",
                "root_path": "relative/path",
            },
            headers=headers,
        )
        assert relative_root.status_code == 422

        # A private key pasted into the optional fingerprint field must get a
        # clear field-level message, not a generic length error.
        private_key_like = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n" + "A" * 300 + "\n"
        )
        wrong_field = await async_client.post(
            "/api/workspace/connections",
            json={
                "name": "x",
                "host": "example.com",
                "ssh_user": "dev",
                "root_path": "/srv",
                "host_key_fingerprint": private_key_like,
            },
            headers=headers,
        )
        assert wrong_field.status_code == 422
        assert "public SHA256" in wrong_field.text


# ---------------------------------------------------------------------------
# Tenant / ownership isolation
# ---------------------------------------------------------------------------


class TestWorkspaceIsolation:
    async def test_other_user_cannot_see_or_read(
        self, async_client, auth_headers, test_user, second_user
    ):
        owner_headers = auth_headers(test_user)
        created = await _create_connection(async_client, owner_headers)

        other_headers = auth_headers(second_user)
        listing = await async_client.get(
            "/api/workspace/connections", headers=other_headers
        )
        assert listing.status_code == 200
        assert listing.json()["total"] == 0

        read = await async_client.get(
            f"/api/workspace/connections/{created['id']}",
            headers=other_headers,
        )
        assert read.status_code == 404

        update = await async_client.patch(
            f"/api/workspace/connections/{created['id']}",
            json={"name": "Hijacked"},
            headers=other_headers,
        )
        assert update.status_code == 404

        delete = await async_client.delete(
            f"/api/workspace/connections/{created['id']}",
            headers=other_headers,
        )
        assert delete.status_code == 404

    async def test_shared_creation_requires_admin_and_is_visible(
        self, async_client, auth_headers, test_user, admin_user
    ):
        user_headers = auth_headers(test_user)
        admin_headers = auth_headers(admin_user)

        forbidden = await async_client.post(
            "/api/workspace/connections",
            json={
                "name": "Shared",
                "host": "shared.example.com",
                "ssh_user": "dev",
                "root_path": "/srv/shared",
                "shared": True,
            },
            headers=user_headers,
        )
        assert forbidden.status_code == 403

        shared = await _create_connection(
            async_client, admin_headers, name="Shared", shared=True
        )
        assert shared["shared"] is True
        assert shared["owner_user_id"] is None

        visible = await async_client.get(
            "/api/workspace/connections", headers=user_headers
        )
        assert shared["id"] in [
            item["id"] for item in visible.json()["items"]
        ]
        item = next(
            i for i in visible.json()["items"] if i["id"] == shared["id"]
        )
        assert item["has_credential"] is False
        assert item["can_manage"] is False

    async def test_shared_connection_uses_caller_key(
        self, async_client, auth_headers, admin_user, test_user
    ):
        admin_headers = auth_headers(admin_user)
        user_headers = auth_headers(test_user)
        shared = await _create_connection(
            async_client, admin_headers, name="Shared", shared=True
        )
        # Admin adds their own key; the other user still cannot bind.
        await _add_generated_key(async_client, admin_headers, shared["id"])

        session = await _create_permanent_session(async_client, user_headers)
        denied = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": shared["id"]},
            headers=user_headers,
        )
        assert denied.status_code == 422

        # The user adds their own key and can bind.
        await _add_generated_key(async_client, user_headers, shared["id"])
        allowed = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": shared["id"]},
            headers=user_headers,
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["workspace_connection_id"] == shared["id"]


# ---------------------------------------------------------------------------
# Connection test
# ---------------------------------------------------------------------------


class TestConnectionTestApi:
    async def test_missing_key_returns_named_result(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        response = await async_client.post(
            f"/api/workspace/connections/{created['id']}/test",
            json={},
            headers=headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert body["code"] == "credential_missing"
        assert "stack" not in json.dumps(body).lower()

    async def test_probe_result_is_returned(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, created["id"])

        fake = WorkspaceProbeResult(
            ok=False,
            code="host_key_unpinned",
            message="Verify the fingerprint",
            checks={
                "handshake": True,
                "host_key": False,
                "auth": False,
                "root": False,
                "helper": False,
            },
            observed_fingerprint="SHA256:observed",
        )
        with patch(
            "src.services.workspace_ssh.probe_connection",
            return_value=fake,
        ):
            response = await async_client.post(
                f"/api/workspace/connections/{created['id']}/test",
                json={},
                headers=headers,
            )
        assert response.status_code == 200
        body = response.json()
        assert body["code"] == "host_key_unpinned"
        assert body["observed_fingerprint"] == "SHA256:observed"
        assert body["checks"]["handshake"] is True

    async def test_test_endpoint_reports_helper_install(
        self, async_client, auth_headers, test_user
    ):
        """Issue #697 — the test action both installs and reports the outcome."""

        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, created["id"])

        probe = WorkspaceProbeResult(
            ok=True,
            message="Connection ready. The remote helper is not installed yet.",
            checks={
                "handshake": True,
                "host_key": True,
                "auth": True,
                "root": True,
                "helper": False,
            },
            helper_present=False,
            warnings=["helper_missing"],
        )
        ensured = workspace_helper.HelperEnsureResult(
            action=workspace_helper.ACTION_INSTALLED,
            version="phub-remote 9.9.9",
            sha256="f" * 64,
        )
        with (
            patch(
                "src.services.workspace_ssh.probe_connection",
                return_value=probe,
            ),
            patch(
                "src.services.workspace_helper.ensure_remote_helper",
                return_value=ensured,
            ),
        ):
            response = await async_client.post(
                f"/api/workspace/connections/{created['id']}/test",
                json={},
                headers=headers,
            )

        assert response.status_code == 200
        body = response.json()
        assert body["helper_action"] == "installed"
        assert body["helper_version"] == "phub-remote 9.9.9"
        assert body["helper_present"] is True
        assert body["warnings"] == []
        assert body["message"] == "Connection ready. The remote helper was installed."

    async def test_test_endpoint_reports_helper_install_failure(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, created["id"])

        probe = WorkspaceProbeResult(
            ok=True,
            message="Connection ready.",
            checks={
                "handshake": True,
                "host_key": True,
                "auth": True,
                "root": True,
                "helper": False,
            },
            warnings=["helper_missing"],
        )
        failed = workspace_helper.HelperEnsureResult(
            action=workspace_helper.ACTION_FAILED,
            code="helper_artifact_missing",
            message="No helper artifact directory is configured.",
        )
        with (
            patch(
                "src.services.workspace_ssh.probe_connection",
                return_value=probe,
            ),
            patch(
                "src.services.workspace_helper.ensure_remote_helper",
                return_value=failed,
            ),
        ):
            response = await async_client.post(
                f"/api/workspace/connections/{created['id']}/test",
                json={},
                headers=headers,
            )

        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["helper_action"] == "failed"
        assert body["helper_error"] == "helper_artifact_missing"

        detail = await async_client.get(
            f"/api/workspace/connections/{created['id']}", headers=headers
        )
        assert detail.json()["last_error"].startswith("helper_artifact_missing:")

    async def test_test_endpoint_keeps_warnings_when_auto_install_is_off(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, created["id"])

        probe = WorkspaceProbeResult(
            ok=True,
            message="Connection ready. The remote helper is not installed yet.",
            checks={
                "handshake": True,
                "host_key": True,
                "auth": True,
                "root": True,
                "helper": False,
            },
            warnings=["helper_missing"],
        )
        skipped = workspace_helper.HelperEnsureResult(
            action=workspace_helper.ACTION_SKIPPED, code="auto_install_disabled"
        )
        with (
            patch(
                "src.services.workspace_ssh.probe_connection",
                return_value=probe,
            ),
            patch(
                "src.services.workspace_helper.ensure_remote_helper",
                return_value=skipped,
            ),
        ):
            response = await async_client.post(
                f"/api/workspace/connections/{created['id']}/test",
                json={},
                headers=headers,
            )

        body = response.json()
        assert body["helper_action"] == "skipped"
        assert body["helper_present"] is False
        assert body["warnings"] == ["helper_missing"]
        assert body["message"].endswith("not installed yet.")

    async def test_disabled_connection_is_not_tested(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        created = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, created["id"])
        await async_client.post(
            f"/api/workspace/connections/{created['id']}/disable",
            headers=headers,
        )
        response = await async_client.post(
            f"/api/workspace/connections/{created['id']}/test",
            json={},
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["code"] == "connection_disabled"


# ---------------------------------------------------------------------------
# Session binding
# ---------------------------------------------------------------------------


class TestSessionBindingApi:
    async def test_bind_exposes_name_and_clears(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)

        bound = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": connection["id"]},
            headers=headers,
        )
        assert bound.status_code == 200, bound.text
        assert bound.json()["workspace_name"] == "Dev box"

        read = await async_client.get(
            f"/api/chat/session/{session['id']}", headers=headers
        )
        assert read.status_code == 200
        assert read.json()["workspace_connection_id"] == connection["id"]
        assert read.json()["workspace_name"] == "Dev box"

        cleared = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": None},
            headers=headers,
        )
        assert cleared.status_code == 200
        read = await async_client.get(
            f"/api/chat/session/{session['id']}", headers=headers
        )
        assert read.json()["workspace_connection_id"] is None
        assert read.json()["workspace_name"] is None

    async def test_binding_a_second_connection_replaces_the_first(
        self, async_client, auth_headers, test_user, db_session
    ):
        headers = auth_headers(test_user)
        first = await _create_connection(async_client, headers, name="First")
        second = await _create_connection(
            async_client, headers, name="Second", host="second.example.com"
        )
        await _add_generated_key(async_client, headers, first["id"])
        await _add_generated_key(async_client, headers, second["id"])
        session = await _create_permanent_session(async_client, headers)

        for connection in (first, second):
            response = await async_client.put(
                f"/api/chat/session/{session['id']}/workspace",
                json={"workspace_connection_id": connection["id"]},
                headers=headers,
            )
            assert response.status_code == 200, response.text

        read = await async_client.get(
            f"/api/chat/session/{session['id']}", headers=headers
        )
        assert read.json()["workspace_connection_id"] == second["id"]

        # The internal workspace tool is not exposed as a user-selectable tool.
        tools = await async_client.get(
            f"/api/chat/session/{session['id']}/tools", headers=headers
        )
        assert tools.status_code == 200
        for tool in tools.json():
            assert not (
                tool["type"] == "mcp"
                and isinstance(tool.get("config"), dict)
                and tool["config"].get("connection_id")
            )

    async def test_binding_while_running_returns_409(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)

        class _Lease:
            run_id = "run-1"
            kind = "chat"

        async def _fake_get_run(session_id):
            return _Lease()

        monkeypatch.setattr(
            "src.services.workspace_service.run_registry.get_run",
            _fake_get_run,
        )

        response = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": connection["id"]},
            headers=headers,
        )
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "session_running"

    async def test_delete_connection_unbinds_session(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)
        await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_connection_id": connection["id"]},
            headers=headers,
        )

        deleted = await async_client.delete(
            f"/api/workspace/connections/{connection['id']}",
            headers=headers,
        )
        assert deleted.status_code == 204

        read = await async_client.get(
            f"/api/chat/session/{session['id']}", headers=headers
        )
        assert read.json()["workspace_connection_id"] is None

    async def test_temporary_session_binding(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])

        created = await async_client.post(
            "/api/chat/session",
            json={
                "title": "Temp",
                "is_temporary": True,
                "workspace_connection_id": connection["id"],
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["workspace_connection_id"] == connection["id"]
        assert body["workspace_name"] == "Dev box"

        temp_id = body["id"]
        try:
            read = await async_client.get(
                f"/api/chat/session/{temp_id}", headers=headers
            )
            assert read.json()["workspace_connection_id"] == connection["id"]

            cleared = await async_client.put(
                f"/api/chat/session/{temp_id}/workspace",
                json={"workspace_connection_id": None},
                headers=headers,
            )
            assert cleared.status_code == 200
            read = await async_client.get(
                f"/api/chat/session/{temp_id}", headers=headers
            )
            assert read.json()["workspace_connection_id"] is None
        finally:
            await delete_temp_session(temp_id)

    async def test_session_access_and_folder_partial_update(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(
            async_client, headers, max_session_access="full"
        )
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)

        bound = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={
                "workspace_connection_id": connection["id"],
                "workspace_path": "projects/repo",
                "workspace_access": "workspace",
            },
            headers=headers,
        )
        assert bound.status_code == 200, bound.text
        body = bound.json()
        assert body["workspace_path"] == "projects/repo"
        assert body["workspace_access"] == "workspace"
        assert body["workspace_effective_access"] == "workspace"
        assert body["workspace_max_access"] == "full"

        only_path = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_path": "apps/other"},
            headers=headers,
        )
        assert only_path.status_code == 200, only_path.text
        assert only_path.json()["workspace_path"] == "apps/other"
        assert only_path.json()["workspace_access"] == "workspace"

        only_access = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_access": "full"},
            headers=headers,
        )
        assert only_access.status_code == 200, only_access.text
        assert only_access.json()["workspace_effective_access"] == "full"

        # Lowering the connection ceiling clamps the stored level at read time,
        # but does not reject a folder-only update.
        lowered = await async_client.patch(
            f"/api/workspace/connections/{connection['id']}",
            json={"max_session_access": "read_only"},
            headers=headers,
        )
        assert lowered.status_code == 200, lowered.text

        folder_after_cap = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_path": "apps/after-cap"},
            headers=headers,
        )
        assert folder_after_cap.status_code == 200, folder_after_cap.text
        assert folder_after_cap.json()["workspace_access"] == "full"
        assert (
            folder_after_cap.json()["workspace_effective_access"] == "read_only"
        )

        explicit_above_cap = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_access": "workspace"},
            headers=headers,
        )
        assert explicit_above_cap.status_code == 400, explicit_above_cap.text
        assert (
            explicit_above_cap.json()["code"] == "access_exceeds_connection"
        )

    async def test_workspace_access_requires_a_binding(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        session = await _create_permanent_session(async_client, headers)
        response = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={"workspace_access": "read_only"},
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "no_workspace_bound"

    async def test_session_creation_cannot_exceed_the_connection_cap(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        response = await async_client.post(
            "/api/chat/session",
            json={
                "title": "Too wide",
                "workspace_connection_id": connection["id"],
                "workspace_access": "full",
            },
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "access_exceeds_connection"

    async def test_temporary_session_access_is_stored_and_clamped(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(
            async_client, headers, max_session_access="workspace"
        )
        await _add_generated_key(async_client, headers, connection["id"])
        created = await async_client.post(
            "/api/chat/session",
            json={
                "title": "Temp",
                "is_temporary": True,
                "workspace_connection_id": connection["id"],
                "workspace_access": "workspace",
                "workspace_path": "projects/repo",
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["workspace_access"] == "workspace"
        assert body["workspace_path"] == "projects/repo"
        assert body["workspace_effective_access"] == "workspace"
        assert body["workspace_max_access"] == "workspace"

        temp_id = body["id"]
        try:
            read = await async_client.get(
                f"/api/chat/session/{temp_id}", headers=headers
            )
            assert read.json()["workspace_access"] == "workspace"
            assert read.json()["workspace_path"] == "projects/repo"
            assert read.json()["workspace_max_access"] == "workspace"

            updated = await async_client.put(
                f"/api/chat/session/{temp_id}/workspace",
                json={"workspace_path": "apps/new"},
                headers=headers,
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["workspace_path"] == "apps/new"
            assert updated.json()["workspace_access"] == "workspace"

            too_high = await async_client.put(
                f"/api/chat/session/{temp_id}/workspace",
                json={"workspace_access": "full"},
                headers=headers,
            )
            assert too_high.status_code == 400, too_high.text
            assert too_high.json()["code"] == "access_exceeds_connection"
        finally:
            await delete_temp_session(temp_id)


# ---------------------------------------------------------------------------
# Issue #720 — folder browsing and validation
# ---------------------------------------------------------------------------


class TestFolderBrowsingApi:
    async def test_listing_returns_structured_body(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        from src.services import workspace_folders, workspace_service

        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])

        captured: dict = {}

        async def _fake_list(conn, credential, path, *, refresh=False):
            captured["path"] = path
            captured["refresh"] = refresh
            return workspace_folders.FolderListing(
                ok=True,
                path="projects",
                absolute_path="/srv/app/projects",
                parent="",
                is_repo=True,
                file_count=3,
                entries=(
                    workspace_folders.FolderEntry(
                        name="repo",
                        path="projects/repo",
                        hidden=False,
                        is_symlink=False,
                        selectable=True,
                    ),
                    workspace_folders.FolderEntry(
                        name=".git",
                        path="projects/.git",
                        hidden=True,
                        is_symlink=False,
                        selectable=True,
                    ),
                    workspace_folders.FolderEntry(
                        name="link",
                        path="projects/link",
                        hidden=False,
                        is_symlink=True,
                        selectable=False,
                    ),
                ),
                truncated=True,
            )

        monkeypatch.setattr(
            workspace_service, "list_connection_folders", _fake_list
        )

        response = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/folders",
            params={"path": "projects/", "refresh": "true"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["connection_id"] == connection["id"]
        assert body["root_path"] == "/srv/app"
        assert body["path"] == "projects"
        assert body["absolute_path"] == "/srv/app/projects"
        assert body["is_repo"] is True
        assert body["file_count"] == 3
        assert body["truncated"] is True
        assert [entry["name"] for entry in body["entries"]] == [
            "repo",
            ".git",
            "link",
        ]
        hidden = next(e for e in body["entries"] if e["name"] == ".git")
        assert hidden["hidden"] is True
        link = next(e for e in body["entries"] if e["name"] == "link")
        assert link["is_symlink"] is True
        assert link["selectable"] is False
        assert captured == {"path": "projects", "refresh": True}

    async def test_disabled_and_keyless_connections_report_a_code(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)

        keyless = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/folders",
            headers=headers,
        )
        assert keyless.status_code == 200, keyless.text
        assert keyless.json()["ok"] is False
        assert keyless.json()["code"] == "credential_missing"

        await _add_generated_key(async_client, headers, connection["id"])
        disabled = await async_client.post(
            f"/api/workspace/connections/{connection['id']}/disable",
            headers=headers,
        )
        assert disabled.status_code == 200, disabled.text

        off = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/folders",
            headers=headers,
        )
        assert off.status_code == 200, off.text
        assert off.json()["ok"] is False
        assert off.json()["code"] == "connection_disabled"

    async def test_other_user_gets_404_and_bad_paths_get_422(
        self, async_client, auth_headers, test_user, second_user
    ):
        owner = auth_headers(test_user)
        connection = await _create_connection(async_client, owner)
        await _add_generated_key(async_client, owner, connection["id"])
        other = auth_headers(second_user)

        hidden = await async_client.get(
            f"/api/workspace/connections/{connection['id']}/folders",
            headers=other,
        )
        assert hidden.status_code == 404

        for bad in ("../secret", "/etc", "a/../../b"):
            invalid = await async_client.get(
                f"/api/workspace/connections/{connection['id']}/folders",
                params={"path": bad},
                headers=owner,
            )
            assert invalid.status_code == 422, (bad, invalid.text)

    async def test_bind_refuses_a_folder_that_does_not_exist(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        from src.services import workspace_folders

        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)

        async def _missing(*args, **kwargs):
            return workspace_folders.FolderListing(
                ok=False,
                code="folder_not_found",
                message="The folder does not exist on the workspace host.",
            )

        monkeypatch.setattr(workspace_folders, "check_folder", _missing)

        response = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={
                "workspace_connection_id": connection["id"],
                "workspace_path": "projects/typo",
            },
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "folder_not_found"

        read = await async_client.get(
            f"/api/chat/session/{session['id']}", headers=headers
        )
        assert read.json()["workspace_connection_id"] is None
        assert read.json()["workspace_path"] is None

    async def test_bind_warns_when_the_folder_cannot_be_checked(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        from src.services import workspace_folders

        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])
        session = await _create_permanent_session(async_client, headers)

        async def _unpinned(*args, **kwargs):
            return workspace_folders.FolderListing(
                ok=False,
                code="host_key_unpinned",
                message="Pin the host key with a connection test first.",
            )

        monkeypatch.setattr(workspace_folders, "check_folder", _unpinned)

        response = await async_client.put(
            f"/api/chat/session/{session['id']}/workspace",
            json={
                "workspace_connection_id": connection["id"],
                "workspace_path": "projects/repo",
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["workspace_path"] == "projects/repo"
        assert body["workspace_path_warning"] == "host_key_unpinned"

    async def test_session_creation_refuses_a_missing_folder(
        self, async_client, auth_headers, test_user, monkeypatch
    ):
        from src.services import workspace_folders

        headers = auth_headers(test_user)
        connection = await _create_connection(async_client, headers)
        await _add_generated_key(async_client, headers, connection["id"])

        async def _not_a_dir(*args, **kwargs):
            return workspace_folders.FolderListing(
                ok=False,
                code="folder_not_directory",
                message="The folder path is not a directory.",
            )

        monkeypatch.setattr(workspace_folders, "check_folder", _not_a_dir)

        created = await async_client.post(
            "/api/chat/session",
            json={
                "title": "Bad folder",
                "workspace_connection_id": connection["id"],
                "workspace_path": "projects/file.txt",
            },
            headers=headers,
        )
        assert created.status_code == 400, created.text
        assert created.json()["code"] == "folder_not_directory"

        listing = await async_client.get("/api/chat/sessions", headers=headers)
        assert listing.status_code == 200
        assert listing.json() == []
