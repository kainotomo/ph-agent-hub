"""Browser-crash handling tests for the worker (Issue #783).

The dev stack reproduced a hard failure that had nothing to do with the guard:
the worker image had no ``fontconfig`` and no fonts, so Chromium's renderer
died the moment it first laid out a page.  ``POST /sessions`` then answered an
unhandled HTTP 500 (``TargetClosedError: Browser.new_context: Target page,
context or browser has been closed``) on every call, forever, because the
dead ``self._browser`` was cached for the process lifetime.

These tests pin the recovery contract without launching Chromium:
a dead browser is detected, dropped (with its sessions) and relaunched, and a
crash mid-verb is a structured ``browser_crashed`` error with status 503
instead of a traceback.
"""

from __future__ import annotations

import sys
import time
import types

import pytest

from app.sessions import SessionManager, WorkerError, _is_target_closed


class FakeTargetClosed(Exception):
    """Stands in for playwright's TargetClosedError."""


#: The real class name is what ``_is_target_closed`` keys on.
FakeTargetClosed.__name__ = "TargetClosedError"


class FakeBrowser:
    def __init__(self, *, connected: bool = True, fail_context: bool = False):
        self.connected = connected
        self.fail_context = fail_context
        self.closed = False
        self.contexts = 0

    def is_connected(self) -> bool:
        return self.connected

    async def close(self) -> None:
        self.closed = True
        self.connected = False

    async def new_context(self, **kwargs):
        if self.fail_context:
            raise FakeTargetClosed(
                "Browser.new_context: Target page, context or browser has been closed"
            )
        self.contexts += 1
        return FakeContext()


class FakeContext:
    def __init__(self):
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def new_page(self):
        return FakePage()

    async def route(self, pattern, handler):
        return None

    def on(self, event, handler):
        return None


class FakePage:
    url = "about:blank"

    async def title(self):
        return ""

    def on(self, event, handler):
        return None


def _manager(**kw) -> SessionManager:
    return SessionManager(**kw)


def _session(sid: str = "s-1"):
    return types.SimpleNamespace(
        id=sid,
        last_used=time.monotonic(),
        ttl_seconds=300,
        touch=lambda: None,
    )


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def test_is_target_closed_matches_class_name_and_message():
    assert _is_target_closed(FakeTargetClosed("whatever"))
    assert _is_target_closed(
        RuntimeError("Browser.new_context: Target page, context or browser has been closed")
    )
    assert not _is_target_closed(TimeoutError("did not finish"))


def test_browser_alive_is_false_without_a_browser():
    assert _manager().browser_alive() is False


def test_browser_alive_follows_is_connected():
    mgr = _manager()
    mgr._browser = FakeBrowser(connected=True)
    assert mgr.browser_alive() is True
    mgr._browser.connected = False
    assert mgr.browser_alive() is False


# ---------------------------------------------------------------------------
# Relaunch
# ---------------------------------------------------------------------------


def _fake_playwright_module(created: list):
    """A stand-in ``playwright.async_api`` whose launch() returns a browser."""

    class _Chromium:
        async def launch(self, headless=True, args=None):
            browser = FakeBrowser(connected=True)
            created.append(browser)
            return browser

    class _Playwright:
        chromium = _Chromium()

        async def stop(self):
            return None

    class _Starter:
        async def start(self):
            return _Playwright()

    module = types.ModuleType("playwright.async_api")

    def async_playwright():
        return _Starter()

    module.async_playwright = async_playwright
    return module


async def test_ensure_browser_relaunches_a_dead_browser(monkeypatch):
    created: list[FakeBrowser] = []
    monkeypatch.setitem(sys.modules, "playwright.async_api", _fake_playwright_module(created))

    mgr = _manager()
    dead = FakeBrowser(connected=False)
    mgr._browser = dead
    mgr._sessions["s-1"] = _session("s-1")

    browser = await mgr.ensure_browser()

    assert browser is not dead
    assert browser.is_connected()
    assert dead.closed, "the dead browser must be released"
    assert mgr._sessions == {}, "a dead browser takes its sessions with it"


async def test_ensure_browser_reuses_a_live_browser(monkeypatch):
    created: list[FakeBrowser] = []
    monkeypatch.setitem(sys.modules, "playwright.async_api", _fake_playwright_module(created))

    mgr = _manager()
    live = FakeBrowser(connected=True)
    mgr._browser = live

    assert await mgr.ensure_browser() is live
    assert created == []


# ---------------------------------------------------------------------------
# Verbs after a crash
# ---------------------------------------------------------------------------


def test_a_session_of_a_dead_browser_is_reported_as_session_not_found():
    mgr = _manager()
    mgr._browser = FakeBrowser(connected=False)
    mgr._sessions["s-1"] = _session("s-1")

    with pytest.raises(WorkerError) as excinfo:
        mgr.get("s-1")

    assert excinfo.value.code == "session_not_found"
    assert mgr._sessions == {}


async def test_create_translates_a_closed_browser_into_browser_crashed():
    mgr = _manager()
    broken = FakeBrowser(connected=True, fail_context=True)
    mgr._browser = broken

    with pytest.raises(WorkerError) as excinfo:
        await mgr.create("tenant-1", "chat-1")

    assert excinfo.value.code == "browser_crashed"
    assert excinfo.value.status == 503
    assert "browser_navigate" in excinfo.value.message
    assert mgr._browser is None, "the dead browser must not stay cached"
    assert mgr._sessions == {}


async def test_create_still_reports_session_not_found_for_other_errors():
    """An unrelated new_context failure is not disguised as a crash."""

    class Boom(FakeBrowser):
        async def new_context(self, **kwargs):
            raise RuntimeError("something else entirely")

    mgr = _manager()
    mgr._browser = Boom(connected=True)

    with pytest.raises(RuntimeError):
        await mgr.create("tenant-1", "chat-1")


# ---------------------------------------------------------------------------
# Image contract — the fonts the crash was caused by
# ---------------------------------------------------------------------------


def test_worker_image_installs_fontconfig_and_fonts():
    """The Dockerfile must keep the packages the crashed renderer needed."""
    from pathlib import Path

    dockerfile = (
        Path(__file__).resolve().parents[1] / "Dockerfile"
    ).read_text(encoding="utf-8")
    for package in ("fontconfig", "fonts-liberation", "fonts-dejavu-core"):
        assert package in dockerfile, f"{package} missing from the worker image"
    # Chromium must live outside /root/.cache: the production compose runs the
    # container with read_only: true and a tmpfs over that path.
    assert "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright" in dockerfile
