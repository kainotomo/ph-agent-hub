// =============================================================================
// Workspace tab strip tests (Issue #732)
// =============================================================================
// The tablist contract: chips with aria-selected / aria-controls /
// aria-labelledby, roving focus with arrow-key navigation, the add menu beside
// the tablist and keepMounted bodies kept alive but hidden.
// =============================================================================

import { FileOutlined, RobotOutlined } from "@ant-design/icons";
import { cleanup, render, screen, within } from "@testing-library/react";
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

const unregisters: Array<() => void> = [];

function registerTab(definition: WorkspaceTabDefinition) {
  unregisters.push(registerWorkspaceTab(definition));
}

const filesTab: WorkspaceTabDefinition = {
  id: "@test/files",
  kind: "files",
  title: () => "Files",
  icon: <FileOutlined />,
  guide: { order: 1, description: "Browse the workspace tree" },
  render: () => <div data-testid="files-body">files body</div>,
};

const previewTab: WorkspaceTabDefinition = {
  id: "@test/preview",
  kind: "preview",
  title: () => "Preview",
  icon: null,
  guide: { order: 2, description: "Read a file" },
  render: () => <div data-testid="preview-body">preview body</div>,
};

const terminalTab: WorkspaceTabDefinition = {
  id: "@test/terminal",
  kind: "terminal",
  title: () => "Terminal",
  icon: <RobotOutlined />,
  // Win over the real Terminal definition (guide order 30) registered by the
  // rail's tabs side effect.
  guide: { order: 0, description: "test terminal" },
  keepMounted: true,
  render: () => <div data-testid="terminal-body">terminal body</div>,
};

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

function seed(sessionId: string, kinds: string[]) {
  const store = getSessionRailStore(sessionId);
  for (const kind of kinds) store.openTab(kind, {});
  store.focusTab(store.getSnapshot().tabs[0].id);
  return store;
}

beforeEach(() => {
  localStorage.clear();
  workspaceMocks.getWorkspace.mockReset();
  workspaceMocks.getWorkspace.mockResolvedValue(connection());
  workspaceMocks.testWorkspace.mockReset();
  registerTab(filesTab);
  registerTab(previewTab);
});

afterEach(() => {
  cleanup();
  while (unregisters.length > 0) unregisters.pop()?.();
  localStorage.clear();
});

describe("WorkspaceTabStrip — tablist structure", () => {
  it("keeps the add control outside the tablist and only tabs inside it", () => {
    seed("s-structure", ["files", "preview"]);
    renderRail("s-structure");

    const tablist = screen.getByRole("tablist");
    expect(within(tablist).getAllByRole("tab")).toHaveLength(2);
    expect(within(tablist).queryByTestId("workspace-rail-add")).toBeNull();
    expect(screen.getByTestId("workspace-rail-add")).toBeInTheDocument();
  });

  it("marks only the active tab aria-selected and wires aria-controls / aria-labelledby", () => {
    const store = seed("s-aria", ["files", "preview"]);
    renderRail("s-aria");

    const [files, preview] = store.getSnapshot().tabs;
    const filesChip = screen.getByTestId("workspace-tab-files");
    const previewChip = screen.getByTestId("workspace-tab-preview");

    expect(filesChip).toHaveAttribute("aria-selected", "true");
    expect(previewChip).toHaveAttribute("aria-selected", "false");

    expect(filesChip).toHaveAttribute("aria-controls", panelDomId(files.id));
    const panel = document.getElementById(panelDomId(files.id));
    expect(panel).not.toBeNull();
    expect(panel).toHaveAttribute("role", "tabpanel");
    expect(panel).toHaveAttribute("aria-labelledby", tabDomId(files.id));
    expect(document.getElementById(tabDomId(files.id))).toBe(filesChip);

    // The inactive chip points at a panel that is not rendered (it is not
    // keepMounted), which is the documented behaviour for unmounted tabs.
    expect(previewChip).toHaveAttribute("aria-controls", panelDomId(preview.id));
  });
});

describe("WorkspaceTabStrip — keyboard navigation", () => {
  it("moves with ArrowRight / ArrowLeft (wrapping) and keeps a roving tabIndex", async () => {
    const user = userEvent.setup();
    seed("s-keys", ["files", "preview"]);
    renderRail("s-keys");

    const filesChip = screen.getByTestId("workspace-tab-files");
    const previewChip = screen.getByTestId("workspace-tab-preview");
    expect(filesChip).toHaveAttribute("tabindex", "0");
    expect(previewChip).toHaveAttribute("tabindex", "-1");

    filesChip.focus();
    await user.keyboard("{ArrowRight}");
    expect(previewChip).toHaveAttribute("aria-selected", "true");
    expect(filesChip).toHaveAttribute("aria-selected", "false");
    expect(previewChip).toHaveAttribute("tabindex", "0");
    expect(filesChip).toHaveAttribute("tabindex", "-1");

    await user.keyboard("{ArrowRight}");
    expect(filesChip).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{ArrowLeft}");
    expect(previewChip).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{Home}");
    expect(filesChip).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{End}");
    expect(previewChip).toHaveAttribute("aria-selected", "true");
  });
});

describe("WorkspaceTabStrip — add menu", () => {
  it("lists every registered kind and opens the picked one", async () => {
    const user = userEvent.setup();
    seed("s-add", ["files"]);
    renderRail("s-add");

    await user.click(screen.getByTestId("workspace-rail-add"));
    await user.click(await screen.findByText("Preview"));

    expect(screen.getByTestId("preview-body")).toBeInTheDocument();
    expect(screen.getAllByRole("tab")).toHaveLength(2);
  });
});

describe("WorkspaceTabStrip — keepMounted", () => {
  it("keeps a keepMounted body mounted and hidden while another tab is active", async () => {
    const user = userEvent.setup();
    registerTab(terminalTab);
    seed("s-keep", ["files", "preview", "terminal"]);
    renderRail("s-keep");

    // Active = files: the terminal body is mounted but hidden, the preview body
    // is not mounted at all.
    expect(screen.getByTestId("files-body")).toBeInTheDocument();
    expect(screen.queryByTestId("preview-body")).not.toBeInTheDocument();
    const termPanel = screen
      .getByTestId("terminal-body")
      .closest('[role="tabpanel"]');
    expect(termPanel).toHaveAttribute("hidden");

    await user.click(screen.getByTestId("workspace-tab-preview"));
    expect(screen.getByTestId("preview-body")).toBeInTheDocument();
    expect(screen.queryByTestId("files-body")).not.toBeInTheDocument();
    expect(
      screen.getByTestId("terminal-body").closest('[role="tabpanel"]'),
    ).toHaveAttribute("hidden");

    await user.click(screen.getByTestId("workspace-tab-terminal"));
    expect(
      screen.getByTestId("terminal-body").closest('[role="tabpanel"]'),
    ).not.toHaveAttribute("hidden");
    expect(screen.queryByTestId("preview-body")).not.toBeInTheDocument();
  });
});
