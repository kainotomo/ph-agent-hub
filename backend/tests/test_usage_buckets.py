# =============================================================================
# PH Agent Hub — Provider-normalized usage bucket tests
# =============================================================================

import pytest

from src.agents.usage_buckets import usage_buckets


def _assert_buckets(
    usage,
    *,
    provider=None,
    total_input,
    output,
    cache_read,
    cache_write,
    uncached_input,
):
    buckets = usage_buckets(usage, provider=provider)
    assert buckets is not None
    assert buckets == {
        "total_input": total_input,
        "output": output,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "uncached_input": uncached_input,
    }


@pytest.mark.unit
class TestUsageBuckets:
    def test_openai_chat_completions_cached_tokens_are_a_subset(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 50,
                "prompt/cached_tokens": 20,
            },
            total_input=100,
            output=50,
            cache_read=20,
            cache_write=0,
            uncached_input=80,
        )

    def test_openai_responses_cached_input_tokens(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 50,
                "openai.cached_input_tokens": 30,
            },
            total_input=100,
            output=50,
            cache_read=30,
            cache_write=0,
            uncached_input=70,
        )

    def test_anthropic_input_excludes_cache_traffic(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 50,
                "anthropic.cache_read_input_tokens": 20,
                "anthropic.cache_creation_input_tokens": 10,
            },
            provider="anthropic",
            total_input=130,
            output=50,
            cache_read=20,
            cache_write=10,
            uncached_input=100,
        )

    def test_anthropic_keys_are_inferred_without_provider(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 50,
                "anthropic.cache_read_input_tokens": 20,
                "anthropic.cache_creation_input_tokens": 10,
            },
            total_input=130,
            output=50,
            cache_read=20,
            cache_write=10,
            uncached_input=100,
        )

    def test_maf_standard_cache_read_key(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 5,
                "cache_read_input_token_count": 15,
            },
            total_input=100,
            output=5,
            cache_read=15,
            cache_write=0,
            uncached_input=85,
        )

    def test_nested_prompt_tokens_details(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 5,
                "prompt_tokens_details": {"cached_tokens": 25},
            },
            total_input=100,
            output=5,
            cache_read=25,
            cache_write=0,
            uncached_input=75,
        )

    @pytest.mark.parametrize("usage", [None, "x", [], 42])
    def test_non_mapping_returns_none(self, usage):
        assert usage_buckets(usage) is None

    def test_invalid_and_negative_values_are_zero(self):
        _assert_buckets(
            {
                "input_token_count": -5,
                "output_token_count": "bad",
                "prompt/cached_tokens": True,
            },
            total_input=0,
            output=0,
            cache_read=0,
            cache_write=0,
            uncached_input=0,
        )

    def test_full_cache_hit(self):
        _assert_buckets(
            {
                "input_token_count": 100,
                "output_token_count": 10,
                "prompt/cached_tokens": 100,
            },
            total_input=100,
            output=10,
            cache_read=100,
            cache_write=0,
            uncached_input=0,
        )

    def test_non_anthropic_cache_write_does_not_inflate_input(self):
        # No supported non-Anthropic provider reports a distinct cache-write
        # bucket; treat one defensively rather than inventing input tokens.
        _assert_buckets(
            {
                "input_token_count": 0,
                "output_token_count": 0,
                "cache_creation_input_token_count": 10,
            },
            total_input=0,
            output=0,
            cache_read=0,
            cache_write=10,
            uncached_input=0,
        )

    def test_anthropic_zero_input_with_cache_only(self):
        _assert_buckets(
            {
                "input_token_count": 0,
                "output_token_count": 7,
                "anthropic.cache_read_input_tokens": 40,
            },
            total_input=40,
            output=7,
            cache_read=40,
            cache_write=0,
            uncached_input=0,
        )
