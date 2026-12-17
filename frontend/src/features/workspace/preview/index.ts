// =============================================================================
// PH Agent Hub — Workspace Preview tab registration (Issue #736)
// =============================================================================
// `../tabs` imports this module for its side effect.  Registration replaces an
// earlier definition with the same id, so HMR and per-test registration are
// idempotent.  The title is the opened file's basename; `path` alone is the
// tab identity, so line/navigation revisions focus the existing tab while two
// paths with the same basename are two tabs.
// =============================================================================

import { createElement } from "react";
import { FileTextOutlined } from "@ant-design/icons";
import { registerWorkspaceTab } from "../rail/registry";
import type { WorkspaceTabDefinition } from "../rail/types";
import { PreviewTab } from "./PreviewTab";
import { basename } from "./renderers";
import type { PreviewTabParams } from "./types";

export const previewTabDefinition: WorkspaceTabDefinition<PreviewTabParams> = {
  id: "@phub/preview",
  kind: "preview",
  title: (params) => {
    const path = typeof params.path === "string" ? params.path : "";
    return basename(path) || "Preview";
  },
  icon: createElement(FileTextOutlined),
  // No start-page / add-menu entry: a preview needs a file path and is opened
  // from the Files tab or a chat file reference, never as an empty tab.
  keepMounted: true,
  identityParams: (params) => ({ path: params.path }),
  render: () => createElement(PreviewTab),
};

let activeUnregister: (() => void) | null = null;

/** Register (or re-register) the Preview tab; returns its unregister function. */
export function registerPreviewTab(): () => void {
  activeUnregister?.();
  const unregister = registerWorkspaceTab(previewTabDefinition);
  activeUnregister = unregister;
  return unregister;
}

/**
 * Temporarily remove the Preview tab (used by the Files-tab no-op test).  The
 * returned function restores it; it is a no-op if something registered a
 * preview definition again in the meantime.
 */
export function unregisterPreviewTab(): () => void {
  activeUnregister?.();
  activeUnregister = null;
  return () => {
    if (!activeUnregister) registerPreviewTab();
  };
}

registerPreviewTab();

export { PreviewTab } from "./PreviewTab";
export { openWorkspacePreview, nextPreviewNavigationRevision } from "./navigation";
export {
  basename,
  extensionOf,
  rendererOptions,
  rendererLabel,
  isUnsupportedBinary,
  isTextRenderer,
  supportsLineReveal,
  codeInfoFor,
} from "./renderers";
export { splitFrontmatter, parseFrontmatterEntries } from "./frontmatter";
export type { PreviewTabParams, PreviewRendererId } from "./types";
