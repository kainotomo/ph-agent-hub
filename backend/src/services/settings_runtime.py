# =============================================================================
# PH Agent Hub — Runtime Settings Overlay (Issue #765)
# =============================================================================
"""Apply the ``app_settings`` overlay onto the ``settings`` singleton.

Why mutate the singleton
------------------------
``src/core/config.py`` is the single source of truth and is imported by 266
call sites (some through ``getattr(settings, "X", default)``).  Instead of
threading a lookup through every one of them, the overlay **writes the
resolved value onto the ``settings`` object**, so every existing call site
keeps working unchanged and picks up the new value on its next read.

Precedence
----------
**An explicitly configured environment variable wins; the database only fills
the gaps.**  A key present in ``settings.model_fields_set`` was supplied by the
environment (or ``.env``) and is never overwritten here.  The UI renders those
fields read-only with a "set by environment" tag, so the screen never lies
about what it can change.

Propagation
-----------
Every backend process re-reads the (small) ``app_settings`` table every
``OVERLAY_REFRESH_SECONDS`` seconds and on every save from the settings API,
which keeps multiple replicas in sync without a pub/sub channel.  The single
round-trip every 30 s is negligible next to the agent loop traffic.

Restart-required values
-----------------------
A handful of registered keys are captured at import time (slowapi decorators,
module-level constants in ``agents/runner.py``) or when a background loop
starts.  They carry ``restart_required=True`` in the registry: the overlay
still stores and applies them, but the UI shows a badge saying a restart is
needed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import select

from ..core.config import settings
from ..core.settings_registry import (
    CATEGORIES,
    SPECS,
    SPECS_BY_CATEGORY,
    SettingSpec,
    SettingValidationError,
    coerce_value,
    editable_keys,
    schema_entry,
)
from ..db.orm.app_settings import AppSetting

logger = logging.getLogger(__name__)

#: How often each process re-reads the overlay from the database.
OVERLAY_REFRESH_SECONDS = 30

#: Keys supplied by the environment / ``.env`` at import time.  Frozen: the
#: ``Settings`` object is constructed once, so this never changes at runtime.
_ENV_PINNED: frozenset[str] = frozenset(settings.model_fields_set)

#: What the overlay last wrote, so a deleted row can be reverted.
_APPLIED: dict[str, Any] = {}

_EDITABLE_KEYS: tuple[str, ...] = editable_keys()


# ---------------------------------------------------------------------------
# Environment pinning
# ---------------------------------------------------------------------------


def env_pinned_keys() -> frozenset[str]:
    """Keys that came from the environment (or ``.env``) at startup."""
    return _ENV_PINNED


def is_env_pinned(key: str) -> bool:
    return key in _ENV_PINNED


# ---------------------------------------------------------------------------
# Applying the overlay
# ---------------------------------------------------------------------------


def apply_overlay(values: dict[str, Any]) -> int:
    """Write *values* onto the ``settings`` singleton.

    Environment-pinned keys are skipped.  Keys that were applied by an earlier
    call but are absent from *values* are restored to their registry default,
    so removing a row from ``app_settings`` really does revert the setting.
    Returns the number of values applied.
    """
    for key in list(_APPLIED):
        if key in values:
            continue
        spec = SPECS.get(key)
        if spec is not None and key not in _ENV_PINNED:
            setattr(settings, key, spec.default)
        _APPLIED.pop(key, None)

    applied = 0
    for key, value in values.items():
        if key in _ENV_PINNED or key not in SPECS:
            continue
        setattr(settings, key, value)
        _APPLIED[key] = value
        applied += 1
    return applied


def reset_overlay() -> None:
    """Drop every value the overlay applied (used by tests)."""
    apply_overlay({})


def applied_keys() -> tuple[str, ...]:
    """Keys currently overridden by the database overlay."""
    return tuple(_APPLIED)


# ---------------------------------------------------------------------------
# Reading the overlay
# ---------------------------------------------------------------------------


async def load_overlay_rows(db: Any) -> dict[str, str]:
    """Read the raw ``app_settings`` rows for registered editable keys."""
    if not _EDITABLE_KEYS:
        return {}
    result = await db.execute(
        select(AppSetting).where(AppSetting.key.in_(_EDITABLE_KEYS))
    )
    return {
        row.key: row.value
        for row in result.scalars().all()
        if row.value is not None
    }


def coerce_rows(rows: dict[str, str]) -> dict[str, Any]:
    """Coerce raw stored strings, dropping values that fail validation."""
    values: dict[str, Any] = {}
    for key, raw in rows.items():
        spec = SPECS.get(key)
        if spec is None or not spec.editable:
            continue
        try:
            values[key] = coerce_value(spec, raw)
        except SettingValidationError as exc:
            # A hand-edited or stale row must never break the process: log it
            # and fall back to the default for that key.
            logger.warning("Ignoring invalid stored setting: %s", exc)
    return values


async def refresh_settings_overlay(db: Any) -> int:
    """Read the overlay from *db* and apply it.  Never raises."""
    try:
        rows = await load_overlay_rows(db)
    except Exception:  # pragma: no cover - defensive: DB hiccup at startup
        logger.warning("Could not read the settings overlay", exc_info=True)
        return 0
    return apply_overlay(coerce_rows(rows))


async def overlay_refresh_loop() -> None:
    """Background task: keep the overlay in sync across replicas."""
    from ..db.base import AsyncSessionLocal

    while True:
        await asyncio.sleep(OVERLAY_REFRESH_SECONDS)
        try:
            async with AsyncSessionLocal() as db:
                await refresh_settings_overlay(db)
        except Exception:  # pragma: no cover - best effort
            logger.debug("Settings overlay refresh failed", exc_info=True)


# ---------------------------------------------------------------------------
# Effective values & schema
# ---------------------------------------------------------------------------


def _effective(spec: SettingSpec, rows: dict[str, str]) -> tuple[str, Any]:
    """Return ``(source, value)`` for one spec.

    ``source`` is ``"env"`` (pinned by the environment), ``"db"`` (stored in
    ``app_settings``) or ``"default"``.
    """
    if spec.key in _ENV_PINNED:
        return "env", getattr(settings, spec.key, spec.default)
    raw = rows.get(spec.key)
    if raw is not None:
        try:
            return "db", coerce_value(spec, raw)
        except SettingValidationError:
            pass
    return "default", spec.default


async def build_settings_schema(db: Any) -> dict[str, Any]:
    """Schema + current value of every editable setting, grouped by category.

    Environment-only keys are deliberately **not** included: no secret ever
    reaches this endpoint.  They are documented in ``docs/configuration.md``
    instead.
    """
    try:
        rows = await load_overlay_rows(db)
    except Exception:  # pragma: no cover - defensive
        logger.warning("Could not read the settings overlay", exc_info=True)
        rows = {}

    categories: list[dict[str, Any]] = []
    for category in CATEGORIES:
        fields: list[dict[str, Any]] = []
        for spec in SPECS_BY_CATEGORY[category.id]:
            if not spec.editable:
                continue
            entry = schema_entry(spec)
            source, value = _effective(spec, rows)
            entry["value"] = value
            entry["source"] = source
            fields.append(entry)
        if not fields:
            continue
        categories.append(
            {
                "id": category.id,
                "title": category.title,
                "description": category.description,
                "fields": fields,
            }
        )

    return {
        "precedence": "environment",
        "refresh_seconds": OVERLAY_REFRESH_SECONDS,
        "categories": categories,
    }
