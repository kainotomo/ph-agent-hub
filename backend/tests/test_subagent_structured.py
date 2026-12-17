# =============================================================================
# PH Agent Hub — Parallel fan-out bounding and structured child output (Issue #759)
# =============================================================================
# Covers the two halves of the delegate call contract:
#   * bounded, isolated parallel fan-out (TreeBudget.concurrency_slot +
#     SUBAGENT_MAX_CONCURRENT), and
#   * structured child output (persona output_schema, the single-call
#     structured_output tool, validation, one retry, named failures).
# =============================================================================

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import src.agents.runner as runner_mod
import src.tools.subagent as subagent_mod
from src.agents.child_run import (
    DEFAULT_MAX_CONCURRENT,
    ChildRun,
    TreeBudget,
    tree_budget_from_settings,
)
from src.agents.structured_output import (
    PROBLEM_INVALID,
    PROBLEM_MISSING,
    STRUCTURED_OUTPUT_TOOL_NAME,
    answer_state,
    output_schema_for,
    structured_output_prompt_section,
    provider_supports_structured_output,
    retry_prompt,
    schema_problems,
    validate_instance,
)
from src.agents.subagent_bus import SubagentBus
from src.core.config import settings
from src.core.exceptions import ValidationError
from src.services.tool_service import _validate_subagent_config
from src.tools.subagent import (
    _structured_answer,
    _structured_output_tool,
)

pytestmark = [pytest.mark.unit]

SESSION_ID = "sess-759"

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["answer"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# 1. The pure structured-output helpers
# ---------------------------------------------------------------------------


def test_schema_problems_rejects_what_a_persona_must_not_save():
    assert schema_problems(ANSWER_SCHEMA) is None
    assert schema_problems("nope") == "must be a JSON Schema object"
    assert schema_problems({"type": "array"}) == 'must declare "type": "object"'
    assert (
        schema_problems({"type": "object"})
        == 'must declare a non-empty "properties" object'
    )
    assert (
        schema_problems({"type": "object", "properties": {}})
        == 'must declare a non-empty "properties" object'
    )
    assert (
        schema_problems({"type": "object", "properties": {"a": {"type": "string"}}, "bad": {1, 2}})
        == "must be JSON-serialisable"
    )


def test_output_schema_for_ignores_absent_or_malformed_values():
    assert output_schema_for({"output_schema": ANSWER_SCHEMA}) is ANSWER_SCHEMA
    assert output_schema_for({}) is None
    assert output_schema_for(None) is None
    assert output_schema_for({"output_schema": {"type": "string"}}) is None


def test_validate_instance_checks_the_supported_subset():
    assert validate_instance({"answer": "yes"}, ANSWER_SCHEMA) == []
    errors = validate_instance({}, ANSWER_SCHEMA)
    assert any("required" in e for e in errors)
    errors = validate_instance(
        {"answer": 5, "confidence": "high", "extra": True}, ANSWER_SCHEMA
    )
    assert len(errors) == 3

    list_schema = {
        "type": "object",
        "properties": {
            "sources": {"type": "array", "items": {"type": "string"}},
            "kind": {"enum": ["a", "b"]},
        },
    }
    assert validate_instance({"sources": ["x"], "kind": "a"}, list_schema) == []
    problems = validate_instance({"sources": ["x", 2], "kind": "c"}, list_schema)
    assert any("$[1]" in p or "sources[1]" in p for p in problems)
    assert any("allowed values" in p for p in problems)


def test_answer_state_classifies_missing_invalid_and_valid():
    assert answer_state([], ANSWER_SCHEMA) == (PROBLEM_MISSING, None)
    assert answer_state([{"answer": 1}], ANSWER_SCHEMA) == (PROBLEM_INVALID, None)
    state, value = answer_state(
        [{"answer": "fine"}, {"answer": "second"}], ANSWER_SCHEMA
    )
    assert state is None
    assert value == {"answer": "fine"}  # single-call guard: first wins


def test_prompt_and_retry_prompt_state_the_contract():
    block = structured_output_prompt_section(ANSWER_SCHEMA)
    assert "structured_output" in block
    assert '"required": [' in block
    assert "exactly once" in block

    assert "did not call" in retry_prompt(ANSWER_SCHEMA, PROBLEM_MISSING)
    assert "did not satisfy" in retry_prompt(ANSWER_SCHEMA, PROBLEM_INVALID)


def test_provider_supports_structured_output():
    assert provider_supports_structured_output("hub") is True
    assert provider_supports_structured_output(None) is True
    assert provider_supports_structured_output("acp") is False


# ---------------------------------------------------------------------------
# 2. The structured_output tool itself
# ---------------------------------------------------------------------------


async def test_structured_output_tool_captures_the_arguments():
    sink: list[dict] = []
    tool = _structured_output_tool(ANSWER_SCHEMA, sink)
    assert tool.name == STRUCTURED_OUTPUT_TOOL_NAME
    assert tool.approval_mode == "never_require"
    assert getattr(tool, "_phub_structured_output", False) is True
    assert "schema" in tool.description

    result = await tool.func(answer="42", confidence=0.9)
    assert "recorded" in result
    assert sink == [{"answer": "42", "confidence": 0.9}]


async def test_structured_output_tool_rejects_arguments_outside_the_schema():
    """The framework validates the model's arguments against the schema."""
    sink: list[dict] = []
    tool = _structured_output_tool(ANSWER_SCHEMA, sink)

    with pytest.raises(TypeError):
        await tool.invoke(arguments={"confidence": 0.9})  # missing required
    with pytest.raises(TypeError):
        await tool.invoke(arguments={"answer": "x", "nope": 1})  # additional
    assert sink == []


def test_structured_answer_reports_missing_and_invalid():
    assert _structured_answer(ANSWER_SCHEMA, []) == (None, PROBLEM_MISSING)
    assert _structured_answer(ANSWER_SCHEMA, [{"confidence": 1}]) == (
        None,
        PROBLEM_INVALID,
    )
    payload, problem = _structured_answer(ANSWER_SCHEMA, [{"answer": "ok"}])
    assert problem is None
    assert json.loads(payload) == {"answer": "ok"}


# ---------------------------------------------------------------------------
# 3. Concurrency bound (parallel fan-out)
# ---------------------------------------------------------------------------


async def test_concurrency_slot_counts_children_without_a_bound():
    budget = TreeBudget(max_concurrent=0)
    async with budget.concurrency_slot():
        assert budget.active_children == 1
        async with budget.concurrency_slot():
            assert budget.active_children == 2
        assert budget.active_children == 1
    assert budget.active_children == 0


async def test_concurrency_slot_queues_above_the_limit():
    budget = TreeBudget(max_concurrent=2)
    active: list[int] = []
    peak = 0

    async def _child():
        nonlocal peak
        async with budget.concurrency_slot():
            active.append(1)
            peak = max(peak, len(active), budget.active_children)
            await asyncio.sleep(0.02)
            active.pop()

    await asyncio.gather(*(_child() for _ in range(5)))
    assert peak == 2  # bounded: the fan-out queued instead of refusing
    assert budget.active_children == 0


def test_tree_budget_from_settings_reads_the_concurrency_cap():
    budget = tree_budget_from_settings(
        SimpleNamespace(
            SUBAGENT_MAX_CHILD_RUNS=4,
            SUBAGENT_TREE_MAX_INPUT_TOKENS=0,
            SUBAGENT_MAX_CONCURRENT=2,
        )
    )
    assert budget.max_concurrent == 2
    fallback = tree_budget_from_settings(SimpleNamespace())
    assert fallback.max_concurrent == DEFAULT_MAX_CONCURRENT
    assert settings.SUBAGENT_MAX_CONCURRENT == DEFAULT_MAX_CONCURRENT


async def test_each_delegate_call_gets_its_own_isolation_on_failure(monkeypatch):
    """One child raising must not fail its sibling in the same batch."""
    calls: list[str] = []

    async def _run(**kwargs):
        calls.append(kwargs["task"])
        if kwargs["task"] == "boom":
            raise RuntimeError("sibling exploded")
        return "fine", {"tokens_in": 1, "tokens_out": 1}

    monkeypatch.setattr(subagent_mod, "_run_child", _run)
    tools = subagent_mod.build_delegate_tools(
        [_persona("Researcher", "row-1"), _persona("Coder", "row-2")],
        pool=[],
        tenant_id="t1",
        session_id=SESSION_ID,
        session_data={"id": SESSION_ID},
        used_names=set(),
    )
    ctx = SimpleNamespace(metadata={"call_id": "call-1"})
    bad = json.loads(await tools[0].func(ctx, task="boom"))
    good = await tools[1].func(ctx, task="fine")

    assert bad["reason"] == "child_error"
    assert "sibling exploded" in bad["error"]
    assert good.startswith("fine")
    assert sorted(calls) == ["boom", "fine"]


# ---------------------------------------------------------------------------
# 4. _run_child with a structured-output persona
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


def _persona(name="Researcher", row_id="row-1", config=None):
    return SimpleNamespace(
        id=row_id,
        name=name,
        description=f"{name} persona.",
        config=config
        or {"instructions": "You research.", "model_role": "@general"},
        approval_required=False,
    )


def _update(*contents):
    return SimpleNamespace(contents=list(contents))


def _text(value):
    return SimpleNamespace(type="text", text=value)


def _result(call_id, name, output):
    return SimpleNamespace(
        type="function_result", call_id=call_id, name=name, output=output
    )


def _child_record(provider="hub"):
    return ChildRun(
        child_id="child-759",
        parent_call_id="call-759",
        parent_child_id=None,
        depth=1,
        ancestry=("row-1",),
        persona_tool_id="row-1",
        persona_name="Researcher",
        provider=provider,
    )


async def _run_child_schema(
    schema, stream, *, provider="hub", config=None
):
    tool = _persona(
        config=config
        or {
            "instructions": "You research.",
            "model_role": "@general",
            "output_schema": schema,
        }
    )
    return await subagent_mod._run_child(
        tool=tool,
        delegate_name="delegate_to_researcher",
        config=dict(tool.config or {}),
        task="Find the answer.",
        child_pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
        omitted=[],
        session_id=SESSION_ID,
        tenant_id="tenant-1",
        session_data={"id": SESSION_ID},
        parent_call_id="call-759",
        bus=SubagentBus(SESSION_ID),
        parent_temperature=0.5,
        child=_child_record(provider=provider),
    )


async def test_schemaed_child_gets_the_tool_and_the_prompt_section(child_env):
    _FakeAgent.next_stream = _FakeStream(
        [], SimpleNamespace(text="plain", usage_details=None)
    )
    # no structured call at all -> the retry also misses -> named failure
    text, _usage = await _run_child_schema(ANSWER_SCHEMA, _FakeAgent.next_stream)
    payload = json.loads(text)
    assert payload["reason"] == "structured_output_missing"

    kwargs = _FakeAgent.instances[0].kwargs
    names = [t.name for t in kwargs["tools"]]
    assert STRUCTURED_OUTPUT_TOOL_NAME in names
    assert "web_search" in names
    assert "## Structured answer required" in kwargs["instructions"]
    assert "structured_output" in kwargs["instructions"]


async def test_structured_answer_is_returned_as_json(child_env):
    stream = _FakeStream(
        [
            _update(_text("thinking out loud")),
            _update(
                _result("call-s", STRUCTURED_OUTPUT_TOOL_NAME, "recorded")
            ),
        ],
        SimpleNamespace(text="thinking out loud", usage_details=None),
    )
    _FakeAgent.next_stream = stream
    # Simulate the model's structured_output call landing in the sink by
    # invoking the tool the child was given.
    agent_calls: list = []

    original_run = _FakeAgent.run

    def _run(self, task, stream=False):
        if not agent_calls:
            agent_calls.append(task)
            tool_obj = next(
                t
                for t in self.kwargs["tools"]
                if t.name == STRUCTURED_OUTPUT_TOOL_NAME
            )
            asyncio.get_event_loop().run_until_complete  # noqa: B018 - doc
            # invoke the capture function synchronously via a task
            asyncio.ensure_future(tool_obj.func(answer="42", confidence=0.5))
        return original_run(self, task, stream=stream)

    _FakeAgent.run = _run
    try:
        text, _usage = await _run_child_schema(ANSWER_SCHEMA, stream)
    finally:
        _FakeAgent.run = original_run

    assert json.loads(text) == {"answer": "42", "confidence": 0.5}


async def test_invalid_structured_answer_fails_with_a_named_reason(child_env):
    stream = _FakeStream(
        [_update(_result("call-s", STRUCTURED_OUTPUT_TOOL_NAME, "recorded"))],
        SimpleNamespace(text="", usage_details=None),
    )
    _FakeAgent.next_stream = stream

    original_run = _FakeAgent.run

    def _run(self, task, stream=False):
        tool_obj = next(
            t for t in self.kwargs["tools"] if t.name == STRUCTURED_OUTPUT_TOOL_NAME
        )
        asyncio.ensure_future(tool_obj.func(confidence=0.5))  # missing `answer`
        return original_run(self, task, stream=stream)

    _FakeAgent.run = _run
    try:
        text, _usage = await _run_child_schema(ANSWER_SCHEMA, stream)
    finally:
        _FakeAgent.run = original_run

    payload = json.loads(text)
    assert payload["reason"] == "structured_output_invalid"
    assert "output_schema" in payload["error"]


async def test_unsupported_provider_is_refused_before_the_child_starts(child_env):
    stream = _FakeStream([], SimpleNamespace(text="x", usage_details=None))
    _FakeAgent.next_stream = stream

    text, usage = await _run_child_schema(
        ANSWER_SCHEMA, stream, provider="acp"
    )

    payload = json.loads(text)
    assert payload["reason"] == "provider_unsupported"
    assert "acp" in payload["error"]
    assert _FakeAgent.instances == []  # no child agent was ever built
    assert usage == {"tokens_in": 0, "tokens_out": 0}


async def test_no_schema_means_no_structured_tool_and_plain_text(child_env):
    _FakeAgent.next_stream = _FakeStream(
        [], SimpleNamespace(text="plain answer", usage_details=None)
    )
    text, _usage = await subagent_mod._run_child(
        tool=_persona(),
        delegate_name="delegate_to_researcher",
        config={"instructions": "You research.", "model_role": "@general"},
        task="Do it.",
        child_pool=[SimpleNamespace(name="web_search", approval_mode="never_require")],
        omitted=[],
        session_id=SESSION_ID,
        tenant_id="tenant-1",
        session_data={"id": SESSION_ID},
        parent_call_id="call-1",
        bus=SubagentBus(SESSION_ID),
        parent_temperature=0.5,
        child=_child_record(),
    )

    assert text == "plain answer"
    names = [t.name for t in _FakeAgent.instances[0].kwargs["tools"]]
    assert STRUCTURED_OUTPUT_TOOL_NAME not in names
    assert "## Structured answer required" not in (
        _FakeAgent.instances[0].kwargs["instructions"]
    )


# ---------------------------------------------------------------------------
# 5. Persona config validation
# ---------------------------------------------------------------------------


def test_output_schema_validation_in_tool_service():
    base = {"instructions": "x", "model_role": "@general"}
    _validate_subagent_config({**base, "output_schema": ANSWER_SCHEMA})
    for bad in (
        "not a schema",
        {"type": "string"},
        {"type": "object"},
        {"type": "object", "properties": {}},
    ):
        with pytest.raises(ValidationError):
            _validate_subagent_config({**base, "output_schema": bad})
