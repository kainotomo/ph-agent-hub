// =============================================================================
// PH Agent Hub — Workspace terminal WebSocket protocol (Issue #738)
// =============================================================================
// Pure helpers for the #737 contract: build the socket URL from the same API
// base as the REST client, encode input as strict base64 of the raw UTF-8
// bytes, and decode binary output frames.  Kept DOM-light so the protocol is
// unit-testable without a terminal.
// =============================================================================

/** `VITE_API_URL || /api` → a ws:// / wss:// base, HTTP path preserved. */
export function websocketBaseFromApiBase(apiBase: string): string {
  const raw = (apiBase || "/api").trim() || "/api";
  let url: URL;
  try {
    const origin =
      typeof window !== "undefined" && window.location
        ? window.location.href
        : "http://localhost/";
    url = new URL(raw, origin);
  } catch {
    url = new URL("http://localhost/api");
  }
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  url.pathname = url.pathname.replace(/\/+$/, "");
  url.search = "";
  url.hash = "";
  return url.toString().replace(/\/+$/, "");
}

/**
 * Mirrors the server's PTY bounds (`WORKSPACE_TERMINAL_MAX_COLS` /
 * `WORKSPACE_TERMINAL_MAX_ROWS`, docs/workspace-terminal.md §2).  The server
 * clamps silently, so the client clamps first and never disagrees with the
 * PTY it is talking to (Issue #766).
 */
export const MAX_TERMINAL_COLS = 500;
export const MAX_TERMINAL_ROWS = 200;

export interface TerminalSocketUrlOptions {
  apiBase: string;
  sessionId: string;
  token: string;
  terminalId: string;
  /** Only true when this page is allocating a fresh identity. */
  create: boolean;
  cols: number;
  rows: number;
}

/** `GET /api/workspace/sessions/{session_id}/terminal` as a WebSocket URL. */
export function buildTerminalSocketUrl(
  options: TerminalSocketUrlOptions,
): string {
  const params = new URLSearchParams();
  params.set("terminal_id", options.terminalId);
  if (options.create) params.set("create", "1");
  params.set("cols", String(Math.max(1, Math.trunc(options.cols) || 1)));
  params.set("rows", String(Math.max(1, Math.trunc(options.rows) || 1)));
  params.set("token", options.token);
  return `${websocketBaseFromApiBase(options.apiBase)}/workspace/sessions/${encodeURIComponent(
    options.sessionId,
  )}/terminal?${params.toString()}`;
}

/** Raw bytes → standard padded base64. */
export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    const slice = bytes.subarray(i, i + chunk);
    binary += String.fromCharCode(...slice);
  }
  return btoa(binary);
}

/**
 * Input string (including Tab, control characters and IME commits) → strict
 * base64 of its UTF-8 bytes.  ASCII/control characters are one byte each and
 * pass through unchanged.
 */
export function encodeTerminalInput(data: string): string {
  return bytesToBase64(new TextEncoder().encode(data));
}

/**
 * One server binary frame → bytes.  WebSocket binaryType is `arraybuffer`, but
 * a Blob can still arrive (older browser, test harness), so handle all three.
 */
export async function binaryMessageBytes(
  data: unknown,
): Promise<Uint8Array | null> {
  if (typeof data === "string") return null;
  if (typeof ArrayBuffer !== "undefined" && data instanceof ArrayBuffer) {
    return new Uint8Array(data);
  }
  if (typeof ArrayBuffer !== "undefined" && ArrayBuffer.isView(data)) {
    const view = data as ArrayBufferView;
    return new Uint8Array(
      view.buffer,
      view.byteOffset,
      view.byteLength,
    ).slice();
  }
  if (
    typeof Blob !== "undefined" &&
    (data instanceof Blob ||
      (typeof data === "object" &&
        data !== null &&
        typeof (data as Blob).arrayBuffer === "function"))
  ) {
    try {
      const buffer = await (data as Blob).arrayBuffer();
      return new Uint8Array(buffer);
    } catch {
      return null;
    }
  }
  return null;
}
