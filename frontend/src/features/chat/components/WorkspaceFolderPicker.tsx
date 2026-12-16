// =============================================================================
// Remote workspace folder picker (Issue #720)
// =============================================================================
// A directory-only browser for the optional session folder inside a workspace
// connection root.  The hub lists one level at a time over its own verified
// SSH/SFTP path (GET /workspace/connections/{id}/folders), so the picker needs
// no remote helper and no protocol bump.  The field stays typeable: this modal
// only fills it.
//
// Rules shown here match the backend:
//   * symlinks are listed but never selectable;
//   * dot-folders are hidden until "Show hidden" is ticked;
//   * the absolute target path is stated before selecting.
// =============================================================================

import { useEffect, useMemo, useState } from "react";
import { Alert, Button, Checkbox, Empty, Modal, Space, Tag, Typography } from "antd";
import {
  DatabaseOutlined,
  FileOutlined,
  FolderOutlined,
  LinkOutlined,
  ReloadOutlined,
  SettingOutlined,
} from "@ant-design/icons";
import { useNavigate } from "react-router-dom";
import {
  listWorkspaceFolders,
  type WorkspaceFolderListing,
} from "../../../services/workspaces";

const { Text } = Typography;

interface WorkspaceFolderPickerProps {
  open: boolean;
  connectionId: string;
  connectionName?: string | null;
  /** Starting folder, relative to the connection root ("" = the root). */
  initialPath?: string | null;
  onClose: () => void;
  /** Chosen folder relative to the root; `null` means the connection root. */
  onSelect: (path: string | null) => void;
}

function joinAbsolute(rootPath: string, relative: string): string {
  if (!relative) return rootPath;
  return rootPath.endsWith("/")
    ? `${rootPath}${relative}`
    : `${rootPath}/${relative}`;
}

/** Codes whose fix lives in the connection settings (Test / add key). */
const SETTINGS_CODES = new Set([
  "host_key_unpinned",
  "host_key_mismatch",
  "credential_missing",
  "connection_disabled",
  "auth_failed",
]);

export function WorkspaceFolderPicker({
  open,
  connectionId,
  connectionName,
  initialPath,
  onClose,
  onSelect,
}: WorkspaceFolderPickerProps) {
  const navigate = useNavigate();
  const [path, setPath] = useState(initialPath ?? "");
  const [showHidden, setShowHidden] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const [listing, setListing] = useState<WorkspaceFolderListing | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Opening the modal starts from the session's current folder.
  useEffect(() => {
    if (open) {
      setPath(initialPath ?? "");
      setShowHidden(false);
    }
  }, [open, initialPath]);

  useEffect(() => {
    if (!open || !connectionId) return;
    let cancelled = false;
    setLoading(true);
    setError(null);
    listWorkspaceFolders(connectionId, path, refreshToken > 0)
      .then((result) => {
        if (cancelled) return;
        setListing(result);
        // A server-side normalisation (e.g. trailing slash) wins.
        if (result.ok && result.path !== path) setPath(result.path);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setListing(null);
        setError(
          err instanceof Error && err.message
            ? err.message
            : "Could not list the remote folders",
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, connectionId, path, refreshToken]);

  const segments = useMemo(
    () => (path ? path.split("/") : []),
    [path],
  );

  const visibleEntries = useMemo(() => {
    const entries = listing?.entries ?? [];
    return showHidden ? entries : entries.filter((entry) => !entry.hidden);
  }, [listing, showHidden]);

  const rootPath = listing?.root_path ?? "";
  const absoluteTarget =
    listing?.absolute_path || (rootPath ? joinAbsolute(rootPath, path) : path);
  const failureCode = listing && !listing.ok ? listing.code : null;
  const showSettings = failureCode !== null && SETTINGS_CODES.has(failureCode);

  const selection = path === "" ? null : path;

  return (
    <Modal
      open={open}
      title={
        connectionName
          ? `Choose a folder — ${connectionName}`
          : "Choose a folder"
      }
      onCancel={onClose}
      destroyOnHidden
      width={560}
      footer={
        <Space style={{ width: "100%", justifyContent: "space-between" }}>
          <Button onClick={() => onSelect(null)}>Use connection root</Button>
          <Space>
            <Button onClick={onClose}>Cancel</Button>
            <Button
              type="primary"
              disabled={!listing?.ok}
              onClick={() => onSelect(selection)}
            >
              Select this folder
            </Button>
          </Space>
        </Space>
      }
    >
      <Space orientation="vertical" size={8} style={{ width: "100%" }}>
        <Space size={4} wrap>
          <Button
            size="small"
            type={path === "" ? "primary" : "text"}
            onClick={() => setPath("")}
          >
            {rootPath || "/"}
          </Button>
          {segments.map((segment, index) => {
            const prefix = segments.slice(0, index + 1).join("/");
            return (
              <Space key={prefix} size={4}>
                <Text type="secondary">/</Text>
                <Button
                  size="small"
                  type={prefix === path ? "primary" : "text"}
                  onClick={() => setPath(prefix)}
                >
                  {segment}
                </Button>
              </Space>
            );
          })}
          {listing?.is_repo && <Tag color="geekblue">git repo</Tag>}
        </Space>

        {error && <Alert type="error" showIcon message={error} />}

        {failureCode && (
          <Alert
            type="warning"
            showIcon
            message={listing?.message || "The folder could not be listed."}
            description={
              showSettings ? (
                <Button
                  size="small"
                  icon={<SettingOutlined />}
                  aria-label="Open workspace settings"
                  onClick={() => navigate("/settings#workspaces")}
                >
                  Open workspace settings
                </Button>
              ) : undefined
            }
          />
        )}

        <div
          style={{
            maxHeight: 320,
            minHeight: 120,
            overflowY: "auto",
            border: "1px solid #f0f0f0",
            borderRadius: 6,
            padding: 4,
          }}
        >
          {loading && visibleEntries.length === 0 ? (
            <Text type="secondary">Loading…</Text>
          ) : visibleEntries.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="No sub-folders here"
            />
          ) : (
            visibleEntries.map((entry) => (
              <div
                key={entry.path}
                style={{ display: "flex", alignItems: "center", gap: 4 }}
              >
                <Button
                  type="text"
                  block
                  style={{ textAlign: "left", justifyContent: "flex-start" }}
                  disabled={!entry.selectable || !listing?.ok}
                  aria-label={entry.name}
                  icon={
                    entry.is_symlink ? <LinkOutlined /> : <FolderOutlined />
                  }
                  onClick={() => setPath(entry.path)}
                >
                  {entry.name}
                </Button>
                {entry.is_symlink && (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    symlink — not selectable
                  </Text>
                )}
              </div>
            ))
          )}
          {listing?.truncated && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              Showing the first part of this folder — type the path to reach
              deeper folders.
            </Text>
          )}
          {listing && listing.ok && (
            <div style={{ padding: "2px 8px" }}>
              <FileOutlined />{" "}
              <Text type="secondary" style={{ fontSize: 12 }}>
                {listing.file_count} file
                {listing.file_count === 1 ? "" : "s"} in this folder
              </Text>
            </div>
          )}
        </div>

        <Space size={8}>
          <Checkbox
            checked={showHidden}
            onChange={(event) => setShowHidden(event.target.checked)}
          >
            Show hidden folders
          </Checkbox>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={loading}
            onClick={() => setRefreshToken((value) => value + 1)}
          >
            Refresh
          </Button>
        </Space>

        <div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            <DatabaseOutlined /> Target:{" "}
            <code>{absoluteTarget || "(connection root)"}</code>
          </Text>
        </div>
      </Space>
    </Modal>
  );
}

export default WorkspaceFolderPicker;
