// =============================================================================
// PH Agent Hub — Workspace right rail shell (Issue #732)
// =============================================================================
// Mounted beside the transcript in ChatWindow.  Gating is the first thing this
// component decides: a session without a bound workspace (or a pending, demo,
// widget or embedded chat) renders NOTHING — no panel, no strip, not a hidden
// node.  When bound, the rail shows either the collapsed icon strip or the
// expanded tabbed panel; the panel is a sibling of the transcript, not an
// overlay, so the transcript column shrinks instead.
// =============================================================================

import { useEffect, useRef } from "react";
import "../tabs"; // side-effect: the tab issues register themselves here
import { WorkspaceRailPanel } from "./WorkspaceRailPanel";
import { WorkspaceRailStrip } from "./WorkspaceRailStrip";
import { useSessionRail } from "./useWorkspaceRail";

interface WorkspaceRailProps {
  sessionId: string;
  /** The session's bound workspace connection; null/undefined => no rail. */
  workspaceConnectionId?: string | null;
  workspaceName?: string | null;
  workspacePath?: string | null;
  /** Lazily-created sessions have no binding yet. */
  isPending?: boolean;
  demo?: boolean;
  widget?: boolean;
  embedded?: boolean;
  /** Narrow viewport: the expanded panel floats over the transcript. */
  overlay?: boolean;
}

/**
 * The rail exists only for a session bound to a workspace (and never for a
 * demo, widget, embedded or pending chat).  Exported so tests pin the rule.
 */
export function isWorkspaceRailVisible(
  props: Pick<
    WorkspaceRailProps,
    | "workspaceConnectionId"
    | "isPending"
    | "demo"
    | "widget"
    | "embedded"
  >,
): boolean {
  if (props.demo || props.widget || props.embedded || props.isPending) {
    return false;
  }
  return Boolean(props.workspaceConnectionId);
}

export function WorkspaceRail({
  sessionId,
  workspaceConnectionId,
  workspaceName,
  workspacePath,
  isPending = false,
  demo = false,
  widget = false,
  embedded = false,
  overlay = false,
}: WorkspaceRailProps) {
  const visible = isWorkspaceRailVisible({
    workspaceConnectionId,
    isPending,
    demo,
    widget,
    embedded,
  });

  // The hook is unconditional; the store only exists while the rail is
  // rendered, and nothing below reads it when `visible` is false.
  const { snapshot, actions } = useSessionRail(sessionId);

  const rootRef = useRef<HTMLElement | null>(null);
  const previousExpanded = useRef(snapshot.expanded);

  // Focus handoff: collapsing returns focus to the expand control, expanding
  // moves it to the active tab chip (else the start page's first entry).
  useEffect(() => {
    if (previousExpanded.current === snapshot.expanded) return;
    previousExpanded.current = snapshot.expanded;
    const root = rootRef.current;
    if (!root) return;
    if (!snapshot.expanded) {
      root
        .querySelector<HTMLElement>('[data-testid="workspace-rail-expand"]')
        ?.focus();
      return;
    }
    const activeTab = root.querySelector<HTMLElement>(
      '[role="tab"][aria-selected="true"]',
    );
    if (activeTab) {
      activeTab.focus();
      return;
    }
    root
      .querySelector<HTMLElement>('[data-testid="workspace-start-page"] button')
      ?.focus();
  }, [snapshot.expanded]);

  if (!visible || !workspaceConnectionId) return null;

  return (
    <aside
      ref={rootRef}
      aria-label="Workspace"
      data-testid="workspace-rail"
      style={{
        display: "flex",
        flexShrink: 0,
        minHeight: 0,
        height: "100%",
      }}
    >
      {snapshot.expanded ? (
        <WorkspaceRailPanel
          snapshot={snapshot}
          actions={actions}
          sessionId={sessionId}
          connectionId={workspaceConnectionId}
          connectionName={workspaceName}
          workspacePath={workspacePath}
          overlay={overlay}
        />
      ) : (
        <WorkspaceRailStrip
          onExpand={() => actions.setExpanded(true)}
          onOpenKind={(kind) => {
            actions.openTab(kind);
          }}
        />
      )}
    </aside>
  );
}

export default WorkspaceRail;
