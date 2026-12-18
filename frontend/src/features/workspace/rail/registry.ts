// =============================================================================
// PH Agent Hub — Workspace tab registry (Issue #732)
// =============================================================================
// The stable surface the tab issues (#734 files, #735 search, #736 preview,
// #738 terminal) call.  The registry holds no React state and persists
// nothing: `listWorkspaceTabs()` returns a frozen snapshot whose identity only
// changes when the registry is mutated, which is what useSyncExternalStore
// needs.
// =============================================================================

import type {
  RegisteredWorkspaceTab,
  WorkspaceTabDefinition,
  WorkspaceTabParams,
} from "./types";

const DEFAULT_ORDER = 1000;

const registry = new Map<string, RegisteredWorkspaceTab>();
const listeners = new Set<() => void>();
let snapshot: RegisteredWorkspaceTab[] | null = null;

function orderOf(definition: RegisteredWorkspaceTab): number {
  return definition.guide?.order ?? DEFAULT_ORDER;
}

/** Registry order: guide order, then kind, then id. */
function compareDefinitions(
  a: RegisteredWorkspaceTab,
  b: RegisteredWorkspaceTab,
): number {
  const byOrder = orderOf(a) - orderOf(b);
  if (byOrder !== 0) return byOrder;
  if (a.kind !== b.kind) return a.kind < b.kind ? -1 : 1;
  if (a.id === b.id) return 0;
  return a.id < b.id ? -1 : 1;
}

/** Which definition owns a kind: lowest (guide order, id). */
function compareKindOwners(
  a: RegisteredWorkspaceTab,
  b: RegisteredWorkspaceTab,
): number {
  const byOrder = orderOf(a) - orderOf(b);
  if (byOrder !== 0) return byOrder;
  if (a.id === b.id) return 0;
  return a.id < b.id ? -1 : 1;
}

function notify(): void {
  snapshot = null;
  for (const listener of Array.from(listeners)) {
    try {
      listener();
    } catch {
      // A broken subscriber must not stop the rest from being notified.
    }
  }
}

/**
 * Register a workspace tab.  Re-registering an existing `id` replaces the
 * definition (HMR, per-test re-registration) instead of duplicating it.
 * Returns the unregister function.
 */
export function registerWorkspaceTab<P extends WorkspaceTabParams>(
  definition: WorkspaceTabDefinition<P>,
): () => void {
  if (!definition || typeof definition !== "object") {
    throw new Error("registerWorkspaceTab: a tab definition is required");
  }
  const id = typeof definition.id === "string" ? definition.id.trim() : "";
  const kind =
    typeof definition.kind === "string" ? definition.kind.trim() : "";
  if (!id) throw new Error("registerWorkspaceTab: 'id' must not be empty");
  if (!kind) throw new Error("registerWorkspaceTab: 'kind' must not be empty");

  const stored = {
    ...definition,
    id,
    kind,
  } as unknown as RegisteredWorkspaceTab;

  registry.set(id, stored);
  notify();

  return () => {
    if (registry.get(id) === stored) {
      registry.delete(id);
      notify();
    }
  };
}

/** Frozen, sorted snapshot — identity changes only when the registry changes. */
export function listWorkspaceTabs(): RegisteredWorkspaceTab[] {
  if (snapshot === null) {
    snapshot = Object.freeze(
      [...registry.values()].sort(compareDefinitions),
    ) as unknown as RegisteredWorkspaceTab[];
  }
  return snapshot;
}

export function getWorkspaceTabByKind(
  kind: string,
): RegisteredWorkspaceTab | undefined {
  let best: RegisteredWorkspaceTab | undefined;
  for (const definition of registry.values()) {
    if (definition.kind !== kind) continue;
    if (!best || compareKindOwners(definition, best) < 0) best = definition;
  }
  return best;
}

/** One representative definition per kind, in registry order (first wins). */
export function listWorkspaceKinds(): RegisteredWorkspaceTab[] {
  const seen = new Set<string>();
  const kinds: RegisteredWorkspaceTab[] = [];
  for (const definition of listWorkspaceTabs()) {
    if (seen.has(definition.kind)) continue;
    seen.add(definition.kind);
    kinds.push(definition);
  }
  return kinds;
}

/**
 * One representative definition per kind, restricted to the kinds a user may
 * open stand-alone (the collapsed strip, the start page and the add menu).
 * `guide` is the "user-openable" marker: a kind that needs params, such as
 * Preview, has no guide and is opened by its owner instead (Issue #769).
 */
export function listOpenableWorkspaceKinds(): RegisteredWorkspaceTab[] {
  return listWorkspaceKinds().filter(
    (definition) => definition.guide !== undefined,
  );
}

export function subscribeWorkspaceTabs(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * The params that identify a tab instance for `kind`.  A definition may map
 * its params down to the fields that name the tab; without `identityParams`
 * every param is identity, which is the #732 contract.
 */
export function tabIdentityParams(
  kind: string,
  params: WorkspaceTabParams,
): WorkspaceTabParams {
  const definition = getWorkspaceTabByKind(kind);
  const select = definition?.identityParams;
  if (!select) return params;
  try {
    const identity = select(params);
    return identity &&
      typeof identity === "object" &&
      !Array.isArray(identity)
      ? identity
      : params;
  } catch {
    return params;
  }
}

/**
 * `title(params)` when it produces a non-empty string, `kind` when it throws
 * or returns anything else — a future title that assumes `params.filePath`
 * must never break the strip, the start page or the add menu.  The params
 * argument is optional because guide/start-page labels call a definition
 * without an instance (Issue #736: the Preview tab's title is the basename of
 * the opened path).
 */
export function safeTabTitle(
  definition: RegisteredWorkspaceTab,
  params: WorkspaceTabParams = {},
): string {
  try {
    const title = definition.title(params);
    if (typeof title === "string" && title.trim()) return title;
  } catch {
    // fall through to the kind
  }
  return definition.kind;
}
