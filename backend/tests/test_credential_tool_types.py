# =============================================================================
# PH Agent Hub — Credential-Bearing Tool Type Guardrails (Issue #723)
# =============================================================================
# Issue #723: the "which tool types carry per-user credentials" list was
# duplicated in several places and ``github`` was missing from two of them, so
# a connected GitHub PAT was never loaded on the auto-select path.
#
# These tests fail if the single owner (``src.core.tool_types``) drifts from
# the tool factory signatures or from the ``user_credentials=`` dispatch in
# ``runner._build_tool_callables``.
# =============================================================================

import importlib
import inspect
import re
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
RUNNER_PATH = BACKEND_DIR / "src" / "agents" / "runner.py"
SESSION_SERVICE_PATH = BACKEND_DIR / "src" / "services" / "session_service.py"

#: Credential-bearing tool type → (module, factory) that accepts
#: ``user_credentials``.
FACTORY_BY_TYPE: dict[str, tuple[str, str]] = {
    "email": ("src.tools.email", "build_email_tools"),
    "calendar": ("src.tools.calendar", "build_calendar_tools"),
    "tasks": ("src.tools.tasks", "build_tasks_tools"),
    "erpnext": ("src.tools.erpnext", "build_erpnext_tools"),
    "github": ("src.tools.github", "build_github_tools"),
}


def _dispatch_branches_with_user_credentials() -> set[str]:
    """Return the tool types whose ``_build_tool_callables`` branch passes
    ``user_credentials`` to the factory."""
    source = RUNNER_PATH.read_text(encoding="utf-8")
    start = source.index("async def _build_tool_callables(")
    end = source.index("async def _build_erpnext_callables(")
    body = source[start:end]

    parts = re.split(r'(?:if|elif) tool\.type == "([a-z_]+)":', body)
    # parts = [preamble, type1, body1, type2, body2, ...]
    branches = zip(parts[1::2], parts[2::2])
    return {
        tool_type
        for tool_type, branch_body in branches
        if "user_credentials" in branch_body
    }


class TestCredentialToolTypes:
    """Guardrails for ``core.tool_types.CREDENTIAL_TOOL_TYPES``."""

    def test_credential_set_matches_runner_dispatch(self):
        """Every type whose dispatch branch passes ``user_credentials`` is in
        ``CREDENTIAL_TOOL_TYPES``, and vice versa."""
        from src.core.tool_types import CREDENTIAL_TOOL_TYPES

        assert _dispatch_branches_with_user_credentials() == set(
            CREDENTIAL_TOOL_TYPES
        )

    def test_every_credential_type_has_a_factory_taking_user_credentials(self):
        """Each credential type maps to a factory whose signature accepts
        ``user_credentials``."""
        from src.core.tool_types import CREDENTIAL_TOOL_TYPES

        assert set(FACTORY_BY_TYPE) == set(CREDENTIAL_TOOL_TYPES)
        for tool_type, (module_name, func_name) in FACTORY_BY_TYPE.items():
            module = importlib.import_module(module_name)
            factory = getattr(module, func_name)
            assert "user_credentials" in inspect.signature(factory).parameters, (
                f"{module_name}.{func_name} ({tool_type}) must accept "
                "user_credentials"
            )

    def test_sets_are_subsets_of_valid_tool_types(self):
        from src.core.tool_types import (
            CREDENTIAL_TOOL_TYPES,
            PERSONAL_ACCOUNT_TOOL_TYPES,
        )
        from src.services.tool_service import VALID_TOOL_TYPES

        assert set(CREDENTIAL_TOOL_TYPES) <= set(VALID_TOOL_TYPES)
        assert set(PERSONAL_ACCOUNT_TOOL_TYPES) <= set(VALID_TOOL_TYPES)

    def test_personal_set_is_subset_of_credential_set(self):
        from src.core.tool_types import (
            CREDENTIAL_TOOL_TYPES,
            PERSONAL_ACCOUNT_TOOL_TYPES,
        )

        assert set(PERSONAL_ACCOUNT_TOOL_TYPES) <= set(CREDENTIAL_TOOL_TYPES)

    def test_github_is_credential_bearing_and_pinnable(self):
        from src.core.tool_types import (
            CREDENTIAL_TOOL_TYPES,
            PERSONAL_ACCOUNT_TOOL_TYPES,
        )

        assert "github" in CREDENTIAL_TOOL_TYPES
        assert "github" in PERSONAL_ACCOUNT_TOOL_TYPES
        # ERPNext stays credential-bearing but not pinnable (one instance).
        assert "erpnext" in CREDENTIAL_TOOL_TYPES
        assert "erpnext" not in PERSONAL_ACCOUNT_TOOL_TYPES

    def test_runner_and_session_service_expose_the_same_personal_set(self):
        from src.agents import runner
        from src.core.tool_types import (
            CREDENTIAL_TOOL_TYPES,
            PERSONAL_ACCOUNT_TOOL_TYPES,
        )
        from src.services import session_service

        assert runner._PERSONAL_ACCOUNT_TOOL_TYPES == PERSONAL_ACCOUNT_TOOL_TYPES
        assert (
            session_service.PERSONAL_ACCOUNT_TOOL_TYPES
            == PERSONAL_ACCOUNT_TOOL_TYPES
        )
        assert set(runner._PERSONAL_ACCOUNT_TOOL_TYPES) <= set(
            CREDENTIAL_TOOL_TYPES
        )

    def test_no_module_keeps_an_inline_credential_type_literal(self):
        """The bug in #723 was a stale inline ``email, calendar, tasks``
        literal; no backend module may keep one."""
        for path in (RUNNER_PATH, SESSION_SERVICE_PATH):
            source = path.read_text(encoding="utf-8")
            assert '"email", "calendar", "tasks"' not in source, (
                f"{path.name} still contains an inline credential tool-type "
                "literal — use core.tool_types instead"
            )
