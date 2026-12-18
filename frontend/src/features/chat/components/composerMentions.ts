// =============================================================================
// PH Agent Hub — composer @-mention parsing (Issue #754)
// =============================================================================
// Pure text helpers behind the `@` file picker.  A trigger is an `@` that
// starts a word (the beginning of the text, or right after whitespace or an
// opening bracket), sits before the caret, and is followed by a query with no
// whitespace and no backtick — so `me@example.com` is never a mention, a
// backticked `@chat` is not one either, a mention never spans a newline, and
// typing a space closes the picker.  Nothing here touches React or the network.
// =============================================================================

import {
  normaliseReferencePath,
  workspaceReferenceToken,
  type WorkspaceReference,
  type WorkspaceReferenceType,
} from "../../workspace/reference";

/** A longer "query" is text, not a mention (a pasted paragraph, say). */
export const MENTION_QUERY_MAX = 120;

/** The opening characters that may come before the `@`. */
const OPENERS = "([{";

export interface MentionTrigger {
  /** Index of the `@` in the text. */
  start: number;
  /** The caret the trigger was read at — where the query ends. */
  end: number;
  /** The text after the `@` up to the caret (never whitespace, never a backtick). */
  query: string;
}

/**
 * The `@` trigger the caret is in, or `null`.
 *
 * Walk back over the word the caret is in (non-whitespace, non-backtick).  The
 * walk stops at a word boundary; the word is a mention only when it begins
 * with `@`, or with one of `([{` directly followed by `@`.
 */
export function findMentionTrigger(
  text: string,
  caret: number,
): MentionTrigger | null {
  if (typeof text !== "string") return null;
  const end = Math.max(
    0,
    Math.min(text.length, Number.isFinite(caret) ? caret : text.length),
  );
  if (end === 0) return null;
  let index = end;
  while (index > 0) {
    const char = text[index - 1];
    if (/\s/.test(char) || char === "`") break;
    index -= 1;
  }
  // A mention starts a word: the beginning of the text, whitespace or an
  // opening bracket.  A letter or a backtick before the word means the `@`
  // belongs to that text (`me@example.com`, a backticked code span) and is
  // not a mention.
  const before = index > 0 ? text[index - 1] : "";
  if (before !== "" && !/\s/.test(before) && !OPENERS.includes(before)) {
    return null;
  }
  let start = -1;
  if (text[index] === "@") {
    start = index;
  } else if (OPENERS.includes(text[index] ?? "") && text[index + 1] === "@") {
    start = index + 1;
  }
  // The caret must be after the `@`: a caret placed before it is not a query.
  if (start < 0 || start >= end) return null;
  const query = text.slice(start + 1, end);
  if (query.length > MENTION_QUERY_MAX) return null;
  return { start, end, query };
}

export interface MentionResult {
  text: string;
  caret: number;
}

/**
 * Replace the trigger with `token`.  One separating space is added after the
 * token unless the rest of the text already starts with whitespace or
 * punctuation that closes a sentence/clause.
 */
export function applyMention(
  text: string,
  trigger: MentionTrigger,
  token: string,
): MentionResult {
  const before = text.slice(0, trigger.start);
  const after = text.slice(trigger.end);
  const spacer =
    after === "" || /^[^\s.,;:!?)\]}]/.test(after) ? " " : "";
  return {
    text: before + token + spacer + after,
    caret: before.length + token.length + spacer.length,
  };
}

/** One reference the draft currently contains (a chip above the composer). */
export interface ReferenceChipState {
  /** The exact text inserted into the draft. */
  token: string;
  /** The path the chip shows. */
  path: string;
  type: WorkspaceReferenceType;
}

/** One entry the picker can offer. */
export interface MentionItem {
  path: string;
  type: WorkspaceReferenceType;
}

export function referenceChipFor(ref: WorkspaceReference): ReferenceChipState {
  return {
    token: workspaceReferenceToken(ref),
    path: normaliseReferencePath(ref.path),
    type: ref.type,
  };
}

/** Add a chip, ignoring a reference the draft already carries. */
export function addReferenceChip(
  chips: ReferenceChipState[],
  ref: WorkspaceReference,
): ReferenceChipState[] {
  const next = referenceChipFor(ref);
  if (chips.some((chip) => chip.token === next.token)) return chips;
  return [...chips, next];
}

/**
 * Keep only the chips whose token is still in the draft.  Returns the same
 * array when nothing was dropped so a React state setter can compare identity.
 */
export function pruneReferenceChips(
  chips: ReferenceChipState[],
  text: string,
): ReferenceChipState[] {
  const kept = chips.filter((chip) => text.includes(chip.token));
  return kept.length === chips.length ? chips : kept;
}

/**
 * Remove the first occurrence of `token` from the draft, together with one
 * adjacent space (the following one when present, else the preceding one).
 */
export function removeReferenceToken(text: string, token: string): string {
  const at = text.indexOf(token);
  if (at < 0) return text;
  let start = at;
  let end = at + token.length;
  if (text[end] === " ") {
    end += 1;
  } else if (start > 0 && text[start - 1] === " ") {
    start -= 1;
  }
  return text.slice(0, start) + text.slice(end);
}
