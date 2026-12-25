"""Ref-map / snapshot formatting tests (Issue #783).

Pure functions only — no Playwright.
"""

from __future__ import annotations

from app import refs


def _el(ref="e1", **kw):
    base = {"ref": ref, "tag": "a", "text": "Home", "href": "/home"}
    base.update(kw)
    return base


def test_format_lines_renders_ref_tag_and_fields():
    lines = refs.format_lines([_el()])
    assert lines == ['[e1] a text="Home" href=/home']


def test_format_lines_skips_entries_without_a_ref():
    assert refs.format_lines([{"tag": "a"}, _el("e2"), "not-a-dict"]) == [
        '[e2] a text="Home" href=/home'
    ]


def test_format_lines_includes_type_role_value_and_disabled():
    line = refs.format_lines(
        [
            _el(
                "e3",
                tag="input",
                type="text",
                role="textbox",
                value="q",
                disabled=True,
            )
        ]
    )[0]
    assert "[e3]" in line
    assert "type=text" in line
    assert "role=textbox" in line
    assert 'value="q"' in line
    assert line.endswith("disabled")


def test_format_lines_truncates_a_long_line():
    line = refs.format_lines([_el(text="x" * 1000)])[0]
    assert len(line) <= refs.LINE_MAX_CHARS


def test_snapshot_text_reports_truncation():
    elements = [_el(f"e{i}", text="y" * 100) for i in range(1, 20)]
    text, truncated = refs.snapshot_text(elements, 200)
    assert truncated
    assert len(text) == 200

    full, truncated_again = refs.snapshot_text(elements, 100_000)
    assert not truncated_again
    assert full.count("[e") == 19


def test_snapshot_text_of_no_elements_is_empty():
    assert refs.snapshot_text([], 100) == ("", False)


def test_snapshot_hash_is_stable_and_differs_on_change():
    a = refs.snapshot_hash("[e1] a text=\"x\"")
    b = refs.snapshot_hash("[e1] a text=\"x\"")
    c = refs.snapshot_hash("[e1] a text=\"y\"")
    assert a == b
    assert a != c
    assert len(a) == 16


def test_ref_cap_is_a_small_constant():
    assert 0 < refs.REF_CAP <= 100
