// =============================================================================
// PH Agent Hub — Workspace tab identity key (Issue #732)
// =============================================================================
// Two tabs are the same tab when their kind and params are the same, so params
// need a stable, key-order-independent key.  Object keys are sorted
// recursively, array order is kept, and values JSON cannot carry (undefined,
// functions, symbols) are dropped instead of throwing.
// =============================================================================

import type { WorkspaceTabParams } from "./types";

function normalise(value: unknown): unknown {
  if (value === null) return null;
  if (Array.isArray(value)) {
    return value.map((item) => {
      const out = normalise(item);
      return out === undefined ? null : out;
    });
  }
  if (typeof value === "object") {
    const source = value as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(source).sort()) {
      const child = normalise(source[key]);
      if (child === undefined) continue;
      out[key] = child;
    }
    return out;
  }
  if (
    typeof value === "string" ||
    typeof value === "boolean" ||
    typeof value === "number"
  ) {
    return value;
  }
  return undefined;
}

/** Stable key for a params object — JSON with object keys sorted recursively. */
export function paramsKey(
  params: WorkspaceTabParams | null | undefined,
): string {
  const source = params && typeof params === "object" ? params : {};
  return JSON.stringify(normalise(source) ?? {}) ?? "{}";
}

/** Instance identity of a tab: `${kind}:${paramsKey(params)}`. */
export function tabInstanceId(
  kind: string,
  params: WorkspaceTabParams | null | undefined,
): string {
  return `${kind}:${paramsKey(params)}`;
}
