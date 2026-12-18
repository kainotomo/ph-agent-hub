#!/usr/bin/env python3
# =============================================================================
# PH Agent Hub — Generate docs/configuration.md from the settings registry
# =============================================================================
"""Render ``docs/configuration.md`` from ``core/settings_registry.py``.

The registry is the single source of truth (Issue #765): every environment
variable is described once and the documentation, the ``/admin/settings`` UI
and ``infrastructure/env.example`` are all derived from it.

Usage (from ``backend/``)::

    python scripts/generate_config_docs.py           # write the file
    python scripts/generate_config_docs.py --check    # exit 1 when stale

``tests/test_settings_registry.py`` runs the same check, so a stale document
fails the build instead of drifting.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from src.core.settings_registry import (  # noqa: E402
    CATEGORIES,
    SPECS_BY_CATEGORY,
    SettingSpec,
    TYPE_BOOL,
    TYPE_CSV,
    TYPE_FLOAT,
    TYPE_INT,
    TYPE_RATE_LIMIT,
    TYPE_STR,
)

REPO_ROOT = _BACKEND_DIR.parent
DOC_PATH = REPO_ROOT / "docs" / "configuration.md"
ENV_EXAMPLE_PATH = REPO_ROOT / "infrastructure" / "env.example"

#: Markers delimiting the generated tail of ``infrastructure/env.example``.
#: Everything between them is rewritten; the hand-written part above is kept
#: and only keys it does not mention yet are appended.
ENV_BEGIN = "# >>> GENERATED — Settings reference (Issue #765) — do not edit; run backend/scripts/generate_config_docs.py"
ENV_END = "# <<< END GENERATED — Settings reference"

_ENV_KEY_LINE_RE = re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]*)\s*=", re.MULTILINE)

_TYPE_LABELS = {
    TYPE_INT: "integer",
    TYPE_FLOAT: "number",
    TYPE_BOOL: "true / false",
    TYPE_STR: "text",
    TYPE_CSV: "comma-separated list",
    TYPE_RATE_LIMIT: "rate limit",
}


def _default_text(spec: SettingSpec) -> str:
    if spec.default is None:
        return "*(required)*"
    value = spec.default
    if isinstance(value, bool):
        return f"`{'true' if value else 'false'}`"
    if value == "":
        return "*(empty)*"
    text = str(value)
    if len(text) > 48:
        text = text[:45] + "..."
    return f"`{text}`"


def _escape(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _row(spec: SettingSpec, show_restart: bool) -> str:
    key = f"`{spec.key}`"
    if spec.deprecated:
        key += " *(deprecated)*"
    if spec.sensitive:
        key += " 🔒"
    cells = [
        key,
        _escape(spec.label),
        _default_text(spec),
        _TYPE_LABELS.get(spec.type, spec.type),
    ]
    if show_restart:
        cells.append("yes ⟳" if spec.restart_required else "no")
    cells.append(_escape(spec.description))
    return "| " + " | ".join(cells) + " |"


def _header(show_restart: bool) -> str:
    cells = ["Variable", "Label", "Default", "Type"]
    if show_restart:
        cells.append("Restart")
    cells.append("Description")
    lines = [
        "| " + " | ".join(cells) + " |",
        "|" + "|".join(["---"] * len(cells)) + "|",
    ]
    return "\n".join(lines)


def _category_section(category, specs: tuple[SettingSpec, ...]) -> str:
    editable = [s for s in specs if s.editable]
    env_only = [s for s in specs if not s.editable]
    restart = any(s.restart_required for s in editable)

    parts = [f"## {category.title}", "", category.description.strip(), ""]

    if editable:
        parts.append("### Editable in `/admin/settings`")
        parts.append("")
        if restart:
            parts.append(
                "A ⟳ in the *Restart* column means the value is captured when the "
                "process starts (or when a background loop starts), so it takes "
                "effect only after a restart.  Every other row applies on save."
            )
            parts.append("")
        parts.append(_header(restart))
        parts.extend(_row(s, restart) for s in editable)
        parts.append("")

    if env_only:
        parts.append("### Environment only")
        parts.append("")
        parts.append("| Variable | Label | Default | Type | Why it is not editable |")
        parts.append("|---|---|---|---|---|")
        for spec in env_only:
            key = f"`{spec.key}`"
            if spec.deprecated:
                key += " *(deprecated)*"
            if spec.sensitive:
                key += " 🔒"
            parts.append(
                "| "
                + " | ".join(
                    [
                        key,
                        _escape(spec.label),
                        _default_text(spec),
                        _TYPE_LABELS.get(spec.type, spec.type),
                        _escape(spec.reason or ""),
                    ]
                )
                + " |"
            )
        parts.append("")

    return "\n".join(parts).rstrip() + "\n"


def render_configuration_md() -> str:
    """Return the full text of ``docs/configuration.md``."""
    editable_count = sum(1 for specs in SPECS_BY_CATEGORY.values() for s in specs if s.editable)
    env_only_count = sum(1 for specs in SPECS_BY_CATEGORY.values() for s in specs if not s.editable)
    restart_count = sum(
        1 for specs in SPECS_BY_CATEGORY.values() for s in specs
        if s.editable and s.restart_required
    )
    total = editable_count + env_only_count

    lines = [
        "# Configuration Reference",
        "",
        "<!-- GENERATED FILE — do not edit by hand.",
        "     Source: backend/src/core/settings_registry.py",
        "     Regenerate: cd backend && python scripts/generate_config_docs.py -->",
        "",
        "Every environment-backed setting of PH Agent Hub is listed here.  The page "
        "is generated from `backend/src/core/settings_registry.py`, the same source "
        "that renders the **Settings → Environment** screen in `/admin/settings` "
        "and the comments in `infrastructure/env.example`, so the three can never "
        "drift apart (Issue #765).",
        "",
        f"**{total} settings** — {editable_count} editable in the admin UI "
        f"({restart_count} of them need a restart) and {env_only_count} "
        "environment-only.",
        "",
        "## How a value is resolved",
        "",
        "1. **Environment first.**  If the variable is present in the process "
        "environment (or in the `env` / `.env` file the container loads), that "
        "value wins.  The admin UI shows such a field read-only with a "
        "*set by environment* tag, and the API refuses to overwrite it.",
        "2. **Database second.**  Otherwise a row in the `app_settings` table "
        "fills the gap.  This is what the admin UI writes.",
        "3. **Registry default last.**  If neither is set, the default in this "
        "table applies.",
        "",
        "A value written from the admin UI is applied to the running process "
        "immediately; other replicas pick it up within 30 seconds (the overlay is "
        "re-read periodically), or instantly after a restart.",
        "",
        "Changing a value **requires the `admin` role** — in PH Agent Hub the "
        "roles are `admin` (installation super user), `manager` (tenant operator) "
        "and `user` (member).  Every change is written to the audit log as "
        "`settings.updated`.",
        "",
        "Restart-only rows (`⟳`) are captured when the backend process starts — "
        "rate limits bound to the route decorators, a few module-level constants "
        "in the agent runner, and background loop intervals.  Saving one stores the "
        "value and the UI shows the restart badge; it takes effect on the next "
        "restart.",
        "",
        "🔒 marks a secret.  Environment-only secrets are never returned by any "
        "API, and the license key is redacted in the audit log.",
        "",
        "## Contents",
        "",
    ]

    for category in CATEGORIES:
        lines.append(f"- [{category.title}](#{_anchor(category.title)})")
    lines.append("")

    for category in CATEGORIES:
        specs = SPECS_BY_CATEGORY[category.id]
        if not specs:
            continue
        lines.append(_category_section(category, specs))

    lines.extend(
        [
            "## See also",
            "",
            "- `infrastructure/env.example` — the same keys as a copy-paste env file.",
            "- `docs/deployment.md` — how the env file is supplied to the stack.",
            "- `docs/admin-guide.md` — the `/admin/settings` screen that edits these",
            "  values, and what a *set by environment* / *restart required* badge means.",
            "- `backend/src/core/settings_registry.py` — the machine-readable source.",
            "",
        ]
    )
    return "\n".join(lines)


def _env_line(spec: SettingSpec) -> list[str]:
    """Comment block + assignment line for one key in ``env.example``."""
    lines = [f"# {spec.label}"]
    for chunk in _wrap(spec.description, 78):
        lines.append(f"# {chunk}")
    if spec.default is None:
        lines.append("# (required — no default)")
        value = ""
    elif isinstance(spec.default, bool):
        value = "true" if spec.default else "false"
    else:
        value = str(spec.default)
    if spec.sensitive or spec.reason:
        value = "" if spec.default in (None, "") else value
    lines.append(f"# {spec.key}={value}" if value else f"# {spec.key}=")
    lines.append("")
    return lines


def _wrap(text: str, width: int) -> list[str]:
    words = text.split()
    out: list[str] = []
    line = ""
    for word in words:
        candidate = f"{line} {word}".strip()
        if len(candidate) > width and line:
            out.append(line)
            line = word
        else:
            line = candidate
    if line:
        out.append(line)
    return out


def render_env_example(current: str) -> str:
    """Return ``infrastructure/env.example`` with the generated tail refreshed.

    The hand-written part of the file (Docker Compose, nginx and seed values
    that are not ``Settings`` fields) is preserved untouched.  Only keys it
    does not mention yet are appended, so nothing is documented twice.
    """
    if ENV_BEGIN in current:
        head = current.split(ENV_BEGIN, 1)[0].rstrip("\n")
    else:
        head = current.rstrip("\n")

    mentioned = set(_ENV_KEY_LINE_RE.findall(head))

    blocks: list[str] = []
    for category in CATEGORIES:
        specs = [
            s for s in SPECS_BY_CATEGORY[category.id] if s.key not in mentioned
        ]
        if not specs:
            continue
        blocks.append(f"# --- {category.title} ---")
        blocks.append("")
        for spec in specs:
            blocks.extend(_env_line(spec))

    if not blocks:
        return head + "\n"

    body = "\n".join(
        [
            "",
            ENV_BEGIN,
            "# Every PH Agent Hub setting not documented above.  Full reference:",
            "# docs/configuration.md — generated from backend/src/core/settings_registry.py",
            "",
            *blocks,
            ENV_END,
        ]
    ).rstrip("\n")
    return head + "\n" + body + "\n"


def _anchor(title: str) -> str:
    """GitHub-style anchor for a heading."""
    out = []
    for ch in title.lower():
        if ch.isalnum() or ch == "-":
            out.append(ch)
        elif ch == " ":
            out.append("-")
    return "".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if docs/configuration.md is out of date",
    )
    args = parser.parse_args()

    rendered = render_configuration_md()
    current_env = (
        ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        if ENV_EXAMPLE_PATH.exists()
        else ""
    )
    rendered_env = render_env_example(current_env)

    if args.check:
        problems = []
        current = DOC_PATH.read_text(encoding="utf-8") if DOC_PATH.exists() else ""
        if current != rendered:
            problems.append(str(DOC_PATH))
        if current_env != rendered_env:
            problems.append(str(ENV_EXAMPLE_PATH))
        if problems:
            print(
                "Stale: " + ", ".join(problems) + " — run: cd backend && python "
                "scripts/generate_config_docs.py",
                file=sys.stderr,
            )
            return 1
        print("docs/configuration.md and infrastructure/env.example are up to date")
        return 0

    DOC_PATH.write_text(rendered, encoding="utf-8")
    print(f"Wrote {DOC_PATH} ({len(rendered)} chars)")
    ENV_EXAMPLE_PATH.write_text(rendered_env, encoding="utf-8")
    print(f"Wrote {ENV_EXAMPLE_PATH} ({len(rendered_env)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
