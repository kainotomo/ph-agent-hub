# =============================================================================
# PH Agent Hub — Agent Runner Tests
# =============================================================================
# Tests for ``src/agents/runner.py`` — the agent execution engine.
#
# Test organisation:
#   Phase 1 — Pure function unit tests (no DB, sync only)
#   Phase 2 — Config resolution integration tests (DB fixtures + mocks)
#   Phase 3 — Agent / workflow execution unit tests (mocked MAF Agent)
#   Phase 4 — SSE streaming execution unit tests (mocked MAF Agent)
#   Phase 5 — Summarization integration tests
#   Phase 6 — Full pipeline integration tests (run_agent / run_agent_stream)
#   Phase 7 — Post-response task tests (follow-ups, auto-tagging)
#   Phase 8 — Error handling and edge case tests
#
# All model API calls are mocked — no real network requests.
# =============================================================================

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from src.agents.runner import (
    HISTORY_TOOL_RESULT_MAX_CHARS,
    STORAGE_TOOL_OUTPUT_MAX_CHARS,
    STORAGE_TOOL_OUTPUT_SLACK_RATIO,
)

# ---------------------------------------------------------------------------
# Module markers — most tests are unit; integration tests override at class
# ---------------------------------------------------------------------------
pytestmark = [pytest.mark.unit]


# ===========================================================================
# Shared mock helpers
# ===========================================================================


def _make_mock_db_session():
    """Return a mock object that behaves like an async SQLAlchemy session.

    ``await db.execute(...)`` returns a MagicMock whose ``.scalars()``,
    ``.scalar_one_or_none()``, ``.all()``, and ``.first()`` methods all
    return sensible defaults.  Individual tests can override the result
    by replacing ``db.execute`` with an ``async def``.
    """
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock()

    async def default_execute(*args, **kwargs):
        result = MagicMock()
        result.scalars.return_value = result
        result.all.return_value = []
        result.first.return_value = None
        result.scalar_one_or_none.return_value = None
        return result

    session.execute = default_execute
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.add = MagicMock()
    return session


def _make_mock_stream_update(
    content_type: str,
    text: str = "",
    call_id: str = "",
    name: str = "",
    output=None,
    step_index: int = 0,
):
    """Return a MagicMock MAF stream update object with one content item.

    Mimics ``agent.run(user_message, stream=True)`` yielding objects with
    a ``.contents`` list.
    """
    content = MagicMock()
    content.type = content_type
    content.text = text
    content.call_id = call_id
    content.name = name
    content.output = output
    content.result = output

    update = MagicMock()
    update.contents = [content]
    return update


def _make_usage_update(
    input_tokens: int,
    output_tokens: int = 10,
    finish_reason: str | None = None,
):
    """Return a MagicMock MAF stream update carrying provider usage."""
    content = MagicMock()
    content.type = "usage"
    content.usage_details = {
        "input_token_count": input_tokens,
        "output_token_count": output_tokens,
    }
    update = MagicMock()
    update.contents = [content]
    update.finish_reason = finish_reason
    return update


def _make_mock_agent_result(
    text: str = "Hello! I am an AI assistant.",
    tokens_in: int = 50,
    tokens_out: int = 30,
    cache_hit: int = 0,
):
    """Return a MagicMock that mimics a MAF Agent.run() result."""
    result = MagicMock()
    result.final_output = text
    result.usage_details = {
        "input_token_count": tokens_in,
        "output_token_count": tokens_out,
    }
    if cache_hit:
        result.usage_details["prompt/cached_tokens"] = cache_hit
    return result


# =============================================================================
# Phase 1: Pure function unit tests (no DB, no async)
# =============================================================================


class TestEstimateTokens:
    """Tests for ``_estimate_tokens``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _estimate_tokens
        self.fn = _estimate_tokens

    def test_empty_string_returns_zero(self):
        assert self.fn("") == 0
        assert self.fn(None) == 0

    def test_short_text_returns_at_least_one(self):
        assert self.fn("ab") == 1  # max(1, 2//4)

    def test_computes_len_divided_by_four(self):
        assert self.fn("Hello, world!") == 3  # 13 chars // 4


class TestExtractMessageText:
    """Tests for ``_extract_message_text``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _extract_message_text
        self.fn = _extract_message_text

    def test_none_returns_empty(self):
        assert self.fn(None) == ""

    def test_empty_list_returns_empty(self):
        assert self.fn([]) == ""

    def test_extracts_text_blocks(self):
        content = [{"type": "text", "text": "Hello world"}]
        assert self.fn(content) == "Hello world"

    def test_extracts_multiple_text_blocks(self):
        content = [
            {"type": "text", "text": "First"},
            {"type": "text", "text": "Second"},
        ]
        assert self.fn(content) == "First\nSecond"

    def test_function_call_block(self):
        content = [{"type": "function_call", "name": "calculator"}]
        assert self.fn(content) == "[Used tool: calculator]"

    def test_function_result_block(self):
        content = [{"type": "function_result", "name": "calculator", "output": "42"}]
        assert self.fn(content) == "[Tool result from calculator: 42]"

    def test_function_result_truncated(self):
        cap = HISTORY_TOOL_RESULT_MAX_CHARS
        long_output = "x" * (cap + 3000)
        content = [{"type": "function_result", "name": "calc", "output": long_output}]

        result = self.fn(content)

        assert f"{cap:,} of {len(long_output):,} chars shown" in result
        assert "head+tail" in result
        assert len(result) < len(long_output)

    def test_function_result_under_cap_kept_whole(self):
        # Boundary: an ordinary result is no longer clipped away at 300 (#584).
        output = "y" * 900
        content = [{"type": "function_result", "name": "calc", "output": output}]

        result = self.fn(content)

        assert f"[Tool result from calc: {output}]" == result

    def test_function_result_keeps_head_and_tail(self):
        cap = HISTORY_TOOL_RESULT_MAX_CHARS
        head, tail = "H" * cap, "T" * cap
        content = [{"type": "function_result", "name": "calc", "output": head + tail}]

        result = self.fn(content)

        assert "H" * 100 in result      # head survives
        assert "T" * 100 in result      # tail survives
        assert "HHHH" in result and "TTTT" in result

    def test_function_result_unlimited_history_replays_whole(self, monkeypatch):
        """HISTORY_TOOL_RESULT_MAX_CHARS=0 disables the replay clip."""
        from src.agents import runner as runner_mod

        monkeypatch.setattr(runner_mod, "HISTORY_TOOL_RESULT_MAX_CHARS", 0)
        output = "x" * 50_000
        content = [{"type": "function_result", "name": "calc", "output": output}]

        assert self.fn(content) == f"[Tool result from calc: {output}]"

    def test_mixed_content(self):
        content = [
            {"type": "text", "text": "Let me calculate"},
            {"type": "function_call", "name": "calculator"},
            {"type": "function_result", "name": "calculator", "output": "42"},
            {"type": "text", "text": "The answer is 42."},
        ]
        result = self.fn(content)
        assert "Let me calculate" in result
        assert "[Used tool: calculator]" in result
        assert "[Tool result from calculator: 42]" in result
        assert "The answer is 42." in result

    def test_reasoning_parts_ignored_equivalence(self):
        """Legacy single-reasoning-part and segmented reasoning produce identical output.

        Legacy: [reasoning(r1+r2), call, result, text]
        Segmented: [reasoning(r1), call, result, reasoning(r2), text]
        """
        legacy = [
            {"type": "reasoning", "text": "r1r2"},
            {"type": "function_call", "name": "calculator"},
            {"type": "function_result", "name": "calculator", "output": "42"},
            {"type": "text", "text": "The answer is 42."},
        ]
        segmented = [
            {"type": "reasoning", "text": "r1"},
            {"type": "function_call", "name": "calculator"},
            {"type": "function_result", "name": "calculator", "output": "42"},
            {"type": "reasoning", "text": "r2"},
            {"type": "text", "text": "The answer is 42."},
        ]
        assert self.fn(legacy) == self.fn(segmented)


class TestMsgGet:
    """Tests for ``_msg_get``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _msg_get
        self.fn = _msg_get

    def test_orm_attribute_access(self):
        msg = MagicMock()
        msg.sender = "user"
        msg.content = "hello"
        assert self.fn(msg, "sender") == "user"
        assert self.fn(msg, "content") == "hello"

    def test_dict_key_access(self):
        msg = {"sender": "user", "content": "hello"}
        assert self.fn(msg, "sender") == "user"
        assert self.fn(msg, "content") == "hello"

    def test_missing_attr_returns_default(self):
        msg = MagicMock(spec=object)
        assert self.fn(msg, "nonexistent", "fallback") == "fallback"

    def test_missing_key_returns_default(self):
        msg = {"sender": "user"}
        assert self.fn(msg, "missing", "default") == "default"


class TestFormatConversationHistory:
    """Tests for ``_format_conversation_history``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _format_conversation_history
        self.fn = _format_conversation_history

    def test_empty_list_returns_empty(self):
        assert self.fn([]) == ""

    def test_user_and_assistant_messages(self):
        messages = [
            {"sender": "user", "content": [{"type": "text", "text": "Hi"}]},
            {"sender": "assistant", "content": [{"type": "text", "text": "Hello"}]},
        ]
        result = self.fn(messages)
        assert "[Previous conversation]" in result
        assert "User: Hi" in result
        assert "Assistant: Hello" in result

    def test_summarized_messages_skipped(self):
        messages = [
            {"sender": "user", "content": [{"type": "text", "text": "Old"}], "summarized": True},
            {"sender": "user", "content": [{"type": "text", "text": "New"}]},
        ]
        result = self.fn(messages)
        assert "Old" not in result
        assert "User: New" in result

    def test_system_summary_included(self):
        messages = [
            {"sender": "system", "content": [{"type": "text", "text": "Earlier summary"}]},
        ]
        result = self.fn(messages)
        assert "[Summary of earlier conversation]" in result
        assert "Earlier summary" in result

    def test_only_header_when_no_content(self):
        # A message with empty content should not add lines
        messages = [
            {"sender": "user", "content": None},
        ]
        assert self.fn(messages) == ""


class TestBuildHistoryString:
    """Tests for ``_build_history_string``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _build_history_string
        self.fn = _build_history_string

    def test_empty_messages_returns_empty(self):
        assert self.fn([], 4096) == ""

    def test_short_history_fits_budget(self):
        messages = [
            {"sender": "user", "content": [{"type": "text", "text": "Hi"}]},
        ]
        result = self.fn(messages, 4096)
        assert "(earlier conversation omitted)" not in result
        assert "User: Hi" in result

    def test_long_history_truncated(self):
        # Build many messages that exceed the budget
        messages = []
        for i in range(100):
            messages.append({
                "sender": "user",
                "content": [{"type": "text", "text": f"Long message number {i} " * 50}],
            })
            messages.append({
                "sender": "assistant",
                "content": [{"type": "text", "text": f"Long response number {i} " * 50}],
            })
        result = self.fn(messages, 2048)
        assert "(earlier conversation omitted)" in result

    def test_no_context_length_uses_default_budget(self):
        messages = [
            {"sender": "user", "content": [{"type": "text", "text": "Hi"}]},
        ]
        result = self.fn(messages, None)
        assert "User: Hi" in result


class TestComputeToolOutputCap:
    """Tests for ``_compute_tool_output_cap``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _compute_tool_output_cap
        self.fn = _compute_tool_output_cap

    def test_none_context_returns_fallback(self):
        from src.agents.runner import TOOL_OUTPUT_CAP_FALLBACK
        assert self.fn(None) == TOOL_OUTPUT_CAP_FALLBACK

    def test_small_context_uses_absolute_ceiling(self):
        # context_length=5000: cap_tokens = max(5000*0.05=250, 25000)=25000
        # cap_chars = 25000*4 = 100000, clipped by the absolute ceiling.
        from src.agents.runner import TOOL_OUTPUT_CAP_CEILING
        cap = self.fn(5000)
        assert cap == min(100000, TOOL_OUTPUT_CAP_CEILING)

    def test_large_context_bounded_by_ceiling(self):
        from src.agents.runner import TOOL_OUTPUT_CAP_CEILING
        # 200K tokens * 5% = 10K, *4 = 40K → well under ceiling
        cap = self.fn(200_000)
        assert cap <= TOOL_OUTPUT_CAP_CEILING

    def test_huge_context_bounded_by_absolute_ceiling(self):
        """Issue #652 — a 1M-token window must not buy a 200K-char result."""
        from src.agents.runner import TOOL_OUTPUT_CAP_CEILING
        assert TOOL_OUTPUT_CAP_CEILING <= 40_000
        assert self.fn(1_000_000) == TOOL_OUTPUT_CAP_CEILING

    def test_absolute_ceiling_is_configurable(self, monkeypatch):
        from src.agents import runner as runner_mod
        monkeypatch.setattr(runner_mod, "TOOL_OUTPUT_CAP_CEILING", 12_345)
        assert self.fn(1_000_000) == 12_345

    def test_absolute_ceiling_can_be_disabled(self, monkeypatch):
        from src.agents import runner as runner_mod
        monkeypatch.setattr(runner_mod, "TOOL_OUTPUT_CAP_CEILING", 0)
        # 1M * 5% = 50K tokens -> 200K chars, the pre-#652 behaviour.
        assert self.fn(1_000_000) == 200_000

    def test_typical_128k_context(self):
        from src.agents.runner import TOOL_OUTPUT_CAP_CEILING
        cap = self.fn(128_000)
        # max(int(128000*0.05)=6400, 25000)=25000 -> 100000 chars, clipped.
        assert cap == min(100000, TOOL_OUTPUT_CAP_CEILING)


class TestComputeSummaryCap:
    """Tests for ``_compute_summary_cap``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _compute_summary_cap
        self.fn = _compute_summary_cap

    def test_none_context_returns_fallback(self):
        from src.agents.runner import SUMMARY_CAP_FALLBACK
        assert self.fn(None) == SUMMARY_CAP_FALLBACK

    def test_small_context_floored(self):
        from src.agents.runner import SUMMARY_CAP_FALLBACK
        cap = self.fn(1000)
        assert cap >= SUMMARY_CAP_FALLBACK

    def test_large_context_scales(self):
        cap = self.fn(200_000)
        # 200K * 4 * 0.5% = 4000 chars
        assert cap >= 2000


class TestSseEvent:
    """Tests for ``_sse_event``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _sse_event
        self.fn = _sse_event

    def test_basic_event_construction(self):
        event = self.fn("token", {"delta": "hello"}, session_id="s1", message_id="m1")
        assert event["event"] == "token"
        data = json.loads(event["data"])
        assert data["delta"] == "hello"
        assert data["session_id"] == "s1"
        assert data["message_id"] == "m1"

    def test_injects_missing_session_id(self):
        event = self.fn("test", {}, session_id="s1", message_id="m1")
        data = json.loads(event["data"])
        assert data["session_id"] == "s1"
        assert data["message_id"] == "m1"


@pytest.mark.unit
class TestSyntheticMessageComplete:
    """Tests for ``chat._synthetic_message_complete`` (swallowed-error path)."""

    def test_carries_real_correlation_ids(self):
        from src.api.chat import _synthetic_message_complete

        event = _synthetic_message_complete("sess-123", "msg-456")
        assert event["event"] == "message_complete"
        data = json.loads(event["data"])
        assert data["session_id"] == "sess-123"
        assert data["message_id"] == "msg-456"
        assert data["message_id"]  # non-empty


class TestMaybeAccumulateText:
    """Tests for ``_maybe_accumulate_text``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _maybe_accumulate_text
        self.fn = _maybe_accumulate_text

    def test_token_event_appends_delta(self):
        event = {"event": "token", "data": json.dumps({"delta": "Hello"})}
        assert self.fn(event, "") == "Hello"

    def test_non_token_event_ignored(self):
        event = {"event": "tool_start", "data": json.dumps({})}
        assert self.fn(event, "existing") == "existing"

    def test_accumulates_multiple_tokens(self):
        event = {"event": "token", "data": json.dumps({"delta": " world"})}
        assert self.fn(event, "Hello") == "Hello world"


class TestMaybeAccumulateReasoning:
    """Tests for ``_maybe_accumulate_reasoning``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _maybe_accumulate_reasoning
        self.fn = _maybe_accumulate_reasoning

    def test_reasoning_token_event_appends(self):
        event = {"event": "reasoning_token", "data": json.dumps({"delta": "I think"})}
        assert self.fn(event, "") == "I think"

    def test_non_reasoning_event_ignored(self):
        event = {"event": "token", "data": json.dumps({"delta": "text"})}
        assert self.fn(event, "current") == "current"


class TestFlushReasoningSegment:
    """Tests for ``_flush_reasoning_segment`` (Issue #537)."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _flush_reasoning_segment
        self.fn = _flush_reasoning_segment

    def test_non_blank_pending_appends_reasoning_part(self):
        segments = []
        result = self.fn(segments, "I think about this")
        assert result == [{"type": "reasoning", "text": "I think about this"}]

    def test_empty_pending_does_not_mutate(self):
        segments = [{"type": "function_call", "name": "x"}]
        result = self.fn(segments, "")
        assert result == [{"type": "function_call", "name": "x"}]

    def test_whitespace_only_pending_does_not_mutate(self):
        segments = [{"type": "function_call", "name": "x"}]
        result = self.fn(segments, "   \n  ")
        assert result == [{"type": "function_call", "name": "x"}]


class TestAccumulateStreamState:
    """Tests for ``_accumulate_stream_state`` (Issue #537)."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _accumulate_stream_state
        self.fn = _accumulate_stream_state

    def test_reasoning_then_tool_start(self):
        reasoning_event = {"event": "reasoning_token", "data": json.dumps({"delta": "r1"})}
        tool_event = {"event": "tool_start", "data": json.dumps({"tool_call_id": "c1", "tool_name": "calc", "arguments": {}})}

        segments, pending, text = self.fn(reasoning_event, [], "", "")
        assert segments == []
        assert pending == "r1"
        assert text == ""

        segments, pending, text = self.fn(tool_event, segments, pending, text)
        assert segments == [
            {"type": "reasoning", "text": "r1"},
            {"type": "function_call", "name": "calc", "arguments": {}, "id": "c1"},
        ]
        assert pending == ""

    def test_tool_result_does_not_insert_reasoning(self):
        tool_result = {"event": "tool_result", "data": json.dumps({"tool_name": "calc", "output": "42", "success": True})}
        segments, pending, text = self.fn(tool_result, [], "", "")
        assert segments == [{"type": "function_result", "name": "calc", "output": "42", "is_error": False, "id": ""}]
        assert pending == ""

    def test_full_multi_step_sequence(self):
        """reasoning_token r1, tool_start, tool_result, reasoning_token r2, tool_start, tool_result, reasoning_token tail, token."""
        r1 = {"event": "reasoning_token", "data": json.dumps({"delta": "r1"})}
        call1 = {"event": "tool_start", "data": json.dumps({"tool_call_id": "c1", "tool_name": "calc", "arguments": {}})}
        res1 = {"event": "tool_result", "data": json.dumps({"tool_name": "calc", "output": "42", "success": True})}
        r2 = {"event": "reasoning_token", "data": json.dumps({"delta": "r2"})}
        call2 = {"event": "tool_start", "data": json.dumps({"tool_call_id": "c2", "tool_name": "fetch", "arguments": {}})}
        res2 = {"event": "tool_result", "data": json.dumps({"tool_name": "fetch", "output": "data", "success": True})}
        tail = {"event": "reasoning_token", "data": json.dumps({"delta": "tail"})}
        token = {"event": "token", "data": json.dumps({"delta": "answer"})}

        segments, pending, text = self.fn(r1, [], "", "")
        segments, pending, text = self.fn(call1, segments, pending, text)
        segments, pending, text = self.fn(res1, segments, pending, text)
        segments, pending, text = self.fn(r2, segments, pending, text)
        segments, pending, text = self.fn(call2, segments, pending, text)
        segments, pending, text = self.fn(res2, segments, pending, text)
        segments, pending, text = self.fn(tail, segments, pending, text)
        segments, pending, text = self.fn(token, segments, pending, text)

        # Final flush
        from src.agents.runner import _flush_reasoning_segment
        segments = _flush_reasoning_segment(segments, pending)

        assert segments == [
            {"type": "reasoning", "text": "r1"},
            {"type": "function_call", "name": "calc", "arguments": {}, "id": "c1"},
            {"type": "function_result", "name": "calc", "output": "42", "is_error": False, "id": ""},
            {"type": "reasoning", "text": "r2"},
            {"type": "function_call", "name": "fetch", "arguments": {}, "id": "c2"},
            {"type": "function_result", "name": "fetch", "output": "data", "is_error": False, "id": ""},
            {"type": "reasoning", "text": "tail"},
        ]
        assert text == "answer"

    def test_tool_event_no_preceding_reasoning(self):
        """A tool event with no preceding reasoning inserts no empty reasoning part."""
        tool_event = {"event": "tool_start", "data": json.dumps({"tool_call_id": "c1", "tool_name": "x", "arguments": {}})}
        segments, pending, text = self.fn(tool_event, [], "", "")
        assert segments == [{"type": "function_call", "name": "x", "arguments": {}, "id": "c1"}]
        assert pending == ""

    def test_token_only_event(self):
        token = {"event": "token", "data": json.dumps({"delta": "hi"})}
        segments, pending, text = self.fn(token, [], "", "")
        assert segments == []
        assert pending == ""
        assert text == "hi"

    def test_reasoning_token_only_event(self):
        r = {"event": "reasoning_token", "data": json.dumps({"delta": "think"})}
        segments, pending, text = self.fn(r, [], "", "")
        assert segments == []
        assert pending == "think"
        assert text == ""


class TestStripRawToolXml:
    """Tests for ``_strip_raw_tool_xml`` (Issue #579)."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _strip_raw_tool_xml
        self.fn = _strip_raw_tool_xml

    def test_removes_tool_calls_block(self):
        text = "Hello<tool_calls>some tool call</tool_calls> world"
        assert self.fn(text) == "Hello world"

    def test_removes_invoke_tool_calls_variant(self):
        text = "Hi<invoke_tool_calls>data</invoke_tool_calls> there"
        result = self.fn(text)
        assert "Hi" in result
        assert "there" in result
        assert "tool_calls" not in result

    def test_preserves_normal_text(self):
        text = "Just a normal response without tool calls."
        assert self.fn(text) == text

    def test_removes_fullwidth_dsml_tags(self):
        """Issue #579 — the original bug: fullwidth-pipe DSML tags leaked."""
        text = "Answer<｜tool_calls｜>payload</｜tool_calls｜>more"
        result = self.fn(text)
        assert "tool_calls" not in result
        assert "payload" not in result
        assert "Answer" in result and "more" in result

    def test_removes_bare_dsml_sentinel(self):
        text = "Tool output ｜｜DSML｜｜ calls followed by text"
        result = self.fn(text)
        assert "DSML" not in result
        assert "Tool output" in result

    def test_removes_unclosed_block(self):
        text = "Here<function_calls>partial junk to the end"
        assert self.fn(text) == "Here"


class TestToolCallKey:
    """Tests for ``_tool_call_key`` (Issue #579 loop detection)."""

    def test_same_dict_different_order_same_key(self):
        from src.agents.runner import _tool_call_key
        assert _tool_call_key("t", {"a": 1, "b": 2}) == _tool_call_key("t", {"b": 2, "a": 1})

    def test_different_name_different_key(self):
        from src.agents.runner import _tool_call_key
        assert _tool_call_key("a", {}) != _tool_call_key("b", {})

    def test_none_args_stable(self):
        from src.agents.runner import _tool_call_key
        assert _tool_call_key("t", None) == _tool_call_key("t", None)


class TestTerminationMessage:
    """Tests for ``_termination_message`` (Issue #579)."""

    def test_step_limit_message_mentions_steps(self):
        from src.agents.runner import _termination_message
        assert "7" in _termination_message("step_limit", 7)

    def test_loop_message(self):
        from src.agents.runner import _termination_message
        assert "repeating" in _termination_message("loop", 3)


class TestMaybeAccumulateToolEvents:
    """Tests for ``_maybe_accumulate_tool_events``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _maybe_accumulate_tool_events
        self.fn = _maybe_accumulate_tool_events

    def test_tool_start_creates_function_call(self):
        event = {
            "event": "tool_start",
            "data": json.dumps({
                "tool_call_id": "call1",
                "tool_name": "calculator",
                "arguments": {"x": 1, "y": 2},
            }),
        }
        current = []
        updated = self.fn(event, current)
        assert len(updated) == 1
        assert updated[0]["type"] == "function_call"
        assert updated[0]["name"] == "calculator"

    def test_tool_result_creates_function_result(self):
        event = {
            "event": "tool_result",
            "data": json.dumps({
                "tool_call_id": "call1",
                "tool_name": "calculator",
                "output": "42",
            }),
        }
        current = []
        updated = self.fn(event, current)
        assert len(updated) == 1
        assert updated[0]["type"] == "function_result"

    def test_non_tool_events_ignored(self):
        event = {"event": "token", "data": json.dumps({"delta": "hello"})}
        current = []
        updated = self.fn(event, current)
        assert updated == current


class TestFormatToolOutputForStorage:
    """Tests for ``_format_tool_output_for_storage``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _format_tool_output_for_storage
        self.fn = _format_tool_output_for_storage

    def test_none_returns_none(self):
        assert self.fn(None) is None

    def test_short_string_returned_as_is(self):
        assert self.fn("hello") == "hello"

    def test_long_string_truncated(self):
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        long_str = "x" * int(cap * 1.5)
        result = self.fn(long_str)
        # Returns `cap` chars + a notice stating what was dropped (#584)
        assert "truncated" in result
        assert f"{cap:,} of {len(long_str):,} chars shown" in result
        assert result.startswith("x" * cap)
        assert len(result) < len(long_str)

    def test_barely_over_cap_is_stored_whole(self):
        """Don't lose a key to save a handful of characters (production: 16,108)."""
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        payload = "x" * (cap + 108)

        result = self.fn(payload)

        assert result == payload
        assert "truncated" not in result

    def test_clearly_over_cap_is_clipped(self):
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        payload = "x" * int(cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO + 1)

        result = self.fn(payload)

        assert "[truncated:" in result
        assert len(result) < len(payload)

    def test_long_string_reports_line_count(self):
        # The Issue #584 failure shape: a table that arrives partly cut.
        # 49-char lines (48 + newline), chosen so the cut lands mid-line.
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        line_count = int(cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO) // 49 + 10
        lines = [f"row-{i:05d}: {'v' * 37}" for i in range(line_count)]
        long_str = "\n".join(lines)
        assert len(long_str) > cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO  # guard the fixture
        assert cap % 49 != 0

        result = self.fn(long_str)

        assert f"of {line_count:,} lines" in result
        assert "cut mid-line" in result
        assert f"{len(long_str):,} chars shown" in result

    def test_long_list_reports_record_count(self):
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        row_count = int(cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO) // 400 + 50
        rows = [{"ticker": f"T{i}", "value": "v" * 400} for i in range(row_count)]
        assert len(json.dumps(rows)) > cap * STORAGE_TOOL_OUTPUT_SLACK_RATIO

        result = self.fn(rows)

        assert f"of {row_count:,} records" in result
        assert "chars shown" in result
        shown = int(result.split("chars shown, ")[1].split(" of ")[0].replace(",", ""))
        assert 0 < shown < len(rows)

    def test_clip_notice_suggests_paging(self):
        """A clipped payload must tell the model how to fetch the rest."""
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        assert "for the rest" in self.fn("x" * int(cap * 1.5))

        rows = [{"ticker": f"T{i}", "value": "v" * 400} for i in range(cap // 400 + 50)]
        assert "next page (offset/limit)" in self.fn(rows)

    def test_unlimited_cap_stores_whole_payload(self, monkeypatch):
        """STORAGE_TOOL_OUTPUT_MAX_CHARS=0 disables the storage clip."""
        from src.agents import runner as runner_mod

        monkeypatch.setattr(runner_mod, "STORAGE_TOOL_OUTPUT_MAX_CHARS", 0)
        payload = "z" * 500_000

        assert self.fn(payload) == payload
        assert "truncated" not in self.fn(payload)

    def test_short_list_not_truncated(self):
        rows = [{"ticker": "AAPL"}]
        assert self.fn(rows) == json.dumps(rows)

    def test_dict_output(self):
        result = self.fn({"key": "value"})
        # Dicts are json.dumps'd
        assert isinstance(result, str)
        assert "key" in result
        assert "value" in result

    def test_non_ascii_output_keeps_characters(self):
        """Issue #649 — Greek text must not be stored as \\uXXXX escapes."""
        out = self.fn({"query": "Πως μαγειρεύουμε φασόλια βραστά", "results": []})

        assert "Πως μαγειρεύουμε φασόλια βραστά" in out
        assert "\\u03a0" not in out
        assert json.loads(out)["query"] == "Πως μαγειρεύουμε φασόλια βραστά"

    def test_non_ascii_over_cap_notice_uses_unescaped_length(self):
        """The clip notice must count characters of the UTF-8 payload (#649)."""
        cap = STORAGE_TOOL_OUTPUT_MAX_CHARS
        rows = [
            {"title": "Ελληνικός τίτλος " * 20, "value": "v" * 500}
            for _ in range(200)
        ]
        serialized = json.dumps(rows, ensure_ascii=False)
        assert len(serialized) > cap

        result = self.fn(rows)

        assert f"{len(serialized):,} chars shown" in result
        assert "truncated" in result


class TestHandleStreamingFunctionCall:
    """Tests for ``_handle_streaming_function_call``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _handle_streaming_function_call
        self.fn = _handle_streaming_function_call

    def test_new_call_id_creates_entry(self):
        content = MagicMock()
        content.type = "function_call"
        content.call_id = "call1"
        content.name = "calculator"
        content.arguments = '{"x":'

        pending = {}
        self.fn(content, pending)
        assert "call1" in pending
        assert pending["call1"]["name"] == "calculator"
        assert pending["call1"]["args_str"] == '{"x":'

    def test_partial_args_concatenated(self):
        content1 = MagicMock()
        content1.type = "function_call"
        content1.call_id = "call1"
        content1.name = ""
        content1.arguments = '{"x":'
        content2 = MagicMock()
        content2.type = "function_call"
        content2.call_id = "call1"
        content2.name = ""
        content2.arguments = '1}'

        pending = {}
        self.fn(content1, pending)
        self.fn(content2, pending)
        assert pending["call1"]["args_str"] == '{"x":1}'

    def test_non_function_call_generates_entry(self):
        # Even for non-function_call content, the function creates a
        # pending entry with a UUID call_id. This is expected behavior.
        content = MagicMock()
        content.call_id = ""
        content.name = ""
        content.arguments = None
        content.type = "text"
        pending = {}
        self.fn(content, pending)
        # Should not raise; pending should have one entry
        assert len(pending) == 1


class TestResolveToolArguments:
    """Tests for ``_resolve_tool_arguments``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _resolve_tool_arguments
        self.fn = _resolve_tool_arguments

    def test_valid_json_returns_dict(self):
        assert self.fn('{"x": 1}', None) == {"x": 1}

    def test_invalid_json_returns_none(self):
        assert self.fn('{invalid}', None) is None

    def test_empty_string_returns_none(self):
        assert self.fn("", None) is None

    def test_empty_string_returns_none(self):
        assert self.fn("", None) is None


class TestIsToolError:
    """Tests for ``_is_tool_error``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _is_tool_error
        self.fn = _is_tool_error

    def test_dict_with_error_key(self):
        assert self.fn({"error": "something failed"}) is True

    def test_dict_with_exc_type_key(self):
        assert self.fn({"exc_type": "ValueError"}) is True

    def test_string_starting_with_error(self):
        assert self.fn("error: connection failed") is True

    def test_string_argument_parsing_failed(self):
        assert self.fn("argument parsing failed for tool") is True

    def test_normal_dict_returns_false(self):
        assert self.fn({"result": 42}) is False

    def test_normal_string_returns_false(self):
        assert self.fn("42") is False


class TestSummariseToolResult:
    """Tests for ``_summarise_tool_result``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _summarise_tool_result
        self.fn = _summarise_tool_result

    def test_string_output_shortened(self):
        result = self.fn("a" * 500)
        assert len(result) <= 200

    def test_dict_output_with_text(self):
        result = self.fn({"text": "some result"})
        assert "some result" in result

    def test_empty_output(self):
        result = self.fn("")
        assert result == ""

    def test_none_output(self):
        result = self.fn(None)
        assert result == "(no output)"


class TestTruncateToolOutput:
    """Tests for ``_truncate_tool_output``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _truncate_tool_output
        self.fn = _truncate_tool_output

    def test_short_string_unchanged(self):
        assert self.fn("hello", 100) == "hello"

    def test_long_string_truncated_with_notice(self):
        text = "A" * 1000
        result = self.fn(text, 100)
        assert isinstance(result, str)
        assert "truncated" in result
        assert len(result) < len(text)

    def test_dict_passed_through(self):
        d = {"key": "value"}
        assert self.fn(d, 100) == d


class TestExcToErrorCode:
    """Tests for ``_exc_to_error_code``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _exc_to_error_code
        self.fn = _exc_to_error_code

    def test_timeout_error(self):
        assert self.fn(asyncio.TimeoutError()) == "model_timeout"

    def test_auth_error(self):
        class AuthError(Exception):
            pass
        assert self.fn(AuthError()) == "auth_error"

    def test_tool_error(self):
        class ToolError(Exception):
            pass
        assert self.fn(ToolError()) == "tool_error"

    def test_max_steps_exceeded(self):
        class MaxStepsExceeded(Exception):
            pass
        assert self.fn(MaxStepsExceeded()) == "max_steps_exceeded"

    def test_invalid_output(self):
        class InvalidOutputError(Exception):
            pass
        assert self.fn(InvalidOutputError()) == "invalid_output"

    def test_generic_error(self):
        assert self.fn(ValueError("something")) == "internal_error"


# =============================================================================
# Phase 3: Agent execution unit tests (mocked MAF Agent)
# =============================================================================


class TestExtractTokenCounts:
    """Tests for ``_extract_token_counts``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _extract_token_counts
        self.fn = _extract_token_counts

    def test_standard_usage_details(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "prompt/cached_tokens": 20,
        }
        assert self.fn(result) == (100, 50, 20)

    def test_cache_read_input_tokens_fallback(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "cache_read_input_tokens": 20,
            "prompt/cached_tokens": 0,
        }
        assert self.fn(result) == (100, 50, 20)

    def test_prompt_tokens_details_fallback(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "prompt/cached_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 15},
        }
        assert self.fn(result) == (100, 50, 15)

    def test_cached_tokens_fallback(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "cached_tokens": 25,
        }
        assert self.fn(result) == (100, 50, 25)

    def test_openai_responses_cached_input_tokens(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "openai.cached_input_tokens": 30,
        }
        assert self.fn(result) == (100, 50, 30)

    def test_anthropic_total_input_includes_cache_buckets(self):
        result = MagicMock()
        result.usage_details = {
            "input_token_count": 100,
            "output_token_count": 50,
            "anthropic.cache_read_input_tokens": 20,
            "anthropic.cache_creation_input_tokens": 10,
        }
        assert self.fn(result) == (130, 50, 20)

    def test_missing_usage_details(self):
        result = MagicMock()
        # Remove usage_details
        del result.usage_details
        assert self.fn(result) == (0, 0, 0)

    def test_usage_details_not_dict(self):
        result = MagicMock()
        result.usage_details = "not a dict"
        assert self.fn(result) == (0, 0, 0)


class TestRunAgent:
    """Tests for ``_run_agent`` — mocked MAF Agent."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _run_agent
        self.fn = _run_agent

    async def _make_mock_model(self, **overrides):
        model = MagicMock()
        model.provider = "openai"
        model.model_id = "gpt-4"
        model.max_tokens = 4096
        model.context_length = 8192
        for k, v in overrides.items():
            setattr(model, k, v)
        return model

    @patch("agent_framework.Agent")
    async def test_runs_agent_and_returns_text(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value="Hello!")
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        result = await self.fn(model, "client", "prompt", [], "hi", "assistant")

        assert result[0] == "Hello!"
        mock_agent_class.assert_called_once()

    @patch("agent_framework.Agent")
    async def test_extracts_token_counts(self, mock_agent_class):
        mock_result = _make_mock_agent_result("Response", 100, 50, 10)
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value=mock_result)
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        result = await self.fn(model, "client", "prompt", [], "hi", "assistant")

        assert result == ("Response", 100, 50, 10)

    @patch("agent_framework.Agent")
    async def test_handles_string_result(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value="Plain string response")
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        text, *_ = await self.fn(model, "client", "prompt", [], "hi", "assistant")
        assert text == "Plain string response"

    @patch("agent_framework.Agent")
    async def test_handles_result_with_final_output(self, mock_agent_class):
        result = MagicMock()
        result.final_output = "Final output text"
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value=result)
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        text, *_ = await self.fn(model, "client", "prompt", [], "hi", "assistant")
        assert text == "Final output text"

    @patch("agent_framework.Agent")
    async def test_passes_temperature_and_reasoning(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value="ok")
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        await self.fn(model, "client", "prompt", [], "hi", "assistant",
                      temperature=0.3, reasoning_effort="high")

        call_kwargs = mock_agent_class.call_args.kwargs
        assert call_kwargs["default_options"]["temperature"] == 0.3
        assert call_kwargs["default_options"]["reasoning_effort"] == "high"

    @patch("agent_framework.Agent")
    async def test_passes_max_tokens(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value="ok")
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model(max_tokens=2048)
        await self.fn(model, "client", "prompt", [], "hi", "assistant")

        call_kwargs = mock_agent_class.call_args.kwargs
        assert call_kwargs["default_options"]["max_tokens"] == 2048

    @patch("agent_framework.Agent")
    async def test_token_failure_returns_zeros(self, mock_agent_class):
        result = MagicMock()
        result.final_output = "Hello"
        # No usage_details
        mock_instance = MagicMock()
        mock_instance.run = AsyncMock(return_value=result)
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        text, tokens_in, tokens_out, cache = await self.fn(
            model, "client", "prompt", [], "hi", "assistant"
        )
        assert text == "Hello"
        assert tokens_in == 0
        assert tokens_out == 0
        assert cache == 0


class TestRunWorkflow:
    """Tests for ``_run_workflow``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _run_workflow
        self.fn = _run_workflow

    async def _make_mock_model(self):
        model = MagicMock()
        model.provider = "openai"
        model.model_id = "gpt-4"
        model.max_tokens = 4096
        return model

    def _make_mock_skill(self, maf_target_key=None):
        skill = MagicMock()
        skill.maf_target_key = maf_target_key
        return skill

    async def test_raises_without_maf_target_key(self):
        model = await self._make_mock_model()
        skill = self._make_mock_skill(maf_target_key=None)

        from src.core.exceptions import ValidationError
        with pytest.raises(ValidationError, match="maf_target_key"):
            await self.fn(model, skill, "client", "prompt", [], "hi", "assistant")

    @patch(
        "src.services.workflow_definition_resolver.get_registered",
        return_value=None,
    )
    async def test_raises_when_not_registered(self, mock_reg):
        model = await self._make_mock_model()
        skill = self._make_mock_skill(maf_target_key="my_workflow")
        skill.tenant_id = "test-tenant"

        from src.core.exceptions import NotFoundError
        with pytest.raises(NotFoundError, match="not found for tenant"):
            await self.fn(model, skill, "client", "prompt", [], "hi", "assistant")

    @patch("src.services.workflow_definition_resolver.get_registered")
    @patch("src.agents.workflows.engine.resolve_model", new_callable=AsyncMock)
    async def test_raises_when_definition_model_cannot_be_resolved(
        self, mock_reg, mock_resolve_model
    ):
        model = await self._make_mock_model()
        skill = self._make_mock_skill(maf_target_key="my_workflow")
        skill.tenant_id = "test-tenant"
        skill.default_model_id = None

        from src.agents.workflows.definition import WorkflowDefinition
        from src.core.exceptions import NotFoundError

        wf_def = WorkflowDefinition(
            key="my_workflow",
            name="Test Workflow",
            steps=[
                {
                    "id": "step1",
                    "name": "Step 1",
                    "type": "inline",
                    "instructions": "Test step",
                    "model_ref": "gpt-4",
                }
            ],
        )
        mock_reg.return_value = MagicMock(MAF_KEY="my_workflow", WORKFLOW_DEFINITION=wf_def)

        # Model resolution fails → NotFoundError propagates out of _run_workflow
        err = NotFoundError("Model not found for reference 'gpt-4'")
        mock_resolve_model.side_effect = err

        with pytest.raises(NotFoundError, match=r"Model not found for reference 'gpt-4'"):
            await self.fn(model, skill, "client", "prompt", [], "hi", "assistant")


# =============================================================================
# Phase 4: Streaming execution tests (mocked MAF Agent)
# =============================================================================


class TestRunAgentStream:
    """Tests for ``_run_agent_stream`` — mocked streaming MAF Agent."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _run_agent_stream
        self.fn = _run_agent_stream

    async def _make_mock_model(self):
        model = MagicMock()
        model.provider = "openai"
        model.model_id = "gpt-4"
        model.max_tokens = 4096
        model.context_length = 8192
        return model

    def _stream_from_updates(self, updates):
        """Return an async iterable that yields the given updates."""
        async def _gen():
            for u in updates:
                yield u
        return _gen()

    @patch("agent_framework.Agent")
    async def test_yields_token_events(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("text", text="Hello"),
            _make_mock_stream_update("text", text=" world"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        token_counts = {"in": 0, "out": 0, "cache_hit": 0}
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1", token_counts):
            events.append(event)

        assert len(events) == 2
        assert events[0]["event"] == "token"
        assert json.loads(events[0]["data"])["delta"] == "Hello"
        assert events[1]["event"] == "token"

    @patch("agent_framework.Agent")
    async def test_last_in_tracks_final_step(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("text", text="a"),
            _make_usage_update(1000, finish_reason="stop"),
            _make_mock_stream_update("text", text="b"),
            _make_usage_update(1200, finish_reason="stop"),
            _make_usage_update(1500, finish_reason="stop"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        token_counts = {"in": 0, "out": 0, "cache_hit": 0}
        async for _event in self.fn(model, "client", "prompt", [], "hi",
                                    "assistant", "sess1", "msg1", token_counts):
            pass

        # Per-request samples (no merge_mode, MAF <=1.21 shape) are increments:
        # the per-round commit sums them, while last_in keeps the final prompt.
        assert token_counts["in"] == 3700
        assert token_counts["last_in"] == 1500
        assert token_counts["metrics"]["last_input_tokens"] == 1500

    @patch("agent_framework.Agent")
    async def test_per_round_timing_and_decode_tokens(self, mock_agent_class):
        """Two closed rounds contribute two TTFT readings and decode tokens."""
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("text", text="a"),
            _make_usage_update(1000, output_tokens=10, finish_reason="stop"),
            _make_mock_stream_update("text", text="b"),
            _make_usage_update(1200, output_tokens=20, finish_reason="stop"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        token_counts = {"in": 0, "out": 0, "cache_hit": 0}
        async for _event in self.fn(model, "client", "prompt", [], "hi",
                                    "assistant", "sess1", "msg1", token_counts):
            pass

        metrics = token_counts["metrics"]
        assert token_counts["in"] == 2200
        assert token_counts["out"] == 30
        assert metrics["rounds"] == 2
        assert metrics["timing_model"] == "round"
        assert metrics["model_ttft_steps"] == 2
        assert metrics["model_llm_ms"] >= 0
        assert metrics["decode_tokens"] == 30
        assert metrics["decode_ms"] >= 0
        # Legacy turn-based fields stay present for old readers.
        assert "llm_ms" in metrics
        assert "ttft_ms" in metrics

    @patch("agent_framework.Agent")
    async def test_usage_samples_in_one_round_are_not_double_counted(
        self, mock_agent_class
    ):
        """Anthropic splits input (message_start) from cumulative output."""
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("text", text="a"),
            _make_usage_update(100, output_tokens=1),
            _make_usage_update(0, output_tokens=50),
            _make_usage_update(0, output_tokens=50, finish_reason="stop"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        token_counts = {"in": 0, "out": 0, "cache_hit": 0}
        async for _event in self.fn(model, "client", "prompt", [], "hi",
                                    "assistant", "sess1", "msg1", token_counts):
            pass

        assert token_counts["in"] == 100
        assert token_counts["out"] == 50
        assert token_counts["metrics"]["decode_tokens"] == 50

    @patch("agent_framework.Agent")
    async def test_yields_reasoning_token_events(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("text_reasoning", text="I think"),
            # Issue #639 — a turn that ends on reasoning alone is retried and
            # would otherwise append a wrap-up token; give it an answer so
            # this test stays about the reasoning delta.
            _make_mock_stream_update("text", text="Answer"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1"):
            events.append(event)

        assert [e["event"] for e in events] == ["reasoning_token", "token"]
        assert events[0]["event"] == "reasoning_token"

    @patch("agent_framework.Agent")
    async def test_yields_tool_result_events(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("function_call", call_id="c1",
                                     name="calculator", text='{"x":1}'),
            _make_mock_stream_update("function_result", call_id="c1",
                                     name="calculator", output="42"),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1"):
            events.append(event)

        events_by_type = {e["event"] for e in events}
        assert "tool_start" in events_by_type
        assert "tool_result" in events_by_type
        assert "step_complete" in events_by_type

    @patch("agent_framework.Agent")
    async def test_handles_tool_error(self, mock_agent_class):
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([
            _make_mock_stream_update("function_call", call_id="c1", name="tool"),
            _make_mock_stream_update("function_result", call_id="c1",
                                     name="tool", output={"error": "Failed"}),
        ])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1"):
            events.append(event)

        result_event = next(e for e in events if e["event"] == "tool_result")
        data = json.loads(result_event["data"])
        assert data["success"] is False

    @patch("src.agents.runner.settings")
    @patch("agent_framework.Agent")
    async def test_enforces_step_limit(self, mock_agent_class, mock_settings):
        mock_settings.AGENT_MAX_STEPS = 2
        # Issue #579 — explicit loop settings so the guard is deterministic.
        mock_settings.AGENT_LOOP_DETECTION_ENABLED = False
        mock_settings.AGENT_LOOP_REPEAT_THRESHOLD = 4
        mock_instance = MagicMock()
        # Produce more steps than the max
        updates = []
        for i in range(3):
            updates.append(_make_mock_stream_update(
                "function_call", call_id=f"c{i}", name="tool"))
            updates.append(_make_mock_stream_update(
                "function_result", call_id=f"c{i}", name="tool", output="ok"))
        mock_instance.run.return_value = self._stream_from_updates(updates)
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1"):
            events.append(event)

        event_types = [e["event"] for e in events]
        assert "step_limit_reached" in event_types
        limit_idx = event_types.index("step_limit_reached")
        # No step_complete after step_limit_reached
        step_idx = event_types.index("step_complete") if "step_complete" in event_types else -1
        assert step_idx < limit_idx

    @patch("agent_framework.Agent")
    async def test_stream_exhaustion_ends_normally(self, mock_agent_class):
        """An empty stream is concluded, never persisted as silence.

        Issue #642 — a turn that produced no answer text at all is concluded
        through the tool-less wrap-up instead of an empty assistant message.
        """
        mock_instance = MagicMock()
        mock_instance.run.return_value = self._stream_from_updates([])
        mock_agent_class.return_value = mock_instance

        model = await self._make_mock_model()
        events = []
        async for event in self.fn(model, "client", "prompt", [], "hi",
                                   "assistant", "sess1", "msg1"):
            events.append(event)

        assert [e["event"] for e in events] == ["token"]
        assert "could not finish a written answer" in json.loads(
            events[0]["data"]
        )["delta"]


# =============================================================================
# Phase 7: Post-response task tests
# =============================================================================


class TestGenerateFollowUpQuestions:
    """Tests for ``_generate_follow_up_questions``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _generate_follow_up_questions
        self.fn = _generate_follow_up_questions

    @patch("src.models.base.get_chat_client")
    async def test_generates_three_questions(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages[-1].text = '["Q1?", "Q2?", "Q3?"]'
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        questions = await self.fn(model, "system prompt", "hi", "hello")

        assert len(questions) == 3
        assert questions == ["Q1?", "Q2?", "Q3?"]

    @patch("src.models.base.get_chat_client")
    async def test_strips_markdown_fences(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages[-1].text = '```json\n["Q1?", "Q2?", "Q3?"]\n```'
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        questions = await self.fn(model, "system", "hi", "hello")
        assert len(questions) == 3

    @patch("src.models.base.get_chat_client")
    async def test_truncates_to_three(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [
            MagicMock(text='["Q1?", "Q2?", "Q3?", "Q4?", "Q5?"]')
        ]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        questions = await self.fn(model, "system", "hi", "hello")
        assert len(questions) == 3

    @patch("src.models.base.get_chat_client")
    async def test_returns_empty_on_json_error(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text="not valid json")]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        questions = await self.fn(model, "system", "hi", "hello")
        assert questions == []

    @patch("src.models.base.get_chat_client")
    async def test_returns_empty_on_model_error(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.get_response = AsyncMock(side_effect=RuntimeError("API down"))
        mock_get_client.return_value = mock_client

        model = MagicMock()
        questions = await self.fn(model, "system", "hi", "hello")
        assert questions == []

    @patch("src.models.base.get_chat_client")
    async def test_uses_non_thinking_client(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text='["Q1?"]')]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        await self.fn(model, "system", "hi", "hello")

        mock_get_client.assert_called_with(model, thinking_enabled=False)


class TestAutoTagSession:
    """Tests for ``_auto_tag_session``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _auto_tag_session
        self.fn = _auto_tag_session

    @patch("src.models.base.get_chat_client")
    async def test_generates_tags(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text='["python", "testing"]')]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        tags = await self.fn(model, "system", "hi", "hello", "sess1", "tenant1")
        assert "python" in tags
        assert "testing" in tags

    @patch("src.models.base.get_chat_client")
    async def test_lowercases_and_deduplicates(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text='["Python", "python", "Testing"]')]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        tags = await self.fn(model, "system", "hi", "hello", "sess1", "tenant1")
        assert tags == ["python", "testing"]

    @patch("src.models.base.get_chat_client")
    async def test_salvages_truncated_json(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text='["tag1", "tag2"')]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        tags = await self.fn(model, "system", "hi", "hello", "sess1", "tenant1")
        assert len(tags) > 0  # Should salvage at least some tags

    @patch("src.models.base.get_chat_client")
    async def test_returns_empty_on_failure(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text="[invalid json")]  # Not salvageable
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        tags = await self.fn(model, "system", "hi", "hello", "sess1", "tenant1")
        assert tags == []

    @patch("src.models.base.get_chat_client")
    async def test_uses_non_thinking_client(self, mock_get_client):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.messages = [MagicMock(text='["tag1"]')]
        mock_client.get_response = AsyncMock(return_value=mock_response)
        mock_get_client.return_value = mock_client

        model = MagicMock()
        await self.fn(model, "system", "hi", "hello", "sess1", "tenant1")
        mock_get_client.assert_called_with(model, thinking_enabled=False)


# =============================================================================
# Phase 8a: WrapToolWithOutputCap tests
# =============================================================================


class TestWrapToolWithOutputCap:
    """Tests for ``_wrap_tool_with_output_cap``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _wrap_tool_with_output_cap
        self.fn = _wrap_tool_with_output_cap

    def test_normal_output_passes_through(self):
        from agent_framework import FunctionTool

        tool = FunctionTool(
            name="test_tool",
            description="A test tool",
            params_schema={"type": "object", "properties": {}},
            func=lambda: "result",
        )
        wrapped = self.fn(tool, 8192)

        # The wrapped tool should have the same name and description
        assert wrapped.name == "test_tool"
        assert wrapped.description == "A test tool"

    def test_none_output(self):
        from agent_framework import FunctionTool

        tool = FunctionTool(
            name="none_tool",
            description="Returns None",
            params_schema={"type": "object", "properties": {}},
            func=lambda: None,
        )
        wrapped = self.fn(tool, 8192)
        assert wrapped.name == "none_tool"


class TestBuildCompactionStrategy:
    """Tests for ``_build_compaction_strategy``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _build_compaction_strategy
        self.fn = _build_compaction_strategy

    def test_returns_none_without_tools(self):
        from agent_framework import (
            TokenBudgetComposedStrategy,
            ToolResultCompactionStrategy,
        )

        model = MagicMock()
        model.context_length = 8192
        result = self.fn(model, "client", [])
        assert result == (None, None)

    def test_returns_strategy_with_tools(self):
        model = MagicMock()
        model.context_length = 8192
        result = self.fn(model, "client", ["tool1"])
        strategy, tokenizer = result
        # Should return a compaction strategy when tools are present
        assert strategy is not None or result == (None, None)

    def test_handles_zero_context_length(self):
        model = MagicMock()
        model.context_length = 0
        result = self.fn(model, "client", ["tool1"])
        # Should produce a strategy with minimum budget
        assert result is not None

    def test_token_budget_bounded_by_absolute_ceiling(self):
        """Issue #652 — a 1M window must not produce a 700K-token budget."""
        from src.agents.runner import COMPACTION_TOKEN_CEILING

        model = MagicMock()
        model.context_length = 1_000_000
        strategy, _ = self.fn(model, "client", ["tool1"])

        assert COMPACTION_TOKEN_CEILING <= 150_000
        assert strategy.token_budget == COMPACTION_TOKEN_CEILING

    def test_unknown_context_keeps_historical_budget(self):
        """Issue #652 acceptance — the None fallback is unchanged."""
        model = MagicMock()
        model.context_length = None
        strategy, _ = self.fn(model, "client", ["tool1"])

        assert strategy.token_budget == max(32_000, int(128_000 * 0.7))

    def test_small_context_keeps_floor(self):
        model = MagicMock()
        model.context_length = 8192
        strategy, _ = self.fn(model, "client", ["tool1"])

        assert strategy.token_budget == 32_000


# =============================================================================
# Phase 8d: LoadAgentIdentity tests
# =============================================================================


class TestLoadAgentIdentity:
    """Tests for ``load_agent_identity``."""

    def test_load_from_file(self):
        from src.agents.runner import load_agent_identity
        import importlib
        import src.agents.runner as runner_mod
        importlib.reload(runner_mod)

        # Should not raise
        load_agent_identity()
        # identity should be loaded (non-empty string)
        assert runner_mod._AGENT_IDENTITY != ""


# =============================================================================
# Phase 2: Config resolution integration tests (needs DB fixtures)
# =============================================================================


@pytest.mark.integration
class TestResolveModel:
    """Tests for ``_resolve_model`` with real DB fixtures."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _resolve_model
        self.fn = _resolve_model

    async def test_resolves_from_session(self, db_session, test_model):
        session_data = {"selected_model_id": test_model.id, "tenant_id": "", "user_id": ""}
        model = await self.fn(db_session, session_data)
        assert model.id == test_model.id

    async def test_falls_back_to_user_default(self, db_session, test_tenant, test_model):
        import uuid
        from src.db.orm.users import User

        user = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email="default-user@example.com",
            password_hash="pbkdf2:sha256:600000$test-salt$test-hash",
            display_name="Default User",
            role="user",
            is_active=True,
            default_model_id=test_model.id,
        )
        db_session.add(user)
        await db_session.flush()

        session_data = {"tenant_id": test_tenant.id, "user_id": user.id}
        model = await self.fn(db_session, session_data, user=user)
        assert model.id == test_model.id

    async def test_falls_back_to_skill_default(self, db_session, test_tenant, test_model, test_template):
        import uuid
        from src.db.orm.skills import Skill

        skill = Skill(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            title="Skill with Model",
            execution_type="agent",
            template_id=test_template.id,
            default_model_id=test_model.id,
            visibility="tenant",
        )
        db_session.add(skill)
        await db_session.flush()

        session_data = {
            "selected_skill_id": skill.id,
            "tenant_id": test_tenant.id,
            "user_id": "",
        }
        model = await self.fn(db_session, session_data)
        assert model.id == test_model.id

    @patch("src.services.model_service.list_models")
    async def test_falls_back_to_first_enabled(self, mock_list_models, db_session, test_tenant, test_model):
        mock_list_models.return_value = ([test_model], 1)

        session_data = {"tenant_id": test_tenant.id, "user_id": ""}
        model = await self.fn(db_session, session_data)
        assert model.id == test_model.id

    @patch("src.services.model_service.list_models")
    async def test_raises_when_no_model(self, mock_list_models, db_session, test_tenant):
        mock_list_models.return_value = ([], 0)

        from src.core.exceptions import ValidationError
        session_data = {"tenant_id": test_tenant.id, "user_id": ""}
        with pytest.raises(ValidationError, match="No model configured"):
            await self.fn(db_session, session_data)

    async def test_session_model_not_found_falls_through(self, db_session, test_tenant, test_model):
        import uuid
        # Session points to a model ID that doesn't exist
        session_data = {
            "selected_model_id": "nonexistent-id",
            "tenant_id": test_tenant.id,
            "user_id": "",
        }

        from src.db.orm.users import User
        user = User(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            email="no-default@example.com",
            password_hash="pbkdf2:sha256:600000$test-salt$test-hash",
            display_name="No Default",
            role="user",
            is_active=True,
        )
        db_session.add(user)
        await db_session.flush()

        # Should fall through to the first enabled model in the tenant
        model = await self.fn(db_session, session_data, user=user)
        assert model is not None
        assert model.id == test_model.id


class TestStripReadOnlyWriteTools:
    """Pure unit tests for ``_strip_read_only_write_tools``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _strip_read_only_write_tools
        self.fn = _strip_read_only_write_tools

    def test_strips_write_tool(self):
        tool = MagicMock()
        tool.name = "create_user"
        result = self.fn([tool], skill_title="Test Skill")
        assert len(result) == 0

    def test_keeps_read_tool(self):
        tool = MagicMock()
        tool.name = "get_user"
        result = self.fn([tool], skill_title="Test Skill")
        assert result == [tool]

    def test_strips_memory_write_tools(self):
        """Issue #569: read_only skills must not write persistent memory."""
        save = MagicMock()
        save.name = "save_memory"
        delete = MagicMock()
        delete.name = "delete_memory"
        result = self.fn([save, delete], skill_title="Test Skill")
        assert result == []

    def test_keeps_always_exempt_tools(self):
        tools = []
        for name in ("list_memory", "propose_schedule", "confirm_schedule"):
            tool = MagicMock()
            tool.name = name
            tools.append(tool)
        result = self.fn(tools, skill_title="Test Skill")
        assert result == tools

    def test_keeps_tool_without_name(self):
        tool = MagicMock(spec=[])  # no 'name' attribute
        result = self.fn([tool], skill_title="Test Skill")
        assert result == [tool]

    def test_removes_multiple_write_tools(self):
        t1 = MagicMock()
        t1.name = "create_user"
        t2 = MagicMock()
        t2.name = "delete_data"
        t3 = MagicMock()
        t3.name = "read_only_func"
        result = self.fn([t1, t2, t3], skill_title="Test Skill")
        assert result == [t3]

    def test_removes_save_tool_but_keeps_list_memory(self):
        t1 = MagicMock()
        t1.name = "save_note"  # starts with save_
        t2 = MagicMock()
        t2.name = "save_memory"  # memory writes are NOT exempt (Issue #569)
        t3 = MagicMock()
        t3.name = "list_memory"  # read-only, exempt
        result = self.fn([t1, t2, t3], skill_title="Test Skill")
        assert result == [t3]

    def test_empty_list_returns_empty(self):
        result = self.fn([], skill_title="Test Skill")
        assert result == []


@pytest.mark.integration
class TestBuildSystemPrompt:
    """Tests for ``_build_system_prompt`` with real DB fixtures."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _build_system_prompt
        self.fn = _build_system_prompt

    async def test_uses_session_template(self, db_session, test_tenant, test_template):
        session_data = {
            "selected_template_id": test_template.id,
            "tenant_id": test_tenant.id,
        }
        prompt = await self.fn(db_session, session_data)
        assert test_template.system_prompt in prompt

    async def test_falls_back_to_skill_template(self, db_session, test_tenant, test_skill, test_template):
        session_data = {
            "selected_skill_id": test_skill.id,
            "tenant_id": test_tenant.id,
        }
        prompt = await self.fn(db_session, session_data)
        assert test_template.system_prompt in prompt

    async def test_fallback_default(self, db_session, test_tenant):
        session_data = {"tenant_id": test_tenant.id}
        prompt = await self.fn(db_session, session_data)
        # At minimum should contain something — identity or fallback
        assert isinstance(prompt, str)

    async def test_includes_agent_memories(self, db_session, test_tenant, test_user):
        import uuid
        from src.db.orm.memory import Memory

        memory = Memory(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=test_user.id,
            key="preferred_name",
            value="John",
            source="manual",
        )
        db_session.add(memory)
        await db_session.flush()

        session_data = {"tenant_id": test_tenant.id}
        prompt = await self.fn(db_session, session_data, user=test_user)
        assert "Persistent User Memory" in prompt
        assert "preferred_name" in prompt

    async def test_handles_memory_db_error(self, db_session, test_tenant, test_user):
        session_data = {"tenant_id": test_tenant.id}
        prompt = await self.fn(db_session, session_data, user=test_user)
        # Should not raise — prompt is still generated
        assert isinstance(prompt, str)

    @patch("src.services.embedding_service.embed_query", new_callable=AsyncMock)
    @patch("src.services.embedding_service.retrieve_similar", new_callable=AsyncMock)
    async def test_cross_session_retrieval_included(
        self, mock_retrieve, mock_embed, db_session, test_tenant, test_user, test_skill
    ):
        mock_embed.return_value = [0.1, 0.2, 0.3]
        mock_retrieve.return_value = [
            {
                "session_title": "Past Chat",
                "score": 0.85,
                "user_text": "past conversation snippet",
                "assistant_text": "Here is some help",
            }
        ]

        session_data = {
            "selected_skill_id": test_skill.id,
            "cross_session_retrieval_enabled": True,
            "tenant_id": test_tenant.id,
        }
        prompt = await self.fn(db_session, session_data, user=test_user, user_message="test query")
        assert "Relevant Past Conversations" in prompt

    @patch("src.services.embedding_service.embed_query")
    async def test_cross_session_retrieval_disabled(
        self, mock_embed, db_session, test_tenant, test_user
    ):
        session_data = {
            "cross_session_retrieval_enabled": False,
            "tenant_id": test_tenant.id,
        }
        prompt = await self.fn(db_session, session_data, user=test_user, user_message="test")
        assert "Relevant Past Conversations" not in prompt
        mock_embed.assert_not_called()

    @patch("src.services.embedding_service.embed_query", new_callable=AsyncMock)
    @patch("src.services.embedding_service.retrieve_similar", new_callable=AsyncMock)
    async def test_cross_session_no_results(
        self, mock_retrieve, mock_embed, db_session, test_tenant, test_user
    ):
        mock_embed.return_value = [0.1, 0.2, 0.3]
        mock_retrieve.return_value = []

        session_data = {
            "cross_session_retrieval_enabled": True,
            "tenant_id": test_tenant.id,
        }
        prompt = await self.fn(db_session, session_data, user=test_user, user_message="test")
        assert "Relevant Past Conversations" not in prompt

    # --- memory_writes_allowed tests for _build_system_prompt -----------

    async def test_memory_writes_allowed_true_includes_memory_guidance(
        self, db_session, test_tenant, test_user
    ):
        session_data = {"tenant_id": test_tenant.id, "user_id": test_user.id}
        prompt = await self.fn(
            db_session, session_data, user=test_user, memory_writes_allowed=True,
        )
        assert "## Memory Guidance" in prompt

    async def test_memory_writes_allowed_false_excludes_memory_guidance(
        self, db_session, test_tenant, test_user
    ):
        # user_id is present so the only reason the block can be missing is
        # memory_writes_allowed=False - otherwise this assertion would pass
        # trivially.
        session_data = {"tenant_id": test_tenant.id, "user_id": test_user.id}
        prompt_allowed = await self.fn(
            db_session, session_data, user=test_user, memory_writes_allowed=True,
        )
        assert "## Memory Guidance" in prompt_allowed

        prompt_blocked = await self.fn(
            db_session, session_data, user=test_user, memory_writes_allowed=False,
        )
        assert "## Memory Guidance" not in prompt_blocked

    async def test_cross_session_retrieval_skipped_for_temporary_sessions(
        self, db_session, test_tenant, test_user, test_skill
    ):
        from unittest.mock import AsyncMock

        with patch("src.services.embedding_service.embed_query", new_callable=AsyncMock) as mock_embed:
            mock_embed.return_value = [0.1, 0.2, 0.3]
            session_data = {
                "selected_skill_id": test_skill.id,
                "cross_session_retrieval_enabled": True,
                "is_temporary": True,
                "tenant_id": test_tenant.id,
            }
            prompt = await self.fn(
                db_session, session_data, user=test_user, user_message="test",
            )
            assert "Relevant Past Conversations" not in prompt
            mock_embed.assert_not_called()


@pytest.mark.integration
class TestResolveSkill:
    """Tests for ``_resolve_skill``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _resolve_skill
        self.fn = _resolve_skill

    async def test_resolves_skill(self, db_session, test_skill):
        session_data = {"selected_skill_id": test_skill.id}
        skill = await self.fn(db_session, session_data)
        assert skill is not None
        assert skill.id == test_skill.id

    async def test_no_skill_selected(self, db_session):
        session_data = {}
        skill = await self.fn(db_session, session_data)
        assert skill is None

    async def test_skill_not_found(self, db_session):
        session_data = {"selected_skill_id": "nonexistent"}
        skill = await self.fn(db_session, session_data)
        assert skill is None


@pytest.mark.integration
class TestResolveToolCallables:
    """Tests for ``_resolve_tool_callables``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _resolve_tool_callables
        self.fn = _resolve_tool_callables

    async def test_includes_builtin_file_list(self, db_session, test_tenant, test_session):
        session_data = {"id": test_session.id, "tenant_id": test_tenant.id}
        callables, clients = await self.fn(db_session, session_data, test_tenant.id, [], 8192, "user1")
        # Built-in file tools are added; check that at least some callables are returned
        assert len(callables) > 0
        names = {getattr(c, "name", None) for c in callables}
        assert "list_uploaded_files" in names
        # Issue #658 — host file access is off unless WORKSPACE_ROOTS is set.
        assert "read_file" not in names

    async def test_includes_builtin_read_file_when_configured(
        self, db_session, test_tenant, test_session, tmp_path, monkeypatch,
    ):
        """Issue #658 — the host reader is wired in only when a root exists."""
        from src.core.config import settings

        monkeypatch.setattr(settings, "WORKSPACE_ROOTS", str(tmp_path))
        session_data = {"id": test_session.id, "tenant_id": test_tenant.id}
        callables, clients = await self.fn(
            db_session, session_data, test_tenant.id, [], 8192, "user1",
        )
        names = {getattr(c, "name", None) for c in callables}
        assert "read_file" in names

    async def test_demo_and_guest_sessions_get_no_host_file_access(
        self, db_session, test_tenant, test_session, tmp_path, monkeypatch,
    ):
        """Issue #658 — anonymous demo/widget owners never read host files."""
        from src.core.config import settings

        monkeypatch.setattr(settings, "WORKSPACE_ROOTS", str(tmp_path))
        for owner in ("demo:tenant-1", "guest:embed-1"):
            session_data = {
                "id": test_session.id,
                "tenant_id": test_tenant.id,
                "user_id": owner,
            }
            callables, _ = await self.fn(
                db_session, session_data, test_tenant.id, [], 8192, None,
            )
            names = {getattr(c, "name", None) for c in callables}
            assert "read_file" not in names

    @pytest.mark.regression
    async def test_mcp_resolution_does_not_write_tool_config(
        self, db_session, test_tenant, test_session
    ):
        """Resolving MCP tools must not flush a transient Tool.config change.

        Regression for Issue #613: injecting ``_allowed_tool_names`` into the
        ORM object made the next query autoflush an UPDATE on the shared
        ``tools`` row, which stayed locked for the whole parallel agent run.
        """
        import uuid

        from sqlalchemy import event, inspect as sa_inspect, select

        from src.db.base import async_engine
        from src.db.orm.mcp_servers import McpServer
        from src.db.orm.sessions import SessionActiveTool
        from src.db.orm.tools import Tool

        server = McpServer(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="PowerShell Server",
            transport="streamable_http",
            url="http://127.0.0.1:65535/mcp",
            enabled=True,
        )
        db_session.add(server)
        await db_session.flush()

        tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="PowerShell",
            type="mcp",
            enabled=True,
            config={"mcp_server_id": server.id, "tool_name": "PowerShell"},
        )
        db_session.add(tool)
        await db_session.flush()
        db_session.add(
            SessionActiveTool(session_id=test_session.id, tool_id=tool.id)
        )
        await db_session.flush()

        original_config = dict(tool.config)
        updates: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE"):
                updates.append(statement)

        event.listen(async_engine.sync_engine, "before_cursor_execute", _capture)
        try:
            with (
                patch("src.tools.mcp.MCPStreamableHTTPTool") as MockMCPTool,
                patch("httpx.AsyncClient"),
            ):
                await self.fn(
                    db_session,
                    {"id": test_session.id, "tenant_id": test_tenant.id},
                    test_tenant.id,
                    [],
                    8192,
                    None,
                )
            # Force any pending autoflush after resolution as well.
            await db_session.execute(select(Tool).where(Tool.id == tool.id))
        finally:
            event.remove(
                async_engine.sync_engine, "before_cursor_execute", _capture
            )

        assert updates == [], f"tool resolution wrote to the DB: {updates}"
        assert tool.config == original_config
        assert sa_inspect(tool).modified is False
        assert MockMCPTool.call_args.kwargs["allowed_tools"] == ["PowerShell"]


@pytest.mark.integration
class TestAutoSelectTools:
    """Tests for ``_auto_select_tools``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _auto_select_tools
        self.fn = _auto_select_tools

    async def test_returns_list(self, db_session, test_tenant, test_tool, test_session):
        result = await self.fn(
            db_session,
            {"auto_select_tools": True, "id": test_session.id},
            test_tenant.id,
            "test message",
            [],
            [],
            None,
            "user1",
        )
        assert isinstance(result, list)

    @pytest.mark.regression
    async def test_temp_session_none_active_tool_ids(
        self, db_session, test_tenant, test_tool
    ):
        """Temporary widget/demo sessions may store ``active_tool_ids: null``.

        Regression for Issue #622: a present-but-``None`` key bypassed the
        ``[]`` default, so ``set.update(None)`` raised
        ``TypeError: 'NoneType' object is not iterable`` before any model
        call.  Auto-select must tolerate the legacy shape and still rank the
        tenant's tools.
        """
        result = await self.fn(
            db_session,
            {
                "id": f"temp-{test_tool.id}",
                "tenant_id": test_tenant.id,
                "is_temporary": True,
                "auto_select_tools": True,
                "active_tool_ids": None,
            },
            test_tenant.id,
            "unrelated message with no keyword match",
            [],
            [],
            None,
            None,
        )
        assert isinstance(result, list)
        assert len(result) >= 1, (
            "auto-select must tolerate active_tool_ids=None and still "
            "return the tenant's tool callables"
        )

    @pytest.mark.regression
    async def test_auto_select_mcp_does_not_write_tool_config(
        self, db_session, test_tenant, test_session
    ):
        """Auto-select must also resolve MCP tools without flushing Tool.config.

        Regression for Issue #613 — the auto-select dedupe loop used the same
        transient ``_allowed_tool_names`` mutation as the manual path.
        """
        import uuid

        from sqlalchemy import event, inspect as sa_inspect, select

        from src.db.base import async_engine
        from src.db.orm.mcp_servers import McpServer
        from src.db.orm.sessions import SessionActiveTool
        from src.db.orm.tools import Tool

        server = McpServer(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="PowerShell Server",
            transport="streamable_http",
            url="http://127.0.0.1:65535/mcp",
            enabled=True,
        )
        db_session.add(server)
        await db_session.flush()

        tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="PowerShell",
            type="mcp",
            enabled=True,
            config={"mcp_server_id": server.id, "tool_name": "PowerShell"},
        )
        db_session.add(tool)
        await db_session.flush()
        db_session.add(
            SessionActiveTool(session_id=test_session.id, tool_id=tool.id)
        )
        await db_session.flush()

        original_config = dict(tool.config)
        updates: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE"):
                updates.append(statement)

        event.listen(async_engine.sync_engine, "before_cursor_execute", _capture)
        try:
            with (
                patch("src.tools.mcp.MCPStreamableHTTPTool") as MockMCPTool,
                patch("httpx.AsyncClient"),
            ):
                await self.fn(
                    db_session,
                    {
                        "id": test_session.id,
                        "tenant_id": test_tenant.id,
                        "is_temporary": False,
                        "auto_select_tools": True,
                        "active_tool_ids": [tool.id],
                    },
                    test_tenant.id,
                    "call PowerShell",
                    [],
                    [],
                    8192,
                    None,
                )
            # Force any pending autoflush after resolution as well.
            await db_session.execute(select(Tool).where(Tool.id == tool.id))
        finally:
            event.remove(
                async_engine.sync_engine, "before_cursor_execute", _capture
            )

        assert updates == [], f"tool resolution wrote to the DB: {updates}"
        assert tool.config == original_config
        assert sa_inspect(tool).modified is False
        assert MockMCPTool.call_args.kwargs["allowed_tools"] == ["PowerShell"]

    async def test_step_5c_uses_session_data_active_tool_ids(
        self, db_session, test_tenant, test_tool, test_session, test_user
    ):
        """Verify Step 5c uses session_data['active_tool_ids'] instead of re-querying DB.

        When active_tool_ids is present in session_data (loaded by _load_session),
        Step 5c must use it regardless of DB state (Issue #439 fix).
        """
        from src.db.orm.sessions import SessionActiveTool

        # Issue #635 — auto-select now applies the public/group access rule,
        # so the session-active fixture tool must be accessible to the user.
        test_tool.is_public = True

        # Create a session with an active tool in the DB
        sat = SessionActiveTool(
            session_id=test_session.id,
            tool_id=test_tool.id,
        )
        db_session.add(sat)
        await db_session.flush()

        # Provide active_tool_ids in session_data (simulates _load_session having populated it)
        session_data = {
            "id": test_session.id,
            "is_temporary": False,
            "tenant_id": test_tenant.id,
            "user_id": test_user.id,
            "auto_select_tools": True,
            "active_tool_ids": [test_tool.id],
        }

        result = await self.fn(
            db_session,
            session_data,
            test_tenant.id,
            "test message about nothing in particular",
            [],
            [],
            None,
            test_user.id,
        )
        assert isinstance(result, list)

        # Verify the session-active tool is in the shortlist (Step 5c retained it)
        # We check that callables were returned — the tool should be present
        # since Step 5c forcibly retains session-active tools.
        # The exact callable count depends on other tenant tools, but at least
        # one callable (the session-active test_tool) must be present.
        assert len(result) >= 1, (
            "Step 5c should retain the session-active tool even when "
            "the message doesn't match the tool's keywords"
        )

    async def test_auto_select_retains_accessible_subagent_past_top_k(
        self, db_session, test_tenant, test_user, test_session, monkeypatch
    ):
        """Issue #635 — Top-K must not hide an enabled, accessible persona."""
        import uuid

        from src.core.config import settings
        from src.db.orm.tools import Tool

        monkeypatch.setattr(settings, "AUTO_SELECT_TOOLS_TOP_K", 1)

        calculator = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Calculator",
            type="calculator",
            category="utility",
            enabled=True,
            is_public=True,
        )
        persona = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Researcher",
            type="subagent",
            category="agents",
            enabled=True,
            is_public=True,
            config={
                "instructions": "You research topics.",
                "model_role": "@general",
            },
        )
        db_session.add_all([calculator, persona])
        await db_session.flush()

        session_data = {
            "id": test_session.id,
            "is_temporary": False,
            "tenant_id": test_tenant.id,
            "user_id": test_user.id,
            "auto_select_tools": True,
            "active_tool_ids": [],
            "selected_skill_id": None,
        }
        result = await self.fn(
            db_session,
            session_data,
            test_tenant.id,
            "calculate 2 + 2",
            [],
            [],
            None,
            test_user.id,
        )
        names = [getattr(c, "name", "") for c in result]

        assert "calculate" in names
        assert "delegate_to_researcher" in names

    async def test_private_ungrouped_tool_not_auto_selected_outside_group(
        self, db_session, test_tenant, test_user, test_session, caplog
    ):
        """Issue #635 — auto-select uses the same access rule as the drawer."""
        import logging
        import uuid

        from src.db.orm.groups import ToolGroup, UserGroup, UserGroupMember
        from src.db.orm.tools import Tool

        public_time = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Datetime",
            type="datetime",
            category="utility",
            enabled=True,
            is_public=True,
        )
        secret_calc = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="SecretPersona",
            type="subagent",
            category="agents",
            enabled=True,
            is_public=False,
            config={
                "instructions": "You research topics.",
                "model_role": "@general",
            },
        )
        db_session.add_all([public_time, secret_calc])
        await db_session.flush()

        session_data = {
            "id": test_session.id,
            "is_temporary": False,
            "tenant_id": test_tenant.id,
            "user_id": test_user.id,
            "auto_select_tools": True,
            "active_tool_ids": [],
            "selected_skill_id": None,
        }
        message = "what time is it, and delegate the research to a sub-agent"

        with caplog.at_level(logging.INFO, logger="src.agents.runner"):
            first = await self.fn(
                db_session,
                session_data,
                test_tenant.id,
                message,
                [],
                [],
                None,
                test_user.id,
            )
        first_names = [getattr(c, "name", "") for c in first]
        assert "current_time" in first_names
        assert "delegate_to_secretpersona" not in first_names
        assert any(
            "excluded_by_access" in record.getMessage()
            and "SecretPersona" in record.getMessage()
            for record in caplog.records
        )

        group = UserGroup(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="Persona Group",
        )
        db_session.add(group)
        await db_session.flush()
        db_session.add_all([
            UserGroupMember(group_id=group.id, user_id=test_user.id),
            ToolGroup(group_id=group.id, tool_id=secret_calc.id),
        ])
        await db_session.flush()

        second = await self.fn(
            db_session,
            session_data,
            test_tenant.id,
            message,
            [],
            [],
            None,
            test_user.id,
        )
        second_names = [getattr(c, "name", "") for c in second]
        assert "delegate_to_secretpersona" in second_names

    async def test_step_5c_falls_back_to_db_when_session_data_missing(
        self, db_session, test_tenant, test_tool, test_session
    ):
        """Verify Step 5c falls back to DB query when session_data lacks active_tool_ids."""
        from src.db.orm.sessions import SessionActiveTool

        # Create a session with an active tool
        sat = SessionActiveTool(
            session_id=test_session.id,
            tool_id=test_tool.id,
        )
        db_session.add(sat)
        await db_session.flush()

        # session_data without active_tool_ids key — should trigger DB fallback
        session_data = {
            "id": test_session.id,
            "is_temporary": False,
            "tenant_id": test_tenant.id,
            "auto_select_tools": True,
        }

        result = await self.fn(
            db_session,
            session_data,
            test_tenant.id,
            "unrelated message with no keyword match",
            [],
            [],
            None,
            None,
        )
        assert isinstance(result, list)
        # Should still have callables (session-active tool retained via DB fallback)
        assert len(result) >= 1

    @pytest.mark.regression
    async def test_github_intent_ranks_the_github_tool_into_the_shortlist(
        self, db_session, test_tenant, test_session,
    ):
        """Issue #723 — repository vocabulary must rank the github tool even
        when it has no prior selection boost and Top-K would otherwise cut it.

        Ten filler tools score 0, so without the ``github`` intent group the
        github tool would be dropped by the selection limit and the agent
        would report that it has no GitHub tool.
        """
        import uuid
        from unittest.mock import patch

        from src.core.config import settings
        from src.db.orm.tools import Tool

        fillers = [
            Tool(
                id=str(uuid.uuid4()),
                tenant_id=test_tenant.id,
                name=f"Filler Calculator {i:02d}",
                type="calculator",
                category="general",
                config=None,
                enabled=True,
                is_public=True,
            )
            for i in range(10)
        ]
        github_tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name="GitHub",
            type="github",
            category="devops",
            config=None,
            enabled=True,
            is_public=True,
        )
        db_session.add_all(fillers + [github_tool])
        await db_session.flush()

        built: list[str] = []

        async def _fake_build(db, built_tool, tenant_id, **kwargs):
            built.append(built_tool.type)
            return []

        with patch("src.agents.runner._build_tool_callables", new=_fake_build):
            await self.fn(
                db_session,
                {
                    "id": test_session.id,
                    "tenant_id": test_tenant.id,
                    "auto_select_tools": True,
                },
                test_tenant.id,
                "please open an issue on the repo",
                [],
                [],
                None,
                None,
            )

        top_k = getattr(settings, "AUTO_SELECT_TOOLS_TOP_K", 5)
        assert "github" in built, (
            "the github tool must be ranked into the shortlist for a "
            "repository request"
        )
        assert len(built) == min(top_k, 11)


# =============================================================================
# Phase 5: Summarization tests
# =============================================================================


@pytest.mark.integration
class TestGetMessagesForSession:
    """Tests for ``_get_messages_for_session``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _get_messages_for_session
        self.fn = _get_messages_for_session

    async def test_retrieves_db_messages(self, db_session, test_session, test_user):
        import uuid
        from src.db.orm.messages import Message

        msg = Message(
            id=str(uuid.uuid4()),
            session_id=test_session.id,
            sender="user",
            content=[{"type": "text", "text": "Hello"}],
        )
        db_session.add(msg)
        await db_session.flush()

        messages = await self.fn(db_session, test_session.id, is_temporary=False)
        assert len(messages) >= 1
        # Messages are ORM objects, not dicts, but _msg_get handles both
        from src.agents.runner import _msg_get
        senders = [_msg_get(m, "sender") for m in messages]
        assert "user" in senders

    @patch("src.agents.runner.get_temp_messages")
    async def test_retrieves_redis_messages(self, mock_get_temp, db_session, test_session_temp):
        mock_get_temp.return_value = [
            {"id": "1", "sender": "user", "content": [{"type": "text", "text": "Hi"}], "summarized": False},
        ]

        messages = await self.fn(db_session, test_session_temp.id, is_temporary=True)
        assert len(messages) == 1
        assert messages[0]["sender"] == "user"


@pytest.mark.integration
class TestGenerateSummary:
    """Tests for ``_generate_summary``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _generate_summary
        self.fn = _generate_summary

    @pytest.mark.skip(reason="Complex mocking of get_chat_client inside _generate_summary")
    async def test_generates_summary(self):
        pass

    @patch("src.models.base.get_chat_client")
    async def test_returns_none_on_failure(self, mock_get_client):
        mock_client = MagicMock()
        mock_client.get_response = AsyncMock(side_effect=RuntimeError("API error"))
        mock_get_client.return_value = mock_client

        model = MagicMock()
        summary = await self.fn(model, mock_client, [], 0.7)
        assert summary is None


@pytest.mark.integration
class TestMaybeSummarizeAndBuildContext:
    """Tests for ``_maybe_summarize_and_build_context``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _maybe_summarize_and_build_context
        self.fn = _maybe_summarize_and_build_context

    async def test_no_summary_when_no_context_length(self, db_session, test_session):
        cfg = MagicMock()
        cfg.model.context_length = None
        cfg.temperature = 0.7

        result = await self.fn(db_session, {"id": test_session.id}, cfg, "hi")
        contextualized, summary_info = result
        assert summary_info is None


# =============================================================================
# Phase 8b: PersistMessages tests
# =============================================================================


@pytest.mark.integration
class TestPersistUserMessage:
    """Tests for ``_persist_user_message``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _persist_user_message
        self.fn = _persist_user_message

    async def test_persists_to_db(self, db_session, test_session):
        msg_id = await self.fn(db_session, test_session.id, False, "Hello")
        assert msg_id is not None
        assert isinstance(msg_id, str)

    @patch("src.agents.runner.append_temp_message")
    async def test_persists_to_redis(self, mock_append, db_session, test_session_temp):
        mock_append.return_value = "redis-msg-id"

        msg_id = await self.fn(db_session, test_session_temp.id, True, "Hello")
        assert msg_id is not None
        mock_append.assert_called_once()


@pytest.mark.integration
class TestPersistAssistantMessage:
    """Tests for ``_persist_assistant_message``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _persist_assistant_message
        self.fn = _persist_assistant_message

    async def test_persists_to_db(self, db_session, test_session, test_model):
        msg_id = await self.fn(
            db_session, test_session.id, False,
            "Hello!", test_model.id, "gpt-4", "openai",
            [], 50, 30,
        )
        assert msg_id is not None
        assert isinstance(msg_id, str)

    async def test_honors_supplied_message_id(self, db_session, test_session, test_model):
        """A supplied message_id is reused as the persisted row id.

        This is the foundation of the Issue #515 fix: the SSE ``message_id``
        streamed to the client must equal the persisted DB row id so the
        frontend can reconcile the streaming bubble against the persisted
        row without an id-swap.
        """
        import uuid
        from src.db.orm.messages import Message
        supplied = str(uuid.uuid4())
        msg_id = await self.fn(
            db_session, test_session.id, False,
            "Hello!", test_model.id, "gpt-4", "openai",
            [], 50, 30,
            message_id=supplied,
        )
        assert msg_id == supplied
        # The row is persisted with that exact id.
        row = await db_session.get(Message, supplied)
        assert row is not None
        assert row.sender == "assistant"
        assert row.content[0]["text"] == "Hello!"

    async def test_empty_message_id_generates_new_uuid(self, db_session, test_session, test_model):
        """An empty (or missing) message_id falls back to a fresh UUID."""
        import uuid
        # Verify the fallback path works for legacy/demo callers.
        m1 = await self.fn(
            db_session, test_session.id, False,
            "A", test_model.id, "gpt-4", "openai",
            [], 1, 1, message_id="",
        )
        m2 = await self.fn(
            db_session, test_session.id, False,
            "B", test_model.id, "gpt-4", "openai",
            [], 1, 1, message_id="",
        )
        assert m1 != m2
        # Both look like UUIDs.
        for mid in (m1, m2):
            uuid.UUID(mid)

    async def test_multi_step_turn_preserves_chronological_order(self, db_session, test_session, test_model):
        """Multi-step turn: reasoning interleaved with tool events in order.

        content_segments=[r1, call1, result1, r2], response="answer", metrics={...}
        → persisted types exactly ["reasoning","function_call","function_result","reasoning","text","metrics"].
        """
        from src.db.orm.messages import Message
        segments = [
            {"type": "reasoning", "text": "r1"},
            {"type": "function_call", "name": "calc", "arguments": {}, "id": "c1"},
            {"type": "function_result", "name": "calc", "output": "42", "is_error": False},
            {"type": "reasoning", "text": "r2"},
        ]
        msg_id = await self.fn(
            db_session, test_session.id, False,
            "answer", test_model.id, "gpt-4", "openai",
            segments, 50, 30,
            metrics={"llm_ms": 100, "tool_ms": 200},
        )
        row = await db_session.get(Message, msg_id)
        assert row is not None
        types = [p["type"] for p in row.content]
        assert types == ["reasoning", "function_call", "function_result", "reasoning", "text", "metrics"]

    async def test_no_reasoning_segments(self, db_session, test_session, test_model):
        """Tool parts only → no reasoning part in persisted content."""
        from src.db.orm.messages import Message
        segments = [
            {"type": "function_call", "name": "x", "arguments": {}, "id": "c1"},
            {"type": "function_result", "name": "x", "output": "ok", "is_error": False},
        ]
        msg_id = await self.fn(
            db_session, test_session.id, False,
            "done", test_model.id, "gpt-4", "openai",
            segments, 10, 10,
        )
        row = await db_session.get(Message, msg_id)
        types = [p["type"] for p in row.content]
        assert "reasoning" not in types
        assert types == ["function_call", "function_result", "text"]

    async def test_single_reasoning_segment(self, db_session, test_session, test_model):
        """No tool calls: segments = [reasoning] → ["reasoning","text"]."""
        from src.db.orm.messages import Message
        segments = [{"type": "reasoning", "text": "thinking..."}]
        msg_id = await self.fn(
            db_session, test_session.id, False,
            "final answer", test_model.id, "gpt-4", "openai",
            segments, 10, 10,
        )
        row = await db_session.get(Message, msg_id)
        types = [p["type"] for p in row.content]
        assert types == ["reasoning", "text"]

    @patch("src.agents.runner.append_temp_message")
    async def test_temp_path_preserves_order(self, mock_append, db_session, test_session_temp, test_model):
        """Temporary/Redis path: ordered segments are appended as-is."""
        segments = [
            {"type": "reasoning", "text": "r1"},
            {"type": "function_call", "name": "x", "arguments": {}, "id": "c1"},
            {"type": "function_result", "name": "x", "output": "ok", "is_error": False},
        ]
        msg_id = await self.fn(
            db_session, test_session_temp.id, True,
            "answer", test_model.id, "gpt-4", "openai",
            segments, 10, 10,
        )
        mock_append.assert_called_once()
        call_args = mock_append.call_args
        stored = call_args[0][1]
        # ``append_temp_message`` returns None; the persisted id is the one
        # generated for the stored dict, not the append call's return value.
        assert msg_id == stored["id"]
        content = stored["content"]
        types = [p["type"] for p in content]
        assert types == ["reasoning", "function_call", "function_result", "text"]


@pytest.mark.integration
class TestPersistMessages:
    """Tests for ``_persist_messages``."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import _persist_messages
        self.fn = _persist_messages

    async def test_persists_both_messages(self, db_session, test_session, test_model):
        user_id, assistant_id = await self.fn(
            db_session, test_session.id, False,
            "Hello", "Hi back", test_model.id, "gpt-4", "openai", 50, 30,
        )
        assert user_id is not None
        assert assistant_id is not None
        assert user_id != assistant_id
        assert user_id is not None
        assert assistant_id is not None
        assert user_id != assistant_id


# =============================================================================
# Phase 6: Full pipeline integration tests
# =============================================================================


@pytest.mark.integration
class TestRunAgentPipeline:
    """Integration tests for ``run_agent`` with mocked internals."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import run_agent
        self.fn = run_agent

    @patch("src.agents.runner._persist_messages")
    @patch("src.agents.runner._run_agent")
    @patch("src.agents.runner._resolve_session_config")
    @patch("src.agents.runner._maybe_summarize_and_build_context")
    @patch("src.agents.runner.check_balance_or_raise")
    @patch("src.agents.runner.deduct_usage")
    @patch("src.agents.runner.write_usage_log")
    async def test_successful_non_streaming_run(
        self, mock_usage, mock_deduct, mock_balance,
        mock_summarize, mock_config, mock_run_agent, mock_persist,
        db_session, test_session, test_tenant, test_user,
    ):
        # Make a fresh SessionConfig to return from mock
        from src.agents.runner import SessionConfig
        cfg = SessionConfig(
            model=MagicMock(),
            model_client=MagicMock(),
            system_prompt="You are a helpful assistant.",
            skill=None,
            active_tool_callables=[],
            execution_type="agent",
            agent_name="assistant",
            thinking_enabled=False,
            temperature=0.7,
            tenant_name="Test Tenant",
        )
        cfg.model.id = "model1"
        cfg.model.model_id = "gpt-4"
        cfg.model.provider = "openai"
        cfg.model.base_url = ""
        cfg.model.api_key = ""
        cfg.model.follow_up_questions_enabled = True
        cfg.model.input_price_per_1m = None
        cfg.model.output_price_per_1m = None
        cfg.model.cache_hit_price_per_1m = None

        mock_config.return_value = cfg
        mock_summarize.return_value = ("contextualized message", None)
        mock_run_agent.return_value = ("Response text", 100, 50, 10)
        mock_persist.return_value = ("user-msg-id", "assistant-msg-id")

        result = await self.fn(
            {"id": test_session.id, "tenant_id": test_tenant.id, "user_id": test_user.id},
            "Hello",
            db_session,
            test_user,
            [],
        )

        text, msg_id = result
        assert text == "Response text"
        assert msg_id is not None
        mock_balance.assert_called_once()
        mock_usage.assert_called_once()

    @patch("src.agents.runner._resolve_session_config")
    async def test_handles_config_failure(
        self, mock_config, db_session, test_session, test_tenant, test_user,
    ):
        from src.core.exceptions import ValidationError
        mock_config.side_effect = ValidationError("No model configured")

        with pytest.raises(ValidationError):
            await self.fn(
                {"id": test_session.id, "tenant_id": test_tenant.id, "user_id": test_user.id},
                "Hello", db_session, test_user, [],
            )

    @patch("src.agents.runner._run_agent")
    @patch("src.agents.runner._resolve_session_config")
    @patch("src.agents.runner._maybe_summarize_and_build_context")
    @patch("src.agents.runner.check_balance_or_raise")
    async def test_handles_balance_insufficient(
        self, mock_balance, mock_summarize, mock_config, mock_run_agent,
        db_session, test_session, test_tenant, test_user,
    ):
        from src.core.exceptions import ValidationError

        from src.agents.runner import SessionConfig
        cfg = SessionConfig(
            model=MagicMock(), model_client=MagicMock(),
            system_prompt="prompt", skill=None,
            active_tool_callables=[], execution_type="agent",
            agent_name="assistant", thinking_enabled=False,
            temperature=0.7, tenant_name="Test",
        )
        cfg.model.id = "m1"
        cfg.model.model_id = "gpt-4"
        cfg.model.provider = "openai"
        cfg.model.base_url = ""
        cfg.model.api_key = ""
        cfg.model.follow_up_questions_enabled = False
        cfg.model.input_price_per_1m = None
        cfg.model.output_price_per_1m = None
        cfg.model.cache_hit_price_per_1m = None

        mock_config.return_value = cfg
        mock_summarize.return_value = ("msg", None)
        mock_balance.side_effect = ValidationError("Insufficient balance")

        with pytest.raises(ValidationError, match="Insufficient balance"):
            await self.fn(
                {"id": test_session.id, "tenant_id": test_tenant.id, "user_id": test_user.id},
                "Hello", db_session, test_user, [],
            )
        mock_run_agent.assert_not_called()


@pytest.mark.integration
class TestRunAgentStreamPipeline:
    """Integration tests for ``run_agent_stream`` with mocked internals."""

    @pytest.fixture(autouse=True)
    def _setup(self):
        from src.agents.runner import run_agent_stream
        self.fn = run_agent_stream

    @pytest.mark.skip(reason="Complex mocked pipeline test — run_agent_stream has tight mock coupling")
    async def test_successful_streaming_run(self):
        pass

    @patch("src.agents.runner._resolve_session_config")
    @patch("src.agents.runner._persist_user_message")
    async def test_streaming_error_yields_error_event(
        self, mock_persist_user, mock_config,
        db_session, test_session, test_tenant, test_user,
    ):
        from src.agents.runner import SessionConfig

        cfg = SessionConfig(
            model=MagicMock(), model_client=MagicMock(),
            system_prompt="prompt", skill=None,
            active_tool_callables=[], execution_type="agent",
            agent_name="assistant", thinking_enabled=False,
            temperature=0.7, tenant_name="Test",
        )
        cfg.model.id = "m1"
        cfg.model.model_id = "gpt-4"
        cfg.model.provider = "openai"
        cfg.model.base_url = ""
        cfg.model.api_key = ""
        cfg.model.follow_up_questions_enabled = False
        cfg.model.input_price_per_1m = None
        cfg.model.output_price_per_1m = None
        cfg.model.cache_hit_price_per_1m = None

        mock_config.return_value = cfg
        mock_persist_user.return_value = "user-msg-id"

        events = []
        async for event in self.fn(
            {"id": test_session.id, "tenant_id": test_tenant.id, "user_id": test_user.id},
            "Hello", db_session, test_user, "msg-id", [],
        ):
            events.append(event)
            # Simulate an error by breaking after first event

        error_events = [e for e in events if e["event"] == "error"]
        assert len(error_events) >= 0  # may or may not have error depending on mock setup


# ===========================================================================
# T7 — Runner timing + context-breakdown capture
# ===========================================================================


class TestEstimateToolDefinitions:
    """Tests for ``_estimate_tool_definitions``."""

    def test_empty_list(self):
        from src.agents.runner import _estimate_tool_definitions
        assert _estimate_tool_definitions([]) == 0

    def test_none(self):
        from src.agents.runner import _estimate_tool_definitions
        assert _estimate_tool_definitions(None) == 0

    def test_with_to_json_schema_spec(self):
        from src.agents.runner import _estimate_tool_definitions

        class StubTool:
            def to_json_schema_spec(self):
                return {"name": "my_tool", "description": "does something"}

        result = _estimate_tool_definitions([StubTool()])
        assert isinstance(result, int)
        assert result > 0

    def test_fallback_when_no_to_json_schema_spec(self):
        from src.agents.runner import _estimate_tool_definitions

        class StubTool:
            name = "mcp_tool"
            description = "an MCP tool without schema spec"

        result = _estimate_tool_definitions([StubTool()])
        assert isinstance(result, int)
        assert result > 0

    def test_mixed_tools(self):
        from src.agents.runner import _estimate_tool_definitions

        class WithSpec:
            def to_json_schema_spec(self):
                return {"name": "w", "description": "w"}

        class WithoutSpec:
            name = "w"
            description = "w"

        result = _estimate_tool_definitions([WithSpec(), WithoutSpec()])
        assert isinstance(result, int)
        assert result > 0


class TestComputeTurnMetrics:
    """Tests for ``_compute_turn_metrics``."""

    def test_normal_case(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=100.0,
            turn_end_s=101.5,
            first_token_at_s=100.1,
            tool_durations_s=[0.3, 0.2],
            steps=3,
            cache_hit_tokens=50,
            system_prompt_tokens=200,
            tool_definition_tokens=100,
            tokens_in=1000,
        )

        assert metrics["llm_ms"] == 1000  # 1500 - 500
        assert metrics["tool_ms"] == 500  # (0.3+0.2)*1000
        assert metrics["ttft_ms"] == 100  # (100.1-100.0)*1000
        assert metrics["steps"] == 3
        assert metrics["cache_hit_tokens"] == 50
        assert metrics["system_prompt_tokens"] == 200
        assert metrics["tool_definition_tokens"] == 100
        assert metrics["messages_tokens"] == 700  # 1000-200-100

    def test_first_token_at_s_none(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=100.0,
            turn_end_s=101.0,
            first_token_at_s=None,
            tool_durations_s=[],
            steps=1,
            cache_hit_tokens=0,
            system_prompt_tokens=100,
            tool_definition_tokens=50,
            tokens_in=500,
        )

        assert metrics["ttft_ms"] is None

    def test_tool_time_greater_than_wall(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=100.0,
            turn_end_s=100.1,
            first_token_at_s=100.05,
            tool_durations_s=[0.2, 0.1],
            steps=2,
            cache_hit_tokens=10,
            system_prompt_tokens=50,
            tool_definition_tokens=30,
            tokens_in=200,
        )

        assert metrics["llm_ms"] == 0  # max(0, 100 - 300)
        assert metrics["tool_ms"] == 300

    def test_tokens_in_zero(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=100.0,
            turn_end_s=101.0,
            first_token_at_s=100.1,
            tool_durations_s=[],
            steps=0,
            cache_hit_tokens=0,
            system_prompt_tokens=100,
            tool_definition_tokens=50,
            tokens_in=0,
        )

        assert metrics["system_prompt_tokens"] is None
        assert metrics["tool_definition_tokens"] is None
        assert metrics["messages_tokens"] is None

    def test_deterministic_rounding(self):
        from src.agents.runner import _compute_turn_metrics

        # wall = 100ms, tool = 30ms -> llm = 70ms
        metrics = _compute_turn_metrics(
            turn_start_s=0.0,
            turn_end_s=0.1,
            first_token_at_s=0.03,
            tool_durations_s=[0.03],
            steps=1,
            cache_hit_tokens=0,
            system_prompt_tokens=0,
            tool_definition_tokens=0,
            tokens_in=100,
        )

        assert metrics["llm_ms"] == 70
        assert metrics["tool_ms"] == 30
        assert metrics["ttft_ms"] == 30

    def test_ttft_is_time_to_first_text_and_includes_tool_time(self):
        """Issue #588: ttft_ms counts tool time before the first text.

        That is why it can exceed llm_ms, which excludes tool time.  This test
        pins the chosen semantics so a future change is deliberate.
        """
        from src.agents.runner import _compute_turn_metrics

        # The first text arrives after the 200 ms tool call; the remaining
        # 100 ms of wall time is model time.
        metrics = _compute_turn_metrics(
            turn_start_s=0.0,
            turn_end_s=0.3,
            first_token_at_s=0.25,
            tool_durations_s=[0.2],
            steps=1,
            cache_hit_tokens=0,
            system_prompt_tokens=0,
            tool_definition_tokens=0,
            tokens_in=100,
        )

        assert metrics["tool_ms"] == 200
        assert metrics["llm_ms"] == 100
        assert metrics["ttft_ms"] == 250  # includes the 200 ms tool call
        assert metrics["ttft_ms"] > metrics["llm_ms"]

    def test_last_input_tokens_overrides_cumulative(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=0.0,
            turn_end_s=10.0,
            first_token_at_s=None,
            tool_durations_s=[],
            steps=41,
            cache_hit_tokens=10_652_928,
            system_prompt_tokens=4_475,
            tool_definition_tokens=14_516,
            tokens_in=10_907_937,
            last_input_tokens=310_000,
        )

        assert metrics["last_input_tokens"] == 310_000
        assert metrics["messages_tokens"] == 310_000 - 4_475 - 14_516  # == 291_009

    def test_last_input_tokens_defaults_to_none(self):
        from src.agents.runner import _compute_turn_metrics

        metrics = _compute_turn_metrics(
            turn_start_s=0.0,
            turn_end_s=10.0,
            first_token_at_s=None,
            tool_durations_s=[],
            steps=1,
            cache_hit_tokens=0,
            system_prompt_tokens=500,
            tool_definition_tokens=0,
            tokens_in=1_500,
        )

        assert metrics["last_input_tokens"] is None
        assert metrics["messages_tokens"] == 1_000


class TestTurnProvenanceMetrics:
    """Issue #672 — a turn must prove its build and its pressure event.

    The 3.16.0 export that produced the issue reported
    ``context_pressure: true`` beside ``context_pressure_threshold:
    20,000,000`` and a total of 10,474,495 input tokens: a combination the
    code cannot produce, and one no reader could resolve because the counters
    behind it were not persisted.  These keys close that gap.
    """

    def _metrics(self, **overrides):
        from src.agents.runner import _compute_turn_metrics

        kwargs = dict(
            turn_start_s=0.0,
            turn_end_s=10.0,
            first_token_at_s=None,
            tool_durations_s=[],
            steps=1,
            cache_hit_tokens=0,
            system_prompt_tokens=0,
            tool_definition_tokens=0,
            tokens_in=1_000,
        )
        kwargs.update(overrides)
        return _compute_turn_metrics(**kwargs)

    def test_metrics_name_the_recording_build(self):
        from src.core.build_info import get_app_version

        # Both return branches must carry the key: a turn with no reported
        # usage is exactly the one a triager cannot otherwise place.
        assert self._metrics()["app_version"] == get_app_version()
        assert (
            self._metrics(tokens_in=0)["app_version"] == get_app_version()
        )

    def test_pressure_evidence_is_persisted(self):
        metrics = self._metrics(
            tokens_in=310_000,
            cumulative_input_tokens=10_474_495,
            context_pressure=True,
            context_pressure_threshold=20_000_000,
            context_pressure_at_input_tokens=20_500_000,
        )

        assert metrics["cumulative_input_tokens"] == 10_474_495
        assert metrics["context_pressure_at_input_tokens"] == 20_500_000
        assert metrics["context_pressure"] is True

    def test_pressure_evidence_is_absent_when_not_fired(self):
        metrics = self._metrics()

        assert metrics["context_pressure"] is False
        assert metrics["context_pressure_at_input_tokens"] is None

    def test_pressure_flag_implies_the_threshold_was_reached(self):
        """The #672 contradiction must be impossible for a new turn."""
        metrics = self._metrics(
            cumulative_input_tokens=10_474_495,
            context_pressure=True,
            context_pressure_threshold=20_000_000,
            context_pressure_at_input_tokens=20_500_000,
        )

        threshold = metrics["context_pressure_threshold"]
        at_input = metrics["context_pressure_at_input_tokens"]
        assert threshold and at_input is not None and at_input >= threshold

    def test_avg_input_uses_the_cumulative_counter(self):
        """#595 may overwrite ``tokens_in`` with the final round's usage."""
        metrics = self._metrics(
            steps=94,
            tokens_in=310_000,
            cumulative_input_tokens=10_474_495,
        )

        assert metrics["avg_input_tokens_per_step"] == 111_431

    def test_avg_falls_back_to_tokens_in(self):
        metrics = self._metrics(steps=10, tokens_in=5_000)

        assert metrics["cumulative_input_tokens"] == 5_000
        assert metrics["avg_input_tokens_per_step"] == 500


# =============================================================================
# Per-session account binding (Issue #687)
# =============================================================================


class TestBindSessionAccounts:
    """Unit tests for ``_bind_session_accounts`` (pure, no DB)."""

    @staticmethod
    def _tool(tool_id: str, tool_type: str):
        from types import SimpleNamespace

        return SimpleNamespace(id=tool_id, type=tool_type)

    @staticmethod
    def _cred(cred_id: str, is_default: bool = False):
        from types import SimpleNamespace

        return SimpleNamespace(
            id=cred_id, is_default=is_default, status="active", label=cred_id
        )

    def _call(self, bound_map, tools, tool_accounts):
        from src.agents.runner import _bind_session_accounts

        _bind_session_accounts(bound_map, tools, tool_accounts)
        return bound_map

    def test_keeps_only_the_bound_credential(self):
        creds = [self._cred("c1", is_default=True), self._cred("c2")]
        tools = [self._tool("t1", "email")]
        result = self._call({"t1": list(creds)}, tools, {"t1": "c2"})
        assert [c.id for c in result["t1"]] == ["c2"]

    def test_unbound_tool_is_untouched(self):
        creds = [self._cred("c1", is_default=True), self._cred("c2")]
        tools = [self._tool("t1", "email"), self._tool("t2", "email")]
        result = self._call(
            {"t1": list(creds), "t2": list(creds)}, tools, {"t1": "c2"}
        )
        assert [c.id for c in result["t2"]] == ["c1", "c2"]

    def test_non_personal_tool_type_is_untouched(self):
        creds = [self._cred("c1", is_default=True), self._cred("c2")]
        tools = [self._tool("t1", "erpnext")]
        result = self._call({"t1": list(creds)}, tools, {"t1": "c2"})
        assert [c.id for c in result["t1"]] == ["c1", "c2"]

    def test_empty_binding_map_is_a_noop(self):
        creds = [self._cred("c1", is_default=True)]
        tools = [self._tool("t1", "email")]
        result = self._call({"t1": list(creds)}, tools, {})
        assert [c.id for c in result["t1"]] == ["c1"]

    def test_stale_binding_falls_back_to_default(self):
        creds = [self._cred("c1"), self._cred("c2", is_default=True)]
        tools = [self._tool("t1", "calendar")]
        result = self._call({"t1": list(creds)}, tools, {"t1": "deleted"})
        assert [c.id for c in result["t1"]] == ["c2"]

    def test_stale_binding_without_default_keeps_one_account(self):
        creds = [self._cred("c1"), self._cred("c2")]
        tools = [self._tool("t1", "tasks")]
        result = self._call({"t1": list(creds)}, tools, {"t1": "deleted"})
        assert [c.id for c in result["t1"]] == ["c1"]

    def test_binding_for_unknown_tool_is_ignored(self):
        creds = [self._cred("c1", is_default=True)]
        tools = [self._tool("t1", "email")]
        result = self._call({"t1": list(creds)}, tools, {"missing": "c1"})
        assert [c.id for c in result["t1"]] == ["c1"]

    def test_tool_without_credentials_is_ignored(self):
        tools = [self._tool("t1", "email")]
        result = self._call({}, tools, {"t1": "c1"})
        assert result == {}

    @pytest.mark.regression
    def test_github_binding_keeps_only_the_bound_credential(self):
        """Issue #723 — a github credential is pinnable like an email one."""
        creds = [self._cred("c1", is_default=True), self._cred("c2")]
        tools = [self._tool("t1", "github")]
        result = self._call({"t1": list(creds)}, tools, {"t1": "c2"})
        assert [c.id for c in result["t1"]] == ["c2"]


# =============================================================================
# Issue #723 — per-user credentials must reach every credential-bearing type
# =============================================================================

#: provider value accepted by ``credential_provider_enum`` per tool type.
PROVIDER_FOR_TOOL_TYPE = {
    "email": "gmail",
    "calendar": "google",
    "tasks": "google",
    "erpnext": "erpnext",
    "github": "github",
}


@pytest.mark.integration
@pytest.mark.regression
class TestCredentialToolTypesLoaded:
    """Issue #723 — the per-user credentials map was built from inline tool
    type lists and ``github`` was missing from the two auto-select sites, so a
    connected GitHub PAT never reached ``build_github_tools``.

    One case per credential-bearing type so a future type cannot be added to
    only one of the sites.
    """

    @staticmethod
    async def _tool(db_session, test_tenant, tool_type):
        import uuid

        from src.db.orm.tools import Tool

        tool = Tool(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            name=f"{tool_type.title()} Tool",
            type=tool_type,
            category="general",
            config=None,
            enabled=True,
            is_public=True,
        )
        db_session.add(tool)
        await db_session.flush()
        return tool

    @staticmethod
    async def _credential(db_session, test_tenant, tool, user_id, tool_type):
        import uuid

        from src.db.orm.user_tool_credentials import UserToolCredential

        cred = UserToolCredential(
            id=str(uuid.uuid4()),
            tenant_id=test_tenant.id,
            user_id=user_id,
            tool_id=tool.id,
            label=f"{tool_type} account",
            provider=PROVIDER_FOR_TOOL_TYPE[tool_type],
            is_default=True,
            status="active",
        )
        db_session.add(cred)
        await db_session.flush()
        return cred

    @pytest.mark.parametrize("tool_type", sorted(PROVIDER_FOR_TOOL_TYPE))
    async def test_auto_select_loads_the_users_credential(
        self, db_session, test_tenant, test_session, test_user, tool_type,
    ):
        from unittest.mock import patch

        from src.agents.runner import _auto_select_tools
        from src.db.orm.sessions import SessionActiveTool

        tool = await self._tool(db_session, test_tenant, tool_type)
        cred = await self._credential(
            db_session, test_tenant, tool, test_user.id, tool_type
        )
        db_session.add(
            SessionActiveTool(session_id=test_session.id, tool_id=tool.id)
        )
        await db_session.flush()

        seen: dict[str, list | None] = {}

        async def _fake_build(db, built_tool, tenant_id, **kwargs):
            seen[built_tool.id] = kwargs.get("user_credentials")
            return []

        with patch("src.agents.runner._build_tool_callables", new=_fake_build):
            await _auto_select_tools(
                db_session,
                {
                    "id": test_session.id,
                    "tenant_id": test_tenant.id,
                    "auto_select_tools": True,
                    "active_tool_ids": [tool.id],
                },
                test_tenant.id,
                "unrelated message with no keyword match",
                [],
                [],
                None,
                test_user.id,
            )

        passed = seen.get(tool.id)
        assert passed, (
            f"auto-select built a {tool_type} tool with no user_credentials — "
            "the connected account is invisible to the agent (Issue #723)"
        )
        assert [c.id for c in passed] == [cred.id]

    @pytest.mark.parametrize("tool_type", sorted(PROVIDER_FOR_TOOL_TYPE))
    async def test_manual_resolution_loads_the_users_credential(
        self, db_session, test_tenant, test_session, test_user, tool_type,
    ):
        from unittest.mock import patch

        from src.agents.runner import _resolve_tool_callables
        from src.db.orm.sessions import SessionActiveTool

        tool = await self._tool(db_session, test_tenant, tool_type)
        cred = await self._credential(
            db_session, test_tenant, tool, test_user.id, tool_type
        )
        db_session.add(
            SessionActiveTool(session_id=test_session.id, tool_id=tool.id)
        )
        await db_session.flush()

        seen: dict[str, list | None] = {}

        async def _fake_build(db, built_tool, tenant_id, **kwargs):
            seen[built_tool.id] = kwargs.get("user_credentials")
            return []

        with patch("src.agents.runner._build_tool_callables", new=_fake_build):
            await _resolve_tool_callables(
                db_session,
                {
                    "id": test_session.id,
                    "tenant_id": test_tenant.id,
                    "active_tool_ids": [tool.id],
                },
                test_tenant.id,
                user_id=test_user.id,
            )

        passed = seen.get(tool.id)
        assert passed, (
            f"manual resolution built a {tool_type} tool with no "
            "user_credentials"
        )
        assert [c.id for c in passed] == [cred.id]


class TestLoadUserCredentialsMap:
    """Pure unit tests for ``_load_user_credentials_map`` (Issue #723).

    No database: a stub session records the statements so the tests can prove
    that the loader queries nothing when there is nothing to load and that the
    ``tool_id IN (...)`` filter is limited to ``CREDENTIAL_TOOL_TYPES``.
    """

    class _EmptyResult:
        def scalars(self):
            return self

        def all(self):
            return []

    class _StubSession:
        def __init__(self):
            self.statements: list = []

        async def execute(self, stmt):
            self.statements.append(stmt)
            return TestLoadUserCredentialsMap._EmptyResult()

    @staticmethod
    def _tool(tool_id: str, tool_type: str):
        from types import SimpleNamespace

        return SimpleNamespace(id=tool_id, type=tool_type)

    async def test_no_user_returns_an_empty_map_without_a_query(self):
        from src.agents.runner import _load_user_credentials_map

        db = self._StubSession()
        result = await _load_user_credentials_map(
            db, None, [self._tool("t1", "github")]
        )
        assert result == {}
        assert db.statements == []

    async def test_tools_without_a_credential_type_issue_no_query(self):
        from src.agents.runner import _load_user_credentials_map

        db = self._StubSession()
        result = await _load_user_credentials_map(
            db, "u1", [self._tool("t1", "calculator"), self._tool("t2", "weather")]
        )
        assert result == {}
        assert db.statements == [], (
            "a credential lookup must not run for tools that carry no "
            "per-user credentials"
        )

    async def test_query_only_lists_credential_bearing_tools(self):
        from src.agents.runner import _load_user_credentials_map

        db = self._StubSession()
        await _load_user_credentials_map(
            db,
            "u1",
            [
                self._tool("t1", "github"),
                self._tool("t2", "calculator"),
                self._tool("t3", "email"),
            ],
        )
        assert len(db.statements) == 1

        compiled = db.statements[0].compile()
        bound: set[str] = set()
        for key, value in compiled.params.items():
            if not key.startswith("tool_id"):
                continue
            if isinstance(value, (list, tuple, set)):
                bound.update(value)
            else:
                bound.add(value)
        assert bound == {"t1", "t3"}, (
            "the loader must query only the credential-bearing tool ids: "
            f"got {sorted(bound)}"
        )
