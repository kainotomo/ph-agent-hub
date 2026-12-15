// =============================================================================
// Workspace Connections section tests (Issue #692)
// =============================================================================
// Covers the empty state, the create → generate-key flow and the explicit
// host-key trust flow.  The API service is mocked; no network is touched.
// =============================================================================

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceConnectionsSection } from "./WorkspaceConnectionsSection";
import type {
  WorkspaceConnectionData,
  WorkspaceCredentialData,
  WorkspaceTestResult,
} from "../../services/workspaces";

const mocks = vi.hoisted(() => ({
  listWorkspaces: vi.fn(),
  createWorkspace: vi.fn(),
  updateWorkspace: vi.fn(),
  deleteWorkspace: vi.fn(),
  enableWorkspace: vi.fn(),
  disableWorkspace: vi.fn(),
  testWorkspace: vi.fn(),
  setWorkspaceCredential: vi.fn(),
  deleteWorkspaceCredential: vi.fn(),
  getWorkspaceCredential: vi.fn(),
}));

vi.mock("../../services/workspaces", () => mocks);

vi.mock("../../providers/AuthProvider", () => ({
  useAuth: () => ({
    user: { id: "admin-1", role: "admin" },
  }),
}));

function connection(
  overrides: Partial<WorkspaceConnectionData> = {},
): WorkspaceConnectionData {
  return {
    id: "conn-1",
    tenant_id: "tenant-1",
    owner_user_id: "admin-1",
    name: "Dev box",
    host: "dev.example.com",
    port: 2222,
    ssh_user: "dev",
    root_path: "/srv/app",
    host_key_fingerprint: null,
    enabled: true,
    shared: false,
    can_manage: true,
    has_credential: false,
    credential_fingerprint: null,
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

function credential(): WorkspaceCredentialData {
  return {
    key_type: "ssh-ed25519",
    fingerprint: "SHA256:generated",
    public_key: "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITEST",
    has_passphrase: false,
  };
}

function testResult(
  overrides: Partial<WorkspaceTestResult> = {},
): WorkspaceTestResult {
  return {
    ok: false,
    code: "host_key_unpinned",
    message: "Verify the fingerprint",
    checks: {
      handshake: true,
      host_key: false,
      auth: false,
      root: false,
      helper: false,
    },
    observed_fingerprint: "SHA256:observed",
    pinned_fingerprint: null,
    helper_present: false,
    helper_version: null,
    helper_action: null,
    helper_error: null,
    warnings: [],
    ...overrides,
  };
}

// Neutral fixture for the passphrase-forwarding test below. Kept in a named
// constant instead of an inline credential-shaped literal sitting next to the
// `passphrase` key, so GitGuardian's Generic Password detector does not flag
// this test-only value (false positive, incident 43211701).
const TEST_UNLOCK_VALUE = "unit-test-unlock-value";

function renderSection() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <WorkspaceConnectionsSection />
    </QueryClientProvider>,
  );
}

describe("WorkspaceConnectionsSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listWorkspaces.mockResolvedValue({ items: [], total: 0 });
  });

  it("renders the empty state and opens the create form", async () => {
    const user = userEvent.setup();
    renderSection();

    expect(
      await screen.findByText(/No remote workspaces yet/i),
    ).toBeInTheDocument();

    await user.click(screen.getAllByRole("button", { name: /Add workspace/i })[0]);
    expect(
      await screen.findByText("Add remote workspace"),
    ).toBeInTheDocument();
  });

  it("renders the section as a card panel (Issue #702)", async () => {
    renderSection();

    await screen.findByText(/No remote workspaces yet/i);

    const section = document.getElementById("workspaces");
    expect(section).not.toBeNull();
    expect(section).toHaveClass("ant-card");
    expect(screen.getByText(/Remote workspaces/)).toBeInTheDocument();
    expect(
      screen.getByText(/Connect a machine over SSH so a chat can work/i),
    ).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: /Add workspace/i }).length,
    ).toBeGreaterThan(0);
  });

  it("rejects a private key in the fingerprint field", async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(
      (await screen.findAllByRole("button", { name: /Add workspace/i }))[0],
    );

    await user.type(
      screen.getByPlaceholderText("e.g. Staging server"),
      "New box",
    );
    await user.type(
      screen.getByPlaceholderText("dev.example.com or 10.0.0.5"),
      "new.example.com",
    );
    await user.type(screen.getByPlaceholderText("dev"), "dev");
    await user.type(screen.getByPlaceholderText("/srv/project"), "/srv/new");
    await user.type(
      screen.getByPlaceholderText("SHA256:…"),
      "-----BEGIN OPENSSH PRIVATE KEY-----",
    );
    await user.click(screen.getByRole("button", { name: "Create workspace" }));

    expect(
      await screen.findByText(/Enter a public SHA256/),
    ).toBeInTheDocument();
    expect(mocks.createWorkspace).not.toHaveBeenCalled();
  });

  it("creates a workspace and shows the generated public key once", async () => {
    const user = userEvent.setup();
    mocks.createWorkspace.mockResolvedValue(connection({ id: "conn-new" }));
    mocks.setWorkspaceCredential.mockResolvedValue(credential());

    renderSection();
    await user.click(
      (await screen.findAllByRole("button", { name: /Add workspace/i }))[0],
    );

    await user.type(
      screen.getByPlaceholderText("e.g. Staging server"),
      "New box",
    );
    await user.type(
      screen.getByPlaceholderText("dev.example.com or 10.0.0.5"),
      "new.example.com",
    );
    await user.type(screen.getByPlaceholderText("dev"), "dev");
    await user.type(screen.getByPlaceholderText("/srv/project"), "/srv/new");

    await user.click(screen.getByRole("button", { name: "Create workspace" }));

    await waitFor(() => expect(mocks.createWorkspace).toHaveBeenCalled());
    expect(
      await screen.findByText("SSH key — Dev box"),
    ).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", { name: "Generate a new key" }),
    );

    await waitFor(() =>
      expect(mocks.setWorkspaceCredential).toHaveBeenCalledWith("conn-new", {
        generate: true,
        private_key: null,
        passphrase: null,
      }),
    );
    expect(
      await screen.findByDisplayValue(credential().public_key),
    ).toBeInTheDocument();
  });

  it("submits the maximum session access ceiling", async () => {
    const user = userEvent.setup();
    mocks.createWorkspace.mockResolvedValue(
      connection({ id: "conn-new", max_session_access: "full" }),
    );
    mocks.setWorkspaceCredential.mockResolvedValue(credential());

    renderSection();
    await user.click(
      (await screen.findAllByRole("button", { name: /Add workspace/i }))[0],
    );

    await user.type(
      screen.getByPlaceholderText("e.g. Staging server"),
      "Limits box",
    );
    await user.type(
      screen.getByPlaceholderText("dev.example.com or 10.0.0.5"),
      "limits.example.com",
    );
    await user.type(screen.getByPlaceholderText("dev"), "dev");
    await user.type(screen.getByPlaceholderText("/srv/project"), "/srv/limits");

    await user.click(screen.getByLabelText("Maximum session access"));
    await user.click(await screen.findByTitle("Full access"));
    await user.click(screen.getByRole("button", { name: "Create workspace" }));

    await waitFor(() =>
      expect(mocks.createWorkspace).toHaveBeenCalledWith(
        expect.objectContaining({ max_session_access: "full" }),
      ),
    );
  });

  it("generates a key in one click from Add key", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.setWorkspaceCredential.mockResolvedValue(credential());

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Add key/i }));

    expect(screen.queryByRole("button", { name: "Install key" })).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Generate a new key" }),
    );

    await waitFor(() =>
      expect(mocks.setWorkspaceCredential).toHaveBeenCalledTimes(1),
    );
    expect(mocks.setWorkspaceCredential).toHaveBeenCalledWith("conn-1", {
      generate: true,
      private_key: null,
      passphrase: null,
    });
    expect(
      await screen.findByDisplayValue(credential().public_key),
    ).toBeInTheDocument();
  });

  it("imports a private key", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.setWorkspaceCredential.mockResolvedValue(credential());

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Add key/i }));
    await user.click(screen.getByRole("button", { name: "Import a key" }));

    expect(screen.getByRole("button", { name: "Install key" })).toBeDisabled();

    const keyText = "-----BEGIN OPENSSH PRIVATE KEY-----FAKE";
    await user.type(
      screen.getByPlaceholderText("-----BEGIN OPENSSH PRIVATE KEY-----"),
      keyText,
    );
    expect(screen.getByRole("button", { name: "Install key" })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Install key" }));

    await waitFor(() =>
      expect(mocks.setWorkspaceCredential).toHaveBeenCalledWith("conn-1", {
        generate: false,
        private_key: keyText,
        passphrase: null,
      }),
    );
  });

  it("reports a generation failure inside the dialog", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.setWorkspaceCredential.mockRejectedValue(
      new Error("The SSH key could not be generated"),
    );

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Add key/i }));
    await user.click(
      screen.getByRole("button", { name: "Generate a new key" }),
    );

    expect(
      await screen.findByText("The SSH key could not be generated"),
    ).toBeInTheDocument();
    expect(screen.getByText("SSH key — Dev box")).toBeInTheDocument();
    // The loading icon's leave animation can keep it in the accessible name
    // for a tick, so match the label rather than the exact accessible name.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Generate a new key/ }),
      ).toBeEnabled(),
    );
    expect(screen.queryByDisplayValue(credential().public_key)).toBeNull();
  });

  it("forwards the passphrase with the generated key", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.setWorkspaceCredential.mockResolvedValue(credential());

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Add key/i }));
    await user.type(
      screen.getByPlaceholderText("Used only to unlock the key inside the hub"),
      TEST_UNLOCK_VALUE,
    );
    await user.click(
      screen.getByRole("button", { name: "Generate a new key" }),
    );

    await waitFor(() =>
      expect(mocks.setWorkspaceCredential).toHaveBeenCalledWith("conn-1", {
        generate: true,
        private_key: null,
        passphrase: TEST_UNLOCK_VALUE,
      }),
    );
  });

  it("tests a connection and requires explicit host-key trust", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.testWorkspace
      .mockResolvedValueOnce(testResult())
      .mockResolvedValueOnce(
        testResult({
          ok: true,
          code: null,
          message: "Connection ready.",
          checks: {
            handshake: true,
            host_key: true,
            auth: true,
            root: true,
            helper: true,
          },
          warnings: [],
        }),
      );

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Test/i }));

    expect(
      await screen.findByRole("button", {
        name: /Trust this host key and test/i,
      }),
    ).toBeInTheDocument();
    expect(mocks.testWorkspace).toHaveBeenCalledWith("conn-1", false);

    await user.click(
      screen.getByRole("button", { name: /Trust this host key and test/i }),
    );

    await waitFor(() =>
      expect(mocks.testWorkspace).toHaveBeenLastCalledWith("conn-1", true),
    );
    expect(
      await screen.findByText("Connection ready."),
    ).toBeInTheDocument();
  });

  it("disables an enabled connection", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.disableWorkspace.mockResolvedValue(connection({ enabled: false }));

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Disable/i }));

    await waitFor(() =>
      expect(mocks.disableWorkspace).toHaveBeenCalledWith("conn-1"),
    );
  });

  it("shows the installed helper version or a not-installed tag", async () => {
    mocks.listWorkspaces.mockResolvedValue({
      items: [
        connection({ id: "conn-a", name: "Fresh box" }),
        connection({
          id: "conn-b",
          name: "Ready box",
          helper_version: "phub-remote 0.2.0",
        }),
      ],
      total: 2,
    });

    renderSection();

    expect(await screen.findByText("Helper phub-remote 0.2.0")).toBeInTheDocument();
    expect(screen.getByText("Helper not installed")).toBeInTheDocument();
  });

  it("reports an automatic helper install from the test modal", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.testWorkspace.mockResolvedValue(
      testResult({
        ok: true,
        code: null,
        message: "Connection ready. The remote helper was installed.",
        checks: {
          handshake: true,
          host_key: true,
          auth: true,
          root: true,
          helper: true,
        },
        helper_present: true,
        helper_version: "phub-remote 0.2.0",
        helper_action: "installed",
        warnings: [],
      }),
    );

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Test/i }));

    expect(
      await screen.findByText("Remote helper installed"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/phub-remote 0\.2\.0/),
    ).toBeInTheDocument();
  });

  it("reports a failed automatic helper install", async () => {
    const user = userEvent.setup();
    mocks.listWorkspaces.mockResolvedValue({
      items: [connection()],
      total: 1,
    });
    mocks.testWorkspace.mockResolvedValue(
      testResult({
        ok: true,
        code: null,
        message: "Connection ready.",
        checks: {
          handshake: true,
          host_key: true,
          auth: true,
          root: true,
          helper: false,
        },
        helper_action: "failed",
        helper_error: "helper_platform_unsupported",
        warnings: ["helper_missing"],
      }),
    );

    renderSection();
    await user.click(await screen.findByRole("button", { name: /Test/i }));

    expect(
      await screen.findByText(
        "Remote helper could not be installed automatically",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/helper_platform_unsupported/),
    ).toBeInTheDocument();
  });
});
