# =============================================================================
# PH Agent Hub — Repository root resolution for path-based guard tests
# =============================================================================
# The release-path and settings-registry guards assert on files outside
# ``backend/`` (.github/workflows, infrastructure/, docs/).  Inside the dev
# container only ``backend/`` is bind-mounted to /app, so
# ``Path(__file__).resolve().parents[2]`` resolves to ``/`` and every path is
# missing.  Walk up to the first directory holding the repository markers
# instead, and skip loudly when the checkout is not mounted (Issue #794).
# =============================================================================

from __future__ import annotations

from pathlib import Path

import pytest

#: Directories that exist only at the repository root.
_MARKERS: tuple[str, ...] = (".github", "infrastructure")


def find_repo_root(start: str | Path) -> Path | None:
    """Return the nearest ancestor of *start* holding every marker.

    *start* may be a directory or a file (a test module's ``__file__``).
    Returns ``None`` when no ancestor qualifies — for example inside a
    container that mounts ``backend/`` alone.
    """
    candidate = Path(start).resolve()
    if candidate.is_file():
        candidate = candidate.parent
    for path in (candidate, *candidate.parents):
        if all((path / marker).exists() for marker in _MARKERS):
            return path
    return None


def _skip_message(module_file: str) -> str:
    return (
        f"repository root is not mounted: no ancestor of {module_file} "
        f"contains {', '.join(_MARKERS)} (a backend-only container mount)"
    )


def repo_root(module_file: str) -> Path:
    """Module-level helper — skip the whole module when the root is missing."""
    root = find_repo_root(module_file)
    if root is None:
        pytest.skip(_skip_message(module_file), allow_module_level=True)
    return root


def repo_root_or_skip(module_file: str) -> Path:
    """In-test helper — skip only the calling test when the root is missing."""
    root = find_repo_root(module_file)
    if root is None:
        pytest.skip(_skip_message(module_file))
    return root
