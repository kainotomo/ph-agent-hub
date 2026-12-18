// =============================================================================
// PH Agent Hub — Workspace right rail barrel (Issue #732)
// =============================================================================
// The shell (#732) is mounted by ChatWindow; later issues register their tab
// body with registerWorkspaceTab and read useWorkspaceTab inside it.
// =============================================================================

export { WorkspaceRail, isWorkspaceRailVisible } from "./WorkspaceRail";
export {
  registerWorkspaceTab,
  listWorkspaceTabs,
  listWorkspaceKinds,
  listOpenableWorkspaceKinds,
  getWorkspaceTabByKind,
  subscribeWorkspaceTabs,
  safeTabTitle,
  tabIdentityParams,
} from "./registry";
export {
  useSessionRail,
  useRegisteredTabs,
  useWorkspaceTab,
  useWorkspaceSession,
  WorkspaceTabContext,
  WorkspaceSessionContext,
  type SessionRail,
} from "./useWorkspaceRail";
export {
  getSessionRailStore,
  type SessionRailActions,
  type SessionRailStore,
} from "./store";
export { paramsKey, tabInstanceId } from "./paramsKey";
export {
  RAIL_STRIP_WIDTH,
  RAIL_DEFAULT_WIDTH,
  RAIL_MIN_WIDTH,
  RAIL_MAX_WIDTH,
  RAIL_PANEL_DOM_ID,
  railLayoutKey,
  tabDomId,
  panelDomId,
  clampRailWidth,
  normaliseRailLayout,
  loadRailLayout,
  saveRailLayout,
  defaultRailLayout,
  type RailLayout,
} from "./layout";
export {
  deriveConnectionState,
  useWorkspaceConnectionState,
  type ConnectionStateLine,
  type ConnectionStateFlags,
  type WorkspaceConnectionInfo,
} from "./useWorkspaceConnectionState";
export type {
  WorkspaceTabDefinition,
  WorkspaceTabGuide,
  WorkspaceTabHandle,
  WorkspaceTabInstance,
  WorkspaceTabParams,
  WorkspaceSessionInfo,
  WorkspaceRailSnapshot,
  RegisteredWorkspaceTab,
  PersistedRailLayout,
} from "./types";
