// =============================================================================
// PH Agent Hub — Workspace rail start page (Issue #732)
// =============================================================================
// Shown whenever no tab is open: one entry per registered tab kind that has a
// guide (title, one-line description, icon).  Picking an entry opens that tab.
// The guide is the empty-pane explanation — the pane never renders blank.
// =============================================================================

import { useMemo } from "react";
import { safeTabTitle } from "./registry";
import { useRegisteredTabs } from "./useWorkspaceRail";
import type { RegisteredWorkspaceTab } from "./types";

interface WorkspaceStartPageProps {
  onOpen: (kind: string) => void;
}

export function WorkspaceStartPage({ onOpen }: WorkspaceStartPageProps) {
  const tabs = useRegisteredTabs();

  // Registry order already sorts by guide.order (guide-less kinds sort last);
  // skip guide-less kinds and keep one entry per kind.
  const entries = useMemo(() => {
    const seen = new Set<string>();
    const out: RegisteredWorkspaceTab[] = [];
    for (const definition of tabs) {
      if (!definition.guide || seen.has(definition.kind)) continue;
      seen.add(definition.kind);
      out.push(definition);
    }
    return out;
  }, [tabs]);

  return (
    <div
      data-testid="workspace-start-page"
      style={{ padding: 12, display: "flex", flexDirection: "column", gap: 8 }}
    >
      {entries.length === 0 ? (
        <span style={{ fontSize: 12, color: "#8c8c8c" }}>
          No workspace tab is registered yet.
        </span>
      ) : (
        entries.map((definition) => (
          <button
            key={definition.kind}
            type="button"
            data-testid={`workspace-start-${definition.kind}`}
            onClick={() => onOpen(definition.kind)}
            style={{
              display: "flex",
              alignItems: "flex-start",
              gap: 8,
              padding: "8px 10px",
              border: "1px solid #f0f0f0",
              borderRadius: 6,
              background: "#fff",
              cursor: "pointer",
              textAlign: "left",
              width: "100%",
            }}
          >
            <span style={{ fontSize: 16, lineHeight: 1.2 }}>
              {definition.icon}
            </span>
            <span style={{ display: "flex", flexDirection: "column", gap: 2 }}>
              <span style={{ fontSize: 13, fontWeight: 600 }}>
                {safeTabTitle(definition)}
              </span>
              <span style={{ fontSize: 12, color: "#8c8c8c" }}>
                {definition.guide?.description}
              </span>
            </span>
          </button>
        ))
      )}
    </div>
  );
}

export default WorkspaceStartPage;
