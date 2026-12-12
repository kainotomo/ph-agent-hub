// =============================================================================
// PH Agent Hub — WorkspaceApprovalCard
// =============================================================================
// Displays a single command approval card for remote tool execution.
// Shows workspace info, tool type, command, environment, policies, and expiry.
// =============================================================================

import { Card, Tag, Alert, Button } from "antd";
import type { PendingApproval } from "../services/chat";
import { WorkspaceDiff } from "./WorkspaceDiff";

export interface WorkspaceApprovalCardProps {
  approval: PendingApproval;
  busy?: boolean;
  onApprove: () => void;
  onDeny: () => void;
  onCancel: () => void;
}

// Map remote_tool values to Tag colors
const getToolColor = (toolName: string) => {
  if (toolName === "exec") return "orange";
  if (toolName === "run_start") return "blue";
  return "default";
};

const getTagLabel = (toolName: string) => {
  return toolName;
};

export function WorkspaceApprovalCard({
  approval,
  busy = false,
  onApprove,
  onDeny,
  onCancel,
}: WorkspaceApprovalCardProps) {
  const workspaceName = approval.workspace.name;
  const workspaceHost = approval.workspace.host;
  const toolName = approval.remote_tool;
  const command = approval.command;
  const cwd = approval.cwd;
  const envKeys = approval.env_keys;
  const policy = approval.policy;
  const expiresAt = approval.expires_at;
  const isFileChange =
    toolName === "write_file" ||
    toolName === "edit_file" ||
    toolName === "delete_file";
  const operation = approval.operation ?? "change";
  const title = isFileChange
    ? operation === "delete"
      ? "File deletion approval required"
      : operation === "create"
        ? "File creation approval required"
        : "File change approval required"
    : "Command approval required";

  const getExpiryDisplay = () => {
    if (!expiresAt) return null;
    try {
      const date = new Date(expiresAt);
      return isNaN(date.getTime()) ? null : date.toLocaleString();
    } catch {
      return null;
    }
  };

  return (
    <Card size="small" title={title} style={{ marginBottom: 8 }}>
      <div style={{ fontSize: 12, color: "#666", marginBottom: 8 }}>
        {workspaceName}
        {workspaceHost && <span style={{ marginLeft: 8 }}>({workspaceHost})</span>}
      </div>

      <Tag color={getToolColor(toolName)} style={{ marginBottom: 8 }}>
        {getTagLabel(toolName)}
      </Tag>

      {isFileChange ? (
        <>
          <div style={{ fontSize: 12, marginBottom: 6 }}>
            <code data-testid="approval-path">{approval.path ?? "(file)"}</code>
            <span style={{ marginLeft: 8, color: "#666" }}>
              {operation === "create"
                ? "create"
                : operation === "delete"
                  ? "delete"
                  : "update"}
            </span>
          </div>
          <WorkspaceDiff
            diff={approval.diff ?? ""}
            truncated={Boolean(approval.diff_truncated)}
            additions={approval.additions}
            deletions={approval.deletions}
          />
        </>
      ) : (
        <pre
          style={{
            fontSize: 12,
            margin: 0,
            maxHeight: 240,
            overflow: "auto",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
            background: "#f5f5f5",
            padding: 8,
            borderRadius: 4,
          }}
          data-testid="approval-command"
        >
          {command}
        </pre>
      )}

      {!isFileChange && cwd && (
        <div style={{ fontSize: 12, color: "#666", margin: "8px 0" }}>
          Working directory: {cwd}
        </div>
      )}

      {!isFileChange && envKeys.length > 0 && (
        <Alert
          type="warning"
          showIcon
          title={`Environment variables set: ${envKeys.join(", ")} (values are hidden)`}
          style={{ marginBottom: 8 }}
        />
      )}

      {!isFileChange && policy.length > 0 && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginBottom: 8 }}>
          {policy.map((finding, idx) => (
            <Tag
              key={idx}
              color="blue"
              style={{ fontSize: 11 }}
              title={finding.match}
            >
              {finding.rule}
            </Tag>
          ))}
        </div>
      )}

      {getExpiryDisplay() && (
        <div style={{ fontSize: 12, color: "#999", margin: "8px 0" }}>
          Expires {getExpiryDisplay()}
        </div>
      )}

      <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
        <Button
          type="primary"
          data-testid="approval-approve"
          onClick={onApprove}
          disabled={busy}
          aria-label={isFileChange ? "Apply change" : "Approve command"}
        >
          {busy
            ? isFileChange
              ? "Applying..."
              : "Approving..."
            : isFileChange
              ? "Apply change"
              : "Approve"}
        </Button>
        <Button
          danger
          data-testid="approval-deny"
          onClick={onDeny}
          disabled={busy}
          aria-label={isFileChange ? "Reject change" : "Deny command"}
        >
          {busy
            ? isFileChange
              ? "Rejecting..."
              : "Denying..."
            : isFileChange
              ? "Reject change"
              : "Deny"}
        </Button>
        <Button
          data-testid="approval-cancel"
          onClick={onCancel}
          disabled={busy}
          aria-label="Cancel run"
        >
          Cancel run
        </Button>
      </div>
    </Card>
  );
}


