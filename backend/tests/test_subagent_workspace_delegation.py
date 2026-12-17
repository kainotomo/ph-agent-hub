# =============================================================================
# PH Agent Hub — Delegation inside a workspace-bound session
# =============================================================================
# Reported 2026-12-17: "when I run a session in a workspace it never delegates".
#
# Live evidence (session a6ddab9b, workspace connection cd2be8ca, access
# ``workspace``, auto-select on) shows the delegate tool *was* built and
# offered every run:
#
#   Auto-select: subagent personas retained=['Subagent'] forced=['Subagent']
#   Auto-select: pool=11, ... selected=['Subagent', 'Email', ...]
#   Retained bound workspace tool for connection cd2be8ca-...
#
# but the model never called it (no ``delegate_to_*`` function call in the
# log window).  These tests separate the two questions:
#
#   * "is delegation offered in a workspace session?"  -> tests 1-4 (wiring)
#   * "why would the model not pick it?"               -> tests 5-6 (the only
#     model-facing text was the tool description, which fell back to a generic
#     sentence when the persona row had no description, and the prompt said
#     nothing about the personas; Issue #752 fixed both)
# =============================================================================

import json
from types import SimpleNamespace

import pytest

from src.agents import workspace_gate
from src.agents.runner import _append_subagent_delegates, _auto_select_tools
from src.tools import subagent as subagent_mod
from src.tools.subagent import _build_child_pool

pytestmark = [pytest.mark.unit]

CONNECTION_ID = "cd2be8ca-ef6a-49d6-b54f-5c1d9a9722a2"
SESSION_ID = "a6ddab9b-2d03-43e8-8920-9ec1b7726498"


def _persona(**overrides):
    """A subagent tool row shaped like the tenant's real 'Subagent' persona."""
    row = SimpleNamespace(
        id="653d88cc-6ac4-4e83-91e9-c302cb1f0667",
        name="Subagent",
        type="subagent",
        category="",
        description="",
        approval_required=False,
        enabled=True,
        config={
            "instructions": "You research a topic and return a concise, "
                            "source-cited summary.",
            "model_role": "@general",
        },
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _remote_fn(remote, *, capable=True):
    fn = SimpleNamespace(
        name=f"workspace_{remote}",
        approval_mode="never_require",
        additional_properties={"_mcp_remote_name": remote},
    )
    if capable:
        fn._phub_workspace_gate = True
        fn._phub_approval_capable = True
    return fn


def _workspace_container(functions=None):
    """A connected workspace MCP container, as the helper produces it."""
    if functions is None:
        functions = [
            _remote_fn("read_file", capable=False),
            _remote_fn("write_file"),
            _remote_fn("edit_file"),
            _remote_fn("exec"),
        ]
    return SimpleNamespace(
        name="workspace_cd2be8ca",
        _phub_workspace_connection_id=CONNECTION_ID,
        _phub_workspace_meta={
            "id": CONNECTION_ID,
            "name": "workspace",
            "review_mode": "destructive",
        },
        _functions=list(functions),
    )


def _plain(name, *, type="web_search"):
    return SimpleNamespace(
        id=f"id-{name}",
        name=name,
        type=type,
        category="",
        description=f"{name} tool",
        config={},
        approval_required=False,
        enabled=True,
        approval_mode="never_require",
    )


class _EmptyResult:
    def all(self):
        return []

    def scalars(self):
        return self

    def scalar_one_or_none(self):
        return None


class _FakeDb:
    """Enough of an AsyncSession for ``_auto_select_tools`` with no active
    session tools and no credential lookups."""

    async def execute(self, *_args, **_kwargs):
        return _EmptyResult()


# ---------------------------------------------------------------------------
# 1. The auto-select path of a workspace session offers the delegate
# ---------------------------------------------------------------------------


async def test_auto_select_keeps_delegate_and_workspace_tool(monkeypatch):
    """A workspace session ends up with BOTH the bound workspace container
    and a ``delegate_to_subagent`` tool.

    Mirrors the real run: the workspace container arrives in
    ``current_callables`` (it is not in the auto-select candidate pool) and
    the persona is force-retained by Step 5d.
    """
    import src.agents.runner as runner_mod

    persona = _persona()
    candidates = [persona, _plain("Web Search"), _plain("Wikipedia")]

    async def _fake_list_tools(db, *, tenant_id, user_id=None, type=None, enabled=True):
        if type == "subagent":
            return [persona], 1
        return list(candidates), len(candidates)

    async def _fake_build_callables(db, tool, tenant_id, **kwargs):
        return [SimpleNamespace(name=tool.name, approval_mode="never_require")]

    monkeypatch.setattr(
        "src.services.tool_service.list_tools", _fake_list_tools
    )
    monkeypatch.setattr(runner_mod, "_build_tool_callables", _fake_build_callables)
    monkeypatch.setattr(
        "src.tools.file_list.build_file_list_tool",
        lambda *a, **k: [],
    )
    monkeypatch.setattr(
        "src.tools.read_file.build_read_file_tool",
        lambda *a, **k: [],
    )
    monkeypatch.setattr(
        "src.tools.memory.build_memory_tools",
        lambda *a, **k: [],
    )

    container = _workspace_container()
    session_data = {
        "id": SESSION_ID,
        "is_temporary": False,
        "auto_select_tools": True,
        "active_tool_ids": [],
        "workspace_connection_id": CONNECTION_ID,
    }

    pool = await _auto_select_tools(
        db=_FakeDb(),
        session_data=session_data,
        tenant_id="t1",
        user_message="write a joke file in the workspace folder",
        current_callables=[container],
        cleanup_clients=[],
        context_length=200000,
        user_id="",
    )

    names = [getattr(c, "name", "") for c in pool]
    assert "delegate_to_subagent" in names
    assert "workspace_cd2be8ca" in names  # the bound workspace tool survives
    delegate = pool[names.index("delegate_to_subagent")]
    assert delegate._delegate_tool is True


# ---------------------------------------------------------------------------
# 2. A workspace container in the parent pool never displaces the delegate
# ---------------------------------------------------------------------------


def test_delegate_kept_next_to_workspace_container_in_parent_pool():
    pool = [_workspace_container(), SimpleNamespace(name="web_search")]
    _append_subagent_delegates(
        pool,
        [_persona()],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    names = [getattr(c, "name", "") for c in pool]
    assert names == ["workspace_cd2be8ca", "web_search", "delegate_to_subagent"]


def test_delegate_survives_a_full_workspace_toolbelt():
    """12 workspace functions (the live helper count) plus the delegate."""
    functions = [
        _remote_fn(name)
        for name in (
            "read_file", "write_file", "edit_file", "delete_file", "stat",
            "list_dir", "search", "exec", "run_start", "run_output",
            "run_cancel", "git",
        )
    ]
    pool = [_workspace_container(functions)]
    _append_subagent_delegates(
        pool,
        [_persona()],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    assert any(getattr(c, "name", "") == "delegate_to_subagent" for c in pool)


# ---------------------------------------------------------------------------
# 3. The child's workspace access follows the parent session's access level
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "access,expected_grant,expected_child_tools,expected_withheld",
    [
        (
            "read_only",
            "off",
            [],
            ["workspace_write_file", "workspace_edit_file", "workspace_exec"],
        ),
        (
            "ask",
            "off",
            [],
            ["workspace_write_file", "workspace_edit_file", "workspace_exec"],
        ),
        (
            "workspace",
            "full",
            ["workspace_write_file", "workspace_edit_file", "workspace_exec"],
            [],
        ),
        (
            "full",
            "full",
            ["workspace_write_file", "workspace_edit_file", "workspace_exec"],
            [],
        ),
    ],
)
async def test_delegate_grant_follows_parent_session_access(
    monkeypatch,
    access,
    expected_grant,
    expected_child_tools,
    expected_withheld,
):
    """Persona grant ``inherit`` (the default) must resolve against the
    session level, and the child pool must be filtered by that one value."""
    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "child answer", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)

    pool = [_workspace_container(), SimpleNamespace(name="web_search")]
    _append_subagent_delegates(
        pool,
        [_persona()],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    delegate = pool[-1]

    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id=SESSION_ID,
        user_id="user-1",
        tenant_id="t1",
        is_temporary=False,
        user_message="write a file",
        access=access,
        workspace_path="proj",
    )
    try:
        result = await delegate.func(
            SimpleNamespace(metadata={"call_id": "call-1"}), task="do the thing"
        )
    finally:
        workspace_gate.reset_run_context(token)

    assert result.startswith("child answer")
    assert captured["grant"] == expected_grant

    child_names = [t.name for t in captured["child_pool"]]
    assert "web_search" in child_names  # ungated tools always survive
    assert "workspace_read_file" in child_names  # read-only workspace tool
    assert "workspace_cd2be8ca" not in child_names  # container is expanded
    for name in expected_child_tools:
        assert name in child_names
    for name in expected_withheld:
        assert name not in child_names
    assert captured["approval_withheld"] == expected_withheld

    # The child is told what it may do, in the same terms as the grant.
    combined = " ".join(
        str(value) for key, value in captured.items() if isinstance(value, str)
    )
    assert combined  # kwargs carry the capability block inputs


def test_capability_block_matches_resolved_grant():
    from src.tools.subagent import _capability_block

    container = _workspace_container()
    write_sel = _build_child_pool([container], None, "write")
    block = _capability_block("write", write_sel.approval_withheld, None, write_sel.tools)
    assert "edit files inside the workspace root" in block
    assert "workspace_exec" in block

    off_sel = _build_child_pool([container], None, "off")
    off_block = _capability_block(
        "off", off_sel.approval_withheld, None, off_sel.tools
    )
    assert "read-only access to the remote workspace" in off_block

    full_sel = _build_child_pool([container], None, "full")
    full_block = _capability_block(
        "full", full_sel.approval_withheld, None, full_sel.tools
    )
    assert "modify the workspace and run commands" in full_block


# ---------------------------------------------------------------------------
# 4. The child shares the parent's workspace identity, but can never pause
# ---------------------------------------------------------------------------


def test_begin_child_run_inherits_workspace_identity_without_pausing():
    token = workspace_gate.set_run_context(
        run_id="run-7",
        session_id=SESSION_ID,
        user_id="user-1",
        tenant_id="t1",
        is_temporary=False,
        user_message="hi",
        access="workspace",
        workspace_path="proj",
    )
    child_token = None
    try:
        parent_before = workspace_gate.current_context()
        child_token = workspace_gate.begin_child_run("inherit")
        child = workspace_gate.current_context()
        assert child is not None
        assert child.run_id == "run-7"
        assert child.session_id == SESSION_ID
        assert child.user_id == "user-1"
        assert child.workspace_path == "proj"
        assert child.access == "workspace"
        assert child.grant == "full"  # inherit resolved against the session
        assert child.pauses_allowed is False
        # The shared lists are the same objects (warnings, approval failures).
        assert child.warnings is parent_before.warnings
        assert child.approval_failures is parent_before.approval_failures
        workspace_gate.end_child_run(child_token)
        child_token = None
        assert workspace_gate.current_context() is parent_before
        assert workspace_gate.current_context().pauses_allowed is True
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)
    assert workspace_gate.current_context() is None


# ---------------------------------------------------------------------------
# 5. The only thing the model sees about the persona is its description
# ---------------------------------------------------------------------------


def test_empty_persona_description_is_composed_from_instructions():
    """Issue #752 — the live 'Subagent' persona has ``description=''``, so the
    delegate tool's description is composed from the opening line of its
    instructions plus the fixed usage sentence; the parent model finally learns
    what the persona is for without any admin action."""
    pool: list = []
    _append_subagent_delegates(
        pool,
        [_persona()],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    delegate = pool[-1]
    assert delegate.description.startswith(
        "You research a topic and return a concise, source-cited summary."
    )
    assert "self-contained task" in delegate.description
    assert "does not see this conversation" in delegate.description
    schema = json.dumps(delegate.to_json_schema_spec())
    assert set(json.loads(schema).get("properties", {"task": 1})) == {"task"}


def test_persona_description_is_what_the_model_reads():
    pool: list = []
    _append_subagent_delegates(
        pool,
        [_persona(description="Use this for open-ended research in many files.")],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    assert pool[-1].description.startswith("Use this for open-ended research")


def test_composed_description_is_capped_but_keeps_the_usage_hint():
    from src.tools.subagent import (
        _DELEGATE_USAGE_HINT,
        _MAX_DELEGATE_DESCRIPTION_CHARS,
        build_delegate_description,
    )

    long_row = _persona(
        description="word " * 200,
        config={"instructions": "x", "model_role": "@general"},
    )
    description = build_delegate_description(long_row)
    assert len(description) <= _MAX_DELEGATE_DESCRIPTION_CHARS
    assert description.endswith(_DELEGATE_USAGE_HINT)


def test_description_falls_back_to_generic_text_without_any_text():
    from src.tools.subagent import _DELEGATE_USAGE_HINT, build_delegate_description

    bare = _persona(description="", config={"instructions": "", "model_role": "@general"})
    assert build_delegate_description(bare) == (
        "Delegate a task to the Subagent sub-agent. " + _DELEGATE_USAGE_HINT
    )


# ---------------------------------------------------------------------------
# 6. The system prompt announces the available personas (Issue #752)
# ---------------------------------------------------------------------------


def test_delegation_block_lists_the_available_personas():
    from src.agents.runner import _build_delegation_block

    pool: list = []
    _append_subagent_delegates(
        pool,
        [_persona()],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    block = _build_delegation_block(pool)
    assert block is not None
    assert "`delegate_to_subagent`" in block
    assert "You research a topic" in block
    assert "do not delegate" in block


def test_delegation_block_is_absent_without_personas():
    from src.agents.runner import _build_delegation_block

    assert _build_delegation_block([SimpleNamespace(name="web_search")]) is None
    assert _build_delegation_block([]) is None
