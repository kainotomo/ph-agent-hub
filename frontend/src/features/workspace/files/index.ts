// =============================================================================
// PH Agent Hub — Workspace Files tab registration (Issue #734)
// =============================================================================
// `../tabs` imports this module for its side effect.  Registration replaces an
// earlier definition with the same id, so HMR and per-test registration are
// idempotent.
// =============================================================================

import { createElement } from "react";
import { FolderOutlined } from "@ant-design/icons";
import { registerWorkspaceTab } from "../rail/registry";
import type { WorkspaceTabDefinition } from "../rail/types";
import { FilesTab } from "./FilesTab";
import type { FilesTabParams } from "./types";

export const filesTabDefinition: WorkspaceTabDefinition<FilesTabParams> = {
  id: "@phub/files",
  kind: "files",
  title: () => "Files",
  icon: createElement(FolderOutlined),
  guide: { order: 10, description: "Browse the session workspace." },
  keepMounted: true,
  // Expanded directories and the hidden toggle are persisted view state, not
  // tab identity: changing them must not mint a new instance or remount the
  // tree.  Every other param still identifies the tab, as #732 expects.
  identityParams: (params) => {
    const identity = { ...params };
    delete identity.expanded;
    delete identity.showHidden;
    // Issue #736 — the preview's directory hand-off opens the same Files tab
    // at a folder; the path is view state, not a new tab identity.
    delete identity.path;
    return identity;
  },
  render: () => createElement(FilesTab),
};

/** Register (or re-register) the Files tab; returns its unregister function. */
export function registerFilesTab(): () => void {
  return registerWorkspaceTab(filesTabDefinition);
}

registerFilesTab();

export { FilesTab } from "./FilesTab";
export { describeFileFailure, type FileFailure } from "./fileErrors";
export type { FilesTabParams } from "./types";
