// =============================================================================
// PH Agent Hub — Line-addressed source view (Issue #736)
// =============================================================================
// Used for plain-text previews and as the pre-highlighter fallback for code.
// Each source line carries `data-line`; a revealed line also carries
// `data-line-revealed="true"` and the fading band class.
// =============================================================================

import type { CSSProperties } from "react";
import {
  SOURCE_FONT_FAMILY,
  SOURCE_FONT_SIZE,
  SOURCE_LINE_HEIGHT,
} from "./sourceStyle";

interface SourceLinesProps {
  lines: readonly string[];
  revealLine: number | null;
  wrap: boolean;
  showLineNumbers?: boolean;
  testId?: string;
  style?: CSSProperties;
}

export function SourceLines({
  lines,
  revealLine,
  wrap,
  showLineNumbers = false,
  testId,
  style,
}: SourceLinesProps) {
  return (
    <div
      data-testid={testId}
      style={{
        fontFamily: SOURCE_FONT_FAMILY,
        fontSize: SOURCE_FONT_SIZE,
        lineHeight: SOURCE_LINE_HEIGHT,
        overflowX: wrap ? "visible" : "auto",
        padding: "8px 0",
        ...style,
      }}
    >
      {lines.map((line, index) => {
        const number = index + 1;
        const marked = revealLine === number;
        return (
          <div
            key={number}
            data-line={number}
            data-line-revealed={marked ? "true" : undefined}
            className={marked ? "phub-preview-line-reveal" : undefined}
            style={{
              display: "flex",
              alignItems: "flex-start",
              minHeight: `${SOURCE_LINE_HEIGHT}em`,
              whiteSpace: wrap ? "pre-wrap" : "pre",
              width: wrap ? "auto" : "max-content",
              minWidth: wrap ? undefined : "100%",
            }}
          >
            {showLineNumbers && (
              <span
                aria-hidden="true"
                style={{
                  flex: "0 0 auto",
                  minWidth: "3em",
                  paddingRight: "0.75em",
                  textAlign: "right",
                  color: "#8c8c8c",
                  userSelect: "none",
                }}
              >
                {number}
              </span>
            )}
            <span style={{ flex: "1 1 auto", minWidth: 0 }}>
              {line === "" ? "\u00a0" : line}
            </span>
          </div>
        );
      })}
    </div>
  );
}
