// =============================================================================
// PH Agent Hub — Server timestamp parsing (Issue #793)
// =============================================================================
// The API serializes every response timestamp as UTC with a `Z` suffix, which
// `new Date(...)` parses correctly.  This helper exists as a defensive layer:
// an offset-less string (an older cached bundle, a legacy record) would be
// read by the browser as *local* time, so a UTC+2 user would see it two hours
// in the past.  Treating such a string as UTC keeps the rendered time right.
// =============================================================================

/** ISO-8601 with an explicit offset (`Z` or `±HH:MM`). */
const HAS_OFFSET = /(?:Z|[+-]\d{2}:?\d{2})$/i;

/**
 * Parse a server timestamp.  A string without a zone designator is treated
 * as UTC, which is what the backend stores.
 */
export function parseServerDate(value: string): Date {
  const trimmed = value.trim();
  if (!trimmed) return new Date(NaN);
  return new Date(HAS_OFFSET.test(trimmed) ? trimmed : `${trimmed}Z`);
}
