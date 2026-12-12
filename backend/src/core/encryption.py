# =============================================================================
# PH Agent Hub — Fernet Symmetric Encryption
# =============================================================================
# Single-module rule: ONLY this file imports `cryptography`.
# Provides encrypt/decrypt helpers, encrypted SQLAlchemy types and the Ed25519
# signing helpers used for remote-workspace approval tokens (Issue #694).
# =============================================================================

import base64

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from sqlalchemy.types import TypeDecorator, String, Text

from .config import settings


_fernet = Fernet(settings.ENCRYPTION_KEY.encode())


def encrypt(value: str) -> str:
    """Encrypt a plaintext string. Returns the Fernet token as a string."""
    return _fernet.encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    """Decrypt a Fernet token back to the original plaintext string."""
    return _fernet.decrypt(value.encode()).decode()


# ---------------------------------------------------------------------------
# Ed25519 helpers (Issue #694)
# ---------------------------------------------------------------------------
# The remote-workspace approval token is signed by the hub and verified by the
# helper.  Keys are raw 32-byte Ed25519 values encoded as base64 strings so
# they can be stored in the same encrypted-at-rest columns as other secrets and
# passed to the helper as a CLI argument (public key only).

_ED25519_RAW = serialization.Encoding.Raw
_ED25519_PRIVATE_RAW = serialization.PrivateFormat.Raw
_ED25519_PUBLIC_RAW = serialization.PublicFormat.Raw


def generate_ed25519_keypair() -> tuple[str, str]:
    """Return ``(private_b64, public_b64)`` for a fresh Ed25519 key pair."""

    private = Ed25519PrivateKey.generate()
    private_b64 = base64.b64encode(
        private.private_bytes(
            encoding=_ED25519_RAW,
            format=_ED25519_PRIVATE_RAW,
            encryption_algorithm=serialization.NoEncryption(),
        )
    ).decode("ascii")
    public_b64 = base64.b64encode(
        private.public_key().public_bytes(
            encoding=_ED25519_RAW,
            format=_ED25519_PUBLIC_RAW,
        )
    ).decode("ascii")
    return private_b64, public_b64


def _decode_b64(value: str, *, what: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception as exc:  # noqa: BLE001 - caller maps to a named error
        raise ValueError(f"{what} is not valid base64") from exc
    return raw


def ed25519_sign(private_b64: str, message: bytes) -> str:
    """Sign *message* with a base64 raw Ed25519 private key."""

    raw = _decode_b64(private_b64, what="approval private key")
    if len(raw) != 32:
        raise ValueError("approval private key must be 32 bytes")
    key = Ed25519PrivateKey.from_private_bytes(raw)
    return base64.b64encode(key.sign(message)).decode("ascii")


def ed25519_verify(public_b64: str, message: bytes, signature_b64: str) -> bool:
    """Verify a signature with a base64 raw Ed25519 public key (test helper)."""

    try:
        public_raw = _decode_b64(public_b64, what="approval public key")
        signature = _decode_b64(signature_b64, what="approval signature")
        if len(public_raw) != 32:
            return False
        Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, message)
        return True
    except Exception:  # noqa: BLE001 - any failure is an invalid signature
        return False


class EncryptedString(TypeDecorator):
    """SQLAlchemy type that transparently encrypts/decrypts string columns.

    Usage in ORM models:
        api_key = Column(EncryptedString(512))
    """

    impl = String
    cache_ok = True

    def __init__(self, length: int = 512):
        super().__init__(length)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return encrypt(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt(value)


class EncryptedText(TypeDecorator):
    """SQLAlchemy type that transparently encrypts/decrypts text columns.

    Usage in ORM models:
        api_key = Column(EncryptedText())
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return encrypt(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt(value)
