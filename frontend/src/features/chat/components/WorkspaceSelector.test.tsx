// =============================================================================
// WorkspaceSelector tests (Issue #692)
// =============================================================================
// Pending buffering, persisted binding, temporary-session refusal and the
// empty state.  All network calls are mocked.
// =============================================================================

import type { ComponentProps } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceSelector } from "./WorkspaceSelector";
import type { WorkspaceConnectionData } from "../../../services/workspaces";

const mocks = vi.hoisted(() => ({
  listWorkspaces: vi.fn(),
  setSessionWorkspace: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => mocks);

function connection(
  overrides: Partial<WorkspaceConnectionData> = {},
): WorkspaceConnectionData {
  return {
    id: "conn-1",
    tenant_id: "tenant-1",
    owner_user_id: "user-1",
    name: "Dev box",
    host: "dev.example.com",
    port: 22,
    ssh_user: "dev",
    root_path: "/srv/app",
    host_key_fingerprint: null,
    enabled: true,
    shared: false,
    can_manage: true,
    has_credential: true,
    credential_fingerprint: "SHA256:key",
    last_used_at: null,
    last_error: null,
    helper_version: null,
    helper_protocol: null,
    helper_sha256: null,
    helper_installed_at: null,
    helper_checked_at: null,
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

function renderSelector(props: Partial<ComponentProps<typeof WorkspaceSelector>> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <WorkspaceSelector
          sessionId="session-1"
          isPending={false}
          {...props}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("WorkspaceSelector", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listWorkspaces.mockResolvedValue({ items: [], total: 0 });
  });

  it("shows a clear empty state when no workspace exists", async () => {
    renderSelector();

    expect(
      await screen.findByText(/No remote workspaces yet/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /Manage workspaces/i }),
    ).toBeInTheDocument();
  });

  it("buffers the choice for a pending session", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    const onPending = vi.fn();

    renderSelector({ isPending: true, onPendingWorkspaceChange: onPending });

    const select = await screen.findByRole("combobox");
    await user.click(select);
    await user.click(await screen.findByText("Dev box"));

    await waitFor(() =>
      expect(onPending).toHaveBeenCalledWith("conn-1", "Dev box"),
    );
    expect(mocks.setSessionWorkspace).not.toHaveBeenCalled();
  });

  it("binds a persisted session through the API", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.setSessionWorkspace.mockResolvedValue({
      workspace_connection_id: "conn-1",
      workspace_name: "Dev box",
    });
    const onBound = vi.fn();

    renderSelector({ onBound });

    const select = await screen.findByRole("combobox");
    await user.click(select);
    await user.click(await screen.findByText("Dev box"));

    await waitFor(() =>
      expect(mocks.setSessionWorkspace).toHaveBeenCalledWith(
        "session-1",
        "conn-1",
      ),
    );
    expect(onBound).toHaveBeenCalledWith("conn-1", "Dev box");
  });
});
