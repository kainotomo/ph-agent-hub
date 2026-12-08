# =============================================================================
# PH Agent Hub — Model Deletion Cascade Tests
# =============================================================================
# Model deletion now removes every session that used the model, removes role
# bindings, clears embed-config defaults, and refuses to run while a session
# has a live agent run.
# =============================================================================

import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.orm.embed_configs import EmbedConfig
from src.db.orm.messages import Message
from src.db.orm.model_role_bindings import ModelRoleBinding
from src.db.orm.models import Model
from src.db.orm.sessions import Session
from src.services.run_registry import (
    OUTCOME_COMPLETED,
    acquire_run,
    get_run,
    is_run_cancel_requested,
    release_run,
)

pytestmark = [pytest.mark.integration]

BASE = "/api/admin/models"


def _message(
    session_id: str,
    sender: str,
    model_id: str | None = None,
) -> Message:
    return Message(
        id=str(uuid.uuid4()),
        session_id=session_id,
        sender=sender,
        content=[{"type": "text", "text": "hello"}],
        model_id=model_id,
        is_deleted=False,
    )


def _other_model(tenant_id: str) -> Model:
    return Model(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        name="Other Model",
        model_id=f"other-{uuid.uuid4().hex[:8]}",
        provider="openai",
        api_key="test-key",
        enabled=True,
        is_public=True,
        max_tokens=4096,
        temperature=0.7,
    )


async def _delete_impact(
    async_client: httpx.AsyncClient,
    model_id: str,
    headers: dict[str, str],
) -> dict:
    response = await async_client.get(
        f"{BASE}/{model_id}/delete-impact", headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


class TestModelDeleteImpact:
    async def test_counts_sessions_messages_bindings_and_embed_defaults(
        self,
        async_client: httpx.AsyncClient,
        db_session: AsyncSession,
        test_tenant,
        test_model: Model,
        test_session,
        test_user,
        admin_user,
        auth_headers,
    ):
        # The selected session has two messages; the second session is
        # selected to another model but contains a message from test_model.
        db_session.add(
            ModelRoleBinding(
                tenant_id=test_tenant.id,
                role="@reasoning",
                model_id=test_model.id,
            )
        )
        db_session.add(
            EmbedConfig(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                name="Delete model widget",
                guest_token_hash="test-hash",
                is_active=True,
                default_model_id=test_model.id,
            )
        )
        db_session.add_all(
            [
                _message(test_session.id, "user"),
                _message(test_session.id, "assistant", test_model.id),
            ]
        )
        other_model = _other_model(test_tenant.id)
        db_session.add(other_model)
        await db_session.flush()

        other_session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Model Test Other",
            selected_model_id=other_model.id,
        )
        db_session.add(other_session)
        await db_session.flush()
        db_session.add(_message(other_session.id, "assistant", test_model.id))
        await db_session.flush()

        impact = await _delete_impact(
            async_client, test_model.id, auth_headers(admin_user)
        )

        assert impact == {
            "sessions": 2,
            "messages": 3,
            "model_messages": 2,
            "role_bindings": 1,
            "embed_configs": 1,
            "running_sessions": 0,
        }


class TestModelDeleteConfirmation:
    async def test_delete_without_session_confirmation_is_rejected(
        self,
        async_client: httpx.AsyncClient,
        db_session: AsyncSession,
        test_model: Model,
        test_session,
        admin_user,
        auth_headers,
    ):
        response = await async_client.delete(
            f"{BASE}/{test_model.id}", headers=auth_headers(admin_user)
        )

        assert response.status_code == 409
        body = response.json()
        assert body["code"] == "model_sessions_attached"
        assert body["sessions"] == 1

        assert await db_session.get(Model, test_model.id) is not None
        assert await db_session.get(Session, test_session.id) is not None

    async def test_changed_session_count_is_rejected(
        self,
        async_client: httpx.AsyncClient,
        db_session: AsyncSession,
        test_model: Model,
        test_session,
        test_user,
        admin_user,
        auth_headers,
    ):
        expected = (await _delete_impact(
            async_client, test_model.id, auth_headers(admin_user)
        ))["sessions"]
        assert expected == 1

        second_session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_model.tenant_id,
            user_id=test_user.id,
            title="Model Test Second",
            selected_model_id=test_model.id,
        )
        db_session.add(second_session)
        await db_session.flush()

        response = await async_client.delete(
            f"{BASE}/{test_model.id}",
            params={"delete_sessions": "true", "expected_sessions": expected},
            headers=auth_headers(admin_user),
        )

        assert response.status_code == 409
        body = response.json()
        assert body["code"] == "model_sessions_changed"
        assert body["sessions"] == 2

        assert await db_session.get(Model, test_model.id) is not None
        assert await db_session.get(Session, test_session.id) is not None
        assert await db_session.get(Session, second_session.id) is not None


class TestModelDeleteCascade:
    async def test_deletes_sessions_messages_and_related_rows(
        self,
        async_client: httpx.AsyncClient,
        db_session: AsyncSession,
        test_tenant,
        test_model: Model,
        test_session,
        test_user,
        admin_user,
        auth_headers,
    ):
        db_session.add(
            ModelRoleBinding(
                tenant_id=test_tenant.id,
                role="@reasoning",
                model_id=test_model.id,
            )
        )
        embed_config = EmbedConfig(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Delete model widget",
            guest_token_hash="test-hash",
            is_active=True,
            default_model_id=test_model.id,
        )
        db_session.add(embed_config)
        db_session.add_all(
            [
                _message(test_session.id, "user"),
                _message(test_session.id, "assistant", test_model.id),
            ]
        )
        other_model = _other_model(test_tenant.id)
        db_session.add(other_model)
        await db_session.flush()

        other_session = Session(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            title="Model Test Other",
            selected_model_id=other_model.id,
        )
        db_session.add(other_session)
        await db_session.flush()
        db_session.add(_message(other_session.id, "assistant", test_model.id))
        await db_session.flush()

        session_ids = [test_session.id, other_session.id]
        embed_config_id = embed_config.id
        target_model_id = test_model.id
        other_model_id = other_model.id

        response = await async_client.delete(
            f"{BASE}/{target_model_id}",
            params={"delete_sessions": "true", "expected_sessions": 2},
            headers=auth_headers(admin_user),
        )

        assert response.status_code == 204, response.text

        db_session.expire_all()

        model = await db_session.execute(
            select(Model).where(Model.id == target_model_id)
        )
        assert model.scalar_one_or_none() is None

        sessions = await db_session.execute(
            select(Session).where(Session.id.in_(session_ids))
        )
        assert list(sessions.scalars().all()) == []

        messages = await db_session.execute(
            select(Message).where(Message.session_id.in_(session_ids))
        )
        assert list(messages.scalars().all()) == []

        bindings = await db_session.execute(
            select(ModelRoleBinding).where(
                ModelRoleBinding.model_id == target_model_id
            )
        )
        assert list(bindings.scalars().all()) == []

        stored_config = await db_session.execute(
            select(EmbedConfig).where(EmbedConfig.id == embed_config_id)
        )
        assert stored_config.scalar_one().default_model_id is None

        stored_other_model = await db_session.execute(
            select(Model).where(Model.id == other_model_id)
        )
        assert stored_other_model.scalar_one_or_none() is not None


class TestModelDeleteRunningSession:
    async def test_running_session_blocks_delete_without_cancelling(
        self,
        async_client: httpx.AsyncClient,
        db_session: AsyncSession,
        test_model: Model,
        test_session,
        test_user,
        admin_user,
        auth_headers,
    ):
        lease = await acquire_run(
            test_session.id, test_user.id, test_user.tenant_id
        )
        assert lease is not None

        try:
            impact = await _delete_impact(
                async_client, test_model.id, auth_headers(admin_user)
            )
            assert impact["running_sessions"] == 1

            response = await async_client.delete(
                f"{BASE}/{test_model.id}",
                params={
                    "delete_sessions": "true",
                    "expected_sessions": impact["sessions"],
                },
                headers=auth_headers(admin_user),
            )

            assert response.status_code == 409
            body = response.json()
            assert body["code"] == "sessions_running"
            assert body["sessions"] == 1

            assert await get_run(test_session.id) is not None
            assert await is_run_cancel_requested(lease.run_id) is False
            assert await db_session.get(Model, test_model.id) is not None
            assert await db_session.get(Session, test_session.id) is not None
        finally:
            await release_run(lease, OUTCOME_COMPLETED)
