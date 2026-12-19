# =============================================================================
# PH Agent Hub — GitHub App installation tokens (Issue #770)
# =============================================================================
# A GitHub organisation can refuse fine-grained personal access tokens while a
# GitHub App installation still works, with a bot identity and permissions
# scoped to the installation.  This module mints an installation access token
# from the App's private key and caches it in Redis until shortly before it
# expires.
#
# Configuration lives on the ``github`` Tool row's config (per tenant):
#   * ``github_app_id``              — the App id (integer, as a string)
#   * ``github_app_installation_id`` — the installation id
#   * ``github_app_private_key``     — the PEM private key, encrypted with
#                                      ``core.encryption.encrypt`` (plaintext is
#                                      accepted, like the PAT handling)
#
# The token is never returned to a model: only the tools in
# ``tools/github.py`` use it, and ``get_repo_access`` reports the *source*
# ("app"), never the value.
# =============================================================================

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx
from jose import jwt as jose_jwt

from ..core.redis import get_redis

logger = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0

#: Cache key prefix; the installation id is appended.
TOKEN_CACHE_PREFIX = "github:app_token:"

#: Mint the token this many seconds before the cached one expires.
_EXPIRY_SKEW_SECONDS = 300

#: In-process fallback cache, used when Redis is unavailable.
_MEMORY_CACHE: dict[str, dict[str, Any]] = {}


def _decrypt(value: str) -> str:
    """Decrypt an encrypted config value, tolerating plaintext."""
    from ..core.encryption import decrypt

    if not value:
        return ""
    try:
        return decrypt(value)
    except Exception:
        return value


def app_credentials(config: dict | None) -> dict[str, str]:
    """Return the App settings from a github Tool config, or an empty dict."""
    cfg = config or {}
    app_id = str(cfg.get("github_app_id", "") or "").strip()
    installation_id = str(cfg.get("github_app_installation_id", "") or "").strip()
    private_key = _decrypt(str(cfg.get("github_app_private_key", "") or "")).strip()
    if not (app_id and installation_id and private_key):
        return {}
    return {
        "app_id": app_id,
        "installation_id": installation_id,
        "private_key": private_key,
    }


def app_configured(config: dict | None) -> bool:
    """True when a GitHub App is configured on the tool (all three keys)."""
    return bool(app_credentials(config))


def _build_jwt(app_id: str, private_key: str) -> str:
    """Sign the short-lived RS256 App JWT GitHub requires for token minting."""
    now = int(time.time())
    return jose_jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": app_id},
        private_key,
        algorithm="RS256",
    )


def _cache_key(installation_id: str) -> str:
    return f"{TOKEN_CACHE_PREFIX}{installation_id}"


async def _cache_get(installation_id: str) -> dict[str, Any] | None:
    key = _cache_key(installation_id)
    try:
        raw = await (await get_redis()).get(key)
        if raw:
            entry = json.loads(raw)
            if isinstance(entry, dict) and entry.get("token"):
                return entry
    except Exception:  # noqa: BLE001 — cache is best effort
        logger.debug("GitHub App token cache read failed", exc_info=True)
    entry = _MEMORY_CACHE.get(key)
    if entry and float(entry.get("expires_at_epoch", 0)) > time.time() + _EXPIRY_SKEW_SECONDS:
        return entry
    return None


async def _cache_put(installation_id: str, token: str, expires_at_epoch: float) -> None:
    key = _cache_key(installation_id)
    entry = {
        "token": token,
        "installation_id": installation_id,
        "expires_at_epoch": expires_at_epoch,
    }
    ttl = int(expires_at_epoch - time.time() - _EXPIRY_SKEW_SECONDS)
    ttl = max(ttl, 60)
    try:
        await (await get_redis()).setex(key, ttl, json.dumps(entry))
    except Exception:  # noqa: BLE001 — cache is best effort
        logger.debug("GitHub App token cache write failed", exc_info=True)
    _MEMORY_CACHE[key] = entry


def clear_token_cache(installation_id: str | None = None) -> None:
    """Drop the in-process cache entry (tests and forced refresh)."""
    if installation_id is None:
        _MEMORY_CACHE.clear()
        return
    _MEMORY_CACHE.pop(_cache_key(installation_id), None)


async def installation_token(config: dict | None) -> dict[str, Any]:
    """Return an installation access token for the configured GitHub App.

    Returns ``{"token", "installation_id", "expires_at_epoch"}`` on success,
    or ``{"error", "error_kind"}`` when the App is not configured or the
    exchange with GitHub failed.  A cached token costs no JWT exchange.
    """
    creds = app_credentials(config)
    if not creds:
        return {
            "error": "No GitHub App is configured on this tool "
            "(github_app_id, github_app_installation_id and "
            "github_app_private_key are all required).",
            "error_kind": "github_app_not_configured",
        }

    installation_id = creds["installation_id"]
    cached = await _cache_get(installation_id)
    if cached:
        return {
            "token": cached["token"],
            "installation_id": installation_id,
            "expires_at_epoch": cached.get("expires_at_epoch", 0.0),
        }

    try:
        app_jwt = _build_jwt(creds["app_id"], creds["private_key"])
    except Exception as exc:  # noqa: BLE001 — bad key / bad app id
        logger.warning("GitHub App JWT could not be signed: %s", exc)
        return {
            "error": f"The GitHub App private key could not sign a JWT: {exc}",
            "error_kind": "github_app_credentials_invalid",
        }

    api_base = str((config or {}).get("api_base", "") or "").strip() or GITHUB_API_BASE
    url = f"{api_base.rstrip('/')}/app/installations/{installation_id}/access_tokens"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {app_jwt}",
        "User-Agent": "ph-agent-hub/1.0",
    }
    timeout = float((config or {}).get("timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, headers=headers)
    except httpx.TimeoutException:
        return {
            "error": "The GitHub App token request timed out.",
            "error_kind": "timeout",
        }
    except Exception as exc:  # noqa: BLE001 — transport failure
        return {
            "error": f"The GitHub App token request failed: {exc}",
            "error_kind": "network_unreachable",
        }

    status = int(getattr(response, "status_code", 0) or 0)
    if status == 401:
        return {
            "error": "GitHub rejected the GitHub App credentials (HTTP 401). "
            "Check the app id and the private key.",
            "error_kind": "github_app_credentials_invalid",
        }
    if status == 404:
        return {
            "error": f"GitHub App installation {installation_id} was not found "
            "(HTTP 404). Install the App on the repository owner, or check "
            "github_app_installation_id.",
            "error_kind": "github_app_not_installed",
        }
    if status >= 400:
        body = ""
        try:
            data = response.json()
            if isinstance(data, dict):
                body = str(data.get("message", "") or "")
        except Exception:  # noqa: BLE001
            body = (getattr(response, "text", "") or "")[:200]
        return {
            "error": f"GitHub App token request failed (HTTP {status}): {body}",
            "error_kind": "github_app_credentials_invalid",
        }

    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        data = {}
    token = str((data or {}).get("token", "") or "") if isinstance(data, dict) else ""
    if not token:
        return {
            "error": "GitHub returned no installation token.",
            "error_kind": "github_app_credentials_invalid",
        }
    expires_at = str((data or {}).get("expires_at", "") or "")
    expires_at_epoch = time.time() + 3600.0
    if expires_at:
        try:
            from datetime import datetime, timezone

            parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            expires_at_epoch = parsed.timestamp()
        except Exception:  # noqa: BLE001 — fall back to an hour
            expires_at_epoch = time.time() + 3600.0
    await _cache_put(installation_id, token, expires_at_epoch)
    return {
        "token": token,
        "installation_id": installation_id,
        "expires_at_epoch": expires_at_epoch,
    }
