// =============================================================================
// PH Agent Hub — Workspace terminal error wording (Issue #738)
// =============================================================================
// The backend's named codes (#737) are a closed vocabulary.  The UI shows its
// own plain, themed wording and never forwards raw transport diagnostics.
// =============================================================================

export interface TerminalErrorInfo {
  /** Plain wording for the user. */
  message: string;
  /** Retrying the same attempt can help for these failures. */
  retryable: boolean;
  /** The saved terminal no longer exists on the host. */
  unavailable?: boolean;
}

const MESSAGES: Record<string, string> = {
  unauthorized: "Your session has expired. Sign in again to use terminals.",
  demo_not_allowed: "Terminals are not available in demo mode.",
  not_found: "This chat session could not be found.",
  invalid_terminal: "This terminal's saved identifier is not valid.",
  terminal_not_found:
    "This terminal is no longer available on the host. Start a new one.",
  terminal_limit:
    "This chat session already has as many terminals open as it allows. Close one and try again.",
  no_workspace: "This chat session has no workspace bound to it.",
  connection_disabled: "The workspace connection is disabled.",
  credential_missing:
    "This workspace connection has no usable SSH credential configured.",
  host_key_mismatch:
    "The host's SSH key does not match the pinned fingerprint. Check the connection settings.",
  auth_failed:
    "The host rejected the workspace connection's SSH credentials. Check the connection settings.",
  host_unreachable: "The workspace host could not be reached.",
  host_key_unpinned:
    "This host's SSH key is not pinned yet. Test the connection in workspace settings first.",
  invalid_host_key_fingerprint:
    "The pinned host key fingerprint for this connection is not valid.",
  pty_unavailable:
    "The host could not start a terminal on this system.",
  ssh_unavailable:
    "The SSH connection to the workspace host is unavailable.",
  input_limit: "The terminal input limit was exceeded.",
  slow_consumer:
    "The terminal connection fell behind and was closed.",
  bad_frame: "The terminal connection sent an invalid control message.",
  internal_error: "The terminal failed unexpectedly.",
};

const RETRYABLE = new Set([
  "host_unreachable",
  "ssh_unavailable",
  "pty_unavailable",
  "internal_error",
  "terminal_limit",
]);

const UNAVAILABLE = new Set(["terminal_not_found"]);

const FALLBACK: TerminalErrorInfo = {
  message: "The terminal could not be opened. Try again.",
  retryable: true,
};

/**
 * Plain wording + retry advice for a named terminal error code.  An unknown
 * code gets a generic retryable message; the server's raw text is ignored.
 */
export function describeTerminalError(
  code: string | null | undefined,
): TerminalErrorInfo {
  const key = typeof code === "string" ? code : "";
  const message = MESSAGES[key];
  if (!message) return { ...FALLBACK };
  return {
    message,
    retryable: RETRYABLE.has(key),
    ...(UNAVAILABLE.has(key) ? { unavailable: true } : null),
  };
}
