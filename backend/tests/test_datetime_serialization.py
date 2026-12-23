# =============================================================================
# PH Agent Hub — UTC datetime serialization tests (Issue #793)
# =============================================================================
# Covers the shared helpers in ``src.core.schemas`` and guards the sweep:
# a Pydantic model under ``src/api/`` or ``src/models/`` must not declare a
# bare ``datetime`` field, because MariaDB hands back a naive value and the
# browser would read the offset-less string as local time.
# =============================================================================

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import BaseModel

from src.core.schemas import (
    UtcDatetime,
    as_utc,
    iso_utc,
    to_naive_utc,
)

pytestmark = pytest.mark.unit

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestIsoUtc:
    def test_naive_value_is_treated_as_utc(self):
        assert (
            iso_utc(datetime(2026, 12, 21, 5, 30, 35))
            == "2026-12-21T05:30:35Z"
        )

    def test_aware_value_is_converted_to_utc(self):
        plus_two = timezone(timedelta(hours=2))
        assert (
            iso_utc(datetime(2026, 12, 21, 7, 30, 35, tzinfo=plus_two))
            == "2026-12-21T05:30:35Z"
        )

    def test_none_stays_none(self):
        assert iso_utc(None) is None


class TestAsUtc:
    def test_naive_gains_utc(self):
        value = as_utc(datetime(2026, 12, 21, 5, 30, 35))
        assert value.tzinfo is timezone.utc

    def test_aware_keeps_its_offset(self):
        plus_two = timezone(timedelta(hours=2))
        original = datetime(2026, 12, 21, 7, 30, 35, tzinfo=plus_two)
        assert as_utc(original) is original


class TestToNaiveUtc:
    def test_aware_plus_two_becomes_naive_utc(self):
        plus_two = timezone(timedelta(hours=2))
        assert to_naive_utc(
            datetime(2026, 12, 21, 7, 30, 35, tzinfo=plus_two)
        ) == datetime(2026, 12, 21, 5, 30, 35)

    def test_naive_is_unchanged(self):
        value = datetime(2026, 12, 21, 5, 30, 35)
        result = to_naive_utc(value)
        assert result == value
        assert result.tzinfo is None


# ---------------------------------------------------------------------------
# UtcDatetime as a model field type
# ---------------------------------------------------------------------------


class _Sample(BaseModel):
    created_at: UtcDatetime
    other: UtcDatetime | None = None
    label: str


class TestUtcDatetime:
    def test_json_dump_uses_z_suffix(self):
        sample = _Sample(created_at=datetime(2026, 12, 21, 5, 30, 35), label="x")
        dumped = sample.model_dump(mode="json")
        assert dumped["created_at"] == "2026-12-21T05:30:35Z"
        assert dumped["other"] is None

    def test_python_dump_keeps_a_datetime(self):
        sample = _Sample(created_at=datetime(2026, 12, 21, 5, 30, 35), label="x")
        assert sample.model_dump()["created_at"] == datetime(
            2026, 12, 21, 5, 30, 35
        )

    def test_openapi_schema_stays_date_time(self):
        schema = _Sample.model_json_schema()
        assert schema["properties"]["created_at"]["type"] == "string"
        assert schema["properties"]["created_at"]["format"] == "date-time"

    def test_accepts_both_naive_and_z_input(self):
        naive = _Sample(created_at="2026-12-21T05:30:35", label="x")
        suffixed = _Sample(created_at="2026-12-21T05:30:35Z", label="x")
        assert naive.created_at.year == 2026
        assert suffixed.created_at.year == 2026


# ---------------------------------------------------------------------------
# Guard: no bare `datetime` field on a Pydantic model in api/ or models/
# ---------------------------------------------------------------------------


def _model_datetime_fields(path: Path) -> list[str]:
    """Return ``"Class.field :: annotation"`` for bare datetime fields."""
    tree = ast.parse(path.read_text())
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [ast.unparse(base) for base in node.bases]
        if not any(
            base.split("[")[0].split(".")[-1] in {"BaseModel", "SQLModel"}
            for base in bases
        ):
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign):
                continue
            annotation = ast.unparse(stmt.annotation)
            if "datetime" not in annotation:
                continue
            if "UtcDatetime" in annotation:
                continue
            found.append(
                f"{node.name}.{ast.unparse(stmt.target)} :: {annotation}"
            )
    return found


class TestNoBareDatetimeFields:
    def test_every_model_datetime_field_is_utc_datetime(self):
        offenders: list[str] = []
        for folder in ("api", "models"):
            for path in sorted((SRC_ROOT / folder).rglob("*.py")):
                if path.name == "__init__.py":
                    continue
                for entry in _model_datetime_fields(path):
                    offenders.append(f"{path}: {entry}")
        assert not offenders, (
            "Pydantic models must type datetime fields as UtcDatetime "
            "(see src/core/schemas.py); found bare datetime in:\n"
            + "\n".join(offenders)
        )
