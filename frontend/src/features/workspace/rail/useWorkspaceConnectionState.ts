// =============================================================================
// PH Agent Hub — Workspace connection state for the rail panel (Issue #732)
// =============================================================================
// No new endpoint, no polling and no probe on open: the panel reads the
// existing connection payload (GET /workspace/connections/{id}) each time it
// expands and derives ONE named line from it.  Connection failures are shown,
// never hidden — the start page and the tab bodies keep rendering, so a
// failure can never read as "your repo is empty".  The optional Check button
// runs the existing connection test and re-reads the connection.
// =============================================================================

import { useCallback, useEffect, useMemo, useState } from "react";
import { message } from "antd";
import {
  getWorkspace,
  testWorkspace,
  type WorkspaceConnectionData,
  type WorkspaceTestResult,
} from "../../../services/workspaces";

export interface ConnectionStateLine {
  code: string;
  message: string;
}

export interface ConnectionStateFlags {
  /** GET answered 404 — the connection was deleted. */
  notFound?: boolean;
  /** GET failed for any other reason. */
  fetchFailed?: boolean;
}

const UNREACHABLE_CODES = new Set([
  "timeout",
  "dns_lookup_failed",
  "connection_refused",
  "handshake_failed",
  "ssh_error",
]);

const AUTH_CODES = new Set([
  "auth_failed",
  "credential_missing",
  "key_passphrase_required",
  "invalid_private_key",
  "invalid_passphrase",
]);

const HOST_KEY_CODES = new Set(["host_key_unpinned", "host_key_mismatch"]);

const ROOT_CODES = new Set([
  "root_not_found",
  "root_permission_denied",
  "root_unavailable",
]);

/** Wording for one of the backend's named codes; unknown codes stay visible. */
function codeLine(code: string): ConnectionStateLine {
  const raw = code.trim();
  const suffix = `(${raw})`;
  if (raw === "connection_disabled") {
    return {
      code: raw,
      message: "This workspace connection is disabled.",
    };
  }
  if (raw === "connection_not_found") {
    return {
      code: raw,
      message: "This workspace connection no longer exists.",
    };
  }
  if (UNREACHABLE_CODES.has(raw)) {
    return { code: raw, message: `The workspace host is unreachable ${suffix}.` };
  }
  if (AUTH_CODES.has(raw)) {
    return { code: raw, message: `SSH authentication failed ${suffix}.` };
  }
  if (HOST_KEY_CODES.has(raw)) {
    return { code: raw, message: `The host key is not trusted ${suffix}.` };
  }
  if (ROOT_CODES.has(raw)) {
    return { code: raw, message: `The workspace root could not be read ${suffix}.` };
  }
  return {
    code: raw,
    message: `The workspace connection reported an error ${suffix}.`,
  };
}

function isKnownCode(code: string): boolean {
  return (
    code === "connection_disabled" ||
    code === "connection_not_found" ||
    UNREACHABLE_CODES.has(code) ||
    AUTH_CODES.has(code) ||
    HOST_KEY_CODES.has(code) ||
    ROOT_CODES.has(code)
  );
}

/** `phub-remote 1.2.3` and `1.2.3` are the same build. */
function normaliseHelperVersion(value: string | null | undefined): string | null {
  if (!value) return null;
  let text = String(value).trim();
  if (text.startsWith("phub-remote ")) {
    text = text.slice("phub-remote ".length).trim();
  }
  return text || null;
}

function helperOutdated(
  connection: WorkspaceConnectionData,
  check: WorkspaceTestResult | null,
): boolean {
  if (check) {
    const warnings = check.warnings ?? [];
    if (
      warnings.includes("helper_protocol_mismatch") ||
      warnings.includes("helper_missing")
    ) {
      return true;
    }
  }
  const expectedProtocol = connection.helper_expected_protocol ?? null;
  if (
    connection.helper_protocol &&
    expectedProtocol &&
    connection.helper_protocol !== expectedProtocol
  ) {
    return true;
  }
  const expectedVersion = normaliseHelperVersion(connection.helper_expected_version);
  const reportedVersion = normaliseHelperVersion(connection.helper_version);
  if (
    expectedVersion &&
    reportedVersion &&
    expectedVersion !== reportedVersion
  ) {
    return true;
  }
  return false;
}

/**
 * Derive the single state line from a connection payload (+ an optional Check
 * result).  First match wins; `null` means nothing to say.
 */
export function deriveConnectionState(
  connection: WorkspaceConnectionData | null,
  check: WorkspaceTestResult | null,
  flags: ConnectionStateFlags = {},
): ConnectionStateLine | null {
  if (flags.notFound) {
    return {
      code: "connection_not_found",
      message: "This workspace connection no longer exists.",
    };
  }
  if (connection) {
    if (connection.enabled === false) {
      return {
        code: "connection_disabled",
        message: "This workspace connection is disabled.",
      };
    }
    if (check && !check.ok && check.code) {
      return codeLine(check.code);
    }
    if (helperOutdated(connection, check)) {
      return {
        code: "helper_outdated",
        message:
          "The remote workspace helper is outdated — re-test the connection in settings.",
      };
    }
    const lastError = (connection.last_error ?? "").trim();
    if (lastError) {
      const code = (lastError.split(":")[0] ?? "").trim();
      if (code && isKnownCode(code)) return codeLine(code);
      return {
        code: code || "last_error",
        message: "The last connection attempt failed.",
      };
    }
  }
  if (flags.fetchFailed) {
    return {
      code: "workspace_unavailable",
      message: "The workspace connection could not be checked.",
    };
  }
  return null;
}

function errorStatus(error: unknown): number | null {
  if (!error || typeof error !== "object") return null;
  const status = (error as { status?: unknown }).status;
  return typeof status === "number" ? status : null;
}

export interface WorkspaceConnectionInfo {
  connection: WorkspaceConnectionData | null;
  stateLine: ConnectionStateLine | null;
  checking: boolean;
  check: () => void;
}

/**
 * Reads the connection payload while the panel is expanded (+ after a Check)
 * and keeps the derived state line in step.
 */
export function useWorkspaceConnectionState(
  connectionId: string,
  expanded: boolean,
): WorkspaceConnectionInfo {
  const [connection, setConnection] = useState<WorkspaceConnectionData | null>(
    null,
  );
  const [notFound, setNotFound] = useState(false);
  const [fetchFailed, setFetchFailed] = useState(false);
  const [checkResult, setCheckResult] = useState<WorkspaceTestResult | null>(
    null,
  );
  const [checking, setChecking] = useState(false);

  useEffect(() => {
    if (!expanded || !connectionId) return;
    let cancelled = false;
    getWorkspace(connectionId)
      .then((data) => {
        if (cancelled) return;
        setConnection(data);
        setNotFound(false);
        setFetchFailed(false);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        if (errorStatus(error) === 404) {
          setConnection(null);
          setNotFound(true);
          setFetchFailed(false);
        } else {
          setFetchFailed(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [connectionId, expanded]);

  const runCheck = useCallback(() => {
    if (!connectionId || checking) return;
    setChecking(true);
    void (async () => {
      try {
        const result = await testWorkspace(connectionId);
        setCheckResult(result);
        try {
          const data = await getWorkspace(connectionId);
          setConnection(data);
          setNotFound(false);
          setFetchFailed(false);
        } catch {
          // Keep the previous connection snapshot.
        }
      } catch (error: unknown) {
        message.error(
          error instanceof Error && error.message
            ? error.message
            : "Could not test the workspace connection",
        );
      } finally {
        setChecking(false);
      }
    })();
  }, [connectionId, checking]);

  const stateLine = useMemo(
    () =>
      deriveConnectionState(connection, checkResult, { notFound, fetchFailed }),
    [connection, checkResult, notFound, fetchFailed],
  );

  return { connection, stateLine, checking, check: runCheck };
}
