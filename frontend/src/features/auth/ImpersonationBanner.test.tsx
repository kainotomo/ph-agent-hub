// =============================================================================
// ImpersonationBanner — Issue #679
// =============================================================================

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ImpersonationState } from "../../providers/AuthProvider";
import { ImpersonationBanner } from "./ImpersonationBanner";

const mockStopImpersonation = vi.hoisted(() => vi.fn());
const mockAuth = vi.hoisted(() => ({
  impersonation: null as ImpersonationState | null,
}));

vi.mock("../../providers/AuthProvider", () => ({
  useAuth: () => ({
    impersonation: mockAuth.impersonation,
    stopImpersonation: mockStopImpersonation,
  }),
}));

const IMPERSONATION: ImpersonationState = {
  actor: {
    id: "admin-1",
    email: "admin@example.com",
    display_name: "Admin User",
    role: "admin",
    tenant_id: "tenant-1",
    is_active: true,
    default_model_id: null,
    created_at: "2026-01-01T00:00:00Z",
  },
  target: {
    id: "user-1",
    email: "jane@example.com",
    display_name: "Jane Doe",
    role: "user",
    tenant_id: "tenant-1",
    is_active: true,
    default_model_id: null,
    created_at: "2026-01-01T00:00:00Z",
  },
  expiresAt: Date.now() + 30 * 60 * 1000,
};

afterEach(() => {
  cleanup();
  mockStopImpersonation.mockReset();
  mockAuth.impersonation = null;
});

describe("ImpersonationBanner", () => {
  it("renders nothing when no impersonation is active", () => {
    render(<ImpersonationBanner />);
    expect(screen.queryByTestId("impersonation-banner")).not.toBeInTheDocument();
  });

  it("shows the target and the acting administrator", () => {
    mockAuth.impersonation = IMPERSONATION;
    render(<ImpersonationBanner />);

    expect(screen.getByTestId("impersonation-banner")).toBeInTheDocument();
    expect(
      screen.getByText(/Impersonating Jane Doe \(jane@example.com\)/),
    ).toBeInTheDocument();
    expect(screen.getByText(/Started by Admin User/)).toBeInTheDocument();
    expect(screen.getByText(/Reload ends this session/)).toBeInTheDocument();
  });

  it("exits impersonation from the banner action", () => {
    mockAuth.impersonation = IMPERSONATION;
    render(<ImpersonationBanner />);

    fireEvent.click(
      screen.getByRole("button", { name: "Exit impersonation" }),
    );
    expect(mockStopImpersonation).toHaveBeenCalledTimes(1);
  });
});
