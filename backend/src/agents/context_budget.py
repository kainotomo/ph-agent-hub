# =============================================================================
# PH Agent Hub — Context budget (Issue #681)
# =============================================================================
# The auto-summarization deadlock in Issue #681 had one root cause: every
# context decision was made with ``len(text) / 4``, which undercounts mixed
# content by ~1.7x (Greek text is ~2.3 characters per token and dense JSON tool
# output is ~2.5).  The app therefore triggered summarization only after the
# real prompt was already past the provider's hard limit, and sized the
# summary request from the same estimate.
#
# This module is the single place where token *bounds* are computed.  It is
# deliberately pure: no settings, DB, Redis, logging or network imports, so it
# can be unit-tested and reasoned about in isolation.
#
# Two design rules:
#
#   1. ``estimate_tokens_conservative`` must be an **upper bound** for the
#      tokenizers this platform talks to (OpenAI/DeepSeek/Anthropic/...), not a
#      best guess.  A bound that is 30 % generous only costs some context
#      headroom; a bound that is 30 % short re-creates Issue #681.
#   2. The numbers are derived from the declared model window, never from a
#      character budget.  Documented ratios describe what the budget *means*.
# =============================================================================

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CONTEXT_LENGTH_ERROR_MARKERS",
    "DEFAULT_OUTPUT_RESERVE_TOKENS",
    "MIN_HISTORY_BUDGET_TOKENS",
    "MIN_SUMMARY_BUDGET_TOKENS",
    "SUMMARIZE_THRESHOLD",
    "Batch",
    "PromptBudget",
    "clip_text_to_tokens",
    "compaction_token_budget",
    "estimate_tokens_conservative",
    "is_context_length_error",
    "plan_batches",
    "prompt_budget_for",
]

#: Fraction of the usable input window at which auto-summarization triggers.
#: The chat UI mirrors this number (ContextIndicator "critical" band at 75 %),
#: so it stays a module constant rather than a per-tenant setting.
SUMMARIZE_THRESHOLD = 0.75

#: Default response reservation when a model does not declare ``max_tokens``.
DEFAULT_OUTPUT_RESERVE_TOKENS = 4096

#: Floor for the replayed-history budget.
MIN_HISTORY_BUDGET_TOKENS = 2048

#: Floor for the text handed to one summarization call.
MIN_SUMMARY_BUDGET_TOKENS = 1024

#: Characters-per-token rates used by the conservative estimator.  Letters are
#: the only class a word-level tokenizer merges aggressively; digits and
#: punctuation are counted at one token per character because dense JSON and
#: numeric payloads (``123.45`` / ``{"a":1``) split at roughly that rate.
_LETTERS_PER_TOKEN = 4.0
_DIGITS_PER_TOKEN = 1.0
_PUNCT_PER_TOKEN = 1.0
_WHITESPACE_PER_TOKEN = 0.5  # one token per two whitespace characters
_NON_ASCII_TOKENS_PER_CHAR = 1.0
_WIDE_TOKENS_PER_CHAR = 2.0

#: Substrings of a provider rejection that mean "the prompt exceeded the hard
#: limit".  Pinned by tests to the incident's exact 400 wording (Issue #681).
CONTEXT_LENGTH_ERROR_MARKERS: tuple[str, ...] = (
    "maximum context length",
    "context_length_exceeded",
    "context length exceeded",
    "prompt is too long",
    "input is too long",
    "reduce the length of the messages",
)


def _is_wide_non_ascii(ch: str) -> bool:
    """True for non-ASCII characters a tokenizer usually spends 2+ tokens on."""
    return unicodedata.east_asian_width(ch) in ("W", "F")


def estimate_tokens_conservative(text: str | None) -> int:
    """Return an upper-bound token estimate for *text*.

    Rates (see the module docstring for why the bound is deliberately loose):

    * ASCII letters — 1 token per 4 characters
    * ASCII digits — 1 token per character
    * ASCII punctuation/control — 1 token per character
    * ASCII whitespace — 1 token per 2 characters
    * East-Asian wide/fullwidth characters — 2 tokens per character
    * any other non-ASCII character — 1 token per character

    Returns ``0`` for ``None``/empty and at least ``1`` for any non-empty
    string.  Fractional contributions are summed before ``ceil`` so a long
    letter run cannot truncate its way below the real token count.
    """
    if not text:
        return 0

    letters = 0
    digits = 0
    punctuation = 0
    whitespace = 0
    non_ascii = 0
    wide = 0

    for ch in text:
        if ch.isascii():
            if "a" <= ch.lower() <= "z":
                letters += 1
            elif "0" <= ch <= "9":
                digits += 1
            elif ch.isspace():
                whitespace += 1
            else:
                punctuation += 1
        else:
            non_ascii += 1
            if _is_wide_non_ascii(ch):
                wide += 1

    tokens = (
        letters / _LETTERS_PER_TOKEN
        + digits * _DIGITS_PER_TOKEN
        + punctuation * _PUNCT_PER_TOKEN
        + whitespace * _WHITESPACE_PER_TOKEN
        + non_ascii * _NON_ASCII_TOKENS_PER_CHAR
        + wide * (_WIDE_TOKENS_PER_CHAR - _NON_ASCII_TOKENS_PER_CHAR)
    )
    return max(1, math.ceil(tokens))


def compaction_token_budget(window: int, ceiling: int = 0) -> int:
    """Return the mid-run compaction budget for a model window.

    This mirrors ``_build_compaction_strategy`` in ``runner.py`` (70 % of the
    window, 32K floor, absolute ``COMPACTION_TOKEN_CEILING``).  It is used both
    there and as the fallback history budget when summarization cannot run.
    """
    if window <= 0:
        return 32_000
    budget = max(32_000, int(window * 0.7))
    if ceiling > 0:
        return min(budget, ceiling)
    return budget


@dataclass(frozen=True)
class PromptBudget:
    """Token bounds derived from one model's declared context window.

    ``hard_input_limit`` reserves the response budget, so a prompt at or below
    it can never exceed the declared window even before the provider's own
    limit is considered.  ``summarize_at`` is the trigger, and
    ``history_budget`` is what remains for replayed history at that trigger.
    """

    window: int
    output_reserve: int
    hard_input_limit: int
    summarize_at: int
    summary_text_budget: int
    fallback_history_budget: int

    def history_budget(self, overhead_tokens: int) -> int:
        """History budget once system prompt, tools and the user message fit.

        The history is only truncated when summarization is attempted or the
        window is unknown; in the normal path the trigger fires first.
        """
        remaining = self.summarize_at - max(0, int(overhead_tokens or 0))
        return max(MIN_HISTORY_BUDGET_TOKENS, remaining)

    def as_dict(self) -> dict[str, Any]:
        """Plain-value form for the persisted ``context_plan`` metrics."""
        return {
            "window_tokens": self.window,
            "output_reserve_tokens": self.output_reserve,
            "prompt_budget_tokens": self.hard_input_limit,
            "summarize_at_tokens": self.summarize_at,
            "summary_text_budget_tokens": self.summary_text_budget,
            "fallback_history_budget_tokens": self.fallback_history_budget,
        }


def prompt_budget_for(
    model: Any,
    *,
    summary_input_ratio: float = 0.40,
    compaction_ceiling: int = 0,
) -> PromptBudget | None:
    """Build a :class:`PromptBudget` for *model*, or ``None`` if unknown.

    ``None`` means the model does not declare a usable ``context_length``; in
    that case the caller keeps the legacy behaviour (no auto-summarization, a
    fixed fallback history budget).

    ``summary_input_ratio`` is clamped defensively: a chunk of the prompt must
    stay far below the window even when the estimate is loose, and the summary
    output plus the prompt template need some room.
    """
    window = getattr(model, "context_length", None)
    if isinstance(window, bool) or not isinstance(window, (int, float)):
        return None
    window = int(window or 0)
    if window <= 0:
        return None

    ratio = float(summary_input_ratio)
    ratio = min(0.90, max(0.05, ratio))

    max_tokens = getattr(model, "max_tokens", 0)
    try:
        declared_reserve = int(max_tokens or 0)
    except (TypeError, ValueError):
        declared_reserve = 0
    output_reserve = max(
        1024,
        min(
            declared_reserve or DEFAULT_OUTPUT_RESERVE_TOKENS,
            window // 4,
        ),
    )
    hard_input_limit = max(window // 2, window - output_reserve)
    summarize_at = int(hard_input_limit * SUMMARIZE_THRESHOLD)
    summary_text_budget = max(
        MIN_SUMMARY_BUDGET_TOKENS,
        min(
            int(hard_input_limit * ratio),
            hard_input_limit - DEFAULT_OUTPUT_RESERVE_TOKENS,
        ),
    )
    fallback_history_budget = min(
        summarize_at, compaction_token_budget(window, compaction_ceiling)
    )
    return PromptBudget(
        window=window,
        output_reserve=output_reserve,
        hard_input_limit=hard_input_limit,
        summarize_at=summarize_at,
        summary_text_budget=summary_text_budget,
        fallback_history_budget=fallback_history_budget,
    )


@dataclass(frozen=True)
class Batch:
    """One summary request: source block indices plus the text to send."""

    indices: tuple[int, ...]
    blocks: tuple[str, ...]


def _longest_prefix_within(text: str, budget_tokens: int) -> int:
    """Largest prefix length whose conservative estimate is within budget."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens_conservative(text[:mid]) <= budget_tokens:
            low = mid
        else:
            high = mid - 1
    return low


def _longest_suffix_within(text: str, budget_tokens: int) -> int:
    """Largest suffix length whose conservative estimate is within budget."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate_tokens_conservative(text[-mid:]) <= budget_tokens:
            low = mid
        else:
            high = mid - 1
    return low


def _clip_marker(dropped: int, total: int) -> str:
    return f"\n\n[... {dropped:,} of {total:,} characters omitted ...]\n\n"


def clip_text_to_tokens(text: str, budget_tokens: int) -> str:
    """Clip *text* so its conservative estimate fits *budget_tokens*.

    Head and tail are kept (financial figures and conclusions live at the end
    of JSON dumps and reports) with a marker that states how much was dropped.
    A budget below 64 tokens cannot carry the marker, so it becomes a plain
    prefix.  The returned string is never empty when ``budget_tokens >= 64``.
    """
    if not text:
        return text
    budget = max(1, int(budget_tokens))
    if estimate_tokens_conservative(text) <= budget:
        return text

    # A budget too small to carry the marker gets a plain prefix instead: the
    # marker itself would exceed the budget and defeat the bound.
    if budget < 64:
        return text[: _longest_prefix_within(text, budget)]

    # Reserve room for the marker itself (mostly punctuation + digits).
    marker_reserve = min(96, max(8, budget // 10))
    available = max(2, budget - marker_reserve)
    head_budget = max(1, int(available * 0.6))
    tail_budget = max(1, available - head_budget)

    head_len = _longest_prefix_within(text, head_budget)
    tail_len = _longest_suffix_within(text, tail_budget)

    # A marker is mandatory whenever text was dropped; guarantee non-empty.
    if budget >= 32 and head_len == 0:
        head_len = 1
    if budget >= 32 and tail_len == 0 and len(text) - head_len > 1:
        tail_len = 1

    def _compose(head: int, tail: int) -> str:
        dropped = max(0, len(text) - head - tail)
        return text[:head] + _clip_marker(dropped, len(text)) + (
            text[-tail:] if tail else ""
        )

    result = _compose(head_len, tail_len)
    # Tighten if the marker or rounding pushed the estimate over the budget.
    guard = 0
    while estimate_tokens_conservative(result) > budget and guard < 64:
        guard += 1
        if head_len >= tail_len and head_len > 0:
            head_len = max(0, int(head_len * 0.85))
        elif tail_len > 0:
            tail_len = max(0, int(tail_len * 0.85))
        else:
            break
        result = _compose(head_len, tail_len)
    return result


def plan_batches(
    blocks: list[str],
    budget_tokens: int,
    max_batches: int,
) -> tuple[list[Batch], int]:
    """Pack *blocks* into summary batches that fit *budget_tokens* each.

    Returns ``(batches_to_process, total_batches_planned)``.  ``max_batches <=
    0`` means no cap.  A block larger than the budget is clipped and becomes a
    batch by itself, so every block is eventually summarized.
    """
    budget = max(1, int(budget_tokens))
    if not blocks:
        return [], 0

    batches: list[Batch] = []
    current_indices: list[int] = []
    current_blocks: list[str] = []
    current_text = ""

    def _flush() -> None:
        nonlocal current_indices, current_blocks, current_text
        if current_indices:
            batches.append(
                Batch(tuple(current_indices), tuple(current_blocks))
            )
        current_indices = []
        current_blocks = []
        current_text = ""

    for index, block in enumerate(blocks):
        block_text = (
            block
            if estimate_tokens_conservative(block) <= budget
            else clip_text_to_tokens(block, budget)
        )
        candidate = (
            block_text
            if not current_blocks
            else current_text + "\n\n" + block_text
        )
        if current_blocks and estimate_tokens_conservative(candidate) > budget:
            _flush()
            candidate = block_text
        current_indices.append(index)
        current_blocks.append(block_text)
        current_text = candidate

    _flush()
    total_planned = len(batches)
    if max_batches > 0:
        batches = batches[:max_batches]
    return batches, total_planned


def is_context_length_error(exc: str | BaseException) -> bool:
    """True when *exc* describes a prompt exceeding the provider's hard limit.

    The check is deliberately text-based: providers surface the rejection as
    different exception classes (OpenAI ``BadRequestError``, Anthropic
    ``BadRequestError``, raw HTTP 400) with the same wording.
    """
    text = str(exc or "").lower()
    if any(marker in text for marker in CONTEXT_LENGTH_ERROR_MARKERS):
        return True
    return "requested" in text and "tokens" in text and "maximum" in text
