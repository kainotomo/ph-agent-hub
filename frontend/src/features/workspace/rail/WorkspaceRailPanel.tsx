// =============================================================================
// PH Agent Hub — Workspace rail expanded panel (Issue #732)
// =============================================================================
// The ~380 px side panel beside the transcript: a header naming WHICH
// connection and WHICH workspace root it shows, one connection state line when
// there is something to say, the tab strip + add control, and the body
// (`tabpanel`) rendering either the start page or the active tab.
//
// Escape contract: the panel root collapses on Escape unless a child already
// called preventDefault() — a future tab body that needs Escape calls
// event.preventDefault() (or stops propagation) itself.
// =============================================================================

import { useMemo, useRef, useState } from "react";
import type {
  CSSProperties,
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
} from "react";
import { Button, Dropdown, Typography } from "antd";
import type { MenuProps } from "antd";
import {
  MenuFoldOutlined,
  PlusOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import {
  RAIL_MAX_WIDTH,
  RAIL_MIN_WIDTH,
  RAIL_PANEL_DOM_ID,
  panelDomId,
  tabDomId,
} from "./layout";
import {
  getWorkspaceTabByKind,
  listWorkspaceKinds,
  safeTabTitle,
} from "./registry";
import type { SessionRailStore } from "./store";
import type {
  WorkspaceRailSnapshot,
  WorkspaceSessionInfo,
  WorkspaceTabHandle,
  WorkspaceTabInstance,
} from "./types";
import {
  WorkspaceSessionContext,
  WorkspaceTabContext,
  useRegisteredTabs,
} from "./useWorkspaceRail";
import { useWorkspaceConnectionState } from "./useWorkspaceConnectionState";
import { WorkspaceStartPage } from "./WorkspaceStartPage";
import { WorkspaceTabStrip } from "./WorkspaceTabStrip";

const { Text } = Typography;

const EMPTY_STATE: Record<string, unknown> = {};

const ADD_MENU_EMPTY_KEY = "__workspace_tab_none__";

const SCROLL_BODY_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  overflow: "auto",
};

const FILL_BODY_STYLE: CSSProperties = {
  flex: 1,
  minHeight: 0,
  overflow: "hidden",
  flexDirection: "column",
};

/**
 * The `tabpanel` box policy for one tab (Issue #766).  `"scroll"` (the default)
 * is the `tabpanel` as the scroll container; `"fill"` gives the box to the tab
 * body, which owns its own scrolling, so the panel never scrolls.
 *
 * An inactive kept-alive fill panel must be `display: none` inline: an inline
 * `display: flex` would beat the user-agent `[hidden] { display: none }` rule
 * and a background terminal would stay laid out, competing for the panel's
 * height (the `hidden` attribute stays for assistive technology).
 */
function bodyStyleFor(kind: string, active: boolean): CSSProperties {
  const definition = getWorkspaceTabByKind(kind);
  if (definition?.bodyLayout !== "fill") return SCROLL_BODY_STYLE;
  return { ...FILL_BODY_STYLE, display: active ? "flex" : "none" };
}

/** Join the connection root with the session's relative folder. */
function joinWorkspaceAbsolute(rootPath: string, relative: string): string {
  if (!relative) return rootPath;
  return rootPath.endsWith("/")
    ? `${rootPath}${relative}`
    : `${rootPath}/${relative}`;
}

interface AddTabMenuProps {
  onOpen: (kind: string) => void;
}

function AddTabMenu({ onOpen }: AddTabMenuProps) {
  // Subscribe so the menu follows the registry.
  useRegisteredTabs();
  // Only kinds with a guide are user-openable stand-alone tabs.  A tab such as
  // Preview needs params (a file path) and is opened from its owner instead.
  const kinds = listWorkspaceKinds().filter(
    (definition) => definition.guide !== undefined,
  );
  const items: MenuProps["items"] =
    kinds.length > 0
      ? kinds.map((definition) => ({
          key: definition.kind,
          label: safeTabTitle(definition),
        }))
      : [
          {
            key: ADD_MENU_EMPTY_KEY,
            label: "No workspace tab is registered yet.",
            disabled: true,
          },
        ];

  return (
    <Dropdown
      trigger={["click"]}
      menu={{
        items,
        onClick: ({ key }) => {
          if (key === ADD_MENU_EMPTY_KEY) return;
          onOpen(key);
        },
      }}
    >
      <Button
        type="text"
        size="small"
        icon={<PlusOutlined />}
        aria-label="Add tab"
        data-testid="workspace-rail-add"
      />
    </Dropdown>
  );
}

interface TabBodyProps {
  tab: WorkspaceTabInstance;
  tabState: Record<string, unknown>;
  actions: SessionRailStore;
  session: WorkspaceSessionInfo;
}

function TabBody({ tab, tabState, actions, session }: TabBodyProps) {
  const definition = getWorkspaceTabByKind(tab.kind);
  const handle = useMemo<WorkspaceTabHandle>(
    () => ({
      id: tab.id,
      kind: tab.kind,
      params: tab.params,
      title: tab.title,
      state: tabState,
      setParams: (patch) => actions.setParams(tab.id, patch),
      setState: (patch) => actions.setTabState(tab.id, patch),
      setTitle: (title) => actions.setTitle(tab.id, title),
      close: () => actions.closeTab(tab.id),
    }),
    [tab, tabState, actions],
  );

  if (!definition) return null;
  return (
    <WorkspaceSessionContext.Provider value={session}>
      <WorkspaceTabContext.Provider value={handle}>
        {definition.render(tab.params, handle)}
      </WorkspaceTabContext.Provider>
    </WorkspaceSessionContext.Provider>
  );
}

interface WorkspaceRailPanelProps {
  snapshot: WorkspaceRailSnapshot;
  actions: SessionRailStore;
  sessionId: string;
  connectionId: string;
  connectionName?: string | null;
  workspacePath?: string | null;
  /** Narrow viewports: the panel floats over the transcript at full width. */
  overlay?: boolean;
}

export function WorkspaceRailPanel({
  snapshot,
  actions,
  sessionId,
  connectionId,
  connectionName,
  workspacePath,
  overlay = false,
}: WorkspaceRailPanelProps) {
  const { connection, stateLine, checking, check } =
    useWorkspaceConnectionState(connectionId, snapshot.expanded);
  const dragState = useRef<{ startX: number; startWidth: number } | null>(null);
  const [dragging, setDragging] = useState(false);

  const sessionInfo = useMemo<WorkspaceSessionInfo>(
    () => ({
      sessionId,
      connectionId,
      connectionName: connectionName ?? null,
      workspacePath: workspacePath ?? null,
      openTab: actions.openTab,
    }),
    [sessionId, connectionId, connectionName, workspacePath, actions.openTab],
  );

  const collapse = () => actions.setExpanded(false);

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.stopPropagation();
    collapse();
  };

  const handleResizePointerDown = (
    event: ReactPointerEvent<HTMLDivElement>,
  ) => {
    event.preventDefault();
    const target = event.currentTarget;
    dragState.current = { startX: event.clientX, startWidth: snapshot.width };
    setDragging(true);
    if (typeof target.setPointerCapture === "function") {
      try {
        target.setPointerCapture(event.pointerId);
      } catch {
        // jsdom has no pointer capture — the document listeners still work.
      }
    }

    const handleMove = (moveEvent: PointerEvent) => {
      const state = dragState.current;
      if (!state) return;
      // The separator sits on the panel's left edge: dragging left widens it.
      actions.setWidth(state.startWidth + (state.startX - moveEvent.clientX));
    };
    const handleUp = () => {
      dragState.current = null;
      setDragging(false);
      document.removeEventListener("pointermove", handleMove);
      document.removeEventListener("pointerup", handleUp);
      if (typeof target.releasePointerCapture === "function") {
        try {
          target.releasePointerCapture(event.pointerId);
        } catch {
          // ignore
        }
      }
    };
    document.addEventListener("pointermove", handleMove);
    document.addEventListener("pointerup", handleUp);
  };

  const handleResizeKeyDown = (
    event: ReactKeyboardEvent<HTMLDivElement>,
  ) => {
    const step = 16;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      actions.setWidth(snapshot.width + step);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      actions.setWidth(snapshot.width - step);
    } else if (event.key === "Home") {
      event.preventDefault();
      actions.setWidth(RAIL_MIN_WIDTH);
    } else if (event.key === "End") {
      event.preventDefault();
      actions.setWidth(RAIL_MAX_WIDTH);
    }
  };

  const activeTab =
    snapshot.tabs.find((tab) => tab.id === snapshot.activeTabId) ??
    snapshot.tabs[0] ??
    null;

  // Mounted bodies: the active tab, plus every kept-alive tab (hidden) so
  // `aria-controls` always resolves and scroll/terminal state survives a
  // switch.
  const mountedTabs = snapshot.tabs.filter(
    (tab) =>
      tab.id === activeTab?.id || getWorkspaceTabByKind(tab.kind)?.keepMounted,
  );

  const resolvedName = connectionName ?? connection?.name ?? "Workspace";
  const rootText = connection
    ? joinWorkspaceAbsolute(connection.root_path, workspacePath ?? "")
    : workspacePath || "(connection root)";
  const headerText = `${resolvedName} · ${rootText}`;

  return (
    <section
      id={RAIL_PANEL_DOM_ID}
      data-testid="workspace-rail-panel"
      aria-label="Workspace panel"
      onKeyDown={handleKeyDown}
      style={{
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        position: overlay ? "absolute" : "relative",
        // A definite height for the non-overlay panel: the fill-layout tab
        // body (the terminal) sizes its own box from this, never from a
        // content-driven height (Issue #766).  The overlay gets its height
        // from top/bottom instead.
        ...(overlay
          ? { top: 0, bottom: 0, right: 0, zIndex: 20 }
          : { height: "100%" }),
        width: overlay ? `min(${snapshot.width}px, 100vw)` : snapshot.width,
        flexShrink: 0,
        background: "#fff",
        borderLeft: "1px solid #f0f0f0",
        boxShadow: overlay ? "-4px 0 16px rgba(0,0,0,0.12)" : undefined,
      }}
    >
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize workspace panel"
        aria-valuemin={RAIL_MIN_WIDTH}
        aria-valuemax={RAIL_MAX_WIDTH}
        aria-valuenow={snapshot.width}
        tabIndex={0}
        data-testid="workspace-rail-resizer"
        onPointerDown={handleResizePointerDown}
        onKeyDown={handleResizeKeyDown}
        style={{
          position: "absolute",
          left: -3,
          top: 0,
          bottom: 0,
          width: 6,
          cursor: "col-resize",
          background: dragging ? "#1677ff" : "transparent",
          zIndex: 2,
        }}
      />

      <div
        data-testid="workspace-rail-header"
        title={headerText}
        style={{
          display: "flex",
          alignItems: "center",
          gap: 4,
          padding: "6px 8px",
          borderBottom: "1px solid #f0f0f0",
          flexShrink: 0,
        }}
      >
        <Text
          strong
          ellipsis
          style={{ flex: 1, minWidth: 0, fontSize: 12 }}
          title={headerText}
        >
          {headerText}
        </Text>
        <Button
          type="text"
          size="small"
          icon={<ReloadOutlined />}
          aria-label="Check workspace connection"
          data-testid="workspace-rail-check"
          loading={checking}
          disabled={checking}
          onClick={check}
        />
        <Button
          type="text"
          size="small"
          icon={<MenuFoldOutlined />}
          aria-label="Collapse workspace panel"
          data-testid="workspace-rail-collapse"
          onClick={collapse}
        />
      </div>

      {stateLine && (
        <div
          role="status"
          data-testid="workspace-rail-state"
          style={{
            padding: "6px 8px",
            background: "#fffbe6",
            borderBottom: "1px solid #ffe58f",
            fontSize: 12,
            color: "#874d00",
            flexShrink: 0,
          }}
        >
          {stateLine.message}
        </div>
      )}

      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 4,
          padding: "4px 8px",
          borderBottom: "1px solid #f0f0f0",
          flexShrink: 0,
        }}
      >
        {snapshot.tabs.length > 0 && (
          <WorkspaceTabStrip
            tabs={snapshot.tabs}
            activeTabId={activeTab?.id ?? null}
            onSelect={actions.focusTab}
            onClose={actions.closeTab}
            onRename={actions.setTitle}
          />
        )}
        <AddTabMenu onOpen={actions.openTab} />
      </div>

      {activeTab === null ? (
        <div
          role="tabpanel"
          data-testid="workspace-tabpanel"
          tabIndex={0}
          style={SCROLL_BODY_STYLE}
        >
          <WorkspaceStartPage onOpen={actions.openTab} />
        </div>
      ) : (
        mountedTabs.map((tab) => (
          <div
            key={tab.id}
            role="tabpanel"
            id={panelDomId(tab.id)}
            aria-labelledby={tabDomId(tab.id)}
            hidden={tab.id !== activeTab.id}
            data-testid="workspace-tabpanel"
            tabIndex={0}
            style={bodyStyleFor(tab.kind, tab.id === activeTab.id)}
          >
            <TabBody
              tab={tab}
              tabState={snapshot.tabState[tab.id] ?? EMPTY_STATE}
              actions={actions}
              session={sessionInfo}
            />
          </div>
        ))
      )}
    </section>
  );
}

export default WorkspaceRailPanel;
