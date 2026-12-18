# =============================================================================
# PH Agent Hub — GitHub App installation tokens (Issue #770)
# =============================================================================
# The GitHub App path mints an installation token from the App private key and
# caches it.  These tests cover the JWT claims, the exchange, the cache hit,
# the named failures and the token-source precedence in the github tool.
# =============================================================================

import json
import time
from unittest.mock import AsyncMock, Mock, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwt as jose_jwt

pytestmark = [pytest.mark.unit]


def _private_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture(scope="module")
def app_key_pem() -> str:
    return _private_key_pem()


@pytest.fixture
def app_config(app_key_pem) -> dict:
    return {
        "provider": "github",
        "allowed_repos": ["owner/repo"],
        "github_app_id": "123456",
        "github_app_installation_id": "987654",
        "github_app_private_key": app_key_pem,
    }


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value


@pytest.fixture
def fake_redis(monkeypatch):
    from src.services import github_app

    redis = _FakeRedis()
    github_app.clear_token_cache()
    monkeypatch.setattr(
        github_app, "get_redis", AsyncMock(return_value=redis)
    )
    yield redis
    github_app.clear_token_cache()


def _token_resp(**overrides):
    data = {
        "token": "ghs_installation_token",
        "expires_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600)
        ),
    }
    data.update(overrides)
    response = Mock()
    response.status_code = 201
    response.json = Mock(return_value=data)
    response.text = json.dumps(data)
    return response


def _error_resp(status_code: int, message: str = "Nope"):
    response = Mock()
    response.status_code = status_code
    response.json = Mock(return_value={"message": message})
    response.text = json.dumps({"message": message})
    return response


def _client(response):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post = AsyncMock(return_value=response)
    return client


# ---------------------------------------------------------------- credentials


def test_app_configured_requires_all_three_keys(app_config):
    from src.services.github_app import app_configured

    assert app_configured(app_config) is True
    assert app_configured({}) is False
    for key in (
        "github_app_id",
        "github_app_installation_id",
        "github_app_private_key",
    ):
        partial = dict(app_config)
        partial[key] = ""
        assert app_configured(partial) is False


def test_app_configured_reads_encrypted_private_key(app_config):
    from src.core.encryption import encrypt
    from src.services.github_app import app_credentials

    config = dict(app_config)
    config["github_app_private_key"] = encrypt(app_config["github_app_private_key"])
    creds = app_credentials(config)
    assert creds["private_key"].startswith("-----BEGIN")
    assert creds["app_id"] == "123456"


# ------------------------------------------------------------------------ jwt


def test_app_jwt_claims_and_signature(app_key_pem):
    from src.services.github_app import _build_jwt

    token = _build_jwt("123456", app_key_pem)
    public_key = serialization.load_pem_private_key(
        app_key_pem.encode(), password=None
    ).public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    claims = jose_jwt.decode(token, public_key, algorithms=["RS256"])
    assert claims["iss"] == "123456"
    now = int(time.time())
    assert claims["iat"] <= now
    assert claims["exp"] > now
    assert claims["exp"] - claims["iat"] <= 600


# ------------------------------------------------------------------- exchange


async def test_installation_token_mints_and_caches(app_config, fake_redis):
    from src.services.github_app import installation_token

    response = _token_resp()
    client = _client(response)
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        first = await installation_token(app_config)
        second = await installation_token(app_config)
    assert first["token"] == "ghs_installation_token"
    assert second["token"] == "ghs_installation_token"
    # the second call was served from the cache: one HTTP exchange only
    assert client.post.await_count == 1
    url = client.post.await_args.args[0]
    assert url.endswith("/app/installations/987654/access_tokens")
    assert isinstance(fake_redis.store["github:app_token:987654"], str)


async def test_installation_token_401_is_credentials_invalid(app_config, fake_redis):
    from src.services.github_app import installation_token

    client = _client(_error_resp(401, "A JSON web token could not be decoded"))
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        result = await installation_token(app_config)
    assert result["error_kind"] == "github_app_credentials_invalid"
    assert "401" in result["error"]


async def test_installation_token_404_is_not_installed(app_config, fake_redis):
    from src.services.github_app import installation_token

    client = _client(_error_resp(404, "Not Found"))
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        result = await installation_token(app_config)
    assert result["error_kind"] == "github_app_not_installed"


async def test_installation_token_transport_failure_is_network_unreachable(
    app_config, fake_redis
):
    import httpx as _httpx

    from src.services.github_app import installation_token

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post = AsyncMock(side_effect=_httpx.ConnectError("boom"))
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        result = await installation_token(app_config)
    assert result["error_kind"] == "network_unreachable"


async def test_installation_token_not_configured():
    from src.services.github_app import installation_token

    result = await installation_token({})
    assert result["error_kind"] == "github_app_not_configured"


async def test_installation_token_bad_private_key(app_config, fake_redis):
    from src.services.github_app import installation_token

    bad = dict(app_config)
    bad["github_app_private_key"] = "not a pem"
    result = await installation_token(bad)
    assert result["error_kind"] == "github_app_credentials_invalid"


# --------------------------------------------------- precedence in the tool


async def test_tool_prefers_user_credential_over_app(app_config, fake_redis):
    from src.tools.github import build_github_tools

    cred = Mock()
    cred.status = "active"
    cred.credentials = json.dumps({"access_token": "user-token"})
    tools = {
        t.name: t
        for t in build_github_tools(app_config, user_credentials=[cred])
    }
    client = AsyncMock()
    client.__aenter__.return_value = client
    response = Mock()
    response.status_code = 200
    response.json = Mock(return_value={"total_count": 0, "items": []})
    response.text = ""
    response.headers = {"X-RateLimit-Remaining": "10"}
    response.raise_for_status = Mock()
    client.get = AsyncMock(return_value=response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        await tools["search_code"](query="x", repo="owner/repo")
    auth = client.get.await_args.kwargs["headers"]["Authorization"]
    assert auth == "Bearer user-token"


async def test_tool_uses_app_token_when_no_user_credential(app_config, fake_redis):
    from src.tools.github import build_github_tools

    tool_bundle = {
        t.name: t for t in build_github_tools(app_config)
    }
    response = Mock()
    response.status_code = 200
    response.json = Mock(
        return_value={
            "default_branch": "main",
            "private": True,
            "archived": False,
            "permissions": {"push": True, "pull": True},
        }
    )
    response.text = ""
    response.headers = {"X-RateLimit-Remaining": "10"}
    response.raise_for_status = Mock()

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post = AsyncMock(return_value=_token_resp())
    client.get = AsyncMock(return_value=response)
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ), patch("src.tools.github.httpx.AsyncClient", return_value=client):
        report = await tool_bundle["get_repo_access"](repo="owner/repo")
    assert report["token"]["source"] == "app"
    assert report["token"]["scopes"] is None
    assert report["can_deliver"] is True
    assert report["capabilities"]["delete_branch"] is True
    codes = {b["code"] for b in report["blockers"]}
    assert "token_missing_repo_scope" not in codes
    auth = client.get.await_args.kwargs["headers"]["Authorization"]
    assert auth == "Bearer ghs_installation_token"


async def test_failing_app_is_a_hard_error_not_a_pat_fallback(app_config, fake_redis):
    from src.tools import github as github_module
    from src.tools.github import build_github_tools

    config = dict(app_config)
    config["token"] = "tenant-pat"
    tool_bundle = {t.name: t for t in build_github_tools(config)}

    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post = AsyncMock(return_value=_error_resp(401, "bad jwt"))
    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        result = await tool_bundle["create_issue"](
            repo="owner/repo", title="x", body="y"
        )
    assert result["error_kind"] == "github_app_credentials_invalid"
    # nothing was posted to the issues endpoint
    assert all(
        "issues" not in (call.args[0] if call.args else "")
        for call in client.post.await_args_list
    )
    assert github_module._TOKEN_FAILURE is not None

    with patch(
        "src.services.github_app.httpx.AsyncClient", return_value=client
    ):
        report = await tool_bundle["get_repo_access"](repo="owner/repo")
    codes = {b["code"] for b in report["blockers"]}
    assert "github_app_credentials_invalid" in codes
    assert report["can_deliver"] is False


def test_user_credentials_are_still_first(monkeypatch):
    """A PAT-only tenant keeps the pre-#770 behaviour."""
    from src.tools.github import build_github_tools

    tool_bundle = {t.name: t for t in build_github_tools({"token": "pat"})}
    assert "get_repo_access" in tool_bundle
