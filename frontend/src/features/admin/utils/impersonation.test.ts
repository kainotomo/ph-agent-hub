// =============================================================================
// Admin impersonation eligibility — Issue #679
// =============================================================================

import { describe, expect, it } from "vitest";
import type { UserProfile } from "../../../services/auth";
import type { UserData } from "../services/admin";
import { canImpersonate } from "./impersonation";

function actor(overrides: Partial<UserProfile> = {}): UserProfile {
  return {
    id: "admin-1",
    email: "admin@example.com",
    display_name: "Admin",
    role: "admin",
    tenant_id: "tenant-1",
    is_active: true,
    default_model_id: null,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function target(overrides: Partial<UserData> = {}): UserData {
  return {
    id: "user-1",
    email: "user@example.com",
    display_name: "User",
    role: "user",
    tenant_id: "tenant-1",
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    total_tokens_in: 0,
    total_tokens_out: 0,
    total_cost: 0,
    ...overrides,
  };
}

describe("canImpersonate", () => {
  it("allows an admin to impersonate an active regular user", () => {
    expect(canImpersonate(actor(), target())).toBe(true);
  });

  it("allows an admin to impersonate an active manager", () => {
    expect(canImpersonate(actor(), target({ role: "manager" }))).toBe(true);
  });

  it("rejects managers and regular users", () => {
    expect(canImpersonate(actor({ role: "manager" }), target())).toBe(false);
    expect(canImpersonate(actor({ role: "user" }), target())).toBe(false);
    expect(canImpersonate(null, target())).toBe(false);
  });

  it("rejects self-impersonation", () => {
    expect(canImpersonate(actor(), target({ id: "admin-1" }))).toBe(false);
  });

  it("rejects inactive targets", () => {
    expect(canImpersonate(actor(), target({ is_active: false }))).toBe(false);
  });

  it("rejects administrator targets", () => {
    expect(canImpersonate(actor(), target({ role: "admin" }))).toBe(false);
  });
});
