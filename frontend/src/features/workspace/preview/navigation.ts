// =============================================================================
// PH Agent Hub — Preview deep-link navigation (Issue #736)
// =============================================================================
// The one shared way a file reference (a Files row, a chat tool card) opens
// the preview tab.  Every call bumps a navigation revision, so opening the
// same file twice is still delivered as a new revision to the already-open
// tab; the path alone is the tab identity (see the preview definition's
// identityParams), so two files with one basename in different directories
// are two tabs.
// =============================================================================

import { getSessionRailStore } from "../rail/store";

let revision = 0;

/** The next navigation revision (monotonic for the page's lifetime). */
export function nextPreviewNavigationRevision(): number {
  revision += 1;
  return revision;
}

/**
 * Open (or focus) this session's preview tab for `path`, optionally revealing
 * a 1-based `line`.  Returns the tab id, or `null` when the preview tab is not
 * registered (the shell's no-op contract).
 */
export function openWorkspacePreview(
  sessionId: string,
  path: string,
  line?: number | null,
): string | null {
  if (typeof path !== "string" || path.length === 0) return null;
  const validLine =
    typeof line === "number" && Number.isInteger(line) && line > 0
      ? line
      : null;
  return getSessionRailStore(sessionId).openTab("preview", {
    path,
    line: validLine,
    nav: nextPreviewNavigationRevision(),
  });
}
