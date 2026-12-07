# =============================================================================
# PH Agent Hub — Context deadlock regression tests (Issue #681)
# =============================================================================
# End-to-end (unit-level) coverage of the context assembly that replaced the
# ``chars / 4`` deadlock:
#
#   * the replayed history is packed against a conservative token budget and
#     never silently drops the newest message;
#   * the current turn's just-persisted user message is not replayed twice;
#   * a 2.4M-character Greek + JSON session triggers chunked summarization and
#     still yields a request below the model window;
#   * a failed summarization leaves no half state and the turn continues with a
#     bounded history instead of deadlocking;
#   * the provider-reported prompt size forces compaction, but only when it can
#     be a single request's size (the cumulative-accounting defect is separate);
#   * a user message that cannot fit at all fails before any request is sent.
# =============================================================================

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.agents import runner as runner_mod
from src.agents.budget import RunBudget
from src.agents.context_budget import (
    estimate_tokens_conservative,
    prompt_budget_for,
)
from src.agents.runner import (
    _build_history,
    _build_history_string,
    _commit_summary,
    _count_history_messages,
    _estimate_tool_definitions,
    _format_conversation_history,
    _generate_summary,
    _iter_history_items,
    _maybe_summarize_and_build_context,
    _run_agent_stream,
)
from src.core.exceptions import ContextWindowExceededError

pytestmark = [pytest.mark.unit]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Msg:
    """Minimal message row: the runner reads it through ``_msg_get``."""

    def __init__(
        self,
        msg_id: str,
        sender: str,
        text: str | None,
        *,
        summarized: bool = False,
        metrics: dict | None = None,
    ):
        self.id = msg_id
        self.sender = sender
        self.summarized = summarized
        content: list[dict] = []
        if text is not None:
            content.append({"type": "text", "text": text})
        if metrics is not None:
            content.append({"type": "metrics", **metrics})
        self.content = content


def _messages(count: int, *, size: int = 40, summarized: bool = False) -> list[_Msg]:
    """Alternating user/assistant messages of roughly *size* characters."""
    out: list[_Msg] = []
    for index in range(count):
        sender = "user" if index % 2 == 0 else "assistant"
        out.append(
            _Msg(
                f"m{index}",
                sender,
                f"message {index} " + ("x" * size),
                summarized=summarized,
            )
        )
    return out


def _cfg(
    *,
    window: int | None = 1_000_000,
    max_tokens: int | None = 8192,
    system_prompt: str = "You are a helpful assistant.",
) -> SimpleNamespace:
    return SimpleNamespace(
        model=SimpleNamespace(context_length=window, max_tokens=max_tokens),
        model_client=MagicMock(),
        system_prompt=system_prompt,
        temperature=0.3,
    )


def _db() -> MagicMock:
    db = MagicMock()
    db.commit = AsyncMock()
    return db


def _incident_messages(count: int = 30) -> list[_Msg]:
    """~2.4M characters of Greek text and JSON tool output (the report shape)."""
    greek = "Η γρήγορη καφέ αλεπού πηδάει πάνω από τον τεμπέλη σκύλο. " * 200
    json_block = (
        '{"ticker":"BAC","price":123.45,"note":"Η τιμή ανέβηκε",'
        '"volume":1234567,"currency":"USD"}'
    )
    chunk = (greek + "\n" + json_block + "\n") * 4  # ~5-6K chars each
    out: list[_Msg] = []
    for index in range(count):
        sender = "user" if index % 2 == 0 else "assistant"
        out.append(
            _Msg(
                f"inc{index}",
                sender,
                f"turn {index}\n" + chunk,
            )
        )
    return out


async def _build_context(
    messages: list[_Msg],
    *,
    cfg: SimpleNamespace | None = None,
    user_message: str = "What did the report say about BAC?",
    summary: str | None = "The report covers Bank of America (BAC).",
    exclude: set[str] | None = None,
    tool_tokens: int = 0,
    memoized: bool = False,
):
    stats: dict = {}
    plan: dict = {}
    summary_mock = AsyncMock(return_value=summary)
    fetch_mock = AsyncMock(return_value=messages)
    db = _db()
    with (
        patch("src.agents.runner._get_messages_for_session", fetch_mock),
        patch("src.agents.runner._generate_summary", summary_mock),
        patch(
            "src.agents.runner._summary_skip_is_memoized",
            AsyncMock(return_value=memoized),
        ),
        patch("src.agents.runner._memoize_summary_skip", AsyncMock()),
    ):
        contextualized, summary_info = await _maybe_summarize_and_build_context(
            db,
            {"id": "s1"},
            cfg or _cfg(),
            user_message,
            context_stats=stats,
            tool_definition_tokens=tool_tokens,
            exclude_message_ids=exclude,
            plan_out=plan,
        )
    return {
        "contextualized": contextualized,
        "summary_info": summary_info,
        "stats": stats,
        "plan": plan,
        "summary_mock": summary_mock,
        "fetch_mock": fetch_mock,
        "db": db,
    }


# ---------------------------------------------------------------------------
# History packing
# ---------------------------------------------------------------------------


class TestHistoryBuilder:
    def test_fitting_history_matches_the_legacy_formatter(self):
        messages = _messages(4, size=10)
        assert _build_history_string(messages, 128_000) == (
            _format_conversation_history(messages)
        )

    def test_budget_keeps_newest_messages_and_drops_oldest(self):
        messages = _messages(60, size=200)
        text, replayed = _build_history(messages, 128_000, history_budget_tokens=220)

        assert replayed < len(messages)
        assert "(earlier conversation omitted)" in text
        assert "message 59" in text  # newest survives
        assert "message 0 " not in text  # oldest dropped
        assert estimate_tokens_conservative(text) <= 220 + 32

    def test_a_single_oversized_newest_message_keeps_head_and_tail(self):
        huge = "HEAD " + ("z" * 200_000) + " TAIL"
        messages = [_Msg("m0", "user", huge)]
        text, replayed = _build_history(
            messages, 128_000, history_budget_tokens=200
        )

        assert replayed == 1
        assert "characters omitted" in text
        assert text.count("HEAD") == 1
        assert estimate_tokens_conservative(text) <= 260

    def test_excluded_message_is_not_replayed_or_counted(self):
        messages = _messages(4, size=10)
        assert _count_history_messages(messages) == 4
        text, replayed = _build_history(
            messages, 128_000, exclude_message_ids={"m3"}
        )
        assert replayed == 3
        assert "message 3 " not in text

    def test_iter_items_yields_the_row_for_marking(self):
        messages = _messages(2, size=5)
        items = list(_iter_history_items(messages))
        assert [item[0].id for item in items] == ["m0", "m1"]


# ---------------------------------------------------------------------------
# Context assembly and the summarization trigger
# ---------------------------------------------------------------------------


class TestContextAssembly:
    @pytest.mark.asyncio
    async def test_no_history_returns_the_message_and_a_plan(self):
        result = await _build_context([])

        assert result["contextualized"] == (
            "What did the report say about BAC?"
        )
        assert result["stats"]["history_messages"] == 0
        assert result["stats"]["contextualized"] is False
        assert result["plan"]["prompt_budget_tokens"] == 991_808
        assert result["plan"]["summarization_attempted"] is False
        assert result["summary_mock"].await_count == 0

    @pytest.mark.asyncio
    async def test_small_history_is_replayed_without_summarizing(self):
        messages = _messages(6, size=50)
        result = await _build_context(messages)

        assert result["summary_mock"].await_count == 0
        assert result["stats"]["contextualized"] is True
        assert result["stats"]["history_messages"] == 6
        assert "message 5 " in result["contextualized"]

    @pytest.mark.asyncio
    async def test_current_turn_message_is_replayed_exactly_once(self):
        messages = _messages(4, size=10)
        current = _Msg("current", "user", "the current request")
        messages.append(current)

        result = await _build_context(
            messages, user_message="the current request",
            exclude={"current"},
        )

        assert result["stats"]["history_messages"] == 4
        assert result["contextualized"].count("the current request") == 1
        assert result["contextualized"].endswith(
            "Current message: the current request"
        )

    @pytest.mark.asyncio
    async def test_incident_sized_history_summarizes_and_stays_bounded(self):
        messages = _incident_messages()
        result = await _build_context(messages)

        assert result["summary_mock"].await_count == 1
        assert result["db"].add.call_count == 1
        assert result["summary_info"]["summarized_count"] > 0
        assert result["plan"]["summarization_attempted"] is True
        assert result["plan"]["summarization_committed"] is True
        assert (
            estimate_tokens_conservative(result["contextualized"])
            <= result["plan"]["prompt_budget_tokens"]
        )
        # Every summarized message is flagged, and the recent pairs are kept.
        summarized = [m for m in messages if m.summarized]
        assert summarized
        assert len(summarized) < len(messages)

    @pytest.mark.asyncio
    async def test_summary_failure_leaves_no_half_state_and_continues(self):
        messages = _incident_messages()
        result = await _build_context(messages, summary=None)

        assert result["summary_mock"].await_count == 1
        assert result["db"].add.call_count == 0
        assert not any(m.summarized for m in messages)
        assert result["summary_info"] is None
        assert result["plan"]["summarization_attempted"] is True
        assert result["plan"]["summarization_committed"] is False
        assert result["plan"]["summarization_error_code"] == (
            "summarization_failed"
        )
        assert result["plan"]["history_truncated"] is True
        assert (
            estimate_tokens_conservative(result["contextualized"])
            <= result["plan"]["prompt_budget_tokens"]
        )

    @pytest.mark.asyncio
    async def test_provider_prompt_size_forces_summarization(self):
        messages = _messages(4, size=20)
        messages[-1] = _Msg(
            "last",
            "assistant",
            "ok",
            metrics={"last_input_tokens": 800_000},
        )

        result = await _build_context(messages)

        assert result["summary_mock"].await_count == 1
        assert result["plan"]["measured_prompt_tokens"] == 800_000
        assert result["plan"]["summarization_attempted"] is True

    @pytest.mark.asyncio
    async def test_cumulative_prompt_size_above_window_is_ignored(self):
        messages = _messages(4, size=20)
        messages[-1] = _Msg(
            "last",
            "assistant",
            "ok",
            metrics={"last_input_tokens": 10_000_000},
        )

        result = await _build_context(messages)

        assert result["summary_mock"].await_count == 0
        assert result["plan"]["measured_prompt_tokens"] is None

    @pytest.mark.asyncio
    async def test_previous_rejection_forces_recovery_and_a_small_history(self):
        messages = _messages(40, size=100)
        messages[-1] = _Msg(
            "last",
            "assistant",
            "ok",
            metrics={
                "stop_reason": "context_limit",
                "context_plan": {"context_length_hit": True},
            },
        )

        result = await _build_context(messages)

        assert result["summary_mock"].await_count == 1
        assert result["plan"]["previous_turn_rejected"] is True
        # The fallback is the mid-run compaction budget (150K in production).
        assert result["plan"]["history_tokens_estimated"] <= 160_000

    @pytest.mark.asyncio
    async def test_unknown_window_never_summarizes(self):
        messages = _messages(400, size=400)
        result = await _build_context(messages, cfg=_cfg(window=None))

        assert result["summary_mock"].await_count == 0
        assert result["plan"]["context_window_tokens"] is None
        assert result["stats"]["contextualized"] is True

    @pytest.mark.asyncio
    async def test_tool_definition_overhead_is_part_of_the_budget(self):
        messages = _messages(4, size=20)
        result = await _build_context(messages, tool_tokens=800_000)

        # The huge tool overhead alone crosses the trigger.
        assert result["summary_mock"].await_count == 1
        assert result["plan"]["prompt_estimated_tokens"] >= 800_000

    @pytest.mark.asyncio
    async def test_message_that_cannot_fit_fails_before_any_request(self):
        with pytest.raises(ContextWindowExceededError) as excinfo:
            await _build_context(
                [],
                cfg=_cfg(window=8000, max_tokens=2000),
                user_message="Z" * 200_000,
            )

        assert excinfo.value.status_code == 413
        assert excinfo.value.extra["code"] == "context_length_exceeded"


class TestToolDefinitionEstimator:
    def test_uses_the_injected_estimator(self):
        class Tool:
            def to_json_schema_spec(self):
                return {"name": "t"}

        tool = Tool()
        legacy = _estimate_tool_definitions([tool])
        conservative = _estimate_tool_definitions(
            [tool], estimate=estimate_tokens_conservative
        )
        assert legacy > 0
        assert conservative >= legacy


# ---------------------------------------------------------------------------
# Chunked summarization (Issue #681)
# ---------------------------------------------------------------------------


def _summary_model(**overrides) -> SimpleNamespace:
    model = SimpleNamespace(context_length=100_000, max_tokens=8192)
    for key, value in overrides.items():
        setattr(model, key, value)
    return model


def _summary_blocks(count: int, chars: int = 60_000) -> list[_Msg]:
    return [
        _Msg(f"b{index}", "user" if index % 2 == 0 else "assistant", "L" * chars)
        for index in range(count)
    ]


def _fake_client(*, reject_over: int | None = None):
    from src.agents.context_budget import is_context_length_error  # noqa: F401

    prompts: list[str] = []
    client = MagicMock()

    async def _get_response(*, messages, options=None):
        prompt = getattr(messages[0], "text", "") or str(messages[0])
        prompts.append(prompt)
        if (
            reject_over is not None
            and estimate_tokens_conservative(prompt) > reject_over
        ):
            raise RuntimeError(
                "Error code: 400 - maximum context length exceeded: "
                f"requested {estimate_tokens_conservative(prompt)} tokens"
            )
        response = MagicMock()
        response.messages = [MagicMock(text=f"summary {len(prompts)}")]
        return response

    client.get_response = AsyncMock(side_effect=_get_response)
    client.prompts = prompts
    return client


class TestChunkedSummarization:
    @pytest.mark.asyncio
    async def test_batches_stay_within_budget_and_chain_the_summary(self):
        model = _summary_model()
        budget = prompt_budget_for(model, compaction_ceiling=150_000)
        client = _fake_client()
        progress: dict = {}

        with patch(
            "src.models.base.get_chat_client", return_value=client
        ):
            summary = await _generate_summary(
                model,
                MagicMock(),
                _summary_blocks(12),
                budget=budget,
                progress_out=progress,
                session_id="s1",
            )

        assert summary == "summary 2" or summary.startswith("summary")
        assert progress["batches_planned"] >= 2
        assert progress["batches_processed"] >= 2
        assert progress["processed_message_ids"]
        for prompt in client.prompts:
            assert (
                estimate_tokens_conservative(prompt)
                <= budget.summary_text_budget + 700
            )

    @pytest.mark.asyncio
    async def test_provider_rejecting_oversized_prompts_is_never_triggered(self):
        model = _summary_model()
        budget = prompt_budget_for(model, compaction_ceiling=150_000)
        client = _fake_client(
            reject_over=budget.summary_text_budget + 700
        )
        progress: dict = {}

        with patch(
            "src.models.base.get_chat_client", return_value=client
        ):
            summary = await _generate_summary(
                model,
                MagicMock(),
                _summary_blocks(12),
                budget=budget,
                progress_out=progress,
                session_id="s1",
            )

        assert summary is not None
        assert progress["context_length_failure"] is False
        assert client.get_response.await_count >= 2

    @pytest.mark.asyncio
    async def test_batch_cap_processes_a_prefix_and_reports_the_rest(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            runner_mod.settings, "CONTEXT_SUMMARY_MAX_CHUNKS_PER_TURN", 2
        )
        model = _summary_model()
        budget = prompt_budget_for(model, compaction_ceiling=150_000)
        client = _fake_client()
        progress: dict = {}
        messages = _summary_blocks(12)

        with patch(
            "src.models.base.get_chat_client", return_value=client
        ):
            summary = await _generate_summary(
                model,
                MagicMock(),
                messages,
                budget=budget,
                progress_out=progress,
                session_id="s1",
            )

        assert summary is not None
        assert progress["batches_planned"] > progress["batches_processed"]
        assert len(progress["processed_message_ids"]) < len(messages)

    @pytest.mark.asyncio
    async def test_failure_returns_none_and_marks_nothing_processed(self):
        model = _summary_model()
        budget = prompt_budget_for(model, compaction_ceiling=150_000)
        client = _fake_client()
        client.get_response = AsyncMock(side_effect=RuntimeError("boom"))
        progress: dict = {}

        with patch(
            "src.models.base.get_chat_client", return_value=client
        ):
            summary = await _generate_summary(
                model,
                MagicMock(),
                _summary_blocks(4),
                budget=budget,
                progress_out=progress,
                session_id="s1",
            )

        assert summary is None
        assert progress["processed_message_ids"] is None
        assert progress["code"] == "summarizer_error"
        assert progress["context_length_failure"] is False

    @pytest.mark.asyncio
    async def test_context_length_failure_is_classified(self):
        model = _summary_model()
        budget = prompt_budget_for(model, compaction_ceiling=150_000)
        client = _fake_client()
        client.get_response = AsyncMock(
            side_effect=RuntimeError(
                "maximum context length is 1048576 tokens; requested 1470392"
            )
        )
        progress: dict = {}

        with patch(
            "src.models.base.get_chat_client", return_value=client
        ):
            summary = await _generate_summary(
                model,
                MagicMock(),
                _summary_blocks(4),
                budget=budget,
                progress_out=progress,
                session_id="s1",
            )

        assert summary is None
        assert progress["context_length_failure"] is True
        assert progress["code"] == "context_length_exceeded"


class TestSummaryCommit:
    @pytest.mark.asyncio
    async def test_db_commit_failure_does_not_persist(self):
        db = MagicMock()
        db.commit = AsyncMock(side_effect=RuntimeError("db down"))
        db.rollback = AsyncMock()
        messages = [_Msg("a", "user", "one"), _Msg("b", "assistant", "two")]

        ok = await _commit_summary(
            db,
            session_id="s1",
            is_temporary=False,
            messages_to_mark=messages,
            summary_text="a summary",
        )

        assert ok is False
        db.rollback.assert_awaited_once()
        db.add.assert_called_once()

    @pytest.mark.asyncio
    async def test_temp_session_commit_is_a_single_write(self):
        raw = [
            {"id": "a", "sender": "user", "content": [{"type": "text", "text": "one"}]},
            {"id": "b", "sender": "assistant", "content": [{"type": "text", "text": "two"}]},
            {"id": "c", "sender": "user", "content": [{"type": "text", "text": "three"}]},
        ]
        replace = AsyncMock()
        with (
            patch(
                "src.agents.runner.get_temp_messages",
                AsyncMock(return_value=[dict(item) for item in raw]),
            ),
            patch("src.agents.runner.replace_temp_messages", replace),
        ):
            ok = await _commit_summary(
                MagicMock(),
                session_id="s1",
                is_temporary=True,
                messages_to_mark=[{"id": "a"}, {"id": "b"}],
                summary_text="a summary",
            )

        assert ok is True
        replace.assert_awaited_once()
        written = replace.await_args.args[1]
        assert written[0]["summarized"] is True
        assert written[1]["summarized"] is True
        assert written[2].get("summarized") is not True
        assert written[-1]["sender"] == "system"
        assert written[-1]["content"][0]["text"] == "a summary"

    @pytest.mark.asyncio
    async def test_failed_summary_store_is_reported_and_not_committed(self):
        messages = _incident_messages(30)
        stats: dict = {}
        plan: dict = {}
        db = MagicMock()
        db.commit = AsyncMock(side_effect=RuntimeError("db down"))
        db.rollback = AsyncMock()
        with (
            patch(
                "src.agents.runner._get_messages_for_session",
                AsyncMock(return_value=messages),
            ),
            patch(
                "src.agents.runner._generate_summary",
                AsyncMock(return_value="a summary"),
            ),
            patch(
                "src.agents.runner._summary_skip_is_memoized",
                AsyncMock(return_value=False),
            ),
        ):
            _, summary_info = await _maybe_summarize_and_build_context(
                db,
                {"id": "s1"},
                _cfg(),
                "What happened?",
                context_stats=stats,
                plan_out=plan,
            )

        assert summary_info is None
        assert plan["summarization_committed"] is False
        assert plan["summarization_error_code"] == "summary_store_failed"


class TestSummarySkipMemo:
    @pytest.mark.asyncio
    async def test_memoized_input_skips_the_model_call(self):
        messages = _incident_messages()
        result = await _build_context(messages, memoized=True)

        assert result["summary_mock"].await_count == 0
        assert result["plan"]["summarization_attempted"] is False
        assert result["plan"]["summarization_error_code"] == (
            "context_length_memoized"
        )
        assert not any(m.summarized for m in messages)

    @pytest.mark.asyncio
    async def test_context_length_failure_is_memoized(self):
        messages = _incident_messages()
        stats: dict = {}
        plan: dict = {}
        memoize = AsyncMock()

        async def _failing_summary(**kwargs):
            kwargs["progress_out"].update({
                "code": "context_length_exceeded",
                "message": "requested 1,470,392 tokens",
                "context_length_failure": True,
                "processed_message_ids": None,
            })
            return None

        with (
            patch(
                "src.agents.runner._get_messages_for_session",
                AsyncMock(return_value=messages),
            ),
            patch(
                "src.agents.runner._generate_summary",
                AsyncMock(side_effect=_failing_summary),
            ),
            patch(
                "src.agents.runner._summary_skip_is_memoized",
                AsyncMock(return_value=False),
            ),
            patch("src.agents.runner._memoize_summary_skip", memoize),
        ):
            _, summary_info = await _maybe_summarize_and_build_context(
                _db(),
                {"id": "s1"},
                _cfg(),
                "What happened?",
                context_stats=stats,
                plan_out=plan,
            )

        assert summary_info is None
        assert memoize.await_count == 1
        assert plan["summarization_error_code"] == "context_length_exceeded"
        assert not any(m.summarized for m in messages)


# ---------------------------------------------------------------------------
# In-run guard and provider rejection (Issue #681)
# ---------------------------------------------------------------------------


def _content(kind: str, **kwargs) -> MagicMock:
    content = MagicMock()
    content.type = kind
    for key, value in kwargs.items():
        setattr(content, key, value)
    return content


def _update(contents: list, finish_reason=None) -> MagicMock:
    update = MagicMock()
    update.contents = contents
    update.finish_reason = finish_reason
    return update


def _usage(input_tokens: int, output_tokens: int = 10) -> MagicMock:
    return _content(
        "usage",
        usage_details={
            "input_token_count": input_tokens,
            "output_token_count": output_tokens,
            "cache_read_input_token_count": 0,
        },
    )


def _stream(updates: list, consumed: list | None = None):
    async def _gen():
        for update in updates:
            if consumed is not None:
                consumed.append(update)
            yield update

    return _gen()


class _RaisingStream:
    """A stream that delivers *updates* then dies with *error*."""

    def __init__(self, updates: list, error: Exception):
        self._updates = list(updates)
        self._error = error

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._updates:
            return self._updates.pop(0)
        raise self._error


def _stream_model(**overrides) -> SimpleNamespace:
    model = SimpleNamespace(
        context_length=100_000,
        max_tokens=8192,
        provider="deepseek",
        model_id="m1",
        name="m1",
    )
    for key, value in overrides.items():
        setattr(model, key, value)
    return model


def _wrapup_client(text: str = "wrapped up") -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.messages = [MagicMock(text=text)]
    response.usage_details = None
    client.get_response = AsyncMock(return_value=response)
    return client


async def _collect_stream(
    stream,
    model,
    *,
    token_counts: dict | None = None,
    model_client: MagicMock | None = None,
):
    agent = MagicMock()
    agent.run.return_value = stream
    client = model_client or _wrapup_client()
    counts = token_counts if token_counts is not None else {
        "context_plan": {"prompt_estimated_tokens": 5000}
    }
    events: list[dict] = []
    # ``_run_agent_stream`` imports ``Agent`` at call time, so patching the
    # module attribute is what takes effect.
    with patch("agent_framework.Agent", return_value=agent):
        async for event in _run_agent_stream(
            model=model,
            model_client=client,
            system_prompt="You are helpful.",
            tools=[],
            user_message="read the file",
            agent_name="assistant",
            session_id="s1",
            message_id="m1",
            token_counts=counts,
            budget=RunBudget(max_steps=50),
        ):
            events.append(event)
    return events, counts


class TestInRunContextGuard:
    @pytest.mark.asyncio
    async def test_guard_stops_before_the_next_round(self):
        consumed: list = []
        updates = [
            _update([
                _content("text", text="Reading."),
                _content("function_call", call_id="c1", name="read_file"),
            ], finish_reason="tool_calls"),
            _update([
                _usage(85_000),
                _content(
                    "function_result",
                    call_id="c1",
                    name="read_file",
                    output="X" * 200_000,
                ),
            ]),
            _update([_content("text", text="this round must not run")],
                    finish_reason="stop"),
        ]
        model = _stream_model()
        events, counts = await _collect_stream(
            _stream(updates, consumed), model
        )

        metrics = counts["metrics"]
        assert metrics["stop_reason"] == "context_limit"
        assert metrics["stream_end"] == "context_limit"
        assert metrics["context_plan"]["context_limit_reached"] is True
        assert metrics["context_plan"]["context_length_hit"] is False
        # The third round was never pulled: the guard ran before MAF could
        # issue the next request.
        assert len(consumed) == 2
        assert any("wrapped up" in event.get("data", "") for event in events)

    @pytest.mark.asyncio
    async def test_guard_does_not_fire_below_the_window(self):
        consumed: list = []
        updates = [
            _update([
                _content("text", text="Reading."),
                _content("function_call", call_id="c1", name="read_file"),
            ], finish_reason="tool_calls"),
            _update([
                _usage(10_000),
                _content(
                    "function_result",
                    call_id="c1",
                    name="read_file",
                    output="ok",
                ),
            ]),
            _update([_content("text", text="Answer")], finish_reason="stop"),
        ]
        _, counts = await _collect_stream(
            _stream(updates, consumed), _stream_model()
        )

        assert counts["metrics"]["context_plan"]["context_limit_reached"] is False
        assert len(consumed) == 3

    @pytest.mark.asyncio
    async def test_provider_rejection_is_classified_and_not_retried(self):
        updates = [_update([_content("text", text="partial")])]
        stream = _RaisingStream(
            updates,
            RuntimeError(
                "Error code: 400 - maximum context length is 1048576 tokens; "
                "requested 1,470,392 tokens"
            ),
        )
        events, counts = await _collect_stream(stream, _stream_model())

        metrics = counts["metrics"]
        assert metrics["stream_error"]["code"] == "context_length_exceeded"
        assert metrics["stop_reason"] == "context_limit"
        assert metrics["stream_end"] == "context_limit"
        assert metrics["context_plan"]["context_length_hit"] is True
        assert metrics["context_plan"]["context_limit_reached"] is False
        assert any("wrapped up" in event.get("data", "") for event in events)

    def test_error_code_mapping(self):
        from src.agents.runner import _exc_to_error_code

        assert _exc_to_error_code(ContextWindowExceededError()) == (
            "context_length_exceeded"
        )
        assert _exc_to_error_code(
            RuntimeError("maximum context length exceeded")
        ) == "context_length_exceeded"
        assert _exc_to_error_code(ValueError("boom")) == "internal_error"


class TestContextLimitWrapUp:
    @pytest.mark.asyncio
    async def test_oversized_wrap_up_is_not_sent(self):
        from src.agents.runner import _generate_stop_wrapup

        client = _wrapup_client()
        text = await _generate_stop_wrapup(
            model=SimpleNamespace(context_length=8000, max_tokens=2000),
            model_client=client,
            system_prompt="S" * 100_000,
            user_message="hi",
            turn_notes=[],
            stop_reason="context_limit",
            steps=1,
        )

        assert "context window" in text
        client.get_response.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_wrap_up_uses_the_context_limit_branch(self):
        from src.agents.runner import _generate_stop_wrapup

        client = _wrapup_client("Could not continue.")
        text = await _generate_stop_wrapup(
            model=_stream_model(),
            model_client=client,
            system_prompt="You are helpful.",
            user_message="hi",
            turn_notes=["read_file({})"],
            stop_reason="context_limit",
            steps=3,
        )

        assert "Could not continue." in text
        prompt = client.get_response.await_args.kwargs["messages"][1].text
        assert "context window" in prompt

    def test_canned_message_names_the_next_step(self):
        from src.agents.runner import _termination_message

        text = _termination_message("context_limit", steps=2)
        assert "context window" in text
        assert "Send another message" in text


@pytest.mark.integration
class TestSummaryCommitIntegration:
    @pytest.mark.asyncio
    async def test_flags_and_summary_row_commit_together(
        self, db_session, test_session
    ):
        from datetime import datetime, timedelta, timezone
        import uuid

        from src.agents.runner import _get_messages_for_session
        from src.db.orm.messages import Message

        now = datetime.now(timezone.utc)
        rows = []
        for index in range(3):
            row = Message(
                id=str(uuid.uuid4()),
                session_id=test_session.id,
                sender="user" if index % 2 == 0 else "assistant",
                content=[{"type": "text", "text": f"message {index}"}],
                created_at=now + timedelta(seconds=index),
                updated_at=now + timedelta(seconds=index),
            )
            db_session.add(row)
            rows.append(row)
        await db_session.flush()

        ok = await _commit_summary(
            db_session,
            session_id=test_session.id,
            is_temporary=False,
            messages_to_mark=rows[:2],
            summary_text="a summary",
        )
        assert ok is True

        stored = await _get_messages_for_session(
            db_session, test_session.id, False
        )
        by_id = {message.id: message for message in stored}
        assert by_id[rows[0].id].summarized is True
        assert by_id[rows[1].id].summarized is True
        assert by_id[rows[2].id].summarized is False
        system_rows = [m for m in stored if m.sender == "system"]
        assert len(system_rows) == 1
        assert system_rows[0].content == [
            {"type": "text", "text": "a summary"}
        ]
