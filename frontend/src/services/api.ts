// =============================================================================
// PH Agent Hub — API Client
// =============================================================================
// Base fetch wrapper. JWT injected from module-scoped token variable.
// Auto-refreshes on 401 via /auth/refresh. All backend calls go through here.
// =============================================================================

const BASE_URL = import.meta.env.VITE_API_URL || "/api";

let _token: string | null = null;
let _refreshPromise: Promise<string | null> | null = null;
let _skipAutoRefresh = false;
let _impersonationActive = false;
let _onImpersonationExpired: (() => void) | null = null;

export function setToken(token: string | null): void {
  _token = token;
}

export function getToken(): string | null {
  return _token;
}

/**
 * The REST base (`VITE_API_URL || /api`).  Long-lived WebSocket clients
 * (workspace terminals, Issue #738) build their URL from the same base so
 * they follow the same deployment prefix as every fetch.
 */
export function getApiBaseUrl(): string {
  return BASE_URL;
}

/**
 * Refresh the access token once.  Exposed for long-lived connections (SSE)
 * that bypass the normal `api()` 401 auto-refresh path.
 */
export function refreshAccessToken(): Promise<string | null> {
  return doRefreshOnce();
}

export function setSkipAutoRefresh(skip: boolean): void {
  _skipAutoRefresh = skip;
}

/**
 * Mark the current in-memory token as an impersonation token.
 *
 * While active, `api()` never calls `/auth/refresh` (the refresh cookie still
 * belongs to the administrator) and `refreshAccessToken()` returns null, so a
 * 401 ends the impersonation instead of silently elevating back to admin.
 */
export function setImpersonationActive(active: boolean): void {
  _impersonationActive = active;
}

/**
 * Register the handler invoked when a request receives 401 while an
 * impersonation token is active.  `AuthProvider` uses it to restore the
 * administrator session.
 */
export function setImpersonationExpiredHandler(
  handler: (() => void) | null,
): void {
  _onImpersonationExpired = handler;
}

// ---------------------------------------------------------------------------
// Internal helpers
// ---------------------------------------------------------------------------

async function refreshToken(): Promise<string | null> {
  if (_impersonationActive) {
    return null;
  }
  try {
    const res = await fetch(`${BASE_URL}/auth/refresh`, {
      method: "POST",
      credentials: "include",
    });
    if (!res.ok) {
      return null;
    }
    const data = await res.json();
    _token = data.access_token;
    return _token;
  } catch {
    return null;
  }
}

async function doRefreshOnce(): Promise<string | null> {
  if (_refreshPromise) {
    return _refreshPromise;
  }
  _refreshPromise = refreshToken().finally(() => {
    _refreshPromise = null;
  });
  return _refreshPromise;
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

export interface ApiOptions extends Omit<RequestInit, "body"> {
  body?: unknown;
  skipAuth?: boolean;
  /** Default: JSON when the response is JSON, otherwise text. */
  responseType?: "json" | "text" | "blob";
}

export async function api<T = unknown>(
  path: string,
  options: ApiOptions = {},
): Promise<T> {
  const {
    skipAuth,
    body,
    headers: extraHeaders,
    responseType,
    ...rest
  } = options;

  const headers: Record<string, string> = {
    ...(extraHeaders as Record<string, string>),
  };

  if (!(body instanceof FormData) && !(body instanceof URLSearchParams)) {
    headers["Content-Type"] = headers["Content-Type"] || "application/json";
  }

  if (!skipAuth && _token) {
    headers["Authorization"] = `Bearer ${_token}`;
  }

  const fetchOptions: RequestInit = {
    ...rest,
    headers,
    credentials: "include",
  };

  if (body !== undefined && !(body instanceof FormData) && !(body instanceof URLSearchParams)) {
    fetchOptions.body = JSON.stringify(body);
  } else if (body instanceof URLSearchParams) {
    fetchOptions.body = body.toString();
  } else if (body instanceof FormData) {
    fetchOptions.body = body;
  }

  let res = await fetch(`${BASE_URL}${path}`, fetchOptions);

  // Auto-refresh on 401 (skipped for widget/demo modes to avoid overwriting guest tokens)
  if (res.status === 401 && !skipAuth && _token && !_skipAutoRefresh) {
    if (_impersonationActive) {
      // The refresh cookie belongs to the administrator.  Refreshing here
      // would silently turn the target back into the admin, so end the
      // impersonation instead and let the error surface.
      _onImpersonationExpired?.();
    } else {
      const newToken = await doRefreshOnce();
      if (newToken) {
        headers["Authorization"] = `Bearer ${newToken}`;
        res = await fetch(`${BASE_URL}${path}`, {
          ...fetchOptions,
          headers,
        });
      }
    }
  }

  if (res.status === 204) {
    return undefined as T;
  }

  const contentType = res.headers.get("content-type") || "";
  if (!res.ok) {
    if (contentType.includes("application/json")) {
      const data = await res.json();
      const detail = Array.isArray(data.detail)
        ? data.detail.map((e: { msg: string }) => e.msg).join("; ")
        : data.detail;
      const code =
        data && typeof data === "object" && typeof data.code === "string"
          ? data.code
          : null;
      throw new ApiError(
        res.status,
        detail || JSON.stringify(data),
        code,
        data,
      );
    }
    const text = await res.text();
    throw new ApiError(res.status, text || res.statusText);
  }

  if (responseType === "blob") {
    return (await res.blob()) as T;
  }
  if (contentType.includes("application/json")) {
    return (await res.json()) as T;
  }

  return (await res.text()) as unknown as T;
}

export class ApiError extends Error {
  status: number;
  /**
   * The named error code from the JSON error body (`{ detail, code, … }`),
   * when the server sent one.  File/path failures rely on it for wording.
   */
  code: string | null;
  /** The parsed JSON error body, when there was one. */
  data: unknown;
  constructor(
    status: number,
    message: string,
    code: string | null = null,
    data: unknown = null,
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.data = data;
    this.name = "ApiError";
  }
}

export default api;
