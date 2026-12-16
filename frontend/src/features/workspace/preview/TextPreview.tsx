// =============================================================================
// PH Agent Hub — Plain-text preview (Issue #736)
// =============================================================================
// Same font size and line height as Code; line-addressed for deep links.
// =============================================================================

import { SourceLines } from "./SourceLines";

interface TextPreviewProps {
  lines: readonly string[];
  revealLine: number | null;
  wrap: boolean;
}

export function TextPreview({ lines, revealLine, wrap }: TextPreviewProps) {
  return (
    <SourceLines
      lines={lines}
      revealLine={revealLine}
      wrap={wrap}
      testId="preview-text"
    />
  );
}
