# =============================================================================
# PH Agent Hub — Subagent Child Run Tests (Issue #574)
# =============================================================================

import json
from types import SimpleNamespace

import pytest

from src.agents import workspace_gate
from src.agents.subagent_bus import SubagentBus
from src.tools.subagent import _run_child

pytestmark = [pytest.mark.unit]


class _FakeStream:
    """Minimal stand-in for MAF's streaming response object."""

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
    """Captures constructor kwargs and returns a canned stream."""

    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _FakeAgent.instances.append(self)

    def run(self, task, stream=False):
        return _FakeAgent.next_stream

    next_stream = None


class _FakeSessionCtx:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc_info):
        return False


def _update(*contents):
    return SimpleNamespace(contents=list(contents))


def _text(value):
    return SimpleNamespace(type="text", text=value)


def _reasoning(value):
    return SimpleNamespace(type="text_reasoning", text=value)


def _call(call_id, name, arguments):
    return SimpleNamespace(
        type="function_call", call_id=call_id, name=name, arguments=arguments
    )


def _result(call_id, name, output):
    return SimpleNamespace(
        type="function_result", call_id=call_id, name=name, output=output
    )


@pytest.fixture
def child_env(monkeypatch):
    """Patch every external dependency of ``_run_child``."""
    import agent_framework

    import src.agents.runner as runner_mod
    import src.core.redis as redis_mod
    import src.db.base as db_base
    import src.models.base as models_base
    import src.services.model_role_service as role_mod

    model = SimpleNamespace(
        name="Cheap Model",
        provider="openai",
        max_tokens=0,
        context_length=8000,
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


def _child_tool():
    return SimpleNamespace(
        id="row-1",
        name="Researcher",
        description="Research things.",
        config={
            "instructions": "You research things.",
            "model_role": "@general",
        },
        approval_required=False,
    )


async def _run(bus, stream, tool=None, **overrides):
    _FakeAgent.next_stream = stream
    tool = tool or _child_tool()
    kwargs = dict(
        tool=tool,
        delegate_name="delegate_to_researcher",
        config=dict(tool.config or {}),
        task="Find the answer.",
        child_pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
        omitted=["send_email"],
        session_id="sess-1",
        tenant_id="tenant-1",
        session_data={"id": "sess-1"},
        parent_call_id="call-parent",
        bus=bus,
        parent_temperature=0.5,
    )
    kwargs.update(overrides)
    return await _run_child(**kwargs)


def _events(bus):
    return bus.drain_nowait()


async def test_happy_path_emits_and_returns(child_env):
    bus = SubagentBus("sess-1")
    final = SimpleNamespace(
        text="Hello world",
        usage_details={"input_token_count": 12, "output_token_count": 3},
    )
    stream = _FakeStream(
        [
            _update(_reasoning("Let me think")),
            _update(_text("Hello ")),
            _update(_call("c1", "web_search", '{"q":')),
            _update(_call("c1", None, '"x"}')),
            _update(_result("c1", "web_search", "result text")),
            _update(_text("world")),
        ],
        final,
    )

    text, usage = await _run(bus, stream)

    assert text == "Hello world"
    assert usage == {"tokens_in": 12, "tokens_out": 3}

    names = [e["event"] for e in _events(bus)]
    assert names == [
        "subagent_start",
        "subagent_reasoning_token",
        "subagent_token",
        "subagent_tool_start",
        "subagent_tool_result",
        "subagent_token",
        "subagent_complete",
    ]


async def test_happy_path_event_payloads(child_env):
    bus = SubagentBus("sess-1")
    final = SimpleNamespace(text="", usage_details={"input_token_count": 5, "output_token_count": 1})
    stream = _FakeStream(
        [
            _update(_call("c1", "web_search", '{"q":"x"}')),
            _update(_result("c1", "web_search", "result text")),
        ],
        final,
    )

    await _run(bus, stream)
    events = {e["event"]: json.loads(e["data"]) for e in _events(bus)}

    start = events["subagent_start"]
    assert start["parent_call_id"] == "call-parent"
    assert start["name"] == "Researcher"
    assert start["model_role"] == "@general"
    assert start["model_name"] == "Cheap Model"
    assert start["tools"] == ["web_search"]
    assert start["omitted"] == ["send_email"]
    assert start["depth"] == 0

    tool_start = events["subagent_tool_start"]
    assert tool_start["tool_name"] == "web_search"
    assert tool_start["arguments"] == {"q": "x"}
    assert tool_start["tool_call_id"] == "c1"

    tool_result = events["subagent_tool_result"]
    assert tool_result["success"] is True
    assert tool_result["output"] == "result text"

    complete = events["subagent_complete"]
    assert complete["success"] is True
    assert complete["tokens_in"] == 5
    assert complete["tokens_out"] == 1
    assert complete["duration_ms"] >= 0


async def test_agent_built_with_child_pool_and_instructions(child_env):
    bus = SubagentBus("sess-1")
    stream = _FakeStream([], SimpleNamespace(text="done", usage_details=None))

    await _run(bus, stream)

    kwargs = _FakeAgent.instances[-1].kwargs
    assert [t.name for t in kwargs["tools"]] == ["web_search"]
    assert "You research things." in kwargs["instructions"]
    assert "## Task" in kwargs["instructions"]
    assert "Find the answer." in kwargs["instructions"]
    assert kwargs["default_options"]["temperature"] == 0.5


async def test_unbound_model_role_returns_error(child_env, monkeypatch):
    import src.services.model_role_service as role_mod

    async def _unbound(db, tenant_id, role):
        return None

    monkeypatch.setattr(role_mod, "resolve_role_model", _unbound)

    bus = SubagentBus("sess-1")
    stream = _FakeStream([], SimpleNamespace(text="", usage_details=None))

    text, usage = await _run(bus, stream)

    payload = json.loads(text)
    assert "error" in payload
    assert "@general" in payload["error"]
    assert usage == {"tokens_in": 0, "tokens_out": 0}

    events = _events(bus)
    assert [e["event"] for e in events] == ["subagent_error"]
    assert "@general" in json.loads(events[0]["data"])["message"]


async def test_zero_timeout_reports_error(child_env):
    bus = SubagentBus("sess-1")
    tool = _child_tool()
    tool.config = dict(tool.config, timeout_s=0)
    stream = _FakeStream([], SimpleNamespace(text="", usage_details=None))

    text, _ = await _run(bus, stream, tool=tool)

    assert "error" in json.loads(text)
    events = _events(bus)
    assert [e["event"] for e in events] == ["subagent_start", "subagent_error"]
    assert "time limit" in json.loads(events[1]["data"])["message"]


async def test_tool_error_output_flagged(child_env):
    bus = SubagentBus("sess-1")
    stream = _FakeStream(
        [_update(_result("c1", "web_search", {"error": "boom"}))],
        SimpleNamespace(text="", usage_details=None),
    )

    await _run(bus, stream)
    result_event = [
        e for e in _events(bus) if e["event"] == "subagent_tool_result"
    ][0]
    assert json.loads(result_event["data"])["success"] is False


async def test_empty_child_text_has_fallback(child_env):
    bus = SubagentBus("sess-1")
    stream = _FakeStream([], SimpleNamespace(text="", usage_details=None))

    text, _ = await _run(bus, stream)

    assert text == "(sub-agent returned no output)"


class _TelemetryFailingStream:
    """Yields one chunk, then mimics MAF's cross-context ContextVar reset."""

    def __init__(self):
        self._index = 0
        self._final_result = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index == 0:
            self._index += 1
            return _update(_text("partial answer"))
        raise ValueError(
            "<Token var=<ContextVar name="
            "'inner_response_telemetry_captured_fields' default=None at 0x1>"
            " at 0x2> was created in a different Context"
        )

    async def aclose(self):
        return None

    async def get_final_response(self):
        return SimpleNamespace(text="partial answer", usage_details=None)


class _BoomStream:
    """Raises a genuine provider error."""

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise RuntimeError("provider exploded")

    async def aclose(self):
        return None

    async def get_final_response(self):
        return SimpleNamespace(text="", usage_details=None)


async def test_tolerates_telemetry_context_error(child_env):
    """A telemetry cleanup artifact must not fail the delegation."""
    bus = SubagentBus("sess-1")

    text, usage = await _run(bus, _TelemetryFailingStream())

    assert text == "partial answer"
    assert usage == {"tokens_in": 0, "tokens_out": 0}
    events = [e["event"] for e in _events(bus)]
    assert "subagent_complete" in events
    assert "subagent_error" not in events


async def test_real_stream_errors_still_propagate(child_env):
    """Genuine errors must not be swallowed as telemetry artifacts.

    ``_run_child`` re-raises them; the delegate wrapper converts the failure
    into a structured error dict and emits ``subagent_error`` (covered by
    tests/test_subagent_wiring.py).
    """
    bus = SubagentBus("sess-1")

    with pytest.raises(RuntimeError, match="provider exploded"):
        await _run(bus, _BoomStream())


async def test_final_response_text_takes_precedence(child_env):
    """Partial deltas must not win over the authoritative final response."""
    bus = SubagentBus("sess-1")
    final = SimpleNamespace(text="complete answer", usage_details=None)
    stream = _FakeStream([_update(_text("partial"))], final)

    text, _ = await _run(bus, stream)

    assert text == "complete answer"


def _approval_request(name="workspace_write_file"):
    return SimpleNamespace(
        type="function_approval_request",
        function_call=SimpleNamespace(name=name),
    )


async def test_approval_request_keeps_partial_work_and_names_tool(child_env):
    bus = SubagentBus("sess-1")
    final = SimpleNamespace(text="", usage_details=None)
    stream = _FakeStream(
        [
            _update(_text("I read the files. ")),
            _update(_call("c1", "workspace_read_file", '{"path":"a.py"}')),
            _update(_result("c1", "workspace_read_file", "content")),
            _update(_call("c2", "workspace_write_file", '{"path":"a.py"}')),
            _update(_approval_request()),
        ],
        final,
    )

    text, _ = await _run(
        bus, stream, approval_withheld=["workspace_write_file"]
    )

    payload = json.loads(text)
    assert payload["reason"] == "approval_required"
    assert payload["partial_output"] == "I read the files."
    assert "workspace_write_file" in payload["error"]
    assert payload["tools_used"] == ["workspace_read_file"]
    assert payload["withheld_tools"] == ["workspace_write_file"]
    assert "apply the change yourself" in payload["guidance"].lower()
    events = _events(bus)
    assert [e["event"] for e in events][-1] == "subagent_error"
    assert json.loads(events[-1]["data"])["reason"] == "approval_required"


class _ApprovalRaisingStream:
    """Yields one text chunk, then raises MAF's approval exception."""

    def __init__(self):
        self._index = 0
        self._final_result = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._index == 0:
            self._index += 1
            return _update(_text("partial answer"))
        from agent_framework import UserInputRequiredException

        raise UserInputRequiredException([])

    async def aclose(self):
        return None

    async def get_final_response(self):
        return SimpleNamespace(text="", usage_details=None)


async def test_raised_approval_exception_keeps_partial_work(child_env):
    bus = SubagentBus("sess-1")

    text, _ = await _run(bus, _ApprovalRaisingStream())

    payload = json.loads(text)
    assert payload["reason"] == "approval_required"
    assert payload["partial_output"] == "partial answer"


async def test_step_cap_returns_partial_work_and_reason(child_env):
    bus = SubagentBus("sess-1")
    tool = _child_tool()
    tool.config = dict(tool.config, max_steps=1)
    stream = _FakeStream(
        [
            _update(_text("working on it ")),
            _update(_call("c1", "web_search", '{"q":"x"}')),
            _update(_result("c1", "web_search", "result text")),
            _update(_text("never reached")),
        ],
        SimpleNamespace(text="", usage_details=None),
    )

    text, _ = await _run(bus, stream, tool=tool)

    payload = json.loads(text)
    assert payload["reason"] == "step_limit"
    assert payload["steps_completed"] == 1
    assert "after 1 tool rounds" in payload["error"]
    assert "working on it" in payload["partial_output"]


async def test_invalid_max_steps_falls_back_to_global_default(child_env):
    bus = SubagentBus("sess-1")
    tool = _child_tool()
    tool.config = dict(tool.config, max_steps="bogus")
    stream = _FakeStream(
        [
            _update(_call("c1", "web_search", '{"q":"x"}')),
            _update(_result("c1", "web_search", "result text")),
        ],
        SimpleNamespace(text="done", usage_details=None),
    )

    text, _ = await _run(bus, stream, tool=tool)

    assert text == "done"


class _ContextCapturingStream(_FakeStream):
    """Records the workspace context visible while the child streams."""

    def __init__(self, updates, final):
        super().__init__(updates, final)
        self.captured = None

    async def __anext__(self):
        if self.captured is None:
            self.captured = workspace_gate.current_context()
        return await super().__anext__()


async def test_child_runs_in_non_pausable_context_with_grant(child_env):
    bus = SubagentBus("sess-1")
    stream = _ContextCapturingStream([], SimpleNamespace(text="done", usage_details=None))
    parent_token = workspace_gate.set_run_context(
        run_id="run-1",
        session_id="sess-1",
        user_id="user-1",
        tenant_id="tenant-1",
        is_temporary=False,
        user_message="do the task",
        # Issue #778 — a child inherits the session's *unattended* authority,
        # which is `full` at workspace/full access and `off` at ask.
        access="full",
    )
    try:
        text, _ = await _run(bus, stream, grant="inherit")
        parent = workspace_gate.current_context()
    finally:
        workspace_gate.reset_run_context(parent_token)

    assert text == "done"
    captured = stream.captured
    assert captured is not None
    assert captured.pauses_allowed is False
    assert captured.grant == "full"
    assert captured.run_id == "run-1"
    assert captured.user_id == "user-1"
    # The parent's context is restored once the child finished.
    assert parent is not None
    assert parent.pauses_allowed is True
    assert parent.grant == "off"


async def test_capability_block_describes_grant(child_env):
    bus = SubagentBus("sess-1")
    stream = _FakeStream([], SimpleNamespace(text="done", usage_details=None))
    capable = SimpleNamespace(name="workspace_write_file", _phub_approval_capable=True)

    await _run(
        bus,
        stream,
        grant="full",
        child_pool=[capable],
        approval_withheld=[],
    )

    instructions = _FakeAgent.instances[-1].kwargs["instructions"]
    assert "You may modify the workspace and run commands" in instructions
    assert "## Task" in instructions


async def test_capability_block_for_read_only_child(child_env):
    bus = SubagentBus("sess-1")
    stream = _FakeStream([], SimpleNamespace(text="done", usage_details=None))

    await _run(bus, stream, grant="off", approval_withheld=["workspace_write_file"])

    instructions = _FakeAgent.instances[-1].kwargs["instructions"]
    assert "read-only access to the remote workspace" in instructions
    assert "workspace_write_file" in instructions
    assert "EXPECTED_SHA256" in instructions


# ---------------------------------------------------------------------------
# Issue #777 — the per-child interrupt flag is consumed, on every exit path
# ---------------------------------------------------------------------------


class _FakeCancelRedis:
    """In-memory stand-in for the Redis cancel-flag helpers."""

    def __init__(self) -> None:
        self.store: dict = {}

    async def setex(self, key, ttl, value):
        self.store[key] = (ttl, value)

    async def exists(self, key):
        return 1 if key in self.store else 0

    async def delete(self, key):
        self.store.pop(key, None)


def _cancel_redis(monkeypatch):
    import src.core.redis as redis_mod

    fake = _FakeCancelRedis()

    async def _get_redis():
        return fake

    monkeypatch.setattr(redis_mod, "get_redis", _get_redis)
    return fake


def _child_record(child_id="child-int"):
    from src.agents.child_run import ChildRun

    return ChildRun(
        child_id=child_id,
        parent_call_id="call-parent",
        parent_child_id=None,
        depth=1,
        ancestry=("row-1",),
        persona_tool_id="row-1",
        persona_name="Researcher",
    )


async def test_interrupted_child_consumes_the_flag(child_env, monkeypatch):
    """Observing the interrupt also removes the flag (Issue #777)."""
    from src.core.redis import check_subagent_cancel, set_subagent_cancel

    _cancel_redis(monkeypatch)
    await set_subagent_cancel("child-int")
    bus = SubagentBus("sess-1")
    stream = _FakeStream(
        [_update(_text("partial"))],
        SimpleNamespace(text="done", usage_details=None),
    )

    text, _ = await _run(bus, stream, child=_child_record())

    assert json.loads(text)["reason"] == "interrupted"
    assert await check_subagent_cancel("child-int") is False


async def test_continued_child_runs_after_a_genuine_interrupt(
    child_env, monkeypatch
):
    """Issue #777 — ``send_to_subagent`` after an interrupt no longer dies on
    its first step, because the flag was consumed by the run it stopped."""
    from src.core.redis import set_subagent_cancel

    _cancel_redis(monkeypatch)
    await set_subagent_cancel("child-int")
    first_bus = SubagentBus("sess-1")
    first_stream = _FakeStream(
        [_update(_text("partial"))],
        SimpleNamespace(text="partial", usage_details=None),
    )
    first_text, _ = await _run(first_bus, first_stream, child=_child_record())
    assert json.loads(first_text)["reason"] == "interrupted"

    second_bus = SubagentBus("sess-1")
    second_stream = _FakeStream(
        [_update(_text("done"))],
        SimpleNamespace(text="done", usage_details=None),
    )
    text, _ = await _run(second_bus, second_stream, child=_child_record())

    assert text == "done"


async def test_success_exit_clears_a_leftover_flag(child_env, monkeypatch):
    """The ``finally`` clear is the backstop for any terminal path (Issue #777)."""
    from src.core.redis import check_subagent_cancel, set_subagent_cancel

    _cancel_redis(monkeypatch)
    await set_subagent_cancel("child-int")
    monkeypatch.setattr(
        "src.core.redis.consume_subagent_cancel",
        _never_interrupted,
        raising=False,
    )
    bus = SubagentBus("sess-1")
    stream = _FakeStream(
        [_update(_text("done"))],
        SimpleNamespace(text="done", usage_details=None),
    )

    text, _ = await _run(bus, stream, child=_child_record())

    assert text == "done"
    assert await check_subagent_cancel("child-int") is False


async def _never_interrupted(child_id: str) -> bool:
    return False
