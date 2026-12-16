// =============================================================================
// PH Agent Hub — Workspace right rail types (Issue #732)
// =============================================================================

import type { ReactNode } from "react";

export type WorkspaceTabParams = Record<string, unknown>;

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
  render: (params: P, tab: WorkspaceTabHandle<P>) => ReactNode;
  keepMounted?: boolean;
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
