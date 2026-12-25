# =============================================================================
# PH Agent Hub — URL safety (Issue #783)
# =============================================================================
# One place that decides "may the browser/client fetch this URL?".
#
# Two layers, because they catch different things:
#
#   * ``is_safe_url`` / ``host_is_blocked`` — pure syntax: scheme allowlist,
#     blocked hostnames and a literal IPv4/IPv6 range check.  No DNS, so it
#     is safe to call from a synchronous validation path (and from tests).
#   * ``assert_safe_url`` — the same plus a real DNS resolution: every
#     address the name resolves to must be public.  This is the guard the
#     browser worker's request router uses, so a name that resolves to
#     127.0.0.1 (``nip.io``-style names, DNS rebinding) is refused too.
#
# The browser worker keeps a copy of this logic in ``browser_worker/app/``
# (the worker is a separate image and must not import backend code) — keep
# the two in sync.
# =============================================================================

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Iterable
from urllib.parse import urlparse

ALLOWED_SCHEMES: frozenset = frozenset({"http", "https"})

#: Hostnames that are never a valid public destination.  Service names from
#: the compose project are included so a typo cannot pivot into the stack.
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

#: Suffixes that are always internal, whatever the label in front of them.
BLOCKED_SUFFIXES: tuple = (".localhost", ".internal", ".local")


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True when *ip* is not a routable public address."""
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
    """Return True when *hostname* must not be fetched.

    Pure syntax: blocked names, blocked suffixes, or a literal IP in a
    private / loopback / link-local / reserved / multicast range (including
    IPv4-mapped IPv6 like ``::ffff:127.0.0.1``).  A DNS name that is not on
    a blocklist is allowed here — resolving it is :func:`resolve_and_check`'s
    job.
    """
    host = (hostname or "").strip().lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return True
    if host in BLOCKED_HOSTNAMES:
        return True
    if host.endswith(BLOCKED_SUFFIXES):
        return True
    # Strip an IPv6 zone id ("fe80::1%eth0") before parsing.
    host = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _ip_is_blocked(ip)


def is_safe_url(url: str) -> bool:
    """Return True when *url* passes the syntactic check (no DNS)."""
    parsed = urlparse(url or "")
    if parsed.scheme not in ALLOWED_SCHEMES:
        return False
    return not host_is_blocked(parsed.hostname or "")


async def resolve_and_check(hostname: str) -> tuple[bool, str]:
    """Resolve *hostname* and reject it when any address is non-public.

    Returns ``(ok, reason)``.  A name that does not resolve is refused: an
    unfetchable URL is reported by the caller as such and never retried
    with the guard relaxed.
    """
    host = (hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, "no host in the URL"
    if host_is_blocked(host):
        return False, f"host '{host}' is blocked"

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return True, ""
    except ValueError:
        pass

    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, None, proto=socket.IPPROTO_TCP
        )
    except OSError as exc:
        return False, f"host '{host}' does not resolve ({exc})"
    if not infos:
        return False, f"host '{host}' does not resolve"

    for info in infos:
        raw = info[4][0]
        try:
            ip = ipaddress.ip_address(str(raw).split("%", 1)[0])
        except ValueError:
            return False, f"host '{host}' resolved to an unparseable address"
        if _ip_is_blocked(ip):
            return False, f"host '{host}' resolves to a blocked address"
    return True, ""


async def assert_safe_url(url: str) -> tuple[bool, str]:
    """Full check for *url*: scheme, blocked names, and DNS resolution."""
    parsed = urlparse(url or "")
    if parsed.scheme not in ALLOWED_SCHEMES:
        return False, f"scheme '{parsed.scheme or '(none)'}' is not allowed"
    return await resolve_and_check(parsed.hostname or "")


def host_matches_allowlist(hostname: str, allowed_domains: Iterable[str] | None) -> bool:
    """Return True when *hostname* is inside the optional domain allowlist.

    An empty/absent allowlist means "any public host".  Each entry is a host
    or a suffix (``example.com`` matches ``example.com`` and
    ``www.example.com``); a leading ``*.`` is accepted and ignored.
    """
    entries = [str(e).strip().lower() for e in (allowed_domains or []) if str(e).strip()]
    if not entries:
        return True
    host = (hostname or "").strip().lower().rstrip(".")
    for entry in entries:
        domain = entry.lstrip("*.").rstrip(".")
        if not domain:
            continue
        if host == domain or host.endswith("." + domain):
            return True
    return False
