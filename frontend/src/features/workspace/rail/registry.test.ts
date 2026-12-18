// =============================================================================
// Workspace tab registry unit tests (Issue #732)
// =============================================================================

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  getWorkspaceTabByKind,
  listOpenableWorkspaceKinds,
  listWorkspaceKinds,
  listWorkspaceTabs,
  registerWorkspaceTab,
  safeTabTitle,
  subscribeWorkspaceTabs,
} from "./registry";
import type {
  RegisteredWorkspaceTab,
  WorkspaceTabDefinition,
} from "./types";

const unregisters: Array<() => void> = [];

function register(
  definition: Partial<WorkspaceTabDefinition> & { id: string; kind: string },
): () => void {
  const full = {
    title: () => definition.kind,
    icon: null,
    render: () => null,
    ...definition,
  } as WorkspaceTabDefinition;
  const off = registerWorkspaceTab(full);
  unregisters.push(off);
  return off;
}

afterEach(() => {
  while (unregisters.length > 0) unregisters.pop()?.();
});

describe("registerWorkspaceTab", () => {
  it("rejects an empty id or kind", () => {
    expect(() =>
      registerWorkspaceTab({
        id: " ",
        kind: "files",
        title: () => "Files",
        icon: null,
        render: () => null,
      }),
    ).toThrow(/'id' must not be empty/);
    expect(() =>
      registerWorkspaceTab({
        id: "@phub/files",
        kind: "",
        title: () => "Files",
        icon: null,
        render: () => null,
      }),
    ).toThrow(/'kind' must not be empty/);
  });

  it("replaces a definition registered under the same id instead of duplicating it", () => {
    register({ id: "@phub/files", kind: "files", title: () => "First" });
    register({ id: "@phub/files", kind: "files", title: () => "Second" });

    const mine = listWorkspaceTabs().filter((d) => d.id === "@phub/files");
    expect(mine).toHaveLength(1);
    expect(safeTabTitle(mine[0])).toBe("Second");
  });

  it("removes the definition when its unregister function is called, and is idempotent", () => {
    const off = register({ id: "@phub/temp", kind: "temp" });
    expect(listWorkspaceTabs().some((d) => d.id === "@phub/temp")).toBe(true);

    off();
    off();
    expect(listWorkspaceTabs().some((d) => d.id === "@phub/temp")).toBe(false);
  });

  it("notifies subscribers on registration and unregistration", () => {
    const listener = vi.fn();
    const off = subscribeWorkspaceTabs(listener);
    const remove = register({ id: "@phub/notify", kind: "notify" });
    remove();
    off();
    expect(listener).toHaveBeenCalledTimes(2);
  });

  it("keeps a stable, frozen snapshot until the registry changes", () => {
    const before = listWorkspaceTabs();
    expect(listWorkspaceTabs()).toBe(before);
    expect(Object.isFrozen(before)).toBe(true);

    register({ id: "@phub/snapshot", kind: "snapshot" });
    expect(listWorkspaceTabs()).not.toBe(before);
  });

  it("orders definitions by guide order, then kind, then id", () => {
    register({ id: "@t/b", kind: "zeta" });
    register({
      id: "@t/a",
      kind: "alpha",
      guide: { order: 20, description: "alpha" },
    });
    register({
      id: "@t/c",
      kind: "beta",
      guide: { order: 10, description: "beta" },
    });

    const ids = listWorkspaceTabs().map((d) => d.id);
    expect(ids.indexOf("@t/c")).toBeLessThan(ids.indexOf("@t/a"));
    expect(ids.indexOf("@t/a")).toBeLessThan(ids.indexOf("@t/b"));
  });
});

describe("getWorkspaceTabByKind / listWorkspaceKinds", () => {
  it("resolves a kind to the lowest (guide order, id) owner", () => {
    register({ id: "@t/files-b", kind: "files" });
    register({
      id: "@t/files-a",
      kind: "files",
      guide: { order: 5, description: "files" },
    });

    expect(getWorkspaceTabByKind("files")?.id).toBe("@t/files-a");
    expect(getWorkspaceTabByKind("nope")).toBeUndefined();
  });

  it("lists one representative definition per kind", () => {
    register({ id: "@t/files-1", kind: "files" });
    register({ id: "@t/files-2", kind: "files" });
    register({ id: "@t/terminal", kind: "terminal" });

    const kinds = listWorkspaceKinds().map((d) => d.kind);
    expect(kinds.filter((k) => k === "files")).toHaveLength(1);
    expect(kinds).toContain("terminal");
  });

  it("keeps an optional bodyLayout on the definition (Issue #766)", () => {
    register({ id: "@t/terminal", kind: "terminal", bodyLayout: "fill" });
    register({ id: "@t/files", kind: "files" });

    expect(getWorkspaceTabByKind("terminal")?.bodyLayout).toBe("fill");
    // No bodyLayout => the panel keeps scrolling (the default).
    expect(getWorkspaceTabByKind("files")?.bodyLayout).toBeUndefined();
  });
});

describe("listOpenableWorkspaceKinds (Issue #769)", () => {
  it("returns only guide-bearing kinds", () => {
    register({
      id: "@t/files-open",
      kind: "files",
      guide: { order: 10, description: "Browse the session workspace." },
    });
    register({ id: "@t/preview-closed", kind: "preview" });

    const kinds = listOpenableWorkspaceKinds().map((d) => d.kind);
    expect(kinds).toContain("files");
    expect(kinds).not.toContain("preview");
  });

  it("lists one entry per kind in guide order", () => {
    register({
      id: "@t/terminal-open",
      kind: "terminal",
      guide: { order: 20, description: "terminal" },
    });
    register({
      id: "@t/files-open",
      kind: "files",
      guide: { order: 10, description: "files" },
    });

    const kinds = listOpenableWorkspaceKinds().map((d) => d.kind);
    expect(kinds).toEqual(["files", "terminal"]);
  });
});

describe("safeTabTitle", () => {
  const base = {
    id: "@t/x",
    kind: "preview",
    icon: null,
    render: () => null,
  } as unknown as RegisteredWorkspaceTab;

  it("uses the title when it produces a non-empty string", () => {
    expect(safeTabTitle({ ...base, title: () => "Preview" })).toBe("Preview");
  });

  it("falls back to the kind when the title throws or returns nothing", () => {
    expect(
      safeTabTitle({
        ...base,
        title: () => {
          throw new Error("needs params");
        },
      }),
    ).toBe("preview");
    expect(safeTabTitle({ ...base, title: () => "" })).toBe("preview");
  });
});
