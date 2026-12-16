// =============================================================================
// PH Agent Hub — Workspace rail layout persistence (Issue #732)
// =============================================================================
// Browser-local, per session (`workspace-rail:<sessionId>`), no DB migration.
// Every read is normalised field by field and never throws: a missing,
// disabled or malformed value falls back to the collapsed rail with no tabs,
// and a tab whose kind is no longer registered is dropped on restore.
// =============================================================================

import {
  getWorkspaceTabByKind,
  safeTabTitle,
  tabIdentityParams,
} from "./registry";
import { tabInstanceId } from "./paramsKey";
import type {
  PersistedRailLayout,
  WorkspaceRailSnapshot,
  WorkspaceTabInstance,
  WorkspaceTabParams,
} from "./types";

export const RAIL_STRIP_WIDTH = 40;
export const RAIL_DEFAULT_WIDTH = 380;
export const RAIL_MIN_WIDTH = 280;
export const RAIL_MAX_WIDTH = 640;
export const RAIL_LAYOUT_VERSION = 1;
export const RAIL_LAYOUT_KEY_PREFIX = "workspace-rail:";

/** DOM id of the expanded panel (the strip's expand control points at it). */
export const RAIL_PANEL_DOM_ID = "workspace-rail-panel";

export interface RailLayout {
  expanded: boolean;
  width: number;
  activeTabId: string | null;
  tabs: WorkspaceTabInstance[];
}

export function railLayoutKey(sessionId: string): string {
  return `${RAIL_LAYOUT_KEY_PREFIX}${sessionId}`;
}

export function defaultRailLayout(): RailLayout {
  return {
    expanded: false,
    width: RAIL_DEFAULT_WIDTH,
    activeTabId: null,
    tabs: [],
  };
}

export function clampRailWidth(width: unknown): number {
  const numeric =
    typeof width === "number" && Number.isFinite(width)
      ? Math.round(width)
      : RAIL_DEFAULT_WIDTH;
  return Math.min(RAIL_MAX_WIDTH, Math.max(RAIL_MIN_WIDTH, numeric));
}

// ---------------------------------------------------------------------------
// DOM ids — a tab instance id carries its params, so it is hashed first: raw
// params must never reach an `id` attribute.
// ---------------------------------------------------------------------------

const FNV_OFFSET = 0x811c9dc5;
const FNV_PRIME = 0x01000193;

/** FNV-1a 32-bit hash, base36. */
function fnv1a(text: string): string {
  let hash = FNV_OFFSET;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, FNV_PRIME) >>> 0;
  }
  return (hash >>> 0).toString(36);
}

export function tabDomId(tabId: string): string {
  return `ws-tab-${fnv1a(tabId)}`;
}

export function panelDomId(tabId: string): string {
  return `ws-panel-${fnv1a(tabId)}`;
}

// ---------------------------------------------------------------------------
// Normalisation
// ---------------------------------------------------------------------------

function normalisePersistedTab(raw: unknown): WorkspaceTabInstance | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  const kind = typeof record.kind === "string" ? record.kind.trim() : "";
  if (!kind) return null;

  // A kind that is not registered (any more) is dropped, never rendered as an
  // empty body.
  const definition = getWorkspaceTabByKind(kind);
  if (!definition) return null;

  const paramsRaw = record.params;
  const params: WorkspaceTabParams =
    paramsRaw && typeof paramsRaw === "object" && !Array.isArray(paramsRaw)
      ? (paramsRaw as WorkspaceTabParams)
      : {};

  const storedTitle =
    typeof record.title === "string" && record.title.trim()
      ? record.title
      : null;

  return {
    id: tabInstanceId(kind, tabIdentityParams(kind, params)),
    kind,
    params,
    title: storedTitle ?? safeTabTitle(definition, params),
    titlePinned: record.titlePinned === true && storedTitle !== null,
  };
}

/**
 * Normalise a stored layout.  Every field is checked on its own — one bad tab
 * does not discard the rest, and anything unusable falls back to the default
 * (collapsed rail, no tabs).
 */
export function normaliseRailLayout(raw: unknown): RailLayout {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return defaultRailLayout();
  }
  const record = raw as Record<string, unknown>;
  if (record.version !== RAIL_LAYOUT_VERSION) return defaultRailLayout();

  const expanded = record.expanded === true;
  const width = clampRailWidth(record.width);

  const tabs: WorkspaceTabInstance[] = [];
  const seen = new Set<string>();
  if (Array.isArray(record.tabs)) {
    for (const entry of record.tabs) {
      const tab = normalisePersistedTab(entry);
      if (!tab || seen.has(tab.id)) continue;
      seen.add(tab.id);
      tabs.push(tab);
    }
  }

  let activeTabId: string | null = null;
  const storedActive =
    typeof record.activeTabId === "string" ? record.activeTabId : null;
  if (storedActive && tabs.some((tab) => tab.id === storedActive)) {
    activeTabId = storedActive;
  } else if (tabs.length > 0) {
    activeTabId = tabs[0].id;
  }

  return { expanded, width, activeTabId, tabs };
}

// ---------------------------------------------------------------------------
// Storage
// ---------------------------------------------------------------------------

export function loadRailLayout(sessionId: string): RailLayout {
  try {
    const raw = localStorage.getItem(railLayoutKey(sessionId));
    if (!raw) return defaultRailLayout();
    return normaliseRailLayout(JSON.parse(raw));
  } catch {
    return defaultRailLayout();
  }
}

/** Writes the layout; storage failures (quota, private mode) are swallowed. */
export function saveRailLayout(
  sessionId: string,
  snapshot: Pick<
    WorkspaceRailSnapshot,
    "expanded" | "width" | "tabs" | "activeTabId"
  >,
): void {
  try {
    const payload: PersistedRailLayout = {
      version: RAIL_LAYOUT_VERSION,
      expanded: snapshot.expanded,
      width: snapshot.width,
      activeTabId: snapshot.activeTabId,
      tabs: snapshot.tabs.map((tab) => ({
        id: tab.id,
        kind: tab.kind,
        params: tab.params,
        title: tab.title,
        titlePinned: tab.titlePinned,
      })),
    };
    localStorage.setItem(railLayoutKey(sessionId), JSON.stringify(payload));
  } catch {
    // Storage unavailable: the rail keeps working in memory.
  }
}
