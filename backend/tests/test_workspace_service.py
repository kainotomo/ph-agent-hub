# =============================================================================
# PH Agent Hub — Workspace Connection Service Tests (Issue #692)
# =============================================================================
# Service-level coverage for the connection model, per-user encrypted keys,
# the managed Tool row, session binding and disable/delete semantics.
# =============================================================================

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.exceptions import (
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from src.db.orm.sessions import Session, SessionActiveTool
from src.db.orm.tools import Tool
from src.db.orm.users import User
from src.db.orm.workspace_connections import (
    WorkspaceConnection,
    WorkspaceConnectionCredential,
)
from src.services import run_registry, session_service, workspace_service

pytestmark = [pytest.mark.integration]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def connection(
    db_session: AsyncSession, test_user: User
) -> WorkspaceConnection:
    return await workspace_service.create_connection(
        db_session,
        test_user,
        name="Dev box",
        host="dev.example.com",
        port=2222,
        ssh_user="dev",
        root_path="/srv/app",
    )


@pytest_asyncio.fixture
async def credential(
    db_session: AsyncSession,
    test_user: User,
    connection: WorkspaceConnection,
) -> WorkspaceConnectionCredential:
    await workspace_service.set_credential(
        db_session, test_user, connection, generate=True
    )
    result = await db_session.execute(
        select(WorkspaceConnectionCredential).where(
            WorkspaceConnectionCredential.connection_id == connection.id,
            WorkspaceConnectionCredential.user_id == test_user.id,
        )
    )
    return result.scalar_one()


@pytest_asyncio.fixture
async def permanent_session(
    db_session: AsyncSession, test_user: User
) -> Session:
    return await session_service.create_session(
        db=db_session,
        tenant_id=test_user.tenant_id,
        user_id=test_user.id,
        title="Workspace session",
    )


# ---------------------------------------------------------------------------
# Creation / tool lifecycle
# ---------------------------------------------------------------------------


class TestConnectionCreation:
    async def test_creates_one_system_tool_with_connection_id(
        self, db_session, test_user, connection
    ):
        tool = await db_session.get(Tool, connection.tool_id)
        assert tool is not None
        assert tool.type == "mcp"
        assert tool.category == "system"
        assert tool.is_public is False
        assert tool.config == {"connection_id": connection.id}
        assert "key" not in str(tool.config).lower()

    async def test_personal_owner_and_defaults(self, test_user, connection):
        assert connection.owner_user_id == test_user.id
        assert connection.enabled is True
        assert connection.port == 2222
        assert connection.host_key_fingerprint is None
        assert workspace_service.is_shared(connection) is False

    async def test_only_admin_can_create_shared(self, db_session, test_user):
        with pytest.raises(ForbiddenError):
            await workspace_service.create_connection(
                db_session,
                test_user,
                name="Shared",
                host="shared.example.com",
                ssh_user="dev",
                root_path="/srv/shared",
                shared=True,
            )


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


class TestCredentials:
    async def test_credential_is_encrypted_at_rest(
        self, db_session, credential
    ):
        # ORM read is transparently decrypted for legitimate use...
        assert credential.private_key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
        # ...but the stored column is Fernet ciphertext, not the key.
        raw = await db_session.execute(
            text(
                "SELECT private_key FROM workspace_connection_credentials "
                "WHERE id = :id"
            ),
            {"id": credential.id},
        )
        stored = raw.scalar_one()
        assert "BEGIN OPENSSH PRIVATE KEY" not in stored
        assert stored != credential.private_key

    async def test_public_metadata_only(self, db_session, test_user, connection):
        result = await workspace_service.set_credential(
            db_session,
            test_user,
            connection,
            private_key=None,
            generate=True,
            passphrase="secret-passphrase",
        )
        assert set(result) == {
            "key_type",
            "fingerprint",
            "public_key",
            "has_passphrase",
            # Issue #770 added this key; the set stays exact so a leaked
            # private field still fails the test (Issue #794).
            "trusted_agent_shell",
        }
        assert result["key_type"].startswith("ssh-")
        assert result["fingerprint"].startswith("SHA256:")
        assert result["public_key"].startswith(result["key_type"])
        assert "PRIVATE KEY" not in result["public_key"]

    async def test_invalid_imported_key_is_rejected(
        self, db_session, test_user, connection
    ):
        with pytest.raises(ValidationError):
            await workspace_service.set_credential(
                db_session,
                test_user,
                connection,
                private_key="not a key",
            )

    async def test_delete_credential_unbinds_user_sessions(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )

        await workspace_service.delete_credential(
            db_session, test_user, connection
        )

        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_connection_id is None
        rows = await db_session.execute(
            select(SessionActiveTool).where(
                SessionActiveTool.session_id == permanent_session.id,
                SessionActiveTool.tool_id == connection.tool_id,
            )
        )
        assert rows.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Access rules
# ---------------------------------------------------------------------------


class TestAccess:
    async def test_other_tenant_cannot_read(self, db_session, second_user, connection):
        with pytest.raises(NotFoundError):
            await workspace_service.get_accessible_connection(
                db_session, second_user, connection.id
            )
        assert await workspace_service.list_accessible_connections(
            db_session, second_user
        ) == []

    async def test_other_tenant_cannot_manage(
        self, db_session, second_user, connection
    ):
        with pytest.raises(NotFoundError):
            await workspace_service.get_accessible_connection(
                db_session, second_user, connection.id, require_manage=True
            )

    async def test_shared_connection_visible_to_tenant_users(
        self, db_session, admin_user, test_user, test_tenant
    ):
        same_tenant = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email=f"same-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="pbkdf2:sha256:600000$salt$hash",
            display_name="Same Tenant",
            role="user",
            is_active=True,
        )
        db_session.add(same_tenant)
        await db_session.flush()

        shared = await workspace_service.create_connection(
            db_session,
            admin_user,
            name="Shared box",
            host="shared.example.com",
            ssh_user="dev",
            root_path="/srv/shared",
            shared=True,
        )
        assert workspace_service.is_shared(shared)
        assert shared.owner_user_id is None

        visible = await workspace_service.list_accessible_connections(
            db_session, test_user
        )
        assert shared.id in [connection.id for connection, _ in visible]
        visible = await workspace_service.list_accessible_connections(
            db_session, same_tenant
        )
        assert shared.id in [connection.id for connection, _ in visible]

    async def test_shared_connection_requires_own_key(
        self, db_session, admin_user, test_user, permanent_session
    ):
        shared = await workspace_service.create_connection(
            db_session,
            admin_user,
            name="Shared box",
            host="shared.example.com",
            ssh_user="dev",
            root_path="/srv/shared",
            shared=True,
        )
        # The admin's key must not be usable by another user.
        await workspace_service.set_credential(
            db_session, admin_user, shared, generate=True
        )
        assert (
            await workspace_service.get_credential(db_session, test_user, shared)
            is None
        )
        with pytest.raises(ValidationError):
            await workspace_service.bind_session_workspace(
                db_session, test_user, permanent_session.id, shared
            )

        await workspace_service.set_credential(
            db_session, test_user, shared, generate=True
        )
        session = await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, shared
        )
        assert session.workspace_connection_id == shared.id


# ---------------------------------------------------------------------------
# Session binding
# ---------------------------------------------------------------------------


class TestBinding:
    async def test_bind_activates_exactly_one_tool(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )
        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_connection_id == connection.id

        rows = await db_session.execute(
            select(SessionActiveTool).where(
                SessionActiveTool.session_id == permanent_session.id
            )
        )
        tool_ids = [row.tool_id for row in rows.scalars().all()]
        assert connection.tool_id in tool_ids

    async def test_rebinding_removes_old_activation(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        second = await workspace_service.create_connection(
            db_session,
            test_user,
            name="Second box",
            host="second.example.com",
            ssh_user="dev",
            root_path="/srv/second",
        )
        await workspace_service.set_credential(
            db_session, test_user, second, generate=True
        )

        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, second
        )

        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_connection_id == second.id
        rows = await db_session.execute(
            select(SessionActiveTool.tool_id).where(
                SessionActiveTool.session_id == permanent_session.id
            )
        )
        tool_ids = {row[0] for row in rows.all()}
        assert second.tool_id in tool_ids
        assert connection.tool_id not in tool_ids

    async def test_unbind_clears_binding_and_activation(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )
        await workspace_service.unbind_session_workspace(
            db_session, test_user, permanent_session.id
        )
        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_connection_id is None
        rows = await db_session.execute(
            select(SessionActiveTool).where(
                SessionActiveTool.session_id == permanent_session.id,
                SessionActiveTool.tool_id == connection.tool_id,
            )
        )
        assert rows.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Issue #711 — session-scoped access level and folder
# ---------------------------------------------------------------------------


class TestSessionAccess:
    def test_clean_workspace_path_accepts_and_normalises(self):
        assert workspace_service.clean_workspace_path(None) is None
        assert workspace_service.clean_workspace_path("") is None
        assert workspace_service.clean_workspace_path(".") is None
        assert (
            workspace_service.clean_workspace_path("projects//repo/")
            == "projects/repo"
        )

    @pytest.mark.parametrize(
        "value",
        [
            "/srv/app",
            "..",
            "../secret",
            "projects/../secret",
            "a\x00b",
            "a\nb",
            "a" * 1025,
        ],
    )
    def test_clean_workspace_path_rejects_escapes(self, value):
        with pytest.raises(ValidationError):
            workspace_service.clean_workspace_path(value)

    def test_effective_access_table(self):
        cases = {
            ("ask", "read_only"): "ask",
            ("ask", "workspace"): "ask",
            ("ask", "full"): "ask",
            ("read_only", "workspace"): "read_only",
            ("workspace", "read_only"): "read_only",
            ("workspace", "workspace"): "workspace",
            ("full", "workspace"): "workspace",
            ("full", "full"): "full",
        }
        for (chosen, ceiling), expected in cases.items():
            assert (
                workspace_service.effective_session_access(chosen, ceiling)
                == expected
            )

    async def test_assert_access_within_cap_rejects_explicit_widening(
        self, db_session, test_user
    ):
        connection = await workspace_service.create_connection(
            db_session,
            test_user,
            name="Capped box",
            host="capped.example.com",
            ssh_user="dev",
            root_path="/srv/capped",
            max_session_access="workspace",
        )
        workspace_service.assert_access_within_cap("workspace", connection)
        workspace_service.assert_access_within_cap("ask", connection)
        with pytest.raises(ValidationError) as exc:
            workspace_service.assert_access_within_cap("full", connection)
        assert exc.value.extra["code"] == "access_exceeds_connection"

    async def test_bind_above_cap_is_rejected(
        self, db_session, test_user, permanent_session
    ):
        capped = await workspace_service.create_connection(
            db_session,
            test_user,
            name="Read-only box",
            host="readonly.example.com",
            ssh_user="dev",
            root_path="/srv/readonly",
            max_session_access="read_only",
        )
        await workspace_service.set_credential(
            db_session, test_user, capped, generate=True
        )
        with pytest.raises(ValidationError) as exc:
            await workspace_service.bind_session_workspace(
                db_session,
                test_user,
                permanent_session.id,
                capped,
                workspace_access="workspace",
                workspace_path="projects/repo",
            )
        assert exc.value.extra["code"] == "access_exceeds_connection"
        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_connection_id is None

    async def test_rebind_different_connection_resets_level_and_folder(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        second = await workspace_service.create_connection(
            db_session,
            test_user,
            name="Second box",
            host="second.example.com",
            ssh_user="dev",
            root_path="/srv/second",
        )
        await workspace_service.set_credential(
            db_session, test_user, second, generate=True
        )
        await workspace_service.bind_session_workspace(
            db_session,
            test_user,
            permanent_session.id,
            connection,
            workspace_access="workspace",
            workspace_path="projects/repo",
        )
        await db_session.refresh(permanent_session)
        assert permanent_session.workspace_access == "workspace"
        assert permanent_session.workspace_path == "projects/repo"

        second_bound = await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, second
        )
        assert second_bound.workspace_connection_id == second.id
        assert second_bound.workspace_access == "ask"
        assert second_bound.workspace_path is None

        supplied = await workspace_service.bind_session_workspace(
            db_session,
            test_user,
            permanent_session.id,
            second,
            workspace_access="workspace",
            workspace_path="apps/new",
        )
        assert supplied.workspace_access == "workspace"
        assert supplied.workspace_path == "apps/new"

    async def test_unbind_resets_level_and_folder(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        await workspace_service.bind_session_workspace(
            db_session,
            test_user,
            permanent_session.id,
            connection,
            workspace_access="workspace",
            workspace_path="projects/repo",
        )
        session = await workspace_service.unbind_session_workspace(
            db_session, test_user, permanent_session.id
        )
        assert session.workspace_connection_id is None
        assert session.workspace_access == "ask"
        assert session.workspace_path is None


# ---------------------------------------------------------------------------
# Disable / delete
# ---------------------------------------------------------------------------


class TestDisableDelete:
    async def test_disable_disables_tool_and_cancels_runs(
        self,
        db_session,
        test_user,
        connection,
        credential,
        permanent_session,
        monkeypatch,
    ):
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )

        calls: list[tuple[str, str | None]] = []

        class _Lease:
            run_id = "run-1"

        async def _get_run(session_id):
            return _Lease()

        async def _request_cancel(session_id, run_id=None):
            calls.append((session_id, run_id))
            return True

        monkeypatch.setattr(workspace_service.run_registry, "get_run", _get_run)
        monkeypatch.setattr(
            workspace_service.run_registry, "request_run_cancel", _request_cancel
        )

        await workspace_service.set_enabled(db_session, test_user, connection, False)

        tool = await db_session.get(Tool, connection.tool_id)
        assert connection.enabled is False
        assert tool.enabled is False
        assert calls and calls[0][0] == permanent_session.id

    async def test_re_enable_restores_tool(
        self, db_session, test_user, connection, credential
    ):
        await workspace_service.set_enabled(db_session, test_user, connection, False)
        await workspace_service.set_enabled(db_session, test_user, connection, True)
        tool = await db_session.get(Tool, connection.tool_id)
        assert connection.enabled is True
        assert tool.enabled is True

    async def test_delete_removes_tool_credential_and_binding(
        self, db_session, test_user, connection, credential, permanent_session
    ):
        await workspace_service.bind_session_workspace(
            db_session, test_user, permanent_session.id, connection
        )
        connection_id = connection.id
        tool_id = connection.tool_id
        credential_id = credential.id

        await workspace_service.delete_connection(
            db_session, test_user, connection
        )

        assert await db_session.get(WorkspaceConnection, connection_id) is None
        assert await db_session.get(Tool, tool_id) is None
        credential_result = await db_session.execute(
            select(WorkspaceConnectionCredential).where(
                WorkspaceConnectionCredential.id == credential_id
            )
        )
        assert credential_result.scalar_one_or_none() is None
        refreshed = await db_session.execute(
            select(Session.workspace_connection_id).where(
                Session.id == permanent_session.id
            )
        )
        assert refreshed.scalar_one() is None
