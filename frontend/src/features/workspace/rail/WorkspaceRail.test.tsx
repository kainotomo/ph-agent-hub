// =============================================================================
// Workspace right rail shell tests (Issue #732)
// =============================================================================
// Acceptance coverage for the rail container: gating, the collapsed strip, the
// expanded panel and its start page, the tab machinery, persistence under the
// session id, the header and the connection state line.
// =============================================================================

import { FileOutlined, PictureOutlined } from "@ant-design/icons";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceRail } from "./WorkspaceRail";
import { panelDomId, tabDomId } from "./layout";
import { registerWorkspaceTab } from "./registry";
import { getSessionRailStore } from "./store";
import type { WorkspaceTabDefinition } from "./types";

const workspaceMocks = vi.hoisted(() => ({
  getWorkspace: vi.fn(),
  testWorkspace: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => workspaceMocks);

function connection(overrides: Record<string, unknown> = {}) {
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
    ...overrides,
  };
}

function testResult(overrides: Record<string, unknown> = {}) {
  return {
    ok: false,
    code: "host_key_unpinned",
    message: "The host key is not pinned.",
    checks: {},
    observed_fingerprint: null,
    pinned_fingerprint: null,
    helper_present: true,
    helper_version: "1.0.0",
    helper_action: null,
    helper_error: null,
    warnings: [],
    ...overrides,
  };
}

const unregisters: Array<() => void> = [];

function registerFilesTab() {
  const definition: WorkspaceTabDefinition = {
    id: "@test/files",
    kind: "files",
    title: () => "Files",
    icon: <FileOutlined />,
    guide: { order: 1, description: "Browse the workspace tree" },
    render: () => <div data-testid="files-body">files body</div>,
  };
  unregisters.push(registerWorkspaceTab(definition));
}

function registerPreviewTab() {
  const definition: WorkspaceTabDefinition = {
    id: "@test/preview",
    kind: "preview",
    title: () => "Preview",
    icon: <PictureOutlined />,
    guide: { order: 2, description: "Read a file without editing it" },
    render: () => <div data-testid="preview-body">preview body</div>,
  };
  unregisters.push(registerWorkspaceTab(definition));
}

function registerFillTab() {
  const definition: WorkspaceTabDefinition = {
    id: "@test/fill",
    kind: "fill",
    title: () => "Fill",
    icon: <FileOutlined />,
    guide: { order: 3, description: "A tab that owns its own box" },
    keepMounted: true,
    bodyLayout: "fill",
    render: () => <div data-testid="fill-body">fill body</div>,
  };
  unregisters.push(registerWorkspaceTab(definition));
}

interface RailProps {
  sessionId?: string;
  workspaceConnectionId?: string | null;
  workspaceName?: string | null;
  workspacePath?: string | null;
  isPending?: boolean;
  demo?: boolean;
  widget?: boolean;
  embedded?: boolean;
  overlay?: boolean;
}

function renderRail(props: RailProps = {}) {
  const connectionId =
    "workspaceConnectionId" in props ? props.workspaceConnectionId : "conn-1";
  return render(
    <WorkspaceRail
      sessionId={props.sessionId ?? "session-1"}
      workspaceConnectionId={connectionId}
      workspaceName={props.workspaceName ?? "MyBox"}
      workspacePath={props.workspacePath ?? "app"}
      isPending={props.isPending}
      demo={props.demo}
      widget={props.widget}
      embedded={props.embedded}
      overlay={props.overlay}
    />,
  );
}

beforeEach(() => {
  localStorage.clear();
  workspaceMocks.getWorkspace.mockReset();
  workspaceMocks.getWorkspace.mockResolvedValue(connection());
  workspaceMocks.testWorkspace.mockReset();
  registerFilesTab();
});

afterEach(() => {
  cleanup();
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

// ---------------------------------------------------------------------------
// Gating
// ---------------------------------------------------------------------------

describe("WorkspaceRail — gating", () => {
  it("renders nothing at all when the session has no bound workspace", () => {
    renderRail({ workspaceConnectionId: null });
    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
    expect(screen.queryByRole("complementary")).not.toBeInTheDocument();
  });

  it.each([
    ["pending", { isPending: true }],
    ["demo", { demo: true }],
    ["widget", { widget: true }],
    ["embedded", { embedded: true }],
  ])("renders nothing in %s mode", (_label, props) => {
    renderRail(props as RailProps);
    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
  });

  it("renders the collapsed strip when the session is bound", () => {
    renderRail();
    expect(screen.getByTestId("workspace-rail")).toBeInTheDocument();
    expect(screen.getByTestId("workspace-rail-strip")).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-rail-panel")).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Collapsed strip — openable kinds only (Issue #769)
// ---------------------------------------------------------------------------

describe("WorkspaceRail — collapsed strip offers only openable kinds", () => {
  it("shows guide-bearing kinds but never a guide-less one", () => {
    unregisters.push(
      registerWorkspaceTab({
        id: "@test/config-only",
        kind: "config-only",
        title: () => "Config only",
        icon: <FileOutlined />,
        guide: undefined,
        render: () => <div data-testid="config-only-body" />,
      }),
    );
    renderRail();

    expect(screen.getByTestId("workspace-rail-expand")).toBeInTheDocument();
    expect(screen.getByTestId("workspace-rail-kind-files")).toBeInTheDocument();
    expect(
      screen.queryByTestId("workspace-rail-kind-config-only"),
    ).not.toBeInTheDocument();
  });

  it("opens the tab when a strip icon is clicked", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-kind-files"));

    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    expect(screen.getByTestId("files-body")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Strip <-> panel
// ---------------------------------------------------------------------------

describe("WorkspaceRail — collapsing and expanding", () => {
  it("expands to the panel, collapses with the button and with Escape", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-rail-strip")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-rail-collapse"));
    expect(screen.getByTestId("workspace-rail-strip")).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-rail-panel")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.getByTestId("workspace-rail-strip")).toBeInTheDocument();
  });

  it("returns focus to the expand control after collapsing", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-rail-collapse"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-expand")).toHaveFocus(),
    );
  });
});

// ---------------------------------------------------------------------------
// Start page + tabs
// ---------------------------------------------------------------------------

describe("WorkspaceRail — start page and tabs", () => {
  it("lists every registered kind on the start page and opens the picked tab", async () => {
    const user = userEvent.setup();
    registerPreviewTab();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    expect(screen.getByTestId("workspace-start-page")).toBeInTheDocument();
    expect(screen.getByText("Browse the workspace tree")).toBeInTheDocument();
    expect(
      screen.getByText("Read a file without editing it"),
    ).toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-start-files"));

    expect(screen.getByTestId("files-body")).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-start-page")).not.toBeInTheDocument();
    const tab = screen.getByTestId("workspace-tab-files");
    expect(tab).toHaveAttribute("role", "tab");
    expect(tab).toHaveAttribute("aria-selected", "true");
  });

  it("keeps the add control outside the tablist", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-start-files"));

    const tablist = screen.getByRole("tablist");
    expect(within(tablist).queryByTestId("workspace-rail-add")).toBeNull();
    expect(screen.getByTestId("workspace-rail-add")).toBeInTheDocument();
  });

  it("focuses the existing tab when the same (kind, params) is opened twice", () => {
    const store = getSessionRailStore("session-dedupe");
    const first = store.openTab("files", { filePath: "src/a.ts" });
    const again = store.openTab("files", { filePath: "src/a.ts" });

    expect(again).toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(1);
    expect(store.getSnapshot().expanded).toBe(true);
  });

  it("adds a second tab when the params differ", () => {
    const store = getSessionRailStore("session-dedupe-2");
    const first = store.openTab("files", { filePath: "src/a.ts" });
    const second = store.openTab("files", { filePath: "src/b.ts" });

    expect(second).not.toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(2);
    expect(store.getSnapshot().activeTabId).toBe(second);

    renderRail({ sessionId: "session-dedupe-2" });
    expect(screen.getAllByRole("tab")).toHaveLength(2);
    expect(screen.getByTestId("files-body")).toBeInTheDocument();
  });

  it("removes a closed tab and falls back to the start page instead of an empty pane", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-start-files"));
    expect(screen.getByTestId("files-body")).toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-tab-close-files"));

    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(screen.queryByTestId("files-body")).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-start-page")).toBeInTheDocument();
  });

  it("the add menu lists the registered kinds and opens one", async () => {
    const user = userEvent.setup();
    registerPreviewTab();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-start-files"));

    await user.click(screen.getByTestId("workspace-rail-add"));
    await user.click(await screen.findByText("Preview"));

    expect(screen.getByTestId("preview-body")).toBeInTheDocument();
    expect(screen.getAllByRole("tab")).toHaveLength(2);
  });

  it("does not offer a guide-less tab kind in the add menu", async () => {
    const user = userEvent.setup();
    unregisters.push(
      registerWorkspaceTab({
        id: "@test/config-only",
        kind: "config-only",
        title: () => "Config only",
        icon: <FileOutlined />,
        guide: undefined,
        render: () => <div data-testid="config-only-body" />,
      }),
    );
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-rail-add"));

    expect(screen.queryByText("Config only")).not.toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Persistence
// ---------------------------------------------------------------------------

describe("WorkspaceRail — persistence", () => {
  it("writes the layout under the session id and restores it on remount", async () => {
    const user = userEvent.setup();
    const view = renderRail({ sessionId: "session-persist" });

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await user.click(screen.getByTestId("workspace-start-files"));

    const stored = JSON.parse(
      localStorage.getItem("workspace-rail:session-persist") ?? "null",
    );
    expect(stored).not.toBeNull();
    expect(stored.expanded).toBe(true);
    expect(stored.tabs).toHaveLength(1);
    expect(stored.tabs[0].kind).toBe("files");
    expect(stored.activeTabId).toBe(stored.tabs[0].id);

    view.unmount();
    renderRail({ sessionId: "session-persist" });

    expect(screen.getByTestId("workspace-rail-panel")).toBeInTheDocument();
    expect(screen.getByTestId("files-body")).toBeInTheDocument();
  });

  it.each([
    "{not json",
    "[]",
    JSON.stringify({ version: 99, expanded: true, tabs: [], width: 380 }),
  ])("falls back to the collapsed rail with no tabs for a malformed value (%s)", (raw) => {
    localStorage.setItem("workspace-rail:session-bad", raw);
    renderRail({ sessionId: "session-bad" });

    expect(screen.getByTestId("workspace-rail-strip")).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
  });

  it("normalises a partially malformed layout field by field", () => {
    localStorage.setItem(
      "workspace-rail:session-partial",
      JSON.stringify({
        version: 1,
        expanded: true,
        width: "wide",
        activeTabId: "ghost:{}",
        tabs: "nope",
      }),
    );
    renderRail({ sessionId: "session-partial" });

    const panel = screen.getByTestId("workspace-rail-panel");
    expect(panel).toHaveStyle({ width: "380px" });
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-start-page")).toBeInTheDocument();
  });

  it("drops a stored tab whose kind is no longer registered", () => {
    localStorage.setItem(
      "workspace-rail:session-ghost",
      JSON.stringify({
        version: 1,
        expanded: true,
        width: 380,
        activeTabId: "ghost:{}",
        tabs: [
          { kind: "files", params: {}, title: "Files", titlePinned: false },
          { kind: "ghost", params: {}, title: "Ghost", titlePinned: false },
        ],
      }),
    );
    renderRail({ sessionId: "session-ghost" });

    expect(screen.getAllByRole("tab")).toHaveLength(1);
    expect(screen.queryByTestId("workspace-tab-ghost")).not.toBeInTheDocument();
    expect(screen.getByTestId("workspace-tab-files")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("files-body")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Header, state line, resize
// ---------------------------------------------------------------------------

describe("WorkspaceRail — header and connection state", () => {
  it("names the connection and the workspace root in the header", async () => {
    const user = userEvent.setup();
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-header")).toHaveTextContent(
        "MyBox · /srv/repo/app",
      ),
    );
  });

  it("shows the disabled-connection line and keeps the start page", async () => {
    const user = userEvent.setup();
    workspaceMocks.getWorkspace.mockResolvedValue(
      connection({ enabled: false }),
    );
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-state")).toHaveTextContent(
        "This workspace connection is disabled.",
      ),
    );
    expect(screen.getByTestId("workspace-start-page")).toBeInTheDocument();
  });

  it("shows the unreachable line when the last error was a timeout", async () => {
    const user = userEvent.setup();
    workspaceMocks.getWorkspace.mockResolvedValue(
      connection({ last_error: "timeout: The SSH operation timed out." }),
    );
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-state")).toHaveTextContent(
        "The workspace host is unreachable (timeout).",
      ),
    );
  });

  it("shows the helper-outdated line when the recorded helper differs from the hub's", async () => {
    const user = userEvent.setup();
    workspaceMocks.getWorkspace.mockResolvedValue(
      connection({ helper_version: "0.9.0", helper_expected_version: "1.0.0" }),
    );
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-state")).toHaveTextContent(
        "The remote workspace helper is outdated",
      ),
    );
  });

  it("shows connection_not_found when the connection was deleted", async () => {
    const user = userEvent.setup();
    workspaceMocks.getWorkspace.mockRejectedValue(
      Object.assign(new Error("not found"), { status: 404 }),
    );
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-state")).toHaveTextContent(
        "This workspace connection no longer exists.",
      ),
    );
  });

  it("the Check button runs the connection test and shows its code", async () => {
    const user = userEvent.setup();
    workspaceMocks.testWorkspace.mockResolvedValue(testResult());
    renderRail();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() => expect(workspaceMocks.getWorkspace).toHaveBeenCalled());

    await user.click(screen.getByTestId("workspace-rail-check"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-rail-state")).toHaveTextContent(
        "The host key is not trusted (host_key_unpinned).",
      ),
    );
    expect(workspaceMocks.testWorkspace).toHaveBeenCalledWith("conn-1");
  });

  it("resizes with the keyboard and clamps the width", async () => {
    const user = userEvent.setup();
    renderRail({ sessionId: "session-resize" });

    await user.click(screen.getByTestId("workspace-rail-expand"));
    const separator = screen.getByTestId("workspace-rail-resizer");
    separator.focus();

    await user.keyboard("{ArrowLeft}");
    expect(screen.getByTestId("workspace-rail-panel")).toHaveStyle({
      width: "396px",
    });

    await user.keyboard("{End}");
    expect(screen.getByTestId("workspace-rail-panel")).toHaveStyle({
      width: "640px",
    });

    await user.keyboard("{Home}");
    expect(screen.getByTestId("workspace-rail-panel")).toHaveStyle({
      width: "280px",
    });
  });
});

// ---------------------------------------------------------------------------
// ARIA wiring of the shell
// ---------------------------------------------------------------------------

describe("WorkspaceRail — tablist wiring", () => {
  it("points each tab at the panel it controls", () => {
    act(() => {
      const store = getSessionRailStore("session-aria");
      store.openTab("files", {});
    });
    renderRail({ sessionId: "session-aria" });

    const tab = screen.getByTestId("workspace-tab-files");
    const panel = screen.getAllByTestId("workspace-tabpanel")[0];
    const store = getSessionRailStore("session-aria");
    const tabId = store.getSnapshot().tabs[0].id;

    expect(tab).toHaveAttribute("id", tabDomId(tabId));
    expect(tab).toHaveAttribute("aria-controls", panelDomId(tabId));
    expect(panel).toHaveAttribute("id", panelDomId(tabId));
    expect(panel).toHaveAttribute("aria-labelledby", tabDomId(tabId));
    expect(panel).toHaveAttribute("role", "tabpanel");
  });
});

// ---------------------------------------------------------------------------
// Tab body layout (Issue #766)
// ---------------------------------------------------------------------------

describe("WorkspaceRail — tab body layout", () => {
  it("gives a fill tab a non-scrolling flex box and hides the inactive one", () => {
    registerFillTab();
    const store = getSessionRailStore("session-layout");
    store.openTab("fill", {});
    store.openTab("files", {});
    renderRail({ sessionId: "session-layout" });

    const fillPanel = screen
      .getByTestId("fill-body")
      .closest('[role="tabpanel"]') as HTMLElement;
    const filesPanel = screen
      .getByTestId("files-body")
      .closest('[role="tabpanel"]') as HTMLElement;

    // The inactive kept-alive fill panel is not laid out at all.
    expect(fillPanel).toHaveAttribute("hidden");
    expect(fillPanel.style.display).toBe("none");
    expect(fillPanel.style.overflow).toBe("hidden");

    // The default tab keeps the panel as its scroll container.
    expect(filesPanel.style.overflow).toBe("auto");
    expect(filesPanel.style.display).toBe("");

    act(() => {
      store.focusTab(store.getSnapshot().tabs[0]!.id);
    });

    const activeFill = screen
      .getByTestId("fill-body")
      .closest('[role="tabpanel"]') as HTMLElement;
    expect(activeFill.style.display).toBe("flex");
    expect(activeFill.style.flexDirection).toBe("column");
    expect(activeFill.style.overflow).toBe("hidden");
  });

  it("keeps the start page panel scrolling and pins the panel height", () => {
    getSessionRailStore("session-layout-empty").setExpanded(true);
    renderRail({ sessionId: "session-layout-empty" });
    const panel = screen.getAllByTestId("workspace-tabpanel")[0]!;
    expect(panel.style.overflow).toBe("auto");
    expect(screen.getByTestId("workspace-rail-panel").style.height).toBe(
      "100%",
    );
  });

  it("lets the overlay panel keep its top/bottom height instead of 100%", () => {
    getSessionRailStore("session-layout-overlay").setExpanded(true);
    renderRail({ sessionId: "session-layout-overlay", overlay: true });
    expect(screen.getByTestId("workspace-rail-panel").style.height).toBe("");
  });
});
