# =============================================================================
# PH Agent Hub — Remote Workspace Approval Tokens (Issue #694)
# =============================================================================
# The hub mints a short-lived Ed25519 token for an approved destructive
# command; the helper verifies it before executing.  Tokens are bound to
# ``(run_id, connection_id, tool, command_hash)`` and expire quickly.
#
# The private key is stored encrypted per connection; only the public key is
# passed to the helper.  Nothing here logs or returns the private key or a
# minted token value.
# =============================================================================

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.config import settings
from ..core.encryption import ed25519_sign, generate_ed25519_keypair
from ..db.orm.workspace_connections import WorkspaceConnection

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "phub1"
_COMMAND_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
@dataclass(frozen=True)
class MintedToken:
    token: str
    token_id: str
    command_hash: str
    expires_at: datetime


def normalize_command_args(args: dict | None) -> dict:
    """Return the hash-relevant fields of an ``exec``/``run_start`` request."""

    data = args if isinstance(args, dict) else {}
    env = data.get("env")
    if not isinstance(env, dict):
        env = {}
    try:
        timeout = int(data.get("timeout_seconds") or 0)
    except (TypeError, ValueError):
        timeout = 0
    return {
        "tool": "",
        "command": str(data.get("command") or ""),
        "cwd": str(data.get("cwd") or ""),
        "env": [[str(key), "" if value is None else str(value)] for key, value in sorted(env.items())],
        "timeout_seconds": timeout,
    }


def canonical_command_hash(tool: str, args: dict | None) -> str:
    """SHA-256 of the canonical exact-command representation.

    Keep this byte-for-byte compatible with the Go helper's
    ``approval.HashCommand``.  Python and Go both emit compact JSON with the
    field order tool, command, cwd, env, timeout_seconds; Go must disable HTML
    escaping (``SetEscapeHTML(false)``).
    """

    normalized = normalize_command_args(args)
    normalized["tool"] = tool
    payload = json.dumps(
        normalized,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def valid_command_hash(value: str | None) -> bool:
    return bool(value and _COMMAND_HASH_RE.match(value))


def canonical_apply_plan_hash(
    plan_id: str,
    plan_sha256: str,
    expected_sha256: str,
) -> str:
    """SHA-256 of the one ``apply_plan`` request.

    The plan hash covers the exact proposed content; this hash binds the
    approval token to that plan and to the pre-image the user reviewed.  Keep
    it byte-for-byte compatible with the Go helper's
    ``approval.HashApplyPlan``.
    """

    payload = {
        "tool": "apply_plan",
        "plan_id": str(plan_id),
        "plan_sha256": str(plan_sha256),
        "expected_sha256": str(expected_sha256),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def get_or_create_approval_keypair(
    connection: WorkspaceConnection,
) -> tuple[str, str]:
    """Return ``(private_b64, public_b64)`` for *connection*.

    New connections get a key pair at creation.  Pre-#694 rows are backfilled
    lazily with a row lock so two concurrent runs cannot rotate the key while
    the other is minting a token.

    Important: this function deliberately does **not** assign the generated
    values back onto the caller's ORM instance.  The caller's session may be
    inside a long agent transaction; marking the row dirty there makes a
    later autoflush UPDATE race the separate backfill transaction and fail
    with MariaDB 1020 ("record has changed since last read").  The caller only
    needs the returned values; the next request loads the row fresh.
    """

    if connection.approval_private_key and connection.approval_public_key:
        return connection.approval_private_key, connection.approval_public_key

    from ..db.base import AsyncSessionLocal
    from ..db.orm.workspace_connections import WorkspaceConnection as _Connection

    async with AsyncSessionLocal() as key_db:
        result = await key_db.execute(
            select(_Connection)
            .where(_Connection.id == connection.id)
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise ValueError("workspace connection no longer exists")
        if not row.approval_private_key or not row.approval_public_key:
            private_b64, public_b64 = generate_ed25519_keypair()
            row.approval_private_key = private_b64
            row.approval_public_key = public_b64
            await key_db.commit()
        else:
            private_b64 = row.approval_private_key
            public_b64 = row.approval_public_key

    return private_b64, public_b64


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_approval_token(
    connection: WorkspaceConnection,
    *,
    private_key: str,
    run_id: str,
    tool: str,
    args: dict | None,
    command_hash: str,
    ttl_seconds: int | None = None,
) -> MintedToken:
    """Mint a token for one approved command.

    The caller must already have ensured the connection key pair (see
    :func:`get_or_create_approval_keypair`).  The token value is never logged.
    """

    if not private_key:
        raise ValueError("approval key pair is not initialised")

    if not valid_command_hash(command_hash):
        raise ValueError("command_hash must be a 64-character lowercase sha256")

    ttl = int(ttl_seconds or settings.WORKSPACE_APPROVAL_TOKEN_TTL_SECONDS)
    if ttl <= 0:
        ttl = 300
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)
    token_id = str(uuid.uuid4())

    payload = {
        "v": 1,
        "token_id": token_id,
        "run_id": str(run_id),
        "connection_id": str(connection.id),
        "tool": str(tool),
        "command_hash": command_hash,
        "exp": int(expires_at.timestamp()),
    }
    payload_b64 = _b64url(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signature_std = ed25519_sign(
        private_key, payload_b64.encode("ascii")
    )
    # ed25519_sign returns standard base64; the helper decodes the token with
    # unpadded URL-safe base64 (the same encoding as the payload).
    signature_b64 = _b64url(base64.b64decode(signature_std))
    token = f"{TOKEN_PREFIX}.{payload_b64}.{signature_b64}"
    return MintedToken(
        token=token,
        token_id=token_id,
        command_hash=command_hash,
        expires_at=expires_at,
    )
