// =============================================================================
// PH Agent Hub — Workspace rail hooks (Issue #732)
// =============================================================================

import {
  createContext,
  useContext,
  useMemo,
  useSyncExternalStore,
} from "react";
import { listWorkspaceTabs, subscribeWorkspaceTabs } from "./registry";
import { getSessionRailStore, type SessionRailStore } from "./store";
import type {
  RegisteredWorkspaceTab,
  WorkspaceRailSnapshot,
  WorkspaceSessionInfo,
  WorkspaceTabHandle,
  WorkspaceTabParams,
} from "./types";

export interface SessionRail {
  snapshot: WorkspaceRailSnapshot;
  actions: SessionRailStore;
}

/** The rail state + actions of one session (shared store, stable hooks). */
export function useSessionRail(sessionId: string): SessionRail {
  const store = useMemo(() => getSessionRailStore(sessionId), [sessionId]);
  const snapshot = useSyncExternalStore(store.subscribe, store.getSnapshot);
  return { snapshot, actions: store };
}

/** Every registered tab, in registry order; re-renders on registration. */
export function useRegisteredTabs(): RegisteredWorkspaceTab[] {
  return useSyncExternalStore(subscribeWorkspaceTabs, listWorkspaceTabs);
}

/** The handle of the tab body that is rendering. */
export const WorkspaceTabContext =
  createContext<WorkspaceTabHandle | null>(null);

export function useWorkspaceTab<
  P extends WorkspaceTabParams = WorkspaceTabParams,
>(): WorkspaceTabHandle<P> {
  const handle = useContext(WorkspaceTabContext);
  if (!handle) {
    throw new Error(
      "useWorkspaceTab() must be used inside a workspace tab body",
    );
  }
  return handle as unknown as WorkspaceTabHandle<P>;
}

/** Session facts + shell actions available to every tab body. */
export const WorkspaceSessionContext =
  createContext<WorkspaceSessionInfo | null>(null);

export function useWorkspaceSession(): WorkspaceSessionInfo {
  const session = useContext(WorkspaceSessionContext);
  if (!session) {
    throw new Error(
      "useWorkspaceSession() must be used inside a workspace tab body",
    );
  }
  return session;
}
