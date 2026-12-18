// =============================================================================
// Workspace Files tab tests (Issue #734)
// =============================================================================
// Acceptance coverage for the lazy workspace tree: one list request per
// expansion, named error lines, hidden entries, in-place reload, truncation,
// empty / all-hidden directories, keyboard navigation and the preview hook.
// The #733 file API and the #732 connection lookup are mocked.
// =============================================================================

import { FileOutlined } from "@ant-design/icons";
import {
  act,
  cleanup,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceRail } from "../rail/WorkspaceRail";
import {
  ComposerReferenceContext,
  type WorkspaceReference,
} from "../reference";
import { registerWorkspaceTab } from "../rail/registry";
import { unregisterPreviewTab } from "../preview";
import { getSessionRailStore } from "../rail/store";
import type { WorkspaceTabDefinition } from "../rail/types";
import type {
  SessionFileEntry,
  SessionFileListing,
} from "../../../services/workspaces";

const workspaceMocks = vi.hoisted(() => ({
  getWorkspace: vi.fn(),
  testWorkspace: vi.fn(),
  listSessionFiles: vi.fn(),
  searchSessionFiles: vi.fn(),
  statSessionFile: vi.fn(),
  readSessionFile: vi.fn(),
  readSessionFileBytes: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => workspaceMocks);

function connection() {
  return {
    id: "conn-1",
    tenant_id: "tenant-1",
    owner_user_id: null,
    name: "MyBox",
    host: "devbox.local",
    port: 22,
    ssh_user: "phalo",
    root_path: "/srv/repo",
    host_key_fingerprint: null,
    enabled: true,
    review_mode: "destructive",
    max_session_access: "workspace",
    shared: false,
    can_manage: true,
    has_credential: true,
    credential_fingerprint: null,
    last_used_at: null,
    last_error: null,
    helper_version: "1.0.0",
    helper_protocol: "phub-remote/3",
    helper_sha256: null,
    helper_installed_at: null,
    helper_checked_at: null,
    helper_expected_version: "1.0.0",
    helper_expected_protocol: "phub-remote/3",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };
}

function file(name: string, size: number | null = 1): SessionFileEntry {
  return { name, type: "file", size };
}

function directory(name: string): SessionFileEntry {
  return { name, type: "directory", size: null };
}

function other(name: string): SessionFileEntry {
  return { name, type: "other", size: null };
}

function listing(
  path: string,
  entries: SessionFileEntry[],
  overrides: Partial<SessionFileListing> = {},
): SessionFileListing {
  return {
    path,
    absolute_path: `/srv/repo/app${path ? `/${path}` : ""}`,
    entries,
    truncated: false,
    ...overrides,
  };
}

type ListingMap = Record<string, SessionFileListing | Error>;

function useListings(map: ListingMap) {
  workspaceMocks.listSessionFiles.mockImplementation(
    async (_sessionId: string, path = "") => {
      const value = map[path];
      if (value instanceof Error) throw value;
      return value ?? listing(path, []);
    },
  );
}

function listCalls(path: string): number {
  return workspaceMocks.listSessionFiles.mock.calls.filter(
    (call) => (call[1] ?? "") === path,
  ).length;
}

const unregisters: Array<() => void> = [];
let sessionCounter = 0;

function newSessionId(): string {
  sessionCounter += 1;
  return `files-session-${sessionCounter}`;
}

function registerPreviewTab() {
  const definition: WorkspaceTabDefinition = {
    id: "@test/files-preview",
    kind: "preview",
    title: () => "Preview",
    icon: <FileOutlined />,
    guide: { order: 19, description: "Read a file without editing it" },
    render: (params) => (
      <div data-testid="preview-body">{String(params.path ?? "")}</div>
    ),
  };
  unregisters.push(registerWorkspaceTab(definition));
}

function openFilesTab(sessionId: string) {
  const store = getSessionRailStore(sessionId);
  store.openTab("files", {});
  return store;
}

function renderRailWithComposer(
  sessionId: string,
  insertReference: (ref: WorkspaceReference) => void,
) {
  return render(
    <ComposerReferenceContext.Provider value={{ insertReference }}>
      <WorkspaceRail
        sessionId={sessionId}
        workspaceConnectionId="conn-1"
        workspaceName="MyBox"
        workspacePath="app"
      />
    </ComposerReferenceContext.Provider>,
  );
}

function renderRail(
  sessionId: string,
  workspaceConnectionId: string | null = "conn-1",
) {
  return render(
    <WorkspaceRail
      sessionId={sessionId}
      workspaceConnectionId={workspaceConnectionId}
      workspaceName="MyBox"
      workspacePath="app"
    />,
  );
}

beforeEach(() => {
  localStorage.clear();
  workspaceMocks.getWorkspace.mockReset();
  workspaceMocks.getWorkspace.mockResolvedValue(connection());
  workspaceMocks.testWorkspace.mockReset();
  workspaceMocks.listSessionFiles.mockReset();
  workspaceMocks.listSessionFiles.mockResolvedValue(listing("", []));
  workspaceMocks.searchSessionFiles.mockReset();
  workspaceMocks.searchSessionFiles.mockResolvedValue({
    matches: [],
    truncated: false,
    incomplete: false,
    limit: 500,
  });
  workspaceMocks.statSessionFile.mockReset();
  workspaceMocks.readSessionFile.mockReset();
  // The real Preview tab (#736) can now open when a file row is clicked; a
  // safe empty page keeps these Files-tab tests from tripping over it.
  workspaceMocks.readSessionFile.mockResolvedValue({
    path: "",
    offset: 1,
    text: "",
    lines: 0,
    eof: true,
    version: "v1",
    total_lines: 0,
    size: 0,
  });
  workspaceMocks.readSessionFileBytes.mockReset();
});

afterEach(() => {
  cleanup();
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

describe("FilesTab — lazy tree requests", () => {
  it("lists a directory once per expansion, re-lists after collapse, and leaves siblings alone", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src"), directory("docs")]),
      src: listing("src", [file("main.ts")]),
      docs: listing("docs", [file("guide.md")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    await screen.findByTestId("workspace-files-row-src");
    expect(listCalls("")).toBe(1);
    expect(listCalls("src")).toBe(0);

    await user.click(screen.getByTestId("workspace-files-row-src"));
    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
    expect(listCalls("src")).toBe(1);
    expect(listCalls("")).toBe(1);

    await user.click(screen.getByTestId("workspace-files-row-src"));
    expect(
      screen.queryByTestId("workspace-files-row-src/main.ts"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-files-row-src"));
    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
    expect(listCalls("src")).toBe(2);

    // Expanding the sibling must not re-list the already-expanded level.
    await user.click(screen.getByTestId("workspace-files-row-docs"));
    expect(
      await screen.findByTestId("workspace-files-row-docs/guide.md"),
    ).toBeInTheDocument();
    expect(listCalls("docs")).toBe(1);
    expect(listCalls("src")).toBe(2);
    expect(listCalls("")).toBe(1);
  });

  it("restores still-extant expanded descendants when a collapsed directory reopens", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("a")]),
      a: listing("a", [directory("b")]),
      "a/b": listing("a/b", [file("c.txt")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    await user.click(await screen.findByTestId("workspace-files-row-a"));
    await user.click(await screen.findByTestId("workspace-files-row-a/b"));
    expect(
      await screen.findByTestId("workspace-files-row-a/b/c.txt"),
    ).toBeInTheDocument();
    expect(listCalls("a")).toBe(1);
    expect(listCalls("a/b")).toBe(1);

    await user.click(screen.getByTestId("workspace-files-row-a"));
    expect(
      screen.queryByTestId("workspace-files-row-a/b"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-files-row-a"));
    expect(
      await screen.findByTestId("workspace-files-row-a/b/c.txt"),
    ).toBeInTheDocument();
    expect(listCalls("a")).toBe(2);
    expect(listCalls("a/b")).toBe(2);
  });
});

describe("FilesTab — error, empty and truncated states", () => {
  it.each(["outside_workspace", "not_found"])(
    "draws the named %s error line for a nested expansion without crashing",
    async (code) => {
      const user = userEvent.setup();
      const sessionId = newSessionId();
      useListings({
        "": listing("", [directory("src")]),
        src: listing("src", [directory("nested")]),
        "src/nested": Object.assign(new Error("path refused"), {
          status: 400,
          code,
        }),
      });
      openFilesTab(sessionId);
      renderRail(sessionId);

      await user.click(await screen.findByTestId("workspace-files-row-src"));
      await user.click(
        await screen.findByTestId("workspace-files-row-src/nested"),
      );

      const line = await screen.findByTestId("workspace-files-error");
      expect(line).toHaveAttribute("data-path", "src/nested");
      expect(line).toHaveAttribute("data-code", code);
      expect(line).toHaveTextContent(code);
      expect(line).toHaveTextContent(
        code === "not_found" ? "does not exist" : "outside the workspace",
      );
      expect(
        screen.getByTestId("workspace-files-row-src/nested"),
      ).toBeInTheDocument();
    },
  );

  it.each([
    ["connection_disabled", /disabled/i, /connection_disabled/],
    ["timeout", /unreachable/i, /timeout/],
  ])(
    "shows the %s line with a retry that re-lists the root",
    async (code, wording, codePattern) => {
      const user = userEvent.setup();
      const sessionId = newSessionId();
      useListings({
        "": Object.assign(new Error("failed"), { status: 409, code }),
      });
      openFilesTab(sessionId);
      renderRail(sessionId);

      const line = await screen.findByTestId("workspace-files-error");
      expect(line).toHaveAttribute("data-code", code);
      expect(line).toHaveTextContent(wording);
      expect(line).toHaveTextContent(codePattern);
      expect(listCalls("")).toBe(1);

      useListings({ "": listing("", [file("README.md")]) });
      await user.click(screen.getByTestId("workspace-files-retry"));
      expect(
        await screen.findByTestId("workspace-files-row-README.md"),
      ).toBeInTheDocument();
      await waitFor(() => expect(listCalls("")).toBe(2));
    },
  );

  it("shows the truncation marker and still draws the entries it got", async () => {
    const sessionId = newSessionId();
    useListings({
      "": listing("", [file("a.txt"), file("b.txt")], { truncated: true }),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    expect(await screen.findByTestId("workspace-files-truncated")).toHaveTextContent(
      /cut off/i,
    );
    expect(screen.getByTestId("workspace-files-row-a.txt")).toBeInTheDocument();
    expect(screen.getByTestId("workspace-files-row-b.txt")).toBeInTheDocument();
  });

  it("draws an explicit empty line for an empty directory", async () => {
    const sessionId = newSessionId();
    useListings({ "": listing("", []) });
    openFilesTab(sessionId);
    renderRail(sessionId);

    expect(await screen.findByTestId("workspace-files-empty")).toHaveTextContent(
      "This directory is empty.",
    );
    expect(screen.queryByRole("treeitem")).not.toBeInTheDocument();
  });
});

describe("FilesTab — hidden entries", () => {
  it("hides and shows dotfiles with the aria-pressed toggle without re-listing", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [file("README.md"), file(".env")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    await screen.findByTestId("workspace-files-row-README.md");
    expect(
      screen.queryByTestId("workspace-files-row-.env"),
    ).not.toBeInTheDocument();
    const toggle = screen.getByTestId("workspace-files-hidden-toggle");
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(listCalls("")).toBe(1);

    await user.click(toggle);
    expect(
      await screen.findByTestId("workspace-files-row-.env"),
    ).toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    expect(listCalls("")).toBe(1);

    await user.click(toggle);
    expect(
      screen.queryByTestId("workspace-files-row-.env"),
    ).not.toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(listCalls("")).toBe(1);
  });

  it("draws the all-hidden line when every entry is a dotfile and hidden entries are off", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [file(".env"), directory(".git")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    expect(
      await screen.findByTestId("workspace-files-all-hidden"),
    ).toHaveTextContent(/hidden entries are not shown/i);
    expect(
      screen.queryByTestId("workspace-files-row-.env"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-files-hidden-toggle"));
    expect(
      await screen.findByTestId("workspace-files-row-.env"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-all-hidden"),
    ).not.toBeInTheDocument();
  });
});

describe("FilesTab — reload, persistence and the shell", () => {
  it("reload refreshes root and expanded levels in place, keeping the current row marked", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src")]),
      src: listing("src", [file("main.ts")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    await user.click(await screen.findByTestId("workspace-files-row-src"));
    const mainRow = await screen.findByTestId(
      "workspace-files-row-src/main.ts",
    );
    await user.click(mainRow);
    expect(mainRow).toHaveAttribute("aria-current", "true");
    expect(listCalls("")).toBe(1);
    expect(listCalls("src")).toBe(1);

    const pending = new Map<
      string,
      (value: SessionFileListing) => void
    >();
    workspaceMocks.listSessionFiles.mockImplementation(
      (_sessionId: string, path = "") =>
        new Promise<SessionFileListing>((resolve) => {
          pending.set(path, resolve);
        }),
    );

    await user.click(screen.getByTestId("workspace-files-reload"));
    await waitFor(() => {
      expect(listCalls("")).toBe(2);
      expect(listCalls("src")).toBe(2);
    });

    // While the refresh is in flight the old rows stay drawn.
    expect(screen.getByTestId("workspace-files-row-src")).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-row-src/main.ts"),
    ).toHaveAttribute("aria-current", "true");

    await act(async () => {
      pending.get("")!(listing("", [directory("src")]));
      pending.get("src")!(
        listing("src", [file("main.ts"), file("extra.ts")]),
      );
    });

    expect(
      await screen.findByTestId("workspace-files-row-src/extra.ts"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-row-src/main.ts"),
    ).toHaveAttribute("aria-current", "true");
  });

  it("restores the tab, expanded levels and re-lists visible levels after a page reload", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src")]),
      src: listing("src", [file("main.ts")]),
    });
    openFilesTab(sessionId);
    const first = renderRail(sessionId);

    await user.click(await screen.findByTestId("workspace-files-row-src"));
    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
    expect(listCalls("")).toBe(1);
    expect(listCalls("src")).toBe(1);

    const stored = JSON.parse(
      localStorage.getItem(`workspace-rail:${sessionId}`) ?? "null",
    );
    expect(stored.tabs).toHaveLength(1);
    expect(stored.tabs[0].id).toBe("files:{}");
    expect(stored.tabs[0].params.expanded).toEqual(["src"]);

    first.unmount();
    workspaceMocks.listSessionFiles.mockClear();
    renderRail(sessionId);

    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
    expect(listCalls("")).toBe(1);
    expect(listCalls("src")).toBe(1);
  });

  it("shows the workspace root and reserves the search header slot", async () => {
    const sessionId = newSessionId();
    useListings({ "": listing("", [file("README.md")]) });
    openFilesTab(sessionId);
    renderRail(sessionId);

    await screen.findByTestId("workspace-files-row-README.md");
    expect(screen.getByTestId("workspace-files-root")).toHaveTextContent(
      "/srv/repo/app",
    );
    expect(
      screen.getByTestId("workspace-files-search-slot"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
  });

  it("keeps the current row while the rail is collapsed and re-expanded", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({ "": listing("", [file("README.md")]) });
    openFilesTab(sessionId);
    renderRail(sessionId);

    const row = await screen.findByTestId("workspace-files-row-README.md");
    act(() => {
      row.focus();
    });
    expect(row).toHaveAttribute("aria-current", "true");

    await user.click(screen.getByTestId("workspace-rail-collapse"));
    expect(
      screen.queryByTestId("workspace-files-tree"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    expect(
      await screen.findByTestId("workspace-files-row-README.md"),
    ).toHaveAttribute("aria-current", "true");
  });

  it("does not render the rail or the tree when the session has no workspace bound", () => {
    const sessionId = newSessionId();
    useListings({ "": listing("", [file("README.md")]) });
    openFilesTab(sessionId);
    renderRail(sessionId, null);

    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-tab"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-tree"),
    ).not.toBeInTheDocument();
    expect(workspaceMocks.listSessionFiles).not.toHaveBeenCalled();
  });

  it("renders an 'other' entry greyed and non-clickable", async () => {
    const user = userEvent.setup();
    registerPreviewTab();
    const sessionId = newSessionId();
    useListings({ "": listing("", [other("fifo"), file("README.md")]) });
    const store = openFilesTab(sessionId);
    renderRail(sessionId);

    const row = await screen.findByTestId("workspace-files-row-fifo");
    expect(row).toHaveAttribute("aria-disabled", "true");
    await user.click(row);
    expect(
      store.getSnapshot().tabs.filter((tab) => tab.kind === "preview"),
    ).toHaveLength(0);
    expect(screen.queryByTestId("preview-body")).not.toBeInTheDocument();
  });
});

describe("FilesTab — keyboard and preview hook", () => {
  it("moves between rows with arrow keys and toggles directories with Enter/Space", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src"), file("README.md")]),
      src: listing("src", [file("main.ts")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    const srcRow = await screen.findByTestId("workspace-files-row-src");
    act(() => {
      srcRow.focus();
    });
    expect(srcRow).toHaveAttribute("aria-current", "true");

    await user.keyboard("{ArrowDown}");
    expect(
      screen.getByTestId("workspace-files-row-README.md"),
    ).toHaveFocus();
    expect(
      screen.getByTestId("workspace-files-row-README.md"),
    ).toHaveAttribute("aria-current", "true");

    await user.keyboard("{ArrowUp}");
    expect(srcRow).toHaveFocus();
    expect(srcRow).toHaveAttribute("aria-current", "true");

    await user.keyboard("{Enter}");
    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();

    await user.keyboard(" ");
    expect(
      screen.queryByTestId("workspace-files-row-src/main.ts"),
    ).not.toBeInTheDocument();

    await user.keyboard("{Enter}");
    expect(
      await screen.findByTestId("workspace-files-row-src/main.ts"),
    ).toBeInTheDocument();
  });

  it("marks the current file row with aria-current and opens preview on Enter", async () => {
    const user = userEvent.setup();
    registerPreviewTab();
    const sessionId = newSessionId();
    useListings({ "": listing("", [file("README.md")]) });
    const store = openFilesTab(sessionId);
    renderRail(sessionId);

    const row = await screen.findByTestId("workspace-files-row-README.md");
    act(() => {
      row.focus();
    });
    expect(row).toHaveAttribute("aria-current", "true");

    await user.keyboard("{Enter}");
    expect(await screen.findByTestId("preview-body")).toHaveTextContent(
      "README.md",
    );
    expect(
      store
        .getSnapshot()
        .tabs.some(
          (tab) =>
            tab.kind === "preview" && tab.params.path === "README.md",
        ),
    ).toBe(true);
  });

  it("no-ops gracefully when no preview tab is registered", async () => {
    // Issue #736 registers the real Preview tab, so this Files-tab guard is
    // pinned by temporarily removing that definition (restored afterwards).
    const restorePreview = unregisterPreviewTab();
    try {
      const user = userEvent.setup();
      const sessionId = newSessionId();
      useListings({ "": listing("", [file("README.md")]) });
      const store = openFilesTab(sessionId);
      renderRail(sessionId);

      const row = await screen.findByTestId("workspace-files-row-README.md");
      await user.click(row);

      expect(
        store.getSnapshot().tabs.filter((tab) => tab.kind === "preview"),
      ).toHaveLength(0);
      expect(screen.getByTestId("workspace-files-tree")).toBeInTheDocument();
      expect(row).toHaveAttribute("aria-current", "true");
    } finally {
      restorePreview();
    }
  });
});

// ---------------------------------------------------------------------------
// Issue #754 — referencing a row in the message box
// ---------------------------------------------------------------------------

describe("FilesTab — reference in the message (Issue #754)", () => {
  it("shows no reference action and ignores R without a composer", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src"), file("README.md")]),
      src: listing("src", [file("main.ts")]),
    });
    openFilesTab(sessionId);
    renderRail(sessionId);

    const row = await screen.findByTestId("workspace-files-row-README.md");
    expect(
      screen.queryByTestId("workspace-files-reference-README.md"),
    ).not.toBeInTheDocument();

    row.focus();
    await user.keyboard("r");
    // Nothing opened, nothing toggled, no crash.
    expect(screen.getByTestId("workspace-files-tree")).toBeInTheDocument();
    expect(getSessionRailStore(sessionId).getSnapshot().tabs).toHaveLength(1);
  });

  it("references a file and a folder from the row button without opening them", async () => {
    const user = userEvent.setup();
    const insertReference = vi.fn();
    const sessionId = newSessionId();
    useListings({
      "": listing("", [directory("src"), file("README.md")]),
      src: listing("src", [file("main.ts")]),
    });
    openFilesTab(sessionId);
    const store = getSessionRailStore(sessionId);
    renderRailWithComposer(sessionId, insertReference);

    await user.click(
      await screen.findByTestId("workspace-files-reference-README.md"),
    );
    expect(insertReference).toHaveBeenCalledTimes(1);
    expect(insertReference).toHaveBeenCalledWith({
      path: "README.md",
      type: "file",
    });
    // Clicking the action must not also activate the row.
    expect(
      store.getSnapshot().tabs.filter((tab) => tab.kind === "preview"),
    ).toHaveLength(0);

    await user.click(screen.getByTestId("workspace-files-reference-src"));
    expect(insertReference).toHaveBeenLastCalledWith({
      path: "src",
      type: "directory",
    });
    // The folder stayed collapsed: the action did not toggle it.
    expect(listCalls("src")).toBe(0);
  });

  it("references the focused row with the R key", async () => {
    const user = userEvent.setup();
    const insertReference = vi.fn();
    const sessionId = newSessionId();
    useListings({ "": listing("", [file("README.md"), file("notes.txt")]) });
    openFilesTab(sessionId);
    renderRailWithComposer(sessionId, insertReference);

    const row = await screen.findByTestId("workspace-files-row-notes.txt");
    row.focus();
    await user.keyboard("r");

    expect(insertReference).toHaveBeenCalledTimes(1);
    expect(insertReference).toHaveBeenCalledWith({
      path: "notes.txt",
      type: "file",
    });
  });

  it("references a search result row with its button and the R key", async () => {
    const user = userEvent.setup();
    const insertReference = vi.fn();
    workspaceMocks.searchSessionFiles.mockResolvedValue({
      matches: [
        { path: "src/app.ts", type: "file" },
        { path: "src", type: "directory" },
      ],
      truncated: false,
      incomplete: false,
      limit: 500,
    });
    useListings({ "": listing("", [directory("src")]) });
    const sessionId = newSessionId();
    openFilesTab(sessionId);
    renderRailWithComposer(sessionId, insertReference);

    await user.click(
      await screen.findByTestId("workspace-files-search-toggle"),
    );
    await user.type(
      screen.getByTestId("workspace-files-search-input"),
      "app",
    );

    await user.click(
      await screen.findByTestId(
        "workspace-files-search-reference-src/app.ts",
      ),
    );
    expect(insertReference).toHaveBeenCalledWith({
      path: "src/app.ts",
      type: "file",
    });

    const directoryRow = screen.getByTestId("workspace-files-search-row-src");
    directoryRow.focus();
    await user.keyboard("r");
    expect(insertReference).toHaveBeenLastCalledWith({
      path: "src",
      type: "directory",
    });
  });
});
