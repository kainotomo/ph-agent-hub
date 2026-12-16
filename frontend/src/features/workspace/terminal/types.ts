// =============================================================================
// PH Agent Hub — Workspace terminal tab params (Issue #738)
// =============================================================================
// `terminalId` is the tab's identity and was chosen by this browser BEFORE the
// backend allocated anything: the tab can be persisted, reopened after a
// reload and reattached with the same identity.  It never changes once the
// terminal exists.
// =============================================================================

import type { WorkspaceTabParams } from "../rail/types";

export type TerminalTabParams = WorkspaceTabParams & {
  /** UUID chosen before allocation; persisted with the rail layout. */
  terminalId?: string;
};
