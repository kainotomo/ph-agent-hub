// =============================================================================
// PH Agent Hub — run a fallback command in the workspace terminal (Issue #770)
// =============================================================================
// The confined default hands the user `fallback_commands` to run outside the
// agent.  This module turns "copy, open the Terminal tab, paste" into one
// click: it finds the session's open Terminal tab, focuses it and drops the
// command into that shell as the user's own input.
//
// Rules:
//   * it never allocates a terminal — with no Terminal tab, or a terminal that
//     is not connected (or where another window owns input), the answer is
//     false and the button is disabled;
//   * it types one line plus Enter into the user's own SSH shell: no command
//     is executed by the agent, nothing is retried and nothing is automated.
// =============================================================================

import { useEffect, useState } from "react";
import {
  peekSessionRailStore,
  subscribeSessionRailStores,
} from "../rail/store";
import { peekTerminalSession } from "./sessionManager";

export interface WorkspaceTerminalStatus {
  /**
   * True when this session has a workspace rail at all.  No rail means the
   * session is not bound to a workspace and the button has nothing to type
   * into, so the chat result keeps rendering the plain text.
   */
  hasRail: boolean;
  /** True when this session has an open Terminal tab. */
  hasTab: boolean;
  /** True when that terminal is connected and this window owns input. */
  ready: boolean;
}

interface TerminalTabRef {
  tabId: string;
  terminalId: string;
}

function findTerminalTab(sessionId: string): TerminalTabRef | null {
  if (!sessionId) return null;
  const store = peekSessionRailStore(sessionId);
  if (!store) return null;
  const snapshot = store.getSnapshot();
  for (const tab of snapshot.tabs) {
    if (tab.kind !== "terminal") continue;
    const terminalId = tab.params?.terminalId;
    if (typeof terminalId === "string" && terminalId) {
      return { tabId: tab.id, terminalId };
    }
  }
  return null;
}

/** Whether this session can accept a typed command right now. */
export function workspaceTerminalStatus(
  sessionId: string,
): WorkspaceTerminalStatus {
  const hasRail = Boolean(sessionId && peekSessionRailStore(sessionId));
  const tab = findTerminalTab(sessionId);
  if (!tab) return { hasRail, hasTab: false, ready: false };
  const session = peekTerminalSession(tab.terminalId);
  const state = session?.getSnapshot();
  const ready = Boolean(state && state.phase === "connected" && !state.notWriter);
  return { hasRail, hasTab: true, ready };
}

/**
 * Type *command* into this session's open Terminal tab and press Enter.
 *
 * Returns false when there is no Terminal tab, the terminal is not connected,
 * another window owns input, or the command is blank.  Never allocates a
 * terminal and never runs anything the user did not click.
 */
export function runInWorkspaceTerminal(
  sessionId: string,
  command: string,
): boolean {
  const tab = findTerminalTab(sessionId);
  if (!tab) return false;
  const store = peekSessionRailStore(sessionId);
  try {
    store?.focusTab(tab.tabId);
  } catch {
    // Focusing is cosmetic; the command below is what matters.
  }
  const session = peekTerminalSession(tab.terminalId);
  if (!session) return false;
  return session.runCommand(command);
}

/**
 * Subscribe to the terminal of this session so the button reflects a tab
 * opened or connected after the result was first rendered.
 */
export function useWorkspaceTerminalStatus(
  sessionId: string,
): WorkspaceTerminalStatus {
  const [status, setStatus] = useState<WorkspaceTerminalStatus>(() =>
    workspaceTerminalStatus(sessionId),
  );

  useEffect(() => {
    let cancelled = false;
    const unsubscribers: Array<() => void> = [];

    const refresh = () => {
      if (cancelled) return;
      const next = workspaceTerminalStatus(sessionId);
      setStatus((prev) =>
        prev.hasRail === next.hasRail &&
        prev.hasTab === next.hasTab &&
        prev.ready === next.ready
          ? prev
          : next,
      );
    };

    refresh();

    // A rail that mounts after this row (or a terminal tab added later) flips
    // the status: notice the store appearing without creating one.
    unsubscribers.push(subscribeSessionRailStores(refresh));
    const rail = peekSessionRailStore(sessionId);
    if (rail) unsubscribers.push(rail.subscribe(refresh));
    const tab = findTerminalTab(sessionId);
    if (tab) {
      const session = peekTerminalSession(tab.terminalId);
      if (session) unsubscribers.push(session.subscribe(refresh));
    }

    return () => {
      cancelled = true;
      for (const off of unsubscribers) {
        try {
          off();
        } catch {
          // A listener that cannot unsubscribe must not break the render.
        }
      }
    };
  }, [sessionId, status.hasTab]);

  return status;
}
