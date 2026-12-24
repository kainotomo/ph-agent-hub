# =============================================================================
# PH Agent Hub — Settings Registry Guard Tests (Issue #765)
# =============================================================================
"""Guards that keep the setting inventory honest.

The registry in ``src/core/settings_registry.py`` is the single source of truth
for every environment-backed setting: the ``/admin/settings`` UI, the generated
``docs/configuration.md`` and ``infrastructure/env.example`` are all derived
from it.  These tests fail the build when:

* a ``Settings`` field is added without classifying it,
* a registered default drifts away from ``config.py``,
* an environment-only key is listed without a reason,
* the generated documentation or ``env.example`` is stale,
* the coercion / validation rules stop rejecting bad input,
* the runtime overlay starts overwriting an environment-pinned value.
"""

from __future__ import annotations

import re

import pytest

from src.core.config import Settings, settings
from src.core.settings_registry import (
    CATEGORIES,
    EDITABLE_SPECS,
    SPECS,
    SPECS_BY_CATEGORY,
    TYPE_BOOL,
    TYPE_CSV,
    TYPE_INT,
    TYPE_RATE_LIMIT,
    SettingSpec,
    SettingValidationError,
    coerce_value,
    editable_keys,
    schema_entry,
    validate_updates,
)
from src.services import settings_runtime

from _repo_paths import repo_root_or_skip

# ---------------------------------------------------------------------------
# Inventory guards
# ---------------------------------------------------------------------------


def test_every_settings_field_is_registered():
    """A new Settings field must be classified (editable or env-only)."""
    fields = set(Settings.model_fields)
    registered = set(SPECS)

    missing = sorted(fields - registered)
    assert not missing, (
        "These Settings fields are not classified in "
        f"core/settings_registry.py: {missing}"
    )


def test_registry_has_no_ghost_keys():
    """A registry key that is no longer a Settings field must be removed."""
    extra = sorted(set(SPECS) - set(Settings.model_fields))
    assert not extra, f"Registered keys missing from Settings: {extra}"


def test_registry_defaults_match_config():
    """The documented default must be the value config.py really uses."""
    mismatches = []
    for key, spec in SPECS.items():
        field = Settings.model_fields[key]
        if spec.default is None and field.is_required():
            continue
        if spec.default != field.default:
            mismatches.append((key, spec.default, field.default))
    assert not mismatches, f"Registry default drift: {mismatches}"


def test_every_editable_spec_has_label_and_description():
    for spec in SPECS.values():
        assert spec.label.strip(), f"{spec.key}: empty label"
        assert len(spec.description.strip()) > 10, (
            f"{spec.key}: description must explain the setting"
        )


def test_env_only_specs_explain_why():
    """An environment-only key is a decision, and the reason is user-facing."""
    for spec in SPECS.values():
        if spec.editable:
            continue
        assert spec.reason and len(spec.reason.strip()) > 10, (
            f"{spec.key}: environment-only settings need a reason "
            "(it is rendered in the docs)"
        )


def test_specs_belong_to_a_declared_category():
    known = {c.id for c in CATEGORIES}
    for spec in SPECS.values():
        assert spec.category in known, f"{spec.key}: unknown category {spec.category}"


def test_declared_categories_are_used():
    empty = [
        c.id for c in CATEGORIES
        if not SPECS_BY_CATEGORY.get(c.id)
    ]
    assert not empty, f"Categories without any setting: {empty}"


def test_category_ids_are_unique():
    ids = [c.id for c in CATEGORIES]
    assert len(ids) == len(set(ids)), "Duplicate category id"


def test_sensitive_keys_are_never_editable():
    """A secret must not be renderable into an admin form."""
    for spec in SPECS.values():
        if spec.sensitive:
            assert not spec.editable, (
                f"{spec.key}: marked sensitive and editable — a form would "
                "expose the secret"
            )


def test_restart_required_is_only_set_on_editable_keys():
    for spec in SPECS.values():
        if spec.restart_required:
            assert spec.editable, f"{spec.key}: restart flag on an env-only key"


def test_editable_keys_helper_matches_registry():
    assert set(editable_keys()) == {s.key for s in EDITABLE_SPECS}
    assert len(editable_keys()) == len(set(editable_keys()))


def test_schema_entry_is_json_serialisable():
    import json

    for spec in EDITABLE_SPECS[:20]:
        json.dumps(schema_entry(spec))


# ---------------------------------------------------------------------------
# Coercion / validation
# ---------------------------------------------------------------------------


def _spec(type_: str, **kw) -> SettingSpec:
    return SettingSpec(
        key="TEST_KEY",
        category=CATEGORIES[0].id,
        label="Test",
        description="Test setting used by the unit tests.",
        type=type_,
        **kw,
    )


def test_coerce_bool_accepts_common_spellings():
    spec = _spec(TYPE_BOOL, default=False)
    assert coerce_value(spec, "true") is True
    assert coerce_value(spec, "TRUE") is True
    assert coerce_value(spec, "1") is True
    assert coerce_value(spec, "false") is False
    assert coerce_value(spec, "") is False
    assert coerce_value(spec, True) is True
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "maybe")


def test_coerce_int_respects_bounds():
    spec = _spec(TYPE_INT, default=1, minimum=0, maximum=10)
    assert coerce_value(spec, "5") == 5
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "-1")
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "11")
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "abc")


def test_coerce_int_rejects_fractions():
    spec = _spec(TYPE_INT, default=1)
    with pytest.raises(SettingValidationError):
        coerce_value(spec, 1.5)


def test_coerce_float():
    spec = _spec("float", default=0.5)
    assert coerce_value(spec, "0.75") == 0.75
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "x")


def test_coerce_rate_limit():
    spec = _spec(TYPE_RATE_LIMIT, default="5/minute")
    assert coerce_value(spec, "30/hour") == "30/hour"
    assert coerce_value(spec, " 10 / day ") == "10 / day"
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "five per minute")
    with pytest.raises(SettingValidationError):
        coerce_value(spec, "5/fortnight")


def test_coerce_csv_normalises_and_requires_a_value():
    spec = _spec(TYPE_CSV, default="a,b")
    assert coerce_value(spec, " text/plain , text/csv ") == "text/plain,text/csv"
    with pytest.raises(SettingValidationError):
        coerce_value(spec, " , ")


def test_validate_updates_passes_unknown_keys_through():
    """Legacy keys (currency, license_key, demo_enabled…) stay untouched."""
    out = validate_updates({"currency": "USD", "license_key": "abc"})
    assert out == {"currency": "USD", "license_key": "abc"}


def test_validate_updates_coerces_registered_keys():
    out = validate_updates({"AGENT_MAX_STEPS": "30"})
    assert out == {"AGENT_MAX_STEPS": 30}
    with pytest.raises(SettingValidationError):
        validate_updates({"AGENT_LOOP_DETECTION_ENABLED": "perhaps"})


# ---------------------------------------------------------------------------
# Runtime overlay
# ---------------------------------------------------------------------------


def _unpinned_editable_key() -> str:
    for key in editable_keys():
        if not settings_runtime.is_env_pinned(key):
            return key
    pytest.skip("every editable setting is pinned by the environment")


def test_overlay_applies_and_reverts():
    key = _unpinned_editable_key()
    spec = SPECS[key]
    original = getattr(settings, key)
    try:
        assert settings_runtime.apply_overlay({key: spec.default}) >= 0
        assert getattr(settings, key) == spec.default
        assert key in settings_runtime.applied_keys()

        # Removing the row restores the registry default.
        settings_runtime.apply_overlay({})
        assert getattr(settings, key) == spec.default
        assert key not in settings_runtime.applied_keys()
    finally:
        settings_runtime.reset_overlay()
        setattr(settings, key, original)


def test_overlay_never_overwrites_an_environment_pinned_key():
    pinned = sorted(settings_runtime.env_pinned_keys() & set(editable_keys()))
    if not pinned:
        pytest.skip("no editable setting is pinned by the environment")
    key = pinned[0]
    original = getattr(settings, key)
    try:
        settings_runtime.apply_overlay({key: "__nope__"})
        assert getattr(settings, key) == original
        assert key not in settings_runtime.applied_keys()
    finally:
        settings_runtime.reset_overlay()
        setattr(settings, key, original)


def test_overlay_ignores_unregistered_keys():
    key = "TOTALLY_UNREGISTERED_SETTING"
    assert settings_runtime.apply_overlay({key: "1"}) == 0
    assert not hasattr(settings, key)


def test_coerce_rows_drops_invalid_values():
    key = _unpinned_editable_key()
    spec = SPECS[key]
    bad = "not-a-number" if spec.type in (TYPE_INT, "float") else "\x00"
    rows = settings_runtime.coerce_rows({key: bad})
    assert key not in rows


# ---------------------------------------------------------------------------
# Schema endpoint (GET /admin/settings/schema)
# ---------------------------------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    """Just enough of an AsyncSession for ``load_overlay_rows``."""

    def __init__(self, rows):
        self._rows = rows

    async def execute(self, _stmt):
        return _FakeResult(self._rows)


class _Row:
    def __init__(self, key, value):
        self.key = key
        self.value = value


async def test_schema_contains_only_editable_fields():
    schema = await settings_runtime.build_settings_schema(_FakeDB([]))
    env_only = {k for k, s in SPECS.items() if not s.editable}

    assert schema["precedence"] == "environment"
    assert schema["refresh_seconds"] == settings_runtime.OVERLAY_REFRESH_SECONDS

    returned = {
        field["key"]
        for category in schema["categories"]
        for field in category["fields"]
    }
    assert returned == set(editable_keys())
    assert not (returned & env_only), "an environment-only key reached the UI"


async def test_schema_reports_the_value_source():
    key = _unpinned_editable_key()
    spec = SPECS[key]
    db_value = "3" if spec.type == TYPE_INT else str(spec.default)

    schema = await settings_runtime.build_settings_schema(
        _FakeDB([_Row(key, db_value)])
    )
    fields = {
        field["key"]: field
        for category in schema["categories"]
        for field in category["fields"]
    }

    assert fields[key]["source"] == "db"
    assert fields[key]["value"] == coerce_value(spec, db_value)
    for other, field in fields.items():
        if other == key:
            continue
        assert field["source"] in ("default", "env")


async def test_schema_survives_a_broken_database():
    class _BrokenDB:
        async def execute(self, _stmt):
            raise RuntimeError("database is down")

    schema = await settings_runtime.build_settings_schema(_BrokenDB())
    assert schema["categories"], "the schema must still render on a DB error"


# ---------------------------------------------------------------------------
# Generated artefacts
# ---------------------------------------------------------------------------

_ENV_KEY_RE = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", re.MULTILINE)


def test_configuration_md_is_generated_and_current():
    from scripts.generate_config_docs import render_configuration_md

    doc_path = repo_root_or_skip(__file__) / "docs" / "configuration.md"
    assert doc_path.exists(), (
        "docs/configuration.md is missing — run "
        "`cd backend && python scripts/generate_config_docs.py`"
    )
    assert doc_path.read_text(encoding="utf-8") == render_configuration_md(), (
        "docs/configuration.md is stale — run "
        "`cd backend && python scripts/generate_config_docs.py`"
    )


def test_env_example_documents_every_setting():
    from scripts.generate_config_docs import render_env_example

    env_example = repo_root_or_skip(__file__) / "infrastructure" / "env.example"
    text = env_example.read_text(encoding="utf-8")
    documented = set(_ENV_KEY_RE.findall(text))
    missing = sorted(set(SPECS) - documented)
    assert not missing, (
        f"infrastructure/env.example does not document: {missing} — run "
        "`cd backend && python scripts/generate_config_docs.py`"
    )
    assert text == render_env_example(text), (
        "the generated tail of infrastructure/env.example is stale — run "
        "`cd backend && python scripts/generate_config_docs.py`"
    )


def test_docs_mark_restart_required_keys():
    from scripts.generate_config_docs import render_configuration_md

    rendered = render_configuration_md()
    restart_keys = [s.key for s in EDITABLE_SPECS if s.restart_required]
    assert restart_keys, "expected at least one restart-required setting"
    for key in restart_keys:
        assert f"`{key}`" in rendered
