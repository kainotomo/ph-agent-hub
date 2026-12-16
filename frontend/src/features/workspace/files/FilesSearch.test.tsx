// =============================================================================
// Workspace Files tab search tests (Issue #735)
// =============================================================================
// Acceptance coverage for the search field, its one-in-flight request handling,
// the pruned result tree and highlights, the live result count, empty-result
// filter explanations, truncation/incompleteness lines, tree state restoration
// on clear, the floating rules panel (draft/save/restore/validation/focus and
// Escape), the classified failure with Retry, per-root hidden preferences and
// the field text's tab-lifetime-only lifetime.
// =============================================================================

import { FileOutlined } from "@ant-design/icons";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceRail } from "../rail/WorkspaceRail";
import { registerWorkspaceTab } from "../rail/registry";
import { getSessionRailStore } from "../rail/store";
import type { WorkspaceTabDefinition } from "../rail/types";
import type {
  SessionFileEntry,
  SessionFileListing,
  SessionFileSearchOptions,
  SessionFileSearchResult,
} from "../../../services/workspaces";
import { searchPreferencesStorageKey } from "./searchRules";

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

const ROOT = "/srv/repo/app";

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

function listing(
  path: string,
  entries: SessionFileEntry[],
  overrides: Partial<SessionFileListing> = {},
): SessionFileListing {
  return {
    path,
    absolute_path: `${ROOT}${path ? `/${path}` : ""}`,
    entries,
    truncated: false,
    ...overrides,
  };
}

function searchResult(
  matches: SessionFileSearchResult["matches"] = [],
  overrides: Partial<SessionFileSearchResult> = {},
): SessionFileSearchResult {
  return {
    matches,
    truncated: false,
    incomplete: false,
    limit: 500,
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

interface SearchCall {
  sessionId: string;
  options: SessionFileSearchOptions;
  resolve: (result: SessionFileSearchResult) => void;
  reject: (error: unknown) => void;
}

function deferredSearches(): SearchCall[] {
  const calls: SearchCall[] = [];
  workspaceMocks.searchSessionFiles.mockImplementation(
    (sessionId: string, options: SessionFileSearchOptions) =>
      new Promise<SessionFileSearchResult>((resolve, reject) => {
        calls.push({ sessionId, options, resolve, reject });
      }),
  );
  return calls;
}

function searchCalls(): Array<[string, SessionFileSearchOptions]> {
  return workspaceMocks.searchSessionFiles.mock.calls as Array<
    [string, SessionFileSearchOptions]
  >;
}

const unregisters: Array<() => void> = [];
let sessionCounter = 0;

function newSessionId(): string {
  sessionCounter += 1;
  return `search-session-${sessionCounter}`;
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

function renderRail(sessionId: string) {
  return render(
    <WorkspaceRail
      sessionId={sessionId}
      workspaceConnectionId="conn-1"
      workspaceName="MyBox"
      workspacePath="app"
    />,
  );
}

async function openSearch(sessionId: string) {
  openFilesTab(sessionId);
  renderRail(sessionId);
  // Wait for the listing so the real workspace root (and its preference key)
  // is known before the search field is used.
  await waitFor(() =>
    expect(screen.getByTestId("workspace-files-root")).toHaveTextContent(ROOT),
  );
  const user = userEvent.setup();
  await user.click(screen.getByTestId("workspace-files-search-toggle"));
  const input = await screen.findByRole("searchbox");
  return { input, user };
}

beforeEach(() => {
  localStorage.clear();
  workspaceMocks.getWorkspace.mockReset();
  workspaceMocks.getWorkspace.mockResolvedValue(connection());
  workspaceMocks.testWorkspace.mockReset();
  workspaceMocks.listSessionFiles.mockReset();
  workspaceMocks.listSessionFiles.mockResolvedValue(listing("", []));
  workspaceMocks.searchSessionFiles.mockReset();
  workspaceMocks.searchSessionFiles.mockResolvedValue(searchResult());
  workspaceMocks.statSessionFile.mockReset();
  workspaceMocks.readSessionFile.mockReset();
  workspaceMocks.readSessionFileBytes.mockReset();
  // The real Preview tab (#736) can now open when a result row is opened.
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
});

afterEach(() => {
  cleanup();
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

function basicListing() {
  useListings({
    "": listing("", [file("README.md")]),
  });
}

describe("FilesTab search — requests and results", () => {
  it("issues one search per query, aborts the previous one and discards its late answer", async () => {
    basicListing();
    const { input } = await openSearch(newSessionId());
    const calls = deferredSearches();

    fireEvent.change(input, { target: { value: "first" } });
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].options.query).toBe("first");
    expect(calls[0].options.signal?.aborted).toBe(false);

    fireEvent.change(input, { target: { value: "second" } });
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[0].options.signal?.aborted).toBe(true);
    expect(calls[1].options.query).toBe("second");
    expect(calls[1].options.signal?.aborted).toBe(false);

    await act(async () => {
      calls[1].resolve(searchResult([{ path: "second.ts", type: "file" }]));
    });
    expect(
      await screen.findByTestId("workspace-files-search-row-second.ts"),
    ).toBeInTheDocument();

    // The aborted request answers late: it must not replace the newer result.
    await act(async () => {
      calls[0].resolve(searchResult([{ path: "stale", type: "file" }]));
    });
    expect(
      screen.queryByTestId("workspace-files-search-row-stale"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-search-row-second.ts"),
    ).toBeInTheDocument();
  });

  it("prunes the result tree to matches, highlights names case-insensitively and announces the count", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([
        { path: "src/Main.ts", type: "file" },
        { path: "src/main.test.ts", type: "file" },
      ]),
    );
    const { input } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "MAIN" } });

    const row = await screen.findByTestId(
      "workspace-files-search-row-src/Main.ts",
    );
    // Ancestor directory level derived from the match path.
    expect(
      screen.getByTestId("workspace-files-search-row-src"),
    ).toHaveAttribute("data-type", "directory");
    const highlight = within(row).getByTestId(
      "workspace-files-search-highlight",
    );
    expect(highlight).toHaveTextContent("Main");
    expect(highlight.tagName).toBe("MARK");

    const status = screen.getByTestId("workspace-files-search-status");
    expect(status).toHaveAttribute("role", "status");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveTextContent("Results: 2");
  });

  it("highlights nothing across names for a path query", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "src/main.ts", type: "file" }]),
    );
    const { input } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "src/main" } });
    const row = await screen.findByTestId(
      "workspace-files-search-row-src/main.ts",
    );
    expect(
      within(row).queryByTestId("workspace-files-search-highlight"),
    ).not.toBeInTheDocument();
  });

  it("keeps the previous results drawn while a newer search runs", async () => {
    basicListing();
    const { input } = await openSearch(newSessionId());
    workspaceMocks.searchSessionFiles.mockResolvedValueOnce(
      searchResult([{ path: "first.ts", type: "file" }]),
    );
    fireEvent.change(input, { target: { value: "first" } });
    await screen.findByTestId("workspace-files-search-row-first.ts");

    const calls = deferredSearches();
    fireEvent.change(input, { target: { value: "second" } });
    await waitFor(() => expect(calls).toHaveLength(1));
    // Old row is still there while the new answer is in flight, with a busy
    // results region and a spinner.
    expect(
      screen.getByTestId("workspace-files-search-row-first.ts"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-search-results"),
    ).toHaveAttribute("aria-busy", "true");
    expect(
      screen.getByTestId("workspace-files-search-spinner"),
    ).toBeInTheDocument();

    await act(async () => {
      calls[0].resolve(searchResult([{ path: "second.ts", type: "file" }]));
    });
    expect(
      await screen.findByTestId("workspace-files-search-row-second.ts"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-search-row-first.ts"),
    ).not.toBeInTheDocument();
  });

  it("names the active filters in an empty result", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(searchResult());
    const { input } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "nothing" } });
    const empty = await screen.findByTestId("workspace-files-search-empty");
    expect(empty).toHaveTextContent(/No matches/);
    expect(empty).toHaveTextContent(/hidden entries are not shown/i);
    expect(empty).toHaveTextContent(/excluded files and directories/i);
    expect(empty).toHaveTextContent(/\.gitignore/);
    expect(screen.getByTestId("workspace-files-search-status")).toHaveTextContent(
      "Results: 0",
    );
  });

  it("draws distinct truncation and incompleteness lines", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "a.txt", type: "file" }], {
        truncated: true,
        incomplete: true,
        limit: 1,
      }),
    );
    const { input } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "a" } });
    const truncated = await screen.findByTestId(
      "workspace-files-search-truncated",
    );
    const incomplete = screen.getByTestId(
      "workspace-files-search-incomplete",
    );
    expect(truncated).toHaveTextContent(/first 1 results/i);
    expect(truncated).toHaveTextContent(/truncated/i);
    expect(incomplete).toHaveTextContent(/incomplete/i);
    expect(incomplete).not.toBe(truncated);
  });

  it("draws a classified failure with Retry and reruns the same query", async () => {
    basicListing();
    let calls = 0;
    workspaceMocks.searchSessionFiles.mockImplementation(
      async (_sessionId: string, _options: SessionFileSearchOptions) => {
        calls += 1;
        if (calls === 1) {
          throw Object.assign(new Error("timed out"), { code: "timeout" });
        }
        return searchResult([{ path: "a.txt", type: "file" }]);
      },
    );
    const { input, user } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "a" } });
    const error = await screen.findByTestId("workspace-files-search-error");
    expect(error).toHaveAttribute("data-code", "timeout");
    expect(error).toHaveTextContent(/unreachable/i);
    expect(error).toHaveTextContent(/timeout/);
    expect(
      screen.queryByTestId("workspace-files-search-empty"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-files-search-retry"));
    expect(
      await screen.findByTestId("workspace-files-search-row-a.txt"),
    ).toBeInTheDocument();
    expect(calls).toBe(2);
    expect(searchCalls()[1][1].query).toBe("a");
  });

  it("restores the tree's expansion, scroll position and current row after clearing", async () => {
    useListings({
      "": listing("", [directory("src")]),
      src: listing("src", [file("main.ts")]),
    });
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "other.txt", type: "file" }]),
    );
    const sessionId = newSessionId();
    const { input, user } = await openSearch(sessionId);

    await user.click(screen.getByTestId("workspace-files-row-src"));
    const mainRow = await screen.findByTestId(
      "workspace-files-row-src/main.ts",
    );
    act(() => mainRow.focus());
    expect(mainRow).toHaveAttribute("aria-current", "true");
    const tree = screen.getByTestId("workspace-files-tree");
    tree.scrollTop = 140;
    fireEvent.scroll(tree);

    fireEvent.change(input, { target: { value: "other" } });
    await screen.findByTestId("workspace-files-search-row-other.txt");

    await user.click(screen.getByTestId("workspace-files-search-clear"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-files-search-input")).toHaveValue(
        "",
      ),
    );
    expect(
      screen.getByTestId("workspace-files-row-src/main.ts"),
    ).toHaveAttribute("aria-current", "true");
    expect(screen.getByTestId("workspace-files-tree")).not.toHaveAttribute(
      "hidden",
    );
    expect(tree.scrollTop).toBe(140);
    expect(screen.getByTestId("workspace-files-row-src/main.ts")).toBeVisible();
  });
});

describe("FilesTab search — keyboard", () => {
  it("moves from the field through result rows and opens a file preview with Enter", async () => {
    registerPreviewTab();
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "src/app.ts", type: "file" }]),
    );
    const { input, user } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "app" } });
    await screen.findByTestId("workspace-files-search-row-src/app.ts");

    input.focus();
    await user.keyboard("{ArrowDown}");
    expect(
      screen.getByTestId("workspace-files-search-row-src"),
    ).toHaveFocus();
    await user.keyboard("{ArrowUp}");
    expect(input).toHaveFocus();

    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(
      screen.getByTestId("workspace-files-search-row-src/app.ts"),
    ).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(await screen.findByTestId("preview-body")).toHaveTextContent(
      "src/app.ts",
    );
  });
});

describe("FilesTab search — rules panel", () => {
  it("shows restore only while non-default and saves the draft when it closes", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "logs/a.txt", type: "file" }]),
    );
    const sessionId = newSessionId();
    const { input, user } = await openSearch(sessionId);
    fireEvent.change(input, { target: { value: "a" } });
    await waitFor(() => expect(searchCalls().length).toBe(1));
    expect(searchCalls()[0][1].exclude?.[0]).toBe(".git");

    await user.click(screen.getByTestId("workspace-files-search-settings"));
    expect(
      screen.getByTestId("workspace-files-search-rules-panel"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-search-restore-rules"),
    ).not.toBeInTheDocument();

    const ruleInput = screen.getByTestId(
      "workspace-files-search-rule-input",
    );
    await user.type(ruleInput, "logs");
    await user.keyboard("{Enter}");
    expect(
      screen.getByTestId("workspace-files-search-rule-logs"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-search-restore-rules"),
    ).toBeInTheDocument();
    // Draft not saved yet: no storage entry while the panel remains open.
    expect(
      localStorage.getItem(searchPreferencesStorageKey(ROOT)),
    ).toBeNull();

    await user.click(
      screen.getByTestId("workspace-files-search-settings-close"),
    );
    expect(
      screen.queryByTestId("workspace-files-search-rules-panel"),
    ).not.toBeInTheDocument();
    const stored = JSON.parse(
      localStorage.getItem(searchPreferencesStorageKey(ROOT))!,
    );
    expect(stored.rules[0]).toEqual({ path: "logs", enabled: true });
    expect(stored.rules).toHaveLength(20);

    await waitFor(() => expect(searchCalls().length).toBe(2));
    const options = searchCalls()[1][1];
    expect(options.exclude?.[0]).toBe("logs");
    expect(options.exclude).toHaveLength(20);
  });

  it("restores the default list and removes the stored override on close", async () => {
    basicListing();
    const { user } = await openSearch(newSessionId());
    await user.click(screen.getByTestId("workspace-files-search-settings"));
    const ruleInput = screen.getByTestId(
      "workspace-files-search-rule-input",
    );
    await user.type(ruleInput, "logs");
    await user.keyboard("{Enter}");
    expect(
      screen.getByTestId("workspace-files-search-restore-rules"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByTestId("workspace-files-search-restore-rules"),
    );
    expect(
      screen.queryByTestId("workspace-files-search-rule-logs"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-files-search-restore-rules"),
    ).not.toBeInTheDocument();

    await user.click(
      screen.getByTestId("workspace-files-search-settings-close"),
    );
    expect(
      localStorage.getItem(searchPreferencesStorageKey(ROOT)),
    ).toBeNull();
  });

  it("names invalid rules below the add field and surfaces a backend refusal", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockImplementation(
      async (_sessionId: string, options: SessionFileSearchOptions) => {
        if (options.exclude?.includes("logs")) {
          throw Object.assign(
            new Error("Exclusion rules cannot contain glob characters."),
            { code: "invalid_exclude_rule" },
          );
        }
        return searchResult();
      },
    );
    const { input, user } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "a" } });
    await waitFor(() => expect(searchCalls().length).toBe(1));

    await user.click(screen.getByTestId("workspace-files-search-settings"));
    const ruleInput = screen.getByTestId(
      "workspace-files-search-rule-input",
    );
    await user.type(ruleInput, "*.log");
    await user.keyboard("{Enter}");
    expect(
      screen.getByTestId("workspace-files-search-rule-error"),
    ).toHaveTextContent(/wildcards \* \? \[ \] \{ \} !/i);
    expect(
      screen.queryByTestId("workspace-files-search-rule-*.log"),
    ).not.toBeInTheDocument();

    // Blank is refused too.
    await user.clear(ruleInput);
    await user.keyboard("{Enter}");
    expect(
      screen.getByTestId("workspace-files-search-rule-error"),
    ).toHaveTextContent(/Enter a name/i);

    // A rule the client accepts can still be refused by the backend; the
    // failure surfaces below the add field when the panel is reopened.
    await user.type(ruleInput, "logs");
    await user.keyboard("{Enter}");
    await user.click(
      screen.getByTestId("workspace-files-search-settings-close"),
    );
    const error = await screen.findByTestId("workspace-files-search-error");
    expect(error).toHaveAttribute("data-code", "invalid_exclude_rule");
    await user.click(screen.getByTestId("workspace-files-search-settings"));
    expect(
      screen.getByTestId("workspace-files-search-rule-error"),
    ).toHaveTextContent("Exclusion rules cannot contain glob characters.");
  });

  it("saves the respect-ignore choice and sends it with the next search", async () => {
    basicListing();
    const { input, user } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "a" } });
    await waitFor(() => expect(searchCalls().length).toBe(1));
    expect(searchCalls()[0][1].respectGitignore).toBe(true);
    expect(searchCalls()[0][1].includeHidden).toBe(false);

    await user.click(screen.getByTestId("workspace-files-search-settings"));
    const respect = screen.getByTestId(
      "workspace-files-search-respect-ignore",
    );
    expect(respect).toBeChecked();
    await user.click(respect);
    expect(respect).not.toBeChecked();
    await waitFor(() => expect(searchCalls().length).toBe(2));
    expect(searchCalls()[1][1].respectGitignore).toBe(false);
    expect(
      JSON.parse(localStorage.getItem(searchPreferencesStorageKey(ROOT))!),
    ).toEqual({ respectGitignore: false });
  });

  it("closes on Escape and on a press outside without collapsing the rail or losing the query", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "a.txt", type: "file" }]),
    );
    const { input, user } = await openSearch(newSessionId());
    fireEvent.change(input, { target: { value: "a" } });
    await screen.findByTestId("workspace-files-search-row-a.txt");

    await user.click(screen.getByTestId("workspace-files-search-settings"));
    expect(
      screen.getByTestId("workspace-files-search-rules-panel"),
    ).toBeInTheDocument();
    await user.click(screen.getByTestId("workspace-files-search-input"));
    expect(
      screen.queryByTestId("workspace-files-search-rules-panel"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-search-input"),
    ).toHaveValue("a");

    await user.click(screen.getByTestId("workspace-files-search-settings"));
    expect(
      screen.getByTestId("workspace-files-search-rules-panel"),
    ).toBeInTheDocument();
    await user.keyboard("{Escape}");
    // First Escape closes the panel, keeping the query and the rail.
    expect(
      screen.queryByTestId("workspace-files-search-rules-panel"),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    expect(
      screen.getByTestId("workspace-files-search-input"),
    ).toHaveValue("a");

    // Second Escape clears the query, still without collapsing the rail.
    await user.keyboard("{Escape}");
    expect(
      screen.getByTestId("workspace-files-search-input"),
    ).toHaveValue("");
    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
  });
});

describe("FilesTab search — preferences and lifetime", () => {
  it("stores the hidden-entries choice per workspace root under the versioned key", async () => {
    useListings({
      "": listing("", [file("README.md"), file(".env")]),
    });
    const firstSession = newSessionId();
    openFilesTab(firstSession);
    const first = renderRail(firstSession);
    await screen.findByTestId("workspace-files-row-README.md");
    const toggle = screen.getByTestId("workspace-files-hidden-toggle");
    expect(toggle).toHaveAttribute("aria-pressed", "false");

    await userEvent.setup().click(toggle);
    expect(
      await screen.findByTestId("workspace-files-row-.env"),
    ).toBeInTheDocument();
    const key = searchPreferencesStorageKey(ROOT);
    expect(key).toBe(
      `phub.sidebar-files.workspace-search.v1:${encodeURIComponent(ROOT)}`,
    );
    expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
      showHidden: true,
    });

    // A new session on the same workspace root starts with the saved choice.
    first.unmount();
    const secondSession = newSessionId();
    openFilesTab(secondSession);
    renderRail(secondSession);
    await screen.findByTestId("workspace-files-row-.env");
    expect(screen.getByTestId("workspace-files-hidden-toggle")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("reads a malformed stored hidden choice as the default", async () => {
    localStorage.setItem(searchPreferencesStorageKey(ROOT), "{not json");
    basicListing();
    const sessionId = newSessionId();
    openFilesTab(sessionId);
    renderRail(sessionId);
    await screen.findByTestId("workspace-files-row-README.md");
    await waitFor(() =>
      expect(
        screen.getByTestId("workspace-files-hidden-toggle"),
      ).toHaveAttribute("aria-pressed", "false"),
    );
  });

  it("keeps the field text while the tab lives but not across a reload", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "a.txt", type: "file" }]),
    );
    const sessionId = newSessionId();
    const { input, user } = await openSearch(sessionId);
    fireEvent.change(input, { target: { value: "needle" } });
    await screen.findByTestId("workspace-files-search-row-a.txt");

    const layout = localStorage.getItem(`workspace-rail:${sessionId}`);
    expect(layout).not.toContain("needle");

    await user.click(screen.getByTestId("workspace-rail-collapse"));
    await user.click(screen.getByTestId("workspace-rail-expand"));
    expect(await screen.findByRole("searchbox")).toHaveValue("needle");

    // Simulated reload: the in-memory tab state is gone.
    cleanup();
    openFilesTab(sessionId);
    renderRail(sessionId);
    await screen.findByTestId("workspace-files-tree");
    expect(screen.queryByRole("searchbox")).not.toBeInTheDocument();
    expect(screen.queryByTestId("workspace-files-search-input")).not.toBeInTheDocument();
  });

  it("does not re-list the tree while searching", async () => {
    basicListing();
    workspaceMocks.searchSessionFiles.mockResolvedValue(
      searchResult([{ path: "a.txt", type: "file" }]),
    );
    const sessionId = newSessionId();
    const { input } = await openSearch(sessionId);
    expect(listCalls("")).toBe(1);
    fireEvent.change(input, { target: { value: "a" } });
    await screen.findByTestId("workspace-files-search-row-a.txt");
    expect(listCalls("")).toBe(1);
  });
});
