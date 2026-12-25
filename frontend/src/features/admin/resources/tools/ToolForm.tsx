// =============================================================================
// PH Agent Hub — Admin ToolForm
// =============================================================================
// Ant Design Create/Edit Modal+Form; dynamic fields per tool type.
// Includes a CodeMirror-based Python editor for the "custom" type.
// =============================================================================

import React from "react";
import {
  Modal,
  Form,
  Input,
  Select,
  Switch,
  message,
  Typography,
  Tag,
} from "antd";
import { useMutation, useQueryClient, useQuery } from "@tanstack/react-query";
import { createTool, updateTool, listTenants, ToolData, TenantData, listA2aServers, A2aServerData } from "../../services/admin";
import { useAuth } from "../../../../providers/AuthProvider";
import { CodeEditor } from "../../../../shared/components/CodeEditor";

const { TextArea } = Input;
const { Text } = Typography;

interface ToolFormProps {
  open: boolean;
  tool: ToolData | null;
  duplicateFrom?: ToolData | null;
  onClose: () => void;
}

const DEFAULT_CODE_TEMPLATE = `async def execute(**kwargs) -> dict:
    """Custom tool logic.

    Args:
        **kwargs: Arguments passed by the LLM based on your function signature.

    Returns:
        A dict with the result.
    """
    # Your code here — use httpx, json, datetime, etc.
    return {"result": "Hello from custom tool!", "input": kwargs}
`;

// Issue #783 — the browser tool's structured config fields.  `mode` selects
// the read-only verb set (the default) or the interactive, session-scoped one.
// `config` is nullable because `ToolData.config` is `Record<string, unknown> | null`.
function browserConfigFields(config?: Record<string, unknown> | null) {
  const cfg = (config || {}) as Record<string, unknown>;
  return {
    browser_mode: (cfg.mode as string) || "read_only",
    browser_allowed_domains: Array.isArray(cfg.allowed_domains)
      ? (cfg.allowed_domains as string[]).join(", ")
      : "",
    browser_max_actions_per_run: cfg.max_actions_per_run ?? 30,
    browser_session_ttl: cfg.session_ttl ?? 300,
    browser_snapshot_max_chars: cfg.snapshot_max_chars ?? 8000,
  };
}

function browserConfigFromForm(data: Record<string, unknown>) {
  const domains =
    typeof data.browser_allowed_domains === "string"
      ? (data.browser_allowed_domains as string)
          .split(",")
          .map((d) => d.trim())
          .filter(Boolean)
      : Array.isArray(data.browser_allowed_domains)
        ? (data.browser_allowed_domains as string[])
        : [];
  const toInt = (value: unknown, fallback: number) => {
    const parsed = parseInt(String(value ?? ""), 10);
    return Number.isFinite(parsed) ? parsed : fallback;
  };
  const config: Record<string, unknown> = {
    mode: (data.browser_mode as string) || "read_only",
  };
  if (domains.length) {
    config.allowed_domains = domains;
  }
  config.max_actions_per_run = toInt(data.browser_max_actions_per_run, 30);
  config.session_ttl = toInt(data.browser_session_ttl, 300);
  config.snapshot_max_chars = toInt(data.browser_snapshot_max_chars, 8000);
  delete data.browser_mode;
  delete data.browser_allowed_domains;
  delete data.browser_max_actions_per_run;
  delete data.browser_session_ttl;
  delete data.browser_snapshot_max_chars;
  return config;
}

export function ToolForm({ open, tool, duplicateFrom, onClose }: ToolFormProps) {
  const [form] = Form.useForm();
  const queryClient = useQueryClient();
  const isEdit = !!tool && !duplicateFrom;
  const [toolType, setToolType] = React.useState(tool?.type ?? duplicateFrom?.type ?? "custom");
  const { user } = useAuth();
  const isAdmin = user?.role === "admin";

  const { data: tenants } = useQuery({
    queryKey: ["admin-tenants"],
    queryFn: () => listTenants(),
    select: (data) => data?.items || [],
    enabled: open && isAdmin,
  });

  const { data: a2aServers } = useQuery({
    queryKey: ["admin-a2a-servers-tool-form"],
    queryFn: () => listA2aServers({ page_size: 100 }),
    select: (data) => data?.items || [],
    enabled: open,
  });

  React.useEffect(() => {
    if (open) {
      if (duplicateFrom) {
        const fields: Record<string, unknown> = {
          tenant_id: duplicateFrom.tenant_id,
          name: duplicateFrom.name,
          type: duplicateFrom.type,
          enabled: duplicateFrom.enabled,
          is_public: duplicateFrom.is_public,
        };
        if (duplicateFrom.type === "a2a" && duplicateFrom.config) {
          fields.a2a_server_id = duplicateFrom.config.a2a_server_id || "";
          fields.skill_id = duplicateFrom.config.skill_id || "";
          fields.skill_name = duplicateFrom.config.skill_name || "";
          fields.skill_description = duplicateFrom.config.skill_description || "";
          fields.input_modes = duplicateFrom.config.input_modes || [];
          fields.output_modes = duplicateFrom.config.output_modes || [];
          fields.examples = Array.isArray(duplicateFrom.config.examples)
            ? duplicateFrom.config.examples.join("\n")
            : "";
          fields.tags = Array.isArray(duplicateFrom.config.tags)
            ? duplicateFrom.config.tags.join(", ")
            : "";
        }
        if (duplicateFrom.type === "erpnext" && duplicateFrom.config) {
          fields.erpnext_base_url = duplicateFrom.config.base_url || "";
          fields.erpnext_api_key = duplicateFrom.config.api_key || "";
          fields.erpnext_api_secret = duplicateFrom.config.api_secret || "";
        }
        if (duplicateFrom.type === "sql_query" && duplicateFrom.config) {
          fields.sql_connection_string = duplicateFrom.config.connection_string || "";
          fields.sql_row_limit = duplicateFrom.config.row_limit || 1000;
        }
        if (duplicateFrom.type === "document_generation" && duplicateFrom.config) {
          fields.doc_company_logo_url = duplicateFrom.config.company_logo_url || "";
        }
        // Issue #783 — the browser tool's structured config fields.
        if (duplicateFrom.type === "browser") {
          Object.assign(fields, browserConfigFields(duplicateFrom.config));
        }
        if (duplicateFrom.type === "custom") {
          fields.code = duplicateFrom.code || "";
        }
        // Subagents keep their persona in config too (Issue #574).
        if (
          duplicateFrom.type === "custom" ||
          duplicateFrom.type === "subagent"
        ) {
          fields.config_json = duplicateFrom.config
            ? JSON.stringify(duplicateFrom.config, null, 2)
            : "";
        }
        form.setFieldsValue(fields);
        setToolType(duplicateFrom.type);
      } else if (tool) {
        const fields: Record<string, unknown> = {
          tenant_id: tool.tenant_id,
          name: tool.name,
          type: tool.type,
          enabled: tool.enabled,
          is_public: tool.is_public,
        };
        // Populate A2A fields from config
        if (tool.type === "a2a" && tool.config) {
          fields.a2a_server_id = tool.config.a2a_server_id || "";
          fields.skill_id = tool.config.skill_id || "";
          fields.skill_name = tool.config.skill_name || "";
          fields.skill_description = tool.config.skill_description || "";
          fields.input_modes = tool.config.input_modes || [];
          fields.output_modes = tool.config.output_modes || [];
          fields.examples = Array.isArray(tool.config.examples)
            ? tool.config.examples.join("\n")
            : "";
          fields.tags = Array.isArray(tool.config.tags)
            ? tool.config.tags.join(", ")
            : "";
        }
        // Populate structured ERPNext fields from config
        if (tool.type === "erpnext" && tool.config) {
          fields.erpnext_base_url = tool.config.base_url || "";
          fields.erpnext_api_key = tool.config.api_key || "";
          fields.erpnext_api_secret = tool.config.api_secret || "";
        }
        // Populate sql_query fields from config
        if (tool.type === "sql_query" && tool.config) {
          fields.sql_connection_string = tool.config.connection_string || "";
          fields.sql_row_limit = tool.config.row_limit || 1000;
        }
        // Populate document_generation fields from config
        if (tool.type === "document_generation" && tool.config) {
          fields.doc_company_logo_url = tool.config.company_logo_url || "";
        }
        // Issue #783 — populate the browser tool's structured fields.
        if (tool.type === "browser") {
          Object.assign(fields, browserConfigFields(tool.config));
        }
        // Populate config_json and code for custom type
        if (tool.type === "custom") {
          fields.code = tool.code || "";
        }
        // Subagents keep their persona in config too (Issue #574).
        if (tool.type === "custom" || tool.type === "subagent") {
          fields.config_json = tool.config
            ? JSON.stringify(tool.config, null, 2)
            : "";
        }
        form.setFieldsValue(fields);
        setToolType(tool.type);
      } else {
        form.resetFields();
        form.setFieldsValue({
          type: "custom",
          enabled: true,
          is_public: false,
          code: DEFAULT_CODE_TEMPLATE,
        });
        setToolType("custom");
      }
    }
  }, [open, tool, duplicateFrom, form]);

  const createMutation = useMutation({
    mutationFn: (data: Record<string, unknown>) => {
      // Assemble config from structured fields for erpnext
      if (data.type === "erpnext") {
        data.config = {
          base_url: data.erpnext_base_url || "",
          api_key: data.erpnext_api_key || "",
          api_secret: data.erpnext_api_secret || "",
        };
        delete data.erpnext_base_url;
        delete data.erpnext_api_key;
        delete data.erpnext_api_secret;
      } else if (data.type === "sql_query") {
        data.config = {
          connection_string: data.sql_connection_string || "",
          row_limit: data.sql_row_limit ? parseInt(data.sql_row_limit as string, 10) : 1000,
        };
        delete data.sql_connection_string;
        delete data.sql_row_limit;
      } else if (data.type === "document_generation") {
        data.config = {
          company_logo_url: data.doc_company_logo_url || "",
        };
        delete data.doc_company_logo_url;
      } else if (data.type === "browser") {
        // Issue #783 — the browser tool's config (mode + caps).
        data.config = browserConfigFromForm(data);
      } else if (data.type === "a2a") {
        data.config = {
          a2a_server_id: data.a2a_server_id || "",
          skill_id: data.skill_id || "",
          skill_name: data.skill_name || "",
          skill_description: data.skill_description || "",
          input_modes: data.input_modes || [],
          output_modes: data.output_modes || [],
          examples: typeof data.examples === "string"
            ? data.examples.split("\n").filter(Boolean)
            : [],
          tags: typeof data.tags === "string"
            ? data.tags.split(",").map((t: string) => t.trim()).filter(Boolean)
            : [],
        };
        delete data.a2a_server_id;
        delete data.skill_id;
        delete data.skill_name;
        delete data.skill_description;
        delete data.input_modes;
        delete data.output_modes;
        delete data.examples;
        delete data.tags;
      } else if (typeof data.config_json === "string" && data.config_json.trim()) {
        try {
          data.config = JSON.parse(data.config_json as string);
        } catch {
          message.error("Invalid JSON in config");
          throw new Error("Invalid JSON");
        }
      }
      delete data.config_json;
      return createTool(data as unknown as Partial<ToolData>);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-tools"] });
      message.success("Tool created");
      onClose();
    },
    onError: (error: Error) => {
      message.error(error.message || "Failed to create tool");
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({
      id,
      data,
    }: {
      id: string;
      data: Record<string, unknown>;
    }) => {
      // Assemble config from structured fields for erpnext
      if (data.type === "erpnext") {
        data.config = {
          base_url: data.erpnext_base_url || "",
          api_key: data.erpnext_api_key || "",
          api_secret: data.erpnext_api_secret || "",
        };
        delete data.erpnext_base_url;
        delete data.erpnext_api_key;
        delete data.erpnext_api_secret;
      } else if (data.type === "sql_query") {
        data.config = {
          connection_string: data.sql_connection_string || "",
          row_limit: data.sql_row_limit ? parseInt(data.sql_row_limit as string, 10) : 1000,
        };
        delete data.sql_connection_string;
        delete data.sql_row_limit;
      } else if (data.type === "document_generation") {
        data.config = {
          company_logo_url: data.doc_company_logo_url || "",
        };
        delete data.doc_company_logo_url;
      } else if (data.type === "browser") {
        // Issue #783 — the browser tool's config (mode + caps).
        data.config = browserConfigFromForm(data);
      } else if (data.type === "a2a") {
        data.config = {
          a2a_server_id: data.a2a_server_id || "",
          skill_id: data.skill_id || "",
          skill_name: data.skill_name || "",
          skill_description: data.skill_description || "",
          input_modes: data.input_modes || [],
          output_modes: data.output_modes || [],
          examples: typeof data.examples === "string"
            ? data.examples.split("\n").filter(Boolean)
            : [],
          tags: typeof data.tags === "string"
            ? data.tags.split(",").map((t: string) => t.trim()).filter(Boolean)
            : [],
        };
        delete data.a2a_server_id;
        delete data.skill_id;
        delete data.skill_name;
        delete data.skill_description;
        delete data.input_modes;
        delete data.output_modes;
        delete data.examples;
        delete data.tags;
      } else if (typeof data.config_json === "string" && data.config_json.trim()) {
        try {
          data.config = JSON.parse(data.config_json as string);
        } catch {
          message.error("Invalid JSON in config");
          throw new Error("Invalid JSON");
        }
      }
      delete data.config_json;
      return updateTool(id, data as unknown as Partial<ToolData>);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin-tools"] });
      message.success("Tool updated");
      onClose();
    },
    onError: (error: Error) => {
      message.error(error.message || "Failed to update tool");
    },
  });

  return (
    <Modal
      title={duplicateFrom ? "Duplicate Tool" : isEdit ? "Edit Tool" : "Create Tool"}
      open={open}
      onOk={async () => {
        const values = await form.validateFields();
        if (isEdit) {
          await updateMutation.mutateAsync({
            id: tool!.id,
            data: values,
          });
        } else {
          await createMutation.mutateAsync(values);
        }
      }}
      onCancel={onClose}
      confirmLoading={createMutation.isPending || updateMutation.isPending}
      width={720}
    >
      <Form form={form} layout="vertical">
        {isAdmin && (
          <Form.Item
            name="tenant_id"
            label="Tenant"
            extra="Leave empty to create in your own tenant"
          >
            <Select
              allowClear
              placeholder="Select tenant (optional)"
              options={(tenants || []).map((t: TenantData) => ({
                label: t.name,
                value: t.id,
              }))}
            />
          </Form.Item>
        )}
        <Form.Item name="name" label="Name" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        {tool && tool.capabilities && tool.capabilities.length > 0 && (
          <Form.Item label="Capabilities (auto-derived)">
            <div style={{ marginTop: 4 }}>
              {tool.capabilities.map((cap, i) => (
                <Tag key={i} color="blue" style={{ margin: "2px 4px 2px 0" }}>
                  {cap}
                </Tag>
              ))}
            </div>
          </Form.Item>
        )}
        <Form.Item
          name="type"
          label="Type"
          rules={[{ required: true }]}
        >
          <Select
            options={[
              { label: "Browser", value: "browser" },
              { label: "Calculator", value: "calculator" },
              { label: "Calendar", value: "calendar" },
              { label: "Code Interpreter", value: "code_interpreter" },
              { label: "Currency Exchange", value: "currency_exchange" },
              { label: "Custom", value: "custom" },
              { label: "Datetime", value: "datetime" },
              { label: "Document Generation", value: "document_generation" },
              { label: "Email", value: "email" },
              { label: "ERPNext", value: "erpnext" },
              { label: "ETF Data", value: "etf_data" },
              { label: "Fetch URL", value: "fetch_url" },
              { label: "GitHub", value: "github" },
              { label: "Image Generation", value: "image_generation" },
              { label: "Market Overview", value: "market_overview" },
              { label: "Membrane", value: "membrane" },
              { label: "PDF Extractor", value: "pdf_extractor" },
              { label: "Portfolio", value: "portfolio" },
              { label: "RAG Search", value: "rag_search" },
              { label: "RSS Feed", value: "rss_feed" },
              { label: "SEC Filings", value: "sec_filings" },
              { label: "Slack", value: "slack" },
              { label: "SQL Query", value: "sql_query" },
              { label: "Stock Data", value: "stock_data" },
              { label: "Stock Screener", value: "stock_screener" },
              { label: "Subagent", value: "subagent" },
              { label: "Tasks", value: "tasks" },
              { label: "Weather", value: "weather" },
              { label: "Web Search", value: "web_search" },
              { label: "Wikipedia", value: "wikipedia" },
              { label: "A2A (Remote Agent)", value: "a2a" },
            ]}
            onChange={(value) => {
              setToolType(value);
              // Issue #635 — subagent personas are usable out of the box:
              // default a new persona to Public.  Editing/duplicating keeps
              // the stored value; the switch can always be turned off.
              if (!isEdit && !duplicateFrom && value === "subagent") {
                form.setFieldValue("is_public", true);
              }
              // Issue #783 — a new browser tool starts in read_only mode.
              if (!isEdit && !duplicateFrom && value === "browser") {
                form.setFieldsValue(browserConfigFields());
              }
            }}
          />
        </Form.Item>

        {/* A2A-specific structured fields */}
        {toolType === "a2a" && (
          <>
            <Form.Item
              name="a2a_server_id"
              label="A2A Server"
              rules={[{ required: true, message: "A2A server is required" }]}
            >
              <Select
                placeholder="Select an A2A server"
                options={(a2aServers || []).map((s: A2aServerData) => ({
                  label: s.name,
                  value: s.id,
                }))}
              />
            </Form.Item>
            <Form.Item name="skill_id" label="Skill ID">
              <Input placeholder="Remote skill identifier" />
            </Form.Item>
            <Form.Item name="skill_name" label="Skill Name">
              <Input placeholder="Human-readable skill name" />
            </Form.Item>
            <Form.Item name="skill_description" label="Skill Description">
              <TextArea rows={2} placeholder="Describe what this remote skill does" />
            </Form.Item>
            <Form.Item name="input_modes" label="Input Modes">
              <Select
                mode="multiple"
                placeholder="Select input modes"
                options={[
                  { label: "Text", value: "text/plain" },
                  { label: "JSON", value: "application/json" },
                ]}
              />
            </Form.Item>
            <Form.Item name="output_modes" label="Output Modes">
              <Select
                mode="multiple"
                placeholder="Select output modes"
                options={[
                  { label: "Text", value: "text/plain" },
                  { label: "JSON", value: "application/json" },
                ]}
              />
            </Form.Item>
            <Form.Item name="examples" label="Examples (one per line)">
              <TextArea rows={3} placeholder="Example 1&#10;Example 2" />
            </Form.Item>
            <Form.Item name="tags" label="Tags (comma-separated)">
              <Input placeholder="json, analysis, reporting" />
            </Form.Item>
          </>
        )}

        {/* ERPNext-specific structured fields */}
        {toolType === "erpnext" && (
          <>
            <Form.Item
              name="erpnext_base_url"
              label="Base URL"
              rules={[{ required: true, message: "ERPNext site URL is required" }]}
            >
              <Input placeholder="https://erp.example.com" />
            </Form.Item>
            <Form.Item
              name="erpnext_api_key"
              label="API Key"
              rules={[{ required: true, message: "API Key is required" }]}
            >
              <Input placeholder="Your ERPNext API key" />
            </Form.Item>
            <Form.Item
              name="erpnext_api_secret"
              label="API Secret"
              rules={[{ required: true, message: "API Secret is required" }]}
            >
              <Input.Password placeholder="Your ERPNext API secret" />
            </Form.Item>
          </>
        )}

        {/* SQL Query-specific structured fields */}
        {toolType === "sql_query" && (
          <>
            <Form.Item
              name="sql_connection_string"
              label="Connection String"
              rules={[{ required: true, message: "Database connection string is required" }]}
              extra="Supports postgresql://, mysql://, or mariadb:// schemes"
            >
              <Input placeholder="mysql://user:pass@host:3306/dbname" />
            </Form.Item>
            <Form.Item
              name="sql_row_limit"
              label="Row Limit"
              extra="Maximum number of rows returned per query (default 1000)"
            >
              <Input type="number" placeholder="1000" />
            </Form.Item>
          </>
        )}

        {/* Browser-specific structured fields (Issue #783) */}
        {toolType === "browser" && (
          <>
            <Form.Item
              name="browser_mode"
              label="Mode"
              extra="read_only exposes the three original verbs (screenshot, extract text, extract table). interactive adds the session-scoped verbs (navigate, snapshot, click, type, …) and requires the browser worker."
            >
              <Select
                options={[
                  { label: "Read only (default)", value: "read_only" },
                  { label: "Interactive", value: "interactive" },
                ]}
              />
            </Form.Item>
            <Form.Item
              name="browser_allowed_domains"
              label="Allowed domains"
              extra="Comma-separated host suffixes the interactive verbs may navigate to (e.g. example.com, docs.example.com). Empty allows any public host; internal/private addresses are always blocked."
            >
              <Input placeholder="example.com, docs.example.com" />
            </Form.Item>
            <Form.Item
              name="browser_max_actions_per_run"
              label="Max actions per run"
              extra="Interactive browser actions one run may spend before the agent is told to stop (default 30)."
            >
              <Input type="number" placeholder="30" />
            </Form.Item>
            <Form.Item
              name="browser_session_ttl"
              label="Session idle TTL (seconds)"
              extra="How long an idle interactive browser session is kept before it is closed (default 300)."
            >
              <Input type="number" placeholder="300" />
            </Form.Item>
            <Form.Item
              name="browser_snapshot_max_chars"
              label="Snapshot max characters"
              extra="Cap on the text one page snapshot may return (default 8000)."
            >
              <Input type="number" placeholder="8000" />
            </Form.Item>
          </>
        )}

        {/* Document Generation-specific structured fields */}
        {toolType === "document_generation" && (
          <>
            <Form.Item
              name="doc_company_logo_url"
              label="Company Logo URL"
              extra="Optional URL to a logo image for PDF headers"
            >
              <Input placeholder="https://example.com/logo.png" />
            </Form.Item>
          </>
        )}

        {/* Generic config JSON for tools without structured fields */}
        {!["erpnext", "sql_query", "document_generation", "custom", "a2a", "browser"].includes(toolType) && (
          <Form.Item
            name="config_json"
            label="Configuration (JSON)"
            extra={
              toolType === "subagent"
                ? "Required: instructions (the sub-agent's system prompt) and model_role (@reasoning, @general or @fast). Optional: tool_deny (list of tool names to withhold), temperature, timeout_s, max_steps (tool-round cap, 1-500), workspace_grant (inherit | off | write | full; default inherit = the same workspace access as the chat session, capped by its level; off/write/full restrict the sub-agent regardless of the session, and full lets it write and run shell commands without per-change approval)."
                : "Optional JSON configuration for this tool (e.g., API keys, endpoints, options)"
            }
          >
            <TextArea
              rows={6}
              placeholder={
                toolType === "subagent"
                  ? '{\n  "instructions": "You research topics and return a concise, source-cited summary.",\n  "model_role": "@general"\n}'
                  : '{"api_key": "...", "provider": "openai"}'
              }
            />
          </Form.Item>
        )}

        {/* Custom type: code editor + config JSON */}
        {toolType === "custom" && (
          <>
            <Form.Item
              name="code"
              label="Python Code"
              rules={[{ required: true, message: "Code is required for custom tools" }]}
              extra={
                <Text type="secondary">
                  Define an <Text code>async def execute(**kwargs) -&gt; dict</Text> function.
                  Available modules: httpx, json, datetime, re, math, hashlib, base64, uuid,
                  urllib.parse, asyncio, collections, itertools, textwrap, html, csv, io,
                  typing, enum, random, statistics.
                </Text>
              }
              getValueFromEvent={(val: string) => val}
            >
              <CodeEditor height="300px" />
            </Form.Item>
            <Form.Item name="config_json" label="Config (JSON)">
              <TextArea
                rows={4}
                placeholder='{"key": "value"}'
              />
            </Form.Item>
          </>
        )}

        <Form.Item name="enabled" label="Enabled" valuePropName="checked">
          <Switch />
        </Form.Item>
        <Form.Item
          name="is_public"
          label="Public"
          valuePropName="checked"
          tooltip="When enabled, all tenant users can use this tool regardless of group membership"
          extra={
            toolType === "subagent"
              ? "Subagents default to Public so users can activate them. Turn this off and assign the tool to a group to restrict access."
              : undefined
          }
        >
          <Switch />
        </Form.Item>
      </Form>
    </Modal>
  );
}

export default ToolForm;
