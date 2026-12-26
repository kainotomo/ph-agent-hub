# =============================================================================
# PH Agent Hub — Browser worker settings tests (Issue #801)
# =============================================================================
# The documented BROWSER_SESSION_TTL_SECONDS / BROWSER_SNAPSHOT_MAX_CHARS names
# are what a deployment writes into `infrastructure/env` (passed to the
# container by `env_file: ./env`).  They must win over the suffix-less
# SESSION_TTL_SECONDS / SNAPSHOT_MAX_CHARS the image ENV and (before #801) the
# compose interpolation block set, and the suffix-less names stay accepted as a
# fallback.  Nothing here launches Chromium: create_app() only constructs the
# SessionManager and Playwright is imported lazily on first use.
# =============================================================================

from __future__ import annotations

import logging

import pytest

from app.main import _env_int, create_app

ENV_NAMES = (
    "BROWSER_SESSION_TTL_SECONDS",
    "SESSION_TTL_SECONDS",
    "BROWSER_SNAPSHOT_MAX_CHARS",
    "SNAPSHOT_MAX_CHARS",
    "MAX_SESSIONS",
    "REAP_INTERVAL_SECONDS",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Keep the host environment from leaking into these assertions."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _manager(monkeypatch, **env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return create_app(token="test-token").state.manager


def test_documented_name_wins_over_legacy(_clean_env):
    _clean_env.setenv("BROWSER_SESSION_TTL_SECONDS", "900")
    _clean_env.setenv("SESSION_TTL_SECONDS", "300")
    assert (
        _env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS") == 900
    )


def test_legacy_name_is_the_fallback(_clean_env):
    _clean_env.setenv("SESSION_TTL_SECONDS", "600")
    assert (
        _env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS") == 600
    )


def test_default_when_neither_is_set(_clean_env):
    assert _env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS") == 300


def test_blank_value_is_skipped(_clean_env):
    _clean_env.setenv("BROWSER_SESSION_TTL_SECONDS", "   ")
    _clean_env.setenv("SESSION_TTL_SECONDS", "600")
    assert (
        _env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS") == 600
    )


def test_non_integer_is_skipped(_clean_env, caplog):
    _clean_env.setenv("BROWSER_SESSION_TTL_SECONDS", "abc")
    _clean_env.setenv("SESSION_TTL_SECONDS", "600")
    with caplog.at_level(logging.WARNING):
        value = _env_int("BROWSER_SESSION_TTL_SECONDS", 300, "SESSION_TTL_SECONDS")
    assert value == 600
    assert "BROWSER_SESSION_TTL_SECONDS" in caplog.text
    assert "not an integer" in caplog.text


def test_non_integer_everywhere_falls_back_to_default(_clean_env, caplog):
    _clean_env.setenv("BROWSER_SNAPSHOT_MAX_CHARS", "abc")
    _clean_env.setenv("SNAPSHOT_MAX_CHARS", "also-bad")
    with caplog.at_level(logging.WARNING):
        value = _env_int(
            "BROWSER_SNAPSHOT_MAX_CHARS", 8000, "SNAPSHOT_MAX_CHARS"
        )
    assert value == 8000


def test_create_app_prefers_the_documented_names(_clean_env):
    """Issue #801 regression: the compose block pinned the literal defaults."""
    manager = _manager(
        _clean_env,
        BROWSER_SESSION_TTL_SECONDS="900",
        BROWSER_SNAPSHOT_MAX_CHARS="4000",
        SESSION_TTL_SECONDS="300",
        SNAPSHOT_MAX_CHARS="8000",
    )
    assert manager.ttl_seconds == 900
    assert manager.snapshot_max_chars == 4000
    assert manager.max_sessions == 8
    assert manager.reap_interval_seconds == 30.0


def test_create_app_accepts_the_legacy_names(_clean_env):
    manager = _manager(
        _clean_env,
        SESSION_TTL_SECONDS="450",
        SNAPSHOT_MAX_CHARS="2000",
    )
    assert manager.ttl_seconds == 450
    assert manager.snapshot_max_chars == 2000


def test_create_app_logs_the_effective_settings(_clean_env, caplog):
    with caplog.at_level(logging.INFO):
        _manager(
            _clean_env,
            BROWSER_SESSION_TTL_SECONDS="900",
            BROWSER_SNAPSHOT_MAX_CHARS="4000",
        )
    assert "browser worker settings: ttl=900" in caplog.text
    assert "snapshot_max_chars=4000" in caplog.text
