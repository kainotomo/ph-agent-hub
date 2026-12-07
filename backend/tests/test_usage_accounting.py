# =============================================================================
# PH Agent Hub — Multi-round usage accounting (Issue #682)
# =============================================================================
# MAF core 1.22+ rewrites every streamed usage sample after the first model
# round into a *run-cumulative* snapshot tagged ``merge_mode="replace"``; older
# cores (and Anthropic's append-mode increments) carry per-request samples
# only.  Summing the cumulative snapshots once per round inflated a turn by
# roughly ``(N+1)/2`` and made ``AGENT_MAX_INPUT_TOKENS`` and the
# ``context_pressure`` threshold fire at a fraction of their configured
# budgets.  These tests drive ``_run_agent_stream`` with a mocked MAF Agent so
# both sample shapes are pinned without a provider or a database.
# =============================================================================

import json
from unittest.mock import MagicMock, patch

import pytest
from agent_framework import Message as MafMessage

from src.agents import runner as runner_mod
from src.agents.budget import RunBudget
from src.agents.runner import _run_agent_stream

pytestmark = [pytest.mark.unit]


# ---------------------------------------------------------------------------
# Mocks
# ---------------------------------------------------------------------------


def _model(*, provider="openai", context_length=100_000):
    model = MagicMock()
    model.provider = provider
    model.model_id = "m"
    model.name = "m"
    model.max_tokens = 8192
    model.context_length = context_length
    return model


def _content(content_type, **attrs):
    content = MagicMock()
    content.type = content_type
    for key, value in attrs.items():
        setattr(content, key, value)
    return content


def _usage(
    input_tokens,
    *,
    output_tokens=0,
    cache_read=0,
    cache_write=0,
    merge_mode=None,
):
    """A usage content; *merge_mode* is explicit so MagicMock stays honest."""
    return _content(
        "usage",
        usage_details={
            "input_token_count": input_tokens,
            "output_token_count": output_tokens,
            "cache_read_input_token_count": cache_read,
            "cache_creation_input_token_count": cache_write,
        },
        merge_mode=merge_mode,
    )


def _text(text):
    return _content("text", text=text)


def _reasoning(text):
    return _content("text_reasoning", text=text)


def _tool_result(call_id, name="tool"):
    return _content(
        "function_result",
        call_id=call_id,
        name=name,
        output="ok",
        result="ok",
    )


def _finish(reason):
    return _update([], finish_reason=reason)


def _update(contents, finish_reason=None):
    update = MagicMock()
    update.contents = list(contents)
    update.finish_reason = finish_reason
    return update


def _stream(updates):
    async def _gen():
        for update in updates:
            yield update

    return _gen()


class _FakeStream:
    """Minimal ``ResponseStream`` stand-in exposing ``_final_result``."""

    def __init__(self, updates, final=None):
        self._updates = list(updates)
        self._final_result = final

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._updates:
            raise StopAsyncIteration
        return self._updates.pop(0)


def _final(*, input_tokens=None, output_tokens=0):
    final = MagicMock()
    final.messages = []
    final.finish_reason = "stop"
    if input_tokens is None:
        final.usage_details = None
    else:
        final.usage_details = {
            "input_token_count": input_tokens,
            "output_token_count": output_tokens,
        }
    return final


def _final_with_conversation():
    final = _final()
    final.messages = [
        MafMessage("user", ["Do the task."]),
        MafMessage("assistant", ["...reasoning only..."]),
    ]
    return final


async def _collect(streams, *, model=None, budget=None, token_counts=None):
    """Drive ``_run_agent_stream``; one stream per ``agent.run`` attempt."""
    agent = MagicMock()
    agent.run.side_effect = list(streams)
    counts = token_counts if token_counts is not None else {}
    events = []
    with patch("agent_framework.Agent", return_value=agent):
        async for event in _run_agent_stream(
            model=model or _model(),
            model_client=MagicMock(),
            system_prompt="test",
            tools=[],
            user_message="test",
            agent_name="test",
            session_id="s1",
            message_id="m1",
            token_counts=counts,
            budget=budget or RunBudget(max_steps=50),
        ):
            events.append(event)
    return events, counts, agent


def _events_of(events, name):
    return [e for e in events if isinstance(e, dict) and e.get("event") == name]


def _warning_messages(warning_mock):
    """Flatten a patched ``logger.warning`` call list into searchable text."""
    return [
        " ".join(str(arg) for arg in call.args)
        for call in warning_mock.call_args_list
    ]


def _has_warning(warning_mock, needle):
    return any(needle in message for message in _warning_messages(warning_mock))


def _event_data(event):
    return json.loads(event["data"])


def _counted_round(input_tokens, *, output=0, cache=0, absolute=True):
    """One model round: answer text, usage sample, finish chunk, tool result."""
    mode = "replace" if absolute else None
    return [
        _update([_text("working")]),
        _update([
            _usage(
                input_tokens,
                output_tokens=output,
                cache_read=cache,
                merge_mode=mode,
            )
        ]),
        _finish("tool_calls"),
        _update([_tool_result("c1", "tool_a")]),
    ]


# ---------------------------------------------------------------------------
# Cumulative snapshots (MAF >=1.22, the deployed family)
# ---------------------------------------------------------------------------


class TestCumulativeUsageSnapshots:
    async def _three_round_stream(self):
        updates = []
        updates += _counted_round(1000, output=5, cache=600)
        updates += _counted_round(2500, output=12, cache=1500)
        updates += [
            _update([_text("done")]),
            _update([
                _usage(
                    5000,
                    output_tokens=21,
                    cache_read=3000,
                    merge_mode="replace",
                )
            ]),
            _finish("stop"),
        ]
        return _stream(updates)

    @pytest.mark.asyncio
    async def test_turn_total_is_the_final_snapshot_not_the_sum(self):
        events, counts, _agent = await _collect([await self._three_round_stream()])

        assert _events_of(events, "error") == []
        # Cumulative samples 1000 -> 2500 -> 5000: the turn total is 5000, not
        # the triangular 1000 + 2500 + 5000 = 8500.
        assert counts["in"] == 5000
        assert counts["out"] == 21
        assert counts["cache_hit"] == 3000
        assert counts["cache_write"] == 0
        # The final request's prompt, not the turn total.
        assert counts["last_in"] == 2500
        metrics = counts["metrics"]
        assert metrics["cumulative_input_tokens"] == 5000
        assert metrics["last_input_tokens"] == 2500
        assert metrics["context_growth"] == 1500
        assert metrics["avg_input_tokens_per_step"] == 2500  # 5000 / 2 steps
        assert metrics["decode_tokens"] == 21
        assert metrics["provider_usage"] == {
            "input_token_count": 5000,
            "output_token_count": 21,
            "cache_read_input_token_count": 3000,
            "cache_write_input_token_count": 0,
        }
        assert metrics["uncached_input_tokens"] == 2000

    @pytest.mark.asyncio
    async def test_cumulative_total_matches_the_run_final_response(self):
        # The same stream shape, but with a real final response carrying MAF's
        # own aggregate for the run: under the fix they agree exactly.
        updates = []
        updates += _counted_round(1000, output=5, cache=600)
        updates += _counted_round(2500, output=12, cache=1500)
        updates += [
            _update([_text("done")]),
            _update([
                _usage(5000, output_tokens=21, cache_read=3000, merge_mode="replace")
            ]),
            _finish("stop"),
        ]
        stream = _FakeStream(updates, final=_final(input_tokens=5000, output_tokens=21))

        with patch.object(runner_mod.logger, "warning") as warning_mock:
            _events, counts, _agent = await _collect([stream])

        assert counts["in"] == 5000
        assert not _has_warning(warning_mock, "Usage reconciliation mismatch")

    @pytest.mark.asyncio
    async def test_final_mismatch_is_logged_not_applied(self):
        """The final response is a tripwire, not the authority.

        The streamed totals also cover retry attempts and the wrap-up call,
        which the final response never sees, so a material disagreement is
        reported but never used to overwrite what the provider charged.
        """
        updates = []
        updates += _counted_round(1000, absolute=False)
        updates += _counted_round(2500, absolute=False)
        updates += [
            _update([_text("done")]),
            _update([_usage(5000)]),
            _finish("stop"),
        ]
        stream = _FakeStream(updates, final=_final(input_tokens=5000))

        with patch.object(runner_mod.logger, "warning") as warning_mock:
            _events, counts, _agent = await _collect([stream])

        assert counts["in"] == 8500  # per-request sum kept
        assert _has_warning(warning_mock, "Usage reconciliation mismatch")
        messages = _warning_messages(warning_mock)
        mismatch = next(m for m in messages if "Usage reconciliation mismatch" in m)
        assert "8500" in mismatch and "5000" in mismatch

    @pytest.mark.asyncio
    async def test_correction_update_without_streamed_usage_counts_once(self):
        """MAF emits one cumulative correction when a turn never streamed usage."""
        updates = [
            _update([_text("working")]),
            _finish("tool_calls"),
            _update([_tool_result("c1", "tool_a")]),
            _update([_text("done")]),
            _finish("stop"),
            # Correction: cumulative for both rounds, emitted after round 2.
            _update([_usage(350, output_tokens=3, merge_mode="replace")]),
        ]

        _events, counts, _agent = await _collect([_stream(updates)])

        assert counts["in"] == 350
        assert counts["out"] == 3
        assert counts["last_in"] == 350
        assert counts["metrics"]["cumulative_input_tokens"] == 350


# ---------------------------------------------------------------------------
# Per-request samples (MAF <=1.21, Anthropic append mode)
# ---------------------------------------------------------------------------


class TestPerRequestUsageSamples:
    @pytest.mark.asyncio
    async def test_per_request_samples_are_summed(self):
        updates = []
        updates += _counted_round(1000, output=5, cache=600, absolute=False)
        updates += _counted_round(2500, output=12, cache=1500, absolute=False)
        updates += [
            _update([_text("done")]),
            _update([_usage(5000, output_tokens=21, cache_read=3000)]),
            _finish("stop"),
        ]

        _events, counts, _agent = await _collect([_stream(updates)])

        assert counts["in"] == 8500
        assert counts["out"] == 38
        assert counts["cache_hit"] == 5100
        assert counts["last_in"] == 5000
        metrics = counts["metrics"]
        assert metrics["cumulative_input_tokens"] == 8500
        assert metrics["context_growth"] == 4000
        assert metrics["avg_input_tokens_per_step"] == 4250  # 8500 / 2 steps

    @pytest.mark.asyncio
    async def test_anthropic_append_then_cumulative_snapshot(self):
        model = _model(provider="anthropic")
        updates = [
            # Round 1: Anthropic-style split increments (append mode).
            _update([_text("working")]),
            _update([
                _usage(1000, output_tokens=50, cache_read=600, merge_mode="append")
            ]),
            _finish("tool_calls"),
            _update([_tool_result("c1", "tool_a")]),
            # Round 2: MAF projects the cumulative raw buckets (replace).
            _update([_text("done")]),
            _update([
                _usage(
                    2500,
                    output_tokens=112,
                    cache_read=1500,
                    merge_mode="replace",
                )
            ]),
            _finish("stop"),
        ]

        _events, counts, _agent = await _collect([_stream(updates)], model=model)

        # Round 1 total = uncached 1000 + cache 600 = 1600; round 2 = 2500+1500.
        assert counts["in"] == 4000
        assert counts["out"] == 112
        assert counts["cache_hit"] == 1500
        assert counts["last_in"] == 2400  # 4000 - 1600
        assert counts["metrics"]["context_growth"] == 800


# ---------------------------------------------------------------------------
# Budgets and context pressure use the true cumulative counter
# ---------------------------------------------------------------------------


class TestBudgetAndPressure:
    @pytest.mark.asyncio
    async def test_input_budget_uses_the_true_cumulative_total(self):
        budget = RunBudget(
            max_steps=50,
            max_input_tokens=3000,
            max_input_tokens_source="skill",
        )
        updates = []
        updates += _counted_round(1000)
        updates += _counted_round(2500)
        updates += [
            _update([_text("third")]),
            _update([_usage(5000, merge_mode="replace")]),
            _finish("stop"),
        ]

        events, counts, _agent = await _collect(
            [_stream(updates)], budget=budget
        )

        warnings = _events_of(events, "budget_warning")
        assert len(warnings) == 1
        assert _event_data(warnings[0])["consumed"] == 2500

        exceeded = _events_of(events, "budget_exceeded")
        assert len(exceeded) == 1
        data = _event_data(exceeded[0])
        assert data["kind"] == "input_tokens"
        # The triangular total would have stopped at round 2 with 3500.
        assert data["consumed"] == 5000
        assert counts["in"] == 5000
        assert counts["budget_kind"] == "input_tokens"
        assert counts["metrics"]["stop_reason"] == "input_budget"

    @pytest.mark.asyncio
    async def test_context_pressure_does_not_fire_on_the_triangular_sum(
        self, monkeypatch
    ):
        monkeypatch.setattr(
            runner_mod.settings, "AGENT_CONTEXT_PRESSURE_MULTIPLIER", 0.1
        )
        model = _model(context_length=22_000)  # threshold = 2200
        updates = [
            _update([_text("a")]),
            _update([_usage(1000, merge_mode="replace")]),
            _finish("stop"),
            _update([_text("b")]),
            _update([_usage(1500, merge_mode="replace")]),
            _finish("stop"),
            _update([_text("c")]),
            _update([_usage(2000, merge_mode="replace")]),
            _finish("stop"),
        ]

        events, counts, _agent = await _collect(
            [_stream(updates)], model=model
        )

        assert _events_of(events, "context_pressure") == []
        assert counts["metrics"]["context_pressure"] is False
        assert counts["metrics"]["cumulative_input_tokens"] == 2000

    @pytest.mark.asyncio
    async def test_pressure_evidence_stays_consistent(self, monkeypatch):
        """#672 invariant: cumulative >= the counter value when pressure fired."""
        monkeypatch.setattr(
            runner_mod.settings, "AGENT_CONTEXT_PRESSURE_MULTIPLIER", 0.1
        )
        model = _model(context_length=22_000)  # threshold = 2200
        updates = [
            _update([_text("a")]),
            _update([_usage(1000, merge_mode="replace")]),
            _finish("stop"),
            _update([_text("b")]),
            _update([_usage(3000, merge_mode="replace")]),
            _finish("stop"),
            _update([_text("c")]),
            _update([_usage(5000, merge_mode="replace")]),
            _finish("stop"),
        ]

        events, counts, _agent = await _collect(
            [_stream(updates)], model=model
        )

        pressure = _events_of(events, "context_pressure")
        assert len(pressure) == 1
        assert _event_data(pressure[0])["input_tokens"] == 3000
        metrics = counts["metrics"]
        assert metrics["context_pressure"] is True
        assert metrics["context_pressure_at_input_tokens"] == 3000
        assert metrics["cumulative_input_tokens"] == 5000
        assert (
            metrics["cumulative_input_tokens"]
            >= metrics["context_pressure_at_input_tokens"]
        )


# ---------------------------------------------------------------------------
# Retries: a fresh agent.run restarts MAF's cumulative series
# ---------------------------------------------------------------------------


class TestAttemptAccounting:
    @pytest.mark.asyncio
    async def test_retry_attempt_restarts_the_cumulative_series(self):
        first = _FakeStream(
            [
                _update([_reasoning("thinking only")]),
                _update([_usage(1000, merge_mode="replace")]),
                _finish("length"),
            ],
            final=_final_with_conversation(),
        )
        second = _stream(
            [
                _update([_text("working")]),
                _update([_usage(500, merge_mode="replace")]),
                _finish("tool_calls"),
                _update([_tool_result("c1", "tool_a")]),
                _update([_text("done")]),
                _update([_usage(1200, merge_mode="replace")]),
                _finish("stop"),
            ]
        )

        _events, counts, agent = await _collect([first, second])

        assert agent.run.call_count == 2
        # Attempt 1 billed 1000; attempt 2's cumulative series restarts at 500
        # and reaches 1200, i.e. 500 + 700 more.
        assert counts["in"] == 2200
        assert counts["metrics"]["attempts"] == 2
        assert counts["metrics"]["reasoning_only_retried"] is True
