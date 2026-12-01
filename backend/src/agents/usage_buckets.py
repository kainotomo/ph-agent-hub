# =============================================================================
# PH Agent Hub — Provider-normalized token usage buckets
# =============================================================================
# Providers disagree about what ``input_token_count`` contains.  OpenAI and
# DeepSeek report the whole prompt there, with cache reads as a subset; Anthropic
# reports only the uncached input and puts cache reads/writes in separate fields
# whose keys are provider-qualified by MAF.  The session statistics endpoint and
# the stored ``metrics`` part need one vocabulary, so every usage sample is
# normalized here before it is accumulated or persisted.
#
# This module is deliberately pure: no DB, Redis, logging, or network imports.
# =============================================================================

from typing import Any, Mapping


#: Cache-read keys in priority order.  The first positive value wins.
CACHE_READ_KEYS: tuple[str, ...] = (
    "cache_read_input_token_count",
    "cache_read_input_tokens",
    "anthropic.cache_read_input_tokens",
    "prompt/cached_tokens",
    "openai.cached_input_tokens",
    "cached_tokens",
)

#: Cache-write keys in priority order.  The first positive value wins.
CACHE_WRITE_KEYS: tuple[str, ...] = (
    "cache_creation_input_token_count",
    "cache_write_input_token_count",
    "anthropic.cache_creation_input_tokens",
)

#: Anthropic-qualified keys identify the provider even when the caller cannot
#: pass one (the workflow helper only sees the final response object).
_ANTHROPIC_MARKERS = (
    "anthropic.cache_read_input_tokens",
    "anthropic.cache_creation_input_tokens",
)


def _as_int(value: Any) -> int:
    """Coerce a provider token count to a non-negative int.

    Bools are rejected (``int(True)`` would fabricate one token), as are
    negative, non-finite, and non-numeric values.
    """
    if isinstance(value, bool):
        return 0
    try:
        int_value = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, int_value)


def _first_positive(usage: Mapping[str, Any], keys: tuple[str, ...]) -> int:
    """Return the first positive value among *keys*, else 0."""
    for key in keys:
        value = _as_int(usage.get(key))
        if value > 0:
            return value
    return 0


def _nested_cached_tokens(usage: Mapping[str, Any]) -> int:
    """Read ``prompt_tokens_details.cached_tokens`` when present."""
    details = usage.get("prompt_tokens_details")
    if isinstance(details, Mapping):
        return _as_int(details.get("cached_tokens"))
    return 0


def _is_anthropic_style(usage: Mapping[str, Any], provider: str | None) -> bool:
    """Whether ``input_token_count`` excludes cache traffic for this sample."""
    if (provider or "").strip().lower() == "anthropic":
        return True
    return any(marker in usage for marker in _ANTHROPIC_MARKERS)


def usage_buckets(
    usage: Any,
    *,
    provider: str | None = None,
) -> dict[str, int] | None:
    """Normalize one provider usage sample into disjoint token buckets.

    Args:
        usage: A MAF/provider ``usage_details`` mapping.
        provider: The model provider, when known.  Anthropic's payloads are
            detected from their qualified keys even when this is omitted.

    Returns:
        ``{"total_input", "output", "cache_read", "cache_write",
        "uncached_input"}`` as non-negative ints, or ``None`` when *usage* is
        not a mapping.

    The returned input buckets are disjoint and always sum to
    ``total_input``; ``uncached_input`` is therefore the amount a caller may
    price at the plain input rate.
    """
    if not isinstance(usage, Mapping):
        return None

    input_tokens = _as_int(usage.get("input_token_count"))
    output_tokens = _as_int(usage.get("output_token_count"))
    cache_read = _first_positive(usage, CACHE_READ_KEYS)
    if cache_read == 0:
        cache_read = _nested_cached_tokens(usage)
    cache_write = _first_positive(usage, CACHE_WRITE_KEYS)

    if _is_anthropic_style(usage, provider):
        # Anthropic's input_token_count is the uncached portion only.
        total_input = input_tokens + cache_read + cache_write
    else:
        # OpenAI-compatible: input_token_count already covers cache reads.
        total_input = input_tokens

    uncached_input = max(0, total_input - cache_read - cache_write)
    return {
        "total_input": total_input,
        "output": output_tokens,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "uncached_input": uncached_input,
    }
