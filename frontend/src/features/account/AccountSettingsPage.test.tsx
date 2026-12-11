// =============================================================================
// Account Settings Page tests (Issue #676)
// =============================================================================
// Covers the in-place reconnect flow: the action is always available, OAuth
// reconnects pass the credential id (so the callback updates instead of
// duplicating), and manual accounts reopen their setup form pre-filled and
// save over the existing credential.
// =============================================================================

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AccountSettingsPage } from "./AccountSettingsPage";
import type { CredentialData } from "../../services/credentials";

const mocks = vi.hoisted(() => ({
  listCredentials: vi.fn(),
  createCredential: vi.fn(),
  updateCredential: vi.fn(),
  deleteCredential: vi.fn(),
  testConnection: vi.fn(),
  testRawImap: vi.fn(),
  getToolIdByType: vi.fn(),
  getGoogleOAuthUrl: vi.fn(),
  getMicrosoftOAuthUrl: vi.fn(),
}));

vi.mock("../../services/credentials", () => mocks);

vi.mock("./NotificationSettingsSection", () => ({
  NotificationSettingsSection: () => null,
}));

vi.mock("./WorkspaceConnectionsSection", () => ({
  WorkspaceConnectionsSection: () => null,
}));

function credential(overrides: Partial<CredentialData>): CredentialData {
  return {
    id: "cred-1",
    user_id: "user-1",
    tool_id: "tool-1",
    tool_type: "email",
    label: "Account",
    provider: "gmail",
    email_address: "user@example.com",
    is_default: false,
    status: "active",
    created_at: "",
    updated_at: "",
    ...overrides,
  };
}

function renderPage(initialEntries: string[] = ["/settings"]) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={initialEntries}>
        <AccountSettingsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const fakePopup = { location: { href: "" } } as unknown as Window;

describe("AccountSettingsPage reconnect", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    Object.values(mocks).forEach((mock) => mock.mockClear());
    vi.spyOn(window, "open").mockReturnValue(fakePopup);
  });

  it("offers reconnect on an active account and passes the credential id", async () => {
    const user = userEvent.setup();
    mocks.listCredentials.mockResolvedValue({
      items: [
        credential({
          id: "cred-gmail",
          provider: "gmail",
          tool_type: "email",
          label: "Work Gmail",
          is_default: true,
        }),
      ],
      total: 1,
    });
    mocks.getGoogleOAuthUrl.mockResolvedValue({
      url: "https://accounts.google.com/consent",
      state: "state-1",
    });

    renderPage();

    const reconnect = await screen.findByTitle("Reconnect account");
    await user.click(reconnect);

    await waitFor(() =>
      expect(mocks.getGoogleOAuthUrl).toHaveBeenCalledWith(
        "email_tool",
        "cred-gmail",
      ),
    );
    expect(window.open).toHaveBeenCalledWith(
      "https://accounts.google.com/consent",
      "_blank",
      "width=600,height=700",
    );
  });

  it("reconnects an expired calendar account with its own tool scopes", async () => {
    const user = userEvent.setup();
    mocks.listCredentials.mockResolvedValue({
      items: [
        credential({
          id: "cred-outlook",
          provider: "outlook",
          tool_type: "calendar",
          label: "Work Calendar",
          status: "expired",
        }),
      ],
      total: 1,
    });
    mocks.getMicrosoftOAuthUrl.mockResolvedValue({
      url: "https://login.microsoftonline.com/consent",
      state: "state-2",
    });

    renderPage();

    await user.click(await screen.findByTitle("Reconnect account"));

    await waitFor(() =>
      expect(mocks.getMicrosoftOAuthUrl).toHaveBeenCalledWith(
        "calendar_tool",
        "cred-outlook",
      ),
    );
  });

  it("reopens the IMAP form pre-filled and updates the existing credential", async () => {
    const user = userEvent.setup();
    mocks.listCredentials.mockResolvedValue({
      items: [
        credential({
          id: "cred-imap",
          provider: "imap",
          tool_type: "email",
          label: "Personal IMAP",
          email_address: "me@example.com",
          public_config: {
            imap_host: "imap.example.com",
            imap_port: 993,
            smtp_host: "smtp.example.com",
            smtp_port: 587,
            username: "me@example.com",
          },
        }),
      ],
      total: 1,
    });
    mocks.updateCredential.mockResolvedValue(
      credential({ id: "cred-imap", provider: "imap", label: "Personal IMAP" }),
    );

    renderPage();

    await user.click(await screen.findByTitle("Reconnect account"));

    expect(
      await screen.findByText(/Reconnect Email Account \(IMAP\)/i),
    ).toBeInTheDocument();
    expect(screen.getByDisplayValue("imap.example.com")).toBeInTheDocument();
    expect(
      (screen.getByDisplayValue("me@example.com") as HTMLInputElement).disabled,
    ).toBe(true);

    await user.type(screen.getByPlaceholderText("App password"), "app-password");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(mocks.updateCredential).toHaveBeenCalledWith(
        "cred-imap",
        expect.objectContaining({
          label: "Personal IMAP",
          credentials: expect.objectContaining({
            imap_host: "imap.example.com",
            password: "app-password",
          }),
        }),
      ),
    );
    expect(mocks.createCredential).not.toHaveBeenCalled();
  });
});
