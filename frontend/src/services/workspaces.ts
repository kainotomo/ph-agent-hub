// =============================================================================
// PH Agent Hub — Remote Workspace API Service (Issue #692)
// =============================================================================
// CRUD for workspace connections, per-user SSH keys, connection tests and the
// single session binding.  The API never returns private key material; this
// module only models the public fields the UI needs.
// =============================================================================

import api from "./api";

export interface WorkspaceConnectionData {
  id: string;
  tenant_id: string;
  owner_user_id: string | null;
  name: string;
  host: string;
  port: number;
  ssh_user: string;
  root_path: string;
  host_key_fingerprint: string | null;
  enabled: boolean;
  review_mode?: "off" | "destructive" | "always";
  /** Issue #711 — the ceiling this connection puts on a session's access. */
  max_session_access?: "read_only" | "workspace" | "full";
  shared: boolean;
  can_manage: boolean;
  has_credential: boolean;
  credential_fingerprint: string | null;
  /** Issue #770 — whether this caller's key opted in to the trusted
   * agent shell (network egress + ~/.ssh readable at full access). */
  credential_trusted_agent_shell?: boolean;
  last_used_at: string | null;
  last_error: string | null;
  // Issue #697 — state of the auto-installed remote helper.
  helper_version: string | null;
  helper_protocol: string | null;
  helper_sha256: string | null;
  helper_installed_at: string | null;
  helper_checked_at: string | null;
  /**
   * Issue #732 — the helper build this hub expects.  A connection whose
   * recorded helper differs is stale even when `last_error` is empty (the
   * helper check is advisory, so a missing or old helper is not an error).
   */
  helper_expected_version?: string | null;
  helper_expected_protocol?: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkspaceConnectionList {
  items: WorkspaceConnectionData[];
  total: number;
}

export interface CreateWorkspaceRequest {
  name: string;
  host: string;
  port?: number;
  ssh_user: string;
  root_path: string;
  host_key_fingerprint?: string | null;
  review_mode?: "off" | "destructive" | "always";
  max_session_access?: "read_only" | "workspace" | "full";
  shared?: boolean;
}

export type UpdateWorkspaceRequest = Partial<
  Pick<
    CreateWorkspaceRequest,
    | "name"
    | "host"
    | "port"
    | "ssh_user"
    | "root_path"
    | "host_key_fingerprint"
    | "review_mode"
    | "max_session_access"
  >
>;

export interface SetWorkspaceCredentialRequest {
  private_key?: string | null;
  passphrase?: string | null;
  generate?: boolean;
}

export interface WorkspaceCredentialData {
  key_type: string;
  fingerprint: string;
  public_key: string;
  has_passphrase: boolean;
  /** Issue #770 — trusted agent shell opt-in for this key. */
  trusted_agent_shell?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface WorkspaceTestResult {
  ok: boolean;
  code: string | null;
  message: string;
  checks: Record<string, boolean>;
  observed_fingerprint: string | null;
  pinned_fingerprint: string | null;
  helper_present: boolean;
  helper_version: string | null;
  // Issue #697 — result of the automatic helper install/update.
  helper_action: string | null;
  helper_error: string | null;
  warnings: string[];
}

// ---------------------------------------------------------------------------
// Connections
// ---------------------------------------------------------------------------

export function listWorkspaces(): Promise<WorkspaceConnectionList> {
  return api<WorkspaceConnectionList>("/workspace/connections");
}

export function getWorkspace(id: string): Promise<WorkspaceConnectionData> {
  return api<WorkspaceConnectionData>(
    `/workspace/connections/${encodeURIComponent(id)}`,
  );
}

export function createWorkspace(
  data: CreateWorkspaceRequest,
): Promise<WorkspaceConnectionData> {
  return api<WorkspaceConnectionData>("/workspace/connections", {
    method: "POST",
    body: data,
  });
}

export function updateWorkspace(
  id: string,
  data: UpdateWorkspaceRequest,
): Promise<WorkspaceConnectionData> {
  return api<WorkspaceConnectionData>(
    `/workspace/connections/${encodeURIComponent(id)}`,
    { method: "PATCH", body: data },
  );
}

export function deleteWorkspace(id: string): Promise<void> {
  return api<void>(`/workspace/connections/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
}

export function enableWorkspace(id: string): Promise<WorkspaceConnectionData> {
  return api<WorkspaceConnectionData>(
    `/workspace/connections/${encodeURIComponent(id)}/enable`,
    { method: "POST" },
  );
}

export function disableWorkspace(id: string): Promise<WorkspaceConnectionData> {
  return api<WorkspaceConnectionData>(
    `/workspace/connections/${encodeURIComponent(id)}/disable`,
    { method: "POST" },
  );
}

export function testWorkspace(
  id: string,
  trustNewHostKey = false,
): Promise<WorkspaceTestResult> {
  return api<WorkspaceTestResult>(
    `/workspace/connections/${encodeURIComponent(id)}/test`,
    {
      method: "POST",
      body: { trust_new_host_key: trustNewHostKey },
    },
  );
}

// ---------------------------------------------------------------------------
// Folder browsing (Issue #720)
// ---------------------------------------------------------------------------

export interface WorkspaceFolderEntry {
  name: string;
  /** Path relative to the connection root. */
  path: string;
  hidden: boolean;
  is_symlink: boolean;
  /** Symlinks are listed but never selectable. */
  selectable: boolean;
}

export interface WorkspaceFolderListing {
  ok: boolean;
  code: string | null;
  message: string;
  connection_id: string;
  root_path: string;
  /** Normalised relative path; "" is the connection root itself. */
  path: string;
  absolute_path: string;
  parent: string | null;
  is_repo: boolean;
  file_count: number;
  truncated: boolean;
  entries: WorkspaceFolderEntry[];
}

export function listWorkspaceFolders(
  id: string,
  path = "",
  refresh = false,
): Promise<WorkspaceFolderListing> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  if (refresh) params.set("refresh", "true");
  const query = params.toString();
  return api<WorkspaceFolderListing>(
    `/workspace/connections/${encodeURIComponent(id)}/folders${
      query ? `?${query}` : ""
    }`,
  );
}

// ---------------------------------------------------------------------------
// Session workspace files (Issue #733)
// ---------------------------------------------------------------------------

/** Server-side kind of one entry inside a session workspace. */
export type SessionFileKind = "file" | "directory" | "other";

export interface SessionFileEntry {
  name: string;
  type: SessionFileKind;
  /** Bytes for a regular file, `null` otherwise. */
  size: number | null;
}

export interface SessionFileListing {
  /** Relative to the session workspace root; `""` is the root itself. */
  path: string;
  absolute_path: string;
  entries: SessionFileEntry[];
  truncated: boolean;
}

export interface SessionFileStat {
  path: string;
  absolute_path: string;
  kind: SessionFileKind;
  size: number | null;
  /** Opaque equality token (mtime + size). */
  version: string;
}

export interface SessionFileTextPage {
  path: string;
  /** 1-based, echoed. */
  offset: number;
  text: string;
  lines: number;
  eof: boolean;
  version: string;
  total_lines: number;
  size: number;
}

/** One entry matched by a workspace search (Issue #735). */
export interface SessionFileSearchMatch {
  /** Workspace-relative path, never a URL or an absolute path. */
  path: string;
  type: "file" | "directory";
}

/** The flat search answer; ancestor directories are derived client-side. */
export interface SessionFileSearchResult {
  matches: SessionFileSearchMatch[];
  /** More matched than the server's result cap. */
  truncated: boolean;
  /** The walk hit its entry cap, timed out or could not read a directory. */
  incomplete: boolean;
  /** The result cap the server applied (echoed for the truncation line). */
  limit: number;
}

export interface SessionFileSearchOptions {
  /** Query text; the server trims it and refuses a blank one. */
  query: string;
  /** Whether dotfiles / hidden directories may match. */
  includeHidden?: boolean;
  /** Whether ignore files (`.gitignore`, etc.) are honoured. */
  respectGitignore?: boolean;
  /** Enabled exclusion rules, newest first, sent as repeated `exclude`. */
  exclude?: readonly string[];
  /** Lets a newer query / unmount abort the request. */
  signal?: AbortSignal;
}

function sessionFilesPath(sessionId: string, suffix = ""): string {
  return `/workspace/sessions/${encodeURIComponent(sessionId)}/files${suffix}`;
}

function withQuery(path: string, params: URLSearchParams): string {
  const query = params.toString();
  return query ? `${path}?${query}` : path;
}

/** List one directory level.  `path` is relative to the session root. */
export function listSessionFiles(
  sessionId: string,
  path = "",
  includeHidden = false,
): Promise<SessionFileListing> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  if (includeHidden) params.set("include_hidden", "true");
  return api<SessionFileListing>(
    withQuery(sessionFilesPath(sessionId), params),
  );
}

/** Metadata for one path inside the session workspace root. */
export function statSessionFile(
  sessionId: string,
  path = "",
): Promise<SessionFileStat> {
  const params = new URLSearchParams();
  if (path) params.set("path", path);
  return api<SessionFileStat>(
    withQuery(sessionFilesPath(sessionId, "/stat"), params),
  );
}

/** One page of lines of a UTF-8 text file (`offset` is 1-based). */
export function readSessionFile(
  sessionId: string,
  path: string,
  offset = 1,
  limit?: number,
): Promise<SessionFileTextPage> {
  const params = new URLSearchParams();
  params.set("path", path);
  params.set("offset", String(offset));
  if (limit !== undefined) params.set("limit", String(limit));
  return api<SessionFileTextPage>(
    withQuery(sessionFilesPath(sessionId, "/read"), params),
  );
}

/**
 * The complete bytes of one file.  The server sends the file's content type,
 * which the browser keeps on the returned `Blob.type`.
 */
export function readSessionFileBytes(
  sessionId: string,
  path: string,
): Promise<Blob> {
  const params = new URLSearchParams();
  params.set("path", path);
  return api<Blob>(
    withQuery(sessionFilesPath(sessionId, "/bytes"), params),
    { responseType: "blob" },
  );
}

/**
 * Search the session workspace by entry name or workspace-relative path.
 * A query containing `/` matches paths; otherwise it matches entry names.
 */
export function searchSessionFiles(
  sessionId: string,
  options: SessionFileSearchOptions,
): Promise<SessionFileSearchResult> {
  const params = new URLSearchParams();
  params.set("q", options.query);
  params.set("include_hidden", options.includeHidden ? "true" : "false");
  params.set(
    "respect_gitignore",
    options.respectGitignore === false ? "false" : "true",
  );
  for (const rule of options.exclude ?? []) params.append("exclude", rule);
  return api<SessionFileSearchResult>(
    withQuery(sessionFilesPath(sessionId, "/search"), params),
    options.signal ? { signal: options.signal } : undefined,
  );
}

// ---------------------------------------------------------------------------
// Per-user SSH keys
// ---------------------------------------------------------------------------

export function getWorkspaceCredential(
  id: string,
): Promise<WorkspaceCredentialData> {
  return api<WorkspaceCredentialData>(
    `/workspace/connections/${encodeURIComponent(id)}/credential`,
  );
}

export function setWorkspaceCredential(
  id: string,
  data: SetWorkspaceCredentialRequest,
): Promise<WorkspaceCredentialData> {
  return api<WorkspaceCredentialData>(
    `/workspace/connections/${encodeURIComponent(id)}/credential`,
    { method: "PUT", body: data },
  );
}

/**
 * Issue #770 — turn the trusted agent shell on or off for the caller's
 * own key.  Only the key owner can change it; default is off.
 */
export function setWorkspaceTrustedShell(
  id: string,
  trustedAgentShell: boolean,
): Promise<WorkspaceCredentialData> {
  return api<WorkspaceCredentialData>(
    `/workspace/connections/${encodeURIComponent(id)}/credential/trusted-shell`,
    { method: "PATCH", body: { trusted_agent_shell: trustedAgentShell } },
  );
}

export function deleteWorkspaceCredential(id: string): Promise<void> {
  return api<void>(
    `/workspace/connections/${encodeURIComponent(id)}/credential`,
    { method: "DELETE" },
  );
}

// ---------------------------------------------------------------------------
// Session binding (chat router)
// ---------------------------------------------------------------------------

export interface SessionWorkspaceBinding {
  workspace_connection_id: string | null;
  workspace_name: string | null;
  // Issue #711 — the session's access level, folder and ceiling.
  workspace_path?: string | null;
  workspace_access?: "ask" | "read_only" | "workspace" | "full";
  workspace_effective_access?: "ask" | "read_only" | "workspace" | "full";
  workspace_max_access?: "read_only" | "workspace" | "full" | null;
  /**
   * Issue #720 — the folder was saved but could not be checked on the host
   * (unreachable, unpinned host key, missing key).  The named code is shown as
   * a warning, never as a failure.
   */
  workspace_path_warning?: string | null;
}

export interface SessionWorkspaceUpdate {
  workspace_connection_id?: string | null;
  workspace_path?: string | null;
  workspace_access?: "ask" | "read_only" | "workspace" | "full";
}

export function setSessionWorkspace(
  sessionId: string,
  body: SessionWorkspaceUpdate,
): Promise<SessionWorkspaceBinding> {
  return api<SessionWorkspaceBinding>(
    `/chat/session/${encodeURIComponent(sessionId)}/workspace`,
    {
      method: "PUT",
      body,
    },
  );
}
