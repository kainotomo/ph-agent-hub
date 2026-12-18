// =============================================================================
// PH Agent Hub — Workspace terminal tab (Issue #738)
// =============================================================================
// The tab body is a thin view over the module-level TerminalSession: it
// attaches the pane to the session, renders the themed state panels and
// forwards the two recovery actions (New terminal / Reconnect / Take control).
// Unmounting the body only detaches the pane; the socket and xterm screen
// belong to the session and survive tab switches and a collapsed rail.
// =============================================================================

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react";
import { Button, theme as antdTheme } from "antd";
import { LoadingOutlined } from "@ant-design/icons";
import { useWorkspaceSession, useWorkspaceTab } from "../rail/useWorkspaceRail";
import { newTerminalId } from "./identity";
import {
  getTerminalSession,
  releaseTerminalSession,
  type TerminalScreenTheme,
  type TerminalSession,
  type TerminalViewState,
} from "./sessionManager";
import type { TerminalTabParams } from "./types";

const MISSING_STATE: TerminalViewState = {
  phase: "unavailable",
  code: "invalid_terminal",
  message: "This terminal tab has no saved identity. Start a new terminal.",
  exitCode: null,
  notWriter: false,
  retryable: false,
};

const noopSubscribe = (): (() => void) => () => {};
const missingSnapshot = (): TerminalViewState => MISSING_STATE;

const MONOSPACE_STACK =
  "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New', monospace";

interface PanelColors {
  background: string;
  border: string;
  text: string;
  muted: string;
  errorBg: string;
  errorBorder: string;
  warningBg: string;
  warningBorder: string;
}

function usePanelColors(): PanelColors {
  const { token } = antdTheme.useToken();
  return useMemo(
    () => ({
      background: token.colorBgContainer,
      border: token.colorBorderSecondary,
      text: token.colorText,
      muted: token.colorTextSecondary,
      errorBg: token.colorErrorBg,
      errorBorder: token.colorErrorBorder,
      warningBg: token.colorWarningBg,
      warningBorder: token.colorWarningBorder,
    }),
    [
      token.colorBgContainer,
      token.colorBorderSecondary,
      token.colorText,
      token.colorTextSecondary,
      token.colorErrorBg,
      token.colorErrorBorder,
      token.colorWarningBg,
      token.colorWarningBorder,
    ],
  );
}

interface StatusBannerProps {
  testId: string;
  role?: "status" | "alert";
  tone?: "neutral" | "warning" | "error";
  colors: PanelColors;
  children: React.ReactNode;
}

function StatusBanner({
  testId,
  role = "status",
  tone = "neutral",
  colors,
  children,
}: StatusBannerProps) {
  const warning = tone === "warning";
  const error = tone === "error";
  return (
    <div
      role={role}
      data-testid={testId}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 8,
        flexWrap: "wrap",
        padding: "6px 10px",
        fontSize: 12,
        flexShrink: 0,
        background: error
          ? colors.errorBg
          : warning
            ? colors.warningBg
            : colors.background,
        borderBottom: `1px solid ${
          error
            ? colors.errorBorder
            : warning
              ? colors.warningBorder
              : colors.border
        }`,
        color: colors.text,
      }}
    >
      {children}
    </div>
  );
}

function PanelActionButton({
  testId,
  onClick,
  children,
}: {
  testId: string;
  onClick: () => void;
  children: React.ReactNode;
}) {
  return (
    <Button
      size="small"
      data-testid={testId}
      onClick={(event) => {
        event.stopPropagation();
        onClick();
      }}
    >
      {children}
    </Button>
  );
}

export function TerminalTab() {
  const tab = useWorkspaceTab<TerminalTabParams>();
  const session = useWorkspaceSession();
  const colors = usePanelColors();
  const { token } = antdTheme.useToken();
  const containerRef = useRef<HTMLDivElement | null>(null);

  const terminalId =
    typeof tab.params.terminalId === "string" ? tab.params.terminalId : "";

  const manager = useMemo<TerminalSession | null>(
    () =>
      terminalId ? getTerminalSession(terminalId, session.sessionId) : null,
    [terminalId, session.sessionId],
  );

  const screenTheme = useMemo<TerminalScreenTheme>(
    () => ({
      background: token.colorBgContainer,
      foreground: token.colorText,
      cursor: token.colorPrimary,
      selectionBackground: token.colorPrimaryBg,
    }),
    [
      token.colorBgContainer,
      token.colorText,
      token.colorPrimary,
      token.colorPrimaryBg,
    ],
  );

  const subscribe = useCallback(
    (listener: () => void) =>
      manager ? manager.subscribe(listener) : noopSubscribe(),
    [manager],
  );
  const getSnapshot = useCallback(
    () => (manager ? manager.getSnapshot() : missingSnapshot()),
    [manager],
  );
  const state = useSyncExternalStore(subscribe, getSnapshot);

  useEffect(() => {
    if (!manager) return;
    manager.setTheme(screenTheme);
  }, [manager, screenTheme]);

  useEffect(() => {
    const container = containerRef.current;
    if (!manager || !container) return;
    manager.attach(container);
    return () => manager.detach(container);
  }, [manager]);

  const createNewTerminal = useCallback(() => {
    if (manager) releaseTerminalSession(manager.terminalId);
    tab.setParams({ terminalId: newTerminalId() });
  }, [manager, tab]);

  const reconnect = useCallback(() => {
    manager?.reconnect();
  }, [manager]);

  const retry = useCallback(() => {
    manager?.retry();
  }, [manager]);

  if (!manager) {
    return (
      <div
        data-testid="terminal-tab"
        style={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          background: colors.background,
          color: colors.text,
        }}
      >
        <div
          role="alert"
          data-testid="terminal-unavailable"
          style={{
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            gap: 10,
            padding: 24,
            textAlign: "center",
            fontSize: 12,
          }}
        >
          <span>{MISSING_STATE.message}</span>
          <PanelActionButton testId="terminal-new" onClick={createNewTerminal}>
            New terminal
          </PanelActionButton>
        </div>
      </div>
    );
  }

  const showPanel = state.phase === "error" || state.phase === "unavailable";

  return (
    <div
      data-testid="terminal-tab"
      style={{
        display: "flex",
        flexDirection: "column",
        // The tab panel is a flex column with a definite height, so the body
        // takes its box with flex:1 and never needs a percentage height
        // (Issue #766: a percentage height resolved against a content-sized
        // panel grew the terminal instead of fitting it).
        flex: 1,
        minHeight: 0,
        minWidth: 0,
        background: screenTheme.background,
        color: screenTheme.foreground,
      }}
    >
      {state.phase === "connecting" && (
        <StatusBanner testId="terminal-status" colors={colors}>
          <LoadingOutlined spin aria-hidden="true" />
          <span>Connecting to terminal…</span>
        </StatusBanner>
      )}

      {state.phase === "connected" && state.notWriter && (
        <StatusBanner testId="terminal-not-writer" tone="warning" colors={colors}>
          <span>
            Another window is controlling this terminal. Take control to type
            here.
          </span>
          <PanelActionButton testId="terminal-take-control" onClick={reconnect}>
            Take control
          </PanelActionButton>
        </StatusBanner>
      )}

      {state.phase === "disconnected" && (
        <StatusBanner testId="terminal-disconnected" colors={colors}>
          <span>{state.message ?? "The connection was interrupted."}</span>
          <PanelActionButton testId="terminal-reconnect" onClick={reconnect}>
            Reconnect
          </PanelActionButton>
        </StatusBanner>
      )}

      {state.phase === "error" && (
        <div
          role="alert"
          data-testid="terminal-error"
          data-code={state.code ?? undefined}
          style={{
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            gap: 10,
            padding: 24,
            textAlign: "center",
            fontSize: 12,
            color: colors.text,
          }}
        >
          <span>{state.message ?? "The terminal could not be opened."}</span>
          <div style={{ display: "flex", gap: 8 }}>
            {state.retryable && (
              <PanelActionButton testId="terminal-retry" onClick={retry}>
                Retry
              </PanelActionButton>
            )}
            <PanelActionButton testId="terminal-new" onClick={createNewTerminal}>
              New terminal
            </PanelActionButton>
          </div>
        </div>
      )}

      {state.phase === "unavailable" && (
        <div
          role="alert"
          data-testid="terminal-unavailable"
          style={{
            display: "flex",
            flexDirection: "column",
            alignItems: "center",
            gap: 10,
            padding: 24,
            textAlign: "center",
            fontSize: 12,
            color: colors.text,
          }}
        >
          <span>
            {state.message ??
              "This terminal is no longer available on the host. Start a new one."}
          </span>
          <PanelActionButton testId="terminal-new" onClick={createNewTerminal}>
            New terminal
          </PanelActionButton>
        </div>
      )}

      {/* The xterm DOM lives inside this container.  It stays mounted (only
          hidden behind a full-pane error/unavailable panel) so detaching the
          pane never disposes the screen. */}
      <div
        ref={containerRef}
        data-testid="terminal-screen-container"
        style={{
          flex: 1,
          minHeight: 0,
          overflow: "hidden",
          display: showPanel ? "none" : "block",
          fontFamily: MONOSPACE_STACK,
        }}
      />

      {state.phase === "exited" && (
        <StatusBanner testId="terminal-exit" colors={colors}>
          <span>
            Process exited.{" "}
            <span data-testid="terminal-exit-code">
              Exit code: {state.exitCode ?? "unknown"}
            </span>
            .
          </span>
          <PanelActionButton testId="terminal-new" onClick={createNewTerminal}>
            New terminal
          </PanelActionButton>
        </StatusBanner>
      )}
    </div>
  );
}

export default TerminalTab;
