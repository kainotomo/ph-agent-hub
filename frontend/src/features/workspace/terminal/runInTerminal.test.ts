// =============================================================================
// PH Agent Hub — "Run in terminal" wiring (Issue #770)
// =============================================================================
// runInWorkspaceTerminal must find this session's Terminal tab, focus it and
// hand the command to that terminal.  It must never allocate a terminal or a
// rail store, and a session without a Terminal tab answers false.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const fake = vi.hoisted(() => ({
  sessions: new Map<string, any>(),
}));

vi.mock("./sessionManager", () => ({
  peekTerminalSession: (terminalId: string) =>
    fake.sessions.get(terminalId) ?? null,
}));

import { railLayoutKey } from "../rail/layout";
import { registerWorkspaceTab } from "../rail/registry";
import { getSessionRailStore, peekSessionRailStore } from "../rail/store";
import {
  runInWorkspaceTerminal,
  workspaceTerminalStatus,
} from "./runInTerminal";

function fakeTerminal(
  terminalId: string,
  phase: "connected" | "connecting" | "error",
  notWriter = false,
) {
  const runCommand = vi.fn(() => true);
  const sessionListeners = new Set<() => void>();
  const session = {
    terminalId,
    getSnapshot: () => ({ phase, notWriter }),
    subscribe: (listener: () => void) => {
      sessionListeners.add(listener);
      return () => sessionListeners.delete(listener);
    },
    runCommand,
  };
  fake.sessions.set(terminalId, session);
  return { session, runCommand };
}

let unregister: () => void;
const SESSION = "run-in-terminal-session";

beforeEach(() => {
  unregister = registerWorkspaceTab({
    id: "@test/run-terminal",
    kind: "terminal",
    title: () => "Terminal",
    icon: null,
    identityParams: (params) => ({ terminalId: params.terminalId }),
    render: () => null,
  });
  fake.sessions.clear();
  localStorage.removeItem(railLayoutKey(SESSION));
});

afterEach(() => {
  unregister();
  fake.sessions.clear();
  localStorage.clear();
});

describe("runInWorkspaceTerminal", () => {
  it("reports no rail for a session that never opened one", () => {
    expect(peekSessionRailStore("unknown-session")).toBeNull();
    expect(workspaceTerminalStatus("unknown-session")).toEqual({
      hasRail: false,
      hasTab: false,
      ready: false,
    });
    expect(runInWorkspaceTerminal("unknown-session", "git push")).toBe(false);
    // the status check must not have created a store
    expect(peekSessionRailStore("unknown-session")).toBeNull();
  });

  it("reports a rail with no terminal tab and types nothing", () => {
    const store = getSessionRailStore(SESSION);
    expect(store.getSnapshot().tabs.filter((t) => t.kind === "terminal")).toEqual(
      [],
    );
    expect(workspaceTerminalStatus(SESSION)).toEqual({
      hasRail: true,
      hasTab: false,
      ready: false,
    });
    expect(runInWorkspaceTerminal(SESSION, "git push")).toBe(false);
  });

  it("types the command into the open terminal and focuses its tab", () => {
    const store = getSessionRailStore(SESSION);
    store.openTab("terminal", { terminalId: "term-1" });
    const { runCommand } = fakeTerminal("term-1", "connected");

    expect(workspaceTerminalStatus(SESSION)).toEqual({
      hasRail: true,
      hasTab: true,
      ready: true,
    });
    expect(runInWorkspaceTerminal(SESSION, "git push origin --delete issue/770")).toBe(
      true,
    );
    expect(runCommand).toHaveBeenCalledWith(
      "git push origin --delete issue/770",
    );

    const snapshot = store.getSnapshot();
    const terminalTab = snapshot.tabs.find((tab) => tab.kind === "terminal");
    expect(snapshot.activeTabId).toBe(terminalTab?.id);
  });

  it("is not ready while the terminal is still connecting", () => {
    const store = getSessionRailStore(SESSION);
    store.openTab("terminal", { terminalId: "term-2" });
    fakeTerminal("term-2", "connecting");

    expect(workspaceTerminalStatus(SESSION)).toEqual({
      hasRail: true,
      hasTab: true,
      ready: false,
    });
  });

  it("is not ready when another window owns input", () => {
    const store = getSessionRailStore(SESSION);
    store.openTab("terminal", { terminalId: "term-3" });
    fakeTerminal("term-3", "connected", true);

    expect(workspaceTerminalStatus(SESSION).ready).toBe(false);
  });
});
