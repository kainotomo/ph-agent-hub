// =============================================================================
// WorkspaceApprovalCard — Unit Tests
// =============================================================================
// Tests focus on: command rendering, workspace info, cwd, tool tag, policy tags,
// env warning alert, expiry display, button calls, and busy state.
// =============================================================================

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { WorkspaceApprovalCard } from "./WorkspaceApprovalCard";
import type { PendingApproval } from "../services/chat";

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const FIXTURE_APPROVAL: PendingApproval = {
  request_id: "req-123",
  run_id: "run-456",
  session_id: "sess-789",
  tool_name: "remote-exec",
  remote_tool: "exec",
  command: "rm -rf build",
  cwd: "sub",
  workspace: {
    id: "ws-001",
    name: "Dev box",
    host: "remote.example.com",
    root_path: null,
  },
  policy: [{ rule: "rm", match: "rm -rf" }],
  env_keys: ["SECRET"],
  created_at: "2024-01-01T00:00:00Z",
  expires_at: "2024-12-31T23:59:59Z",
};

// ---------------------------------------------------------------------------
// Mock API (not used in component tests per spec)
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function renderApprovalCard(approval: PendingApproval, options: {
  busy?: boolean;
  onApprove?: () => void;
  onDeny?: () => void;
  onCancel?: () => void;
} = {}) {
  return render(
    <WorkspaceApprovalCard
      approval={approval}
      busy={options.busy ?? false}
      onApprove={options.onApprove ?? vi.fn()}
      onDeny={options.onDeny ?? vi.fn()}
      onCancel={options.onCancel ?? vi.fn()}
    />
  );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("WorkspaceApprovalCard", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    // No cleanup needed for Card-based renders
  });

  // ── Rendering verification ─────────────────────────────────────────────

  it("renders the command, workspace name, cwd, tool tag, policy rule, and env warning without hunter2", () => {
    renderApprovalCard(FIXTURE_APPROVAL);

    // Command
    expect(screen.getByText("rm -rf build")).toBeInTheDocument();
    expect(screen.getByTestId("approval-command")).toBeInTheDocument();

    // Workspace name
    expect(screen.getByText("Dev box")).toBeInTheDocument();

    // Host
    expect(screen.getByText("(remote.example.com)")).toBeInTheDocument();

    // Tool tag
    expect(screen.getByText("exec")).toBeInTheDocument();

    // Policy rule with tooltip
    const policyTag = screen.getByText("rm");
    expect(policyTag).toHaveAttribute("title");
    expect(policyTag.getAttribute("title")!).toBe("rm -rf");

    // Working directory
    expect(screen.getByText("Working directory: sub")).toBeInTheDocument();

    // Env warning alert
    const envAlert = screen.getByText(
      "Environment variables set: SECRET (values are hidden)"
    );
    expect(envAlert).toBeInTheDocument();

    // Expiry
    expect(screen.getByText(/Expires/)).toBeInTheDocument();

    // Ensure hunter2 is NOT present
    expect(screen.queryByText("hunter2")).not.toBeInTheDocument();
    expect(screen.getByText(/values are hidden/)).toBeInTheDocument();
  });

  // ── Button click handlers ───────────────────────────────────────────────

  it("calls onApprove, onDeny, and onCancel exactly once when clicked", () => {
    const onApprove = vi.fn();
    const onDeny = vi.fn();
    const onCancel = vi.fn();

    renderApprovalCard(FIXTURE_APPROVAL, { onApprove, onDeny, onCancel });

    // Approve button
    const approveBtn = screen.getByTestId("approval-approve");
    expect(approveBtn).not.toHaveAttribute("disabled");
    approveBtn.click();
    expect(onApprove).toHaveBeenCalledTimes(1);

    // Deny button
    const denyBtn = screen.getByTestId("approval-deny");
    expect(denyBtn).not.toHaveAttribute("disabled");
    denyBtn.click();
    expect(onDeny).toHaveBeenCalledTimes(1);

    // Cancel button
    const cancelBtn = screen.getByTestId("approval-cancel");
    expect(cancelBtn).not.toHaveAttribute("disabled");
    cancelBtn.click();
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  // ── Busy state ─────────────────────────────────────────────────────────

  it("disables all buttons and shows loading text when busy is true", () => {
    const onApprove = vi.fn();
    const onDeny = vi.fn();
    const onCancel = vi.fn();

    renderApprovalCard(FIXTURE_APPROVAL, { busy: true, onApprove, onDeny, onCancel });

    const approveBtn = screen.getByTestId("approval-approve");
    expect(approveBtn).toHaveAttribute("disabled");
    expect((approveBtn as HTMLElement).textContent).toBe("Approving...");

    const denyBtn = screen.getByTestId("approval-deny");
    expect(denyBtn).toHaveAttribute("disabled");

    const cancelBtn = screen.getByTestId("approval-cancel");
    expect(cancelBtn).toHaveAttribute("disabled");
  });

  // ── Accessibility ───────────────────────────────────────────────────────

  it("has aria-labels on all buttons", () => {
    renderApprovalCard(FIXTURE_APPROVAL);

    const approveBtn = screen.getByTestId("approval-approve");
    expect(approveBtn).toHaveAttribute("aria-label", "Approve command");

    const denyBtn = screen.getByTestId("approval-deny");
    expect(denyBtn).toHaveAttribute("aria-label", "Deny command");

    const cancelBtn = screen.getByTestId("approval-cancel");
    expect(cancelBtn).toHaveAttribute("aria-label", "Cancel run");
  });

  // ── Edge cases ──────────────────────────────────────────────────────────

  it("handles null cwd", () => {
    const approval = { ...FIXTURE_APPROVAL, cwd: null };
    renderApprovalCard(approval);
    expect(screen.queryByText(/Working directory:/)).not.toBeInTheDocument();
  });

  it("handles empty env_keys", () => {
    const approval = { ...FIXTURE_APPROVAL, env_keys: [] };
    renderApprovalCard(approval);
    expect(screen.queryByText(/Environment variables set:/)).not.toBeInTheDocument();
  });

  it("handles null expires_at", () => {
    const approval = { ...FIXTURE_APPROVAL, expires_at: null };
    renderApprovalCard(approval);
    expect(screen.queryByText(/Expires/)).not.toBeInTheDocument();
  });

  it("handles invalid expires_at date", () => {
    const approval = { ...FIXTURE_APPROVAL, expires_at: "invalid-date" as any };
    renderApprovalCard(approval);
    expect(screen.queryByText(/Expires/)).not.toBeInTheDocument();
  });
});


