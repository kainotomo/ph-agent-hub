"""Scratch: add UTC-Z assertions + a Z-cursor regression to test_chat_api.py."""
import pathlib

p = pathlib.Path("backend/tests/test_chat_api.py")
src = p.read_text()

old = '''        assert data["id"] == test_session.id
        assert data["title"] == test_session.title
        assert data["tenant_id"] == test_user.tenant_id
'''
new = '''        assert data["id"] == test_session.id
        assert data["title"] == test_session.title
        assert data["tenant_id"] == test_user.tenant_id
        # Issue #793 — response timestamps carry the UTC zone.
        assert data["created_at"].endswith("Z")
        assert data["updated_at"].endswith("Z")
'''
assert src.count(old) == 1
src = src.replace(old, new, 1)

old2 = '''        assert data["items"][0]["id"] == msg.id
        assert data["items"][0]["sender"] == "user"
'''
new2 = '''        assert data["items"][0]["id"] == msg.id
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
'''
assert src.count(old2) == 1
src = src.replace(old2, new2, 1)

p.write_text(src)
print("patched test_chat_api.py")
