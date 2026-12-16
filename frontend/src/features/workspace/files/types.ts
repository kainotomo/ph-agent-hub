// =============================================================================
// PH Agent Hub — Files tab params (Issue #734)
// =============================================================================
// Expanded directories and the hidden-entries toggle live in the tab's params
// so #732's layout persistence restores them on a page reload.  The Files tab
// declares `identityParams: () => ({})`, so these view-state params never
// change the tab's identity.
// =============================================================================

import type { WorkspaceTabParams } from "../rail/types";

export type FilesTabParams = WorkspaceTabParams & {
  /** Expanded directory paths, relative to the session workspace root. */
  expanded?: string[];
  showHidden?: boolean;
  /**
   * A folder the preview tab handed to Files (Issue #736 — a directory
   * address is not previewed).  View state, not tab identity.
   */
  path?: string;
};
