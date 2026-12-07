# =============================================================================
# PH Agent Hub — Context budget tests (Issue #681)
# =============================================================================
# Pure unit tests for the conservative token estimator and the prompt budget
# arithmetic that replaced the ``chars / 4`` deadlock in Issue #681.
# =============================================================================

import re
from types import SimpleNamespace

import pytest

from src.agents.context_budget import (
    MIN_HISTORY_BUDGET_TOKENS,
    Batch,
    PromptBudget,
    clip_text_to_tokens,
    compaction_token_budget,
    estimate_tokens_conservative,
    is_context_length_error,
    plan_batches,
    prompt_budget_for,
)

pytestmark = [pytest.mark.unit]

MARKER_RE = re.compile(r"\[\.\.\. [\d,]+ of [\d,]+ characters omitted \.\.\.\]")


# ---------------------------------------------------------------------------
# Estimator — an upper bound, never a midpoint
# ---------------------------------------------------------------------------


class TestEstimateTokensConservative:
    def test_empty_and_none_are_zero(self):
        assert estimate_tokens_conservative(None) == 0
        assert estimate_tokens_conservative("") == 0

    def test_single_char_is_at_least_one(self):
        assert estimate_tokens_conservative("a") >= 1
        assert estimate_tokens_conservative("α") >= 1

    def test_ascii_letters_are_four_per_token(self):
        assert estimate_tokens_conservative("abcd") == 1
        assert estimate_tokens_conservative("a" * 400) == 100

    def test_ascii_digits_are_one_per_token(self):
        assert estimate_tokens_conservative("1234") == 4
        assert estimate_tokens_conservative("9876543210") == 10

    def test_ascii_punctuation_is_one_per_token(self):
        assert estimate_tokens_conservative("{}[]") == 4
        assert estimate_tokens_conservative('{"a":1}') == 7

    def test_ascii_whitespace_is_two_per_token(self):
        assert estimate_tokens_conservative("    ") == 2

    def test_dense_json_is_not_undercounted(self):
        # The incident's tool output was dense JSON; ``[1,2,3]`` tokenizes to
        # roughly one token per character, so the estimate must reach that.
        text = "[1,2,3]"
        assert estimate_tokens_conservative(text) == len(text)

    def test_greek_is_one_token_per_character(self):
        text = "Η γρήγορη καφέ αλεπού"
        non_ascii = sum(1 for ch in text if not ch.isascii())
        assert estimate_tokens_conservative(text) >= non_ascii

    def test_wide_characters_are_two_tokens_per_character(self):
        assert estimate_tokens_conservative("漢字") == 4
        assert estimate_tokens_conservative("한국") == 4

    def test_english_prose_is_an_upper_bound_of_chars_over_four(self):
        text = (
            "The quick brown fox jumps over the lazy dog. "
            "Pack my box with five dozen liquor jugs!"
        )
        # Real English is ~4 chars/token; the estimate is deliberately at or
        # above that bound.
        assert estimate_tokens_conservative(text) >= len(text) / 4

    def test_estimate_is_monotonic(self):
        base = "The quick brown fox"
        assert estimate_tokens_conservative(base) <= estimate_tokens_conservative(
            base + " jumps"
        )
        assert estimate_tokens_conservative(base) <= estimate_tokens_conservative(
            base + " 漢字"
        )

    def test_incident_fixture_is_not_undercounted(self):
        """Reproduce the reported history: 2.4M chars of Greek + JSON.

        The real request was 1,049,821 tokens against a declared 1,000,000
        window.  The estimate must be at least that large, otherwise the
        trigger would once again fire after the prompt is already over the
        provider's hard limit.
        """
        greek_sentence = "Η γρήγορη καφέ αλεπού πηδάει πάνω από τον τεμπέλη σκύλο. "
        json_block = '{"ticker":"BAC","price":123.45,"note":"Η τιμή ανέβηκε"}'
        # ~1.2M characters of each, matching the reported 2.4M-char replay.
        fixture = greek_sentence * (1_200_000 // len(greek_sentence)) + (
            json_block * (1_200_000 // len(json_block))
        )
        assert 2_000_000 < len(fixture) < 3_000_000

        assert estimate_tokens_conservative(fixture) >= 1_049_821


# ---------------------------------------------------------------------------
# Prompt budget arithmetic
# ---------------------------------------------------------------------------


class TestCompactionBudget:
    def test_mirrors_the_runner_budget(self):
        assert compaction_token_budget(1_000_000, 150_000) == 150_000
        assert compaction_token_budget(128_000, 150_000) == 89_600
        assert compaction_token_budget(1_000_000, 0) == 700_000
        assert compaction_token_budget(0, 0) == 32_000


class TestPromptBudget:
    def test_one_million_window(self):
        budget = prompt_budget_for(
            SimpleNamespace(context_length=1_000_000, max_tokens=8192),
            compaction_ceiling=150_000,
        )
        assert isinstance(budget, PromptBudget)
        assert budget.window == 1_000_000
        assert budget.output_reserve == 8192
        assert budget.hard_input_limit == 991_808
        assert budget.summarize_at == 743_856
        assert budget.summary_text_budget == 396_723
        assert budget.fallback_history_budget == 150_000

        assert budget.history_budget(0) == 743_856
        assert budget.history_budget(200_000) == 543_856
        # Avoid a negative "history" when overhead alone is over the trigger.
        assert budget.history_budget(10_000_000) == MIN_HISTORY_BUDGET_TOKENS

    def test_128k_window(self):
        budget = prompt_budget_for(
            SimpleNamespace(context_length=128_000, max_tokens=4096),
            compaction_ceiling=150_000,
        )
        assert budget.hard_input_limit == 123_904
        assert budget.summarize_at == 92_928
        assert budget.fallback_history_budget == 89_600

    def test_unknown_window_returns_none(self):
        assert prompt_budget_for(
            SimpleNamespace(context_length=None, max_tokens=None)
        ) is None
        assert prompt_budget_for(
            SimpleNamespace(context_length=0, max_tokens=4096)
        ) is None
        assert prompt_budget_for(
            SimpleNamespace(context_length=True, max_tokens=4096)
        ) is None

    def test_tiny_window_keeps_usable_floors(self):
        budget = prompt_budget_for(
            SimpleNamespace(context_length=8000, max_tokens=16000)
        )
        assert budget is not None
        assert budget.hard_input_limit >= 4000
        assert budget.summary_text_budget >= 1024

    def test_summary_ratio_is_clamped(self):
        budget = prompt_budget_for(
            SimpleNamespace(context_length=1_000_000, max_tokens=8192),
            summary_input_ratio=5.0,
        )
        assert budget.summary_text_budget <= int(budget.hard_input_limit * 0.90)

    def test_as_dict_is_plain_json_values(self):
        budget = prompt_budget_for(
            SimpleNamespace(context_length=1_000_000, max_tokens=8192)
        )
        data = budget.as_dict()
        assert data["window_tokens"] == 1_000_000
        assert data["prompt_budget_tokens"] == 991_808
        assert all(isinstance(v, int) for v in data.values())


# ---------------------------------------------------------------------------
# Clipping
# ---------------------------------------------------------------------------


class TestClipTextToTokens:
    def test_short_text_is_unchanged(self):
        assert clip_text_to_tokens("hello", 100) == "hello"

    def test_long_text_keeps_head_tail_and_marker_within_budget(self):
        text = "H" * 5000 + "T" * 5000
        clipped = clip_text_to_tokens(text, 400)

        assert estimate_tokens_conservative(clipped) <= 400
        assert MARKER_RE.search(clipped)
        assert clipped.startswith("H")
        assert clipped.endswith("T")
        assert len(clipped) < len(text)

    def test_tiny_budget_returns_a_bounded_prefix(self):
        clipped = clip_text_to_tokens("A" * 1000, 8)
        assert clipped
        assert estimate_tokens_conservative(clipped) <= 8
        assert MARKER_RE.search(clipped) is None

    def test_budget_64_still_carries_the_marker(self):
        clipped = clip_text_to_tokens("A" * 10_000, 64)
        assert MARKER_RE.search(clipped)
        assert estimate_tokens_conservative(clipped) <= 64


# ---------------------------------------------------------------------------
# Batch planning
# ---------------------------------------------------------------------------


class TestPlanBatches:
    def test_small_blocks_fit_one_batch(self):
        batches, total = plan_batches(["a", "b", "c"], 1000, 0)
        assert total == 1
        assert len(batches) == 1
        assert batches[0].indices == (0, 1, 2)
        assert batches[0].blocks == ("a", "b", "c")

    def test_cap_limits_processed_batches_but_not_the_plan(self):
        blocks = ["A" * 200 for _ in range(5)]  # 50 tokens each
        batches, total = plan_batches(blocks, 60, max_batches=2)
        assert total == 5
        assert len(batches) == 2
        assert batches[0].indices == (0,)
        assert batches[1].indices == (1,)

    def test_oversized_block_is_clipped_and_alone(self):
        # The first block cannot fit, so it is clipped into its own batch; the
        # second block is large enough that the two cannot share a batch.
        blocks = ["B" * 100_000, "C" * 3000]
        batches, total = plan_batches(blocks, 200, max_batches=0)
        assert total == 2
        assert batches[0].indices == (0,)
        assert estimate_tokens_conservative(batches[0].blocks[0]) <= 200
        assert batches[1].indices == (1,)

    def test_empty_blocks(self):
        assert plan_batches([], 100, 4) == ([], 0)

    def test_returns_batch_objects(self):
        batches, _ = plan_batches(["x"], 100, 1)
        assert isinstance(batches[0], Batch)


# ---------------------------------------------------------------------------
# Provider context-length rejection classifier
# ---------------------------------------------------------------------------


class TestIsContextLengthError:
    def test_the_incident_message_is_recognized(self):
        message = (
            "Error code: 400 - {'error': {'message': 'This model's maximum "
            "context length is 1048576 tokens. However, you requested "
            "1,470,392 tokens ...', 'type': 'invalid_request_error'}}"
        )
        assert is_context_length_error(message) is True

    def test_openai_style_code(self):
        assert is_context_length_error("context_length_exceeded") is True

    def test_anthropic_style_message(self):
        assert is_context_length_error(
            RuntimeError("prompt is too long: 210000 tokens > 200000 maximum")
        ) is True

    def test_unrelated_errors_are_not_misclassified(self):
        assert is_context_length_error("model_timeout") is False
        assert is_context_length_error(ValueError("boom")) is False
        assert is_context_length_error("") is False
