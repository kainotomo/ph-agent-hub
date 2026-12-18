// =============================================================================
// PH Agent Hub — Remote Workspace Connections (Issue #692)
// =============================================================================
// Account Settings section for creating/testing workspace connections and
// installing/rotating the caller's own encrypted SSH key.  Shared connections
// are created by tenant admins and still require one key per user.
// =============================================================================

import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Empty,
  Form,
  Input,
  InputNumber,
  List,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Switch,
  Tag,
  Typography,
  message,
} from "antd";
import {
  CheckCircleTwoTone,
  CloseCircleTwoTone,
  CloudServerOutlined,
  DeleteOutlined,
  EditOutlined,
  KeyOutlined,
  LinkOutlined,
  PlusOutlined,
  ReloadOutlined,
  StopOutlined,
} from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuth } from "../../providers/AuthProvider";
import {
  createWorkspace,
  deleteWorkspace,
  deleteWorkspaceCredential,
  disableWorkspace,
  enableWorkspace,
  listWorkspaces,
  setWorkspaceCredential,
  setWorkspaceTrustedShell,
  testWorkspace,
  updateWorkspace,
  type WorkspaceConnectionData,
  type WorkspaceCredentialData,
  type WorkspaceTestResult,
} from "../../services/workspaces";

const { Text } = Typography;

const CHECK_LABELS: Record<string, string> = {
  handshake: "SSH handshake",
  host_key: "Host key",
  auth: "Authentication",
  root: "Root directory",
  helper: "Remote helper",
};

function errorMessage(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

// ---------------------------------------------------------------------------
// Create / edit form
// ---------------------------------------------------------------------------

function ConnectionFormModal({
  open,
  connection,
  isAdmin,
  onClose,
  onSaved,
}: {
  open: boolean;
  connection: WorkspaceConnectionData | null;
  isAdmin: boolean;
  onClose: () => void;
  onSaved: (connection: WorkspaceConnectionData) => void;
}) {
  const [form] = Form.useForm();
  const [saving, setSaving] = useState(false);
  const isEdit = Boolean(connection);
  const shared = Boolean(Form.useWatch("shared", form) ?? connection?.shared);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    if (connection) {
      form.setFieldsValue({
        name: connection.name,
        host: connection.host,
        port: connection.port,
        ssh_user: connection.ssh_user,
        root_path: connection.root_path,
        host_key_fingerprint: connection.host_key_fingerprint ?? "",
        review_mode: connection.review_mode ?? "destructive",
        max_session_access: connection.max_session_access ?? "workspace",
      });
    } else {
      form.setFieldsValue({
        port: 22,
        shared: false,
        review_mode: "destructive",
        max_session_access: "workspace",
      });
    }
  }, [open, connection, form]);

  useEffect(() => {
    if (shared && form.getFieldValue("review_mode") === "off") {
      form.setFieldValue("review_mode", "destructive");
    }
  }, [shared, form]);

  const handleFinish = async (values: Record<string, unknown>) => {
    setSaving(true);
    try {
      const payload = {
        name: String(values.name ?? "").trim(),
        host: String(values.host ?? "").trim(),
        port: Number(values.port ?? 22),
        ssh_user: String(values.ssh_user ?? "").trim(),
        root_path: String(values.root_path ?? "").trim(),
        review_mode: String(
          values.review_mode ?? "destructive",
        ) as "off" | "destructive" | "always",
        max_session_access: String(
          values.max_session_access ?? "workspace",
        ) as "read_only" | "workspace" | "full",
        host_key_fingerprint:
          typeof values.host_key_fingerprint === "string" &&
          values.host_key_fingerprint.trim()
            ? values.host_key_fingerprint.trim()
            : null,
      };
      const saved = connection
        ? await updateWorkspace(connection.id, payload)
        : await createWorkspace({
            ...payload,
            shared: Boolean(values.shared),
          });
      message.success(connection ? "Workspace updated" : "Workspace created");
      onSaved(saved);
    } catch (err) {
      message.error(errorMessage(err, "Could not save the workspace"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Modal
      title={isEdit ? "Edit remote workspace" : "Add remote workspace"}
      open={open}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={saving}
      okText={isEdit ? "Save changes" : "Create workspace"}
      width={560}
      destroyOnHidden
    >
      {!isEdit && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="Your SSH key is added in the next step"
          description="Create the workspace first. The next dialog lets you generate or import your private key — never paste a private key here."
        />
      )}
      <Form form={form} layout="vertical" onFinish={handleFinish}>
        <Form.Item
          name="name"
          label="Name"
          rules={[{ required: true, message: "Give the workspace a name" }]}
        >
          <Input placeholder="e.g. Staging server" maxLength={100} />
        </Form.Item>
        <Space size={12} style={{ display: "flex" }}>
          <Form.Item
            name="host"
            label="Host"
            rules={[{ required: true, message: "Enter the SSH host" }]}
            style={{ flex: 1, minWidth: 260 }}
          >
            <Input placeholder="dev.example.com or 10.0.0.5" />
          </Form.Item>
          <Form.Item name="port" label="Port" initialValue={22}>
            <InputNumber min={1} max={65535} style={{ width: 100 }} />
          </Form.Item>
        </Space>
        <Form.Item
          name="ssh_user"
          label="SSH user"
          rules={[{ required: true, message: "Enter the SSH login user" }]}
        >
          <Input placeholder="dev" maxLength={64} />
        </Form.Item>
        <Form.Item
          name="root_path"
          label="Root directory"
          rules={[
            { required: true, message: "Enter the absolute root path" },
            {
              pattern: /^\//,
              message: "The root path must be absolute (start with /)",
            },
          ]}
          extra="The agent will be confined to this directory in a later release."
        >
          <Input placeholder="/srv/project" maxLength={1024} />
        </Form.Item>
        <Form.Item
          name="review_mode"
          label="Change review"
          extra="Overwrites and deletes pause for a diff review when the agent edits files. Shared workspaces cannot turn review off."
        >
          <Select
            options={[
              {
                value: "destructive",
                label: "Destructive changes only (recommended)",
              },
              { value: "always", label: "Every file change" },
              ...(shared
                ? []
                : [
                    {
                      value: "off",
                      label: "Off — rely on git diff and the audit log",
                    },
                  ]),
            ]}
          />
        </Form.Item>
        <Form.Item
          name="max_session_access"
          label="Maximum session access"
          extra="Sessions on this workspace can choose up to this level. Lowering it downgrades live sessions on their next run."
        >
          <Select
            options={[
              { value: "read_only", label: "Read-only" },
              { value: "workspace", label: "Workspace write (recommended)" },
              { value: "full", label: "Full access" },
            ]}
          />
        </Form.Item>
        <Form.Item
          name="host_key_fingerprint"
          label="Public host-key fingerprint (optional)"
          extra="A SHA256:… value only — this is not your private key. Leave blank and use Test to verify and trust the host key."
          rules={[
            {
              validator: (_, value) => {
                const text = typeof value === "string" ? value.trim() : "";
                if (!text) return Promise.resolve();
                if (!text.startsWith("SHA256:")) {
                  return Promise.reject(
                    new Error(
                      "Enter a public SHA256:… fingerprint — your private SSH key goes in the next step.",
                    ),
                  );
                }
                return Promise.resolve();
              },
            },
          ]}
        >
          <Input placeholder="SHA256:…" maxLength={255} />
        </Form.Item>
        {!isEdit && isAdmin && (
          <Form.Item
            name="shared"
            label="Share with everyone in this tenant"
            valuePropName="checked"
            extra="Each user must still install their own SSH key."
          >
            <Switch />
          </Form.Item>
        )}
      </Form>
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// Per-user key modal
// ---------------------------------------------------------------------------

function KeyModal({
  connection,
  onClose,
  onSaved,
}: {
  connection: WorkspaceConnectionData | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [step, setStep] = useState<"choose" | "import" | "result">("choose");
  const [privateKey, setPrivateKey] = useState("");
  const [passphrase, setPassphrase] = useState("");
  const [saving, setSaving] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<WorkspaceCredentialData | null>(null);

  useEffect(() => {
    if (!connection) return;
    setStep("choose");
    setPrivateKey("");
    setPassphrase("");
    setError(null);
    setResult(null);
  }, [connection]);

  if (!connection) return null;

  // Issue #701 — generating a key is an action, not a mode: it PUTs straight
  // away.  Import stays two-step (paste the key, then install it).
  const submit = async (generate: boolean) => {
    if (saving) return;
    setSaving(true);
    setError(null);
    try {
      const saved = await setWorkspaceCredential(connection.id, {
        generate,
        private_key: generate ? null : privateKey,
        passphrase: passphrase || null,
      });
      setResult(saved);
      setStep("result");
      message.success("SSH key installed");
      onSaved();
    } catch (err) {
      // Reported inside the dialog so the failure stays visible while the
      // user retries instead of vanishing with a toast.
      setError(errorMessage(err, "Could not install the SSH key"));
    } finally {
      setSaving(false);
    }
  };

  const handleRemove = async () => {
    setRemoving(true);
    try {
      await deleteWorkspaceCredential(connection.id);
      message.success("SSH key removed");
      onSaved();
      onClose();
    } catch (err) {
      message.error(errorMessage(err, "Could not remove the SSH key"));
    } finally {
      setRemoving(false);
    }
  };

  return (
    <Modal
      title={`SSH key — ${connection.name}`}
      open
      onCancel={onClose}
      footer={
        result
          ? [
              <Button key="close" onClick={onClose}>
                Close
              </Button>,
            ]
          : [
              connection.has_credential ? (
                <Popconfirm
                  key="remove"
                  title="Remove your SSH key?"
                  description="Sessions bound to this workspace will be unbound."
                  okText="Remove"
                  okButtonProps={{ danger: true }}
                  onConfirm={handleRemove}
                >
                  <Button danger loading={removing} disabled={saving}>
                    Remove key
                  </Button>
                </Popconfirm>
              ) : null,
              <Button key="cancel" onClick={onClose}>
                Cancel
              </Button>,
            ]
      }
      width={560}
      destroyOnHidden
    >
      {result ? (
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Alert
            type="success"
            showIcon
            message="Key installed"
            description="Add the public key below to ~/.ssh/authorized_keys on the remote machine. The private key never leaves the hub."
          />
          <div>
            <Text strong>Fingerprint</Text>
            <div>
              <Text code copyable>
                {result.fingerprint}
              </Text>
            </div>
          </div>
          <div>
            <Text strong>Public key</Text>
            <Input.TextArea
              readOnly
              value={result.public_key}
              autoSize={{ minRows: 2, maxRows: 4 }}
              style={{ marginTop: 6, fontFamily: "monospace" }}
            />
          </div>
        </Space>
      ) : (
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Alert
            type="info"
            showIcon
            message="One key per user"
            description="Even a shared workspace uses your own key. The hub stores it encrypted and never returns it."
          />
          {connection.has_credential && (
            <Alert
              type="warning"
              showIcon
              message="You already have a key for this workspace"
              description="Generating or importing a key replaces the one stored for you. The old key keeps working on the remote machine until you remove it from ~/.ssh/authorized_keys."
            />
          )}
          {step === "import" ? (
            <div>
              <Text strong>Private key</Text>
              <Input.TextArea
                value={privateKey}
                onChange={(event) => setPrivateKey(event.target.value)}
                placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"
                maxLength={32768}
                autoSize={{ minRows: 5, maxRows: 10 }}
                style={{ marginTop: 6, fontFamily: "monospace" }}
              />
            </div>
          ) : (
            <Text type="secondary">
              A fresh Ed25519 key is generated by the hub. You will see the
              public half once it is created.
            </Text>
          )}
          <div>
            <Text strong>Passphrase (optional)</Text>
            <Input.Password
              value={passphrase}
              onChange={(event) => setPassphrase(event.target.value)}
              placeholder="Used only to unlock the key inside the hub"
              style={{ marginTop: 6 }}
            />
          </div>
          {error && <Alert type="error" showIcon message={error} />}
          <Space>
            {step === "import" ? (
              <>
                <Button
                  type="primary"
                  loading={saving}
                  disabled={!privateKey.trim()}
                  onClick={() => void submit(false)}
                >
                  Install key
                </Button>
                <Button
                  disabled={saving}
                  onClick={() => {
                    setError(null);
                    setStep("choose");
                  }}
                >
                  Back
                </Button>
              </>
            ) : (
              <>
                <Button
                  type="primary"
                  loading={saving}
                  onClick={() => void submit(true)}
                >
                  Generate a new key
                </Button>
                <Button
                  disabled={saving}
                  onClick={() => {
                    setError(null);
                    setStep("import");
                  }}
                >
                  Import a key
                </Button>
              </>
            )}
          </Space>
        </Space>
      )}
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// Test modal
// ---------------------------------------------------------------------------

function TestModal({
  connection,
  onClose,
  onChanged,
}: {
  connection: WorkspaceConnectionData | null;
  onClose: () => void;
  onChanged: () => void;
}) {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<WorkspaceTestResult | null>(null);

  const run = async (trustNewHostKey = false) => {
    if (!connection) return;
    setLoading(true);
    try {
      const tested = await testWorkspace(connection.id, trustNewHostKey);
      setResult(tested);
      // A new pin or an install/update changes the connection row, so refresh
      // the list behind the modal (Issue #697).
      if (
        (trustNewHostKey && tested.observed_fingerprint) ||
        tested.helper_action === "installed" ||
        tested.helper_action === "updated"
      ) {
        onChanged();
      }
    } catch (err) {
      message.error(errorMessage(err, "Could not test the workspace"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!connection) return;
    setResult(null);
    void run(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connection?.id]);

  if (!connection) return null;

  const checks = result?.checks ?? {};

  return (
    <Modal
      title={`Test — ${connection.name}`}
      open
      onCancel={onClose}
      footer={[
        <Button
          key="retest"
          icon={<ReloadOutlined />}
          loading={loading}
          onClick={() => run(false)}
        >
          Test again
        </Button>,
        <Button key="close" type="primary" onClick={onClose}>
          Close
        </Button>,
      ]}
      width={560}
    >
      {loading && !result ? (
        <div style={{ textAlign: "center", padding: 32 }}>
          <Spin />
        </div>
      ) : result ? (
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Alert
            type={
              result.ok
                ? result.warnings.length > 0
                  ? "warning"
                  : "success"
                : "error"
            }
            showIcon
            message={
              result.ok
                ? result.warnings.length > 0
                  ? "Connected, with warnings"
                  : "Connection ready"
                : result.code ?? "Connection test failed"
            }
            description={result.message}
          />
          <div>
            {Object.entries(CHECK_LABELS).map(([key, label]) => (
              <div
                key={key}
                style={{ display: "flex", alignItems: "center", gap: 8 }}
              >
                {checks[key] ? (
                  <CheckCircleTwoTone twoToneColor="#52c41a" />
                ) : (
                  <CloseCircleTwoTone twoToneColor="#ff4d4f" />
                )}
                <Text>{label}</Text>
              </div>
            ))}
          </div>
          {result.helper_action === "installed" && (
            <Alert
              type="success"
              showIcon
              message="Remote helper installed"
              description={`The phub-remote helper was installed on the workspace${
                result.helper_version ? ` (${result.helper_version})` : ""
              } and is ready for remote execution.`}
            />
          )}
          {result.helper_action === "updated" && (
            <Alert
              type="success"
              showIcon
              message="Remote helper updated"
              description={`The workspace helper now matches this hub${
                result.helper_version ? ` (${result.helper_version})` : ""
              }.`}
            />
          )}
          {result.helper_action === "failed" && (
            <Alert
              type="warning"
              showIcon
              message="Remote helper could not be installed automatically"
              description={`${result.helper_error ?? "unknown error"}. Remote execution will not work until the helper is installed; you can still run remote/scripts/install.sh on the machine.`}
            />
          )}
          {result.warnings.includes("helper_missing") && (
            <Alert
              type="warning"
              showIcon
              message="Remote helper not installed"
              description="The connection is reachable, but the phub-remote helper is not on the machine yet. It is installed automatically on first use; you can also run remote/scripts/install.sh on the machine."
            />
          )}
          {connection.host_key_fingerprint || result.observed_fingerprint ? (
            <div>
              <Text strong>Pinned fingerprint</Text>
              <div>
                <Text code>
                  {result.pinned_fingerprint ??
                    connection.host_key_fingerprint ??
                    "not pinned"}
                </Text>
              </div>
              {result.observed_fingerprint &&
                result.observed_fingerprint !==
                  (result.pinned_fingerprint ??
                    connection.host_key_fingerprint) && (
                  <div style={{ marginTop: 6 }}>
                    <Text strong>Observed fingerprint</Text>
                    <div>
                      <Text code>{result.observed_fingerprint}</Text>
                    </div>
                  </div>
                )}
            </div>
          ) : null}
          {result.code === "host_key_unpinned" && (
            <Button type="primary" loading={loading} onClick={() => run(true)}>
              Trust this host key and test
            </Button>
          )}
        </Space>
      ) : null}
    </Modal>
  );
}

// ---------------------------------------------------------------------------
// Section
// ---------------------------------------------------------------------------

export function WorkspaceConnectionsSection() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<WorkspaceConnectionData | null>(null);
  const [keyTarget, setKeyTarget] = useState<WorkspaceConnectionData | null>(
    null,
  );
  const [testTarget, setTestTarget] = useState<WorkspaceConnectionData | null>(
    null,
  );
  const [busyId, setBusyId] = useState<string | null>(null);

  const { data, isLoading } = useQuery({
    queryKey: ["workspaces"],
    queryFn: listWorkspaces,
  });

  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: ["workspaces"] });

  const items = data?.items ?? [];

  const handleToggle = async (connection: WorkspaceConnectionData) => {
    setBusyId(connection.id);
    try {
      if (connection.enabled) {
        await disableWorkspace(connection.id);
        message.success("Workspace disabled");
      } else {
        await enableWorkspace(connection.id);
        message.success("Workspace enabled");
      }
      await invalidate();
    } catch (err) {
      message.error(errorMessage(err, "Could not update the workspace"));
    } finally {
      setBusyId(null);
    }
  };

  const handleTrustedShell = async (
    connection: WorkspaceConnectionData,
    enabled: boolean,
  ) => {
    setBusyId(connection.id);
    try {
      await setWorkspaceTrustedShell(connection.id, enabled);
      message.success(
        enabled
          ? "Trusted agent shell enabled for your key"
          : "Agent shell is confined again",
      );
      await invalidate();
    } catch (err) {
      message.error(errorMessage(err, "Could not update the trusted shell"));
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (connection: WorkspaceConnectionData) => {
    setBusyId(connection.id);
    try {
      await deleteWorkspace(connection.id);
      message.success("Workspace deleted");
      await invalidate();
      await queryClient.invalidateQueries({ queryKey: ["session"] });
    } catch (err) {
      message.error(errorMessage(err, "Could not delete the workspace"));
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Card
      id="workspaces"
      title={
        <Space>
          <CloudServerOutlined /> Remote workspaces
        </Space>
      }
      extra={
        <Button
          type="primary"
          icon={<PlusOutlined />}
          onClick={() => {
            setEditing(null);
            setFormOpen(true);
          }}
        >
          Add workspace
        </Button>
      }
      style={{ marginBottom: 24 }}
    >
      <Text type="secondary" style={{ display: "block", marginBottom: 16 }}>
        Connect a machine over SSH so a chat can work in a remote directory.
        Each user installs their own encrypted key.
      </Text>

      {isLoading ? (
        <div style={{ textAlign: "center", padding: 32 }}>
          <Spin />
        </div>
      ) : items.length === 0 ? (
        <Empty description="No remote workspaces yet. Add one to run the agent on your own machine.">
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => {
              setEditing(null);
              setFormOpen(true);
            }}
          >
            Add workspace
          </Button>
        </Empty>
      ) : (
        <List
          dataSource={items}
          rowKey={(item) => item.id}
          renderItem={(item) => (
            <List.Item
              actions={[
                <Button
                  key="test"
                  type="link"
                  icon={<LinkOutlined />}
                  onClick={() => setTestTarget(item)}
                >
                  Test
                </Button>,
                <Button
                  key="key"
                  type="link"
                  icon={<KeyOutlined />}
                  onClick={() => setKeyTarget(item)}
                >
                  {item.has_credential ? "Replace key" : "Add key"}
                </Button>,
                ...(item.can_manage
                  ? [
                      <Button
                        key="edit"
                        type="link"
                        icon={<EditOutlined />}
                        onClick={() => {
                          setEditing(item);
                          setFormOpen(true);
                        }}
                      >
                        Edit
                      </Button>,
                      <Button
                        key="toggle"
                        type="link"
                        danger={item.enabled}
                        icon={item.enabled ? <StopOutlined /> : <ReloadOutlined />}
                        loading={busyId === item.id}
                        onClick={() => handleToggle(item)}
                      >
                        {item.enabled ? "Disable" : "Enable"}
                      </Button>,
                      <Popconfirm
                        key="delete"
                        title="Delete this workspace?"
                        description="Bound sessions are unbound and live runs are cancelled."
                        okText="Delete"
                        okButtonProps={{ danger: true }}
                        onConfirm={() => handleDelete(item)}
                      >
                        <Button
                          type="link"
                          danger
                          icon={<DeleteOutlined />}
                          loading={busyId === item.id}
                        >
                          Delete
                        </Button>
                      </Popconfirm>,
                    ]
                  : []),
              ]}
            >
              <List.Item.Meta
                title={
                  <Space wrap>
                    <Text strong>{item.name}</Text>
                    {item.shared && <Tag color="blue">Shared</Tag>}
                    <Tag
                      color={
                        item.review_mode === "always"
                          ? "purple"
                          : item.review_mode === "off"
                            ? "default"
                            : "gold"
                      }
                    >
                      Review: {item.review_mode}
                    </Tag>
                    <Tag color={item.enabled ? "green" : "default"}>
                      {item.enabled ? "Enabled" : "Disabled"}
                    </Tag>
                    {item.has_credential ? (
                      <Tag color="geekblue">Key installed</Tag>
                    ) : (
                      <Tag color="orange">No key</Tag>
                    )}
                    {item.helper_version ? (
                      <Tag color="cyan">Helper {item.helper_version}</Tag>
                    ) : (
                      <Tag>Helper not installed</Tag>
                    )}
                    {item.credential_trusted_agent_shell && (
                      <Tag color="volcano">Trusted shell</Tag>
                    )}
                  </Space>
                }
                description={
                  <div style={{ maxWidth: 640 }}>
                    <div>
                      <Text code>
                        {item.ssh_user}@{item.host}:{item.port}
                      </Text>
                    </div>
                    <div>
                      <Text type="secondary">{item.root_path}</Text>
                    </div>
                    {item.credential_fingerprint && (
                      <div>
                        <Text type="secondary">
                          Your key: {item.credential_fingerprint}
                        </Text>
                      </div>
                    )}
                    {item.has_credential && (
                      <div style={{ marginTop: 6 }}>
                        <Space align="start">
                          <Switch
                            checked={Boolean(
                              item.credential_trusted_agent_shell,
                            )}
                            loading={busyId === item.id}
                            onChange={(checked) =>
                              void handleTrustedShell(item, checked)
                            }
                            aria-label="Let the agent's shell use my SSH permissions"
                          />
                          <div>
                            <Text>
                              Let the agent's shell use my SSH permissions
                            </Text>
                            <div>
                              <Text type="secondary" style={{ fontSize: 12 }}>
                                Off by default. When on, a session at Full
                                access may use your SSH user's network and
                                read ~/.ssh and ~/.config/gh from the agent
                                shell. Only your own key is affected.
                              </Text>
                            </div>
                          </div>
                        </Space>
                      </div>
                    )}
                    {item.host_key_fingerprint && (
                      <div>
                        <Text type="secondary">
                          Host pin: {item.host_key_fingerprint}
                        </Text>
                      </div>
                    )}
                    {item.helper_installed_at && (
                      <div>
                        <Text type="secondary">
                          Helper installed:{" "}
                          {new Date(item.helper_installed_at).toLocaleString()}
                        </Text>
                      </div>
                    )}
                    {item.last_error && (
                      <div>
                        <Text type="danger">{item.last_error}</Text>
                      </div>
                    )}
                  </div>
                }
              />
            </List.Item>
          )}
        />
      )}

      <ConnectionFormModal
        open={formOpen}
        connection={editing}
        isAdmin={user?.role === "admin"}
        onClose={() => setFormOpen(false)}
        onSaved={(saved) => {
          setFormOpen(false);
          setEditing(null);
          void invalidate();
          // A new connection needs a key before it can be used.
          if (!editing) {
            setKeyTarget(saved);
          }
        }}
      />
      <KeyModal
        connection={keyTarget}
        onClose={() => setKeyTarget(null)}
        onSaved={() => void invalidate()}
      />
      <TestModal
        connection={testTarget}
        onClose={() => setTestTarget(null)}
        onChanged={() => void invalidate()}
      />
    </Card>
  );
}
