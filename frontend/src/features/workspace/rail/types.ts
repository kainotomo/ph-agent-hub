// =============================================================================
// PH Agent Hub — Workspace right rail types (Issue #732)
// =============================================================================

import type { ReactNode } from "react";

export type WorkspaceTabParams = Record<string, unknown>;

/**
 * Session facts a tab body can read through `useWorkspaceSession()`.  The
 * shell owns these; a tab never has to receive them as its own params.
 */
export interface WorkspaceSessionInfo {
  sessionId: string;
  connectionId: string;
  connectionName: string | null;
  /** The session folder relative to the connection root (`null` = root). */
  workspacePath: string | null;
  /**
   * Open (or focus) a tab in this session's rail.  Returns the tab id, or
   * `null` when no definition is registered for `kind` — callers that open a
   * future tab kind (e.g. preview, #736) may call this safely before it exists.
   */
  openTab: (kind: string, params?: WorkspaceTabParams) => string | null;
}

export interface WorkspaceTabGuide {
  /** Start-page order; lower comes first. */
  order: number;
  description: string;
}

/**
 * Live handle a tab body receives — `useWorkspaceTab()` returns it.
 * `state` is in memory only and dies with the tab; it is never persisted.
 */
export interface WorkspaceTabHandle<
  P extends WorkspaceTabParams = WorkspaceTabParams,
> {
  readonly id: string;
  readonly kind: string;
  readonly params: P;
  readonly title: string;
  readonly state: Record<string, unknown>;
  setParams(patch: Partial<P>): void;
  setState(patch: Record<string, unknown>): void;
  setTitle(title: string): void;
  close(): void;
}

export interface WorkspaceTabDefinition<
  P extends WorkspaceTabParams = WorkspaceTabParams,
> {
  /** Unique registration id, e.g. `@phub/files`. */
  id: string;
  /** Group a tab belongs to; the rail strip shows one button per kind. */
  kind: string;
  /** Must tolerate an empty params object — the shell calls it with `{}`. */
  title: (params: P) => string;
  icon: ReactNode;
  /** Present => the kind is offered on the start page. */
  guide?: WorkspaceTabGuide;
  /**
   * Params for a tab opened without any params (e.g. from the add menu, the
   * strip or the start page).  The shell calls it before resolving the tab's
   * identity, which is how a terminal (Issue #738) mints its browser-side
   * UUID before allocation; calling `openTab(kind, {})` twice then opens two
   * tabs, while passing an explicit identity focuses the existing one.
   */
  initialParams?: () => WorkspaceTabParams;
  /**
   * Called once by `store.closeTab` before the tab is removed.  Optional and
   * error-safe: a close hook that throws never blocks the tab's removal.
   */
  onClose?: (params: P, tab: WorkspaceTabInstance) => void;
  render: (params: P, tab: WorkspaceTabHandle<P>) => ReactNode;
  /**
   * How the rail panel's `tabpanel` box lays this tab's body out (Issue #766).
   * `"scroll"` (the default) keeps the day-one behaviour: the `tabpanel`
   * itself is the scroll container.  `"fill"` hands the whole box to the body,
   * which must own its own scrolling — the panel then never scrolls, so a
   * terminal tab cannot push its prompt line below the fold.  An inactive
   * kept-alive fill panel is not laid out at all.
   */
  bodyLayout?: "scroll" | "fill";
  keepMounted?: boolean;
  /**
   * Params that identify a tab instance.  Defaults to the full params object
   * (#732 behaviour).  A definition whose params also carry persisted view
   * state (e.g. the Files tab's expanded directories) returns only the fields
   * that name the tab, so changing that view state never mints a second tab
   * or remounts the body.
   */
  identityParams?: (params: P) => WorkspaceTabParams;
}

/** A definition once registered — its param type is erased. */
export type RegisteredWorkspaceTab = WorkspaceTabDefinition<any>;

/** One open tab (persisted, minus its live state). */
export interface WorkspaceTabInstance {
  id: string;
  kind: string;
  params: WorkspaceTabParams;
  title: string;
  titlePinned: boolean;
}

/** The whole rail state for one session. */
export interface WorkspaceRailSnapshot {
  expanded: boolean;
  width: number;
  tabs: readonly WorkspaceTabInstance[];
  activeTabId: string | null;
  tabState: Readonly<Record<string, Record<string, unknown>>>;
}

/** The persisted shape — `tabState` is never written. */
export interface PersistedRailLayout {
  version: number;
  expanded: boolean;
  width: number;
  activeTabId: string | null;
  tabs: WorkspaceTabInstance[];
}
