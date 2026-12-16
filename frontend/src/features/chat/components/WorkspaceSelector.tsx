// =============================================================================
// PH Agent Hub — Chat Workspace Selector (Issue #692)
// =============================================================================
// The picker appears inline in the chat toolbar and in the Chat Options
// drawer.  Pending (lazy) sessions buffer the choice for the first message;
// persisted and temporary (Redis) sessions call the binding endpoint.  When no
// workspace exists, the empty state explains how to add one.
// =============================================================================

import { useMemo } from "react";
import { Button, Select, Space, Tag, Tooltip, Typography, message } from "antd";
import { CloudServerOutlined, SettingOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import {
  listWorkspaces,
  setSessionWorkspace,
} from "../../../services/workspaces";
import {
  WorkspaceAccessControl,
  type SessionAccess,
} from "./WorkspaceAccessControl";

const { Text } = Typography;

interface WorkspaceSelectorProps {
  sessionId: string;
  isPending: boolean;
  /** Persisted session values (ignored for pending sessions). */
  workspaceConnectionId?: string | null;
  workspaceName?: string | null;
  /** Issue #711 — persisted session access level and directory. */
  workspaceAccess?: string | null;
  workspacePath?: string | null;
  /** Issue #711 — the ceiling the connection puts on the access level. */
  workspaceMaxAccess?: string | null;
  /** Pending session selection, owned by ChatWindow. */
  pendingWorkspaceId?: string | null;
  onPendingWorkspaceChange?: (
    id: string | null,
    name: string | null,
  ) => void;
  /** Issue #711 — pending session access level and directory (ChatWindow). */
  pendingWorkspaceAccess?: string | null;
  pendingWorkspacePath?: string | null;
  onPendingWorkspaceAccessChange?: (access: string | null) => void;
  onPendingWorkspacePathChange?: (path: string | null) => void;
  /** Called after a persisted-session binding succeeds. */
  onBound?: (id: string | null, name: string | null) => void;
  /** Compact toolbar variant: no label, no tag, icon-only manage button. */
  compact?: boolean;
}

export function WorkspaceSelector({
  sessionId,
  isPending,
  workspaceConnectionId = null,
  workspaceName = null,
  workspaceAccess = null,
  workspacePath = null,
  workspaceMaxAccess = null,
  pendingWorkspaceId = null,
  onPendingWorkspaceChange,
  pendingWorkspaceAccess = null,
  pendingWorkspacePath = null,
  onPendingWorkspaceAccessChange,
  onPendingWorkspacePathChange,
  onBound,
  compact = false,
}: WorkspaceSelectorProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const { data, isLoading } = useQuery({
    queryKey: ["workspaces"],
    queryFn: listWorkspaces,
  });

  const connections = data?.items ?? [];
  const selectedId = isPending ? pendingWorkspaceId : workspaceConnectionId;
  const selectedName = isPending ? null : workspaceName;
  // Issue #711 — the access level and directory the session runs under.
  const selectedAccess = isPending
    ? (pendingWorkspaceAccess ?? "ask")
    : (workspaceAccess ?? "ask");
  const selectedPath = isPending ? pendingWorkspacePath : workspacePath;
  const selectedConnection = connections.find(
    (connection) => connection.id === selectedId,
  );
  const maxAccess = isPending
    ? (selectedConnection?.max_session_access ?? "workspace")
    : (workspaceMaxAccess ?? selectedConnection?.max_session_access ?? "workspace");

  const options = useMemo(() => {
    const items = connections.map((connection) => {
      const usable = connection.enabled && connection.has_credential;
      const suffix = !connection.enabled
        ? " (disabled)"
        : !connection.has_credential
          ? " (add your key)"
          : "";
      return {
        value: connection.id,
        label: `${connection.name}${suffix}`,
        disabled: !usable,
      };
    });
    // Keep a deleted/disabled current binding visible instead of blank.
    if (selectedId && !items.some((item) => item.value === selectedId)) {
      items.unshift({
        value: selectedId,
        label: `${selectedName ?? "Current workspace"} (unavailable)`,
        disabled: true,
      });
    }
    return items;
  }, [connections, selectedId, selectedName]);

  if (compact && !isLoading && connections.length === 0) {
    // Match SkillSelector: stay out of the toolbar when there is nothing to pick.
    return null;
  }

  if (!isLoading && connections.length === 0) {
    return (
      <div>
        <Text strong>
          <CloudServerOutlined /> Workspace
        </Text>
        <div style={{ marginTop: 4 }}>
          <Text type="secondary">
            No remote workspaces yet. Add one in Account Settings.
          </Text>
        </div>
        <Button
          size="small"
          icon={<SettingOutlined />}
          style={{ marginTop: 6 }}
          onClick={() => navigate("/settings#workspaces")}
        >
          Manage workspaces
        </Button>
      </div>
    );
  }

  const hasUsable = connections.some(
    (connection) => connection.enabled && connection.has_credential,
  );

  const handleChange = async (value: string | null | undefined) => {
    const nextId = value ?? null;
    const connection = connections.find((item) => item.id === nextId);
    const nextName = connection?.name ?? null;

    if (isPending) {
      onPendingWorkspaceChange?.(nextId, nextName);
      return;
    }

    try {
      const result = await setSessionWorkspace(sessionId, {
        workspace_connection_id: nextId,
      });
      await queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
      onBound?.(result.workspace_connection_id, result.workspace_name);
      message.success(
        result.workspace_connection_id
          ? `Workspace set to ${result.workspace_name ?? "the selected machine"}`
          : "Workspace cleared",
      );
    } catch (err) {
      const text =
        err instanceof Error && err.message
          ? err.message
          : "Could not change the workspace";
      message.error(text);
    }
  };

  // Issue #711 — the access level belongs to the session, so it is saved with
  // the session (never on the connection) and only offered up to the ceiling
  // the connection allows.
  const handleAccessChange = async (next: SessionAccess) => {
    if (isPending) {
      onPendingWorkspaceAccessChange?.(next);
      return;
    }
    try {
      await setSessionWorkspace(sessionId, { workspace_access: next });
      await queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
      message.success(
        next === "ask"
          ? "Changes will ask for approval again"
          : `Workspace access: ${next}`,
      );
    } catch (err) {
      const text =
        err instanceof Error && err.message
          ? err.message
          : "Could not change the workspace access level";
      message.error(text);
    }
  };

  // Issue #711 — the session directory inside the connection root.  Committed
  // on blur/Enter (the backend normalises it and refuses escapes).
  const handlePathCommit = async (next: string | null) => {
    if (next === (selectedPath ?? null)) {
      return;
    }
    if (isPending) {
      onPendingWorkspacePathChange?.(next);
      return;
    }
    try {
      const result = await setSessionWorkspace(sessionId, {
        workspace_path: next,
      });
      await queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
      await queryClient.invalidateQueries({ queryKey: ["sessions"] });
      if (result.workspace_path_warning) {
        // Issue #720 — the folder was saved but could not be checked on the
        // host (unreachable, unpinned key, missing key).  Warn, do not fail.
        message.warning(
          `Folder saved, but it could not be checked on the workspace host (${result.workspace_path_warning}).`,
        );
        return;
      }
      message.success(
        next ? `Session workspace: ${next}` : "Session workspace: connection root",
      );
    } catch (err) {
      const text =
        err instanceof Error && err.message
          ? err.message
          : "Could not change the session workspace directory";
      message.error(text);
    }
  };

  if (compact) {
    return (
      <Space.Compact>
        <Select
          size="small"
          style={{ minWidth: 160 }}
          aria-label="Workspace"
          value={selectedId ?? undefined}
          options={options}
          loading={isLoading}
          disabled={isLoading}
          allowClear
          placeholder="Workspace"
          onChange={handleChange}
          notFoundContent={isLoading ? "Loading…" : "No workspaces available"}
        />
        {selectedId && (
          <WorkspaceAccessControl
            sessionId={sessionId}
            isPending={isPending}
            workspaceConnectionId={selectedId}
            workspaceName={selectedName ?? selectedConnection?.name ?? null}
            host={selectedConnection?.host ?? null}
            rootPath={selectedConnection?.root_path ?? null}
            access={selectedAccess}
            path={selectedPath ?? null}
            maxAccess={maxAccess}
            onAccessChange={handleAccessChange}
            onPathChange={handlePathCommit}
            compact
          />
        )}
        <Button
          size="small"
          icon={<SettingOutlined />}
          onClick={() => navigate("/settings#workspaces")}
          title="Add, test or re-key remote workspaces"
          aria-label="Manage workspaces"
        />
      </Space.Compact>
    );
  }

  return (
    <div>
      <Text strong>
        <CloudServerOutlined /> Workspace
      </Text>
      <Space orientation="vertical" size={4} style={{ width: "100%" }}>
        <Select
          style={{ width: "100%", marginTop: 4 }}
          value={selectedId ?? undefined}
          options={options}
          loading={isLoading}
          disabled={isLoading}
          allowClear
          placeholder="No workspace (local tools only)"
          onChange={handleChange}
          notFoundContent="Loading workspaces…"
        />
        {selectedId && selectedName && (
          <Tag color="geekblue">{selectedName}</Tag>
        )}
        {selectedId && (
          <WorkspaceAccessControl
            sessionId={sessionId}
            isPending={isPending}
            workspaceConnectionId={selectedId}
            workspaceName={selectedName ?? selectedConnection?.name ?? null}
            host={selectedConnection?.host ?? null}
            rootPath={selectedConnection?.root_path ?? null}
            access={selectedAccess}
            path={selectedPath ?? null}
            maxAccess={maxAccess}
            onAccessChange={handleAccessChange}
            onPathChange={handlePathCommit}
          />
        )}
        {!hasUsable && (
          <Text type="secondary">
            Every workspace needs your own SSH key before it can be selected.
          </Text>
        )}
        <Tooltip title="Add, test or re-key remote workspaces">
          <Button
            size="small"
            icon={<SettingOutlined />}
            onClick={() => navigate("/settings#workspaces")}
          >
            Manage workspaces
          </Button>
        </Tooltip>
      </Space>
    </div>
  );
}

export default WorkspaceSelector;
