"""FastAPI surface tests for the browser worker (Issue #783).

A stub manager stands in for :class:`app.sessions.SessionManager`, so nothing
launches Chromium.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.sessions import WorkerError

TOKEN = "test-token"


class StubSession:
    def __init__(self, sid: str = "w-1"):
        self.id = sid
        self.created_at = "2026-01-01T00:00:00Z"


class StubManager:
    """Records calls; every verb returns a canned answer."""

    def __init__(self, *, fail: WorkerError | None = None):
        self.instance_id = "inst-1"
        self.calls: list[tuple] = []
        self.fail = fail
        self.reaper_started = False
        self.shut_down = False

    def start_reaper(self) -> None:
        self.reaper_started = True

    async def shutdown(self) -> None:
        self.shut_down = True

    def _record(self, *call):
        self.calls.append(call)
        if self.fail is not None:
            raise self.fail
        return {"ok": True, "verb": call[0]}

    async def create(self, tenant_id, chat_session_id):
        self._record("create", tenant_id, chat_session_id)
        return StubSession()

    def describe(self, sid):
        return self._record("describe", sid)

    async def close(self, sid):
        return self._record("close", sid)

    async def navigate(self, sid, url, timeout_ms):
        return self._record("navigate", sid, url, timeout_ms)

    async def snapshot(self, sid):
        return self._record("snapshot", sid)

    async def click(self, sid, ref, timeout_ms):
        return self._record("click", sid, ref, timeout_ms)

    async def type_text(self, sid, ref, text, submit):
        return self._record("type", sid, ref, text, submit)

    async def select(self, sid, ref, value):
        return self._record("select", sid, ref, value)

    async def press(self, sid, key):
        return self._record("press", sid, key)

    async def scroll(self, sid, direction, amount):
        return self._record("scroll", sid, direction, amount)

    async def wait_for(self, sid, selector, ms, timeout_ms):
        return self._record("wait_for", sid, selector, ms, timeout_ms)

    async def back(self, sid):
        return self._record("back", sid)

    async def screenshot(self, sid, full_page):
        return self._record("screenshot", sid, full_page)

    async def tabs(self, sid):
        return self._record("tabs", sid)

    async def select_tab(self, sid, index):
        return self._record("select_tab", sid, index)


def _client(manager=None, token=TOKEN):
    manager = manager or StubManager()
    return TestClient(create_app(manager=manager, token=token)), manager


def test_healthz_needs_no_token():
    client, _ = _client()
    with client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "instance_id": "inst-1"}


def test_missing_token_is_401():
    client, _ = _client()
    with client:
        response = client.get("/sessions/w-1")
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_wrong_token_is_401():
    client, _ = _client()
    with client:
        response = client.get("/sessions/w-1", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


def test_non_bearer_header_is_401():
    client, _ = _client()
    with client:
        response = client.get("/sessions/w-1", headers={"Authorization": TOKEN})
    assert response.status_code == 401


def test_empty_configured_token_is_503():
    client, _ = _client(token="")
    with client:
        response = client.get("/sessions/w-1", headers={"Authorization": "Bearer x"})
    assert response.status_code == 503
    assert response.json()["error"] == "worker_misconfigured"


def test_authorized_describe_reaches_the_manager():
    client, manager = _client()
    with client:
        response = client.get(
            "/sessions/w-1", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert response.status_code == 200
    assert manager.calls == [("describe", "w-1")]


def test_create_session_returns_id_and_instance():
    client, _ = _client()
    with client:
        response = client.post(
            "/sessions",
            json={"tenant_id": "t1", "chat_session_id": "s1"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert response.json()["session_id"] == "w-1"
    assert response.json()["instance_id"] == "inst-1"


def test_navigate_route_passes_url_and_timeout():
    client, manager = _client()
    with client:
        response = client.post(
            "/sessions/w-1/navigate",
            json={"url": "https://example.com", "timeout_ms": 5000},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert manager.calls == [("navigate", "w-1", "https://example.com", 5000)]


def test_type_route_defaults_submit_to_false():
    client, manager = _client()
    with client:
        response = client.post(
            "/sessions/w-1/type",
            json={"ref": "e1", "text": "hello"},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert manager.calls == [("type", "w-1", "e1", "hello", False)]


def test_screenshot_route_works_without_a_body():
    client, manager = _client()
    with client:
        response = client.post(
            "/sessions/w-1/screenshot",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert manager.calls == [("screenshot", "w-1", True)]


def test_wait_for_route_accepts_ms_or_selector():
    client, manager = _client()
    with client:
        response = client.post(
            "/sessions/w-1/wait_for",
            json={"ms": 250},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 200
    assert manager.calls == [("wait_for", "w-1", None, 250, 30_000)]


def test_tabs_routes():
    client, manager = _client()
    with client:
        assert client.get(
            "/sessions/w-1/tabs", headers={"Authorization": f"Bearer {TOKEN}"}
        ).status_code == 200
        assert client.post(
            "/sessions/w-1/tabs/select",
            json={"index": 1},
            headers={"Authorization": f"Bearer {TOKEN}"},
        ).status_code == 200
    assert manager.calls == [("tabs", "w-1"), ("select_tab", "w-1", 1)]


def test_malformed_body_is_422():
    client, _ = _client()
    with client:
        response = client.post(
            "/sessions/w-1/click",
            json={"nope": 1},
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "code,status",
    [
        ("session_not_found", 404),
        ("stale_ref", 400),
        ("url_not_allowed", 400),
        ("navigation_timeout", 504),
    ],
)
def test_worker_error_becomes_json_with_code_and_status(code, status):
    client, _ = _client(StubManager(fail=WorkerError(code, "boom", status=status)))
    with client:
        response = client.post(
            "/sessions/w-1/snapshot", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert response.status_code == status
    assert response.json() == {"error": code, "message": "boom"}


def test_tabs_route_accepts_get_and_post():
    """GET is the REST shape; POST is what the hub client sends for a verb."""
    client, manager = _client()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with client:
        assert client.get("/sessions/w-1/tabs", headers=headers).status_code == 200
        assert client.post("/sessions/w-1/tabs", headers=headers).status_code == 200
    assert manager.calls == [("tabs", "w-1"), ("tabs", "w-1")]


def test_lifespan_starts_and_stops_the_reaper():
    manager = StubManager()
    client, _ = _client(manager)
    with client:
        assert manager.reaper_started
    assert manager.shut_down
