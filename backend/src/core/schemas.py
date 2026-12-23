# =============================================================================
# PH Agent Hub — Shared Pydantic Helpers
# =============================================================================
# Utilities for distinguishing omitted vs. explicit-null fields in update
# request bodies.
# =============================================================================

from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, PlainSerializer, WithJsonSchema


def collect_update_fields(body: BaseModel, *, skip: set[str] | None = None) -> dict:
    """Return only the fields that the caller *explicitly* provided.

    This is the canonical way to build an update-kwargs dict from a Pydantic
    ``Update`` model.  It distinguishes:

    - **Field omitted** → not in the returned dict → caller wants to **keep**
      the existing value.
    - **Field sent as ``null``** → present in the dict with value ``None`` →
      caller wants to **clear** the (nullable) column.

    Internally it uses ``model_dump(exclude_unset=True)`` which is the same
    mechanism already used by ``chat.py:update_session``.

    Parameters
    ----------
    body : BaseModel
        The Pydantic model instance from the request body.
    skip : set[str] | None
        An optional set of field names that should *not* be included in the
        returned dict — for fields that need special validation outside this
        helper (e.g. ``tenant_id`` with manager-role checks).

    Returns
    -------
    dict
        A flat dict suitable for spreading as ``**update_kwargs`` into a
        service-layer update function.
    """
    fields = body.model_dump(exclude_unset=True)
    if skip:
        for key in skip:
            fields.pop(key, None)
    return fields


# =============================================================================
# UTC datetimes (Issue #793)
# =============================================================================
# MariaDB stores these columns in UTC but hands back *naive* datetimes
# (``DATETIME`` carries no zone), so Pydantic serialized them without an
# offset and the browser read the string as local time — a UTC+2 user saw
# every timestamp two hours old.
#
# ``UtcDatetime`` is the wire type for every datetime field of a response
# model: still a ``datetime`` in Python, ``...Z`` in JSON.  ``iso_utc`` does
# the same for fields typed ``str``, and ``to_naive_utc`` converts a
# user-supplied timestamp back to the naive-UTC form a MariaDB bind expects.
# =============================================================================


def as_utc(value: datetime) -> datetime:
    """Treat a naive value as UTC; keep an aware value as-is."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def to_naive_utc(value: datetime) -> datetime:
    """Naive UTC, for comparing/binding against a MariaDB ``DATETIME``."""
    return as_utc(value).astimezone(timezone.utc).replace(tzinfo=None)


def iso_utc(value: datetime | None) -> str | None:
    """UTC ISO-8601 with a trailing ``Z`` (the repo's existing convention)."""
    if value is None:
        return None
    return as_utc(value).astimezone(timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _serialize_utc(value: datetime) -> str:
    return iso_utc(value) or ""


#: A ``datetime`` that serializes to JSON as ``...Z`` (UTC ISO-8601).
#: ``when_used="json"`` keeps Python-mode dumps as ``datetime`` objects, so
#: only the wire format changes.  ``WithJsonSchema`` keeps the OpenAPI type
#: identical to a plain ``datetime`` field (``string`` / ``date-time``).
UtcDatetime = Annotated[
    datetime,
    PlainSerializer(_serialize_utc, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]
