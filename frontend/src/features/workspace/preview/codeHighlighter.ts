// =============================================================================
// PH Agent Hub — Lazy syntax highlighter (Issue #736)
// =============================================================================
// react-syntax-highlighter is ~771 KB; the chat already lazy-imports it, and
// the preview does the same so a preview (or the app) only downloads it when
// a Code renderer actually mounts.  The Vite build also gives these packages
// their own vendor-syntax chunk (see vite.config.ts).
// =============================================================================

import type { ComponentType } from "react";
import type { CSSProperties } from "react";

export interface CodeHighlighter {
  Prism: ComponentType<Record<string, unknown>>;
  style: Record<string, CSSProperties>;
}

let promise: Promise<CodeHighlighter> | null = null;

export function loadCodeHighlighter(): Promise<CodeHighlighter> {
  if (!promise) {
    promise = Promise.all([
      import("react-syntax-highlighter/dist/esm/prism"),
      import("react-syntax-highlighter/dist/esm/styles/prism"),
    ]).then(([highlighter, styles]) => {
      const prism = (highlighter as unknown as {
        default: ComponentType<Record<string, unknown>>;
      }).default;
      const style = (styles as unknown as { oneDark: Record<string, CSSProperties> }).oneDark;
      return { Prism: prism, style };
    });
  }
  return promise;
}
