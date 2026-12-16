// =============================================================================
// PH Agent Hub — Code preview (Issue #736)
// =============================================================================
// Syntax-highlighted source with line numbers, a language label (in the
// header) and a copy control that copies the source without line numbers (the
// header owns that control).  The highlighter is lazy; until it arrives the
// same lines render in the plain source view.
// =============================================================================

import { useEffect, useState } from "react";
import type { HTMLProps } from "react";
import { SourceLines } from "./SourceLines";
import {
  loadCodeHighlighter,
  type CodeHighlighter,
} from "./codeHighlighter";
import {
  SOURCE_FONT_FAMILY,
  SOURCE_FONT_SIZE,
  SOURCE_LINE_HEIGHT,
} from "./sourceStyle";

interface CodePreviewProps {
  source: string;
  lines: readonly string[];
  language: string;
  revealLine: number | null;
  wrap: boolean;
}

export function CodePreview({
  source,
  lines,
  language,
  revealLine,
  wrap,
}: CodePreviewProps) {
  const [highlighter, setHighlighter] = useState<CodeHighlighter | null>(null);

  useEffect(() => {
    let alive = true;
    loadCodeHighlighter()
      .then((loaded) => {
        if (alive) setHighlighter(loaded);
      })
      .catch(() => {
        // Keep the plain fallback for this mount; it is still readable.
      });
    return () => {
      alive = false;
    };
  }, []);

  if (!highlighter) {
    return (
      <SourceLines
        lines={lines}
        revealLine={revealLine}
        wrap={wrap}
        showLineNumbers
        testId="preview-code-fallback"
      />
    );
  }

  const Highlighter = highlighter.Prism;
  return (
    <div
      data-testid="preview-code"
      style={{
        fontFamily: SOURCE_FONT_FAMILY,
        fontSize: SOURCE_FONT_SIZE,
        lineHeight: SOURCE_LINE_HEIGHT,
      }}
    >
      <Highlighter
        language={language}
        style={highlighter.style}
        showLineNumbers
        wrapLines
        wrapLongLines={wrap}
        lineProps={(lineNumber: number) => {
          const marked = revealLine === lineNumber;
          return {
            "data-line": lineNumber,
            "data-line-revealed": marked ? "true" : undefined,
            className: marked ? "phub-preview-line-reveal" : undefined,
          } as HTMLProps<HTMLElement>;
        }}
        customStyle={{
          margin: 0,
          padding: "8px 0",
          background: "transparent",
          fontSize: "inherit",
          lineHeight: "inherit",
          overflow: wrap ? "visible" : "auto",
        }}
        codeTagProps={{
          style: {
            fontFamily: "inherit",
            fontSize: "inherit",
            lineHeight: "inherit",
          },
        }}
        lineNumberStyle={{
          minWidth: "3em",
          paddingRight: "0.75em",
          color: "#8c8c8c",
          userSelect: "none",
        }}
      >
        {source}
      </Highlighter>
    </div>
  );
}
