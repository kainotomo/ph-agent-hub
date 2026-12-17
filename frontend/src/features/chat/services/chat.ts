// =============================================================================
// PH Agent Hub — Chat API Service
// =============================================================================
// All chat API calls: session CRUD, send message, get messages,
// edit/delete/regenerate/feedback, tools, memory, uploads, search.
// =============================================================================

import api, { getToken } from "../../../services/api";
import {
  describeHttpError,
  filenameFromContentDisposition,
} from "../../../shared/utils/http";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface TagData {
  id: string;
  name: string;
  color: string | null;
}

export interface FolderData {
  id: string;
  name: string;
  color: string | null;
  sort_order: number;
}

export type SearchScope = "all" | "title" | "content" | "tag";

export interface SessionData {
  id: string;
  tenant_id: string;
  user_id: string;
  title: string;
  is_temporary: boolean;
  is_pinned: boolean;
  is_pending?: boolean;
  /** True when the session hasn't been persisted yet (lazy creation). */
  selected_skill_id: string | null;
  selected_model_id: string | null;
  selected_template_id?: string | null;
  auto_route_enabled?: boolean;
  auto_select_tools?: boolean;
  thinking_enabled?: boolean | null;
  reasoning_effort?: string | null;
  temperature?: number | null;
  cross_session_retrieval_enabled?: boolean | null;
  tags?: TagData[];
  /** Folder this session belongs to (Issue #526). null/undefined = "Unfiled". */
  folder_id?: string | null;
  /** Issue #692 — remote workspace bound to this session. */
  workspace_connection_id?: string | null;
  workspace_name?: string | null;
  /** Issue #711 — the session's workspace access level (ask, read_only,
   * workspace, full), the directory inside the connection root it works in,
   * and the ceiling the connection puts on the level. */
  workspace_access?: string | null;
  workspace_path?: string | null;
  workspace_max_access?: string | null;
  workspace_effective_access?: string | null;
  /** Which search scopes matched this session (title/content/tag). Only
   * populated on results from the session search endpoint. */
  matched_fields?: string[];
  /** Server-authoritative run state (Issue #604). True while an agent run
   * holds a lease for this session; sourced from the backend registry so it
   * is correct after a reload and in other tabs/devices. */
  running?: boolean;
  /** Id of the active run when `running` is true. */
  run_id?: string | null;
  /** Monotonic runtime revision from the backend; a list response older
   * than the one already applied must not change the spinner. */
  runtime_revision?: number;
  created_at: string;
  updated_at: string;
}

export interface MessageData {
  id: string;
  session_id: string;
  sender: "user" | "assistant" | "system";
  content: unknown[] | null;
  model_id: string | null;
  model_name?: string | null;
  model_provider?: string | null;
  tool_calls: unknown[] | null;
  tokens_in: number | null;
  tokens_out: number | null;
  is_deleted: boolean;
  summarized?: boolean;
  created_at: string;
  updated_at: string;
}

/** Light-weight metadata for a content part — returned by list_messages. */
export interface ContentPartSummary {
  type: string;
  chars?: number;
  summary?: string;
  output_chars?: number;
  output_summary?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  id?: string;
  call_id?: string;
  batch_id?: string;
  is_error?: boolean;
}

/** Full body for a single step, fetched on-demand. */
export interface StepDetailResponse {
  index: number;
  type: string;
  full_text?: string;
  full_output?: string;
  name?: string;
  args?: Record<string, unknown>;
  is_error?: boolean;
  call_id?: string;
  batch_id?: string;
}

export interface ToolData {
  id: string;
  tenant_id: string;
  name: string;
  type: string;
  category: string;
  description?: string | null;
  capabilities?: string[];
  config: Record<string, unknown> | null;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface FeedbackData {
  id: string;
  message_id: string;
  user_id: string;
  rating: "up" | "down";
  comment: string | null;
  created_at: string;
}

export interface FileUploadData {
  file_id: string;
  original_filename: string;
  content_type: string;
  size_bytes: number;
  created_at: string;
}

export interface MemoryEntry {
  id: string;
  tenant_id: string;
  user_id: string;
  session_id: string | null;
  key: string;
  value: string;
  source: string;
  created_at: string;
  updated_at: string | null;
}

// ---------------------------------------------------------------------------
// Paginated response envelope
// ---------------------------------------------------------------------------

export interface PaginatedResponse<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

// ---------------------------------------------------------------------------
// Session CRUD
// ---------------------------------------------------------------------------

export function createSession(data: {
  /** Optional client-chosen id; materialises a pending chat under its URL id. */
  id?: string;
  title?: string;
  is_temporary?: boolean;
  is_pinned?: boolean;
  selected_template_id?: string | null;
  selected_skill_id?: string | null;
  selected_model_id?: string | null;
  auto_route_enabled?: boolean;
  auto_select_tools?: boolean;
  thinking_enabled?: boolean | null;
  reasoning_effort?: string | null;
  temperature?: number | null;
  active_tool_ids?: string[] | null;
  /** Issue #687 — per-session account bindings buffered before creation. */
  tool_accounts?: Record<string, string> | null;
  /** Issue #692 — pending workspace selection for a new session. */
  workspace_connection_id?: string | null;
  /** Issue #711 — the session's workspace access level and directory. */
  workspace_access?: string | null;
  workspace_path?: string | null;
  /** Issue #526 — file a newly materialised session into a folder. */
  folder_id?: string | null;
}): Promise<SessionData> {
  return api<SessionData>("/chat/session", {
    method: "POST",
    body: data,
  });
}

export function listSessions(): Promise<SessionData[]> {
  return api<SessionData[]>("/chat/sessions");
}

// ---------------------------------------------------------------------------
// Sidebar server-paged groups (5 sessions per folder)
// ---------------------------------------------------------------------------

export const SIDEBAR_PAGE_SIZE = 5;

export interface SidebarGroupData {
  key: string;
  folder_id: string | null;
  total: number;
  sessions: SessionData[];
}

export interface SidebarSummaryData {
  per_group: number;
  groups: SidebarGroupData[];
}

export interface SidebarGroupPageData extends SidebarGroupData {
  offset: number;
  limit: number;
}

export function getSidebarSummary(
  perGroup: number = SIDEBAR_PAGE_SIZE,
): Promise<SidebarSummaryData> {
  return api<SidebarSummaryData>(
    `/chat/sessions/sidebar?per_group=${perGroup}`,
  );
}

export function getSidebarGroupPage(
  groupKey: string,
  offset: number,
  limit: number = SIDEBAR_PAGE_SIZE,
): Promise<SidebarGroupPageData> {
  // The API calls the synthetic group "unfiled"; the sidebar's internal key
  // is "__unfiled__" (sessionRows.UNFILED_ID). Do not import the component
  // module here — keep this mapping local to avoid a service -> component cycle.
  const group = groupKey === "__unfiled__" ? "unfiled" : groupKey;
  return api<SidebarGroupPageData>(
    `/chat/sessions/sidebar/group?group=${encodeURIComponent(group)}` +
      `&offset=${offset}&limit=${limit}`,
  );
}

export function getSession(id: string): Promise<SessionData> {
  return api<SessionData>(`/chat/session/${id}`);
}

export function updateSession(
  id: string,
  data: {
    title?: string;
    is_pinned?: boolean;
    selected_template_id?: string | null;
    selected_skill_id?: string | null;
    selected_model_id?: string | null;
    auto_route_enabled?: boolean;
    auto_select_tools?: boolean;
    thinking_enabled?: boolean | null;
    reasoning_effort?: string | null;
    temperature?: number | null;
    /** Issue #526 — move the session into a folder, or null for "Unfiled". */
    folder_id?: string | null;
    /** Issue #711 — the session's workspace access level and directory. */
    workspace_access?: string | null;
    workspace_path?: string | null;
  },
): Promise<SessionData> {
  return api<SessionData>(`/chat/session/${id}`, {
    method: "PUT",
    body: data,
  });
}

export function deleteSession(id: string): Promise<void> {
  return api<void>(`/chat/session/${id}`, { method: "DELETE" });
}

export interface BatchDeleteResult {
  deleted: number;
  skipped: Array<{ id: string; reason: string }>;
  errors: string[];
}

export function deleteSessions(ids: string[]): Promise<BatchDeleteResult> {
  return api<BatchDeleteResult>("/chat/sessions/delete", {
    method: "POST",
    body: { ids },
  });
}

export interface BatchMoveResult {
  moved: number;
  skipped: Array<{ id: string; reason: string }>;
}

export function moveSessions(ids: string[], folderId: string | null): Promise<BatchMoveResult> {
  return api<BatchMoveResult>("/chat/sessions/move", {
    method: "POST",
    body: { ids, folder_id: folderId },
  });
}

export function finalizeSession(id: string): Promise<SessionData> {
  return api<SessionData>(`/chat/session/${id}/finalize`, {
    method: "POST",
  });
}

// ---------------------------------------------------------------------------
// Session Context Window (Issue #309)
// ---------------------------------------------------------------------------

export interface SessionContextData {
  tokens_used: number;
  context_length: number | null;
  percentage: number | null;
  system_prompt_tokens: number | null;
  tool_definition_tokens: number | null;
  messages_tokens: number | null;
  /** Where `tokens_used` came from; older backends omit it. */
  source?: "provider" | "estimated" | "none";
}

export function getSessionContext(
  sessionId: string,
): Promise<SessionContextData> {
  return api<SessionContextData>(`/chat/session/${sessionId}/context`);
}

export interface SessionUsageData {
  turns: number;
  /** DSH-compatible model rounds (a parallel tool batch is still one round). */
  steps: number;
  /** Tool batches — the old `steps` value, kept for diagnostics. */
  tool_steps: number;
  /** Issue #595 — individual tool executions (a parallel batch counts as several). */
  tool_calls: number;
  /** Issue #595 — turns that stopped at a step/input-token budget. */
  budget_exceeded_turns: number;
  tokens_in: number;
  tokens_out: number;
  tokens_total: number;
  cached_input_tokens: number;
  uncached_input_tokens: number;
  cache_write_tokens: number;
  cache_hit_percent: number | null;
  llm_time_ms: number;
  tool_time_ms: number;
  /** Per-model-round first-token mean; null for legacy/workflow timing. */
  avg_ttft_ms: number | null;
  /** Decode-only tokens per second; null when no round timing exists. */
  tps: number | null;
  has_timing_data: boolean;
  /** Source of the timing figures, so the UI can avoid comparing definitions. */
  timing_model: "round" | "turn" | "workflow_executor" | "mixed" | "none";
}

export function getSessionUsage(
  sessionId: string,
): Promise<SessionUsageData> {
  return api<SessionUsageData>(`/chat/session/${sessionId}/usage`);
}

// ---------------------------------------------------------------------------
// Summarization (Issue #29)
// ---------------------------------------------------------------------------

export interface SummarizeResponse {
  summary: string;
  summarized_message_count: number;
  tokens_saved: number;
}

export function summarizeSession(
  sessionId: string,
  keepRecentPairs?: number,
): Promise<SummarizeResponse> {
  return api<SummarizeResponse>(`/chat/session/${sessionId}/summarize`, {
    method: "POST",
    body: { keep_recent_pairs: keepRecentPairs ?? 3 },
  });
}

// ---------------------------------------------------------------------------
// Messages
// ---------------------------------------------------------------------------

export interface ListMessagesParams {
  /** Cursor string in ``{created_at_iso}|{message_id}`` format.  Omit for the most recent messages. */
  before?: string;
  /** Number of messages per page (default 50, max 100). */
  limit?: number;
}

export interface PaginatedMessagesResponse {
  items: MessageData[];
  has_more: boolean;
}

/** Build a cursor string from a message for cursor-based pagination. */
export function buildCursor(msg: MessageData): string {
  return `${msg.created_at}|${msg.id}`;
}

export function listMessages(
  sessionId: string,
  params?: ListMessagesParams,
): Promise<PaginatedMessagesResponse> {
  const query = new URLSearchParams();
  if (params?.before) query.set("before", params.before);
  if (params?.limit) query.set("limit", String(params.limit));
  const qs = query.toString();
  return api<PaginatedMessagesResponse>(
    `/chat/session/${sessionId}/messages${qs ? `?${qs}` : ""}`,
  );
}

export function editMessage(
  sessionId: string,
  messageId: string,
  content: string,
): Promise<{ message_id: string; content: string; model_id: string | null }> {
  return api(`/chat/session/${sessionId}/message/${messageId}`, {
    method: "PUT",
    body: { content },
  });
}

export function deleteMessage(
  sessionId: string,
  messageId: string,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/message/${messageId}`, {
    method: "DELETE",
  });
}

export function regenerateMessage(
  sessionId: string,
  messageId: string,
): Promise<{ message_id: string; content: string; model_id: string | null }> {
  return api(`/chat/session/${sessionId}/message/${messageId}/regenerate`, {
    method: "POST",
  });
}

/** Update an assistant message in-place (PATCH — no agent re-run). */
export function updateAssistantMessage(
  sessionId: string,
  messageId: string,
  content: string,
): Promise<MessageData> {
  return api<MessageData>(`/chat/session/${sessionId}/message/${messageId}`, {
    method: "PATCH",
    body: { content },
  });
}

/** Fetch the full body of a single step for lazy rendering (Issue #539). */
export function getMessageStep(
  sessionId: string,
  messageId: string,
  index: number,
): Promise<StepDetailResponse> {
  return api<StepDetailResponse>(
    `/chat/session/${sessionId}/message/${messageId}/step/${index}`,
  );
}

// ---------------------------------------------------------------------------
// Export / Import
// ---------------------------------------------------------------------------

export type ExportFormat = "json" | "txt";

export async function exportSession(
  sessionId: string,
  format: ExportFormat = "json",
): Promise<void> {
  const BASE_URL = import.meta.env.VITE_API_URL || "/api";
  const token = getToken();
  const res = await fetch(
    `${BASE_URL}/chat/session/${sessionId}/export?format=${format}`,
    {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    },
  );
  if (!res.ok) {
    throw new Error(await describeHttpError(res));
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const filename =
    filenameFromContentDisposition(res.headers.get("Content-Disposition")) ??
    `conversation.${format}`;
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

export async function importSession(
  file: File,
): Promise<{ session_id: string; message_count: number }> {
  const BASE_URL = import.meta.env.VITE_API_URL || "/api";
  const token = getToken();

  const formData = new FormData();
  formData.append("file", file);

  const res = await fetch(`${BASE_URL}/chat/import`, {
    method: "POST",
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: formData,
  });

  if (!res.ok) {
    let detail = "Import failed";
    try {
      const err = await res.json();
      detail = err.detail || detail;
    } catch {
      const text = await res.text();
      detail = text || detail;
    }
    throw new Error(detail);
  }

  return res.json();
}

// ---------------------------------------------------------------------------
// Message Feedback
// ---------------------------------------------------------------------------

export function submitFeedback(
  sessionId: string,
  messageId: string,
  rating: "up" | "down",
  comment?: string,
): Promise<FeedbackData> {
  return api<FeedbackData>(
    `/chat/session/${sessionId}/message/${messageId}/feedback`,
    {
      method: "POST",
      body: { rating, comment },
    },
  );
}

// ---------------------------------------------------------------------------
// Cancel Stream
// ---------------------------------------------------------------------------

export function cancelStream(sessionId: string): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/stream`, { method: "DELETE" });
}

// ---------------------------------------------------------------------------
// Session Tools
// ---------------------------------------------------------------------------

export function listSessionTools(sessionId: string): Promise<ToolData[]> {
  return api<ToolData[]>(`/chat/session/${sessionId}/tools`);
}

export function addSessionTool(
  sessionId: string,
  toolId: string,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/tools/${toolId}`, {
    method: "POST",
  });
}

export function removeSessionTool(
  sessionId: string,
  toolId: string,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/tools/${toolId}`, {
    method: "DELETE",
  });
}

export function setToolAlwaysOn(
  toolId: string,
  alwaysOn: boolean,
): Promise<void> {
  return api<void>(`/chat/session/tools/${toolId}/always-on`, {
    method: "PUT",
    body: { always_on: alwaysOn },
  });
}

export function listAlwaysOnTools(): Promise<string[]> {
  return api<string[]>("/chat/session/tools/always-on");
}

// ---------------------------------------------------------------------------
// Per-session account binding (Issue #687)
// ---------------------------------------------------------------------------

export interface SessionToolAccounts {
  assignments: Record<string, string>;
}

/** Return `{tool_id: credential_id}` account bindings for a session. */
export function getSessionToolAccounts(
  sessionId: string,
): Promise<SessionToolAccounts> {
  return api<SessionToolAccounts>(`/chat/session/${sessionId}/tool-accounts`);
}

/** Bind (or with `null` unbind) one connected account to a session's tool. */
export function setSessionToolAccount(
  sessionId: string,
  toolId: string,
  credentialId: string | null,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/tools/${toolId}/account`, {
    method: "PUT",
    body: { credential_id: credentialId },
  });
}

// ---------------------------------------------------------------------------
// Search
// ---------------------------------------------------------------------------

export function searchSessions(
  query: string,
  scope: SearchScope = "all",
): Promise<SessionData[]> {
  return api<SessionData[]>(
    `/chat/sessions/search?q=${encodeURIComponent(query)}&scope=${scope}`,
  );
}

// ---------------------------------------------------------------------------
// File Uploads
// ---------------------------------------------------------------------------

export function uploadFile(
  sessionId: string,
  file: File,
): Promise<FileUploadData> {
  const formData = new FormData();
  formData.append("file", file);
  return api<FileUploadData>(`/chat/session/${sessionId}/upload`, {
    method: "POST",
    body: formData,
  });
}

export function listUploads(sessionId: string): Promise<FileUploadData[]> {
  return api<FileUploadData[]>(`/chat/session/${sessionId}/uploads`);
}

export function getUploadUrl(
  sessionId: string,
  fileId: string,
): Promise<{ url: string }> {
  return api<{ url: string }>(
    `/chat/session/${sessionId}/upload/${fileId}/url`,
  );
}

export function deleteUpload(
  sessionId: string,
  fileId: string,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/upload/${fileId}`, {
    method: "DELETE",
  });
}

export function listMessageUploads(
  sessionId: string,
  messageId: string,
): Promise<FileUploadData[]> {
  return api<FileUploadData[]>(
    `/chat/session/${sessionId}/message/${messageId}/uploads`,
  );
}

// ---------------------------------------------------------------------------
// Memory
// ---------------------------------------------------------------------------

export function listMemory(params?: {
  sessionId?: string;
  page?: number;
  pageSize?: number;
}): Promise<PaginatedResponse<MemoryEntry>> {
  const query = new URLSearchParams();
  if (params?.sessionId) query.set("session_id", params.sessionId);
  if (params?.page) query.set("page", String(params.page));
  if (params?.pageSize) query.set("page_size", String(params.pageSize));
  const qs = query.toString();
  return api<PaginatedResponse<MemoryEntry>>(`/memory${qs ? `?${qs}` : ""}`);
}

export function createMemory(data: {
  key: string;
  value: string;
  session_id?: string;
}): Promise<MemoryEntry> {
  return api<MemoryEntry>("/memory", {
    method: "POST",
    body: data,
  });
}

export function deleteMemory(id: string): Promise<void> {
  return api<void>(`/memory/${id}`, { method: "DELETE" });
}

export function updateMemory(
  id: string,
  data: { key?: string; value?: string },
): Promise<MemoryEntry> {
  return api<MemoryEntry>(`/memory/${id}`, {
    method: "PUT",
    body: data,
  });
}

export interface MemoryExportResponse {
  exported_at: string;
  count: number;
  entries: MemoryEntry[];
}

export function exportMemory(sessionId?: string): Promise<MemoryExportResponse> {
  const query = new URLSearchParams();
  if (sessionId) query.set("session_id", sessionId);
  const qs = query.toString();
  return api<MemoryExportResponse>("/memory/export" + (qs ? "?" + qs : ""));
}

export function clearMemory(): Promise<{ deleted: number }> {
  return api<{ deleted: number }>("/memory", { method: "DELETE" });
}

export function mergeMemory(data: {
  target_id: string;
  source_ids: string[];
}): Promise<MemoryEntry> {
  return api<MemoryEntry>("/memory/merge", { method: "POST", body: data });
}

// ---------------------------------------------------------------------------
// Session Folders (Issue #526)
// ---------------------------------------------------------------------------

export function listFolders(): Promise<FolderData[]> {
  return api<FolderData[]>("/chat/folders");
}

export function createFolder(data: {
  name: string;
  color?: string | null;
}): Promise<FolderData> {
  return api<FolderData>("/chat/folders", {
    method: "POST",
    body: data,
  });
}

export function updateFolder(
  id: string,
  data: { name?: string; color?: string | null; sort_order?: number },
): Promise<FolderData> {
  return api<FolderData>(`/chat/folders/${id}`, {
    method: "PUT",
    body: data,
  });
}

export function deleteFolder(id: string): Promise<void> {
  return api<void>(`/chat/folders/${id}`, {
    method: "DELETE",
  });
}

// ---------------------------------------------------------------------------
// Session Tags
// ---------------------------------------------------------------------------

export function listTenantTags(): Promise<TagData[]> {
  return api<TagData[]>("/chat/session/tags");
}

export function addTagToSession(
  sessionId: string,
  name: string,
): Promise<SessionData> {
  return api<SessionData>(`/chat/session/${sessionId}/tags`, {
    method: "POST",
    body: { name },
  });
}

export function removeTagFromSession(
  sessionId: string,
  tagId: string,
): Promise<void> {
  return api<void>(`/chat/session/${sessionId}/tags/${tagId}`, {
    method: "DELETE",
  });
}

export function listSessionsByTag(tag: string): Promise<SessionData[]> {
  return api<SessionData[]>(
    `/chat/sessions/by-tag?tag=${encodeURIComponent(tag)}`,
  );
}

// ---------------------------------------------------------------------------
// Stream Status & Reconnect — Issue #455
// ---------------------------------------------------------------------------

export interface StreamStatusResponse {
  active: boolean;
  autopilot?: boolean;
  /** True when the autopilot is paused (stream ended but run exists). */
  paused?: boolean;
  /** Current turn number when autopilot is active (1-based). */
  current_turn?: number;
  /** Maximum turns configured for the autopilot run. */
  max_turns?: number;
  /** Backend AutopilotRun state: COMPLETED, FAILED, CANCELLED, PAUSED, etc. */
  run_state?: string | null;
  /** Active run lease id (Issue #604), when `active` is true. */
  run_id?: string | null;
  /** Run kind: "chat", "autopilot", "edit" or "regenerate". */
  run_kind?: string | null;
  /** ISO timestamp when the active run started. */
  run_started_at?: string | null;
}

/**
 * Check whether a background agent is currently running for *sessionId*.
 * Lightweight Redis check, no DB query.
 */
export function getStreamStatus(
  sessionId: string,
): Promise<StreamStatusResponse> {
  return api<StreamStatusResponse>(
    `/chat/session/${sessionId}/stream-status`,
  );
}

/**
 * Durable run state (Issue #608/#609) — the server's terminal record.
 *
 * Used instead of transport closure on mount, on reconnect, on tab focus and
 * after a `stream_resync`: the closing of an SSE response is not evidence
 * that the run completed.
 */
export interface RunStateResponse {
  run_id: string | null;
  session_id?: string;
  /** idle | running | completed | failed | cancelled | lost | unknown */
  state: string;
  started_at?: string | null;
  finished_at?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  message_id?: string | null;
  persisted?: boolean;
  client_attached?: boolean;
  last_event_seq?: number;
  tokens_in?: number;
  tokens_out?: number;
  kind?: string | null;
  /** Composed runtime revision (see `runtime_revision` on sessions). */
  revision?: number;
}

export function getRunState(sessionId: string): Promise<RunStateResponse> {
  return api<RunStateResponse>(
    `/chat/session/${sessionId}/run-state`,
  );
}

/**
 * Reconnect to an already-running agent stream.
 * Returns the raw Response so the caller can open an EventSource.
 * Throws if the session has no active stream.
 */
export async function reconnectStream(
  sessionId: string,
): Promise<Response> {
  const BASE_URL = import.meta.env.VITE_API_URL || "/api";
  const token = getToken();
  const res = await fetch(
    `${BASE_URL}/chat/session/${sessionId}/stream`,
    {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    },
  );
  if (!res.ok) {
    throw new Error(`Reconnect failed with status ${res.status}`);
  }
  return res;
}

/**
 * Pause a running autopilot.
 */
export async function autopilotPause(
  sessionId: string,
): Promise<{ status: string; run_id: string }> {
  return api<{ status: string; run_id: string }>(
    `/chat/session/${sessionId}/autopilot/pause`,
    { method: "POST" },
  );
}

/**
 * Send a steering instruction to a paused autopilot.
 */
export async function autopilotSteer(
  sessionId: string,
  instruction: string,
): Promise<{ status: string; run_id: string }> {
  return api<{ status: string; run_id: string }>(
    `/chat/session/${sessionId}/autopilot/steer`,
    {
      method: "POST",
      body: { instruction },
    },
  );
}

// ---------------------------------------------------------------------------
// Pending Approvals — Issue #694
// ---------------------------------------------------------------------------

export interface PendingApproval {
  request_id: string;
  run_id: string;
  session_id: string;
  tool_name: string;
  remote_tool: string;
  command: string;
  cwd: string | null;
  workspace: {
    id: string;
    name: string;
    host?: string | null;
    root_path?: string | null;
  };
  policy: Array<{ rule: string; match: string }>;
  env_keys: string[];
  created_at: string | null;
  expires_at: string | null;
  // Issue #695 — reviewed file change.  The diff is a bounded preview; the
  // exact content stays on the helper.
  plan_id?: string | null;
  path?: string | null;
  operation?: "create" | "update" | "delete" | string | null;
  diff?: string | null;
  diff_truncated?: boolean;
  additions?: number | null;
  deletions?: number | null;
}

export function getPendingApprovals(
  sessionId: string,
): Promise<{ items: PendingApproval[]; total: number }> {
  return api<{ items: PendingApproval[]; total: number }>(
    `/chat/session/${sessionId}/approvals`,
  );
}

export function decideApproval(
  sessionId: string,
  requestId: string,
  approved: boolean,
): Promise<{ request_id: string; status: string; run_id?: string }> {
  return api<{ request_id: string; status: string; run_id?: string }>(
    `/chat/session/${sessionId}/approvals/${requestId}`,
    { method: "POST", body: { approved } },
  );
}
