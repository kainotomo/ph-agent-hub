// =============================================================================
// PH Agent Hub — Workspace preview tab params (Issue #736)
// =============================================================================
// `path` is the tab's identity; `line` and `nav` are the chat deep link's
// delivery (a 1-based source line plus the revision that delivered it).  The
// rail's layout persistence keeps these params across a page reload, never the
// file's content.
// =============================================================================

import type { WorkspaceTabParams } from "../rail/types";

export type PreviewTabParams = WorkspaceTabParams & {
  /** Workspace-relative path of the file being previewed. */
  path?: string;
  /** 1-based source line to reveal (code / plain-text renderers only). */
  line?: number | null;
  /** Monotonic navigation revision; each revision is consumed once. */
  nav?: number;
};

export type PreviewRendererId = "markdown" | "code" | "text" | "image" | "pdf";
