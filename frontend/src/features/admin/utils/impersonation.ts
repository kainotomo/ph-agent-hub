// =============================================================================
// PH Agent Hub — Admin impersonation eligibility (Issue #679)
// =============================================================================
// Single source of truth for whether the current actor may impersonate a user.
// The backend enforces the same rules; this only controls what the UI exposes.
// =============================================================================

import type { UserProfile } from "../../../services/auth";
import type { UserData } from "../services/admin";

/**
 * Administrators may impersonate active managers/users, but never themselves
 * or another administrator.
 */
export function canImpersonate(
  actor: UserProfile | null,
  target: UserData,
): boolean {
  if (!actor || actor.role !== "admin") {
    return false;
  }
  if (target.id === actor.id) {
    return false;
  }
  if (!target.is_active) {
    return false;
  }
  return target.role !== "admin";
}
