"""Egress guard tests for the browser worker (Issue #783).

No browser and no real DNS: ``socket.getaddrinfo`` is monkeypatched.
"""

from __future__ import annotations

import socket

import pytest

from app import guard


@pytest.fixture(autouse=True)
def _clean_cache():
    guard.clear_dns_cache()
    yield
    guard.clear_dns_cache()


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080",
        "http://127.0.0.1",
        "http://[::1]/",
        "http://0.0.0.0/",
        "http://10.0.0.5",
        "http://172.16.0.1",
        "http://192.168.1.1",
        "http://169.254.169.254/latest/meta-data/",
        "http://backend:8000/api",
        "http://mariadb:3306",
        "http://redis:6379",
        "http://minio:9000",
        "http://browser-worker:8100/healthz",
        "http://host.docker.internal",
        "http://api.internal/",
        "http://printer.local/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_blocked_origins(url):
    ok, reason = guard.origin_allowed_now(url)
    assert not ok
    assert reason


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "view-source:http://example.com",
        "data:text/html,hi",
        "",
    ],
)
def test_blocked_schemes(url):
    ok, _ = guard.origin_allowed_now(url)
    assert not ok


def test_public_url_allowed_syntactically():
    ok, reason = guard.origin_allowed_now("https://example.com/path?q=1")
    assert ok, reason


async def test_dns_resolving_to_loopback_is_blocked(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(guard.socket, "getaddrinfo", fake_getaddrinfo)
    ok, reason = await guard.origin_allowed("https://evil.example.com/")
    assert not ok
    assert "blocked address" in reason


async def test_dns_resolving_to_public_ip_is_allowed(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(guard.socket, "getaddrinfo", fake_getaddrinfo)
    ok, reason = await guard.origin_allowed("https://example.com/")
    assert ok, reason


async def test_dns_verdict_is_cached(monkeypatch):
    calls = []

    def fake_getaddrinfo(host, port, *args, **kwargs):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(guard.socket, "getaddrinfo", fake_getaddrinfo)
    assert (await guard.origin_allowed("https://example.com/"))[0]
    assert (await guard.origin_allowed("https://example.com/other"))[0]
    assert len(calls) == 1


async def test_literal_public_ip_skips_dns(monkeypatch):
    def boom(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("getaddrinfo should not be called for a literal IP")

    monkeypatch.setattr(guard.socket, "getaddrinfo", boom)
    ok, reason = await guard.origin_allowed("https://93.184.216.34/")
    assert ok, reason


async def test_unresolvable_host_is_blocked(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(guard.socket, "getaddrinfo", fake_getaddrinfo)
    ok, _ = await guard.origin_allowed("https://nope.invalid/")
    assert not ok
