/**
 * DSH formatting helpers for chat metrics.
 * Pure functions — no React, no imports.
 */

const EM_DASH = "\u2014";

export function formatTokensCompact(n: number | null | undefined): string {
  if (n == null) return EM_DASH;
  if (n >= 1e6) {
    const v = (n / 1e6).toFixed(1);
    return v.endsWith(".0") ? v.slice(0, -2) + "M" : v + "M";
  }
  if (n >= 1e3) {
    const v = (n / 1e3).toFixed(1);
    return v.endsWith(".0") ? v.slice(0, -2) + "K" : v + "K";
  }
  return String(n);
}

export function formatTokensExact(n: number | null | undefined): string {
  if (n == null) return EM_DASH;
  return n.toLocaleString("en-US");
}

export function formatTokensApprox(n: number | null | undefined): string {
  if (n == null) return EM_DASH;
  return "~" + formatTokensCompact(n);
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return EM_DASH;
  if (ms < 60_000) {
    return (ms / 1000).toFixed(1) + "s";
  }
  const m = Math.floor(ms / 60_000);
  const s = Math.floor((ms % 60_000) / 1000);
  return `${m}m${String(s).padStart(2, "0")}s`;
}

export function formatTps(n: number | null | undefined): string {
  if (n == null) return EM_DASH;
  // DSH keeps one decimal below 10 tok/s and an integer from 10 up.
  return (n >= 10 ? Math.round(n) : Math.round(n * 10) / 10) + " tok/s";
}

export function formatPercent(n: number | null | undefined): string {
  if (n == null) return EM_DASH;
  return Math.round(n) + "%";
}

/**
 * Cache-hit share without rounding a partial hit to 100%.
 *
 * A session at 99.6% must not read as "100%" — that hides a real cache miss.
 * Mirrors DSH: an integer percentage while it stays below 100, then just
 * enough decimal places for the rounded value to remain below 100.
 *
 * @param cacheReadTokens - prompt tokens served from cache.
 * @param promptTokens - total prompt-side tokens (cached + uncached + writes).
 * @returns display string including "%", or "—" without usable prompt data.
 */
export function formatCacheHitPercent(
  cacheReadTokens: number | null | undefined,
  promptTokens: number | null | undefined,
): string {
  if (promptTokens == null || promptTokens <= 0 || cacheReadTokens == null) {
    return EM_DASH;
  }
  const cached = Math.max(0, Math.min(cacheReadTokens, promptTokens));
  if (cached === promptTokens) return "100%";

  const exact = (cached / promptTokens) * 100;
  const whole = Math.round(exact);
  if (whole < 100) return `${whole}%`;

  for (let places = 1; places <= 6; places += 1) {
    const factor = 10 ** places;
    const rounded = Math.round(exact * factor) / factor;
    if (rounded < 100) return `${rounded.toFixed(places)}%`;
  }
  // The ratio is within 1e-6 of 100 but not exact; do not claim 100%.
  return "99.999999%";
}

/**
 * Elapsed wall-clock time rendered as a zero-padded `hh:mm:ss` clock
 * (Issue #637). Seconds are truncated, not rounded.
 */
export function formatElapsedClock(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return EM_DASH;
  const totalSeconds = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(hours)}:${pad(minutes)}:${pad(seconds)}`;
}
