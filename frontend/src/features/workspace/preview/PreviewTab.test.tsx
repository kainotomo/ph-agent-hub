// =============================================================================
// Workspace Preview tab tests (Issue #736)
// =============================================================================
// Renderer selection and per-tab choice, known-binary no-request state, paged
// reading, version restart, reload retirement/scroll, copy without line
// numbers, failure wording/Retry rules, deep-link line reveal, directory
// hand-off to Files, SVG-as-<img>, image/PDF bytes and frontmatter.
// The #733 file API is mocked.
// =============================================================================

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
import { getSessionRailStore } from "../rail/store";
import { openWorkspacePreview } from "./navigation";
import type {
  SessionFileEntry,
  SessionFileListing,
  SessionFileTextPage,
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

function file(name: string): SessionFileEntry {
  return { name, type: "file", size: 1 };
}

function directory(name: string): SessionFileEntry {
  return { name, type: "directory", size: null };
}

function listing(path: string, entries: SessionFileEntry[]): SessionFileListing {
  return {
    path,
    absolute_path: `/srv/repo/app${path ? `/${path}` : ""}`,
    entries,
    truncated: false,
  };
}

interface PageOptions {
  offset?: number;
  version?: string;
  eof?: boolean;
  total?: number;
  path?: string;
}

function page(
  lines: string[],
  options: PageOptions = {},
): SessionFileTextPage {
  const offset = options.offset ?? 1;
  const text = lines.join("\n");
  return {
    path: options.path ?? "notes.txt",
    offset,
    text,
    lines: lines.length,
    eof: options.eof ?? true,
    version: options.version ?? "v1",
    total_lines: options.total ?? offset - 1 + lines.length,
    size: text.length,
  };
}

function apiFailure(code: string, detail: string): Error {
  return Object.assign(new Error(detail), {
    code,
    data: { code, detail },
  });
}

const deferreds: Array<{
  promise: Promise<SessionFileTextPage>;
  resolve: (value: SessionFileTextPage) => void;
  reject: (error: unknown) => void;
}> = [];

function deferredPage(): {
  promise: Promise<SessionFileTextPage>;
  resolve: (value: SessionFileTextPage) => void;
  reject: (error: unknown) => void;
} {
  let resolve!: (value: SessionFileTextPage) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<SessionFileTextPage>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  const item = { promise, resolve, reject };
  deferreds.push(item);
  return item;
}

let sessionCounter = 0;
function newSessionId(): string {
  sessionCounter += 1;
  return `preview-session-${sessionCounter}`;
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

function openPreview(sessionId: string, path: string, line?: number): string {
  const id = openWorkspacePreview(sessionId, path, line);
  expect(id).not.toBeNull();
  return id as string;
}

function activePanel(): HTMLElement {
  const panels = screen.getAllByTestId("workspace-tabpanel");
  const panel = panels.find((candidate) => !candidate.hasAttribute("hidden"));
  if (!panel) throw new Error("no active workspace tab panel");
  return panel;
}

const createObjectURL = vi.fn<(blob: Blob) => string>();
const revokeObjectURL = vi.fn<(url: string) => void>();
const scrollIntoView = vi.fn();
let blobCounter = 0;

beforeEach(() => {
  localStorage.clear();
  sessionCounter = 0;
  blobCounter = 0;
  deferreds.length = 0;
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
  workspaceMocks.readSessionFileBytes.mockReset();

  createObjectURL.mockReset();
  createObjectURL.mockImplementation(() => {
    blobCounter += 1;
    return `blob:preview-${blobCounter}`;
  });
  revokeObjectURL.mockReset();
  Object.defineProperty(URL, "createObjectURL", {
    configurable: true,
    writable: true,
    value: createObjectURL,
  });
  Object.defineProperty(URL, "revokeObjectURL", {
    configurable: true,
    writable: true,
    value: revokeObjectURL,
  });
  scrollIntoView.mockReset();
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    writable: true,
    value: scrollIntoView,
  });
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
});

// ---------------------------------------------------------------------------
// Renderers and per-tab choice
// ---------------------------------------------------------------------------

describe("PreviewTab — renderer selection", () => {
  it("renders .MD as Markdown with a Plain text alternative and remembers the choice per tab", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["# Title", "", "Markdown body"], { path: "NOTES.MD" }),
    );
    openPreview(sessionId, "NOTES.MD");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-markdown")).toHaveTextContent(
      "Markdown body",
    );
    expect(
      within(activePanel()).getAllByRole("heading", { name: "Title" }).length,
    ).toBeGreaterThan(0);
    const picker = within(activePanel()).getByTestId(
      "preview-renderer-picker",
    ) as HTMLSelectElement;
    expect(Array.from(picker.options).map((option) => option.value)).toEqual([
      "markdown",
      "text",
    ]);
    expect(picker.value).toBe("markdown");
    expect(
      within(activePanel()).queryByTestId("preview-wrap-toggle"),
    ).toBeNull();

    await user.selectOptions(picker, "text");
    expect(
      await within(activePanel()).findByTestId("preview-text"),
    ).toHaveTextContent("# Title");
    expect(
      (
        within(activePanel()).getByTestId(
          "preview-renderer-picker",
        ) as HTMLSelectElement
      ).value,
    ).toBe("text");
    expect(
      within(activePanel()).getByTestId("preview-wrap-toggle"),
    ).toHaveAttribute("aria-pressed", "true");

    // Switch away and back: the choice is still the tab's.
    const store = getSessionRailStore(sessionId);
    act(() => {
      store.openTab("files", {});
    });
    const previewId = store
      .getSnapshot()
      .tabs.find((tab) => tab.kind === "preview")?.id;
    expect(previewId).toBeTruthy();
    act(() => {
      store.focusTab(previewId!);
    });
    expect(
      within(activePanel()).getByTestId("preview-renderer-picker"),
    ).toHaveValue("text");
    expect(within(activePanel()).getByTestId("preview-text")).toBeInTheDocument();

    // A second Preview tab starts at its own default (Markdown).
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["# Other", "", "Second file"], { path: "OTHER.MD" }),
    );
    let secondId: string | null = null;
    act(() => {
      secondId = openWorkspacePreview(sessionId, "OTHER.MD");
    });
    expect(secondId).toBeTruthy();
    await waitFor(() =>
      expect(
        within(activePanel()).getByTestId("preview-renderer-picker"),
      ).toHaveValue("markdown"),
    );
    expect(store.getSnapshot().tabState[previewId!]?.renderer).toBe("text");
    expect(store.getSnapshot().tabState[secondId!]?.renderer).toBeUndefined();
  });

  it("renders .TS as Code with a language label and a Plain text alternative", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["const answer = 42;", "export default answer;"], {
        path: "src/app.TS",
      }),
    );
    openPreview(sessionId, "src/app.TS");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-code", {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByTestId("preview-language")).toHaveTextContent(
      "TypeScript",
    );
    const picker = screen.getByTestId(
      "preview-renderer-picker",
    ) as HTMLSelectElement;
    expect(Array.from(picker.options).map((option) => option.value)).toEqual([
      "code",
      "text",
    ]);
    expect(screen.getByTestId("preview-copy-code")).toBeInTheDocument();

    await user.selectOptions(picker, "text");
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "const answer = 42;",
    );
    expect(screen.queryByTestId("preview-language")).not.toBeInTheDocument();
    expect(screen.queryByTestId("preview-copy-code")).not.toBeInTheDocument();
  });

  it("renders .SVG as an image with a Plain text alternative", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    const svg = "<svg xmlns=\"http://www.w3.org/2000/svg\"><rect /></svg>";
    workspaceMocks.readSessionFileBytes.mockResolvedValue(
      new Blob([svg], { type: "image/svg+xml" }),
    );
    workspaceMocks.readSessionFile.mockResolvedValue(
      page([svg], { path: "logo.SVG" }),
    );
    openPreview(sessionId, "logo.SVG");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-image")).toBeInTheDocument();
    const picker = screen.getByTestId(
      "preview-renderer-picker",
    ) as HTMLSelectElement;
    expect(Array.from(picker.options).map((option) => option.value)).toEqual([
      "image",
      "text",
    ]);
    await user.selectOptions(picker, "text");
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "<rect",
    );
  });

  it("titles the tab with the basename and keeps same-basename files in different directories as two tabs", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["content"], { path: "README.md" }),
    );
    openPreview(sessionId, "src/README.md");
    renderRail(sessionId);

    await screen.findByTestId("preview-markdown");
    const chip = screen.getByTestId("workspace-tab-preview");
    expect(chip).toHaveTextContent("README.md");
    expect(within(chip).getByTitle("README.md")).toBeInTheDocument();

    let secondId: string | null = null;
    act(() => {
      secondId = openWorkspacePreview(sessionId, "docs/README.md");
    });
    expect(secondId).toBeTruthy();
    const store = getSessionRailStore(sessionId);
    const previews = store
      .getSnapshot()
      .tabs.filter((tab) => tab.kind === "preview");
    expect(previews).toHaveLength(2);
    expect(previews.map((tab) => tab.title)).toEqual([
      "README.md",
      "README.md",
    ]);
    expect(previews[0].id).not.toBe(previews[1].id);
    expect(previews[0].params.path).toBe("src/README.md");
    expect(previews[1].params.path).toBe("docs/README.md");
  });

  it("shows no alternative picker for a single-renderer .txt file", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["plain text"], { path: "notes.txt" }),
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "plain text",
    );
    expect(screen.queryByTestId("preview-renderer-picker")).toBeNull();
  });

  it("shows the unsupported state for a known binary suffix without issuing any read, stat or bytes request", async () => {
    const sessionId = newSessionId();
    openPreview(sessionId, "dist/archive.ZIP");
    renderRail(sessionId);

    const unsupported = await screen.findByTestId("preview-unsupported");
    expect(unsupported).toHaveTextContent(/unsupported preview/i);
    expect(workspaceMocks.readSessionFile).not.toHaveBeenCalled();
    expect(workspaceMocks.readSessionFileBytes).not.toHaveBeenCalled();
    expect(workspaceMocks.statSessionFile).not.toHaveBeenCalled();
    expect(screen.queryByTestId("preview-loading")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Paging / version / reload
// ---------------------------------------------------------------------------

describe("PreviewTab — paging", () => {
  it("appends page 2 on Load more and stops at eof", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockImplementation(
      async (_session: string, _path: string, offset = 1) => {
        if (offset === 1) {
          return page(["line one", "line two"], {
            offset: 1,
            eof: false,
            total: 3,
          });
        }
        return page(["line three"], { offset: 3, eof: true, total: 3 });
      },
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "line one",
    );
    expect(screen.getByTestId("preview-text")).toHaveTextContent("line two");
    expect(workspaceMocks.readSessionFile).toHaveBeenCalledTimes(1);
    expect(workspaceMocks.readSessionFile).toHaveBeenCalledWith(
      sessionId,
      "notes.txt",
      1,
    );

    await user.click(screen.getByTestId("preview-load-more"));
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "line three",
    );
    expect(workspaceMocks.readSessionFile).toHaveBeenLastCalledWith(
      sessionId,
      "notes.txt",
      3,
    );
    expect(screen.queryByTestId("preview-load-more")).toBeNull();

    const scroll = screen.getByTestId("preview-scroll");
    Object.defineProperty(scroll, "scrollHeight", {
      configurable: true,
      value: 1000,
    });
    Object.defineProperty(scroll, "clientHeight", {
      configurable: true,
      value: 300,
    });
    scroll.scrollTop = 700;
    fireEvent.scroll(scroll);
    await new Promise((resolve) => setTimeout(resolve, 10));
    expect(workspaceMocks.readSessionFile).toHaveBeenCalledTimes(2);
  });

  it("requests the next page when the content reaches the bottom", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockImplementation(
      async (_session: string, _path: string, offset = 1) => {
        if (offset === 1) {
          return page(["first"], { offset: 1, eof: false });
        }
        return page(["second"], { offset: 2, eof: true });
      },
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "first",
    );
    const scroll = screen.getByTestId("preview-scroll");
    Object.defineProperty(scroll, "scrollHeight", {
      configurable: true,
      value: 1000,
    });
    Object.defineProperty(scroll, "clientHeight", {
      configurable: true,
      value: 300,
    });
    scroll.scrollTop = 700;
    fireEvent.scroll(scroll);

    await waitFor(() =>
      expect(screen.getByTestId("preview-text")).toHaveTextContent("second"),
    );
    expect(workspaceMocks.readSessionFile).toHaveBeenLastCalledWith(
      sessionId,
      "notes.txt",
      2,
    );
  });

  it("restarts from page 1 when a page past the first carries a newer version", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    let call = 0;
    workspaceMocks.readSessionFile.mockImplementation(
      async (_session: string, _path: string, offset = 1) => {
        call += 1;
        if (call === 1) {
          return page(["old one"], {
            offset: 1,
            eof: false,
            version: "v1",
            total: 2,
          });
        }
        if (call === 2) {
          // The file changed after page 1 was read.
          return page(["new two"], { offset: 2, eof: true, version: "v2" });
        }
        expect(offset).toBe(1);
        return page(["restarted"], { offset: 1, eof: true, version: "v2" });
      },
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "old one",
    );
    await user.click(screen.getByTestId("preview-load-more"));

    await waitFor(() =>
      expect(screen.getByTestId("preview-text")).toHaveTextContent("restarted"),
    );
    expect(screen.getByTestId("preview-text")).not.toHaveTextContent("old one");
    expect(screen.getByTestId("preview-text")).not.toHaveTextContent("new two");
    expect(
      workspaceMocks.readSessionFile.mock.calls.map((entry) => entry[2]),
    ).toEqual([1, 2, 1]);
  });

  it("retires older in-flight requests on reload and restores the scroll offset", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValueOnce(
      page(["alpha", "beta"], { offset: 1, eof: false, total: 3 }),
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "alpha",
    );

    const scroll = screen.getByTestId("preview-scroll");
    scroll.scrollTop = 123;
    fireEvent.scroll(scroll);

    const loadMore = deferredPage();
    const reload = deferredPage();
    workspaceMocks.readSessionFile
      .mockImplementationOnce(() => loadMore.promise)
      .mockImplementationOnce(() => reload.promise);

    await user.click(screen.getByTestId("preview-load-more"));
    expect(workspaceMocks.readSessionFile).toHaveBeenLastCalledWith(
      sessionId,
      "notes.txt",
      3,
    );
    await user.click(screen.getByTestId("preview-reload"));

    // The retired Load-more answer lands after the reload started.
    await act(async () => {
      loadMore.resolve(page(["STALE"], { offset: 3, eof: true }));
      await Promise.resolve();
    });
    expect(screen.queryByText("STALE")).toBeNull();

    await act(async () => {
      reload.resolve(
        page(["fresh content"], { offset: 1, eof: true, version: "v2" }),
      );
      await Promise.resolve();
    });
    expect(
      await screen.findByTestId("preview-text"),
    ).toHaveTextContent("fresh content");
    expect(screen.queryByText("STALE")).toBeNull();
    expect(screen.getByTestId("preview-scroll").scrollTop).toBe(123);
  });
});

// ---------------------------------------------------------------------------
// Controls / failures
// ---------------------------------------------------------------------------

describe("PreviewTab — controls and states", () => {
  it("copies code source without line numbers", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["const a = 1;", "const b = 2;"], { path: "src/app.ts" }),
    );
    openPreview(sessionId, "src/app.ts");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-code", {}, { timeout: 5000 })).toBeInTheDocument();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    fireEvent.click(screen.getByTestId("preview-copy-code"));
    expect(writeText).toHaveBeenCalledWith("const a = 1;\nconst b = 2;");
  });

  it.each([
    [
      "not_text",
      "That file is binary, not UTF-8 text.",
      /binary, not UTF-8 text/i,
    ],
    [
      "too_large",
      "That file is larger than the 2097152 byte limit for this endpoint.",
      /2097152 byte limit/i,
    ],
    ["not_found", "missing", /does not exist/i],
    ["outside_workspace", "missing", /outside the workspace/i],
  ])("renders the %s state without Retry", async (code, detail, wording) => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockRejectedValue(
      apiFailure(code, detail),
    );
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    const error = await screen.findByTestId("preview-error");
    expect(error).toHaveTextContent(wording);
    expect(error).toHaveAttribute("data-code", code);
    expect(screen.queryByTestId("preview-retry")).toBeNull();
    expect(screen.queryByTestId("preview-text")).toBeNull();
  });

  it("shows the transport explanation with Retry and recovers on retry", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile
      .mockRejectedValueOnce(new Error("network down"))
      .mockResolvedValueOnce(page(["recovered"], { path: "notes.txt" }));
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    const error = await screen.findByTestId("preview-error");
    expect(error).toHaveTextContent("network down");
    const retry = screen.getByTestId("preview-retry");
    await user.click(retry);
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "recovered",
    );
    expect(screen.queryByTestId("preview-error")).toBeNull();
  });

  it("keeps content and shows an inline Retry when loading the next page fails", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile
      .mockResolvedValueOnce(
        page(["kept content"], { offset: 1, eof: false, total: 2 }),
      )
      .mockRejectedValueOnce(new Error("page failed"))
      .mockResolvedValueOnce(page(["page two"], { offset: 2, eof: true }));
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "kept content",
    );
    await user.click(screen.getByTestId("preview-load-more"));
    const error = await screen.findByTestId("preview-error");
    expect(error).toHaveTextContent("page failed");
    expect(error).toHaveAttribute("data-inline", "true");
    expect(screen.getByTestId("preview-text")).toHaveTextContent(
      "kept content",
    );
    await user.click(screen.getByTestId("preview-retry"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-text")).toHaveTextContent("page two"),
    );
  });

  it("shows too_large for bytes without a partial image and without Retry", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFileBytes.mockRejectedValue(
      apiFailure(
        "too_large",
        "That file is larger than the 8388608 byte limit for this endpoint.",
      ),
    );
    openPreview(sessionId, "photo.png");
    renderRail(sessionId);

    const error = await screen.findByTestId("preview-error");
    expect(error).toHaveTextContent(/8388608 byte limit/i);
    expect(error).toHaveAttribute("data-code", "too_large");
    expect(screen.queryByTestId("preview-image")).toBeNull();
    expect(screen.queryByTestId("preview-retry")).toBeNull();
  });

  it("shows one accessible loading status while a read is in flight", async () => {
    const sessionId = newSessionId();
    const pending = deferredPage();
    workspaceMocks.readSessionFile.mockReturnValue(pending.promise);
    openPreview(sessionId, "notes.txt");
    renderRail(sessionId);

    const loading = screen.getByTestId("preview-loading");
    expect(loading).toHaveAttribute("role", "status");
    expect(loading).toHaveTextContent(/loading file/i);
    await act(async () => {
      pending.resolve(page(["loaded"], { path: "notes.txt" }));
      await Promise.resolve();
    });
    expect(await screen.findByTestId("preview-text")).toHaveTextContent(
      "loaded",
    );
    expect(screen.queryByTestId("preview-loading")).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Deep links
// ---------------------------------------------------------------------------

describe("PreviewTab — chat deep links", () => {
  it("pages until the requested line is loaded, marks it, and consumes it once", async () => {
    const sessionId = newSessionId();
    const firstPage = deferredPage();
    workspaceMocks.readSessionFile.mockImplementation(
      async (_session: string, _path: string, offset = 1) => {
        if (offset === 1) return firstPage.promise;
        return page(["four", "five", "six"], {
          offset: 4,
          eof: true,
          total: 6,
          path: "src/app.ts",
        });
      },
    );
    openPreview(sessionId, "src/app.ts", 5);
    const view = renderRail(sessionId);

    // The navigation is pending while page 1 is still loading.
    expect(screen.getByTestId("preview-loading")).toBeInTheDocument();
    expect(
      view.container.querySelector('[data-line-revealed="true"]'),
    ).toBeNull();

    await act(async () => {
      firstPage.resolve(
        page(["one", "two", "three"], {
          offset: 1,
          eof: false,
          total: 6,
          path: "src/app.ts",
        }),
      );
      await Promise.resolve();
    });

    await waitFor(() =>
      expect(
        view.container.querySelector(
          '[data-line="5"][data-line-revealed="true"]',
        ),
      ).not.toBeNull(),
    );
    expect(await screen.findByTestId("preview-code", {}, { timeout: 5000 })).toBeInTheDocument();
    expect(
      view.container.querySelector(
        '[data-line="5"][data-line-revealed="true"]',
      ),
    ).not.toBeNull();
    expect(
      workspaceMocks.readSessionFile.mock.calls.map((entry) => entry[2]),
    ).toEqual([1, 4]);
    expect(scrollIntoView).toHaveBeenCalled();
  });

  it("focuses the existing tab when the same file is opened again and delivers a new revision", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["one", "two", "three"], {
        path: "notes.txt",
        eof: true,
      }),
    );
    const id = openPreview(sessionId, "notes.txt", 2);
    renderRail(sessionId);
    await waitFor(() =>
      expect(
        document.querySelector('[data-line="2"][data-line-revealed="true"]'),
      ).not.toBeNull(),
    );
    const store = getSessionRailStore(sessionId);
    const initialNav = store
      .getSnapshot()
      .tabs.find((tab) => tab.id === id)?.params.nav;
    const readCalls = workspaceMocks.readSessionFile.mock.calls.length;

    // Same file, no line: focus only, deliver a new revision, clear old reveal.
    act(() => {
      openWorkspacePreview(sessionId, "notes.txt");
    });
    expect(
      store.getSnapshot().tabs.filter((tab) => tab.kind === "preview"),
    ).toHaveLength(1);
    expect(store.getSnapshot().activeTabId).toBe(id);
    const opened = store.getSnapshot().tabs.find((tab) => tab.id === id);
    expect(opened?.params.line).toBeNull();
    expect(Number(opened?.params.nav)).toBeGreaterThan(Number(initialNav));
    await waitFor(() =>
      expect(
        document.querySelector('[data-line="2"][data-line-revealed="true"]'),
      ).toBeNull(),
    );

    // Same file with a new line: still one tab, the line is revealed again.
    act(() => {
      openWorkspacePreview(sessionId, "notes.txt", 3);
    });
    await waitFor(() =>
      expect(
        document.querySelector('[data-line="3"][data-line-revealed="true"]'),
      ).not.toBeNull(),
    );
    expect(store.getSnapshot().tabs).toHaveLength(1);
    expect(workspaceMocks.readSessionFile.mock.calls.length).toBe(readCalls);
  });
});

// ---------------------------------------------------------------------------
// Directory hand-off, SVG safety, image/PDF
// ---------------------------------------------------------------------------

describe("PreviewTab — directory hand-off and binary renderers", () => {
  it("hands a directory address to the Files tab at that folder instead of previewing it", async () => {
    const sessionId = newSessionId();
    workspaceMocks.listSessionFiles.mockImplementation(async (_session, path = "") => {
      if (path === "") return listing("", [directory("src")]);
      if (path === "src") return listing("src", [directory("docs")]);
      if (path === "src/docs") return listing("src/docs", [file("guide.md")]);
      return listing(path, []);
    });
    workspaceMocks.readSessionFile.mockRejectedValue(
      apiFailure("not_file", "That path is a directory, not a file."),
    );
    const store = getSessionRailStore(sessionId);
    store.openTab("files", {});
    openPreview(sessionId, "src/docs");
    renderRail(sessionId);

    const row = await screen.findByTestId("workspace-files-row-src/docs");
    expect(row).toHaveAttribute("aria-current", "true");
    expect(
      await screen.findByTestId("workspace-files-row-src/docs/guide.md"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-preview")).toBeNull();
    const snapshot = store.getSnapshot();
    expect(snapshot.tabs.filter((tab) => tab.kind === "preview")).toHaveLength(0);
    expect(snapshot.tabs.filter((tab) => tab.kind === "files")).toHaveLength(1);
    expect(snapshot.activeTabId).toBe(
      snapshot.tabs.find((tab) => tab.kind === "files")?.id,
    );
    expect(snapshot.tabs.find((tab) => tab.kind === "files")?.params.path).toBe(
      "src/docs",
    );
    expect(
      workspaceMocks.listSessionFiles.mock.calls.map((entry) => entry[1]),
    ).toEqual(expect.arrayContaining(["", "src", "src/docs"]));
  });

  it("renders SVG only as an <img> and never injects its markup into the document", async () => {
    const sessionId = newSessionId();
    const svg =
      '<svg xmlns="http://www.w3.org/2000/svg" data-svg-marker="owned" onload="window.__svgPwned=true"><script>window.__svgPwned=true</script><rect data-svg-marker="owned" /></svg>';
    workspaceMocks.readSessionFileBytes.mockResolvedValue(
      new Blob([svg], { type: "image/svg+xml" }),
    );
    openPreview(sessionId, "logo.svg");
    const view = renderRail(sessionId);

    const image = (await screen.findByTestId("preview-image")) as HTMLElement;
    expect(image.tagName).toBe("IMG");
    expect(image.getAttribute("src")).toMatch(/^blob:/);
    expect(view.container.querySelector("[data-svg-marker]")).toBeNull();
    expect(view.container.querySelector("script")).toBeNull();
    expect(view.container.querySelector("object, iframe")).toBeNull();
    expect((window as unknown as { __svgPwned?: boolean }).__svgPwned).toBeUndefined();
  });

  it("renders PDF through the bytes endpoint in a paged browser viewer with zoom", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFileBytes.mockResolvedValue(
      new Blob(["%PDF-1.4"], { type: "application/pdf" }),
    );
    openPreview(sessionId, "manual.pdf");
    renderRail(sessionId);

    const frame = await screen.findByTestId("preview-pdf-frame");
    expect(frame.tagName).toBe("IFRAME");
    expect(frame.getAttribute("src")).toMatch(/^blob:/);
    expect(screen.getByTestId("preview-zoom")).toBeInTheDocument();
    expect(screen.queryByTestId("preview-renderer-picker")).toBeNull();
    expect(screen.queryByTestId("preview-wrap-toggle")).toBeNull();
  });

  it("revokes Blob URLs on reload and unmount", async () => {
    const user = userEvent.setup();
    const sessionId = newSessionId();
    workspaceMocks.readSessionFileBytes
      .mockResolvedValueOnce(new Blob(["first"], { type: "image/png" }))
      .mockResolvedValueOnce(new Blob(["second"], { type: "image/png" }));
    openPreview(sessionId, "photo.png");
    const view = renderRail(sessionId);

    const first = await screen.findByTestId("preview-image");
    expect(first).toHaveAttribute("src", "blob:preview-1");
    await user.click(screen.getByTestId("preview-reload"));
    await waitFor(() =>
      expect(screen.getByTestId("preview-image")).toHaveAttribute(
        "src",
        "blob:preview-2",
      ),
    );
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:preview-1");

    view.unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:preview-2");
  });
});

// ---------------------------------------------------------------------------
// Markdown frontmatter
// ---------------------------------------------------------------------------

describe("PreviewTab — Markdown frontmatter", () => {
  it("shows a valid frontmatter block as a key/value list above the body", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(
        ["---", "title: Hello", "tags:", "  - a", "  - b", "---", "# Body", "", "Text"],
        { path: "README.md" },
      ),
    );
    openPreview(sessionId, "README.md");
    renderRail(sessionId);

    const frontmatter = await screen.findByTestId("preview-frontmatter");
    expect(within(frontmatter).getByText("title")).toBeInTheDocument();
    expect(within(frontmatter).getByText("Hello")).toBeInTheDocument();
    expect(within(frontmatter).getByText(/-\s*a/)).toBeInTheDocument();
    expect(screen.getByTestId("preview-markdown")).toHaveTextContent("Text");
    expect(screen.queryByTestId("preview-frontmatter-raw")).toBeNull();
  });

  it.each([
    ["invalid YAML", "---\ntitle: [unclosed\n---\n# Body"],
    ["a non-mapping document", "---\n- a\n- b\n---\n# Body"],
  ])("shows %s verbatim above the Markdown body", async (_label, source) => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(source.split("\n"), { path: "README.md" }),
    );
    openPreview(sessionId, "README.md");
    renderRail(sessionId);

    const raw = await screen.findByTestId("preview-frontmatter-raw");
    expect(raw).toHaveTextContent(/---/);
    expect(raw).toHaveTextContent(source.includes("[unclosed") ? "[unclosed" : "- a");
    expect(screen.queryByTestId("preview-frontmatter")).toBeNull();
    expect(await screen.findByRole("heading", { name: "Body" })).toBeInTheDocument();
  });

  it("leaves an unterminated frontmatter-like block as Markdown", async () => {
    const sessionId = newSessionId();
    workspaceMocks.readSessionFile.mockResolvedValue(
      page(["---", "title: not closed", "# Heading"], { path: "README.md" }),
    );
    openPreview(sessionId, "README.md");
    renderRail(sessionId);

    await screen.findByTestId("preview-markdown");
    expect(await screen.findByRole("heading", { name: "Heading" })).toBeInTheDocument();
    expect(screen.queryByTestId("preview-frontmatter")).toBeNull();
    expect(screen.queryByTestId("preview-frontmatter-raw")).toBeNull();
  });
});
