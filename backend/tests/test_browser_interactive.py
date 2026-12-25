# =============================================================================
# PH Agent Hub — Interactive Browser Tool Tests (Issue #783)
# =============================================================================
# Covers the hub half of the interactive browser tool: the mode switch, the
# live-run gate, the per-run action budget, the session registry and the
# worker error translation.  The worker HTTP client and Redis are faked, so
# nothing here touches the network, Redis or Playwright.
# =============================================================================

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.tools import _browser_worker as bw
from src.core import redis as redis_mod


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeRedisKV:
    """In-memory stand-in for the KV helpers in ``core.redis``."""

    def __init__(self, *, broken: bool = False):
        self.store: dict[str, dict] = {}
        self.counters: dict[str, int] = {}
        self.broken = broken

    async def kv_get_json(self, key):
        if self.broken:
            raise RuntimeError("redis down")
        return self.store.get(key)

    async def kv_set_json(self, key, value, ttl):
        if self.broken:
            raise RuntimeError("redis down")
        self.store[key] = dict(value)

    async def kv_delete(self, key):
        if self.broken:
            raise RuntimeError("redis down")
        self.store.pop(key, None)

    async def kv_scan_count(self, prefix):
        if self.broken:
            raise RuntimeError("redis down")
        return sum(1 for key in self.store if key.startswith(prefix))

    async def kv_incr(self, key, ttl):
        if self.broken:
            raise RuntimeError("redis down")
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]


class FakeWorker:
    """Records the worker routes called by the hub client."""

    def __init__(self, *, answers: dict | None = None, error=None):
        self.calls: list[tuple] = []
        self.answers = answers or {}
        self.error = error

    async def __call__(self, method, path, payload=None, timeout=None):
        self.calls.append((method, path, payload))
        if self.error is not None:
            raise self.error
        for fragment, answer in self.answers.items():
            if fragment in path:
                return dict(answer)
        if path == "/sessions" and method == "POST":
            return {
                "session_id": "w-1",
                "instance_id": "inst-1",
                "created_at": "2026-01-01T00:00:00Z",
            }
        if method == "DELETE":
            return {"closed": True, "session_id": "w-1"}
        return {"ok": True, "page_url": "https://example.com/", "title": "Example"}


@pytest.fixture
def kv(monkeypatch):
    fake = FakeRedisKV()

    async def _get(key):
        return await fake.kv_get_json(key)

    async def _set(key, value, ttl):
        await fake.kv_set_json(key, value, ttl)

    async def _del(key):
        await fake.kv_delete(key)

    async def _count(prefix):
        return await fake.kv_scan_count(prefix)

    async def _incr(key, ttl):
        return await fake.kv_incr(key, ttl)

    monkeypatch.setattr(redis_mod, "kv_get_json", _get)
    monkeypatch.setattr(redis_mod, "kv_set_json", _set)
    monkeypatch.setattr(redis_mod, "kv_delete", _del)
    monkeypatch.setattr(redis_mod, "kv_scan_count", _count)
    monkeypatch.setattr(redis_mod, "kv_incr", _incr)
    return fake


@pytest.fixture
def worker(monkeypatch):
    fake = FakeWorker()

    async def _request(method, path, payload=None, timeout=None):
        return await fake(method, path, payload, timeout)

    monkeypatch.setattr(bw, "_request", _request)
    return fake


@pytest.fixture
def live_run(monkeypatch):
    """A live, interactive chat run (the default allowed context)."""
    ctx = SimpleNamespace(
        run_id="run-1",
        user_id="user-1",
        is_temporary=False,
        pauses_allowed=True,
        access="workspace",
    )

    def _set(**overrides):
        for key, value in overrides.items():
            setattr(ctx, key, value)
        return ctx

    from src.agents import workspace_gate

    monkeypatch.setattr(workspace_gate, "current_context", lambda: ctx)
    return _set


def _tools(**config):
    from src.tools.browser import build_browser_tools

    return build_browser_tools(
        config,
        tenant_id="tenant-1",
        session_id="sess-1",
        user_id="user-1",
    )


def _by_name(tools):
    return {getattr(t, "name", ""): t for t in tools}


def _seed_session(kv):
    """Register an existing worker session for the chat session in *kv*."""
    kv.store[redis_mod.browser_session_key("tenant-1", "sess-1")] = {
        "browser_session_id": "w-1",
        "instance_id": "inst-1",
        "page_url": "https://example.com/",
        "title": "Example",
        "created_at": "2026-01-01T00:00:00Z",
    }


# ---------------------------------------------------------------------------
# Mode switch
# ---------------------------------------------------------------------------


def test_read_only_mode_returns_only_the_three_original_verbs():
    tools = _tools()
    assert len(tools) == 3
    assert not [t for t in tools if getattr(t, "name", "").startswith("browser_")]


def test_explicit_read_only_mode_returns_only_the_three_original_verbs():
    tools = _tools(mode="read_only")
    assert len(tools) == 3


def test_interactive_mode_appends_the_session_scoped_verbs():
    tools = _tools(mode="interactive")
    names = [getattr(t, "name", "") for t in tools]
    assert len(tools) == 16
    for expected in (
        "browser_navigate",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_select",
        "browser_press",
        "browser_scroll",
        "browser_wait_for",
        "browser_back",
        "browser_screenshot",
        "browser_tabs_list",
        "browser_tab_select",
        "browser_close",
    ):
        assert expected in names


def test_original_verbs_stay_first_so_positional_callers_keep_working():
    tools = _tools(mode="interactive")
    assert [getattr(t, "name", "") for t in tools[:3]] == [
        "take_screenshot",
        "extract_text",
        "extract_table",
    ]


# ---------------------------------------------------------------------------
# Live-run gate
# ---------------------------------------------------------------------------


async def test_interactive_verb_refused_without_a_live_run(monkeypatch, kv, worker):
    from src.agents import workspace_gate

    monkeypatch.setattr(workspace_gate, "current_context", lambda: None)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert worker.calls == []


async def test_interactive_verb_refused_when_run_id_is_absent(live_run, kv, worker):
    live_run(run_id=None)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert worker.calls == []


async def test_interactive_verb_refused_in_a_temporary_session(live_run, kv, worker):
    live_run(is_temporary=True)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert "temporary" in result["message"].lower()


async def test_interactive_verb_refused_for_a_delegated_child(live_run, kv, worker):
    live_run(pauses_allowed=False)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert "delegated" in result["message"].lower() or "sub-agent" in result["message"]


async def test_interactive_verb_refused_in_a_read_only_run(live_run, kv, worker):
    live_run(access="read_only")
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert "read-only" in result["message"].lower()


async def test_interactive_verb_refused_without_a_chat_session(live_run, kv, worker):
    from src.tools.browser import build_browser_tools

    tools = build_browser_tools({"mode": "interactive"}, tenant_id="tenant-1")
    navigate = _by_name(tools)["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "interactive_unavailable"
    assert worker.calls == []


# ---------------------------------------------------------------------------
# Session registry
# ---------------------------------------------------------------------------


async def test_navigate_creates_the_worker_session_and_registers_it(
    live_run, kv, worker
):
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert "error" not in result, result
    assert worker.calls[0][:2] == ("POST", "/sessions")
    assert worker.calls[1][:2] == ("POST", "/sessions/w-1/navigate")
    record = await redis_mod.kv_get_json(
        redis_mod.browser_session_key("tenant-1", "sess-1")
    )
    assert record["browser_session_id"] == "w-1"


async def test_second_verb_reuses_the_registered_session(live_run, kv, worker):
    tools = _by_name(_tools(mode="interactive"))

    await tools["browser_navigate"](url="https://example.com/")
    await tools["browser_snapshot"]()

    create_calls = [c for c in worker.calls if c[1] == "/sessions"]
    assert len(create_calls) == 1
    assert ("POST", "/sessions/w-1/snapshot") in [c[:2] for c in worker.calls]


async def test_a_verb_before_navigate_reports_session_lost(live_run, kv, worker):
    click = _by_name(_tools(mode="interactive"))["browser_click"]

    result = await click(ref="e1")

    assert result["error"] == "session_lost"
    assert "browser_navigate" in result["message"]


async def test_worker_session_not_found_is_reported_as_session_lost(
    live_run, kv, worker
):
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]
    await navigate(url="https://example.com/")

    worker.error = bw.BrowserWorkerError("session_not_found", "gone")
    result = await navigate(url="https://example.com/again")

    assert result["error"] == "session_lost"
    assert (
        await redis_mod.kv_get_json(
            redis_mod.browser_session_key("tenant-1", "sess-1")
        )
        is None
    )


async def test_close_deletes_the_record_and_is_idempotent(live_run, kv, worker):
    tools = _by_name(_tools(mode="interactive"))
    await tools["browser_navigate"](url="https://example.com/")

    first = await tools["browser_close"]()
    assert "error" not in first

    second = await tools["browser_close"]()
    assert "error" not in second


async def test_one_tenant_cannot_exceed_the_open_session_cap(
    monkeypatch, live_run, kv, worker
):
    monkeypatch.setattr(
        "src.core.config.settings.BROWSER_MAX_SESSIONS_PER_TENANT", 1, raising=False
    )
    other = _tools(mode="interactive")
    navigate_other = _by_name(other)["browser_navigate"]

    # A different chat session already holds the tenant's only slot.
    await redis_mod.kv_set_json(
        redis_mod.browser_session_key("tenant-1", "other-sess"),
        {"browser_session_id": "w-9"},
        300,
    )

    result = await navigate_other(url="https://example.com/")

    assert result["error"] == "too_many_sessions"
    assert "browser_close" in result["message"]


# ---------------------------------------------------------------------------
# Budget, domains, worker errors
# ---------------------------------------------------------------------------


async def test_action_budget_is_charged_per_run_and_refuses_over_the_cap(
    live_run, kv, worker
):
    snapshot = _by_name(_tools(mode="interactive", max_actions_per_run=2))[
        "browser_snapshot"
    ]
    await redis_mod.kv_set_json(
        redis_mod.browser_session_key("tenant-1", "sess-1"),
        {"browser_session_id": "w-1"},
        300,
    )

    assert "error" not in await snapshot()
    assert "error" not in await snapshot()
    third = await snapshot()

    assert third["error"] == "action_budget_exhausted"
    assert "2" in third["message"]


async def test_allowed_domains_refuses_a_host_outside_the_list(live_run, kv, worker):
    navigate = _by_name(
        _tools(mode="interactive", allowed_domains=["example.com"])
    )["browser_navigate"]

    refused = await navigate(url="https://evil.test/page")
    assert refused["error"] == "domain_not_allowed"
    assert worker.calls == []

    allowed = await navigate(url="https://www.example.com/page")
    assert "error" not in allowed, allowed


async def test_unconfigured_worker_reports_worker_unavailable(
    monkeypatch, live_run, kv
):
    monkeypatch.setattr("src.core.config.settings.BROWSER_WORKER_URL", "", raising=False)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "browser_worker_unavailable"
    assert "BROWSER_WORKER_URL" in result["message"]


async def test_worker_url_not_allowed_error_is_passed_through(live_run, kv, worker):
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]
    worker.error = bw.BrowserWorkerError(
        "url_not_allowed", "URL is not allowed (private/internal destinations are blocked)"
    )

    result = await navigate(url="https://example.com/")

    assert result["error"] == "url_not_allowed"
    assert "blocked" in result["message"]


async def test_unreachable_state_store_fails_closed(live_run, monkeypatch, worker):
    broken = FakeRedisKV(broken=True)

    async def _get(key):
        return await broken.kv_get_json(key)

    async def _incr(key, ttl):
        return await broken.kv_incr(key, ttl)

    monkeypatch.setattr(redis_mod, "kv_get_json", _get)
    monkeypatch.setattr(redis_mod, "kv_incr", _incr)
    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]

    result = await navigate(url="https://example.com/")

    assert result["error"] == "browser_state_unavailable"
    assert worker.calls == []


async def test_snapshot_text_is_capped_at_the_configured_length(
    live_run, kv, worker
):
    worker.answers = {
        "/snapshot": {
            "ok": True,
            "page_url": "https://example.com/",
            "title": "Example",
            "text": "[e1] a " + "x" * 500,
            "truncated": False,
        }
    }
    _seed_session(kv)
    snapshot = _by_name(_tools(mode="interactive", snapshot_max_chars=50))[
        "browser_snapshot"
    ]

    result = await snapshot()

    assert result["truncated"] is True
    assert len(result["text"]) == 50


async def test_snapshot_answer_is_capped_under_either_payload_key(
    live_run, kv, worker
):
    """The worker answered ``snapshot`` before the rename to ``text``."""
    worker.answers = {
        "/snapshot": {
            "ok": True,
            "page_url": "https://example.com/",
            "title": "Example",
            "snapshot": "[e1] a " + "x" * 500,
            "truncated": False,
        }
    }
    _seed_session(kv)
    snapshot = _by_name(_tools(mode="interactive", snapshot_max_chars=50))[
        "browser_snapshot"
    ]

    result = await snapshot()

    assert result["truncated"] is True
    assert len(result["snapshot"]) == 50


async def test_worker_snapshot_payload_uses_the_text_key():
    """Guard the shared contract: the worker must answer ``text``."""
    from pathlib import Path

    sessions = (
        Path(__file__).resolve().parents[2]
        / "browser_worker"
        / "app"
        / "sessions.py"
    ).read_text(encoding="utf-8")
    assert '"text": text' in sessions
    assert '"snapshot": text' not in sessions


# ---------------------------------------------------------------------------
# Screenshot upload + audit
# ---------------------------------------------------------------------------


async def test_screenshot_uploads_the_png_and_returns_a_download_url(
    live_run, kv, worker
):
    import base64

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    worker.answers = {
        "/screenshot": {
            "ok": True,
            "page_url": "https://example.com/",
            "title": "Example",
            "image_base64": base64.b64encode(png).decode("ascii"),
        }
    }
    uploaded: dict = {}

    async def _upload(bucket, key, data, content_type, expires_in=3600):
        uploaded["bucket"] = bucket
        uploaded["key"] = key
        uploaded["data"] = data
        uploaded["content_type"] = content_type
        return "https://minio.example/signed"

    monkeypatch_target = "src.tools.browser._upload_and_get_url"

    from src.tools import browser as browser_mod

    original = browser_mod._upload_and_get_url
    browser_mod._upload_and_get_url = _upload
    _seed_session(kv)
    try:
        shot = _by_name(_tools(mode="interactive"))["browser_screenshot"]
        result = await shot()
    finally:
        browser_mod._upload_and_get_url = original

    assert result["url"] == "https://minio.example/signed"
    assert result["size_bytes"] == len(png)
    assert uploaded["content_type"] == "image/png"
    assert uploaded["key"].startswith("generated/screenshots/")
    assert "image_base64" not in result
    assert monkeypatch_target  # documented in the assertion above


# ---------------------------------------------------------------------------
# Interactive audit rows
# ---------------------------------------------------------------------------
# The row is written on its own short-lived session (AsyncSessionLocal), never
# on the chat turn's session: a failed insert must not leave the turn needing a
# rollback.  And the target_id must fit audit_logs.target_id CHAR(36) — the
# composed "{tenant_id}:{session_id}" was 73 characters, which is the MySQL
# 1406 that broke the turn.

TENANT_UUID = "30da9c8d-0bcb-411e-8fdc-9ca549cf15aa"
SESSION_UUID = "0dd37299-77f6-4537-b056-f965da3378ae"


class _FakeSession:
    """Async-context-manager stand-in for ``AsyncSessionLocal()``."""

    def __init__(self, events: list):
        self.events = events

    async def __aenter__(self):
        self.events.append("enter")
        return self

    async def __aexit__(self, *exc):
        self.events.append("exit")
        return False


class _RecordingDB:
    """A runner session that records (and refuses) any attribute access."""

    def __init__(self):
        self.touched: list[str] = []

    def __getattr__(self, name):
        self.touched.append(name)
        raise RuntimeError("the browser tool must not audit on the runner session")


def _patch_audit(monkeypatch, written: list, events: list, *, write=None):
    """Point the browser audit path at an in-memory audit service."""
    from src.services import audit_service

    def _sessionmaker():
        return _FakeSession(events)

    monkeypatch.setattr("src.db.base.AsyncSessionLocal", _sessionmaker)

    async def _resolve(db, user_id):
        return SimpleNamespace(id=user_id)

    async def _default_write(db, **kwargs):
        written.append(kwargs)
        return None

    monkeypatch.setattr(audit_service, "resolve_audit_actor", _resolve)
    monkeypatch.setattr(audit_service, "write_audit_log", write or _default_write)


async def test_a_mutating_verb_writes_an_audit_row(monkeypatch, live_run, kv, worker):
    written: list[dict] = []
    events: list[str] = []
    _patch_audit(monkeypatch, written, events)
    runner_db = _RecordingDB()

    from src.tools.browser import build_browser_tools

    tools = build_browser_tools(
        {"mode": "interactive"},
        tenant_id=TENANT_UUID,
        db=runner_db,
        session_id=SESSION_UUID,
        user_id="user-1",
    )
    result = await _by_name(tools)["browser_navigate"](url="https://example.com/")

    assert "error" not in result, result
    assert written, "expected one audit row for browser_navigate"
    row = written[0]
    assert row["action"] == "browser.navigate"
    assert row["target_type"] == "browser_session"
    assert row["tenant_id"] == TENANT_UUID
    # CHAR(36): the chat session id itself, never "tenant:session" (73 chars).
    assert row["target_id"] == SESSION_UUID
    assert len(row["target_id"]) <= 36
    # The tenant and the session stay discoverable — in the payload.
    assert row["payload"]["tenant_id"] == TENANT_UUID
    assert row["payload"]["session_id"] == SESSION_UUID
    assert row["payload"]["url"] == "https://example.com/"
    # Its own session, opened and closed; the runner's never touched.
    assert events == ["enter", "exit"]
    assert runner_db.touched == []


def test_audit_target_id_fits_char_36():
    from src.tools.browser import audit_target_id

    assert audit_target_id(SESSION_UUID) == SESSION_UUID
    assert audit_target_id("") == ""
    assert audit_target_id(None) == ""
    # Defensive: an over-long id is truncated rather than failing the insert.
    assert len(audit_target_id(f"{TENANT_UUID}:{SESSION_UUID}")) == 36


async def test_a_failing_audit_write_does_not_break_the_verb(
    monkeypatch, live_run, kv, worker
):
    events: list[str] = []

    async def _boom(db, **kwargs):
        raise RuntimeError(
            '(1406, "Data too long for column \'target_id\' at row 1")'
        )

    _patch_audit(monkeypatch, [], events, write=_boom)

    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]
    result = await navigate(url="https://example.com/")

    assert "error" not in result, result
    assert result["page_url"] == "https://example.com/"
    assert events == ["enter", "exit"]


async def test_a_missing_actor_skips_the_row_without_failing(
    monkeypatch, live_run, kv, worker
):
    written: list[dict] = []
    events: list[str] = []
    _patch_audit(monkeypatch, written, events)

    from src.services import audit_service

    async def _no_actor(db, user_id):
        return None

    monkeypatch.setattr(audit_service, "resolve_audit_actor", _no_actor)

    navigate = _by_name(_tools(mode="interactive"))["browser_navigate"]
    result = await navigate(url="https://example.com/")

    assert "error" not in result, result
    assert written == []
    assert events == ["enter", "exit"]


# ---------------------------------------------------------------------------
# Worker route contract (hub verb name -> worker REST route)
# ---------------------------------------------------------------------------


def _worker_route_suffixes() -> set[str]:
    """Return the ``/sessions/{sid}/<suffix>`` routes the worker declares."""
    import re
    from pathlib import Path

    main = (
        Path(__file__).resolve().parents[2] / "browser_worker" / "app" / "main.py"
    )
    text = main.read_text(encoding="utf-8")
    return set(re.findall(r'/sessions/\{sid\}/([a-z_/]+)"', text))


def test_every_interactive_verb_maps_to_a_declared_worker_route():
    """A verb the hub posts must be a route the worker actually serves."""
    suffixes = _worker_route_suffixes()
    assert suffixes, "could not read the browser worker's routes"
    assert set(bw.VERB_ROUTES) == set(bw.INTERACTIVE_VERBS)
    missing = {v: r for v, r in bw.VERB_ROUTES.items() if r not in suffixes}
    assert not missing, f"hub verbs route to unknown worker routes: {missing}"


async def test_tab_select_posts_to_the_tabs_select_route(live_run, kv, worker):
    _seed_session(kv)
    tab_select = _by_name(_tools(mode="interactive"))["browser_tab_select"]

    result = await tab_select(index=1)

    assert "error" not in result, result
    assert ("POST", "/sessions/w-1/tabs/select", {"index": 1}) in worker.calls
