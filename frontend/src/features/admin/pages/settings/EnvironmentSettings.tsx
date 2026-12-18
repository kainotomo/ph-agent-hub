// =============================================================================
// PH Agent Hub — Environment Settings (Issue #765)
// =============================================================================
// Schema-driven editor for the runtime-tunable settings exposed by
// GET /admin/settings/schema.  Every field, its help text, its bounds and the
// "restart required" badge come from backend/src/core/settings_registry.py via
// the API — nothing here is hard-coded, so a new setting needs no UI change.
//
// Precedence (enforced on the server): an environment-pinned value wins.  Such
// a field is rendered read-only with a "set by environment" tag instead of
// pretending it can be changed from here.
// =============================================================================

import { useMemo, useState } from "react";
import {
  Alert,
  Button,
  Collapse,
  Input,
  InputNumber,
  Space,
  Spin,
  Switch,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import {
  ReloadOutlined,
  SaveOutlined,
  SyncOutlined,
  WarningOutlined,
} from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  getSettingsSchema,
  updateSettings,
  type SettingField,
} from "../../services/admin";

const { Text } = Typography;

type Draft = string | boolean;

/** Convert a stored value into the shape the input control edits. */
function toDraft(field: SettingField): Draft {
  if (field.type === "bool") return Boolean(field.value);
  if (field.value === null || field.value === undefined) return "";
  return String(field.value);
}

/** Convert an edited draft back into the string the API accepts. */
function fromDraft(field: SettingField, draft: Draft): string {
  if (field.type === "bool") return draft ? "true" : "false";
  return String(draft).trim();
}

function defaultLabel(field: SettingField): string {
  if (field.default === null || field.default === undefined) return "required";
  if (typeof field.default === "boolean") return field.default ? "true" : "false";
  if (field.default === "") return "empty";
  return String(field.default);
}

function FieldControl({
  field,
  draft,
  disabled,
  onChange,
}: {
  field: SettingField;
  draft: Draft;
  disabled: boolean;
  onChange: (value: Draft) => void;
}) {
  if (field.type === "bool") {
    return (
      <Switch
        checked={Boolean(draft)}
        onChange={onChange}
        disabled={disabled}
        aria-label={field.key}
      />
    );
  }

  if (field.type === "int" || field.type === "float") {
    return (
      <InputNumber
        value={draft === "" ? null : Number(draft)}
        min={field.min ?? undefined}
        max={field.max ?? undefined}
        step={field.type === "float" ? 0.05 : 1}
        disabled={disabled}
        aria-label={field.key}
        style={{ width: 200 }}
        onChange={(value) => onChange(value === null ? "" : String(value))}
      />
    );
  }

  return (
    <Input
      value={String(draft)}
      disabled={disabled}
      aria-label={field.key}
      onChange={(event) => onChange(event.target.value)}
      style={{ maxWidth: 420 }}
      placeholder={field.type === "rate_limit" ? "5/minute" : undefined}
    />
  );
}

function FieldRow({
  field,
  draft,
  onChange,
}: {
  field: SettingField;
  draft: Draft;
  onChange: (value: Draft) => void;
}) {
  const pinned = field.source === "env";
  return (
    <div style={{ padding: "10px 0", borderBottom: "1px solid #f0f0f0" }}>
      <Space orientation="vertical" size={4} style={{ width: "100%" }}>
        <Space wrap size={6}>
          <Text strong>{field.label}</Text>
          <Text code style={{ fontSize: 12 }}>
            {field.key}
          </Text>
          {pinned && <Tag color="blue">set by environment</Tag>}
          {field.restart_required && (
            <Tooltip title="Captured when the backend process starts — the new value applies after a restart.">
              <Tag icon={<SyncOutlined />} color="orange">
                restart required
              </Tag>
            </Tooltip>
          )}
          {field.deprecated && <Tag>deprecated</Tag>}
        </Space>
        <Text type="secondary" style={{ fontSize: 13 }}>
          {field.description}
        </Text>
        <Space wrap size={8}>
          <FieldControl
            field={field}
            draft={draft}
            disabled={pinned}
            onChange={onChange}
          />
          <Text type="secondary" style={{ fontSize: 12 }}>
            default: {defaultLabel(field)}
            {field.unit ? ` · ${field.unit}` : ""}
            {field.type !== "bool" && field.min !== null && field.max !== null
              ? ` · range ${field.min}–${field.max}`
              : ""}
          </Text>
        </Space>
      </Space>
    </div>
  );
}

export function EnvironmentSettings() {
  const queryClient = useQueryClient();
  const [edits, setEdits] = useState<Record<string, Draft>>({});

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["admin-settings-schema"],
    queryFn: getSettingsSchema,
    refetchOnWindowFocus: false,
  });

  const mutation = useMutation({
    mutationFn: updateSettings,
    onSuccess: () => {
      setEdits({});
      message.success("Environment settings saved");
      queryClient.invalidateQueries({ queryKey: ["admin-settings-schema"] });
    },
    onError: (err: Error) => {
      message.error(err.message || "Failed to save environment settings");
    },
  });

  const fields = useMemo(() => {
    const map = new Map<string, SettingField>();
    for (const category of data?.categories ?? []) {
      for (const field of category.fields) map.set(field.key, field);
    }
    return map;
  }, [data]);

  if (isLoading) {
    return (
      <div style={{ textAlign: "center", padding: 24 }}>
        <Spin />
      </div>
    );
  }

  if (isError || !data) {
    return (
      <Alert
        type="error"
        showIcon
        message="Could not load the environment settings"
        action={
          <Button size="small" icon={<ReloadOutlined />} onClick={() => refetch()}>
            Retry
          </Button>
        }
      />
    );
  }

  const pendingKeys = Object.keys(edits);
  const handleSave = () => {
    const payload: Record<string, string> = {};
    for (const [key, draft] of Object.entries(edits)) {
      const field = fields.get(key);
      if (field) payload[key] = fromDraft(field, draft);
    }
    mutation.mutate(payload);
  };

  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <Alert
        type="info"
        showIcon
        message="Environment settings"
        description={
          <>
            These are the installation-wide settings read by the backend. A value
            configured in the environment file always wins and is shown read-only
            as <Tag color="blue">set by environment</Tag>. Values saved here apply
            within {data.refresh_seconds} seconds (immediately for a single
            backend process) and every change is written to the audit log.
          </>
        }
      />

      <Collapse
        items={data.categories.map((category) => ({
          key: category.id,
          label: (
            <Space>
              <Text strong>{category.title}</Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {category.fields.length} setting
                {category.fields.length === 1 ? "" : "s"}
              </Text>
            </Space>
          ),
          children: (
            <>
              <Text type="secondary">{category.description}</Text>
              <div style={{ marginTop: 8 }}>
                {category.fields.map((field) => (
                  <FieldRow
                    key={field.key}
                    field={field}
                    draft={edits[field.key] ?? toDraft(field)}
                    onChange={(value) =>
                      setEdits((prev) => ({ ...prev, [field.key]: value }))
                    }
                  />
                ))}
              </div>
            </>
          ),
        }))}
      />

      <Space>
        <Button
          type="primary"
          icon={<SaveOutlined />}
          disabled={pendingKeys.length === 0}
          loading={mutation.isPending}
          onClick={handleSave}
        >
          Save environment settings
        </Button>
        {pendingKeys.length > 0 && (
          <Text type="secondary">
            <WarningOutlined /> {pendingKeys.length} unsaved change
            {pendingKeys.length === 1 ? "" : "s"}
          </Text>
        )}
        {pendingKeys.length > 0 && (
          <Button type="text" onClick={() => setEdits({})}>
            Discard
          </Button>
        )}
      </Space>
    </Space>
  );
}

export default EnvironmentSettings;
