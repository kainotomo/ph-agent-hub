# =============================================================================
# PH Agent Hub — Continuable sub-agents: persistence + control tools (Issue #758)
# =============================================================================
# Covers the persisted child row (identity, bounded transcript, status), the
# three model-facing control tools (send_to_subagent / interrupt_subagent /
# list_subagents), the ownership scoping of a child id, the per-child interrupt
# flag and the session-delete cleanup.
# =============================================================================

import json
from types import SimpleNamespace

import pytest

import src.tools.subagent as subagent_mod
from src.agents.child_run import ChildRun
from src.core.redis import (
    SUBAGENT_CANCEL_PREFIX,
    check_subagent_cancel,
    clear_subagent_cancel,
    set_subagent_cancel,
)
from src.services import subagent_run_service as run_svc
from src.tools.subagent import _build_child_pool
from src.tools.subagent_control import build_subagent_control_tools

pytestmark = [pytest.mark.unit]

SESSION_ID = "sess-758"
TENANT_ID = "tenant-758"
USER_ID = "user-758"


# ---------------------------------------------------------------------------
# 1. Pure transcript helpers
# ---------------------------------------------------------------------------


def test_clip_transcript_bounds_entries_and_text():
    entries = [{"role": "user", "text": f"m{i}"} for i in range(200)]
    clipped = run_svc.clip_transcript(entries)
    assert len(clipped) == run_svc.TRANSCRIPT_MAX_ENTRIES
    assert clipped[-1]["text"] == "m199"  # newest survive

    long_entry = run_svc.clip_transcript(
        [{"role": "assistant", "text": "x" * 9000}]
    )
    assert len(long_entry[0]["text"]) == run_svc.TRANSCRIPT_MAX_CHARS


def test_clip_transcript_drops_unknown_roles_and_junk():
    clipped = run_svc.clip_transcript(
        [
            {"role": "system", "text": "nope"},
            {"role": "user", "text": "ok"},
            "not a dict",
            {"role": "tool", "text": "t", "name": "web_search"},
        ]
    )
    assert [e["role"] for e in clipped] == ["user", "tool"]
    assert clipped[1]["name"] == "web_search"
    assert run_svc.clip_transcript(None) == []
    assert run_svc.clip_transcript("nope") == []


def test_transcript_to_text_renders_roles():
    text = run_svc.transcript_to_text(
        [
            {"role": "user", "text": "Find X"},
            {"role": "tool", "name": "web_search", "text": "results"},
            {"role": "assistant", "text": "X is Y."},
        ]
    )
    assert "User: Find X" in text
    assert "Tool web_search: results" in text
    assert "Assistant: X is Y." in text
    assert run_svc.transcript_to_text([]) == ""


def test_describe_run_shape():
    row = SimpleNamespace(
        id="child-1",
        persona_name="Researcher",
        status="completed",
        depth=1,
        model_role="@general",
        tokens_in=10,
        tokens_out=5,
        steps=2,
        transcript=[{"role": "assistant", "text": "the answer"}],
    )
    described = run_svc.describe_run(row)
    assert described == {
        "child_id": "child-1",
        "name": "Researcher",
        "status": "completed",
        "depth": 1,
        "model_role": "@general",
        "provider": "hub",
        "tokens": 15,
        "steps": 2,
        "last_message": "the answer",
    }
    # Issue #760 — an external-provider child reports which provider ran it.
    external = SimpleNamespace(**{**row.__dict__, "provider": "a2a"})
    assert run_svc.describe_run(external)["provider"] == "a2a"


# ---------------------------------------------------------------------------
# 2. The control tools and the child pool
# ---------------------------------------------------------------------------


def _control_tools():
    return build_subagent_control_tools(
        pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )


def test_builds_three_marked_control_tools():
    tools = _control_tools()
    assert [t.name for t in tools] == [
        "send_to_subagent",
        "interrupt_subagent",
        "list_subagents",
    ]
    assert [t._subagent_control for t in tools] == ["send", "interrupt", "list"]
    assert tools[0]._subagent_timeout_s > 0
    assert tools[0].description


def test_child_pool_excludes_control_tools():
    """A child continues nothing: the session control tools stay behind."""
    pool = [
        SimpleNamespace(name="web_search", approval_mode="never_require"),
        SimpleNamespace(
            name="send_to_subagent",
            approval_mode="never_require",
            _subagent_control="send",
        ),
        SimpleNamespace(
            name="list_subagents",
            approval_mode="never_require",
            _subagent_control="list",
        ),
    ]
    selection = _build_child_pool(pool, None, "off")
    assert [t.name for t in selection.tools] == ["web_search"]
    assert selection.omitted == []
    assert selection.approval_withheld == []


# ---------------------------------------------------------------------------
# 3. send_to_subagent
# ---------------------------------------------------------------------------


class _FakeSessionCtx:
    def __init__(self, row=None, tool_row=None):
        self._row = row
        self._tool_row = tool_row
        self._db = SimpleNamespace(get=self._get, commit=self._commit)

    async def _commit(self):
        return None

    async def _get(self, cls, key):
        return self._tool_row

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *exc_info):
        return False


def _run_row(**overrides):
    base = dict(
        id="child-1",
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        parent_child_id=None,
        persona_tool_id="row-1",
        persona_name="Researcher",
        depth=1,
        ancestry=["row-1"],
        status=run_svc.STATUS_COMPLETED,
        model_role="@general",
        tokens_in=10,
        tokens_out=5,
        steps=2,
        transcript=[{"role": "user", "text": "Find X"}, {"role": "assistant", "text": "X is Y"}],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _patch_control_env(monkeypatch, *, row=None, tool_row=None):
    import src.db.base as db_base

    monkeypatch.setattr(
        db_base,
        "AsyncSessionLocal",
        lambda *a, **k: _FakeSessionCtx(row=row, tool_row=tool_row),
    )

    async def _get_run(db, tenant_id, session_id, child_id):
        return row

    async def _list_runs(db, tenant_id, session_id, limit=20):
        return [row] if row is not None else []

    monkeypatch.setattr(run_svc, "get_run", _get_run)
    monkeypatch.setattr(run_svc, "list_runs", _list_runs)


def _persona_row():
    return SimpleNamespace(
        id="row-1",
        name="Researcher",
        description="Research things.",
        config={"instructions": "You research.", "model_role": "@general"},
        approval_required=False,
    )


def _ctx(call_id="call-ctl"):
    return SimpleNamespace(metadata={"call_id": call_id})


async def test_send_to_subagent_unknown_child_is_refused(monkeypatch):
    _patch_control_env(monkeypatch, row=None)
    tools = _control_tools()
    payload = json.loads(
        await tools[0].func(_ctx(), child_id="nope", message="more")
    )
    assert payload["reason"] == "unknown_child"
    assert "list_subagents" in payload["guidance"]


async def test_send_to_subagent_refuses_a_running_child(monkeypatch):
    _patch_control_env(
        monkeypatch, row=_run_row(status=run_svc.STATUS_RUNNING), tool_row=_persona_row()
    )
    tools = _control_tools()
    payload = json.loads(
        await tools[0].func(_ctx(), child_id="child-1", message="more")
    )
    assert payload["reason"] == "child_busy"


async def test_send_to_subagent_refuses_a_missing_persona(monkeypatch):
    _patch_control_env(monkeypatch, row=_run_row(), tool_row=None)
    tools = _control_tools()
    payload = json.loads(
        await tools[0].func(_ctx(), child_id="child-1", message="more")
    )
    assert payload["reason"] == "persona_missing"


async def test_send_to_subagent_continues_the_same_child(monkeypatch):
    captured: dict = {}

    async def _fake_run_child(**kwargs):
        captured.update(kwargs)
        return "the new answer", {"tokens_in": 3, "tokens_out": 4}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)
    _patch_control_env(monkeypatch, row=_run_row(), tool_row=_persona_row())

    tools = _control_tools()
    text = await tools[0].func(
        _ctx("call-cont"), child_id="child-1", message="now dig deeper"
    )

    assert text == "the new answer"
    assert captured["task"] == "now dig deeper"
    assert captured["transcript_prefix"] == [
        {"role": "user", "text": "Find X"},
        {"role": "assistant", "text": "X is Y"},
    ]
    assert captured["resume"] is True
    assert captured["child"].child_id == "child-1"
    assert captured["child"].depth == 1
    assert captured["child"].ancestry == ("row-1",)
    assert [t.name for t in captured["child_pool"]] == ["web_search"]


async def test_send_to_subagent_reports_a_child_failure(monkeypatch):
    async def _boom(**kwargs):
        raise RuntimeError("child died")

    monkeypatch.setattr(subagent_mod, "_run_child", _boom)
    _patch_control_env(monkeypatch, row=_run_row(), tool_row=_persona_row())

    tools = _control_tools()
    payload = json.loads(
        await tools[0].func(_ctx(), child_id="child-1", message="more")
    )
    assert payload["reason"] == "control_error"
    assert "child died" in payload["error"]


async def test_send_to_subagent_refuses_a_child_from_an_external_provider(monkeypatch):
    """Issue #760 — an external provider executes once; it cannot be continued."""
    called: list = []

    async def _fake_run_child(**kwargs):
        called.append(kwargs)
        return "should not run", {"tokens_in": 0, "tokens_out": 0}

    monkeypatch.setattr(subagent_mod, "_run_child", _fake_run_child)
    _patch_control_env(
        monkeypatch, row=_run_row(provider="a2a"), tool_row=_persona_row()
    )

    tools = _control_tools()
    payload = json.loads(
        await tools[0].func(_ctx(), child_id="child-1", message="more")
    )

    assert payload["reason"] == "provider_not_continuable"
    assert "a2a" in payload["error"]
    assert "executes once" in payload["guidance"]
    assert called == []


# ---------------------------------------------------------------------------
# 4. interrupt_subagent + the per-child flag
# ---------------------------------------------------------------------------


async def test_interrupt_subagent_sets_the_per_child_flag(monkeypatch):
    """Issue #777 — the flag is set first, then the row records the interrupt."""
    row = _run_row(status=run_svc.STATUS_RUNNING)
    _patch_control_env(monkeypatch, row=row, tool_row=_persona_row())
    flags: list = []
    order: list = []

    async def _set(child_id):
        flags.append(child_id)
        order.append(("flag", row.status))

    import src.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "set_subagent_cancel", _set)

    tools = _control_tools()
    payload = json.loads(await tools[1].func(_ctx(), child_id="child-1"))
    assert payload["status"] == "interrupted"
    assert flags == ["child-1"]
    assert row.status == run_svc.STATUS_INTERRUPTED
    # The flag was stored while the row still said `running`, so a Redis
    # failure can never leave a row claiming an interrupt the child never saw.
    assert order == [("flag", run_svc.STATUS_RUNNING)]


async def test_interrupt_subagent_refuses_a_finished_child(monkeypatch):
    """Issue #777 — a terminal child keeps its recorded outcome."""
    for status in (
        run_svc.STATUS_COMPLETED,
        run_svc.STATUS_FAILED,
        run_svc.STATUS_CANCELLED,
    ):
        row = _run_row(status=status)
        _patch_control_env(monkeypatch, row=row, tool_row=_persona_row())
        flags: list = []

        async def _set(child_id):
            flags.append(child_id)

        import src.core.redis as redis_mod

        monkeypatch.setattr(redis_mod, "set_subagent_cancel", _set)

        tools = _control_tools()
        payload = json.loads(await tools[1].func(_ctx(), child_id="child-1"))
        assert payload["reason"] == "child_not_running", (status, payload)
        assert row.status == status
        assert flags == []


async def test_interrupt_subagent_is_idempotent_on_an_interrupted_child(monkeypatch):
    """Issue #777 — a second interrupt on the same child rewrites nothing."""
    row = _run_row(status=run_svc.STATUS_INTERRUPTED)
    _patch_control_env(monkeypatch, row=row, tool_row=_persona_row())
    flags: list = []

    async def _set(child_id):
        flags.append(child_id)

    import src.core.redis as redis_mod

    monkeypatch.setattr(redis_mod, "set_subagent_cancel", _set)

    tools = _control_tools()
    payload = json.loads(await tools[1].func(_ctx(), child_id="child-1"))
    assert payload["status"] == "interrupted"
    assert row.status == run_svc.STATUS_INTERRUPTED
    assert flags == []


async def test_interrupt_subagent_refuses_an_unknown_child(monkeypatch):
    _patch_control_env(monkeypatch, row=None)
    tools = _control_tools()
    payload = json.loads(await tools[1].func(_ctx(), child_id="ghost"))
    assert payload["reason"] == "unknown_child"


async def test_subagent_cancel_flag_helpers_round_trip(monkeypatch):
    """The Redis helpers write/exists/delete the per-child key."""
    import src.core.redis as redis_mod

    store: dict = {}

    class _FakeRedis:
        async def setex(self, key, ttl, value):
            store[key] = (ttl, value)

        async def exists(self, key):
            return 1 if key in store else 0

        async def delete(self, key):
            store.pop(key, None)

    async def _get_redis():
        return _FakeRedis()

    monkeypatch.setattr(redis_mod, "get_redis", _get_redis)

    await set_subagent_cancel("child-9")
    assert f"{SUBAGENT_CANCEL_PREFIX}child-9" in store
    assert await check_subagent_cancel("child-9") is True
    await clear_subagent_cancel("child-9")
    assert await check_subagent_cancel("child-9") is False


async def test_consume_subagent_cancel_is_single_use(monkeypatch):
    """Issue #777 — observing the flag consumes it, so a later continuation
    starts with a clean slate."""
    import src.core.redis as redis_mod
    from src.core.redis import consume_subagent_cancel

    store: dict = {}

    class _FakeRedis:
        async def setex(self, key, ttl, value):
            store[key] = (ttl, value)

        async def exists(self, key):
            return 1 if key in store else 0

        async def delete(self, key):
            store.pop(key, None)

    async def _get_redis():
        return _FakeRedis()

    monkeypatch.setattr(redis_mod, "get_redis", _get_redis)

    assert await consume_subagent_cancel("child-9") is False
    await set_subagent_cancel("child-9")
    assert await consume_subagent_cancel("child-9") is True
    assert await check_subagent_cancel("child-9") is False


def test_is_terminal_status_table():
    """Issue #777 — the statuses a control tool must never rewrite."""
    assert run_svc.is_terminal(run_svc.STATUS_COMPLETED) is True
    assert run_svc.is_terminal(run_svc.STATUS_FAILED) is True
    assert run_svc.is_terminal(run_svc.STATUS_CANCELLED) is True
    assert run_svc.is_terminal(run_svc.STATUS_INTERRUPTED) is True
    assert run_svc.is_terminal(run_svc.STATUS_RUNNING) is False
    assert run_svc.is_terminal(None) is False


# ---------------------------------------------------------------------------
# 5. list_subagents
# ---------------------------------------------------------------------------


async def test_list_subagents_returns_described_rows(monkeypatch):
    _patch_control_env(monkeypatch, row=_run_row(), tool_row=_persona_row())
    tools = _control_tools()
    payload = json.loads(await tools[2].func(_ctx()))
    assert payload["subagents"][0]["child_id"] == "child-1"
    assert payload["subagents"][0]["name"] == "Researcher"
    assert payload["subagents"][0]["status"] == "completed"


# ---------------------------------------------------------------------------
# 6. Persistence helpers + the runner wiring
# ---------------------------------------------------------------------------


def test_build_run_carries_identity_and_defaults():
    row = run_svc.build_run(
        child_id="child-7",
        tenant_id=TENANT_ID,
        user_id="",
        session_id=SESSION_ID,
        run_id=None,
        parent_call_id="call-1",
        parent_child_id="child-6",
        persona_tool_id="row-1",
        persona_name="Researcher",
        depth=2,
        ancestry=("row-1", "row-2"),
        model_role="@general",
        model_name="Cheap Model",
        tools=["web_search"],
    )
    assert row.id == "child-7"
    assert row.depth == 2
    assert row.ancestry == ["row-1", "row-2"]
    assert row.parent_child_id == "child-6"
    assert row.status == run_svc.STATUS_RUNNING
    assert row.transcript == []
    assert row.provider == "hub"


def test_append_control_tools_only_with_personas():
    from src.agents.runner import _append_subagent_control_tools

    pool: list = [SimpleNamespace(name="web_search")]
    _append_subagent_control_tools(
        pool,
        [],
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    assert [c.name for c in pool] == ["web_search"]

    _append_subagent_control_tools(
        pool,
        [_persona_row()],
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
    )
    assert [c.name for c in pool][-3:] == [
        "send_to_subagent",
        "interrupt_subagent",
        "list_subagents",
    ]


def test_send_to_subagent_gets_the_delegate_timeout(monkeypatch):
    from src.agents import runner as runner_mod

    send = SimpleNamespace(
        name="send_to_subagent",
        func=_noop,
        _subagent_control="send",
        _subagent_timeout_s=42,
    )
    monkeypatch.setattr(runner_mod, "TOOL_EXECUTION_TIMEOUT", 0.01)

    wrapped = runner_mod._wrap_tools_with_output_cap([send], context_length=8000)
    assert wrapped[0] is send
    assert getattr(send, "_ph_output_cap_wrapped", False) is True


async def _noop():
    return "ok"


def test_child_run_record_defaults():
    child = ChildRun(
        child_id="c1",
        parent_call_id="call",
        parent_child_id=None,
        depth=1,
        ancestry=("row-1",),
        persona_tool_id="row-1",
    )
    assert child.display_depth == 0
    assert child.to_event_fields() == {
        "child_id": "c1",
        "parent_child_id": None,
        "depth": 0,
    }


def test_child_id_trailer_marks_a_delegate_answer():
    from src.tools.subagent import _with_child_id_trailer

    assert _with_child_id_trailer("the answer", "abc") .endswith(
        "[subagent child_id: abc — continue it with send_to_subagent]"
    )
    # a structured failure payload already names the child
    failing = '{"error": "x", "reason": "timeout", "child_id": "abc"}'
    assert _with_child_id_trailer(failing, "abc") == failing
    assert _with_child_id_trailer("", "abc") == ""
