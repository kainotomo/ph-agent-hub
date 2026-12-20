import json
from types import SimpleNamespace

import pytest

import src.tools.subagent as subagent_mod
from src.tools.subagent import (
    _build_child_pool,
    _slugify,
    build_delegate_tool_name,
    build_subagent_delegate,
)

pytestmark = [pytest.mark.unit]


def _tool(name, **kw):
    return SimpleNamespace(
        id=kw.pop("id", "abc12345"),
        name=name,
        description=kw.pop("description", f"{name} tool"),
        config=kw.pop("config", None),
        approval_required=kw.pop("approval_required", False),
        **kw
    )


def _member(name, **kw):
    return SimpleNamespace(name=name, **kw)


def _delegate_for(tool, **kw):
    """Build a delegate tool, filling in the required run context."""
    kw.setdefault("tenant_id", "t1")
    kw.setdefault("session_id", "s1")
    kw.setdefault("pool", [])
    return build_subagent_delegate(tool=tool, **kw)


def test_slugify_basic():
    assert _slugify("Web Researcher") == "web_researcher"
    assert _slugify("A/B  C!") == "a_b_c"
    assert _slugify("") == "subagent"
    assert _slugify("!!!") == "subagent"


def test_slugify_truncates():
    assert len(_slugify("x" * 100)) == 40


def test_delegate_name_no_used_names():
    assert build_delegate_tool_name("Web Researcher", "abc12345", None) == "delegate_to_web_researcher"


def test_delegate_name_free_when_not_used():
    assert build_delegate_tool_name("Web Researcher", "abc12345", {"other"}) == "delegate_to_web_researcher"


def test_delegate_name_collision_suffix():
    assert build_delegate_tool_name("Web Researcher", "abc12345", {"delegate_to_web_researcher"}) == "delegate_to_web_researcher_abc123"


def test_delegate_name_double_collision():
    used_names = {"delegate_to_web_researcher", "delegate_to_web_researcher_abc123"}
    assert build_delegate_tool_name("Web Researcher", "abc12345", used_names) == "delegate_to_web_researcher_abc123_2"


def test_child_pool_excludes_delegate_denied_and_approval():
    pool = [
        _member("keep_a"),
        _member("delegate_to_x", _delegate_tool=True),
        _member("denied_one"),
        _member("needs_approval", approval_mode="always_require"),
        _member("keep_b"),
    ]
    selection = _build_child_pool(pool, ["denied_one"])
    assert [t.name for t in selection.tools] == ["keep_a", "keep_b"]
    assert selection.omitted == ["denied_one", "needs_approval"]
    assert selection.approval_withheld == ["needs_approval"]


def test_child_pool_unknown_deny_is_noop():
    selection = _build_child_pool([_member("keep_a")], ["not_present"])
    assert [t.name for t in selection.tools] == ["keep_a"]
    assert selection.omitted == []


def test_child_pool_ignores_non_string_deny():
    selection = _build_child_pool([_member("keep_a")], [123, None, "keep_a"])
    assert selection.tools == []
    assert selection.omitted == ["keep_a"]


def test_child_pool_empty_pool():
    selection = _build_child_pool([], None)
    assert selection.tools == []
    assert selection.omitted == []


def _workspace_container(functions, name="workspace_conn1"):
    return SimpleNamespace(
        name=name,
        _phub_workspace_connection_id="conn-1",
        _phub_workspace_meta={"id": "conn-1", "review_mode": "destructive"},
        _functions=list(functions),
    )


def _remote_fn(remote, *, capable=True, approval_mode="never_require"):
    fn = SimpleNamespace(
        name=f"workspace_{remote}",
        approval_mode=approval_mode,
        additional_properties={"_mcp_remote_name": remote},
    )
    if capable:
        fn._phub_workspace_gate = True
        fn._phub_approval_capable = True
    return fn


def _workspace_pool():
    return [
        _workspace_container(
            [
                _remote_fn("read_file", capable=False),
                _remote_fn("write_file"),
                _remote_fn("exec"),
            ]
        )
    ]


def test_workspace_container_is_expanded_and_gated_tools_withheld_for_grant_off():
    selection = _build_child_pool(_workspace_pool(), None, "off")
    assert [t.name for t in selection.tools] == ["workspace_read_file"]
    assert selection.omitted == ["workspace_write_file", "workspace_exec"]
    assert selection.approval_withheld == ["workspace_write_file", "workspace_exec"]


def test_workspace_grant_write_keeps_writes_withholds_shell():
    selection = _build_child_pool(_workspace_pool(), None, "write")
    assert [t.name for t in selection.tools] == [
        "workspace_read_file",
        "workspace_write_file",
    ]
    assert selection.approval_withheld == ["workspace_exec"]


def test_workspace_grant_full_keeps_every_gated_tool():
    selection = _build_child_pool(_workspace_pool(), None, "full")
    assert [t.name for t in selection.tools] == [
        "workspace_read_file",
        "workspace_write_file",
        "workspace_exec",
    ]
    assert selection.approval_withheld == []


def test_workspace_review_off_keeps_tools_even_with_grant_off():
    pool = [
        _workspace_container(
            [
                _remote_fn("read_file", capable=False),
                _remote_fn("write_file", capable=False),
                _remote_fn("exec", capable=False),
            ]
        )
    ]
    selection = _build_child_pool(pool, None, "off")
    assert [t.name for t in selection.tools] == [
        "workspace_read_file",
        "workspace_write_file",
        "workspace_exec",
    ]
    assert selection.approval_withheld == []


def test_workspace_container_deny_removes_whole_connection():
    selection = _build_child_pool(_workspace_pool(), ["workspace_conn1"], "full")
    assert selection.tools == []
    assert selection.omitted == ["workspace_conn1"]


def test_workspace_function_deny_is_honoured():
    selection = _build_child_pool(_workspace_pool(), ["workspace_write_file"], "full")
    assert [t.name for t in selection.tools] == ["workspace_read_file", "workspace_exec"]
    assert "workspace_write_file" in selection.omitted
    assert "workspace_write_file" not in selection.approval_withheld


def test_unconnected_workspace_container_passes_through():
    container = SimpleNamespace(
        name="workspace_conn1",
        _phub_workspace_connection_id="conn-1",
        _functions=[],
    )
    selection = _build_child_pool([container], None, "off")
    assert selection.tools == [container]


def test_build_delegate_returns_marked_function_tool():
    obj = _delegate_for(tool=_tool("Researcher"))
    assert obj.name == "delegate_to_researcher"
    assert obj._delegate_tool is True
    assert obj._subagent_row_id == "abc12345"
    # Issue #752 — the row description leads, the usage sentence follows.
    assert obj.description.startswith("Researcher tool")
    assert "self-contained task" in obj.description


def test_build_delegate_description_fallback():
    tool = SimpleNamespace(
        id="abc12345",
        name="Researcher",
        description=None,
        config=None,
        approval_required=False,
    )
    obj = _delegate_for(tool=tool)
    assert "Researcher" in obj.description


def test_build_delegate_schema_requires_task():
    obj = _delegate_for(tool=_tool("Researcher"))
    assert "task" in json.dumps(obj.to_json_schema_spec())


def test_build_delegate_approval_mode_from_row():
    obj = _delegate_for(tool=_tool("Researcher", approval_required=True))
    assert obj.approval_mode == "always_require"
    obj = _delegate_for(tool=_tool("Researcher"))
    assert obj.approval_mode == "never_require"


def test_build_delegate_registers_name_in_used_names():
    used_names = set()
    _delegate_for(tool=_tool("Researcher"), used_names=used_names)
    assert "delegate_to_researcher" in used_names


def test_build_delegate_no_config_is_tolerated():
    obj = _delegate_for(tool=_tool("Researcher", config=None))
    assert obj.name == "delegate_to_researcher"


# ---------------------------------------------------------------------------
# Issue #730 — the delegate resolves workspace_grant against the session
# ---------------------------------------------------------------------------


def _session_ctx(access):
    from src.agents import workspace_gate

    return workspace_gate.set_run_context(
        run_id="run-1",
        session_id="s1",
        user_id="user-1",
        tenant_id="t1",
        is_temporary=False,
        user_message="edit the file",
        access=access,
    )


async def _delegate_capture(monkeypatch, *, access, persona_grant=None):
    """Run one delegate call under *access*; return what ``_run_child`` got."""
    from src.agents import workspace_gate

    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "ok", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)

    config = {"instructions": "i", "model_role": "@general"}
    if persona_grant is not None:
        config["workspace_grant"] = persona_grant
    delegate = _delegate_for(
        tool=_tool("Researcher", config=config),
        pool=_workspace_pool(),
    )
    token = _session_ctx(access)
    try:
        await delegate.func(SimpleNamespace(metadata={"call_id": "c"}), task="t")
    finally:
        workspace_gate.reset_run_context(token)
    return captured


async def test_delegate_inherit_follows_workspace_session(monkeypatch):
    """Absent workspace_grant = inherit: a workspace session delegates the same
    tools the chat window has, shell included (Issue #752)."""
    captured = await _delegate_capture(monkeypatch, access="workspace")
    assert captured["grant"] == "full"
    assert [t.name for t in captured["child_pool"]] == [
        "workspace_read_file",
        "workspace_write_file",
        "workspace_exec",
    ]
    assert captured["approval_withheld"] == []
    assert captured["omitted"] == []


async def test_delegate_inherit_follows_full_session(monkeypatch):
    captured = await _delegate_capture(monkeypatch, access="full")
    assert captured["grant"] == "full"
    assert [t.name for t in captured["child_pool"]] == [
        "workspace_read_file",
        "workspace_write_file",
        "workspace_exec",
    ]
    assert captured["approval_withheld"] == []


async def test_delegate_inherit_is_read_only_in_ask_session(monkeypatch):
    captured = await _delegate_capture(monkeypatch, access="ask")
    assert captured["grant"] == "off"
    assert [t.name for t in captured["child_pool"]] == ["workspace_read_file"]


async def test_delegate_inherit_is_read_only_in_read_only_session(monkeypatch):
    captured = await _delegate_capture(monkeypatch, access="read_only")
    assert captured["grant"] == "off"
    assert [t.name for t in captured["child_pool"]] == ["workspace_read_file"]


async def test_delegate_persona_full_grant_is_honoured_in_workspace_session(monkeypatch):
    """Issue #752 — an explicit persona ``full`` in a ``workspace`` session is
    no longer capped at ``write``: the child gets the shell, and the pool
    filter and the executed grant still agree on one value."""
    captured = await _delegate_capture(
        monkeypatch, access="workspace", persona_grant="full"
    )
    assert captured["grant"] == "full"
    names = [t.name for t in captured["child_pool"]]
    assert "workspace_exec" in names
    assert captured["approval_withheld"] == []


async def test_delegate_persona_write_grant_still_withholds_shell(monkeypatch):
    """Issue #752 — an explicit persona ``write`` stays the operator's
    restriction even in a ``workspace`` session."""
    captured = await _delegate_capture(
        monkeypatch, access="workspace", persona_grant="write"
    )
    assert captured["grant"] == "write"
    names = [t.name for t in captured["child_pool"]]
    assert "workspace_exec" not in names
    assert "workspace_write_file" in names
    assert captured["approval_withheld"] == ["workspace_exec"]


async def test_delegate_explicit_full_grant_is_clamped_in_ask_session(monkeypatch):
    """Issue #778 — an ``ask`` session pauses for a human, so it may execute
    nothing unattended; a persona's explicit ``full`` grant can only narrow
    that, never exceed it.  The child is read-only and told which tools were
    withheld."""
    captured = await _delegate_capture(
        monkeypatch, access="ask", persona_grant="full"
    )
    assert captured["grant"] == "off"
    assert [t.name for t in captured["child_pool"]] == ["workspace_read_file"]
    assert captured["approval_withheld"] == [
        "workspace_write_file",
        "workspace_exec",
    ]


async def test_delegate_persona_off_is_not_widened_by_a_full_session(monkeypatch):
    """An explicit ``off`` is the operator's restriction and stays read-only."""
    captured = await _delegate_capture(
        monkeypatch, access="full", persona_grant="off"
    )
    assert captured["grant"] == "off"
    assert [t.name for t in captured["child_pool"]] == ["workspace_read_file"]


async def test_delegate_inherit_without_a_run_context_is_read_only(monkeypatch):
    """No parent run context (bare unit test) resolves inherit to ``off``."""
    from src.agents import workspace_gate

    assert workspace_gate.current_context() is None
    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "ok", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)
    delegate = _delegate_for(
        tool=_tool("Researcher", config={
            "instructions": "i", "model_role": "@general",
        }),
        pool=_workspace_pool(),
    )
    await delegate.func(SimpleNamespace(metadata={"call_id": "c"}), task="t")
    assert captured["grant"] == "off"
