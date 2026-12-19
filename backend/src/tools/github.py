# =============================================================================
# PH Agent Hub — GitHub Integration Tool Factory
# =============================================================================
# Search code, list issues/PRs, read files, create issues/PRs, comment,
# manage files, merge PRs, and label issues on GitHub/GitLab repos.
# Issue #705 — read/update/close an issue, list commits, read a pull request
# and list GitHub Actions runs, so routine GitHub work never has to fall back
# to an authenticated shell inside a confined workspace.
# PAT stored encrypted in tool.config. Repo allowlist support.
#
# Dependencies: httpx (already installed)
# =============================================================================

import asyncio
import base64
import hashlib
import logging
import re
import time
from typing import Any
from urllib.parse import quote

import httpx
from agent_framework import tool

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT: float = 30.0
GITHUB_API_BASE: str = "https://api.github.com"
GITLAB_API_BASE: str = "https://gitlab.com/api/v4"
LEGACY_NOT_FOUND: str = "Resource not found. Check the repository name and path."
# Issue #770 — largest file the commit_files ``edits`` mode will read,
# patch and re-commit.  Above it the file must be replaced as a whole.
_COMMIT_EDIT_MAX_BYTES: int = 5 * 1024 * 1024
FALLBACK_NOTE: str = (
    "Run these commands where you have git/gh credentials; the agent workspace "
    "has neither network egress nor GitHub credentials."
)

_REF_404_RE = re.compile(
    r"(?i)(no commit found for (the )?(ref|sha)|branch not found|"
    r"reference does not exist|tree not found|no such ref|could not find ref)"
)
_REPO_404_RE = re.compile(r"(?i)(repository not found|not found.*repository)")

# Issue #770 — set when a configured GitHub App could not mint a token.
# ``_github_request`` reports this instead of a bare ``no_credentials`` so
# the model learns the real reason (bad key, app not installed, ...).  It
# is cleared at the start of every token resolution.
_TOKEN_FAILURE: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_token(tool_config: dict) -> str:
    """Resolve and decrypt the access token from config."""
    from ..core.encryption import decrypt

    token = tool_config.get("token", "") or tool_config.get("access_token", "")
    if not token:
        return ""

    try:
        return decrypt(token)
    except Exception:
        # Assume it's already plaintext
        return token


def _check_repo_allowed(repo: str, allowed_repos: list[str] | None) -> bool:
    """Check if a repo is in the allowlist. Empty list means all allowed."""
    if not allowed_repos:
        return True

    repo_lower = repo.lower()
    for pattern in allowed_repos:
        pattern_lower = pattern.lower().strip()
        if pattern_lower == "*" or pattern_lower == "*/*":
            return True
        if pattern_lower.endswith("/*"):
            org = pattern_lower[:-2]
            if repo_lower.startswith(org + "/"):
                return True
        if repo_lower == pattern_lower:
            return True

    return False


def _b64decode_strict(text: str) -> bytes | None:
    """Decode base64 strictly, or return ``None`` when it is not base64.

    ``validate=True`` rejects any character outside the base64 alphabet, so a
    payload that was mangled on the wire cannot pass for valid content
    (Issue #770).
    """
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except Exception:
        return None


def _git_blob_sha(data: bytes) -> str:
    """Return the git object id (sha1) of a blob holding *data*.

    git hashes a blob as ``sha1("blob <len>\\0" + data)`` and GitHub's Git
    Data API reports the same id, so comparing the id GitHub returns with the
    id computed from the bytes we sent proves the storage round-trip did not
    alter the content (Issue #770).
    """
    header = b"blob %d\x00" % len(data)
    return hashlib.sha1(header + data).hexdigest()


class _EditError(ValueError):
    """A literal edit could not be applied (Issue #770).

    ``kind`` is the stable ``error_kind`` the tool result carries:
    ``edit_conflict`` (the anchor was not found) or ``edit_ambiguous`` (the
    anchor occurs more than once and ``replace_all`` was false).
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def _apply_text_edits(text: str, edits: list[dict[str, Any]]) -> tuple[str, int]:
    """Apply literal string edits to *text* in order.

    Returns ``(new_text, replacements)``.  ``replace_all=False`` requires the
    anchor to occur exactly once; ``replace_all=True`` replaces every
    occurrence and requires at least one.  No newline normalisation is done:
    the strings must match the file byte for byte (Issue #770).
    """
    current = text
    total = 0
    for index, edit in enumerate(edits):
        old = edit["old_string"]
        new = edit["new_string"]
        found = current.count(old)
        if edit.get("replace_all"):
            if found == 0:
                raise _EditError(
                    "edit_conflict",
                    f"edits[{index}].old_string was not found",
                )
            current = current.replace(old, new)
            total += found
        else:
            if found == 0:
                raise _EditError(
                    "edit_conflict",
                    f"edits[{index}].old_string was not found",
                )
            if found > 1:
                raise _EditError(
                    "edit_ambiguous",
                    f"edits[{index}].old_string occurs {found} times — "
                    "add surrounding context or pass replace_all=true",
                )
            current = current.replace(old, new, 1)
            total += 1
    return current, total


def _err(
    kind: str,
    message: str,
    *,
    http_status: int | None = None,
    api_message: str = "",
    request_id: str = "",
    extra: dict | None = None,
) -> dict:
    """Build a structured, model-readable error result.

    ``error`` stays present for every existing caller/test; ``error_kind`` is
    the stable machine-readable distinction the agent can act on.
    """
    result: dict[str, Any] = {"error": message, "error_kind": kind}
    if http_status is not None:
        result["http_status"] = http_status
    if api_message:
        result["api_message"] = api_message[:500]
    if request_id:
        result["request_id"] = request_id
    if extra:
        for key, value in extra.items():
            if value is not None:
                result[key] = value
    return result


def _header(response: Any, name: str, default: str = "") -> str:
    """Case-insensitive response-header read that tolerates dict mocks."""
    headers = getattr(response, "headers", None)
    if not headers:
        return default
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value is None:
        try:
            value = headers.get(name.lower())
        except Exception:
            value = None
    return str(value) if value is not None else default


def _parse_scopes(value: str) -> list[str]:
    return [scope.strip() for scope in value.split(",") if scope.strip()]


def _parse_link(value: str) -> tuple[bool, str]:
    """Return ``(has_more, next_url)`` from a GitHub ``Link`` header."""
    next_url = ""
    has_more = False
    for match in re.finditer(r'<([^>]+)>\s*;\s*rel="([^"]+)"', value or ""):
        url, rel = match.group(1), match.group(2)
        if rel == "next":
            has_more = True
            next_url = url
    return has_more, next_url


def _response_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _api_message(response: Any) -> str:
    body = _response_json(response)
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, str) and message:
            return message
    try:
        return (getattr(response, "text", "") or "")[:300]
    except Exception:
        return ""


def _fallback_commands(
    repo: str,
    *,
    branch: str = "",
    base: str = "",
    tag: str = "",
    default_branch: str = "",
) -> list[str]:
    """Exact commands a user can run outside the agent to finish the flow."""
    br = (branch or "").strip() or "<branch>"
    bs = (base or "").strip() or (default_branch or "").strip() or "main"
    tg = (tag or "").strip() or "<tag>"
    return [
        f"git push -u origin {br}",
        f"gh pr create --repo {repo} --head {br} --base {bs} --fill",
        f"gh pr merge <PR-number> --repo {repo} --merge",
        f'git tag -a {tg} -m "{tg}" && git push origin {tg}',
        f"gh release create {tg} --repo {repo} --title {tg} --generate-notes",
    ]


def _with_fallback(
    result: dict,
    repo: str,
    *,
    branch: str = "",
    base: str = "",
    tag: str = "",
    default_branch: str = "",
) -> dict:
    if "error" in result and not result.get("fallback_commands"):
        result["fallback_commands"] = _fallback_commands(
            repo, branch=branch, base=base, tag=tag, default_branch=default_branch
        )
        result.setdefault("fallback_note", FALLBACK_NOTE)
    return result


def _error_from_response(response: Any, kind: str = "api_error") -> dict:
    status = getattr(response, "status_code", 0)
    return _err(kind, _api_message(response) or f"GitHub API returned HTTP {status}", http_status=status)


async def _github_request(
    endpoint: str,
    token: str,
    method: str = "GET",
    json_data: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    api_base: str = GITHUB_API_BASE,
    *,
    repo: str | None = None,
    ref: str | None = None,
    resource: str | None = None,
    _probe: bool = False,
) -> dict:
    """Make an authenticated request to the GitHub API.

    Failure results carry a stable ``error_kind`` (see ``_err``).  Callers
    pass ``repo``/``ref``/``resource`` so a 404 can be attributed truthfully:
    a missing branch is ``ref_not_found``, not “repository not found”.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ph-agent-hub/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    url = f"{api_base.rstrip('/')}{endpoint}"

    if not token and _TOKEN_FAILURE:
        return _err(
            str(_TOKEN_FAILURE.get("code") or "no_credentials"),
            str(
                _TOKEN_FAILURE.get("message")
                or "No GitHub credentials are available for this tool."
            ),
        )

    if not token and method.upper() != "GET":
        return _err(
            "no_credentials",
            "No GitHub token is configured for this tool (no connected account "
            "and no tenant token). Writes cannot be delivered.",
        )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if method == "GET":
                response = await client.get(url, headers=headers)
            elif method == "POST":
                response = await client.post(url, headers=headers, json=json_data)
            elif method == "PUT":
                response = await client.put(url, headers=headers, json=json_data)
            elif method == "PATCH":
                response = await client.patch(url, headers=headers, json=json_data)
            elif method == "DELETE":
                response = await client.delete(url, headers=headers)
            else:
                return {"error": f"Unsupported HTTP method: {method}"}

            # Check rate limit
            remaining = _header(response, "X-RateLimit-Remaining", "unknown")
            request_id = _header(response, "X-GitHub-Request-Id")
            status = int(getattr(response, "status_code", 0) or 0)

            if status == 401:
                return _err(
                    "invalid_credentials",
                    "Authentication failed. Check your access token.",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status == 403:
                if "rate limit" in (getattr(response, "text", "") or "").lower():
                    return _err(
                        "rate_limited",
                        "Rate limit exceeded. Please wait before making more requests.",
                        http_status=status,
                        api_message=_api_message(response),
                        request_id=request_id,
                        extra={"rate_limit_remaining": "0"},
                    )
                accepted = _header(response, "X-Accepted-OAuth-Scopes")
                actual = _header(response, "X-OAuth-Scopes")
                scope_note = ""
                if accepted:
                    scope_note = f" Required scopes: {accepted}."
                if actual:
                    scope_note += f" Token scopes: {actual}."
                return _err(
                    "insufficient_permissions",
                    "Access forbidden: the token authenticated but is not allowed "
                    f"to perform this action ({(getattr(response, 'text', '') or '')[:300]})."
                    f"{scope_note} This is a permissions problem, not a missing "
                    "branch or repository.",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status == 404:
                if not _probe:
                    return await _not_found_result(
                        response,
                        token,
                        timeout=timeout,
                        api_base=api_base,
                        repo=repo,
                        ref=ref,
                        resource=resource,
                        request_id=request_id,
                        remaining=remaining,
                    )
                return _err(
                    "not_found",
                    LEGACY_NOT_FOUND,
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status == 405:
                return _err(
                    "not_mergeable",
                    "GitHub refused the request (HTTP 405): "
                    f"{_api_message(response) or LEGACY_NOT_FOUND}",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status == 409:
                return _err(
                    "conflict",
                    "GitHub reported a conflict (HTTP 409): "
                    f"{_api_message(response) or LEGACY_NOT_FOUND}",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status == 422:
                details = ""
                try:
                    body = _response_json(response)
                    if isinstance(body, dict):
                        errors = body.get("errors", [])
                        if errors:
                            detail_msgs = []
                            for err in errors:
                                code = err.get("code", "")
                                field = err.get("field", "")
                                msg = err.get("message", "")
                                parts = [p for p in [field, code, msg] if p]
                                if parts:
                                    detail_msgs.append(": ".join(parts))
                            if detail_msgs:
                                details = " — " + "; ".join(detail_msgs)
                        if not details:
                            details = body.get("message", "")
                except Exception:
                    pass
                api_message = _api_message(response)
                if not details and api_message:
                    details = f" — {api_message}"
                return _err(
                    "validation_failed",
                    f"GitHub API rejected the request (HTTP 422){details}",
                    http_status=status,
                    api_message=api_message,
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status >= 500:
                return _err(
                    "upstream_error",
                    f"GitHub API returned HTTP {status}: "
                    f"{_api_message(response) or 'upstream error'}",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )
            if status >= 400:
                return _err(
                    "api_error",
                    f"GitHub API returned HTTP {status}: "
                    f"{_api_message(response) or 'request failed'}",
                    http_status=status,
                    api_message=_api_message(response),
                    request_id=request_id,
                    extra={"rate_limit_remaining": remaining},
                )

            response.raise_for_status()
            data = _response_json(response)

            # Add rate limit info to response
            if isinstance(data, dict):
                data["_rate_limit_remaining"] = remaining
            result: dict[str, Any] = {
                "data": data,
                "rate_limit_remaining": remaining,
            }
            if request_id:
                result["request_id"] = request_id
            raw_scopes = _header(response, "X-OAuth-Scopes")
            if raw_scopes:
                result["oauth_scopes"] = _parse_scopes(raw_scopes)
            accepted = _header(response, "X-Accepted-OAuth-Scopes")
            if accepted:
                result["accepted_oauth_scopes"] = _parse_scopes(accepted)
            has_more, next_url = _parse_link(_header(response, "Link"))
            if has_more:
                result["has_more"] = True
                if next_url:
                    result["next_url"] = next_url
            return result

    except httpx.TimeoutException:
        return _err(
            "timeout",
            "GitHub API request timed out. This is a network failure, not a "
            "missing repository or branch.",
        )
    except httpx.ConnectError as exc:
        return _err(
            "network_unreachable",
            f"Could not connect to GitHub API at {api_base}: {str(exc)[:300]}. "
            "This is an egress/network failure; no credential or branch was checked.",
        )
    except httpx.NetworkError as exc:
        return _err(
            "network_unreachable",
            f"Network error talking to GitHub API at {api_base}: {str(exc)[:300]}. "
            "This is an egress/network failure; no credential or branch was checked.",
        )
    except Exception as exc:
        logger.error("GitHub API request failed: %s", exc)
        return _err("api_error", f"GitHub API request failed: {str(exc)}")


async def _probe_github_status(
    endpoint: str,
    token: str,
    *,
    timeout: float,
    api_base: str,
) -> tuple[int | None, str]:
    """Best-effort GET used only to disambiguate an ambiguous 404."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ph-agent-hub/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{api_base.rstrip('/')}{endpoint}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, headers=headers)
            return int(response.status_code), _api_message(response)
    except httpx.TimeoutException:
        return None, "timeout"
    except httpx.NetworkError as exc:
        return None, f"network: {str(exc)[:200]}"
    except Exception as exc:
        return None, f"error: {str(exc)[:200]}"


async def _not_found_result(
    response: Any,
    token: str,
    *,
    timeout: float,
    api_base: str,
    repo: str | None,
    ref: str | None,
    resource: str | None,
    request_id: str,
    remaining: str,
) -> dict:
    """Classify a GitHub 404 as repo/ref/path instead of a generic guess."""
    status = int(getattr(response, "status_code", 404) or 404)
    api_message = _api_message(response)
    extra = {"rate_limit_remaining": remaining}

    def _reply(kind: str, message: str) -> dict:
        return _err(
            kind,
            message,
            http_status=status,
            api_message=api_message,
            request_id=request_id,
            extra=extra,
        )

    if resource == "repository" or api_message and _REPO_404_RE.search(api_message):
        return _reply(
            "repo_not_found_or_no_access",
            f"{LEGACY_NOT_FOUND} Repository '{repo or 'unknown'}' was not found "
            "or the configured token cannot access it"
            + (f" (GitHub: {api_message})." if api_message else "."),
        )
    if api_message and _REF_404_RE.search(api_message):
        target = f"Branch/ref '{ref}'" if ref else "The requested branch/ref"
        where = f" in '{repo}'" if repo else ""
        return _reply(
            "ref_not_found",
            f"{target} does not exist{where} (GitHub: {api_message}). It may "
            "not have been pushed yet. This is not a repository-name or "
            "credential error.",
        )

    # A generic "Not Found" from a ref-aware endpoint is ambiguous. Probe the
    # repository (and then the ref/commit) so the answer names the real cause.
    if repo and ref and resource in (
        "file", "branch", "tag", "ref", "contents", "commit",
    ):
        probe_status, probe_msg = await _probe_github_status(
            f"/repos/{repo}", token, timeout=timeout, api_base=api_base
        )
        if probe_status is None:
            kind = "timeout" if probe_msg == "timeout" else "network_unreachable"
            return _reply(kind, f"GitHub probe failed: {probe_msg}")
        if probe_status == 404:
            return _reply(
                "repo_not_found_or_no_access",
                f"{LEGACY_NOT_FOUND} Repository '{repo}' was not found or the "
                "configured token cannot access it.",
            )
        if probe_status == 401:
            return _reply("invalid_credentials", "Authentication failed. Check your access token.")
        if probe_status == 200:
            ref_status, ref_msg = await _probe_github_status(
                f"/repos/{repo}/commits/{quote(ref, safe='')}",
                token,
                timeout=timeout,
                api_base=api_base,
            )
            if ref_status is None:
                kind = "timeout" if ref_msg == "timeout" else "network_unreachable"
                return _reply(kind, f"GitHub ref probe failed: {ref_msg}")
            if ref_status == 404:
                return _reply(
                    "ref_not_found",
                    f"Branch/ref '{ref}' does not exist in '{repo}' (GitHub: "
                    f"{ref_msg or 'Not Found'}). It may not have been pushed yet. "
                    "This is not a repository-name or credential error.",
                )
            if ref_status == 200 and resource in ("file", "contents"):
                return _reply(
                    "path_not_found",
                    f"Path was not found in '{repo}' on ref '{ref}'. The ref "
                    "exists; the file path is wrong.",
                )
            if ref_status == 200:
                return _reply(
                    "not_found",
                    f"{LEGACY_NOT_FOUND} The ref '{ref}' exists, but the requested "
                    "resource was not found.",
                )
            return _reply(
                "not_found",
                f"{LEGACY_NOT_FOUND} Ref probe returned HTTP {ref_status}"
                + (f": {ref_msg}" if ref_msg else "."),
            )
        return _reply(
            "not_found",
            f"{LEGACY_NOT_FOUND} Repository probe returned HTTP {probe_status}"
            + (f": {probe_msg}" if probe_msg else "."),
        )

    message = LEGACY_NOT_FOUND
    if repo:
        message += f" Repository: '{repo}'."
    if ref:
        message += f" Ref: '{ref}'."
    if api_message and api_message.lower() != "not found":
        message += f" GitHub said: {api_message}."
    return _reply("not_found", message)


async def _gitlab_request(
    endpoint: str,
    token: str,
    method: str = "GET",
    json_data: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    api_base: str = GITLAB_API_BASE,
) -> dict:
    """Make an authenticated request to the GitLab API."""
    headers = {"User-Agent": "ph-agent-hub/1.0"}
    if token:
        headers["PRIVATE-TOKEN"] = token

    url = f"{api_base.rstrip('/')}{endpoint}"

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if method == "GET":
                response = await client.get(url, headers=headers)
            elif method == "POST":
                response = await client.post(url, headers=headers, json=json_data)
            elif method == "PUT":
                response = await client.put(url, headers=headers, json=json_data)
            else:
                return {"error": f"Unsupported HTTP method: {method}"}
            if response.status_code == 401:
                return {"error": "Authentication failed. Check your access token."}
            elif response.status_code == 404:
                return {"error": "Resource not found. Check the repository path."}
            response.raise_for_status()
            return {"data": response.json()}
    except httpx.TimeoutException:
        return {"error": "GitLab API request timed out"}
    except Exception as exc:
        logger.error("GitLab API request failed: %s", exc)
        return {"error": f"GitLab API request failed: {str(exc)}"}


# ---------------------------------------------------------------------------
# Tool factory
# ---------------------------------------------------------------------------


def build_github_tools(
    tool_config: dict | None = None,
    user_credentials: list | None = None,
) -> list:
    """Return a list of MAF @tool-decorated async functions for GitHub/GitLab.

    Args:
        tool_config: ``Tool.config`` JSON dict.  May include:
            - ``provider`` (str): "github" (default) or "gitlab"
            - ``token`` (str): Personal Access Token (encrypted or plaintext)
            - ``api_base`` (str): Custom API base URL (for self-hosted instances)
            - ``allowed_repos`` (list[str]): Repo allowlist patterns
            - ``timeout`` (float): Request timeout in seconds (default 30)
            - ``github_app_id`` / ``github_app_installation_id`` /
              ``github_app_private_key``: GitHub App installation-token
              credentials (Issue #770).  When all three are set the App token
              is used below the per-user credential and above ``token`` (a
              failing App is a hard error, never a silent PAT fallback).
        user_credentials: Optional list of ``UserToolCredential`` ORM
            instances. Per-user tokens take precedence over the tenant-level
            ``tool_config`` token (Issue #434).

    Returns:
        A list of callables ready to pass to ``Agent(tools=...)``.
    """
    config = tool_config or {}
    provider: str = config.get("provider", "github").lower()
    token: str = _resolve_token(config)
    api_base: str = config.get("api_base", "")
    allowed_repos: list[str] = config.get("allowed_repos", [])
    timeout: float = float(config.get("timeout", DEFAULT_TIMEOUT))

    if not api_base:
        api_base = GITHUB_API_BASE if provider == "github" else GITLAB_API_BASE

    is_gitlab = provider == "gitlab"

    # ------------------------------------------------------------------
    # Per-user token resolution (Phase 1: user creds, Phase 2: tenant config)
    # ------------------------------------------------------------------
    async def _resolve_token_and_source() -> tuple[str, str]:
        """Return ``(source, token)`` where source is user/app/tenant/none.

        Order (Issue #770): a connected per-user credential, then a configured
        GitHub App installation token, then the tenant PAT.  An App that is
        configured but fails to mint is recorded in ``_TOKEN_FAILURE`` and no
        fallback is attempted — the org usually blocks the PAT, so silently
        using it would hide the real problem.
        """
        global _TOKEN_FAILURE
        _TOKEN_FAILURE = None
        if user_credentials:
            import json as _json

            for cred in user_credentials:
                if cred.status != "active":
                    continue
                raw = cred.credentials
                if not raw:
                    continue
                try:
                    parsed = _json.loads(raw) if isinstance(raw, str) else raw
                except Exception:
                    continue
                access_token = parsed.get("access_token", "").strip()
                if access_token:
                    return "user", access_token

        if not is_gitlab:
            from ..services import github_app

            if github_app.app_configured(config):
                app_result = await github_app.installation_token(config)
                if "error" in app_result:
                    _TOKEN_FAILURE = {
                        "code": app_result.get(
                            "error_kind", "github_app_credentials_invalid"
                        ),
                        "message": app_result.get("error", ""),
                    }
                    return "app", ""
                return "app", str(app_result.get("token", "") or "")

        # Fall back to tenant-level token (already resolved above)
        if token:
            return "tenant", token
        return "none", ""

    async def _resolve_github_token() -> str:
        """Return the effective token from user credential, App or tenant PAT."""
        return (await _resolve_token_and_source())[1]

    def _delivery_error(
        kind: str,
        message: str,
        *,
        repo: str,
        branch: str = "",
        base: str = "",
        tag: str = "",
        default_branch: str = "",
        **kwargs: Any,
    ) -> dict:
        result = _err(kind, message, **kwargs)
        return _with_fallback(
            result,
            repo,
            branch=branch,
            base=base,
            tag=tag,
            default_branch=default_branch,
        )

    # ------------------------------------------------------------------
    @tool
    async def search_code(query: str, repo: str) -> dict:
        """Search for code in a GitHub/GitLab repository.

        Args:
            query: The search query (e.g., "function calculate_total").
            repo: Repository in "owner/name" format (e.g., "facebook/react").

        Returns:
            A dict with:
            - ``total_count``: total number of matching results
            - ``items``: list of matching code items (path, sha, url, text_matches)
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if search failed
        """
        if not query or not query.strip():
            return {"error": "No search query provided"}
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            # GitLab search
            encoded_query = quote(query)
            encoded_repo = quote(repo.replace("/", "%2F"))
            result = await _gitlab_request(
                f"/projects/{encoded_repo}/search?scope=blobs&search={encoded_query}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
            )
        else:
            # GitHub code search
            encoded_query = quote(f"{query} repo:{repo}")
            result = await _github_request(
                f"/search/code?q={encoded_query}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
            )

        if "error" in result:
            return result

        data = result.get("data", {})
        items = data.get("items", [])

        # Simplify items for the agent
        simplified = []
        for item in items[:20]:  # Limit results
            simplified.append({
                "path": item.get("path", ""),
                "name": item.get("name", ""),
                "repository": item.get("repository", {}).get("full_name", repo) if not is_gitlab else repo,
                "html_url": item.get("html_url", ""),
                "score": item.get("score", item.get("_ranking", None)),
            })

        return {
            "total_count": data.get("total_count", len(simplified)),
            "items": simplified,
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def list_issues(repo: str, state: str = "open", per_page: int = 10) -> dict:
        """List issues in a GitHub/GitLab repository.

        Args:
            repo: Repository in "owner/name" format.
            state: Issue state — "open", "closed", or "all".
            per_page: Number of issues to return (max 100).

        Returns:
            A dict with:
            - ``total``: total number of issues (approximate)
            - ``issues``: list of issue dicts (number, title, state, url, labels)
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        per_page = min(max(per_page, 1), 100)

        if is_gitlab:
            encoded_repo = quote(repo.replace("/", "%2F"))
            result = await _gitlab_request(
                f"/projects/{encoded_repo}/issues?state={state}&per_page={per_page}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
            )
        else:
            result = await _github_request(
                f"/repos/{repo}/issues?state={state}&per_page={per_page}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
                repo=repo,
                resource="issue",
            )

        if "error" in result:
            return result

        data = result.get("data", [])
        if isinstance(data, dict):
            data = [data]

        issues = []
        for item in data:
            issues.append({
                "number": item.get("number", item.get("iid", "")),
                "title": item.get("title", ""),
                "state": item.get("state", ""),
                "html_url": item.get("html_url", item.get("web_url", "")),
                "labels": [
                    lbl.get("name", lbl) if isinstance(lbl, dict) else lbl
                    for lbl in item.get("labels", [])
                ],
                "created_at": item.get("created_at", ""),
                "updated_at": item.get("updated_at", ""),
                "author": (
                    item.get("user", {}).get("login", "")
                    if isinstance(item.get("user"), dict)
                    else item.get("author", {}).get("username", "")
                ),
            })

        payload = {
            "total": len(issues),
            "count": len(issues),
            "issues": issues,
            "state": state,
            "per_page": per_page,
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }
        if result.get("has_more"):
            payload["has_more"] = True
        if not issues:
            payload["note"] = (
                f"GitHub returned no issues for state='{state}' on this page. "
                "This is the API answer for this filter at this moment, not "
                "proof that the repository has no issues."
            )
        return payload

    # ------------------------------------------------------------------
    @tool
    async def get_file_content(repo: str, path: str, ref: str = "main") -> dict:
        """Read the content of a file from a GitHub/GitLab repository.

        Args:
            repo: Repository in "owner/name" format.
            path: Path to the file within the repository.
            ref: Branch, tag, or commit SHA (default "main").

        Returns:
            A dict with:
            - ``path``: the file path
            - ``content``: the decoded file content (truncated if > 50KB)
            - ``size_bytes``: file size in bytes
            - ``url``: URL to the file on the web
            - ``error``: error message if failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not path or not path.strip():
            return {"error": "No file path provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            encoded_repo = quote(repo.replace("/", "%2F"))
            encoded_path = quote(path, safe="")
            encoded_ref = quote(ref, safe="")
            result = await _gitlab_request(
                f"/projects/{encoded_repo}/repository/files/{encoded_path}/raw?ref={encoded_ref}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
            )
            if "error" in result:
                return result

            content = result.get("data", "")
            if isinstance(content, dict):
                content = content.get("content", str(content))
        else:
            result = await _github_request(
                f"/repos/{repo}/contents/{path}?ref={ref}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
                repo=repo,
                ref=ref,
                resource="file",
            )
            if "error" in result:
                return result

            data = result.get("data", {})
            import base64
            content_b64 = data.get("content", "")
            content = ""
            if content_b64:
                try:
                    content = base64.b64decode(content_b64).decode("utf-8", errors="replace")
                except Exception:
                    content = "[Binary file - content not displayed]"

            size = data.get("size", len(content))
            html_url = data.get("html_url", "")

        # Truncate if too large
        max_size = 50_000
        full_size = len(content)
        truncated = full_size > max_size
        if truncated:
            content = content[:max_size] + f"\n\n... (truncated, full size: {full_size} bytes)"

        return {
            "path": path,
            "content": content,
            "size_bytes": full_size if not is_gitlab else len(content),
            "truncated": truncated,
            "url": html_url if not is_gitlab else "",
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown") if not is_gitlab else "",
        }

    # ------------------------------------------------------------------
    @tool
    async def list_pull_requests(repo: str, state: str = "open", per_page: int = 10) -> dict:
        """List pull requests (GitHub) or merge requests (GitLab) in a repository.

        Args:
            repo: Repository in "owner/name" format.
            state: PR state — "open", "closed", or "all".
            per_page: Number of PRs to return (max 100).

        Returns:
            A dict with:
            - ``total``: number of PRs returned
            - ``pull_requests``: list of PR dicts
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        per_page = min(max(per_page, 1), 100)

        if is_gitlab:
            encoded_repo = quote(repo.replace("/", "%2F"))
            result = await _gitlab_request(
                f"/projects/{encoded_repo}/merge_requests?state={state}&per_page={per_page}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
            )
        else:
            result = await _github_request(
                f"/repos/{repo}/pulls?state={state}&per_page={per_page}",
                await _resolve_github_token(),
                timeout=timeout,
                api_base=api_base,
                repo=repo,
                resource="pull_request",
            )

        if "error" in result:
            return result

        data = result.get("data", [])
        if isinstance(data, dict):
            data = [data]

        prs = []
        for item in data:
            prs.append({
                "number": item.get("number", item.get("iid", "")),
                "title": item.get("title", ""),
                "state": item.get("state", ""),
                "html_url": item.get("html_url", item.get("web_url", "")),
                "author": (
                    item.get("user", {}).get("login", "")
                    if isinstance(item.get("user"), dict)
                    else item.get("author", {}).get("username", "")
                ),
                "created_at": item.get("created_at", ""),
                "draft": item.get("draft", item.get("work_in_progress", False)),
            })

        payload = {
            "total": len(prs),
            "count": len(prs),
            "pull_requests": prs,
            "state": state,
            "per_page": per_page,
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown") if not is_gitlab else "",
        }
        if result.get("has_more"):
            payload["has_more"] = True
        if not prs:
            payload["note"] = (
                f"GitHub returned no pull requests for state='{state}' on this "
                "page. This is the API answer for this filter at this moment, "
                "not proof that the repository has no pull requests; try "
                "state='all' or re-check before concluding a PR is missing."
            )
        return payload

    # ------------------------------------------------------------------
    @tool
    async def create_issue(repo: str, title: str, body: str = "") -> dict:
        """Create a new issue in a GitHub repository.

        Note: Issue creation is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            title: Issue title.
            body: Issue body/description (Markdown supported).

        Returns:
            A dict with:
            - ``number``: the new issue number
            - ``title``: issue title
            - ``html_url``: URL to the created issue
            - ``error``: error message if creation failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not title or not title.strip():
            return {"error": "No issue title provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Issue creation via GitLab is not yet supported"}

        result = await _github_request(
            f"/repos/{repo}/issues",
            await _resolve_github_token(),
            method="POST",
            json_data={"title": title, "body": body},
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="issue",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        return {
            "number": data.get("number", ""),
            "title": data.get("title", title),
            "html_url": data.get("html_url", ""),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def create_pull_request(repo: str, title: str, head: str, base: str, body: str = "", draft: bool = False) -> dict:
        """Create a pull request in a GitHub repository.

        Note: Pull request creation is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            title: Pull request title.
            head: The name of the branch where your changes are implemented.
            base: The name of the branch you want the changes pulled into.
            body: Pull request body/description (Markdown supported).
            draft: Whether to create the pull request as a draft (default False).

        Returns:
            A dict with:
            - ``number``: the new pull request number
            - ``title``: PR title
            - ``html_url``: URL to the created PR
            - ``state``: PR state (e.g., "open")
            - ``draft``: whether the PR is a draft
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if creation failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not title or not title.strip():
            return {"error": "No pull request title provided"}
        if not head or not head.strip():
            return {"error": "No head branch provided"}
        if not base or not base.strip():
            return {"error": "No base branch provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Pull request creation via GitLab is not yet supported"}

        payload: dict[str, Any] = {
            "title": title,
            "head": head,
            "base": base,
            "draft": draft,
        }
        if body:
            payload["body"] = body

        result = await _github_request(
            f"/repos/{repo}/pulls",
            await _resolve_github_token(),
            method="POST",
            json_data=payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="pull_request",
        )

        if "error" in result:
            lowered = (result.get("error", "") + " " + result.get("api_message", "")).lower()
            if "no commits between" in lowered:
                return _delivery_error(
                    "no_commits_between",
                    "No commits between base and head: the head branch is "
                    "missing or has no new commits. Push it first with "
                    "create_branch/commit_files.",
                    repo=repo,
                    branch=head,
                    base=base,
                )
            return _with_fallback(result, repo, branch=head, base=base)

        data = result.get("data", {})
        return {
            "number": data.get("number", ""),
            "title": data.get("title", title),
            "html_url": data.get("html_url", ""),
            "state": data.get("state", ""),
            "draft": data.get("draft", draft),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def comment_on_issue(repo: str, issue_number: int, body: str) -> dict:
        """Add a comment to an issue or pull request in a GitHub repository.

        Note: Commenting is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            issue_number: The issue or pull request number.
            body: The comment text (Markdown supported).

        Returns:
            A dict with:
            - ``id``: the comment ID
            - ``html_url``: URL to the created comment
            - ``body``: the comment body
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if creation failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(issue_number, int) or issue_number < 1:
            return {"error": "Invalid issue number"}
        if not body or not body.strip():
            return {"error": "No comment body provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Commenting via GitLab is not yet supported"}

        result = await _github_request(
            f"/repos/{repo}/issues/{issue_number}/comments",
            await _resolve_github_token(),
            method="POST",
            json_data={"body": body},
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="issue",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        return {
            "id": data.get("id", ""),
            "html_url": data.get("html_url", ""),
            "body": data.get("body", body),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def create_or_update_file(repo: str, path: str, message: str, content: str, branch: str = "main", sha: str | None = None) -> dict:
        """Create or update a single file in a GitHub repository.

        If ``sha`` is provided, the file will be updated. If ``sha`` is omitted,
        the file will be created (fails if the file already exists with a
        helpful error message asking you to provide the SHA).

        Note: File creation/update is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            path: Path to the file within the repository.
            message: Commit message describing the change.
            content: The file content (plain text — will be base64-encoded).
            branch: Branch to commit to (default "main").
            sha: The blob SHA of the existing file. Required for updates.
                  Omit when creating a new file.

        Returns:
            A dict with:
            - ``path``: the file path
            - ``html_url``: URL to the file on the web
            - ``commit_sha``: SHA of the created commit
            - ``action``: "created" or "updated"
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not path or not path.strip():
            return {"error": "No file path provided"}
        if not message or not message.strip():
            return {"error": "No commit message provided"}
        if not content:
            return {"error": "No file content provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "File creation/update via GitLab is not yet supported"}

        import base64
        encoded_content = base64.b64encode(content.encode("utf-8")).decode("utf-8")

        payload: dict[str, Any] = {
            "message": message,
            "content": encoded_content,
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha

        result = await _github_request(
            f"/repos/{repo}/contents/{path}",
            await _resolve_github_token(),
            method="PUT",
            json_data=payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            ref=branch,
            resource="file",
        )

        if "error" in result:
            return _with_fallback(result, repo, branch=branch)

        data = result.get("data", {})
        # GitHub returns 201 for creates and 200 for updates
        action = data.get("commit", {}).get("sha", "") if data else ""
        return {
            "path": data.get("content", {}).get("path", path),
            "html_url": data.get("content", {}).get("html_url", ""),
            "commit_sha": data.get("commit", {}).get("sha", ""),
            "action": sha and "updated" or "created",
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def merge_pull_request(repo: str, pull_number: int, merge_method: str = "merge", commit_title: str = "", commit_message: str = "") -> dict:
        """Merge a pull request in a GitHub repository.

        Note: PR merging is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            pull_number: The pull request number to merge.
            merge_method: Merge method — "merge", "squash", or "rebase"
                          (default "merge").
            commit_title: Optional custom title for the merge commit.
            commit_message: Optional custom message for the merge commit.

        Returns:
            A dict with:
            - ``merged``: whether the merge was successful (bool)
            - ``message``: status message from the API
            - ``sha``: SHA of the merge commit (if merged)
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if merge failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(pull_number, int) or pull_number < 1:
            return {"error": "Invalid pull request number"}
        if merge_method not in ("merge", "squash", "rebase"):
            return {"error": f"Invalid merge method '{merge_method}'. Choose 'merge', 'squash', or 'rebase'."}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Pull request merging via GitLab is not yet supported"}

        payload: dict[str, Any] = {
            "merge_method": merge_method,
        }
        if commit_title:
            payload["commit_title"] = commit_title
        if commit_message:
            payload["commit_message"] = commit_message

        result = await _github_request(
            f"/repos/{repo}/pulls/{pull_number}/merge",
            await _resolve_github_token(),
            method="PUT",
            json_data=payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="pull_request",
        )

        if "error" in result:
            return _with_fallback(result, repo)

        data = result.get("data", {})
        return {
            "merged": data.get("merged", False),
            "message": data.get("message", ""),
            "sha": data.get("sha", ""),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def add_issue_labels(
        repo: str,
        issue_number: int,
        labels: list[str] | None = None,
        remove: list[str] | None = None,
        replace: bool = False,
    ) -> dict:
        """Add, remove or replace labels on an issue or pull request.

        ``labels`` is **additive** by default: the names are added to the
        labels the issue already has.  Pass ``replace=True`` to make
        ``labels`` the complete label list instead (any label not named is
        removed).  ``remove`` deletes those label names and leaves the rest
        alone.  A name in ``remove`` that is not on the issue is reported in
        ``removed_missing`` and is not an error.

        Note: Label management is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            issue_number: The issue or pull request number.
            labels: Label names to add — or, with ``replace=True``, the
                    complete list of labels the issue should have.  Omit when
                    only removing.
            remove: Label names to remove from the issue.  Omit when only
                    adding.
            replace: When True, ``labels`` replaces every existing label.

        Returns:
            A dict with:
            - ``issue_number``: the issue/PR number
            - ``labels``: the final list of label names on the issue
            - ``added``: the names this call added
            - ``removed``: the names this call removed
            - ``removed_missing``: names asked to be removed that were absent
            - ``replaced``: True when the call replaced the whole label list
            - ``html_url``: URL to the issue
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(issue_number, int) or issue_number < 1:
            return {"error": "Invalid issue number"}
        if is_gitlab:
            return {"error": "Label management via GitLab is not yet supported"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        def _names(value: Any, field: str) -> tuple[list[str], str]:
            if value is None:
                return [], ""
            if not isinstance(value, list):
                return [], f"'{field}' must be a list of label names"
            cleaned: list[str] = []
            for name in value:
                if not isinstance(name, str) or not name.strip():
                    return [], f"'{field}' must contain non-empty label names"
                cleaned.append(name.strip())
            return cleaned, ""

        add_names, problem = _names(labels, "labels")
        if problem:
            return {"error": problem}
        remove_names, problem = _names(remove, "remove")
        if problem:
            return {"error": problem}
        if not add_names and not remove_names:
            return {
                "error": "No labels provided. Pass 'labels' to add, 'remove' "
                         "to remove, or both."
            }

        token_value = await _resolve_github_token()
        rate = "unknown"

        if add_names:
            result = await _github_request(
                f"/repos/{repo}/issues/{issue_number}/labels",
                token_value,
                method="PUT" if replace else "POST",
                json_data={"labels": add_names},
                timeout=timeout,
                api_base=api_base,
                repo=repo,
                resource="issue",
            )
            if "error" in result:
                return result
            rate = result.get("rate_limit_remaining", rate)

        removed: list[str] = []
        removed_missing: list[str] = []
        for name in remove_names:
            result = await _github_request(
                f"/repos/{repo}/issues/{issue_number}/labels/{quote(name, safe='')}",
                token_value,
                method="DELETE",
                timeout=timeout,
                api_base=api_base,
                repo=repo,
                resource="issue",
            )
            if "error" in result:
                if result.get("http_status") == 404:
                    removed_missing.append(name)
                    continue
                return result
            removed.append(name)
            rate = result.get("rate_limit_remaining", rate)

        final_result = await _github_request(
            f"/repos/{repo}/issues/{issue_number}/labels?per_page=100",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="issue",
        )
        if "error" in final_result:
            return final_result
        data = final_result.get("data", [])
        if isinstance(data, dict):
            data = [data]

        final_labels = [
            lbl.get("name", lbl) if isinstance(lbl, dict) else lbl
            for lbl in (data or [])
        ]

        return {
            "issue_number": issue_number,
            "labels": final_labels,
            "added": add_names,
            "removed": removed,
            "removed_missing": removed_missing,
            "replaced": bool(add_names and replace),
            "html_url": f"{api_base.rstrip('/')}/repos/{repo}/issues/{issue_number}",
            "rate_limit_remaining": final_result.get("rate_limit_remaining", rate),
        }

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    @tool
    async def get_issue(repo: str, issue_number: int) -> dict:
        """Read a single issue (or pull request) from a GitHub repository.

        Note: Single-issue reads are currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            issue_number: The issue or pull request number.

        Returns:
            A dict with:
            - ``number``: the issue number
            - ``title``: the issue title
            - ``state``: "open" or "closed"
            - ``state_reason``: why it was closed ("completed", "not_planned", ...)
            - ``body``: the description (Markdown)
            - ``labels``: list of label names
            - ``user``: login of the author
            - ``comments``: number of comments
            - ``html_url``: URL to the issue
            - ``created_at``, ``updated_at``, ``closed_at``: timestamps
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if the read failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(issue_number, int) or issue_number < 1:
            return {"error": "Invalid issue number"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Single-issue reads via GitLab are not yet supported"}

        result = await _github_request(
            f"/repos/{repo}/issues/{issue_number}",
            await _resolve_github_token(),
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="issue",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        if not isinstance(data, dict):
            data = {}
        user = data.get("user")
        return {
            "number": data.get("number", issue_number),
            "title": data.get("title", ""),
            "state": data.get("state", ""),
            "state_reason": data.get("state_reason"),
            "body": data.get("body") or "",
            "labels": [
                lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)
                for lbl in (data.get("labels") or [])
            ],
            "user": user.get("login", "") if isinstance(user, dict) else "",
            "comments": data.get("comments", 0),
            "html_url": data.get("html_url", ""),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "closed_at": data.get("closed_at"),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def update_issue(
        repo: str,
        issue_number: int,
        state: str = "",
        title: str = "",
        body: str = "",
        labels: list[str] | None = None,
    ) -> dict:
        """Update an issue: its state, title, body or labels.

        Use ``state="closed"`` to close an issue and ``state="open"`` to reopen
        it.  Only the arguments you pass are sent; every other field is left
        unchanged.  To replace the labels, pass the complete list you want.

        Note: Issue updates are currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            issue_number: The issue or pull request number.
            state: Optional new state - "open" or "closed".
            title: Optional new title.
            body: Optional new description (Markdown).
            labels: Optional complete list of label names to set.

        Returns:
            A dict with:
            - ``number``: the issue number
            - ``title``: the resulting title
            - ``state``: the resulting state ("open"/"closed")
            - ``state_reason``: why it was closed, when the API reports it
            - ``labels``: the resulting label names
            - ``html_url``: URL to the issue
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if the update failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(issue_number, int) or issue_number < 1:
            return {"error": "Invalid issue number"}
        cleaned_state = (state or "").strip().lower()
        if cleaned_state and cleaned_state not in ("open", "closed"):
            return {"error": "Invalid issue state: use 'open' or 'closed'"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        payload: dict[str, Any] = {}
        if cleaned_state:
            payload["state"] = cleaned_state
        if title and title.strip():
            payload["title"] = title
        if body and body.strip():
            payload["body"] = body
        if isinstance(labels, list) and labels:
            payload["labels"] = labels
        if not payload:
            return {"error": "Nothing to update: pass state, title, body or labels."}

        if is_gitlab:
            return {"error": "Issue updates via GitLab are not yet supported"}

        result = await _github_request(
            f"/repos/{repo}/issues/{issue_number}",
            await _resolve_github_token(),
            method="PATCH",
            json_data=payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="issue",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        if not isinstance(data, dict):
            data = {}
        return {
            "number": data.get("number", issue_number),
            "title": data.get("title", ""),
            "state": data.get("state", cleaned_state),
            "state_reason": data.get("state_reason"),
            "labels": [
                lbl.get("name", "") if isinstance(lbl, dict) else str(lbl)
                for lbl in (data.get("labels") or [])
            ],
            "html_url": data.get("html_url", ""),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def list_commits(repo: str, branch: str = "", per_page: int = 10) -> dict:
        """List recent commits on a branch of a GitHub repository.

        Note: Commit listing is currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            branch: Branch or ref to list (default: the default branch).
            per_page: How many commits to return (1-100, default 10).

        Returns:
            A dict with:
            - ``commits``: list of commits, each with ``sha``, ``message``
              (first line only), ``author``, ``date`` and ``html_url``
            - ``count``: number of commits returned
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if the listing failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}
        if not isinstance(per_page, int) or per_page < 1:
            per_page = 10
        per_page = min(per_page, 100)

        if is_gitlab:
            return {"error": "Commit listing via GitLab is not yet supported"}

        endpoint = f"/repos/{repo}/commits?per_page={per_page}"
        if branch and branch.strip():
            endpoint += f"&sha={quote(branch.strip(), safe='')}"

        result = await _github_request(
            endpoint,
            await _resolve_github_token(),
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            ref=branch.strip() if branch and branch.strip() else None,
            resource="ref" if branch and branch.strip() else "commit",
        )

        if "error" in result:
            return result

        data = result.get("data", [])
        if isinstance(data, dict):
            data = [data]
        commits = []
        for item in data or []:
            if not isinstance(item, dict):
                continue
            commit = item.get("commit") or {}
            author = commit.get("author") or {}
            gh_author = item.get("author") if isinstance(item.get("author"), dict) else {}
            commits.append({
                "sha": item.get("sha", ""),
                "message": (commit.get("message") or "").split("\n", 1)[0],
                "author": gh_author.get("login") or author.get("name", ""),
                "date": author.get("date"),
                "html_url": item.get("html_url", ""),
            })

        return {
            "commits": commits,
            "count": len(commits),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def get_pull_request(repo: str, pull_number: int) -> dict:
        """Read one pull request from a GitHub repository.

        Note: Single-pull-request reads are currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            pull_number: The pull request number.

        Returns:
            A dict with:
            - ``number``, ``title``, ``state``, ``draft``, ``merged``
            - ``mergeable``, ``mergeable_state``: whether it can merge cleanly
            - ``head``, ``base``: the branch names
            - ``additions``, ``deletions``, ``changed_files``
            - ``body``: the description (Markdown)
            - ``user``: login of the author
            - ``html_url``: URL to the pull request
            - ``created_at``, ``updated_at``, ``merged_at``: timestamps
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if the read failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not isinstance(pull_number, int) or pull_number < 1:
            return {"error": "Invalid pull request number"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}

        if is_gitlab:
            return {"error": "Single-pull-request reads via GitLab are not yet supported"}

        result = await _github_request(
            f"/repos/{repo}/pulls/{pull_number}",
            await _resolve_github_token(),
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="pull_request",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        if not isinstance(data, dict):
            data = {}
        user = data.get("user")
        head = data.get("head")
        base = data.get("base")
        return {
            "number": data.get("number", pull_number),
            "title": data.get("title", ""),
            "state": data.get("state", ""),
            "draft": bool(data.get("draft")),
            "merged": bool(data.get("merged")),
            "mergeable": data.get("mergeable"),
            "mergeable_state": data.get("mergeable_state"),
            "head": head.get("ref", "") if isinstance(head, dict) else "",
            "base": base.get("ref", "") if isinstance(base, dict) else "",
            "additions": data.get("additions", 0),
            "deletions": data.get("deletions", 0),
            "changed_files": data.get("changed_files", 0),
            "body": data.get("body") or "",
            "user": user.get("login", "") if isinstance(user, dict) else "",
            "html_url": data.get("html_url", ""),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "merged_at": data.get("merged_at"),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def list_workflow_runs(
        repo: str,
        branch: str = "",
        status: str = "",
        per_page: int = 10,
    ) -> dict:
        """List recent GitHub Actions workflow runs of a repository.

        Note: Workflow runs are currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            branch: Optional branch to filter by.
            status: Optional status to filter by (e.g. "completed",
                    "in_progress", "queued", "success", "failure").
            per_page: How many runs to return (1-100, default 10).

        Returns:
            A dict with:
            - ``total_count``: total number of runs matching the filter
            - ``runs``: list of runs, each with ``id``, ``name``,
              ``head_branch``, ``head_sha``, ``status``, ``conclusion``,
              ``event``, ``created_at`` and ``html_url``
            - ``rate_limit_remaining``: remaining API requests
            - ``error``: error message if the listing failed
        """
        if not repo or not repo.strip():
            return {"error": "No repository provided"}
        if not _check_repo_allowed(repo, allowed_repos):
            return {"error": f"Repository '{repo}' is not in the allowed list"}
        if not isinstance(per_page, int) or per_page < 1:
            per_page = 10
        per_page = min(per_page, 100)

        if is_gitlab:
            return {"error": "Workflow runs via GitLab are not yet supported"}

        endpoint = f"/repos/{repo}/actions/runs?per_page={per_page}"
        if branch and branch.strip():
            endpoint += f"&branch={quote(branch.strip(), safe='')}"
        if status and status.strip():
            endpoint += f"&status={quote(status.strip(), safe='')}"

        result = await _github_request(
            endpoint,
            await _resolve_github_token(),
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="workflow_run",
        )

        if "error" in result:
            return result

        data = result.get("data", {})
        if not isinstance(data, dict):
            data = {}
        runs = []
        for item in data.get("workflow_runs") or []:
            if not isinstance(item, dict):
                continue
            runs.append({
                "id": item.get("id"),
                "name": item.get("name", ""),
                "head_branch": item.get("head_branch", ""),
                "head_sha": item.get("head_sha", ""),
                "status": item.get("status", ""),
                "conclusion": item.get("conclusion"),
                "event": item.get("event", ""),
                "created_at": item.get("created_at"),
                "html_url": item.get("html_url", ""),
            })

        return {
            "total_count": data.get("total_count", len(runs)),
            "runs": runs,
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    # Issue #712 — delivery preflight and write verbs
    # ------------------------------------------------------------------
    _DELIVERY_CAPABILITIES = (
        "create_branch",
        "commit_files",
        "create_pull_request",
        "merge_pull_request",
        "create_tag",
        "create_release",
        # Issue #770 — deleting a merged branch is part of the same flow.
        "delete_branch",
    )

    def _normalize_ref_name(value: str, prefix: str) -> str:
        name = (value or "").strip()
        if name.startswith(prefix):
            name = name[len(prefix):]
        return name

    def _validation_error(message: str, repo: str, **kwargs: Any) -> dict:
        return _delivery_error("validation_error", message, repo=repo, **kwargs)

    async def _repo_default_branch(repo: str, token_value: str) -> tuple[str | None, dict]:
        result = await _github_request(
            f"/repos/{repo}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            resource="repository",
        )
        if "error" in result:
            return None, result
        data = result.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        return (data.get("default_branch") or "main"), result

    async def _resolve_ref_sha(
        repo: str, ref: str, token_value: str
    ) -> tuple[str | None, dict]:
        result = await _github_request(
            f"/repos/{repo}/commits/{quote(ref, safe='')}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo,
            ref=ref,
            resource="ref",
        )
        if "error" in result:
            return None, result
        data = result.get("data") or {}
        sha = data.get("sha", "") if isinstance(data, dict) else ""
        if not sha:
            return None, _err(
                "upstream_error",
                f"GitHub returned no commit SHA for ref '{ref}' in '{repo}'.",
            )
        return sha, result

    # ------------------------------------------------------------------
    @tool
    async def get_repo_access(
        repo: str,
        branch: str = "",
        base: str = "",
        tag: str = "",
    ) -> dict:
        """Check whether the hub can deliver a GitHub branch, PR, tag or release for a repository.

        Call this **once** before a GitHub delivery workflow (pushing a
        branch, opening or merging a PR, creating a tag or a release).
        It reports the effective token source, repository permissions,
        which delivery verbs the hub can perform, and exact fallback
        commands for the user when it cannot.

        If ``can_deliver`` is true, use the hub tools listed in
        ``hub_tools``. If it is false, tell the user once, plainly, which
        step cannot be completed and repeat ``fallback_commands``; do not
        retry or probe with the shell or other read tools.

        Args:
            repo: Repository in "owner/name" format.
            branch: Optional branch name to check and use in fallback commands.
            base: Optional base branch for PR fallback commands.
            tag: Optional tag name to check and use in fallback commands.

        Returns:
            A dict with ``can_deliver``, ``capabilities``, ``hub_tools``,
            ``blockers`` (each with ``code``/``message``), ``warnings``,
            ``token``, ``repository``, ``refs``, ``fallback_commands`` and
            ``fallback_note``. Never contains the token value.
        """
        repo_clean = (repo or "").strip()
        branch_clean = _normalize_ref_name(branch, "refs/heads/")
        base_clean = (base or "").strip()
        tag_clean = _normalize_ref_name(tag, "refs/tags/")
        if not repo_clean:
            return _err("validation_error", "No repository provided")

        report: dict[str, Any] = {
            "repo": repo_clean,
            "provider": "gitlab" if is_gitlab else "github",
            "can_deliver": False,
            "authenticated": False,
            "token": {"source": "none", "scopes": None, "valid": None},
            "allowlisted": _check_repo_allowed(repo_clean, allowed_repos),
            "repository": None,
            "capabilities": {key: False for key in _DELIVERY_CAPABILITIES},
            "hub_tools": {key: key for key in _DELIVERY_CAPABILITIES},
            "blockers": [],
            "warnings": [],
            "refs": {},
        }
        default_branch = ""

        def _finalize(d_branch: str = "") -> dict:
            db = d_branch or default_branch
            report["fallback_commands"] = _fallback_commands(
                repo_clean,
                branch=branch_clean,
                base=base_clean,
                tag=tag_clean,
                default_branch=db,
            )
            report["fallback_note"] = FALLBACK_NOTE
            if not report["can_deliver"]:
                reason = (
                    report["blockers"][0]["message"]
                    if report["blockers"]
                    else "the hub cannot complete delivery."
                )
                report["summary"] = (
                    f"The hub cannot complete GitHub delivery for {repo_clean}: "
                    f"{reason} Tell the user once and repeat the exact "
                    "fallback_commands; do not retry or probe further."
                )
            else:
                report["summary"] = (
                    f"GitHub delivery is available for {repo_clean} through the "
                    "hub tools in hub_tools. Do not use git push/gh in the "
                    "workspace shell."
                )
            return report

        if is_gitlab:
            report["blockers"].append({
                "code": "unsupported_provider",
                "message": "The configured GitHub tool uses provider 'gitlab'; "
                           "branch, commit, tag and release delivery verbs are GitHub-only.",
            })
            return _finalize()

        if not report["allowlisted"]:
            report["blockers"].append({
                "code": "repo_not_allowed",
                "message": f"Repository '{repo_clean}' is not in the allowed list.",
            })
            return _finalize()

        source, token_value = await _resolve_token_and_source()
        report["token"]["source"] = source
        if not token_value and _TOKEN_FAILURE:
            report["blockers"].append({
                "code": str(
                    _TOKEN_FAILURE.get("code") or "github_app_credentials_invalid"
                ),
                "message": str(
                    _TOKEN_FAILURE.get("message")
                    or "The GitHub App token could not be minted."
                ),
            })
            return _finalize()
        if not token_value:
            report["blockers"].append({
                "code": "no_token",
                "message": "No GitHub token is configured for this tool (no "
                           "connected account and no tenant token). Public reads "
                           "may work, but the hub cannot write to the repository.",
            })
            return _finalize()

        report["authenticated"] = True
        repo_result = await _github_request(
            f"/repos/{repo_clean}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            resource="repository",
        )
        if "error" in repo_result:
            kind = repo_result.get("error_kind", "api_error")
            if kind == "invalid_credentials":
                report["token"]["valid"] = False
            report["blockers"].append({
                "code": kind,
                "message": repo_result.get("error", "GitHub request failed"),
            })
            if kind in ("ref_not_found",):
                report["token"]["valid"] = None
            return _finalize()

        report["token"]["valid"] = True
        scopes = repo_result.get("oauth_scopes")
        report["token"]["scopes"] = scopes
        if source == "app":
            report["warnings"].append(
                "Using a GitHub App installation token: its permissions come "
                "from the App installation rather than OAuth scopes, so no "
                "scope check applies and scopes is null."
            )
        data = repo_result.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        default_branch = data.get("default_branch") or ""
        private = bool(data.get("private"))
        archived = bool(data.get("archived"))
        raw_perms = data.get("permissions")
        perms: dict[str, bool] = {}
        if isinstance(raw_perms, dict):
            for key in ("admin", "maintain", "push", "triage", "pull"):
                if key in raw_perms:
                    perms[key] = bool(raw_perms.get(key))
        merge_methods = {
            "merge": bool(data.get("allow_merge_commit", True)),
            "squash": bool(data.get("allow_squash_merge", True)),
            "rebase": bool(data.get("allow_rebase_merge", True)),
        }
        report["repository"] = {
            "default_branch": default_branch,
            "private": private,
            "archived": archived,
            "permissions": perms,
            "merge_methods": merge_methods,
        }

        push = bool(perms.get("push") or perms.get("admin") or perms.get("maintain"))
        if not perms:
            if isinstance(scopes, list):
                if "repo" in scopes or (not private and "public_repo" in scopes):
                    push = True
                    report["warnings"].append(
                        "GitHub did not report repository permissions; push was "
                        "inferred from the token scopes."
                    )
                else:
                    report["warnings"].append(
                        "GitHub did not report repository permissions; push "
                        "capability could not be confirmed."
                    )
            else:
                report["warnings"].append(
                    "GitHub did not report repository permissions; push "
                    "capability could not be confirmed."
                )

        blockers = report["blockers"]
        if archived:
            blockers.append({
                "code": "repository_archived",
                "message": f"Repository '{repo_clean}' is archived; GitHub "
                           "refuses writes to archived repositories.",
            })
        if (
            source != "app"
            and isinstance(scopes, list)
            and private
            and "repo" not in scopes
        ):
            blockers.append({
                "code": "token_missing_repo_scope",
                "message": "The token's scopes do not include 'repo', which a "
                           "classic token needs for a private repository.",
            })
        if not push and not archived:
            blockers.append({
                "code": "no_push_permission",
                "message": "The token can read this repository but lacks push "
                           "permission (branch, commit, PR, tag and release all "
                           "need push). Grant Contents/Pull requests/Releases "
                           "write or use a token with push access.",
            })

        can_write = push and not archived and not any(
            b["code"] in ("repository_archived", "token_missing_repo_scope")
            for b in blockers
        )
        if can_write:
            for key in _DELIVERY_CAPABILITIES:
                report["capabilities"][key] = True
        report["can_deliver"] = all(report["capabilities"].values())

        report["warnings"].append(
            "Branch protection rules or required reviews may still reject "
            "merge_pull_request, create_tag or create_release."
        )
        report["warnings"].append(
            "commit_files creates commits attributed to the token's GitHub "
            "identity, not the local git author; one call creates one commit."
        )

        if branch_clean:
            branch_result = await _github_request(
                f"/repos/{repo_clean}/git/ref/heads/{quote(branch_clean, safe='/')}",
                token_value,
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                ref=branch_clean,
                resource="branch",
            )
            if "error" in branch_result:
                if branch_result.get("http_status") == 404 or branch_result.get("error_kind") in (
                    "ref_not_found", "not_found", "repo_not_found_or_no_access",
                ):
                    report["refs"]["branch"] = {
                        "name": branch_clean,
                        "exists": False,
                        "note": "Not on the remote yet; create it with create_branch/commit_files.",
                    }
                else:
                    report["refs"]["branch"] = {"name": branch_clean, "exists": None}
                    report["warnings"].append(
                        f"Could not check branch '{branch_clean}': "
                        f"{branch_result.get('error', 'request failed')}"
                    )
            else:
                report["refs"]["branch"] = {"name": branch_clean, "exists": True}

        if tag_clean:
            tag_result = await _github_request(
                f"/repos/{repo_clean}/git/ref/tags/{quote(tag_clean, safe='/')}",
                token_value,
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                ref=tag_clean,
                resource="tag",
            )
            if "error" in tag_result:
                if tag_result.get("http_status") == 404 or tag_result.get("error_kind") in (
                    "ref_not_found", "not_found", "repo_not_found_or_no_access",
                ):
                    report["refs"]["tag"] = {
                        "name": tag_clean,
                        "exists": False,
                        "note": "Not on the remote yet; create it with create_tag or create_release(target=...).",
                    }
                else:
                    report["refs"]["tag"] = {"name": tag_clean, "exists": None}
                    report["warnings"].append(
                        f"Could not check tag '{tag_clean}': "
                        f"{tag_result.get('error', 'request failed')}"
                    )
            else:
                report["refs"]["tag"] = {"name": tag_clean, "exists": True}

        return _finalize(default_branch)

    # ------------------------------------------------------------------
    @tool
    async def create_branch(repo: str, branch: str, from_ref: str = "") -> dict:
        """Create a branch in a GitHub repository at an existing branch or commit.

        Requires push permission (check ``get_repo_access`` first). If the
        branch already exists the existing SHA is returned with
        ``created: false`` — the branch is never force-updated.

        Args:
            repo: Repository in "owner/name" format.
            branch: New branch name (with or without ``refs/heads/``).
            from_ref: Source branch, tag or commit SHA (default: the
                repository's default branch).

        Returns:
            A dict with ``branch``, ``sha``, ``created``, ``already_existed``
            (on existing branch), ``source``, ``rate_limit_remaining`` or
            ``error``/``error_kind``.
        """
        repo_clean = (repo or "").strip()
        branch_clean = _normalize_ref_name(branch, "refs/heads/")
        from_clean = (from_ref or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not branch_clean:
            return _validation_error("No branch name provided", repo_clean, branch=branch)
        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _delivery_error(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
                repo=repo_clean,
                branch=branch_clean,
            )
        if is_gitlab:
            return _delivery_error(
                "unsupported_provider",
                "Branch creation via GitLab is not yet supported",
                repo=repo_clean,
                branch=branch_clean,
            )
        token_value = (await _resolve_token_and_source())[1]
        if not token_value:
            return _delivery_error(
                "no_credentials",
                "No GitHub token is configured for this tool. The hub cannot "
                "create a branch.",
                repo=repo_clean,
                branch=branch_clean,
            )

        default_branch = ""
        source = from_clean
        if not source:
            default_branch, repo_result = await _repo_default_branch(repo_clean, token_value)
            if "error" in repo_result:
                return _with_fallback(
                    repo_result, repo_clean, branch=branch_clean, base=default_branch
                )
            source = default_branch or "main"
        source_sha, ref_result = await _resolve_ref_sha(repo_clean, source, token_value)
        if "error" in ref_result:
            if ref_result.get("error_kind") == "ref_not_found":
                ref_result["error"] = (
                    f"Source branch/ref '{source}' does not exist in '{repo_clean}'. "
                    "Check the name or omit from_ref to branch from the default branch."
                )
            return _with_fallback(
                ref_result,
                repo_clean,
                branch=branch_clean,
                base=default_branch or (source if not from_clean else ""),
            )

        create_result = await _github_request(
            f"/repos/{repo_clean}/git/refs",
            token_value,
            method="POST",
            json_data={"ref": f"refs/heads/{branch_clean}", "sha": source_sha},
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=branch_clean,
            resource="branch",
        )
        if "error" in create_result:
            lowered = (
                create_result.get("error", "")
                + " "
                + create_result.get("api_message", "")
            ).lower()
            if ("already exists" in lowered or "reference already exists" in lowered) and (
                create_result.get("http_status") == 422
            ):
                existing = await _github_request(
                    f"/repos/{repo_clean}/git/ref/heads/{quote(branch_clean, safe='/')}",
                    token_value,
                    timeout=timeout,
                    api_base=api_base,
                    repo=repo_clean,
                    ref=branch_clean,
                    resource="branch",
                )
                if "error" not in existing:
                    existing_data = existing.get("data") or {}
                    obj = existing_data.get("object") if isinstance(existing_data, dict) else {}
                    return {
                        "branch": branch_clean,
                        "sha": (obj or {}).get("sha", ""),
                        "created": False,
                        "already_existed": True,
                        "source": source,
                        "source_sha": source_sha,
                        "note": "Branch already exists; no change made.",
                        "rate_limit_remaining": existing.get("rate_limit_remaining", "unknown"),
                    }
                return _with_fallback(
                    existing, repo_clean, branch=branch_clean, base=default_branch
                )
            return _with_fallback(
                create_result, repo_clean, branch=branch_clean, base=default_branch
            )

        data = create_result.get("data") or {}
        obj = data.get("object") if isinstance(data, dict) else {}
        return {
            "branch": branch_clean,
            "sha": (obj or {}).get("sha", source_sha),
            "created": True,
            "source": source,
            "source_sha": source_sha,
            "rate_limit_remaining": create_result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def commit_files(
        repo: str,
        branch: str,
        message: str,
        files: list[dict],
        expected_head_sha: str = "",
        author_name: str = "",
        author_email: str = "",
        committer_name: str = "",
        committer_email: str = "",
    ) -> dict:
        """Create one GitHub commit that writes or deletes multiple files on a branch.

        Uses the Git Data API so the hub can deliver workspace changes with
        no shell credentials or network. The branch must already exist (see
        ``create_branch``). One call creates one commit attributed to the
        token's GitHub identity; call it again for another commit. For exact
        local commit history, signatures or authors, hand the fallback
        commands to the user instead.

        Args:
            repo: Repository in "owner/name" format.
            branch: Existing branch to commit to.
            message: Commit message.
            files: List of objects, each one of three forms:
                ``{"path": "...", "content": "..."}`` writes a file
                (``encoding`` defaults to ``utf-8``; set ``base64`` for binary
                content and ``mode`` to ``100755`` for an executable);
                ``{"path": "...", "delete": true}`` deletes a path;
                ``{"path": "...", "edits": [{"old_string": "...",
                "new_string": "...", "replace_all": false}]}`` patches an
                **existing** file without sending it: the hub reads the file
                from the branch, applies the literal edits in order and commits
                the result.  An edit anchor must occur exactly once unless
                ``replace_all`` is true (``edit_conflict`` / ``edit_ambiguous``
                otherwise); the file must be UTF-8 text of at most 5 MiB
                (``edit_not_text`` / ``edit_too_large``).  Pass
                ``expected_blob_sha`` to pin the blob being edited
                (``blob_mismatch``).  An edit that leaves the file byte
                identical is reported ``action: "unchanged"`` and writes
                nothing; when every entry is unchanged no commit is created and
                ``committed`` is false.
            expected_head_sha: Optional branch head SHA; refuse with
                ``head_mismatch`` if the branch moved.
            author_name: Optional git author name; must be passed together
                with ``author_email``.
            author_email: Optional git author email.
            committer_name: Optional git committer name; must be passed
                together with ``committer_email``.
            committer_email: Optional git committer email.

        Returns:
            A dict with ``branch``, ``commit_sha``, ``parent_sha``,
            ``files`` (path/action, and ``replacements``/``before_sha``/
            ``after_sha`` for ``edited``), ``author``, ``committer``,
            ``committed: true`` or an error with ``stage`` and
            ``ref_updated: false`` when the branch was not changed.
            ``committed: false`` with ``note`` means every entry was a no-op.

        Without an explicit author the commit is attributed to the token's
        GitHub identity; the local git identity is never inferred here, so
        pass ``author_name``/``author_email`` to keep authorship.  The commit
        date is chosen by GitHub.
        """
        repo_clean = (repo or "").strip()
        branch_clean = _normalize_ref_name(branch, "refs/heads/")
        message_clean = (message or "").strip()
        expected = (expected_head_sha or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not branch_clean:
            return _validation_error("No branch provided", repo_clean, branch=branch)
        if not message_clean:
            return _validation_error("No commit message provided", repo_clean, branch=branch_clean)

        def _identity(name: str, email: str, role: str) -> tuple[dict[str, str] | None, dict | None]:
            name_clean = (name or "").strip()
            email_clean = (email or "").strip()
            if not name_clean and not email_clean:
                return None, None
            if not name_clean or not email_clean:
                return None, _validation_error(
                    f"{role}_name and {role}_email must be provided together",
                    repo_clean,
                    branch=branch_clean,
                )
            if "@" not in email_clean:
                return None, _validation_error(
                    f"{role}_email '{email_clean}' is not an email address",
                    repo_clean,
                    branch=branch_clean,
                )
            return {"name": name_clean, "email": email_clean}, None

        author_obj, author_err = _identity(author_name, author_email, "author")
        if author_err is not None:
            return author_err
        committer_obj, committer_err = _identity(
            committer_name, committer_email, "committer"
        )
        if committer_err is not None:
            return committer_err

        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _delivery_error(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
                repo=repo_clean,
                branch=branch_clean,
            )
        if is_gitlab:
            return _delivery_error(
                "unsupported_provider",
                "File commits via GitLab are not yet supported",
                repo=repo_clean,
                branch=branch_clean,
            )
        if not isinstance(files, list) or not files:
            return _validation_error(
                "files must be a non-empty list of {path, content|delete|edits} objects",
                repo_clean,
                branch=branch_clean,
            )

        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for idx, item in enumerate(files):
            if not isinstance(item, dict):
                return _validation_error(
                    f"files[{idx}] must be an object", repo_clean, branch=branch_clean
                )
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return _validation_error(
                    f"files[{idx}].path is required", repo_clean, branch=branch_clean
                )
            path = raw_path.strip()
            parts = path.split("/")
            if path.startswith("/") or path.endswith("/") or any(
                part in ("", ".", "..") for part in parts
            ):
                return _validation_error(
                    f"files[{idx}].path '{path}' is not a valid repository-relative path",
                    repo_clean,
                    branch=branch_clean,
                )
            if path in seen:
                return _validation_error(
                    f"Duplicate path '{path}' in files", repo_clean, branch=branch_clean
                )
            seen.add(path)
            delete = bool(item.get("delete", False))
            encoding = str(item.get("encoding", "utf-8") or "utf-8").lower()
            mode = str(item.get("mode", "100644") or "100644")
            content = item.get("content")
            edits_raw = item.get("edits")
            expected_blob_sha = str(item.get("expected_blob_sha", "") or "").strip()
            payload: bytes | None = None
            edits: list[dict[str, Any]] | None = None
            if edits_raw is not None:
                # Issue #770 — patch an existing file instead of re-sending it.
                if delete:
                    return _validation_error(
                        f"files[{idx}] cannot combine 'edits' with 'delete'",
                        repo_clean,
                        branch=branch_clean,
                    )
                if content is not None:
                    return _validation_error(
                        f"files[{idx}] cannot combine 'edits' with 'content'",
                        repo_clean,
                        branch=branch_clean,
                    )
                if not isinstance(edits_raw, list) or not edits_raw:
                    return _validation_error(
                        f"files[{idx}].edits must be a non-empty list of "
                        "{old_string, new_string} objects",
                        repo_clean,
                        branch=branch_clean,
                    )
                edits = []
                for eidx, edit in enumerate(edits_raw):
                    if not isinstance(edit, dict):
                        return _validation_error(
                            f"files[{idx}].edits[{eidx}] must be an object",
                            repo_clean,
                            branch=branch_clean,
                        )
                    old_string = edit.get("old_string")
                    new_string = edit.get("new_string")
                    if not isinstance(old_string, str) or not old_string:
                        return _validation_error(
                            f"files[{idx}].edits[{eidx}].old_string is required "
                            "(non-empty string)",
                            repo_clean,
                            branch=branch_clean,
                        )
                    if not isinstance(new_string, str):
                        return _validation_error(
                            f"files[{idx}].edits[{eidx}].new_string is required "
                            "(string)",
                            repo_clean,
                            branch=branch_clean,
                        )
                    edits.append({
                        "old_string": old_string,
                        "new_string": new_string,
                        "replace_all": bool(edit.get("replace_all", False)),
                    })
            elif not delete:
                if content is None or not isinstance(content, str):
                    return _validation_error(
                        f"files[{idx}].content is required (string) unless delete is true",
                        repo_clean,
                        branch=branch_clean,
                    )
                if encoding not in ("utf-8", "base64"):
                    return _validation_error(
                        f"files[{idx}].encoding must be 'utf-8' or 'base64'",
                        repo_clean,
                        branch=branch_clean,
                    )
                if encoding == "base64":
                    payload = _b64decode_strict(content)
                    if payload is None:
                        return _validation_error(
                            f"files[{idx}].content is not valid base64",
                            repo_clean,
                            branch=branch_clean,
                        )
                else:
                    payload = content.encode("utf-8")
            if mode not in ("100644", "100755"):
                return _validation_error(
                    f"files[{idx}].mode must be '100644' or '100755'",
                    repo_clean,
                    branch=branch_clean,
                )
            entries.append({
                "path": path,
                "delete": delete,
                "content": content if not delete else None,
                "encoding": encoding,
                "mode": mode,
                # Issue #770 — the exact bytes this entry must store, kept so
                # the created blob can be verified before anything is committed.
                "payload": payload,
                # Issue #770 — edit mode and its pinned pre-image.
                "edits": edits,
                "expected_blob_sha": expected_blob_sha,
            })

        token_value = (await _resolve_token_and_source())[1]
        if not token_value:
            return _delivery_error(
                "no_credentials",
                "No GitHub token is configured for this tool. The hub cannot "
                "commit files.",
                repo=repo_clean,
                branch=branch_clean,
            )

        ref_result = await _github_request(
            f"/repos/{repo_clean}/git/ref/heads/{quote(branch_clean, safe='/')}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=branch_clean,
            resource="branch",
        )
        if "error" in ref_result:
            if ref_result.get("error_kind") == "ref_not_found":
                ref_result["error"] = (
                    f"Branch '{branch_clean}' does not exist in '{repo_clean}'. "
                    "Create it first with create_branch, or use the default branch. "
                    + ref_result.get("error", "")
                ).strip()
            return _with_fallback(
                ref_result, repo_clean, branch=branch_clean
            )
        ref_data = ref_result.get("data") or {}
        ref_obj = ref_data.get("object") if isinstance(ref_data, dict) else {}
        head_sha = (ref_obj or {}).get("sha", "")
        if not head_sha:
            return _delivery_error(
                "upstream_error",
                f"GitHub returned no branch head SHA for '{branch_clean}' in '{repo_clean}'.",
                repo=repo_clean,
                branch=branch_clean,
            )
        if expected and expected != head_sha:
            return _delivery_error(
                "head_mismatch",
                f"Branch '{branch_clean}' is at {head_sha}, not expected {expected}. "
                "No commit was created; check the latest commit first.",
                repo=repo_clean,
                branch=branch_clean,
            )

        commit_get = await _github_request(
            f"/repos/{repo_clean}/git/commits/{head_sha}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=head_sha,
            resource="commit",
        )
        if "error" in commit_get:
            return _with_fallback(commit_get, repo_clean, branch=branch_clean)
        commit_data = commit_get.get("data") or {}
        tree_obj = commit_data.get("tree") if isinstance(commit_data, dict) else {}
        base_tree_sha = (tree_obj or {}).get("sha", "")
        if not base_tree_sha:
            return _delivery_error(
                "upstream_error",
                f"GitHub returned no tree SHA for commit {head_sha}.",
                repo=repo_clean,
                branch=branch_clean,
            )

        def _read_failure(kind: str, message: str, **extra: Any) -> dict:
            err = _delivery_error(
                kind,
                message,
                repo=repo_clean,
                branch=branch_clean,
                extra=extra or None,
            )
            err["stage"] = "read"
            err["ref_updated"] = False
            return err

        # Issue #770 — resolve every "edits" entry against the branch before a
        # single blob is written, so a missing path, a stale pin or a conflict
        # leaves the repository exactly as it was.
        for entry in entries:
            if entry["edits"] is None:
                continue
            path = entry["path"]
            read_result = await _github_request(
                f"/repos/{repo_clean}/contents/{quote(path, safe='/')}"
                f"?ref={quote(branch_clean, safe='')}",
                token_value,
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                ref=branch_clean,
                resource="contents",
                _probe=True,
            )
            if "error" in read_result:
                if (
                    read_result.get("http_status") == 404
                    or read_result.get("error_kind") == "not_found"
                ):
                    return _read_failure(
                        "path_not_found",
                        f"Path '{path}' does not exist on branch "
                        f"'{branch_clean}' in '{repo_clean}'. 'edits' can only "
                        "modify an existing file; use 'content' to create one.",
                        path=path,
                    )
                out = _with_fallback(read_result, repo_clean, branch=branch_clean)
                out["stage"] = "read"
                out["path"] = path
                out["ref_updated"] = False
                return out
            data = read_result.get("data")
            if isinstance(data, list):
                return _read_failure(
                    "path_not_found",
                    f"Path '{path}' on branch '{branch_clean}' is a directory; "
                    "'edits' needs a file.",
                    path=path,
                )
            if not isinstance(data, dict):
                return _read_failure(
                    "upstream_error",
                    f"GitHub returned no file metadata for '{path}'.",
                    path=path,
                )
            blob_sha = str(data.get("sha") or "")
            if not blob_sha:
                return _read_failure(
                    "upstream_error",
                    f"GitHub returned no blob SHA for '{path}'.",
                    path=path,
                )
            size = data.get("size")
            if isinstance(size, int) and size > _COMMIT_EDIT_MAX_BYTES:
                return _read_failure(
                    "edit_too_large",
                    f"'{path}' is {size} bytes, above the "
                    f"{_COMMIT_EDIT_MAX_BYTES} byte limit for 'edits'; replace "
                    "the file with 'content' instead.",
                    path=path,
                )
            if expected_blob_sha and expected_blob_sha != blob_sha:
                return _read_failure(
                    "blob_mismatch",
                    f"'{path}' is at blob {blob_sha}, not the expected "
                    f"{expected_blob_sha}. No edit was applied; re-read the "
                    "file and retry.",
                    path=path,
                    expected_sha=expected_blob_sha,
                    actual_sha=blob_sha,
                )
            raw_b64 = (
                data.get("content") if data.get("encoding") == "base64" else None
            )
            if not isinstance(raw_b64, str) or not raw_b64.strip():
                # Files above 1 MiB come back without inline content.
                blob_result = await _github_request(
                    f"/repos/{repo_clean}/git/blobs/{blob_sha}",
                    token_value,
                    timeout=timeout,
                    api_base=api_base,
                    repo=repo_clean,
                    ref=branch_clean,
                    resource="blob",
                )
                if "error" in blob_result:
                    out = _with_fallback(
                        blob_result, repo_clean, branch=branch_clean
                    )
                    out["stage"] = "read"
                    out["path"] = path
                    out["ref_updated"] = False
                    return out
                blob_data = blob_result.get("data") or {}
                raw_b64 = (
                    blob_data.get("content")
                    if isinstance(blob_data, dict)
                    else None
                )
            if not isinstance(raw_b64, str):
                return _read_failure(
                    "upstream_error",
                    f"GitHub returned no content for '{path}' (blob {blob_sha}).",
                    path=path,
                )
            before = _b64decode_strict("".join(raw_b64.split()))
            if before is None:
                return _read_failure(
                    "upstream_error",
                    f"GitHub returned undecodable base64 content for '{path}'.",
                    path=path,
                )
            if len(before) > _COMMIT_EDIT_MAX_BYTES:
                return _read_failure(
                    "edit_too_large",
                    f"'{path}' is {len(before)} bytes, above the "
                    f"{_COMMIT_EDIT_MAX_BYTES} byte limit for 'edits'; replace "
                    "the file with 'content' instead.",
                    path=path,
                )
            try:
                text = before.decode("utf-8")
            except UnicodeDecodeError:
                return _read_failure(
                    "edit_not_text",
                    f"'{path}' is not valid UTF-8 text; 'edits' cannot patch it. "
                    "Send the file with 'content' and encoding 'base64'.",
                    path=path,
                )
            try:
                new_text, replacements = _apply_text_edits(text, entry["edits"])
            except _EditError as exc:
                return _read_failure(
                    exc.kind, f"{exc} (path '{path}')", path=path
                )
            new_payload = new_text.encode("utf-8")
            after_sha = _git_blob_sha(new_payload)
            if after_sha == blob_sha:
                entry["unchanged"] = True
                entry["result"] = {
                    "path": path,
                    "action": "unchanged",
                    "replacements": 0,
                    "before_sha": blob_sha,
                    "after_sha": after_sha,
                }
                continue
            entry["content"] = new_text
            entry["encoding"] = "utf-8"
            entry["payload"] = new_payload
            entry["result"] = {
                "path": path,
                "action": "edited",
                "replacements": replacements,
                "before_sha": blob_sha,
                "after_sha": after_sha,
            }

        tree_entries: list[dict[str, Any]] = []
        written: list[dict[str, Any]] = []
        last_rate = commit_get.get("rate_limit_remaining", "unknown")
        if entries and all(entry.get("unchanged") for entry in entries):
            return {
                "branch": branch_clean,
                "commit_sha": None,
                "parent_sha": head_sha,
                "files": [entry["result"] for entry in entries],
                "count": len(entries),
                "committed": False,
                "message": message_clean,
                "note": (
                    "No changes: every edit left its file byte-identical, so no "
                    "commit was created and the branch was not updated."
                ),
                "rate_limit_remaining": last_rate,
            }
        for entry in entries:
            if entry.get("unchanged"):
                written.append(entry["result"])
                continue
            if entry["delete"]:
                tree_entries.append({
                    "path": entry["path"],
                    "mode": entry["mode"],
                    "type": "blob",
                    "sha": None,
                })
                written.append({"path": entry["path"], "action": "deleted"})
                continue
            blob_result = await _github_request(
                f"/repos/{repo_clean}/git/blobs",
                token_value,
                method="POST",
                json_data={
                    "content": entry["content"],
                    "encoding": entry["encoding"],
                },
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                resource="blob",
            )
            if "error" in blob_result:
                blob_result["stage"] = "blob"
                blob_result["path"] = entry["path"]
                blob_result["ref_updated"] = False
                return _with_fallback(
                    blob_result, repo_clean, branch=branch_clean
                )
            blob_data = blob_result.get("data") or {}
            blob_sha = blob_data.get("sha", "") if isinstance(blob_data, dict) else ""
            if not blob_sha:
                err = _delivery_error(
                    "upstream_error",
                    f"GitHub returned no blob SHA for '{entry['path']}'.",
                    repo=repo_clean,
                    branch=branch_clean,
                )
                err["stage"] = "blob"
                err["path"] = entry["path"]
                err["ref_updated"] = False
                return err
            expected_blob_sha = _git_blob_sha(entry["payload"])
            if blob_sha != expected_blob_sha:
                # GitHub returned an object id that differs from the one the
                # bytes we sent hash to.  Re-read the stored blob and compare
                # the content itself before believing either id (Issue #770).
                verify_result = await _github_request(
                    f"/repos/{repo_clean}/git/blobs/{blob_sha}",
                    token_value,
                    timeout=timeout,
                    api_base=api_base,
                    repo=repo_clean,
                    resource="blob",
                )
                stored: bytes | None = None
                if "error" not in verify_result:
                    verify_data = verify_result.get("data") or {}
                    stored_b64 = (
                        verify_data.get("content")
                        if isinstance(verify_data, dict)
                        else None
                    )
                    if isinstance(stored_b64, str):
                        stored = _b64decode_strict("".join(stored_b64.split()))
                if stored != entry["payload"]:
                    err = _delivery_error(
                        "content_mismatch",
                        (
                            f"GitHub stored different content for '{entry['path']}': "
                            f"sent {len(entry['payload'])} bytes (git blob "
                            f"{expected_blob_sha[:12]}), stored "
                            f"{len(stored) if stored is not None else 'unreadable'} "
                            f"bytes (git blob {blob_sha[:12]}). No tree, commit or "
                            "ref was written."
                        ),
                        repo=repo_clean,
                        branch=branch_clean,
                        extra={
                            "expected_sha": expected_blob_sha,
                            "actual_sha": blob_sha,
                            "expected_bytes": len(entry["payload"]),
                            "actual_bytes": (
                                len(stored) if stored is not None else None
                            ),
                        },
                    )
                    err["stage"] = "blob"
                    err["path"] = entry["path"]
                    err["ref_updated"] = False
                    return err
                logger.warning(
                    "GitHub blob sha for %s (%s) differs from the local git blob "
                    "sha (%s); the re-fetched content matches what was sent.",
                    entry["path"], blob_sha, expected_blob_sha,
                )
            tree_entries.append({
                "path": entry["path"],
                "mode": entry["mode"],
                "type": "blob",
                "sha": blob_sha,
            })
            written.append(
                entry.get("result") or {"path": entry["path"], "action": "written"}
            )
            last_rate = blob_result.get("rate_limit_remaining", last_rate)

        tree_result = await _github_request(
            f"/repos/{repo_clean}/git/trees",
            token_value,
            method="POST",
            json_data={"base_tree": base_tree_sha, "tree": tree_entries},
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            resource="tree",
        )
        if "error" in tree_result:
            tree_result["stage"] = "tree"
            tree_result["ref_updated"] = False
            return _with_fallback(tree_result, repo_clean, branch=branch_clean)
        tree_data = tree_result.get("data") or {}
        new_tree_sha = tree_data.get("sha", "") if isinstance(tree_data, dict) else ""
        if not new_tree_sha:
            err = _delivery_error(
                "upstream_error",
                "GitHub returned no tree SHA for the new tree.",
                repo=repo_clean,
                branch=branch_clean,
            )
            err["stage"] = "tree"
            err["ref_updated"] = False
            return err

        commit_payload: dict[str, Any] = {
            "message": message_clean,
            "tree": new_tree_sha,
            "parents": [head_sha],
        }
        # Issue #770 — carry the author/committer when the caller supplied
        # one.  GitHub fills the date; neither field is sent unless asked for.
        if author_obj is not None:
            commit_payload["author"] = author_obj
        if committer_obj is not None:
            commit_payload["committer"] = committer_obj
        commit_result = await _github_request(
            f"/repos/{repo_clean}/git/commits",
            token_value,
            method="POST",
            json_data=commit_payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            resource="commit",
        )
        if "error" in commit_result:
            commit_result["stage"] = "commit"
            commit_result["ref_updated"] = False
            return _with_fallback(commit_result, repo_clean, branch=branch_clean)
        commit_body = commit_result.get("data") or {}
        new_commit_sha = commit_body.get("sha", "") if isinstance(commit_body, dict) else ""
        if not new_commit_sha:
            err = _delivery_error(
                "upstream_error",
                "GitHub returned no commit SHA for the new commit.",
                repo=repo_clean,
                branch=branch_clean,
            )
            err["stage"] = "commit"
            err["ref_updated"] = False
            return err

        patch_result = await _github_request(
            f"/repos/{repo_clean}/git/refs/heads/{quote(branch_clean, safe='/')}",
            token_value,
            method="PATCH",
            json_data={"sha": new_commit_sha, "force": False},
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=branch_clean,
            resource="branch",
        )
        if "error" in patch_result:
            patch_result["stage"] = "update_ref"
            patch_result["ref_updated"] = False
            lowered = (
                patch_result.get("error", "")
                + " "
                + patch_result.get("api_message", "")
            ).lower()
            if "fast forward" in lowered or "non-fast" in lowered:
                patch_result["error_kind"] = "non_fast_forward"
                patch_result["error"] = (
                    f"Branch '{branch_clean}' moved or rejected a non-fast-forward "
                    "update; no ref was changed. Re-read the branch head and retry. "
                    + patch_result.get("error", "")
                ).strip()
            return _with_fallback(patch_result, repo_clean, branch=branch_clean)

        result_payload: dict[str, Any] = {
            "branch": branch_clean,
            "commit_sha": new_commit_sha,
            "parent_sha": head_sha,
            "files": written,
            "count": len(written),
            "committed": True,
            "message": message_clean,
            "author": author_obj,
            "committer": committer_obj,
            "rate_limit_remaining": patch_result.get("rate_limit_remaining", last_rate),
        }
        return result_payload

    # ------------------------------------------------------------------
    @tool
    async def create_tag(
        repo: str,
        tag: str,
        target: str = "",
        message: str = "",
    ) -> dict:
        """Create a lightweight or annotated tag in a GitHub repository.

        Requires push permission. If the tag already exists its SHA is
        returned with ``created: false`` — tags are never force-updated.
        With no ``target`` the repository's default branch head is tagged.

        Args:
            repo: Repository in "owner/name" format.
            tag: Tag name (with or without ``refs/tags/``).
            target: Branch, tag or commit SHA to tag (default: default branch).
            message: If provided, creates an annotated tag with this message;
                otherwise a lightweight tag.

        Returns:
            A dict with ``tag``, ``created``, ``target_sha``, ``ref_sha``,
            ``annotated`` and ``rate_limit_remaining``, or an error.
        """
        repo_clean = (repo or "").strip()
        tag_clean = _normalize_ref_name(tag, "refs/tags/")
        target_clean = (target or "").strip()
        message_clean = (message or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not tag_clean:
            return _validation_error("No tag name provided", repo_clean, tag=tag)
        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _delivery_error(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
                repo=repo_clean,
                tag=tag_clean,
            )
        if is_gitlab:
            return _delivery_error(
                "unsupported_provider",
                "Tag creation via GitLab is not yet supported",
                repo=repo_clean,
                tag=tag_clean,
            )
        token_value = (await _resolve_token_and_source())[1]
        if not token_value:
            return _delivery_error(
                "no_credentials",
                "No GitHub token is configured for this tool. The hub cannot "
                "create a tag.",
                repo=repo_clean,
                tag=tag_clean,
            )

        existing = await _github_request(
            f"/repos/{repo_clean}/git/ref/tags/{quote(tag_clean, safe='/')}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=tag_clean,
            resource="tag",
        )
        if "error" not in existing:
            existing_data = existing.get("data") or {}
            obj = existing_data.get("object") if isinstance(existing_data, dict) else {}
            return {
                "tag": tag_clean,
                "created": False,
                "already_existed": True,
                "ref_sha": (obj or {}).get("sha", ""),
                "target_sha": None,
                "annotated": None,
                "note": "Tag already exists; no change made.",
                "rate_limit_remaining": existing.get("rate_limit_remaining", "unknown"),
            }
        if existing.get("error_kind") not in ("ref_not_found", "not_found"):
            return _with_fallback(existing, repo_clean, tag=tag_clean)

        target_sha = None
        default_branch = ""
        if target_clean:
            target_sha, resolved = await _resolve_ref_sha(repo_clean, target_clean, token_value)
            if target_sha is None:
                if resolved.get("error_kind") == "ref_not_found":
                    resolved["error"] = (
                        f"Target '{target_clean}' does not exist in '{repo_clean}'. "
                        "Pass an existing branch, tag or commit SHA."
                    )
                return _with_fallback(resolved, repo_clean, tag=tag_clean)
        else:
            default_branch, repo_result = await _repo_default_branch(repo_clean, token_value)
            if "error" in repo_result:
                return _with_fallback(repo_result, repo_clean, tag=tag_clean)
            default_branch = default_branch or "main"
            target_sha, resolved = await _resolve_ref_sha(
                repo_clean, default_branch, token_value
            )
            if target_sha is None:
                return _with_fallback(resolved, repo_clean, tag=tag_clean)

        if message_clean:
            tag_obj = await _github_request(
                f"/repos/{repo_clean}/git/tags",
                token_value,
                method="POST",
                json_data={
                    "tag": tag_clean,
                    "message": message_clean,
                    "object": target_sha,
                    "type": "commit",
                },
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                ref=tag_clean,
                resource="tag",
            )
            if "error" in tag_obj:
                return _with_fallback(tag_obj, repo_clean, tag=tag_clean)
            tag_obj_data = tag_obj.get("data") or {}
            ref_sha = (
                tag_obj_data.get("sha", "") if isinstance(tag_obj_data, dict) else ""
            )
            if not ref_sha:
                return _delivery_error(
                    "upstream_error",
                    "GitHub returned no annotated tag object SHA.",
                    repo=repo_clean,
                    tag=tag_clean,
                )
        else:
            ref_sha = target_sha

        create_result = await _github_request(
            f"/repos/{repo_clean}/git/refs",
            token_value,
            method="POST",
            json_data={"ref": f"refs/tags/{tag_clean}", "sha": ref_sha},
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=tag_clean,
            resource="tag",
        )
        if "error" in create_result:
            lowered = (
                create_result.get("error", "")
                + " "
                + create_result.get("api_message", "")
            ).lower()
            if ("already exists" in lowered or "reference already exists" in lowered) and (
                create_result.get("http_status") == 422
            ):
                raced = await _github_request(
                    f"/repos/{repo_clean}/git/ref/tags/{quote(tag_clean, safe='/')}",
                    token_value,
                    timeout=timeout,
                    api_base=api_base,
                    repo=repo_clean,
                    ref=tag_clean,
                    resource="tag",
                )
                if "error" not in raced:
                    raced_data = raced.get("data") or {}
                    obj = raced_data.get("object") if isinstance(raced_data, dict) else {}
                    return {
                        "tag": tag_clean,
                        "created": False,
                        "already_existed": True,
                        "ref_sha": (obj or {}).get("sha", ""),
                        "target_sha": target_sha,
                        "annotated": bool(message_clean),
                        "note": "Tag already exists; no change made.",
                        "rate_limit_remaining": raced.get("rate_limit_remaining", "unknown"),
                    }
            return _with_fallback(create_result, repo_clean, tag=tag_clean)

        create_data = create_result.get("data") or {}
        obj = create_data.get("object") if isinstance(create_data, dict) else {}
        return {
            "tag": tag_clean,
            "created": True,
            "annotated": bool(message_clean),
            "target_sha": target_sha,
            "ref_sha": (obj or {}).get("sha", ref_sha),
            "rate_limit_remaining": create_result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def create_release(
        repo: str,
        tag: str,
        name: str = "",
        body: str = "",
        target: str = "",
        draft: bool = False,
        prerelease: bool = False,
    ) -> dict:
        """Create a GitHub release for a tag (or create the tag from target).

        Requires push permission. The tag must already exist unless
        ``target`` is passed, in which case GitHub creates the tag at that
        commit. An existing release for the tag is returned with
        ``created: false`` instead of erroring.

        Args:
            repo: Repository in "owner/name" format.
            tag: Release tag name (with or without ``refs/tags/``).
            name: Release title (default: the tag name).
            body: Release notes (Markdown).
            target: Optional commit/branch/tag used to create a missing tag.
            draft: Create as a draft release.
            prerelease: Mark as a prerelease.

        Returns:
            A dict with ``release_id``, ``tag_name``, ``name``, ``html_url``,
            ``created``, ``draft``, ``prerelease`` and
            ``tag_created_by_release``, or an error.
        """
        repo_clean = (repo or "").strip()
        tag_clean = _normalize_ref_name(tag, "refs/tags/")
        name_clean = (name or "").strip() or tag_clean
        body_clean = body or ""
        target_clean = (target or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not tag_clean:
            return _validation_error("No tag name provided", repo_clean, tag=tag)
        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _delivery_error(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
                repo=repo_clean,
                tag=tag_clean,
            )
        if is_gitlab:
            return _delivery_error(
                "unsupported_provider",
                "Release creation via GitLab is not yet supported",
                repo=repo_clean,
                tag=tag_clean,
            )
        token_value = (await _resolve_token_and_source())[1]
        if not token_value:
            return _delivery_error(
                "no_credentials",
                "No GitHub token is configured for this tool. The hub cannot "
                "create a release.",
                repo=repo_clean,
                tag=tag_clean,
            )

        tag_ref = await _github_request(
            f"/repos/{repo_clean}/git/ref/tags/{quote(tag_clean, safe='/')}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=tag_clean,
            resource="tag",
        )
        tag_exists = "error" not in tag_ref
        if not tag_exists:
            if tag_ref.get("error_kind") not in ("ref_not_found", "not_found"):
                return _with_fallback(tag_ref, repo_clean, tag=tag_clean)
            if not target_clean:
                return _delivery_error(
                    "tag_not_found",
                    f"Tag '{tag_clean}' does not exist in '{repo_clean}'. Create "
                    "it first with create_tag, or pass target to create the tag "
                    "at that commit.",
                    repo=repo_clean,
                    tag=tag_clean,
                )

        payload: dict[str, Any] = {
            "tag_name": tag_clean,
            "name": name_clean,
            "body": body_clean,
            "draft": bool(draft),
            "prerelease": bool(prerelease),
        }
        if not tag_exists and target_clean:
            payload["target_commitish"] = target_clean

        result = await _github_request(
            f"/repos/{repo_clean}/releases",
            token_value,
            method="POST",
            json_data=payload,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=tag_clean,
            resource="release",
        )
        if "error" in result:
            lowered = (
                result.get("error", "")
                + " "
                + result.get("api_message", "")
            ).lower()
            if "already_exists" in lowered or "already exists" in lowered:
                existing = await _github_request(
                    f"/repos/{repo_clean}/releases/tags/{quote(tag_clean, safe='/')}",
                    token_value,
                    timeout=timeout,
                    api_base=api_base,
                    repo=repo_clean,
                    ref=tag_clean,
                    resource="release",
                )
                if "error" not in existing:
                    data = existing.get("data") or {}
                    if isinstance(data, dict):
                        return {
                            "release_id": data.get("id"),
                            "tag_name": data.get("tag_name", tag_clean),
                            "name": data.get("name", name_clean),
                            "html_url": data.get("html_url", ""),
                            "created": False,
                            "already_existed": True,
                            "draft": bool(data.get("draft", draft)),
                            "prerelease": bool(data.get("prerelease", prerelease)),
                            "tag_created_by_release": False,
                            "note": "A release for this tag already exists; no change made.",
                            "rate_limit_remaining": existing.get(
                                "rate_limit_remaining", "unknown"
                            ),
                        }
                return _with_fallback(result, repo_clean, tag=tag_clean)
            return _with_fallback(result, repo_clean, tag=tag_clean)

        data = result.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        return {
            "release_id": data.get("id"),
            "tag_name": data.get("tag_name", tag_clean),
            "name": data.get("name", name_clean),
            "html_url": data.get("html_url", ""),
            "created": True,
            "draft": bool(data.get("draft", draft)),
            "prerelease": bool(data.get("prerelease", prerelease)),
            "tag_created_by_release": bool(not tag_exists and target_clean),
            "rate_limit_remaining": result.get("rate_limit_remaining", "unknown"),
        }

    # ------------------------------------------------------------------
    @tool
    async def delete_branch(
        repo: str,
        branch: str,
        expected_sha: str = "",
    ) -> dict:
        """Delete a branch in a GitHub repository.

        Requires push permission (check ``get_repo_access`` first).  Deleting a
        branch that no longer exists is not an error: the call answers
        ``deleted: false`` with ``already_gone: true``.  The repository's
        default branch is never deleted.  Pass ``expected_sha`` to delete the
        branch only when it still points at that commit (an ``head_mismatch``
        error leaves it untouched).

        Args:
            repo: Repository in "owner/name" format.
            branch: Branch name (with or without ``refs/heads/``).
            expected_sha: Optional commit SHA the branch must still point at.

        Returns:
            A dict with ``deleted``, ``branch``, ``deleted_sha``,
            ``already_gone``, ``manual_command``, ``rate_limit_remaining`` or
            ``error``/``error_kind``.
        """
        repo_clean = (repo or "").strip()
        branch_clean = _normalize_ref_name(branch, "refs/heads/")
        expected = (expected_sha or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not branch_clean:
            return _validation_error(
                "No branch name provided", repo_clean, branch=branch
            )
        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _delivery_error(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
                repo=repo_clean,
                branch=branch_clean,
            )
        if is_gitlab:
            return _delivery_error(
                "unsupported_provider",
                "Branch deletion via GitLab is not yet supported",
                repo=repo_clean,
                branch=branch_clean,
            )
        token_value = (await _resolve_token_and_source())[1]
        if not token_value:
            return _delivery_error(
                "no_credentials",
                "No GitHub token is configured for this tool. The hub cannot "
                "delete a branch.",
                repo=repo_clean,
                branch=branch_clean,
            )

        ref_result = await _github_request(
            f"/repos/{repo_clean}/git/ref/heads/{quote(branch_clean, safe='/')}",
            token_value,
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=branch_clean,
            resource="branch",
        )
        if "error" in ref_result:
            if ref_result.get("error_kind") == "ref_not_found":
                return {
                    "deleted": False,
                    "already_gone": True,
                    "branch": branch_clean,
                    "deleted_sha": None,
                    "manual_command": f"git push origin --delete {branch_clean}",
                    "note": (
                        f"Branch '{branch_clean}' does not exist in "
                        f"'{repo_clean}'; nothing to delete."
                    ),
                    "rate_limit_remaining": ref_result.get(
                        "rate_limit_remaining", "unknown"
                    ),
                }
            return _with_fallback(ref_result, repo_clean, branch=branch_clean)

        ref_data = ref_result.get("data") or {}
        ref_obj = ref_data.get("object") if isinstance(ref_data, dict) else {}
        head_sha = (ref_obj or {}).get("sha", "")
        if not head_sha:
            return _delivery_error(
                "upstream_error",
                f"GitHub returned no branch head SHA for '{branch_clean}' in "
                f"'{repo_clean}'.",
                repo=repo_clean,
                branch=branch_clean,
            )
        if expected and expected != head_sha:
            return _delivery_error(
                "head_mismatch",
                f"Branch '{branch_clean}' is at {head_sha}, not expected "
                f"{expected}. Nothing was deleted.",
                repo=repo_clean,
                branch=branch_clean,
            )

        default_branch, default_result = await _repo_default_branch(
            repo_clean, token_value
        )
        if "error" in default_result:
            return _with_fallback(
                default_result, repo_clean, branch=branch_clean
            )
        if default_branch and default_branch == branch_clean:
            return _delivery_error(
                "protected_ref",
                f"'{branch_clean}' is the default branch of '{repo_clean}' and "
                "will not be deleted.",
                repo=repo_clean,
                branch=branch_clean,
            )

        delete_result = await _github_request(
            f"/repos/{repo_clean}/git/refs/heads/{quote(branch_clean, safe='/')}",
            token_value,
            method="DELETE",
            timeout=timeout,
            api_base=api_base,
            repo=repo_clean,
            ref=branch_clean,
            resource="branch",
        )
        if "error" in delete_result:
            if delete_result.get("http_status") == 404:
                return {
                    "deleted": False,
                    "already_gone": True,
                    "branch": branch_clean,
                    "deleted_sha": None,
                    "manual_command": f"git push origin --delete {branch_clean}",
                    "note": (
                        f"Branch '{branch_clean}' disappeared before the delete "
                        "was applied."
                    ),
                    "rate_limit_remaining": delete_result.get(
                        "rate_limit_remaining", "unknown"
                    ),
                }
            return _with_fallback(
                delete_result, repo_clean, branch=branch_clean
            )

        return {
            "deleted": True,
            "already_gone": False,
            "branch": branch_clean,
            "deleted_sha": head_sha,
            "manual_command": f"git push origin --delete {branch_clean}",
            "rate_limit_remaining": delete_result.get(
                "rate_limit_remaining", "unknown"
            ),
        }

    # ------------------------------------------------------------------
    @tool
    async def wait_for_workflow_run(
        repo: str,
        run_id: int = 0,
        branch: str = "",
        timeout_seconds: int = 60,
        poll_seconds: int = 5,
    ) -> dict:
        """Wait briefly for a GitHub Actions workflow run to finish, then report it.

        Polls at most ``timeout_seconds`` (capped at 60) so the call stays
        inside the tool timeout.  When the run has not finished in time the
        answer is ``state: "in_progress"`` with the run id: call again rather
        than assuming success.  Use ``list_workflow_runs`` to find a run id or
        to inspect older runs.

        Note: Workflow runs are currently only supported for GitHub.
        GitLab support may be added in a future update.

        Args:
            repo: Repository in "owner/name" format.
            run_id: Workflow run id; 0 means "the newest run" (of ``branch``
                    when a branch is given).
            branch: Branch to pick the newest run from when ``run_id`` is 0.
            timeout_seconds: How long to wait, 1-60 (default 60).
            poll_seconds: Delay between polls, 1-15 (default 5).

        Returns:
            A dict with ``state`` (``completed``, ``in_progress`` or
            ``not_found``), ``run_id``, ``name``, ``status``, ``conclusion``,
            ``head_sha``, ``head_branch``, ``html_url``, ``failed_jobs``
            (names, at most 5, only on failure) and ``rate_limit_remaining``.
        """
        repo_clean = (repo or "").strip()
        branch_clean = (branch or "").strip()
        if not repo_clean:
            return _err("validation_error", "No repository provided")
        if not _check_repo_allowed(repo_clean, allowed_repos):
            return _err(
                "repo_not_allowed",
                f"Repository '{repo_clean}' is not in the allowed list",
            )
        if is_gitlab:
            return {"error": "Workflow runs via GitLab are not yet supported"}

        try:
            run_id_value = int(run_id or 0)
        except (TypeError, ValueError):
            return _err("validation_error", "run_id must be an integer")
        try:
            timeout_value = float(timeout_seconds if timeout_seconds else 60)
        except (TypeError, ValueError):
            timeout_value = 60.0
        try:
            poll_value = float(poll_seconds if poll_seconds else 5)
        except (TypeError, ValueError):
            poll_value = 5.0
        timeout_value = max(1.0, min(60.0, timeout_value))
        poll_value = max(1.0, min(15.0, poll_value))

        token_value = await _resolve_github_token()
        if run_id_value > 0:
            endpoint = f"/repos/{repo_clean}/actions/runs/{run_id_value}"
        else:
            endpoint = f"/repos/{repo_clean}/actions/runs?per_page=1"
            if branch_clean:
                endpoint += f"&branch={quote(branch_clean, safe='')}"

        deadline = time.monotonic() + timeout_value
        last_status = ""
        while True:
            result = await _github_request(
                endpoint,
                token_value,
                timeout=timeout,
                api_base=api_base,
                repo=repo_clean,
                resource="workflow_run",
            )
            if "error" in result:
                return result
            data = result.get("data") or {}
            if not isinstance(data, dict):
                data = {}
            if run_id_value > 0:
                item = data if data.get("id") is not None else None
            else:
                runs = data.get("workflow_runs") or []
                item = runs[0] if isinstance(runs, list) and runs else None
            if item is None:
                return {
                    "state": "not_found",
                    "run_id": run_id_value or None,
                    "branch": branch_clean,
                    "note": (
                        "No workflow run was found for that branch yet. Check "
                        "again, or call list_workflow_runs."
                    ),
                    "rate_limit_remaining": result.get(
                        "rate_limit_remaining", "unknown"
                    ),
                }

            summary = {
                "run_id": item.get("id"),
                "name": item.get("name", ""),
                "status": item.get("status", ""),
                "conclusion": item.get("conclusion"),
                "head_sha": item.get("head_sha", ""),
                "head_branch": item.get("head_branch", ""),
                "html_url": item.get("html_url", ""),
            }
            last_status = str(summary["status"] or "")
            if last_status == "completed":
                completed: dict[str, Any] = {
                    "state": "completed",
                    **summary,
                    "rate_limit_remaining": result.get(
                        "rate_limit_remaining", "unknown"
                    ),
                }
                # Issue #770 — job names are only worth an extra API call when
                # the run actually failed.
                if summary["conclusion"] == "failure" and summary["run_id"]:
                    failed_jobs: list[str] = []
                    jobs_result = await _github_request(
                        f"/repos/{repo_clean}/actions/runs/{summary['run_id']}/jobs"
                        "?per_page=100",
                        token_value,
                        timeout=timeout,
                        api_base=api_base,
                        repo=repo_clean,
                        resource="workflow_run",
                    )
                    if "error" not in jobs_result:
                        jobs_data = jobs_result.get("data") or {}
                        jobs = (
                            jobs_data.get("jobs")
                            if isinstance(jobs_data, dict)
                            else None
                        ) or []
                        for job in jobs:
                            if not isinstance(job, dict):
                                continue
                            if job.get("conclusion") in ("failure", "timed_out"):
                                failed_jobs.append(str(job.get("name") or ""))
                        failed_jobs = failed_jobs[:5]
                    completed["failed_jobs"] = failed_jobs
                return completed

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "state": "in_progress",
                    **summary,
                    "note": (
                        "The run is still going; call again later with "
                        "wait_for_workflow_run (or use list_workflow_runs) to "
                        "see the result."
                    ),
                    "rate_limit_remaining": result.get(
                        "rate_limit_remaining", "unknown"
                    ),
                }
            await asyncio.sleep(min(poll_value, remaining))

    return [
        search_code,
        list_issues,
        get_file_content,
        list_pull_requests,
        create_issue,
        create_pull_request,
        comment_on_issue,
        create_or_update_file,
        merge_pull_request,
        add_issue_labels,
        # Issue #705 additions — appended so existing positions stay stable.
        get_issue,
        update_issue,
        list_commits,
        get_pull_request,
        list_workflow_runs,
        # Issue #712 additions — appended so existing positions stay stable.
        get_repo_access,
        create_branch,
        commit_files,
        create_tag,
        create_release,
        # Issue #770 additions — appended so existing positions stay stable.
        delete_branch,
        wait_for_workflow_run,
    ]
