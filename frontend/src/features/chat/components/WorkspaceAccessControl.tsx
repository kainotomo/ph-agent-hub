// =============================================================================
// Session workspace access control (Issue #711)
// =============================================================================
// The access level and folder belong to the session.  The connection's
// max_session_access is a ceiling: options above it stay visible but disabled.
// Choosing full access asks for one explicit confirmation naming the host,
// root and folder — never a per-action approval card.
// =============================================================================

import { useEffect, useState } from "react";
import {
  Button,
  Input,
  Modal,
  Popover,
  Radio,
  Space,
  Tooltip,
  Typography,
} from "antd";
import {
  EditOutlined,
  FolderOpenOutlined,
  LockOutlined,
  QuestionCircleOutlined,
  UnlockOutlined,
} from "@ant-design/icons";
import { WorkspaceFolderPicker } from "./WorkspaceFolderPicker";

const { Text } = Typography;

export type SessionAccess = "ask" | "read_only" | "workspace" | "full";

export const ACCESS_LEVELS: SessionAccess[] = [
  "read_only",
  "workspace",
  "full",
];

export const ACCESS_LABELS: Record<SessionAccess, string> = {
  ask: "Ask every change",
  read_only: "Read-only",
  workspace: "Workspace write",
  full: "Full access",
};

export const ACCESS_SHORT_LABELS: Record<SessionAccess, string> = {
  ask: "Ask",
  read_only: "Read only",
  workspace: "Workspace write",
  full: "Full access",
};

export const ACCESS_DESCRIPTIONS: Record<SessionAccess, string> = {
  ask: "Every change pauses for your approval (default).",
  read_only: "The session can read and run read-only commands; every write is refused.",
  workspace: "Writes are allowed inside the session folder only.",
  full: "Writes are allowed anywhere inside the connection root.",
};

function normaliseAccess(value: string | null | undefined): SessionAccess {
  return value === "read_only" ||
    value === "workspace" ||
    value === "full"
    ? value
    : "ask";
}

interface WorkspaceAccessControlProps {
  sessionId?: string;
  isPending?: boolean;
  workspaceConnectionId: string | null;
  workspaceName?: string | null;
  host?: string | null;
  rootPath?: string | null;
  access: string | null;
  path: string | null;
  maxAccess: string | null;
  onAccessChange: (access: SessionAccess) => void | Promise<void>;
  onPathChange: (path: string | null) => void | Promise<void>;
  /** Toolbar variant: one chip button that opens the same controls. */
  compact?: boolean;
}

export function WorkspaceAccessControl({
  workspaceConnectionId,
  workspaceName,
  host,
  rootPath,
  access,
  path,
  maxAccess,
  onAccessChange,
  onPathChange,
  compact = false,
}: WorkspaceAccessControlProps) {
  const value = normaliseAccess(access);
  const [draftPath, setDraftPath] = useState(path ?? "");
  const [pickerOpen, setPickerOpen] = useState(false);

  useEffect(() => {
    setDraftPath(path ?? "");
  }, [path, workspaceConnectionId]);

  const ceilingIndex = maxAccess
    ? ACCESS_LEVELS.indexOf(maxAccess as SessionAccess)
    : ACCESS_LEVELS.length - 1;
  const disabledFor = (level: SessionAccess) => {
    if (level === "ask") return false;
    return ACCESS_LEVELS.indexOf(level) > ceilingIndex;
  };
  const ceilingLabel =
    maxAccess === "read_only"
      ? "read-only"
      : maxAccess === "workspace"
        ? "workspace write"
        : maxAccess === "full"
          ? "full access"
          : "the allowed levels";

  const commitPath = () => {
    const next = draftPath.trim() === "" ? null : draftPath.trim();
    if (next === (path ?? null)) return;
    void onPathChange(next);
  };

  // Issue #720 — the picker only fills the field: the chosen folder is
  // committed through the same callback a typed path uses.
  const applyPickedPath = (next: string | null) => {
    setPickerOpen(false);
    setDraftPath(next ?? "");
    if (next === (path ?? null)) return;
    void onPathChange(next);
  };

  const picker = workspaceConnectionId ? (
    <WorkspaceFolderPicker
      open={pickerOpen}
      connectionId={workspaceConnectionId}
      connectionName={workspaceName}
      initialPath={path}
      onClose={() => setPickerOpen(false)}
      onSelect={applyPickedPath}
    />
  ) : null;

  const selectAccess = (next: SessionAccess) => {
    if (next === "full" && value !== "full") {
      Modal.confirm({
        title: "Give this session full access?",
        content: (
          <div>
            <p>
              Every action in this session will run without an approval card
              on <strong>{host ?? "the workspace host"}</strong>.
            </p>
            <p>
              It will be able to write anywhere under{" "}
              <code>{rootPath ?? "the connection root"}</code>
              {draftPath.trim() ? (
                <>
                  , starting in <code>{draftPath.trim()}</code>
                </>
              ) : null}
              .
            </p>
          </div>
        ),
        okText: "Allow full access",
        cancelText: "Keep current level",
        onOk: () => onAccessChange("full"),
      });
      return;
    }
    void onAccessChange(next);
  };

  const controls = (
    <div>
      <Radio.Group
        aria-label="Workspace access"
        value={value}
        onChange={(event) => selectAccess(event.target.value as SessionAccess)}
      >
        <Space orientation="vertical" size={4}>
          {(["ask", ...ACCESS_LEVELS] as SessionAccess[]).map((level) => {
            const disabled = disabledFor(level);
            const option = (
              <Radio value={level} disabled={disabled}>
                {ACCESS_LABELS[level]}
              </Radio>
            );
            return disabled ? (
              <Tooltip
                key={level}
                title={`The connection owner limits sessions to ${ceilingLabel}`}
              >
                <span>{option}</span>
              </Tooltip>
            ) : (
              <span key={level}>{option}</span>
            );
          })}
        </Space>
      </Radio.Group>
      <div style={{ marginTop: 4, marginBottom: 8 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {ACCESS_DESCRIPTIONS[value]}
        </Text>
      </div>
      <Space.Compact style={{ width: "100%" }}>
        <Input
          key={`${workspaceConnectionId ?? ""}:${path ?? ""}`}
          value={draftPath}
          disabled={!workspaceConnectionId}
          placeholder="projects/my-repo"
          aria-label="Session workspace folder"
          onChange={(event) => setDraftPath(event.target.value)}
          onBlur={commitPath}
          onPressEnter={commitPath}
        />
        <Button
          disabled={!workspaceConnectionId}
          icon={<FolderOpenOutlined />}
          aria-label="Browse remote folders"
          onClick={() => setPickerOpen(true)}
        >
          Browse…
        </Button>
      </Space.Compact>
    </div>
  );

  if (compact) {
    const icon =
      value === "read_only" ? (
        <LockOutlined />
      ) : value === "workspace" ? (
        <EditOutlined />
      ) : value === "full" ? (
        <UnlockOutlined />
      ) : (
        <QuestionCircleOutlined />
      );
    const chipLabel = `${ACCESS_SHORT_LABELS[value]}${path ? ` · ${path}` : ""}`;
    return (
      <>
        <Popover
          trigger="click"
          placement="bottomRight"
          title={
            workspaceName
              ? `Workspace access — ${workspaceName}`
              : "Workspace access"
          }
          content={controls}
        >
          <Button
            size="small"
            icon={icon}
            aria-label={`Workspace access: ${chipLabel}`}
          >
            {chipLabel}
          </Button>
        </Popover>
        {/* Sibling of the popover: closing the popover must not unmount the
            open picker modal (Issue #720). */}
        {picker}
      </>
    );
  }

  return (
    <>
      {controls}
      {picker}
    </>
  );
}

export default WorkspaceAccessControl;
