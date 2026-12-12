"""Unit tests for remote-workspace approval tokens (Issue #694)."""

import base64
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.core.encryption import (
    ed25519_sign,
    ed25519_verify,
    generate_ed25519_keypair,
)
from src.services import workspace_tokens

pytestmark = [pytest.mark.unit]


def _connection(private_b64: str):
    return SimpleNamespace(id="conn-1", approval_private_key=private_b64)


def test_hash_vectors_match_the_go_helper():
    assert workspace_tokens.canonical_command_hash(
        "exec",
        {
            "command": "rm -rf build",
            "cwd": "sub",
            "env": {"B": "2", "A": "1"},
            "timeout_seconds": 0,
        },
    ) == "b3cfcdb961cfd2fa7a2c063df1144beefe0d0ead4351c163efe064825d76c7b9"

    assert workspace_tokens.canonical_command_hash(
        "run_start",
        {"command": "sleep 1", "timeout_seconds": 30},
    ) == "2a5d0a52eb9d288f5e332709ad38896e4bacb208613bd82f759a5ebae6f2a440"

    assert workspace_tokens.canonical_command_hash(
        "exec",
        {"command": "echo <x> & rm"},
    ) == "5fdbd835a67d652be354ecadbe77d8657dd395218cf72e6f67fecd39bd3c20f0"


def test_hash_ignores_unknown_and_approval_fields():
    base = {"command": "ls", "cwd": "", "env": {}, "timeout_seconds": 0}
    with_token = {**base, "approval_token": "phub1.x.y", "session_id": "s1"}
    assert workspace_tokens.canonical_command_hash(
        "exec", base
    ) == workspace_tokens.canonical_command_hash("exec", with_token)


def test_valid_command_hash():
    assert workspace_tokens.valid_command_hash("a" * 64)
    assert not workspace_tokens.valid_command_hash("A" * 64)
    assert not workspace_tokens.valid_command_hash("short")
    assert not workspace_tokens.valid_command_hash(None)


def test_keypair_sign_verify_round_trip():
    private_b64, public_b64 = generate_ed25519_keypair()
    signature = ed25519_sign(private_b64, b"message")
    assert ed25519_verify(public_b64, b"message", signature)
    assert not ed25519_verify(public_b64, b"other", signature)


def test_mint_token_binds_the_run_connection_tool_and_hash():
    private_b64, public_b64 = generate_ed25519_keypair()
    connection = _connection(private_b64)
    args = {"command": "rm -rf build", "cwd": "sub", "env": {"A": "1"}}
    digest = workspace_tokens.canonical_command_hash("exec", args)

    minted = workspace_tokens.mint_approval_token(
        connection,
        private_key=private_b64,
        run_id="run-1",
        tool="exec",
        args=args,
        command_hash=digest,
        ttl_seconds=120,
    )
    prefix, payload_b64, signature_b64 = minted.token.split(".")
    assert prefix == workspace_tokens.TOKEN_PREFIX
    # The Go helper decodes the signature with base64.RawURLEncoding.
    assert "+" not in signature_b64 and "/" not in signature_b64
    assert "=" not in signature_b64
    # The signature is unpadded URL-safe base64, matching the Go helper's
    # base64.RawURLEncoding decode; ed25519_verify expects standard base64.
    signature_std = base64.b64encode(
        base64.urlsafe_b64decode(signature_b64 + "=" * (-len(signature_b64) % 4))
    ).decode("ascii")
    assert ed25519_verify(public_b64, payload_b64.encode("ascii"), signature_std)

    payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=="))
    assert payload["v"] == 1
    assert payload["token_id"] == minted.token_id
    assert payload["run_id"] == "run-1"
    assert payload["connection_id"] == "conn-1"
    assert payload["tool"] == "exec"
    assert payload["command_hash"] == digest
    assert payload["exp"] == int(minted.expires_at.timestamp())
    assert minted.expires_at > datetime.now(timezone.utc)


def test_mint_rejects_invalid_hash_and_missing_key():
    private_b64, _ = generate_ed25519_keypair()
    connection = _connection(private_b64)
    with pytest.raises(ValueError):
        workspace_tokens.mint_approval_token(
            connection,
            private_key=private_b64,
            run_id="run-1",
            tool="exec",
            args={"command": "ls"},
            command_hash="not-a-hash",
        )
    with pytest.raises(ValueError):
        workspace_tokens.mint_approval_token(
            _connection(""),
            private_key="",
            run_id="run-1",
            tool="exec",
            args={"command": "ls"},
            command_hash="a" * 64,
        )


def test_apply_plan_hash_vector_matches_the_go_helper():
    assert workspace_tokens.canonical_apply_plan_hash(
        "0123456789abcdef0123456789abcdef",
        "a" * 64,
        "b" * 64,
    ) == "260c94c4cf505e85b1f9ab1210d1c49eca823159bae7756cf4bdcbdb40cdd4f1"
