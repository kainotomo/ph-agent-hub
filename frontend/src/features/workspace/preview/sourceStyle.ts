// =============================================================================
// PH Agent Hub — Shared source typography (Issue #736)
// =============================================================================
// Plain text uses the same font size and line height as code (the issue
// requirement) so switching between Code and Plain text does not reflow.
// =============================================================================

export const SOURCE_FONT_FAMILY =
  "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New', monospace";

export const SOURCE_FONT_SIZE = 12;

export const SOURCE_LINE_HEIGHT = 1.6;

/** Keyframes/class for the fading reveal band; `revealLine` toggles it. */
export const REVEAL_STYLE =
  "@keyframes phub-preview-line-flash { 0%, 55% { background-color: rgba(250, 204, 21, 0.5); } 100% { background-color: transparent; } } " +
  ".phub-preview-line-reveal { animation: phub-preview-line-flash 2s ease-out 1; border-radius: 2px; }";
