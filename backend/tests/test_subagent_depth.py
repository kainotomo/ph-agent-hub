# =============================================================================
# PH Agent Hub — Delegated sub-agent depth, ancestry and tree budget (Issue #757)
# =============================================================================
# Covers the shared plumbing pass: the ChildRun identity record, the depth
# ceiling (global SUBAGENT_MAX_DEPTH capped by a persona's max_depth), the
# ancestry cycle guard, the tree-wide budget, the nested delegate pool and the
# nested event fold.
# =============================================================================

import json
import time
from types import SimpleNamespace

import pytest

import src.tools.subagent as subagent_mod
from src.agents import workspace_gate
from src.agents.child_run import (
    ChildRun,
    TreeBudget,
    global_max_depth,
    may_delegate,
    resolve_max_depth,
)
from src.agents.subagent_bus import SubagentBus
from src.agents.subagent_events import (
    accumulate_subagent_event,
    get_payload_for_call,
    new_state,
)
from src.core.config import settings
from src.core.exceptions import ValidationError
from src.services.tool_service import _validate_subagent_config
from src.tools.subagent import build_delegate_tools, build_subagent_delegate

pytestmark = [pytest.mark.unit]

SESSION_ID = "sess-757"


def _persona(name="Researcher", row_id="row-1", config=None):
    return SimpleNamespace(
        id=row_id,
        name=name,
        description=f"{name} persona.",
        config=config
        or {"instructions": "You research.", "model_role": "@general"},
        approval_required=False,
    )


def _ctx(call_id="call-1"):
    return SimpleNamespace(metadata={"call_id": call_id})


def _root_context(monkeypatch, *, max_depth=1):
    """Install a root run context with *max_depth* as the global ceiling."""
    monkeypatch.setattr(settings, "SUBAGENT_MAX_DEPTH", max_depth)
    return workspace_gate.set_run_context(
        run_id="run-1",
        session_id=SESSION_ID,
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="delegate",
        access="workspace",
        workspace_path="proj",
    )


def _child_record(depth=1, ancestry=("row-9",), max_depth=1, child_id="child-1"):
    return ChildRun(
        child_id=child_id,
        parent_call_id="call-root",
        parent_child_id=None if depth == 1 else "child-1",
        depth=depth,
        ancestry=tuple(ancestry),
        persona_tool_id=ancestry[-1] if ancestry else "",
        persona_name="Ancestor",
        max_depth=max_depth,
    )


def _fake_run_child(monkeypatch):
    """Patch ``_run_child`` with a recorder; returns the captured dict."""
    captured: dict = {}

    async def _run(**kwargs):
        captured.update(kwargs)
        return "child answer", {"tokens_in": 1, "tokens_out": 1}

    monkeypatch.setattr(subagent_mod, "_run_child", _run)
    return captured


# ---------------------------------------------------------------------------
# 1. Depth ceiling: default 1 reproduces today's one-level pool
# ---------------------------------------------------------------------------


async def test_default_max_depth_offers_no_nested_delegates(monkeypatch):
    captured = _fake_run_child(monkeypatch)
    token = _root_context(monkeypatch, max_depth=1)
    try:
        delegates = build_delegate_tools(
            [_persona("Researcher", "row-1"), _persona("Coder", "row-2")],
            pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            session_data={"id": SESSION_ID},
        )
        by_name = {d.name: d for d in delegates}
        assert set(by_name) == {
            "delegate_to_researcher",
            "delegate_to_coder",
        }
        result = await by_name["delegate_to_researcher"].func(_ctx(), task="go")
    finally:
        workspace_gate.reset_run_context(token)

    # Issue #758 — a successful answer ends with the child id trailer.
    assert result.startswith("child answer")
    assert "subagent child_id:" in result
    assert captured["child"].child_id in result
    assert [t.name for t in captured["child_pool"]] == ["web_search"]
    assert captured["child"].depth == 1
    assert captured["child"].max_depth == 1
    assert captured["child"].ancestry == ("row-1",)
    assert captured["child"].parent_child_id is None


async def test_max_depth_two_offers_sibling_delegates_only(monkeypatch):
    captured = _fake_run_child(monkeypatch)
    token = _root_context(monkeypatch, max_depth=2)
    try:
        rows = [_persona("Researcher", "row-1"), _persona("Coder", "row-2")]
        delegates = build_delegate_tools(
            rows,
            pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            session_data={"id": SESSION_ID},
        )
        by_name = {d.name: d for d in delegates}
        await by_name["delegate_to_researcher"].func(_ctx(), task="go")
    finally:
        workspace_gate.reset_run_context(token)

    names = [t.name for t in captured["child_pool"]]
    assert names[0] == "web_search"
    assert "delegate_to_coder" in names
    # never its own persona, and nothing from the excluded ancestry
    assert "delegate_to_researcher" not in names
    assert captured["child"].depth == 1
    assert captured["child"].max_depth == 2


async def test_grandchild_gets_no_delegates_once_ceiling_is_reached(monkeypatch):
    """At depth == max_depth no further delegate tools are offered."""
    captured = _fake_run_child(monkeypatch)
    token = _root_context(monkeypatch, max_depth=2)
    child_token = None
    try:
        rows = [_persona("Researcher", "row-1"), _persona("Coder", "row-2")]
        delegates = build_delegate_tools(
            rows,
            pool=[],
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            session_data={"id": SESSION_ID},
        )
        by_name = {d.name: d for d in delegates}
        # Enter the depth-1 child context, as _run_child would.
        child_token = workspace_gate.begin_child_run(
            "off",
            _child_record(depth=1, ancestry=("row-1",), max_depth=2, child_id="spawn-1"),
        )
        # The nested delegate tool the depth-1 child was offered.
        nested = [t for t in captured.get("child_pool", [])]
        assert nested == []
        await by_name["delegate_to_coder"].func(_ctx("call-nested"), task="go")
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    grandchild = captured["child"]
    assert grandchild.depth == 2
    assert grandchild.ancestry == ("row-1", "row-2")
    assert grandchild.parent_child_id == "spawn-1"
    assert [t.name for t in captured["child_pool"]] == []


# ---------------------------------------------------------------------------
# 2. Refusals: depth limit and cycle guard
# ---------------------------------------------------------------------------


async def test_depth_limit_refused_before_the_child_starts(monkeypatch):
    called = False

    async def _boom(**kwargs):
        nonlocal called
        called = True
        return "must not run", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _boom)

    token = _root_context(monkeypatch, max_depth=1)
    child_token = None
    try:
        delegate = build_subagent_delegate(
            tool=_persona(),
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            pool=[],
        )
        child_token = workspace_gate.begin_child_run("off", _child_record(max_depth=1))
        payload = json.loads(await delegate.func(_ctx("call-2"), task="go"))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert called is False
    assert payload["reason"] == "depth_limit"
    assert payload["child_id"]
    assert "max_depth=1" in payload["error"]
    assert "cannot delegate further" in payload["guidance"]


async def test_persona_in_ancestry_is_refused_as_a_cycle(monkeypatch):
    called = False

    async def _boom(**kwargs):
        nonlocal called
        called = True
        return "must not run", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _boom)

    token = _root_context(monkeypatch, max_depth=3)
    child_token = None
    try:
        delegate = build_subagent_delegate(
            tool=_persona("Researcher", "row-1"),
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            pool=[],
        )
        child_token = workspace_gate.begin_child_run(
            "off",
            _child_record(depth=1, ancestry=("row-1",), max_depth=3),
        )
        payload = json.loads(await delegate.func(_ctx("call-3"), task="go"))
    finally:
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)

    assert called is False
    assert payload["reason"] == "delegation_cycle"
    assert "loop" in payload["error"]


# ---------------------------------------------------------------------------
# 3. Tree budget
# ---------------------------------------------------------------------------


def test_tree_budget_counts_child_runs_and_input_tokens():
    budget = TreeBudget(max_child_runs=2, max_input_tokens=100)
    assert budget.refusal_reason() is None
    assert budget.try_start_child() is True
    assert budget.try_start_child() is True
    assert budget.try_start_child() is False
    assert budget.refusal_reason() == "child_runs"
    budget.add_input_tokens("nonsense")
    assert budget.input_tokens == 0

    token_limited = TreeBudget(max_child_runs=0, max_input_tokens=100)
    assert token_limited.try_start_child() is True
    token_limited.add_input_tokens(120)
    assert token_limited.refusal_reason() == "input_tokens"
    assert token_limited.try_start_child() is False
    assert token_limited.child_runs == 1

    unlimited = TreeBudget()
    assert unlimited.refusal_reason() is None
    assert unlimited.try_start_child() is True


def test_tree_budget_from_settings_falls_back_when_malformed():
    budget = TreeBudget()
    from src.agents.child_run import tree_budget_from_settings

    budget = tree_budget_from_settings(
        SimpleNamespace(SUBAGENT_MAX_CHILD_RUNS="x", SUBAGENT_TREE_MAX_INPUT_TOKENS=None)
    )
    assert budget.max_child_runs == 8
    assert budget.max_input_tokens == 0
    configured = tree_budget_from_settings(
        SimpleNamespace(SUBAGENT_MAX_CHILD_RUNS=3, SUBAGENT_TREE_MAX_INPUT_TOKENS=500)
    )
    assert configured.max_child_runs == 3
    assert configured.max_input_tokens == 500


async def test_tree_budget_refuses_the_next_child_in_the_same_turn(monkeypatch):
    calls: list = []

    async def _run(**kwargs):
        calls.append(kwargs)
        return "ok", {"tokens_in": 10, "tokens_out": 2}

    monkeypatch.setattr(subagent_mod, "_run_child", _run)
    monkeypatch.setattr(settings, "SUBAGENT_MAX_CHILD_RUNS", 1)
    token = _root_context(monkeypatch, max_depth=1)
    try:
        delegates = build_delegate_tools(
            [_persona("Researcher", "row-1"), _persona("Coder", "row-2")],
            pool=[],
            tenant_id="tenant-1",
            session_id=SESSION_ID,
            session_data={"id": SESSION_ID},
        )
        first = await delegates[0].func(_ctx("call-a"), task="one")
        second = json.loads(await delegates[1].func(_ctx("call-b"), task="two"))
    finally:
        workspace_gate.reset_run_context(token)

    assert first.startswith("ok")
    assert len(calls) == 1
    assert second["reason"] == "tree_budget"
    assert "budget is spent" in second["guidance"]


# ---------------------------------------------------------------------------
# 4. WorkspaceRunContext threading
# ---------------------------------------------------------------------------


def test_begin_child_run_tracks_depth_ancestry_deadline_and_shared_budget(monkeypatch):
    token = _root_context(monkeypatch, max_depth=2)
    child_token = None
    grand_token = None
    try:
        parent = workspace_gate.current_context()
        assert parent.delegation_depth == 0
        assert parent.max_depth == 2
        assert isinstance(parent.tree_budget, TreeBudget)
        parent.deadline = time.monotonic() + 100.0

        child_token = workspace_gate.begin_child_run(
            "inherit", _child_record(depth=1, ancestry=("row-1",), max_depth=2),
            deadline=time.monotonic() + 500.0,
        )
        child = workspace_gate.current_context()
        assert child.delegation_depth == 1
        assert child.ancestry == ("row-1",)
        assert child.max_depth == 2
        assert child.deadline == parent.deadline  # clamped to the parent's
        assert child.tree_budget is parent.tree_budget
        assert child.child is not None and child.child.child_id == "child-1"
        assert child.grant == "full"  # inherit resolved against access=workspace

        grand_token = workspace_gate.begin_child_run(
            "off",
            _child_record(
                depth=2, ancestry=("row-1", "row-2"), max_depth=2, child_id="child-2"
            ),
        )
        grand = workspace_gate.current_context()
        assert grand.delegation_depth == 2
        assert grand.ancestry == ("row-1", "row-2")
        assert grand.tree_budget is parent.tree_budget
        assert grand.deadline == parent.deadline
    finally:
        workspace_gate.end_child_run(grand_token)
        workspace_gate.end_child_run(child_token)
        workspace_gate.reset_run_context(token)


def test_resolve_max_depth_caps_persona_by_global():
    s = SimpleNamespace(SUBAGENT_MAX_DEPTH=2)
    assert resolve_max_depth({}, s) == 2
    assert resolve_max_depth({"max_depth": 1}, s) == 1
    assert resolve_max_depth({"max_depth": 5}, s) == 2
    assert resolve_max_depth({"max_depth": "x"}, s) == 2
    assert resolve_max_depth({"max_depth": 0}, s) == 2
    assert global_max_depth(SimpleNamespace(SUBAGENT_MAX_DEPTH=0)) == 0
    assert global_max_depth(SimpleNamespace(SUBAGENT_MAX_DEPTH="bad")) == 1
    assert may_delegate(1, 2) is True
    assert may_delegate(2, 2) is False
    assert may_delegate(0, 0) is False


def test_resolve_child_grant_is_idempotent_at_every_depth():
    """Re-resolving a resolved grant against the same access is a no-op, so a
    grandchild can never widen what its parent was allowed."""
    for access in ("read_only", "ask", "workspace", "full"):
        for persona in ("inherit", "off", "write", "full"):
            first = workspace_gate.resolve_child_grant(persona, access)
            assert workspace_gate.resolve_child_grant(first, access) == first
    assert workspace_gate.resolve_child_grant("inherit", "read_only") == "off"
    # a plan-mode run installs read_only, so a grandchild resolves to off
    assert workspace_gate.resolve_child_grant("full", "read_only") == "off"


# ---------------------------------------------------------------------------
# 5. Nested event folding (subagent_events)
# ---------------------------------------------------------------------------


def _ev(event_name, **payload):
    return {"event": event_name, "data": json.dumps(payload)}


def test_nested_child_events_fold_into_the_parent_record():
    state = new_state()
    assert accumulate_subagent_event(
        _ev(
            "subagent_start",
            parent_call_id="root-call",
            child_id="root-child",
            parent_child_id=None,
            depth=0,
            name="Researcher",
            tool_name="delegate_to_researcher",
            prompt="research",
        ),
        state,
    )
    # the child delegates to a grandchild through its own call id
    assert accumulate_subagent_event(
        _ev(
            "subagent_start",
            parent_call_id="inner-call",
            child_id="inner-child",
            parent_child_id="root-child",
            depth=1,
            name="Coder",
            tool_name="delegate_to_coder",
            prompt="code",
        ),
        state,
    )
    assert accumulate_subagent_event(
        _ev(
            "subagent_tool_start",
            parent_call_id="root-call",
            child_id="root-child",
            tool_call_id="inner-call",
            tool_name="delegate_to_coder",
            arguments={"task": "code"},
        ),
        state,
    )
    assert accumulate_subagent_event(
        _ev(
            "subagent_tool_result",
            parent_call_id="root-call",
            child_id="root-child",
            tool_call_id="inner-call",
            tool_name="delegate_to_coder",
            success=True,
            output="done",
        ),
        state,
    )
    assert accumulate_subagent_event(
        _ev("subagent_complete", parent_call_id="inner-call", success=True),
        state,
    )

    payload = get_payload_for_call(state, "root-call")
    assert payload["child_id"] == "root-child"
    nested_steps = [s for s in payload["steps"] if s.get("subagent")]
    assert len(nested_steps) == 1
    nested = nested_steps[0]["subagent"]
    assert nested["name"] == "Coder"
    assert nested["depth"] == 1
    assert nested["child_id"] == "inner-child"
    assert nested["parent_child_id"] == "root-child"
    assert nested["status"] == "complete"


def test_nested_record_from_another_tree_is_not_folded():
    state = new_state()
    accumulate_subagent_event(
        _ev(
            "subagent_start",
            parent_call_id="root-call",
            child_id="tree-a",
            depth=0,
            name="Researcher",
            tool_name="delegate_to_researcher",
        ),
        state,
    )
    accumulate_subagent_event(
        _ev(
            "subagent_tool_result",
            parent_call_id="root-call",
            tool_call_id="shared-call",
            success=True,
            output="ok",
        ),
        state,
    )
    # a child record whose parent_child_id belongs to a different run
    accumulate_subagent_event(
        _ev(
            "subagent_start",
            parent_call_id="shared-call",
            child_id="stray",
            parent_child_id="tree-b",
            depth=1,
            name="Coder",
            tool_name="delegate_to_coder",
        ),
        state,
    )
    payload = get_payload_for_call(state, "root-call")
    assert not [s for s in payload["steps"] if s.get("subagent")]


# ---------------------------------------------------------------------------
# 6. _run_child identity on the SSE events
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, updates, final):
        self._updates = list(updates)
        self._final = final
        self._index = 0
        self._final_result = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index >= len(self._updates):
            raise StopAsyncIteration
        update = self._updates[self._index]
        self._index += 1
        return update

    async def aclose(self):
        return None

    async def get_final_response(self):
        return self._final


class _FakeAgent:
    instances: list = []
    next_stream = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeAgent.instances.append(self)

    def run(self, task, stream=False):
        return _FakeAgent.next_stream


class _FakeSessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture
def child_env(monkeypatch):
    import agent_framework

    import src.agents.runner as runner_mod
    import src.core.redis as redis_mod
    import src.db.base as db_base
    import src.models.base as models_base
    import src.services.model_role_service as role_mod

    model = SimpleNamespace(
        name="Cheap Model", provider="openai", max_tokens=0, context_length=8000
    )

    async def _resolve(db, tenant_id, role):
        return model

    async def _never_cancelled(session_id):
        return False

    monkeypatch.setattr(role_mod, "resolve_role_model", _resolve)
    monkeypatch.setattr(redis_mod, "check_stream_cancel", _never_cancelled)
    monkeypatch.setattr(
        db_base, "AsyncSessionLocal", lambda *a, **k: _FakeSessionCtx()
    )
    monkeypatch.setattr(models_base, "get_chat_client", lambda *a, **k: object())
    monkeypatch.setattr(
        runner_mod, "_build_compaction_strategy", lambda *a, **k: (None, None)
    )
    monkeypatch.setattr(
        runner_mod, "_build_session_context_block", lambda *a, **k: None
    )
    _FakeAgent.instances = []
    monkeypatch.setattr(agent_framework, "Agent", _FakeAgent)
    return model


async def test_run_child_emits_identity_with_display_depth(child_env):
    bus = SubagentBus(SESSION_ID)
    _FakeAgent.next_stream = _FakeStream(
        [],
        SimpleNamespace(
            text="answer",
            usage_details={"input_token_count": 7, "output_token_count": 2},
        ),
    )
    grandchild = ChildRun(
        child_id="child-2",
        parent_call_id="call-2",
        parent_child_id="child-1",
        depth=2,
        ancestry=("row-1", "row-2"),
        persona_tool_id="row-2",
        persona_name="Coder",
        max_depth=2,
    )
    text, usage = await subagent_mod._run_child(
        tool=_persona("Coder", "row-2"),
        delegate_name="delegate_to_coder",
        config={"instructions": "You code.", "model_role": "@general"},
        task="do it",
        child_pool=[],
        omitted=[],
        session_id=SESSION_ID,
        tenant_id="tenant-1",
        session_data={"id": SESSION_ID},
        parent_call_id="call-2",
        bus=bus,
        parent_temperature=0.5,
        child=grandchild,
        max_depth=2,
    )

    # the child-id trailer is added by the delegate wrapper, not here
    assert text == "answer"
    assert usage == {"tokens_in": 7, "tokens_out": 2}
    events = bus.drain_nowait()
    start = json.loads(next(e["data"] for e in events if e["event"] == "subagent_start"))
    assert start["depth"] == 1  # display depth: a direct child is 0
    assert start["child_id"] == "child-2"
    assert start["parent_child_id"] == "child-1"
    complete = json.loads(
        next(e["data"] for e in events if e["event"] == "subagent_complete")
    )
    assert complete["child_id"] == "child-2"
    assert complete["depth"] == 1


async def test_run_child_timeout_is_clamped_to_the_parents_deadline(child_env):
    """A nested child's timeout is clamped to what is left of its parent's.

    The parent deadline is already spent, so the child must fail with
    ``timeout`` immediately instead of restarting its own 300 s ``timeout_s``
    (the stream below would block for 30 s otherwise)."""
    import asyncio

    class _BlockingStream(_FakeStream):
        async def __anext__(self):
            await asyncio.sleep(30)
            raise StopAsyncIteration

    bus = SubagentBus(SESSION_ID)
    _FakeAgent.next_stream = _BlockingStream(
        [],
        SimpleNamespace(
            text="late",
            usage_details={"input_token_count": 1, "output_token_count": 1},
        ),
    )
    token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id=SESSION_ID,
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="delegate",
    )
    try:
        parent = workspace_gate.current_context()
        parent.deadline = time.monotonic()
        child = ChildRun(
            child_id="child-1",
            parent_call_id="call-1",
            parent_child_id=None,
            depth=1,
            ancestry=("row-1",),
            persona_tool_id="row-1",
            max_depth=1,
        )
        started = time.monotonic()
        text, _usage = await subagent_mod._run_child(
            tool=_persona(),
            delegate_name="delegate_to_researcher",
            config={"instructions": "x", "model_role": "@general", "timeout_s": 300},
            task="do it",
            child_pool=[],
            omitted=[],
            session_id=SESSION_ID,
            tenant_id="tenant-1",
            session_data={"id": SESSION_ID},
            parent_call_id="call-1",
            bus=bus,
            parent_temperature=0.5,
            child=child,
        )
        elapsed = time.monotonic() - started
    finally:
        workspace_gate.reset_run_context(token)

    payload = json.loads(text)
    assert payload["reason"] == "timeout"
    assert elapsed < 5.0


# ---------------------------------------------------------------------------
# 7. Persona config validation
# ---------------------------------------------------------------------------


def test_subagent_max_depth_validation():
    base = {"instructions": "x", "model_role": "@general"}
    _validate_subagent_config({**base, "max_depth": 1})
    _validate_subagent_config({**base, "max_depth": 3})
    for bad in (0, -1, 11, "2", True, 1.5):
        with pytest.raises(ValidationError):
            _validate_subagent_config({**base, "max_depth": bad})
