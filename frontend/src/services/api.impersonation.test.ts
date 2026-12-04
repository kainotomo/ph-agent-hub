// =============================================================================
// services/api — impersonation guard (Issue #679)
// =============================================================================
// While an administrator impersonates a user the API client must never
// silently refresh back into the admin session.  A 401 invokes the provider's
// expiry handler instead of calling /auth/refresh.
// =============================================================================

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

const mockFetch = vi.hoisted(() => vi.fn());
vi.stubGlobal("fetch", mockFetch);

function jsonResponse(status: number, body: unknown) {
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: () => "application/json" },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

describe("api impersonation guard (Issue #679)", () => {
  beforeEach(() => {
    vi.resetModules();
    mockFetch.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("does not refresh on 401 while impersonating", async () => {
    const api = await import("./api");
    const expired = vi.fn();
    api.setToken("impersonation-token");
    api.setImpersonationActive(true);
    api.setImpersonationExpiredHandler(expired);
    mockFetch.mockResolvedValueOnce(
      jsonResponse(401, { detail: "Invalid or expired token" }),
    );

    await expect(api.api("/users/me")).rejects.toMatchObject({ status: 401 });

    expect(expired).toHaveBeenCalledTimes(1);
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it("refuses to refresh an impersonation token", async () => {
    const api = await import("./api");
    api.setImpersonationActive(true);

    await expect(api.refreshAccessToken()).resolves.toBeNull();
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it("refreshes normally once impersonation has ended", async () => {
    const api = await import("./api");
    api.setImpersonationActive(false);
    mockFetch.mockResolvedValueOnce(
      jsonResponse(200, { access_token: "admin-token" }),
    );

    await expect(api.refreshAccessToken()).resolves.toBe("admin-token");
    expect(mockFetch).toHaveBeenCalledTimes(1);
    expect(mockFetch.mock.calls[0][0]).toContain("/auth/refresh");
  });
});
