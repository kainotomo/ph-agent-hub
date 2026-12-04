// =============================================================================
// PH Agent Hub — AuthProvider
// =============================================================================
// React context; holds user+role+tenantId state; calls auth.ts on mount
// (GET /users/me); exposes login/logout and administrator impersonation.
// =============================================================================

import React, {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  useCallback,
} from "react";
import { message } from "antd";
import { useQueryClient } from "@tanstack/react-query";
import {
  login as authLogin,
  logout as authLogout,
  getMe,
  getToken,
  setToken,
  impersonateUser,
  endImpersonation,
  UserProfile,
} from "../services/auth";
import {
  api as rawApi,
  ApiError,
  setImpersonationActive,
  setImpersonationExpiredHandler,
} from "../services/api";

/** Active administrator impersonation session (memory only). */
export interface ImpersonationState {
  actor: UserProfile;
  target: UserProfile;
  /** Epoch milliseconds at which the impersonation token expires. */
  expiresAt: number;
}

interface AuthState {
  user: UserProfile | null;
  loading: boolean;
  impersonation: ImpersonationState | null;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  refreshUser: () => Promise<void>;
  startImpersonation: (userId: string) => Promise<void>;
  stopImpersonation: (opts?: { expired?: boolean }) => Promise<void>;
}

const AuthContext = createContext<AuthState | undefined>(undefined);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<UserProfile | null>(null);
  const [impersonation, setImpersonation] =
    useState<ImpersonationState | null>(null);
  const [loading, setLoading] = useState(true);
  const queryClient = useQueryClient();

  // The admin token/profile captured when impersonation starts.  Kept in a
  // ref so it cannot be clobbered by React state updates or stale closures.
  const originalRef = useRef<{ token: string; user: UserProfile } | null>(null);
  const impersonationRef = useRef<ImpersonationState | null>(null);
  const timerRef = useRef<number | null>(null);
  const startingRef = useRef(false);
  const stoppingRef = useRef(false);

  const clearImpersonationTimer = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  // -------------------------------------------------------------------------
  // Restore session on mount (skip for widget/demo — they use guest tokens)
  // -------------------------------------------------------------------------
  useEffect(() => {
    const path = window.location.pathname;
    const isAnonymous = path.startsWith("/widget") || path.startsWith("/demo");

    if (isAnonymous) {
      setLoading(false);
      return;
    }

    const token = getToken();
    if (token) {
      // Verify existing token
      getMe()
        .then(setUser)
        .catch(() => {
          setToken(null);
          setLoading(false);
        })
        .finally(() => setLoading(false));
    } else {
      // No in-memory token — try refresh cookie
      rawApi<{ access_token: string }>("/auth/refresh", {
        method: "POST",
        skipAuth: true,
      })
        .then((data) => {
          setToken(data.access_token);
          return getMe();
        })
        .then(setUser)
        .catch(() => {})
        .finally(() => setLoading(false));
    }
  }, []);

  // -------------------------------------------------------------------------
  // End impersonation and restore the administrator session
  // -------------------------------------------------------------------------
  const stopImpersonation = useCallback(
    async (opts?: { expired?: boolean }) => {
      const current = impersonationRef.current;
      const original = originalRef.current;
      if (!current || !original || stoppingRef.current) {
        return;
      }
      stoppingRef.current = true;

      const targetId = current.target.id;
      clearImpersonationTimer();
      impersonationRef.current = null;
      originalRef.current = null;
      setImpersonation(null);
      setImpersonationActive(false);

      // Restore the admin identity before refetching so the query cache is
      // repopulated with admin data, not target data.
      setToken(original.token);
      setUser(original.user);
      queryClient.clear();

      // Audit the end event with the restored admin token; best effort.
      void endImpersonation(targetId).catch(() => {});

      try {
        setUser(await getMe());
        message.success(
          opts?.expired
            ? "Impersonation session expired"
            : "Impersonation ended",
        );
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          // Both the impersonation token and the admin session are unusable.
          setToken(null);
          setUser(null);
          message.error("Your session ended. Please sign in again.");
        } else {
          // Keep the restored admin profile; only verification failed.
          message.warning("Impersonation ended. Some data may need a refresh.");
        }
      } finally {
        stoppingRef.current = false;
      }
    },
    [clearImpersonationTimer, queryClient],
  );

  // -------------------------------------------------------------------------
  // Start impersonation (administrator → target user)
  // -------------------------------------------------------------------------
  const startImpersonation = useCallback(
    async (userId: string) => {
      if (impersonationRef.current || startingRef.current || stoppingRef.current) {
        throw new Error("An impersonation session is already active");
      }
      if (!user || !getToken()) {
        throw new Error("You must be signed in to impersonate a user");
      }

      startingRef.current = true;
      try {
        const actor = user;
        const session = await impersonateUser(userId);
        const originalToken = getToken();
        if (!originalToken) {
          throw new Error("Your administrator session is no longer available");
        }

        const state: ImpersonationState = {
          actor,
          target: session.impersonated_user,
          expiresAt: Date.now() + session.expires_in * 1000,
        };

        originalRef.current = { token: originalToken, user: actor };
        impersonationRef.current = state;
        setImpersonation(state);

        setToken(session.access_token);
        setImpersonationActive(true);
        setUser(session.impersonated_user);

        // Never mix admin and target data in the React Query cache.
        queryClient.clear();

        // Exit slightly before the token expires so the UI never has to handle
        // a 401 from the natural expiry path.
        clearImpersonationTimer();
        const delay = Math.max(0, state.expiresAt - Date.now() - 5_000);
        timerRef.current = window.setTimeout(() => {
          void stopImpersonation({ expired: true });
        }, delay);
      } finally {
        startingRef.current = false;
      }
    },
    [user, queryClient, clearImpersonationTimer, stopImpersonation],
  );

  // A 401 while impersonating means the token expired (or the target became
  // ineligible).  api.ts calls this instead of refreshing into an admin token.
  useEffect(() => {
    setImpersonationExpiredHandler(() => {
      void stopImpersonation({ expired: true });
    });
    return () => setImpersonationExpiredHandler(null);
  }, [stopImpersonation]);

  // Clear timers/handler flags when the provider unmounts.
  useEffect(() => {
    return () => {
      clearImpersonationTimer();
      setImpersonationExpiredHandler(null);
      setImpersonationActive(false);
    };
  }, [clearImpersonationTimer]);

  const login = useCallback(
    async (username: string, password: string) => {
      clearImpersonationTimer();
      impersonationRef.current = null;
      originalRef.current = null;
      setImpersonation(null);
      setImpersonationActive(false);

      await authLogin({ username, password });
      const profile = await getMe();
      setUser(profile);
    },
    [clearImpersonationTimer],
  );

  const logout = useCallback(async () => {
    clearImpersonationTimer();
    impersonationRef.current = null;
    originalRef.current = null;
    setImpersonation(null);
    setImpersonationActive(false);

    await authLogout();
    setUser(null);
    queryClient.clear();
  }, [clearImpersonationTimer, queryClient]);

  const refreshUser = useCallback(async () => {
    try {
      setUser(await getMe());
    } catch {
      // Keep the current profile; a failed refresh must not log the user out.
    }
  }, []);

  return (
    <AuthContext.Provider
      value={{
        user,
        loading,
        impersonation,
        login,
        logout,
        refreshUser,
        startImpersonation,
        stopImpersonation,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used within AuthProvider");
  }
  return ctx;
}

export default AuthProvider;
