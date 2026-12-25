"""Egress guard for the browser worker (Issue #783).

Mirror of ``backend/src/tools/_url_safety.py`` — the worker is a separate
image and must not import backend code, so the rules are duplicated here.
Keep the two files in sync.

``origin_allowed_now`` is the synchronous check used before an explicit
navigation; ``origin_allowed`` adds a cached DNS resolution and is what the
``context.route`` handler calls for EVERY request the browser makes
(redirects, subresources, ``fetch()`` from page JS).  A request that fails
is aborted, never continued.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urlparse

ALLOWED_SCHEMES: frozenset = frozenset({"http", "https"})

BLOCKED_HOSTNAMES: frozenset = frozenset({
    "localhost",
    "backend",
    "frontend",
    "mariadb",
    "redis",
    "minio",
    "nginx",
    "browser-worker",
    "host.docker.internal",
    "gateway.docker.internal",
})

BLOCKED_SUFFIXES: tuple = (".localhost", ".internal", ".local")

_DNS_TTL_SECONDS = 60.0
#: host -> (checked_at, ok, reason)
_dns_cache: dict[str, tuple[float, bool, str]] = {}


def _ip_is_blocked(ip) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
        or getattr(ip, "is_site_local", False)
    )


def host_is_blocked(hostname: str) -> bool:
    """True when *hostname* is a blocked name or a non-public literal IP."""
    host = (hostname or "").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return True
    if host in BLOCKED_HOSTNAMES:
        return True
    if host.endswith(BLOCKED_SUFFIXES):
        return True
    host = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _ip_is_blocked(ip)


def origin_allowed_now(url: str) -> tuple[bool, str]:
    """Syntactic check: scheme allowlist + blocked host names (no DNS)."""
    parsed = urlparse(url or "")
    if parsed.scheme not in ALLOWED_SCHEMES:
        return False, f"scheme '{parsed.scheme or '(none)'}' is not allowed"
    host = parsed.hostname or ""
    if host_is_blocked(host):
        return False, f"host '{host}' is blocked"
    return True, ""


async def origin_allowed(url: str) -> tuple[bool, str]:
    """Full check: syntax + DNS.  Every resolved address must be public."""
    ok, reason = origin_allowed_now(url)
    if not ok:
        return False, reason

    host = (urlparse(url or "").hostname or "").strip().lower().rstrip(".")
    now = time.monotonic()
    cached = _dns_cache.get(host)
    if cached is not None and now - cached[0] < _DNS_TTL_SECONDS:
        return cached[1], cached[2]

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        _dns_cache[host] = (now, True, "")
        return True, ""
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, None, proto=socket.IPPROTO_TCP
        )
    except OSError as exc:
        result = (False, f"host '{host}' does not resolve ({exc})")
        _dns_cache[host] = (now, result[0], result[1])
        return result

    if not infos:
        result = (False, f"host '{host}' does not resolve")
        _dns_cache[host] = (now, False, result[1])
        return result

    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            result = (False, f"host '{host}' resolved to an unparseable address")
            _dns_cache[host] = (now, False, result[1])
            return result
        if _ip_is_blocked(ip):
            result = (False, f"host '{host}' resolves to a blocked address")
            _dns_cache[host] = (now, False, result[1])
            return result

    _dns_cache[host] = (now, True, "")
    return True, ""


def clear_dns_cache() -> None:
    """Drop cached DNS verdicts (tests, and the reaper can call it)."""
    _dns_cache.clear()
