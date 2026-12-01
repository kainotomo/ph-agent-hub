# =============================================================================
# PH Agent Hub — Session usage aggregation tests
# =============================================================================
# Pure fold tests for ``_aggregate_session_usage``: they cover the live
# overlay, the persisted-message race guard, legacy timing fallbacks, and the
# disjoint token buckets without needing a database.
# =============================================================================

import time

import pytest

from src.api.chat import _aggregate_session_usage


def _message(
    *,
    message_id: str,
    sender: str = "assistant",
    tokens_in: int = 0,
    tokens_out: int = 0,
    metrics: dict | None = None,
    is_deleted: bool = False,
):
    content = []
    if metrics is not None:
        content.append({"type": "metrics", **metrics})
    return {
        "id": message_id,
        "sender": sender,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "content": content,
        "is_deleted": is_deleted,
    }


@pytest.mark.unit
class TestAggregateSessionUsage:
    def test_user_messages_without_an_assistant_are_not_turns(self):
        result = _aggregate_session_usage(
            [_message(message_id="u1", sender="user")],
            None,
        )

        assert result["turns"] == 0
        assert result["steps"] == 0

    def test_v2_round_metrics(self):
        result = _aggregate_session_usage(
            [
                _message(message_id="u1", sender="user"),
                _message(
                    message_id="a1",
                    tokens_in=1000,
                    tokens_out=600,
                    metrics={
                        "steps": 3,
                        "rounds": 4,
                        "tool_calls": 3,
                        "tool_ms": 4000,
                        "model_llm_ms": 12000,
                        "model_ttft_ms": 900,
                        "model_ttft_steps": 3,
                        "decode_ms": 3000,
                        "decode_tokens": 600,
                        "timing_model": "round",
                        "cache_hit_tokens": 500,
                        "cache_write_tokens": 100,
                    },
                ),
            ],
            None,
        )

        assert result["turns"] == 1
        assert result["steps"] == 4
        assert result["tool_steps"] == 3
        assert result["llm_time_ms"] == 12000
        assert result["avg_ttft_ms"] == 300
        assert result["tps"] == 200.0
        assert result["cache_hit_percent"] == 50.0
        assert result["uncached_input_tokens"] == 400
        assert result["cache_write_tokens"] == 100
        assert result["timing_model"] == "round"

    def test_live_overlay_adds_the_in_flight_turn(self):
        now = time.time()
        result = _aggregate_session_usage(
            [
                _message(message_id="a1", tokens_in=100, tokens_out=10, metrics={"rounds": 1}),
            ],
            {
                "message_id": "live-1",
                "updated_at": now,
                "turns": 1,
                "steps": 2,
                "tool_steps": 1,
                "tool_calls": 1,
                "tokens_in": 200,
                "tokens_out": 20,
                "cached_input_tokens": 50,
                "cache_write_tokens": 0,
                "llm_ms": 3000,
                "tool_ms": 1000,
                "ttft_ms": 300,
                "ttft_steps": 2,
                "decode_ms": 1000,
                "decode_tokens": 20,
            },
        )

        assert result["turns"] == 2
        assert result["steps"] == 3
        assert result["tokens_in"] == 300
        assert result["tokens_out"] == 30
        assert result["llm_time_ms"] == 3000
        assert result["tool_time_ms"] == 1000
        assert result["avg_ttft_ms"] == 150
        assert result["tps"] == 20.0
        assert result["timing_model"] == "round"

    def test_live_overlay_is_ignored_once_the_message_is_persisted(self):
        result = _aggregate_session_usage(
            [_message(message_id="a1", tokens_in=100, metrics={"rounds": 1})],
            {
                "message_id": "a1",
                "updated_at": time.time(),
                "turns": 1,
                "tokens_in": 999,
                "steps": 9,
            },
        )

        assert result["turns"] == 1
        assert result["steps"] == 1
        assert result["tokens_in"] == 100

    def test_stale_live_overlay_is_ignored(self):
        result = _aggregate_session_usage(
            [_message(message_id="a1", tokens_in=100, metrics={"rounds": 1})],
            {
                "message_id": "live-1",
                "updated_at": time.time() - 3600,
                "turns": 1,
                "tokens_in": 999,
            },
        )

        assert result["turns"] == 1
        assert result["tokens_in"] == 100

    def test_legacy_timing_keeps_llm_but_not_ttft_or_tps(self):
        result = _aggregate_session_usage(
            [
                _message(
                    message_id="a1",
                    tokens_in=100,
                    tokens_out=20,
                    metrics={
                        "llm_ms": 5000,
                        "tool_ms": 1000,
                        "ttft_ms": 250,
                        "steps": 2,
                    },
                )
            ],
            None,
        )

        assert result["llm_time_ms"] == 5000
        assert result["avg_ttft_ms"] is None
        assert result["tps"] is None
        assert result["timing_model"] == "turn"
        assert result["steps"] == 2

    def test_workflow_timing_is_not_mixed_into_ttft_or_tps(self):
        result = _aggregate_session_usage(
            [
                _message(
                    message_id="a1",
                    tokens_in=100,
                    metrics={
                        "llm_ms": 7000,
                        "timing_model": "workflow_executor",
                        "rounds": 3,
                    },
                )
            ],
            None,
        )

        assert result["llm_time_ms"] == 7000
        assert result["avg_ttft_ms"] is None
        assert result["tps"] is None
        assert result["steps"] == 3
        assert result["timing_model"] == "workflow_executor"

    def test_no_cache_data_reports_null_percent(self):
        result = _aggregate_session_usage(
            [_message(message_id="a1", tokens_in=100, metrics={"rounds": 1})],
            None,
        )

        assert result["cache_hit_percent"] is None
        assert result["uncached_input_tokens"] == 100

    def test_mixed_sources_are_labelled(self):
        result = _aggregate_session_usage(
            [
                _message(
                    message_id="a1",
                    tokens_in=100,
                    metrics={"model_llm_ms": 1000, "model_ttft_steps": 1, "timing_model": "round"},
                ),
                _message(
                    message_id="a2",
                    tokens_in=100,
                    metrics={"llm_ms": 1000, "timing_model": "turn"},
                ),
            ],
            None,
        )

        assert result["timing_model"] == "mixed"
        assert result["llm_time_ms"] == 2000
