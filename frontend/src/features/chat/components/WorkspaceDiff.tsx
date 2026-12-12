// =============================================================================
// PH Agent Hub — WorkspaceDiff (Issue #695)
// =============================================================================
// Small inline unified-diff viewer for a pending file change and a completed
// mutation. It is intentionally dependency-free and bounded; the approval card
// warns when the helper truncated the preview.
// =============================================================================

import { Alert } from "antd";

import { diffStats, parseUnifiedDiff } from "../utils/diff";

export interface WorkspaceDiffProps {
  diff: string;
  truncated?: boolean;
  /** Optional counts supplied by the backend; computed from the diff when absent. */
  additions?: number | null;
  deletions?: number | null;
  maxHeight?: number;
}

export function WorkspaceDiff({
  diff,
  truncated = false,
  additions,
  deletions,
  maxHeight = 320,
}: WorkspaceDiffProps) {
  const stats = diffStats(diff);
  const added = additions ?? stats.additions;
  const removed = deletions ?? stats.deletions;
  const lines = parseUnifiedDiff(diff);

  return (
    <div data-testid="workspace-diff" style={{ marginBottom: 8 }}>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 8,
          fontSize: 12,
          color: "#666",
          marginBottom: 4,
        }}
      >
        <span>
          <span style={{ color: "#237804" }}>+{added}</span>{" "}
          <span style={{ color: "#a8071a" }}>-{removed}</span>
        </span>
        {truncated && (
          <span style={{ color: "#ad6800" }}>
            preview truncated — use git diff for the full change
          </span>
        )}
      </div>
      {truncated && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 6, fontSize: 12 }}
          title="This is a bounded preview; the full change is still applied exactly as proposed."
        />
      )}
      <pre
        style={{
          margin: 0,
          maxHeight,
          overflow: "auto",
          fontSize: 12,
          lineHeight: 1.5,
          background: "#fafafa",
          border: "1px solid #f0f0f0",
          borderRadius: 4,
          padding: 8,
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
        }}
      >
        {lines.length === 0 ? (
          <span style={{ color: "#999" }}>(no textual diff)</span>
        ) : (
          lines.map((line, index) => (
            <div
              key={index}
              style={{
                background:
                  line.kind === "add"
                    ? "#f6ffed"
                    : line.kind === "del"
                      ? "#fff1f0"
                      : line.kind === "meta"
                        ? "#f0f5ff"
                        : "transparent",
                color:
                  line.kind === "add"
                    ? "#237804"
                    : line.kind === "del"
                      ? "#a8071a"
                      : line.kind === "meta"
                        ? "#1d39c4"
                        : "#333",
                padding: "0 4px",
                borderRadius: 2,
              }}
            >
              {line.kind === "add" ? "+" : line.kind === "del" ? "-" : " "}
              {line.text}
            </div>
          ))
        )}
      </pre>
    </div>
  );
}
