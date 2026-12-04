# =============================================================================
# PH Agent Hub — JWT Token Validation Tests
# =============================================================================
# Tests token creation, decoding, expiry, tampering, and secret separation
# between user tokens and guest/demo tokens.
# =============================================================================

import time
from unittest.mock import patch

import pytest
from jose import JWTError, jwt as jose_jwt

from src.core.config import settings
from src.core.config import settings
from src.core.jwt import (
    create_access_token,
    create_refresh_token,
    create_guest_token,
    create_demo_token,
    create_impersonation_token,
    decode_token,
    decode_guest_token,
)

pytestmark = [
    pytest.mark.security,
    pytest.mark.unit,
]


class TestAccessToken:
    """Tests for user JWT access tokens."""

    def test_create_and_decode(self):
        """Verify happy path: create token, decode, check claims."""
        payload = {"sub": "user-123", "tenant_id": "tenant-abc", "role": "user"}
        token = create_access_token(payload)
        decoded = decode_token(token)

        assert decoded["sub"] == "user-123"
        assert decoded["tenant_id"] == "tenant-abc"
        assert decoded["role"] == "user"
        assert "iat" in decoded
        assert "exp" in decoded
        assert decoded["exp"] > decoded["iat"]

    def test_expired_token_raises_error(self):
        """Verify expired token raises JWTError."""
        payload = {
            "sub": "user-123",
            "tenant_id": "tenant-abc",
            "role": "user",
            "exp": int(time.time()) - 3600,  # 1 hour ago
            "iat": int(time.time()) - 7200,
        }
        token = jose_jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")
        with pytest.raises(JWTError):
            decode_token(token)

    def test_tampered_token_raises_error(self):
        """Verify tampered token (modified payload) raises JWTError."""
        payload = {"sub": "user-123", "tenant_id": "tenant-abc", "role": "user"}
        token = create_access_token(payload)

        # Tamper with the payload section
        parts = token.split(".")
        tampered = parts[0] + ".eyJmYWtlIjp0cnVlfQ." + parts[2]

        with pytest.raises(JWTError):
            decode_token(tampered)

    def test_wrong_secret_fails(self):
        """Verify token signed with a different secret cannot be decoded."""
        payload = {"sub": "user-123", "tenant_id": "tenant-abc", "role": "user"}
        token = jose_jwt.encode(payload, "wrong-secret", algorithm="HS256")
        with pytest.raises(JWTError):
            decode_token(token)

    def test_missing_sub_claim(self):
        """Verify token without sub claim can still be decoded (handled by caller)."""
        payload = {"tenant_id": "tenant-abc", "role": "user"}
        token = create_access_token(payload)
        decoded = decode_token(token)
        assert decoded.get("sub") is None


class TestRefreshToken:
    """Tests for refresh tokens (longer TTL, JTI support)."""

    def test_create_and_decode(self):
        """Verify refresh token creation and decoding."""
        payload = {"sub": "user-123", "tenant_id": "tenant-abc", "role": "user", "jti": "unique-id"}
        token = create_refresh_token(payload)
        decoded = decode_token(token)

        assert decoded["sub"] == "user-123"
        assert decoded["jti"] == "unique-id"
        assert decoded["exp"] > decoded["iat"]

    def test_expired_refresh_token_raises_error(self):
        """Verify expired refresh token raises JWTError."""
        payload = {
            "sub": "user-123",
            "tenant_id": "tenant-abc",
            "role": "user",
            "jti": "unique-id",
            "exp": int(time.time()) - 3600,
        }
        token = jose_jwt.encode(payload, settings.JWT_SECRET, algorithm="HS256")
        with pytest.raises(JWTError):
            decode_token(token)


class TestGuestToken:
    """Tests for guest tokens (used by embed widget)."""

    def test_create_and_decode(self):
        """Verify guest token creation and decoding."""
        payload = {"sub": "embed-123", "tenant_id": "tenant-abc", "type": "guest", "session_id": "sess-1"}
        token = create_guest_token(payload)
        decoded = decode_guest_token(token)

        assert decoded["sub"] == "embed-123"
        assert decoded["tenant_id"] == "tenant-abc"
        assert decoded["type"] == "guest"
        assert decoded["session_id"] == "sess-1"

    def test_guest_token_missing_claims(self):
        """Verify guest token with missing sub or tenant_id can be decoded (validated by caller)."""
        payload = {"type": "guest"}
        token = create_guest_token(payload)
        decoded = decode_guest_token(token)
        assert decoded.get("sub") is None

    def test_user_token_cannot_be_used_as_guest_token(self):
        """Verify a regular user JWT is rejected by decode_guest_token."""
        payload = {"sub": "user-123", "tenant_id": "tenant-abc", "role": "user"}
        token = create_access_token(payload)
        # Use a different guest secret so the user token cannot be decoded as guest
        with patch.object(settings, "EMBED_GUEST_TOKEN_SECRET", "different-guest-secret"):
            with pytest.raises(JWTError):
                decode_guest_token(token)

    def test_guest_token_cannot_be_used_as_user_token(self):
        """Verify a guest token is rejected by decode_token."""
        payload = {"sub": "embed-123", "tenant_id": "tenant-abc", "type": "guest"}
        token = create_guest_token(payload)
        # Use a different user secret so the guest token cannot be decoded as user
        with patch.object(settings, "JWT_SECRET", "different-user-secret"):
            with pytest.raises(JWTError):
                decode_token(token)


class TestDemoToken:
    """Tests for demo tokens (anonymous demo access)."""

    def test_create_and_decode(self):
        """Verify demo token creation and decoding."""
        payload = {"sub": "demo-tenant-id", "tenant_id": "demo-tenant-id", "type": "demo", "session_id": "sess-1"}
        token = create_demo_token(payload)
        decoded = decode_guest_token(token)

        assert decoded["sub"] == "demo-tenant-id"
        assert decoded["type"] == "demo"

    def test_demo_token_type_validation(self):
        """Verify demo token has type='demo'."""
        payload = {"sub": "demo-tenant-id", "tenant_id": "demo-tenant-id", "type": "demo"}
        token = create_demo_token(payload)
        decoded = decode_guest_token(token)
        assert decoded["type"] == "demo"

    def test_nondemo_token_rejected_by_demo_guard(self):
        """Verify a non-demo guest token is rejected by demo-type check."""
        payload = {"sub": "embed-123", "tenant_id": "tenant-abc", "type": "guest"}
        token = create_guest_token(payload)
        decoded = decode_guest_token(token)
        assert decoded["type"] != "demo"


class TestImpersonationToken:
    """Tests for administrator impersonation tokens (Issue #679)."""

    def test_create_and_decode(self):
        """Verify an impersonation token carries target and actor claims."""
        payload = {
            "sub": "target-1",
            "tenant_id": "tenant-1",
            "role": "user",
            "act": {"sub": "admin-1", "role": "admin"},
        }
        token = create_impersonation_token(payload, ttl_seconds=60)
        decoded = decode_token(token)

        assert decoded["sub"] == "target-1"
        assert decoded["tenant_id"] == "tenant-1"
        assert decoded["role"] == "user"
        assert decoded["imp"] is True
        assert decoded["act"]["sub"] == "admin-1"
        assert decoded["act"]["role"] == "admin"
        assert decoded["exp"] - decoded["iat"] == 60

    def test_default_ttl_comes_from_settings(self):
        """Verify the configured TTL is used when none is passed explicitly."""
        with patch.object(settings, "IMPERSONATION_TOKEN_TTL_SECONDS", 120):
            token = create_impersonation_token(
                {
                    "sub": "target-1",
                    "tenant_id": "tenant-1",
                    "role": "user",
                    "act": {"sub": "admin-1", "role": "admin"},
                }
            )
        decoded = decode_token(token)
        assert decoded["exp"] - decoded["iat"] == 120

    def test_requires_act_claim(self):
        """Verify a token cannot be minted without an attributable actor."""
        payload = {"sub": "target-1", "tenant_id": "tenant-1", "role": "user"}
        with pytest.raises(ValueError, match="act.sub"):
            create_impersonation_token(payload)

        payload["act"] = {"role": "admin"}
        with pytest.raises(ValueError, match="act.sub"):
            create_impersonation_token(payload)

    def test_access_token_has_no_impersonation_claims(self):
        """Verify normal access tokens are not marked as impersonation."""
        token = create_access_token(
            {"sub": "user-1", "tenant_id": "tenant-1", "role": "user"}
        )
        decoded = decode_token(token)
        assert "imp" not in decoded
        assert "act" not in decoded
