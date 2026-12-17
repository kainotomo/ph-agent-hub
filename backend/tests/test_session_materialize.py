# =============================================================================
# Pending chat materialisation tests (workspace right rail follow-up)
# =============================================================================
# Selecting a workspace on a lazy (pending) chat creates the session under the
# chat's existing URL id, so the session-scoped workspace API can resolve its
# binding before the first message.  The create endpoint is idempotent for the
# owner and never reveals another user's session.
# =============================================================================

import uuid

import pytest

pytestmark = [pytest.mark.integration]


async def _connection_with_key(client, headers) -> dict:
    connection = await client.post(
        "/api/workspace/connections",
        json={
            "name": "Materialise box",
            "host": "dev.example.com",
            "port": 2222,
            "ssh_user": "dev",
            "root_path": "/srv/app",
        },
        headers=headers,
    )
    assert connection.status_code == 201, connection.text
    connection_id = connection.json()["id"]
    key = await client.put(
        f"/api/workspace/connections/{connection_id}/credential",
        json={"generate": True},
        headers=headers,
    )
    assert key.status_code == 200, key.text
    return connection.json()


class TestSessionMaterialise:
    async def test_create_uses_the_pending_id_and_binds_the_workspace(
        self, async_client, auth_headers, test_user
    ):
        headers = auth_headers(test_user)
        connection = await _connection_with_key(async_client, headers)
        session_id = str(uuid.uuid4())

        created = await async_client.post(
            "/api/chat/session",
            json={
                "id": session_id,
                "title": "New Chat",
                "workspace_connection_id": connection["id"],
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["id"] == session_id
        assert body["is_pending"] is False
        assert body["workspace_connection_id"] == connection["id"]
        assert body["workspace_name"] == connection["name"]

        # A second materialisation (double click / race) focuses the same row
        # instead of creating a second session.
        again = await async_client.post(
            "/api/chat/session",
            json={"id": session_id, "title": "New Chat"},
            headers=headers,
        )
        assert again.status_code == 201, again.text
        assert again.json()["id"] == session_id

    async def test_another_user_cannot_materialise_someone_elses_id(
        self, async_client, auth_headers, test_user, second_user
    ):
        owner_headers = auth_headers(test_user)
        session_id = str(uuid.uuid4())
        created = await async_client.post(
            "/api/chat/session",
            json={"id": session_id},
            headers=owner_headers,
        )
        assert created.status_code == 201, created.text

        other = await async_client.post(
            "/api/chat/session",
            json={"id": session_id},
            headers=auth_headers(second_user),
        )
        assert other.status_code == 404, other.text

    async def test_invalid_client_id_is_refused(
        self, async_client, auth_headers, test_user
    ):
        response = await async_client.post(
            "/api/chat/session",
            json={"id": "not-a-uuid"},
            headers=auth_headers(test_user),
        )
        assert response.status_code in (400, 422), response.text
