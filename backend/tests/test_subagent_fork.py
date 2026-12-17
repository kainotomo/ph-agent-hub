# =============================================================================
# PH Agent Hub — Sub-agent fork: history-seeded children (Issue #756)
# =============================================================================
# A persona may set ``history_mode: "prefix"`` so its child is seeded with the
# delegating conversation up to — but not including — the in-flight turn.
# History is context only: the child's tool pool, grant and non-pausable
# context are exactly the same as for the default ``none`` mode.
# =============================================================================

import json
from types import SimpleNamespace

import pytest

import src.agents.runner as runner_mod
import src.tools.subagent as subagent_mod
from src.agents.subagent_bus import SubagentBus
from src.core.exceptions import ValidationError
from src.services.tool_service import _validate_subagent_config
from src.tools.subagent import _fork_prefix_block, _run_child

pytestmark = [pytest.mark.unit]

SESSION_ID = "sess-756"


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


def _msg(msg_id, sender, text):
    return SimpleNamespace(
        id=msg_id,
        sender=sender,
        content=[{"type": "text", "text": text}],
        summarized=False,
    )


def _history():
    return [
        _msg("m1", "user", "Summarise the workspace docs."),
        _msg("m2", "assistant", "The docs cover the workspace gate."),
        _msg("m3", "user", "Now hand the follow-up to a sub-agent."),
    ]


def _persona(config=None):
    return SimpleNamespace(
        id="row-756",
        name="Researcher",
        description="Research things.",
        config=config
        or {"instructions": "You research.", "model_role": "@general"},
        approval_required=False,
    )


async def _run(bus, tool, stream, **overrides):
    _FakeAgent.next_stream = stream
    kwargs = dict(
        tool=tool,
        delegate_name="delegate_to_researcher",
        config=dict(tool.config or {}),
        task="Find the answer.",
        child_pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
        omitted=[],
        session_id=SESSION_ID,
        tenant_id="tenant-1",
        session_data={"id": SESSION_ID},
        parent_call_id="call-parent",
        bus=bus,
        parent_temperature=0.5,
    )
    kwargs.update(overrides)
    return await _run_child(**kwargs)


def _events(bus):
    return [json.loads(e["data"]) for e in bus.drain_nowait()]


# ---------------------------------------------------------------------------
# _fork_prefix_block
# ---------------------------------------------------------------------------


async def test_prefix_excludes_the_in_flight_turn(monkeypatch):
    async def _history_for(db, session_id, is_temporary):
        return _history()

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    block, count = await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID, "_in_flight_message_id": "m3"},
        context_length=8000,
    )

    assert count == 2
    assert "Summarise the workspace docs." in block
    assert "The docs cover the workspace gate." in block
    assert "Now hand the follow-up to a sub-agent." not in block


async def test_prefix_without_in_flight_id_excludes_the_newest_user_message(
    monkeypatch,
):
    async def _history_for(db, session_id, is_temporary):
        return _history()

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    block, count = await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
        context_length=8000,
    )

    assert count == 2
    assert "Now hand the follow-up to a sub-agent." not in block


async def test_prefix_empty_history_returns_no_block(monkeypatch):
    async def _history_for(db, session_id, is_temporary):
        return []

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    block, count = await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID, "_in_flight_message_id": "m1"},
        context_length=8000,
    )

    assert (block, count) == ("", 0)


async def test_prefix_history_read_failure_falls_back_to_none(monkeypatch):
    async def _boom(db, session_id, is_temporary):
        raise RuntimeError("history store down")

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _boom)

    block, count = await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
        context_length=8000,
    )

    assert (block, count) == ("", 0)


async def test_prefix_reads_temporary_sessions_through_the_same_path(monkeypatch):
    seen: dict = {}

    async def _history_for(db, session_id, is_temporary):
        seen["is_temporary"] = is_temporary
        seen["session_id"] = session_id
        return _history()

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID, "is_temporary": True},
        context_length=8000,
    )

    assert seen == {"is_temporary": True, "session_id": SESSION_ID}


async def test_prefix_respects_the_model_history_budget(monkeypatch):
    """An oversized conversation is bounded by the existing token budget."""
    big = "x" * 40000

    async def _history_for(db, session_id, is_temporary):
        return [
            _msg("m1", "user", big),
            _msg("m2", "assistant", "short reply"),
            _msg("m3", "user", "the in-flight turn"),
        ]

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    block, count = await _fork_prefix_block(
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID, "_in_flight_message_id": "m3"},
        context_length=8000,
    )

    # The budget keeps the newest message and clips what does not fit.
    assert count >= 1
    assert len(block) < len(big)
    assert "the in-flight turn" not in block


# ---------------------------------------------------------------------------
# _run_child with history_mode
# ---------------------------------------------------------------------------


async def test_default_history_mode_sends_no_history_block(child_env, monkeypatch):
    async def _boom(*a, **k):
        raise AssertionError("history must not be read for history_mode=none")

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _boom)

    bus = SubagentBus(SESSION_ID)
    stream = _FakeStream([], SimpleNamespace(text="done", usage_details=None))
    await _run(bus, _persona(), stream)

    instructions = _FakeAgent.instances[-1].kwargs["instructions"]
    assert "## Parent conversation" not in instructions
    start = next(e for e in _events(bus) if e.get("prompt") == "Find the answer.")
    assert start["history_messages"] == 0


async def test_prefix_seeds_the_child_and_reports_the_count(child_env, monkeypatch):
    async def _history_for(db, session_id, is_temporary):
        return _history()

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    tool = _persona(
        {
            "instructions": "You research.",
            "model_role": "@general",
            "history_mode": "prefix",
        }
    )
    bus = SubagentBus(SESSION_ID)
    stream = _FakeStream([], SimpleNamespace(text="done", usage_details=None))
    text, _usage = await _run(
        bus,
        tool,
        stream,
        session_data={"id": SESSION_ID, "_in_flight_message_id": "m3"},
    )

    assert text == "done"
    instructions = _FakeAgent.instances[-1].kwargs["instructions"]
    assert "## Parent conversation (context only)" in instructions
    assert "Summarise the workspace docs." in instructions
    assert "Now hand the follow-up to a sub-agent." not in instructions
    # the task still closes the prompt
    assert instructions.index("## Parent conversation") < instructions.index(
        "## Task"
    )
    start = next(e for e in _events(bus) if e.get("prompt") == "Find the answer.")
    assert start["history_messages"] == 2


async def test_prefix_does_not_change_the_child_tool_pool(child_env, monkeypatch):
    """History is context, never authority: the tool pool is identical."""

    async def _history_for(db, session_id, is_temporary):
        return _history()

    monkeypatch.setattr(runner_mod, "_get_messages_for_session", _history_for)

    none_tool = _persona()
    prefix_tool = _persona(
        {
            "instructions": "You research.",
            "model_role": "@general",
            "history_mode": "prefix",
        }
    )
    await _run(
        SubagentBus(SESSION_ID),
        none_tool,
        _FakeStream([], SimpleNamespace(text="a", usage_details=None)),
    )
    plain_pool = [t.name for t in _FakeAgent.instances[-1].kwargs["tools"]]

    await _run(
        SubagentBus(SESSION_ID),
        prefix_tool,
        _FakeStream([], SimpleNamespace(text="b", usage_details=None)),
        session_data={"id": SESSION_ID, "_in_flight_message_id": "m3"},
    )
    prefix_pool = [t.name for t in _FakeAgent.instances[-1].kwargs["tools"]]

    assert plain_pool == prefix_pool == ["web_search"]


# ---------------------------------------------------------------------------
# Persona config validation
# ---------------------------------------------------------------------------


def test_history_mode_validation():
    base = {"instructions": "x", "model_role": "@general"}
    _validate_subagent_config(base)
    _validate_subagent_config({**base, "history_mode": "none"})
    _validate_subagent_config({**base, "history_mode": "prefix"})
    for bad in ("full", "PREFIX", "", 1, None):
        if bad is None:
            _validate_subagent_config({**base, "history_mode": None})
            continue
        with pytest.raises(ValidationError):
            _validate_subagent_config({**base, "history_mode": bad})
