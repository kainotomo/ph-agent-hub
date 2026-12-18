// =============================================================================
// PH Agent Hub — Workspace rail store (Issue #732)
// =============================================================================
// One store per session id, kept in a module-level map and dropped when its
// last subscriber unsubscribes.  The store owns the rail state for a session:
// expanded/width, the open tabs, the active tab and the live (never persisted)
// per-tab state.  Every action except `setTabState` notifies subscribers and
// persists the layout; the store also subscribes to the tab registry so a tab
// whose kind is no longer registered is dropped instead of rendered empty.
// =============================================================================

import {
  clampRailWidth,
  loadRailLayout,
  saveRailLayout,
} from "./layout";
import {
  getWorkspaceTabByKind,
  safeTabTitle,
  subscribeWorkspaceTabs,
  tabIdentityParams,
} from "./registry";
import { paramsKey, tabInstanceId } from "./paramsKey";
import type {
  WorkspaceRailSnapshot,
  WorkspaceTabInstance,
  WorkspaceTabParams,
} from "./types";

export interface SessionRailActions {
  setExpanded(expanded: boolean): void;
  /** Clamped to [RAIL_MIN_WIDTH, RAIL_MAX_WIDTH]. */
  setWidth(width: number): void;
  /**
   * Open a tab.  An open tab with the same (kind, params) is focused instead
   * of duplicated.  Returns the tab id, or null when no definition is
   * registered for `kind`.
   */
  openTab(kind: string, params?: WorkspaceTabParams): string | null;
  focusTab(id: string): void;
  closeTab(id: string): void;
  setParams(id: string, patch: WorkspaceTabParams): void;
  /** `null` clears the override and restores the derived title. */
  setTitle(id: string, title: string | null): void;
  setTabState(id: string, patch: Record<string, unknown>): void;
}

export interface SessionRailStore extends SessionRailActions {
  subscribe(listener: () => void): () => void;
  getSnapshot(): WorkspaceRailSnapshot;
}

const stores = new Map<string, SessionRailStore>();

function createStore(sessionId: string): SessionRailStore {
  const initial = loadRailLayout(sessionId);

  let expanded = initial.expanded;
  let width = initial.width;
  let tabs: WorkspaceTabInstance[] = initial.tabs;
  let activeTabId: string | null = initial.activeTabId;
  const tabState: Record<string, Record<string, unknown>> = {};

  const listeners = new Set<() => void>();
  let registryUnsubscribe: (() => void) | null = null;

  let snapshot: WorkspaceRailSnapshot = buildSnapshot();

  function buildSnapshot(): WorkspaceRailSnapshot {
    return {
      expanded,
      width,
      tabs: tabs.slice(),
      activeTabId,
      tabState: { ...tabState },
    };
  }

  function emit(): void {
    snapshot = buildSnapshot();
    for (const listener of Array.from(listeners)) listener();
  }

  function persist(): void {
    saveRailLayout(sessionId, { expanded, width, tabs, activeTabId });
  }

  function setExpanded(next: boolean): void {
    if (expanded === next) return;
    expanded = next;
    persist();
    emit();
  }

  function setWidth(next: number): void {
    const clamped = clampRailWidth(next);
    if (clamped === width) return;
    width = clamped;
    persist();
    emit();
  }

  function focusTab(id: string): void {
    if (activeTabId === id) return;
    if (!tabs.some((tab) => tab.id === id)) return;
    activeTabId = id;
    persist();
    emit();
  }

  function openTab(
    kind: string,
    params: WorkspaceTabParams = {},
  ): string | null {
    const definition = getWorkspaceTabByKind(kind);
    if (!definition) return null;

    let effectiveParams = params;
    if (
      definition.initialParams &&
      params &&
      typeof params === "object" &&
      Object.keys(params).length === 0
    ) {
      try {
        const initial = definition.initialParams();
        if (
          initial &&
          typeof initial === "object" &&
          !Array.isArray(initial)
        ) {
          effectiveParams = initial;
        }
      } catch {
        // A broken initialParams falls back to the (empty) params object.
      }
    }

    const id = tabInstanceId(kind, tabIdentityParams(kind, effectiveParams));
    const existing = tabs.find((tab) => tab.id === id);
    if (existing) {
      // Same (kind, params) => focus, never duplicate.  New params are merged
      // into the live tab (Issue #736: line/navigation revisions delivered to
      // an already-open preview), while omitted params keep their old value so
      // opening Files with `{}` never clears its expanded directories.
      const merged = { ...existing.params, ...effectiveParams };
      const paramsChanged =
        paramsKey(merged) !== paramsKey(existing.params);
      let changed = false;
      if (paramsChanged) {
        const title = existing.titlePinned
          ? existing.title
          : safeTabTitle(definition, merged);
        tabs = tabs.map((tab) =>
          tab.id === id ? { ...tab, params: merged, title } : tab,
        );
        changed = true;
      }
      if (activeTabId !== id || !expanded) {
        activeTabId = id;
        expanded = true;
        changed = true;
      }
      if (changed) {
        persist();
        emit();
      }
      return existing.id;
    }

    const tab: WorkspaceTabInstance = {
      id,
      kind,
      params: { ...effectiveParams },
      title: safeTabTitle(definition, effectiveParams),
      titlePinned: false,
    };
    tabs = [...tabs, tab];
    activeTabId = id;
    expanded = true;
    persist();
    emit();
    return id;
  }

  function closeTab(id: string): void {
    const index = tabs.findIndex((tab) => tab.id === id);
    if (index === -1) return;
    const closing = tabs[index];
    const definition = getWorkspaceTabByKind(closing.kind);
    if (definition?.onClose) {
      try {
        definition.onClose(closing.params, closing);
      } catch {
        // A failed close hook must never keep a closed tab in the rail.
      }
    }
    tabs = tabs.filter((tab) => tab.id !== id);
    delete tabState[id];
    if (activeTabId === id) {
      // Neighbour to the right, else to the left, else the start page.
      const next = tabs[index] ?? tabs[index - 1] ?? null;
      activeTabId = next ? next.id : null;
    }
    persist();
    emit();
  }

  function setParams(id: string, patch: WorkspaceTabParams): void {
    const index = tabs.findIndex((tab) => tab.id === id);
    if (index === -1) return;
    const current = tabs[index];
    const params = { ...current.params, ...patch };
    const nextId = tabInstanceId(
      current.kind,
      tabIdentityParams(current.kind, params),
    );

    if (nextId !== current.id) {
      const existing = tabs.find((tab) => tab.id === nextId);
      if (existing) {
        // Never two tabs with one identity: drop this one, focus the other.
        tabs = tabs.filter((tab) => tab.id !== id);
        delete tabState[id];
        activeTabId = existing.id;
        persist();
        emit();
        return;
      }
    }

    const definition = getWorkspaceTabByKind(current.kind);
    const title = current.titlePinned
      ? current.title
      : definition
        ? safeTabTitle(definition, params)
        : current.title;

    const nextTabs = tabs.slice();
    nextTabs[index] = { ...current, id: nextId, params, title };
    tabs = nextTabs;

    if (nextId !== id) {
      if (tabState[id]) {
        tabState[nextId] = tabState[id];
        delete tabState[id];
      }
      if (activeTabId === id) activeTabId = nextId;
    }
    persist();
    emit();
  }

  function setTitle(id: string, title: string | null): void {
    const index = tabs.findIndex((tab) => tab.id === id);
    if (index === -1) return;
    const current = tabs[index];
    const trimmed = typeof title === "string" ? title.trim() : "";
    const definition = getWorkspaceTabByKind(current.kind);
    const next: WorkspaceTabInstance = trimmed
      ? { ...current, title: trimmed, titlePinned: true }
      : {
          ...current,
          title: definition
            ? safeTabTitle(definition, current.params)
            : current.title,
          titlePinned: false,
        };
    if (next.title === current.title && next.titlePinned === current.titlePinned) {
      return;
    }
    const nextTabs = tabs.slice();
    nextTabs[index] = next;
    tabs = nextTabs;
    persist();
    emit();
  }

  function setTabState(id: string, patch: Record<string, unknown>): void {
    if (!tabs.some((tab) => tab.id === id)) return;
    tabState[id] = { ...(tabState[id] ?? {}), ...patch };
    emit();
  }

  function pruneUnregistered(): void {
    const kept = tabs.filter(
      (tab) => getWorkspaceTabByKind(tab.kind) !== undefined,
    );
    if (kept.length === tabs.length) return;
    const keptIds = new Set(kept.map((tab) => tab.id));
    for (const tab of tabs) {
      if (!keptIds.has(tab.id)) delete tabState[tab.id];
    }
    tabs = kept;
    if (!activeTabId || !keptIds.has(activeTabId)) {
      activeTabId = kept.length > 0 ? kept[0].id : null;
    }
    persist();
    emit();
  }

  function stopRegistry(): void {
    if (registryUnsubscribe) {
      registryUnsubscribe();
      registryUnsubscribe = null;
    }
  }

  const store: SessionRailStore = {
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      if (!registryUnsubscribe) {
        registryUnsubscribe = subscribeWorkspaceTabs(pruneUnregistered);
      }
      return () => {
        listeners.delete(listener);
        if (listeners.size === 0) {
          stopRegistry();
          if (stores.get(sessionId) === store) stores.delete(sessionId);
        }
      };
    },
    getSnapshot: () => snapshot,
    setExpanded,
    setWidth,
    openTab,
    focusTab,
    closeTab,
    setParams,
    setTitle,
    setTabState,
  };

  return store;
}

const storeListeners = new Set<() => void>();

/**
 * Subscribe to "a rail store for some session now exists" (Issue #770).
 *
 * A reader outside the rail (a chat tool result offering "Run in terminal")
 * renders before or after the rail in the same commit; this lets it notice the
 * rail appearing without creating a store of its own.
 */
export function subscribeSessionRailStores(listener: () => void): () => void {
  storeListeners.add(listener);
  return () => {
    storeListeners.delete(listener);
  };
}

/** The (shared) rail store of one session. */
export function getSessionRailStore(sessionId: string): SessionRailStore {
  const existing = stores.get(sessionId);
  if (existing) return existing;
  const store = createStore(sessionId);
  stores.set(sessionId, store);
  for (const listener of Array.from(storeListeners)) {
    try {
      listener();
    } catch {
      // A listener that throws must not break the rail.
    }
  }
  return store;
}

/**
 * The rail store of one session when it already exists, else null.
 *
 * Issue #770 — a reader outside the rail (a chat tool result that offers
 * "Run in terminal") must not create a store: creating one would leave an
 * unwatched store behind and make a session with no rail look like one.
 */
export function peekSessionRailStore(
  sessionId: string,
): SessionRailStore | null {
  return stores.get(sessionId) ?? null;
}
