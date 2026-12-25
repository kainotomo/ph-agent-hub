# =============================================================================
# PH Agent Hub — URL safety unit tests (Issue #783)
# =============================================================================
"""Tests for ``src.tools._url_safety``.

No network: DNS is replaced with a fake ``socket.getaddrinfo``.
"""

import socket
from unittest.mock import AsyncMock, patch

import pytest

from src.tools._url_safety import (
    assert_safe_url,
    host_is_blocked,
    host_matches_allowlist,
    is_safe_url,
    resolve_and_check,
)


def _fake_getaddrinfo(address: str):
    """Build a getaddrinfo replacement that resolves everything to *address*."""

    def _fake(host, port, *args, **kwargs):
        if isinstance(address, (list, tuple)):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 0)) for a in address]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    return _fake


# ---------------------------------------------------------------------------
# Syntactic checks (no DNS)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://example.com/path?q=1",
        "https://sub.example.co.uk:8443/x",
    ],
)
def test_public_urls_are_allowed(url):
    assert is_safe_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>x</h1>",
        "ftp://example.com/f",
        "chrome://settings",
        "",
        "not a url",
    ],
)
def test_non_http_schemes_are_rejected(url):
    assert not is_safe_url(url)


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "10.0.0.5",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "[::ffff:127.0.0.1]",
        "::ffff:10.0.0.1",
        "fe80::1",
        "host.docker.internal",
        "gateway.docker.internal",
        "mariadb",
        "redis",
        "minio",
        "backend",
        "browser-worker",
        "dbserver.internal",
        "app.local",
        "x.localhost",
        "",
    ],
)
def test_blocked_hosts(host):
    assert host_is_blocked(host)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080",
        "http://127.0.0.1",
        "http://192.168.1.1",
        "http://10.0.0.5",
        "http://172.16.0.1",
        "http://169.254.1.1",
        "http://host.docker.internal",
        "http://redis:6379",
    ],
)
def test_private_urls_are_rejected(url):
    assert not is_safe_url(url)


def test_public_literal_ip_is_allowed():
    assert is_safe_url("https://8.8.8.8/resolve")
    assert not host_is_blocked("1.1.1.1")


# ---------------------------------------------------------------------------
# DNS-aware checks
# ---------------------------------------------------------------------------

async def test_resolved_public_host_is_allowed():
    with patch("socket.getaddrinfo", _fake_getaddrinfo("93.184.216.34")):
        ok, reason = await resolve_and_check("example.com")
    assert ok, reason


async def test_name_resolving_to_loopback_is_refused():
    with patch("socket.getaddrinfo", _fake_getaddrinfo("127.0.0.1")):
        ok, reason = await resolve_and_check("evil.example.com")
    assert not ok
    assert "blocked" in reason


async def test_name_resolving_to_private_range_is_refused():
    with patch("socket.getaddrinfo", _fake_getaddrinfo("10.1.2.3")):
        ok, _ = await resolve_and_check("internal.example.com")
    assert not ok


async def test_one_bad_address_refuses_the_name():
    with patch("socket.getaddrinfo", _fake_getaddrinfo(["93.184.216.34", "127.0.0.1"])):
        ok, _ = await resolve_and_check("mixed.example.com")
    assert not ok


async def test_unresolvable_host_is_refused():
    def _boom(host, port, *a, **kw):
        raise socket.gaierror(-2, "Name or service not known")

    with patch("socket.getaddrinfo", _boom):
        ok, reason = await resolve_and_check("nope.example.com")
    assert not ok
    assert "does not resolve" in reason


async def test_blocked_host_is_refused_without_dns():
    mocked = AsyncMock(side_effect=AssertionError("DNS must not be consulted"))
    with patch("socket.getaddrinfo", mocked):
        ok, _ = await resolve_and_check("localhost")
    assert not ok


async def test_assert_safe_url_rejects_bad_scheme():
    ok, reason = await assert_safe_url("file:///etc/passwd")
    assert not ok
    assert "scheme" in reason


async def test_assert_safe_url_accepts_public_page():
    with patch("socket.getaddrinfo", _fake_getaddrinfo("93.184.216.34")):
        ok, reason = await assert_safe_url("https://example.com/page")
    assert ok, reason


# ---------------------------------------------------------------------------
# Domain allowlist
# ---------------------------------------------------------------------------

def test_empty_allowlist_allows_everything():
    assert host_matches_allowlist("anything.example.org", None)
    assert host_matches_allowlist("anything.example.org", [])
    assert host_matches_allowlist("anything.example.org", ["", "  "])


def test_allowlist_matches_host_and_subdomains():
    allowed = ["example.com", "*.docs.python.org"]
    assert host_matches_allowlist("example.com", allowed)
    assert host_matches_allowlist("www.example.com", allowed)
    assert host_matches_allowlist("docs.python.org", allowed)
    assert host_matches_allowlist("a.docs.python.org", allowed)


def test_allowlist_rejects_other_hosts():
    allowed = ["example.com"]
    assert not host_matches_allowlist("evil.com", allowed)
    # Suffix confusion: "notexample.com" must not match "example.com".
    assert not host_matches_allowlist("notexample.com", allowed)
    assert not host_matches_allowlist("example.com.evil.com", allowed)
