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

const { Text } = Typography;

interface WorkspaceSelectorProps {
  sessionId: string;
  isPending: boolean;
  /** Persisted session values (ignored for pending sessions). */
  workspaceConnectionId?: string | null;
  workspaceName?: string | null;
  /** Pending session selection, owned by ChatWindow. */
  pendingWorkspaceId?: string | null;
  onPendingWorkspaceChange?: (
    id: string | null,
    name: string | null,
  ) => void;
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
  pendingWorkspaceId = null,
  onPendingWorkspaceChange,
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
      const result = await setSessionWorkspace(sessionId, nextId);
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
