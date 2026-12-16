// =============================================================================
// Workspace rail layout + identity unit tests (Issue #732)
// =============================================================================

import { afterEach, describe, expect, it } from "vitest";
import {
  RAIL_DEFAULT_WIDTH,
  RAIL_MAX_WIDTH,
  RAIL_MIN_WIDTH,
  clampRailWidth,
  defaultRailLayout,
  loadRailLayout,
  normaliseRailLayout,
  panelDomId,
  railLayoutKey,
  saveRailLayout,
  tabDomId,
} from "./layout";
import { paramsKey, tabInstanceId } from "./paramsKey";
import { registerWorkspaceTab } from "./registry";
import { isWorkspaceRailVisible } from "./WorkspaceRail";

const unregisters: Array<() => void> = [];

function registerKind(kind: string) {
  const off = registerWorkspaceTab({
    id: `@test/${kind}`,
    kind,
    title: () => kind,
    icon: null,
    // Win over the real tab definition of this kind (and its identityParams):
    // this file pins the #732 default "every param is identity" contract.
    guide: { order: 0, description: "test kind" },
    render: () => null,
  });
  unregisters.push(off);
}

afterEach(() => {
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

describe("clampRailWidth", () => {
  it("clamps to the rail bounds and falls back for non-numbers", () => {
    expect(clampRailWidth(1000)).toBe(RAIL_MAX_WIDTH);
    expect(clampRailWidth(10)).toBe(RAIL_MIN_WIDTH);
    expect(clampRailWidth(420.6)).toBe(421);
    expect(clampRailWidth("wide")).toBe(RAIL_DEFAULT_WIDTH);
    expect(clampRailWidth(Number.NaN)).toBe(RAIL_DEFAULT_WIDTH);
  });
});

describe("paramsKey / tabInstanceId", () => {
  it("is independent of object key order, at any depth", () => {
    expect(paramsKey({ b: 1, a: { y: 2, x: 3 } })).toBe(
      paramsKey({ a: { x: 3, y: 2 }, b: 1 }),
    );
  });

  it("keeps array order and drops values JSON cannot carry", () => {
    expect(paramsKey({ list: [1, 2] })).not.toBe(paramsKey({ list: [2, 1] }));
    expect(paramsKey({ a: 1, fn: () => 1, skip: undefined })).toBe(
      paramsKey({ a: 1 }),
    );
  });

  it("builds the instance id from kind + params", () => {
    expect(tabInstanceId("files", {})).toBe("files:{}");
    expect(tabInstanceId("preview", { filePath: "a.ts" })).toBe(
      'preview:{"filePath":"a.ts"}',
    );
  });
});

describe("DOM ids", () => {
  it("never expose raw params and stay stable", () => {
    const id = tabInstanceId("preview", { filePath: "secret/a.ts" });
    expect(tabDomId(id)).not.toContain("secret");
    expect(tabDomId(id)).toBe(tabDomId(id));
    expect(panelDomId(id)).toBe(panelDomId(id));
    expect(panelDomId(id)).not.toBe(tabDomId(id));
  });
});

describe("normaliseRailLayout", () => {
  it("falls back to the default for anything unusable", () => {
    for (const raw of [null, undefined, "", "{not json", "[]", 42]) {
      expect(normaliseRailLayout(raw)).toEqual(defaultRailLayout());
    }
    expect(
      normaliseRailLayout({ version: 99, expanded: true, tabs: [] }),
    ).toEqual(defaultRailLayout());
  });

  it("drops a tab whose kind is no longer registered", () => {
    registerKind("files");
    const layout = normaliseRailLayout({
      version: 1,
      expanded: true,
      width: 400,
      activeTabId: "ghost:{}",
      tabs: [
        { kind: "files", params: {}, title: "Files", titlePinned: false },
        { kind: "ghost", params: {}, title: "Ghost", titlePinned: false },
      ],
    });

    expect(layout.tabs.map((t) => t.kind)).toEqual(["files"]);
    // The dangling active tab falls back to the first surviving tab.
    expect(layout.activeTabId).toBe("files:{}");
    expect(layout.expanded).toBe(true);
    expect(layout.width).toBe(400);
  });

  it("dedupes tabs by identity and clamps a bad width", () => {
    registerKind("files");
    const layout = normaliseRailLayout({
      version: 1,
      expanded: false,
      width: "wide",
      tabs: [
        { kind: "files", params: { path: "a" } },
        { kind: "files", params: { path: "a" } },
        { kind: "files", params: { path: "b" } },
        { kind: 7 },
      ],
    });

    expect(layout.tabs).toHaveLength(2);
    expect(layout.width).toBe(RAIL_DEFAULT_WIDTH);
    expect(layout.activeTabId).toBe(layout.tabs[0].id);
  });
});

describe("storage round trip", () => {
  it("stores under the session id and reads it back", () => {
    registerKind("files");
    saveRailLayout("sess-1", {
      expanded: true,
      width: 450,
      activeTabId: "files:{}",
      tabs: [
        {
          id: "files:{}",
          kind: "files",
          params: {},
          title: "Files",
          titlePinned: false,
        },
      ],
    });

    expect(railLayoutKey("sess-1")).toBe("workspace-rail:sess-1");
    expect(localStorage.getItem("workspace-rail:sess-1")).toBeTruthy();
    const restored = loadRailLayout("sess-1");
    expect(restored.expanded).toBe(true);
    expect(restored.width).toBe(450);
    expect(restored.tabs).toHaveLength(1);
    expect(restored.activeTabId).toBe("files:{}");
  });

  it("returns the default when nothing is stored or the value is corrupt", () => {
    expect(loadRailLayout("missing")).toEqual(defaultRailLayout());
    localStorage.setItem("workspace-rail:broken", "{not json");
    expect(loadRailLayout("broken")).toEqual(defaultRailLayout());
  });
});

describe("isWorkspaceRailVisible", () => {
  it("requires a binding and refuses pending, demo, widget and embedded chats", () => {
    expect(isWorkspaceRailVisible({ workspaceConnectionId: "conn-1" })).toBe(
      true,
    );
    expect(isWorkspaceRailVisible({ workspaceConnectionId: null })).toBe(false);
    expect(isWorkspaceRailVisible({})).toBe(false);
    expect(
      isWorkspaceRailVisible({ workspaceConnectionId: "conn-1", isPending: true }),
    ).toBe(false);
    expect(
      isWorkspaceRailVisible({ workspaceConnectionId: "conn-1", demo: true }),
    ).toBe(false);
    expect(
      isWorkspaceRailVisible({ workspaceConnectionId: "conn-1", widget: true }),
    ).toBe(false);
    expect(
      isWorkspaceRailVisible({ workspaceConnectionId: "conn-1", embedded: true }),
    ).toBe(false);
  });
});
