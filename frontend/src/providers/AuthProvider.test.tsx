// =============================================================================
// AuthProvider — impersonation state machine (Issue #679)
// =============================================================================

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AuthProvider, useAuth } from "./AuthProvider";

const state = vi.hoisted(() => {
  const admin = {
    id: "admin-1",
    email: "admin@example.com",
    display_name: "Admin",
    role: "admin",
    tenant_id: "tenant-1",
    is_active: true,
    default_model_id: null,
    created_at: "2026-01-01T00:00:00Z",
  };
  const target = {
    id: "user-1",
    email: "user@example.com",
    display_name: "User",
    role: "user",
    tenant_id: "tenant-1",
    is_active: true,
    default_model_id: null,
    created_at: "2026-01-01T00:00:00Z",
  };
  return {
    admin,
    target,
    token: "admin-token",
    getMe: vi.fn(),
    impersonateUser: vi.fn(),
    endImpersonation: vi.fn(),
    setImpersonationActive: vi.fn(),
    setImpersonationExpiredHandler: vi.fn(),
    expiredHandler: null as (() => void) | null,
  };
});

vi.mock("../services/auth", () => ({
  login: vi.fn(),
  logout: vi.fn().mockResolvedValue(undefined),
  getMe: state.getMe,
  getToken: () => state.token,
  setToken: (token: string | null) => {
    state.token = token ?? "";
  },
  impersonateUser: state.impersonateUser,
  endImpersonation: state.endImpersonation,
}));

vi.mock("../services/api", () => ({
  api: vi.fn(),
  ApiError: class ApiError extends Error {
    status: number;
    constructor(status: number, message: string) {
      super(message);
      this.status = status;
      this.name = "ApiError";
    }
  },
  setImpersonationActive: state.setImpersonationActive,
  setImpersonationExpiredHandler: (handler: (() => void) | null) => {
    state.expiredHandler = handler;
    state.setImpersonationExpiredHandler(handler);
  },
}));

function Probe() {
  const auth = useAuth();
  return (
    <div>
      <span data-testid="user">{auth.user?.id ?? "none"}</span>
      <span data-testid="impersonation">
        {auth.impersonation?.target.id ?? "none"}
      </span>
      <button onClick={() => void auth.startImpersonation("user-1")}>
        start
      </button>
      <button onClick={() => void auth.stopImpersonation()}>stop</button>
    </div>
  );
}

function renderProvider(client: QueryClient) {
  return render(
    <QueryClientProvider client={client}>
      <AuthProvider>
        <Probe />
      </AuthProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  state.token = "admin-token";
  state.expiredHandler = null;
  state.getMe.mockReset().mockResolvedValue(state.admin);
  state.impersonateUser.mockReset().mockResolvedValue({
    access_token: "impersonation-token",
    token_type: "bearer",
    expires_in: 1800,
    impersonated_user: state.target,
  });
  state.endImpersonation.mockReset().mockResolvedValue(undefined);
  state.setImpersonationActive.mockReset();
  state.setImpersonationExpiredHandler.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("AuthProvider impersonation", () => {
  it("swaps to the target identity and clears cached queries", async () => {
    const client = new QueryClient();
    const clearSpy = vi.spyOn(client, "clear");
    renderProvider(client);

    await screen.findByText("admin-1");
    fireEvent.click(screen.getByText("start"));

    await waitFor(() => {
      expect(screen.getByTestId("user")).toHaveTextContent("user-1");
    });
    expect(screen.getByTestId("impersonation")).toHaveTextContent("user-1");
    expect(state.token).toBe("impersonation-token");
    expect(state.setImpersonationActive).toHaveBeenCalledWith(true);
    expect(clearSpy).toHaveBeenCalled();
  });

  it("restores the admin identity and records the end event", async () => {
    const client = new QueryClient();
    renderProvider(client);

    await screen.findByText("admin-1");
    fireEvent.click(screen.getByText("start"));
    await waitFor(() => {
      expect(screen.getByTestId("user")).toHaveTextContent("user-1");
    });

    fireEvent.click(screen.getByText("stop"));

    await waitFor(() => {
      expect(screen.getByTestId("user")).toHaveTextContent("admin-1");
    });
    expect(screen.getByTestId("impersonation")).toHaveTextContent("none");
    expect(state.token).toBe("admin-token");
    expect(state.setImpersonationActive).toHaveBeenLastCalledWith(false);
    expect(state.endImpersonation).toHaveBeenCalledWith("user-1");
  });

  it("exits when the API reports the impersonation token expired", async () => {
    const client = new QueryClient();
    renderProvider(client);

    await screen.findByText("admin-1");
    fireEvent.click(screen.getByText("start"));
    await waitFor(() => {
      expect(screen.getByTestId("user")).toHaveTextContent("user-1");
    });

    await act(async () => {
      state.expiredHandler?.();
    });

    await waitFor(() => {
      expect(screen.getByTestId("user")).toHaveTextContent("admin-1");
    });
    expect(screen.getByTestId("impersonation")).toHaveTextContent("none");
    expect(state.token).toBe("admin-token");
  });
});
