"""Element-ref snapshot helpers (Issue #783).

Pure functions — no Playwright, no I/O — so the ref/format/hash contract is
unit-testable without launching a browser.
"""

from __future__ import annotations

import hashlib

#: Maximum number of interactive elements one snapshot may carry.  A DOM
#: snapshot is the platform's worst token sink; the cap is part of the design.
REF_CAP = 80

#: Maximum length of a single element line.
LINE_MAX_CHARS = 400


def format_lines(elements: list[dict]) -> list[str]:
    """Render the element dicts returned by the snapshot script as lines."""
    lines: list[str] = []
    for element in elements or []:
        if not isinstance(element, dict) or not element.get("ref"):
            continue
        parts = [f"[{element['ref']}]", str(element.get("tag") or "?")]
        for key, label in (
            ("type", "type"),
            ("role", "role"),
        ):
            value = str(element.get(key) or "").strip()
            if value:
                parts.append(f"{label}={value}")
        for key in ("label", "text", "value"):
            value = str(element.get(key) or "").strip()
            if value:
                parts.append(f'{key}="{value}"')
        href = str(element.get("href") or "").strip()
        if href:
            parts.append(f"href={href}")
        if element.get("disabled"):
            parts.append("disabled")
        lines.append(" ".join(parts)[:LINE_MAX_CHARS])
    return lines


def snapshot_text(elements: list[dict], max_chars: int) -> tuple[str, bool]:
    """Return ``(text, truncated)`` for *elements*, capped at *max_chars*."""
    text = "\n".join(format_lines(elements))
    limit = max(0, int(max_chars))
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def snapshot_hash(text: str) -> str:
    """Stable short digest of a snapshot, used to detect an unchanged page."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
