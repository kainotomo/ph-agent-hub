// =============================================================================
// Workspace rail shell extension tests (Issue #738)
// =============================================================================
// Shell behaviour added for the terminal tab: initialParams on openTab, the
// optional onClose close hook and the tab strip's inline rename.
// =============================================================================

import {
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import { registerWorkspaceTab } from "./registry";
import { getSessionRailStore } from "./store";
import type { WorkspaceTabDefinition, WorkspaceTabInstance } from "./types";
import { WorkspaceRail } from "./WorkspaceRail";
import { WorkspaceTabStrip } from "./WorkspaceTabStrip";
import { previewTabDefinition } from "../preview";

const unregisters: Array<() => void> = [];

function register(definition: WorkspaceTabDefinition) {
  unregisters.push(registerWorkspaceTab(definition));
}

afterEach(() => {
  cleanup();
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

describe("Workspace rail — initialParams", () => {
  it("mints params when opened without params or with an empty object", () => {
    let counter = 0;
    register({
      id: "@test/counter",
      kind: "counter",
      title: (params) => `Counter ${String(params.token ?? "")}`.trim(),
      icon: null,
      initialParams: () => ({ token: `c${++counter}` }),
      identityParams: (params) => ({ token: params.token }),
      render: () => null,
    });
    const store = getSessionRailStore("ext-initial");

    const first = store.openTab("counter");
    const second = store.openTab("counter", {});

    expect(first).not.toBeNull();
    expect(second).not.toBeNull();
    expect(second).not.toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(2);
    expect(
      store.getSnapshot().tabs.map((tab) => tab.params.token),
    ).toEqual(["c1", "c2"]);

    // Passing the explicit identity again focuses the existing tab instead of
    // minting another one.
    const again = store.openTab("counter", { token: "c1" });
    expect(again).toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(2);
  });

  it("falls back to empty params when initialParams throws", () => {
    register({
      id: "@test/broken-initial",
      kind: "broken-initial",
      title: () => "Broken",
      icon: null,
      initialParams: () => {
        throw new Error("no identity");
      },
      render: () => null,
    });
    const store = getSessionRailStore("ext-broken-initial");

    const id = store.openTab("broken-initial");
    expect(id).not.toBeNull();
    expect(store.getSnapshot().tabs[0]!.params).toEqual({});
  });
});

describe("Workspace rail — preview tab is file-owned", () => {
  it("does not offer the preview tab as a stand-alone guide entry", () => {
    expect(previewTabDefinition.guide).toBeUndefined();
  });

  it("does not show a preview button in the collapsed strip (Issue #769)", () => {
    render(
      <WorkspaceRail
        sessionId="strip-preview"
        workspaceConnectionId="conn-1"
      />,
    );

    expect(screen.getByTestId("workspace-rail-strip")).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-rail-kind-preview"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Preview" }),
    ).not.toBeInTheDocument();
  });
});

describe("Workspace rail — onClose", () => {
  it("calls onClose with the params and instance before removing the tab", () => {
    const onClose = vi.fn();
    register({
      id: "@test/hook",
      kind: "hook",
      title: () => "Hook",
      icon: null,
      onClose,
      render: () => null,
    });
    const store = getSessionRailStore("ext-on-close");
    const id = store.openTab("hook", { marker: "x" });
    expect(id).not.toBeNull();

    store.closeTab(id!);

    expect(onClose).toHaveBeenCalledTimes(1);
    const [params, tab] = onClose.mock.calls[0] as [
      Record<string, unknown>,
      WorkspaceTabInstance,
    ];
    expect(params).toEqual({ marker: "x" });
    expect(tab.kind).toBe("hook");
    expect(tab.id).toBe(id);
    expect(store.getSnapshot().tabs).toHaveLength(0);
  });

  it("still removes the tab when onClose throws", () => {
    register({
      id: "@test/hook-throws",
      kind: "hook-throws",
      title: () => "Throws",
      icon: null,
      onClose: () => {
        throw new Error("close hook failed");
      },
      render: () => null,
    });
    const store = getSessionRailStore("ext-on-close-throws");
    const id = store.openTab("hook-throws", {});
    expect(id).not.toBeNull();

    expect(() => store.closeTab(id!)).not.toThrow();
    expect(store.getSnapshot().tabs).toHaveLength(0);
  });
});

function renderStrip(onRename: (id: string, title: string | null) => void) {
  const tab: WorkspaceTabInstance = {
    id: "files:{}",
    kind: "files",
    params: {},
    title: "Files",
    titlePinned: false,
  };
  return render(
    <WorkspaceTabStrip
      tabs={[tab]}
      activeTabId={tab.id}
      onSelect={() => {}}
      onClose={() => {}}
      onRename={onRename}
    />,
  );
}

describe("Workspace tab strip — inline rename", () => {
  it("double-clicking the title opens an input; Enter commits", async () => {
    const user = userEvent.setup();
    const onRename = vi.fn();
    renderStrip(onRename);

    await user.dblClick(screen.getByTestId("workspace-tab-title-files"));
    const input = screen.getByTestId("workspace-tab-rename-input");
    expect(input).toHaveFocus();

    await user.clear(input);
    await user.type(input, "  Renamed  {Enter}");

    expect(onRename).toHaveBeenCalledWith("files:{}", "Renamed");
    expect(
      screen.queryByTestId("workspace-tab-rename-input"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-tab-title-files")).toHaveTextContent(
      "Files",
    );
  });

  it("Escape cancels, blur commits, and empty resets to the derived title", async () => {
    const user = userEvent.setup();
    const onRename = vi.fn();
    renderStrip(onRename);
    const title = () => screen.getByTestId("workspace-tab-title-files");

    await user.dblClick(title());
    await user.type(screen.getByTestId("workspace-tab-rename-input"), "XX");
    await user.keyboard("{Escape}");
    expect(onRename).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("workspace-tab-rename-input"),
    ).not.toBeInTheDocument();

    await user.dblClick(title());
    const input = screen.getByTestId("workspace-tab-rename-input");
    await user.clear(input);
    await user.type(input, "Blurred");
    fireEvent.blur(input);
    expect(onRename).toHaveBeenCalledWith("files:{}", "Blurred");

    await user.dblClick(title());
    const empty = screen.getByTestId("workspace-tab-rename-input");
    await user.clear(empty);
    fireEvent.blur(empty);
    expect(onRename).toHaveBeenLastCalledWith("files:{}", null);
  });

  it("omitting onRename leaves the title read-only", async () => {
    const user = userEvent.setup();
    const tab: WorkspaceTabInstance = {
      id: "files:{}",
      kind: "files",
      params: {},
      title: "Files",
      titlePinned: false,
    };
    render(
      <WorkspaceTabStrip
        tabs={[tab]}
        activeTabId={tab.id}
        onSelect={() => {}}
        onClose={() => {}}
      />,
    );

    await user.dblClick(screen.getByTestId("workspace-tab-title-files"));
    expect(
      screen.queryByTestId("workspace-tab-rename-input"),
    ).not.toBeInTheDocument();
  });
});
