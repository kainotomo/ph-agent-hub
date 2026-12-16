// =============================================================================
// PH Agent Hub — Files tab error wording (Issue #734)
// =============================================================================
// #733 answers a named `code` plus a `detail` message.  A listing failure is
// drawn as one line under the directory: known path/transport codes get a
// human wording that still names the code, and anything else falls back to the
// transport message.  It is never a silent gap or a crash.
// =============================================================================

export interface FileFailure {
  code: string | null;
  /** One line for the tree; names the code when there is one. */
  message: string;
  /** True for disabled/unreachable/auth/root failures (connection-level). */
  connection: boolean;
}

const CODE_MESSAGES: Record<string, string> = {
  not_found: "That path does not exist in this workspace.",
  outside_workspace: "That path is outside the workspace.",
  invalid_path: "That path is not a valid workspace path.",
  not_directory: "That path is not a directory.",
  not_file: "That path is not a regular file.",
  not_text: "That file is not UTF-8 text.",
  too_large: "That file is too large to read.",
  permission_denied: "Permission was denied for that path.",
  no_workspace: "This session is not bound to a workspace.",
  credential_missing: "Add your SSH key for this workspace before browsing it.",
  connection_disabled: "This workspace connection is disabled.",
  invalid_query: "Enter something to search for.",
  invalid_exclude_rule: "An exclusion rule is not valid.",
};

const UNREACHABLE_CODES = new Set([
  "timeout",
  "dns_lookup_failed",
  "connection_refused",
  "handshake_failed",
  "ssh_error",
]);

const AUTH_CODES = new Set([
  "auth_failed",
  "key_passphrase_required",
  "invalid_private_key",
  "invalid_passphrase",
]);

const HOST_KEY_CODES = new Set(["host_key_unpinned", "host_key_mismatch"]);

const ROOT_CODES = new Set([
  "root_not_found",
  "root_permission_denied",
  "root_not_directory",
  "root_unavailable",
]);

function connectionCode(code: string): boolean {
  return (
    code === "connection_disabled" ||
    code === "no_workspace" ||
    code === "credential_missing" ||
    UNREACHABLE_CODES.has(code) ||
    AUTH_CODES.has(code) ||
    HOST_KEY_CODES.has(code) ||
    ROOT_CODES.has(code)
  );
}

/** Human wording for a code, or `null` for an unknown one. */
function wordingFor(code: string): string | null {
  if (CODE_MESSAGES[code]) return CODE_MESSAGES[code];
  if (UNREACHABLE_CODES.has(code)) {
    return "The workspace host is unreachable.";
  }
  if (AUTH_CODES.has(code)) return "SSH authentication failed.";
  if (HOST_KEY_CODES.has(code)) return "The host key is not trusted.";
  if (ROOT_CODES.has(code)) return "The workspace root could not be read.";
  return null;
}

function errorCode(error: unknown): string | null {
  if (!error || typeof error !== "object") return null;
  const record = error as {
    code?: unknown;
    data?: { code?: unknown } | null;
  };
  if (typeof record.code === "string" && record.code.trim()) {
    return record.code.trim();
  }
  const nested = record.data?.code;
  if (typeof nested === "string" && nested.trim()) return nested.trim();
  return null;
}

function errorDetail(error: unknown): string | null {
  if (!error) return null;
  if (typeof error === "string") return error.trim() || null;
  if (typeof error === "object") {
    const record = error as {
      message?: unknown;
      detail?: unknown;
      data?: { detail?: unknown } | null;
    };
    if (typeof record.message === "string" && record.message.trim()) {
      return record.message.trim();
    }
    if (typeof record.detail === "string" && record.detail.trim()) {
      return record.detail.trim();
    }
    if (
      typeof record.data?.detail === "string" &&
      record.data.detail.trim()
    ) {
      return record.data.detail.trim();
    }
  }
  return null;
}

/** The transport/detail message carried by an API rejection, if any. */
export function describeFileFailureDetail(error: unknown): string | null {
  return errorDetail(error);
}

/** Turn an API rejection into the one line the tree draws. */
export function describeFileFailure(error: unknown): FileFailure {
  const code = errorCode(error);
  const detail = errorDetail(error);
  if (!code) {
    return {
      code: null,
      message: detail || "The directory could not be listed.",
      connection: false,
    };
  }
  const wording = wordingFor(code);
  return {
    code,
    message: wording
      ? `${wording} (${code})`
      : detail || `The directory could not be listed (${code}).`,
    connection: connectionCode(code),
  };
}
