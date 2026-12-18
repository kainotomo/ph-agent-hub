// =============================================================================
// PH Agent Hub — Workspace terminal tab registration (Issue #738)
// =============================================================================
// `../tabs` imports this module for its side effect.  The tab identity is the
// browser-chosen `terminalId`; `initialParams` mints it before the backend
// allocates anything, so a new terminal from the strip, add menu or start page
// is a new tab while `openTab("terminal", { terminalId })` focuses an existing
// one.  `onClose` sends the explicit close frame and disposes the session.
// =============================================================================

import { createElement } from "react";
import { CodeOutlined } from "@ant-design/icons";
import { message } from "antd";
import { registerWorkspaceTab } from "../rail/registry";
import type { WorkspaceTabDefinition } from "../rail/types";
import { newTerminalId } from "./identity";
import { closeTerminalSession } from "./sessionManager";
import { TerminalTab } from "./TerminalTab";
import type { TerminalTabParams } from "./types";

export const terminalTabDefinition: WorkspaceTabDefinition<TerminalTabParams> =
  {
    id: "@phub/terminal",
    kind: "terminal",
    title: () => "Terminal",
    icon: createElement(CodeOutlined),
    guide: {
      order: 30,
      description: "Open an interactive shell on the workspace host",
    },
    keepMounted: true,
    // The terminal owns its own scrollback (xterm); it must get the whole
    // panel box and never let the panel scroll its prompt below the fold
    // (Issue #766).
    bodyLayout: "fill",
    identityParams: (params) => ({ terminalId: params.terminalId }),
    initialParams: () => ({ terminalId: newTerminalId() }),
    onClose: (params) => {
      const terminalId =
        typeof params.terminalId === "string" ? params.terminalId : "";
      if (!terminalId) return;
      if (!closeTerminalSession(terminalId)) {
        message.error(
          "Could not close the terminal; its process may still be running on the host.",
        );
      }
    },
    render: () => createElement(TerminalTab),
  };

let activeUnregister: (() => void) | null = null;

/** Register (or re-register) the Terminal tab; returns its unregister function. */
export function registerTerminalTab(): () => void {
  activeUnregister?.();
  const unregister = registerWorkspaceTab(terminalTabDefinition);
  activeUnregister = unregister;
  return unregister;
}

/** Temporarily remove the Terminal tab; the returned function restores it. */
export function unregisterTerminalTab(): () => void {
  activeUnregister?.();
  activeUnregister = null;
  return () => {
    if (!activeUnregister) registerTerminalTab();
  };
}

registerTerminalTab();

export { TerminalTab } from "./TerminalTab";
export { newTerminalId, isFreshTerminalId } from "./identity";
export {
  describeTerminalError,
  type TerminalErrorInfo,
} from "./errors";
export {
  buildTerminalSocketUrl,
  encodeTerminalInput,
  bytesToBase64,
  binaryMessageBytes,
  websocketBaseFromApiBase,
  type TerminalSocketUrlOptions,
} from "./protocol";
export {
  getTerminalSession,
  closeTerminalSession,
  releaseTerminalSession,
  resetTerminalSessionsForTests,
  type TerminalSession,
  type TerminalViewState,
  type TerminalPhase,
  type TerminalScreenTheme,
} from "./sessionManager";
export type { TerminalTabParams } from "./types";
