# =============================================================================
# PH Agent Hub — Subagent Wiring Tests (Issue #574)
# =============================================================================

import asyncio
import json
from types import SimpleNamespace

import pytest

import src.agents.runner as runner_mod
from src.agents.runner import (
    _append_subagent_delegates,
    _wrap_tools_with_output_cap,
)
from src.tools import subagent as subagent_mod

pytestmark = [pytest.mark.unit]


def _row(name="Researcher", row_id="row-1", config=None):
    return SimpleNamespace(
        id=row_id,
        name=name,
        description="Research things.",
        config=config
        or {"instructions": "You research.", "model_role": "@general"},
        approval_required=False,
    )


def test_append_delegates_appends_marked_tool():
    pool = [SimpleNamespace(name="web_search", approval_mode="never_require")]
    _append_subagent_delegates(
        pool,
        [_row()],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )

    assert [c.name for c in pool] == ["web_search", "delegate_to_researcher"]
    delegate = pool[-1]
    assert delegate._delegate_tool is True
    assert delegate._subagent_row_id == "row-1"
    assert delegate._subagent_timeout_s > 0


def test_append_delegates_no_rows_is_noop():
    pool = [SimpleNamespace(name="web_search")]
    _append_subagent_delegates(
        pool, [], tenant_id="t1", session_id="s1", session_data={"id": "s1"},
    )
    assert len(pool) == 1


def test_append_delegates_uses_unique_names():
    pool: list = []
    _append_subagent_delegates(
        pool,
        [_row("Researcher", "row-1"), _row("Researcher", "row-2")],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )
    names = [c.name for c in pool]
    assert names == ["delegate_to_researcher", "delegate_to_researcher_row_2"]
    assert len(set(names)) == 2


def test_append_delegates_row_timeout_is_honoured():
    pool: list = []
    _append_subagent_delegates(
        pool,
        [_row(config={"instructions": "i", "model_role": "@general", "timeout_s": 42})],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )
    assert pool[0]._subagent_timeout_s == 42


async def test_delegate_child_pool_excludes_siblings_and_approval(monkeypatch):
    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "child answer", {"tokens_in": 1, "tokens_out": 2}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)

    approval_gated = SimpleNamespace(
        name="send_email", approval_mode="always_require"
    )
    sibling_delegate = SimpleNamespace(
        name="delegate_to_other",
        _delegate_tool=True,
        approval_mode="never_require",
    )
    pool = [
        SimpleNamespace(name="web_search", approval_mode="never_require"),
        approval_gated,
        sibling_delegate,
    ]

    _append_subagent_delegates(
        pool,
        [_row()],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )
    delegate = pool[-1]

    ctx = SimpleNamespace(metadata={"call_id": "call-9"})
    result = await delegate.func(ctx, task="Do the thing")

    assert result.startswith("child answer")
    assert "subagent child_id:" in result
    assert [t.name for t in captured["child_pool"]] == ["web_search"]
    assert captured["omitted"] == ["send_email"]
    assert captured["parent_call_id"] == "call-9"
    assert captured["delegate_name"] == "delegate_to_researcher"
    assert captured["tenant_id"] == "t1"
    assert captured["session_id"] == "s1"
    assert captured["grant"] == "off"
    assert captured["approval_withheld"] == ["send_email"]


async def test_delegate_forwards_workspace_grant(monkeypatch):
    """Issue #778 — the persona grant is forwarded, clamped by the session."""
    from src.agents import workspace_gate

    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "ok", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)

    pool = [SimpleNamespace(name="web_search", approval_mode="never_require")]
    _append_subagent_delegates(
        pool,
        [_row(config={
            "instructions": "i",
            "model_role": "@general",
            "workspace_grant": "full",
        })],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )

    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="s1",
        user_id="user-1",
        tenant_id="t1",
        is_temporary=False,
        user_message="t",
        access="full",
    )
    try:
        await pool[-1].func(SimpleNamespace(metadata={"call_id": "c"}), task="t")
    finally:
        workspace_gate.reset_run_context(token)

    assert captured["grant"] == "full"


async def test_delegate_exception_returns_structured_error_with_partial(monkeypatch):
    async def _boom(**kwargs):
        kwargs["partial_sink"].append("partial work ")
        raise RuntimeError("boom")

    monkeypatch.setattr(subagent_mod, "_run_child", _boom)

    pool = [SimpleNamespace(name="web_search", approval_mode="never_require")]
    _append_subagent_delegates(
        pool,
        [_row()],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )

    result = await pool[-1].func(
        SimpleNamespace(metadata={"call_id": "c"}), task="t"
    )

    payload = json.loads(result)
    assert payload["reason"] == "child_error"
    assert payload["partial_output"] == "partial work "
    assert "boom" in payload["error"]


async def test_delegate_tool_deny_is_subtractive(monkeypatch):
    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "ok", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)

    pool = [
        SimpleNamespace(name="web_search", approval_mode="never_require"),
        SimpleNamespace(name="fetch_url", approval_mode="never_require"),
    ]
    _append_subagent_delegates(
        pool,
        [_row(config={"instructions": "i", "model_role": "@general", "tool_deny": ["fetch_url", "absent_tool"]})],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
    )

    await pool[-1].func(SimpleNamespace(metadata={"call_id": "c"}), task="t")

    assert [t.name for t in captured["child_pool"]] == ["web_search"]
    assert captured["omitted"] == ["fetch_url"]


async def test_wrap_gives_delegates_a_longer_timeout(monkeypatch):
    monkeypatch.setattr(runner_mod, "TOOL_EXECUTION_TIMEOUT", 0.01)

    async def _slow():
        await asyncio.sleep(0.05)
        return "done"

    plain = SimpleNamespace(name="plain", func=_slow)
    delegate = SimpleNamespace(
        name="delegate_to_x",
        func=_slow,
        _delegate_tool=True,
        _subagent_timeout_s=0,
    )

    wrapped = _wrap_tools_with_output_cap([plain, delegate], context_length=8000)
    plain_result = await wrapped[0].func()
    delegate_result = await wrapped[1].func()

    assert isinstance(plain_result, dict)
    assert "timed out" in plain_result["error"]
    assert delegate_result == "done"


def test_delegate_build_failure_records_diagnostic(monkeypatch):
    """Issue #635 — a failed build is a named diagnostic, not a silent log."""
    def _boom(**kwargs):
        raise RuntimeError("bad persona config")

    monkeypatch.setattr(subagent_mod, "build_subagent_delegate", _boom)

    pool: list = []
    diagnostics: list[dict] = []
    _append_subagent_delegates(
        pool,
        [_row()],
        tenant_id="t1",
        session_id="s1",
        session_data={"id": "s1"},
        diagnostics=diagnostics,
    )

    assert pool == []
    assert diagnostics == [
        {
            "code": "subagent_delegate_build_failed",
            "tool_id": "row-1",
            "tool_name": "Researcher",
            "message": "bad persona config",
        }
    ]


def test_diagnostic_events_are_warning_frames():
    """The streaming path turns diagnostics into `warning` SSE frames."""
    import json

    from src.agents.runner import _diagnostic_events

    events = _diagnostic_events(
        [{"code": "subagent_delegate_build_failed", "message": "boom"}],
        session_id="s1",
        message_id="m1",
    )

    assert len(events) == 1
    assert events[0]["event"] == "warning"
    payload = json.loads(events[0]["data"])
    assert payload["code"] == "subagent_delegate_build_failed"
    assert payload["session_id"] == "s1"
    assert payload["message_id"] == "m1"
