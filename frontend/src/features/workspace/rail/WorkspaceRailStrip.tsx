// =============================================================================
// PH Agent Hub — Workspace rail collapsed strip (Issue #732)
// =============================================================================
// The ~40 px icon rail pinned to the right edge of the chat area.  One button
// per OPENABLE tab kind (guide-bearing) plus an expand control; the strip is
// only rendered while the panel is collapsed (the panel owns the collapse
// control).  A kind that needs params (Preview) has no guide and is never an
// icon here (Issue #769).
// =============================================================================

import { Button, Tooltip } from "antd";
import { DoubleLeftOutlined } from "@ant-design/icons";
import { RAIL_PANEL_DOM_ID, RAIL_STRIP_WIDTH } from "./layout";
import { listOpenableWorkspaceKinds, safeTabTitle } from "./registry";
import { useRegisteredTabs } from "./useWorkspaceRail";

interface WorkspaceRailStripProps {
  onExpand: () => void;
  onOpenKind: (kind: string) => void;
}

export function WorkspaceRailStrip({
  onExpand,
  onOpenKind,
}: WorkspaceRailStripProps) {
  // Subscribe so a kind registered later appears without a remount.
  useRegisteredTabs();
  const kinds = listOpenableWorkspaceKinds();

  return (
    <div
      data-testid="workspace-rail-strip"
      style={{
        width: RAIL_STRIP_WIDTH,
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        gap: 4,
        padding: "8px 0",
        borderLeft: "1px solid #f0f0f0",
        background: "#fafafa",
      }}
    >
      <Tooltip title="Expand workspace panel" placement="left">
        <Button
          type="text"
          size="small"
          icon={<DoubleLeftOutlined />}
          aria-label="Expand workspace panel"
          aria-expanded={false}
          aria-controls={RAIL_PANEL_DOM_ID}
          data-testid="workspace-rail-expand"
          onClick={onExpand}
        />
      </Tooltip>
      {kinds.map((definition) => {
        const title = safeTabTitle(definition);
        return (
          <Tooltip
            key={definition.kind}
            title={definition.guide?.description ?? title}
            placement="left"
          >
            <Button
              type="text"
              size="small"
              icon={definition.icon}
              aria-label={title}
              data-testid={`workspace-rail-kind-${definition.kind}`}
              onClick={() => onOpenKind(definition.kind)}
            />
          </Tooltip>
        );
      })}
    </div>
  );
}

export default WorkspaceRailStrip;
