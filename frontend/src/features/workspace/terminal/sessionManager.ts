// =============================================================================
// PH Agent Hub — Workspace terminal session manager (Issue #738)
// =============================================================================
// One module-level session per terminal identity.  The React tab body only
// attaches its pane to the session and detaches it again on unmount; the
// WebSocket, the xterm instance and the output buffer outlive the component,
// so collapsing the rail, switching tabs or switching sessions never sends
// `close` and never loses the screen.  Only an explicit `closeTab` (the tab
// definition's onClose) ends the process.
//
// Identity: a tab whose UUID was minted in this page (initialParams) connects
// with create=1 until it has received ready.  A restored tab (persisted UUID
// this page has never minted) connects attach-only, so a missing host terminal
// becomes the unavailable state instead of a silent new shell.  Reconnect and
// Take control always attach-only; Retry only uses create=1 when the identity
// is fresh and nothing has been allocated yet.
// =============================================================================

import type { FitAddon as XtermFitAddon } from "@xterm/addon-fit";
import type { Terminal as XtermTerminal } from "@xterm/xterm";
import { getApiBaseUrl, getToken } from "../../../services/api";
import { describeTerminalError } from "./errors";
import { isFreshTerminalId } from "./identity";
import {
  MAX_TERMINAL_COLS,
  MAX_TERMINAL_ROWS,
  binaryMessageBytes,
  buildTerminalSocketUrl,
  encodeTerminalInput,
} from "./protocol";
import { loadXterm } from "./xtermLoader";

export type TerminalPhase =
  | "connecting"
  | "connected"
  | "exited"
  | "error"
  | "unavailable"
  | "disconnected";

export interface TerminalViewState {
  phase: TerminalPhase;
  /** Named #737 error code, when the current state came from an error frame. */
  code: string | null;
  /** Plain wording for the user (never a raw transport diagnostic). */
  message: string | null;
  exitCode: number | null;
  /** This attachment is alive but another window owns input. */
  notWriter: boolean;
  retryable: boolean;
}

export interface TerminalScreenTheme {
  background: string;
  foreground: string;
  cursor: string;
  selectionBackground: string;
}

const INITIAL_STATE: TerminalViewState = {
  phase: "connecting",
  code: null,
  message: null,
  exitCode: null,
  notWriter: false,
  retryable: false,
};

const WS_CONNECTING = 0;
const WS_OPEN = 1;

const MONOSPACE_STACK =
  "ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New', monospace";

const DISCONNECTED_MESSAGE =
  "The connection was interrupted. Reconnect to continue.";

interface MessageEnvelope {
  type?: unknown;
  code?: unknown;
  cols?: unknown;
  rows?: unknown;
}

function envelope(value: unknown): MessageEnvelope | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as MessageEnvelope;
}

function positiveInt(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const n = Math.trunc(value);
  return n > 0 ? n : null;
}

/** Clamp a dimension to [1, max] — the server's PTY bound (Issue #766). */
function clampDimension(value: number, max: number): number {
  const n = Math.max(1, Math.trunc(value) || 1);
  return Math.min(max, n);
}

function integerOrNull(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return Math.trunc(value);
}

export class TerminalSession {
  readonly terminalId: string;
  readonly sessionId: string;

  private state: TerminalViewState = INITIAL_STATE;
  private readonly listeners = new Set<() => void>();
  private readonly freshId: boolean;
  private disposed = false;

  private ws: WebSocket | null = null;
  private currentCreate = false;
  private everReady = false;
  private initialConnectStarted = false;

  private container: HTMLElement | null = null;
  private screenEl: HTMLDivElement | null = null;
  private terminal: XtermTerminal | null = null;
  private fitAddon: XtermFitAddon | null = null;
  private dataDisposable: { dispose(): void } | null = null;
  private xtermOpened = false;
  private xtermLoad: Promise<void> | null = null;
  private pendingBytes: Uint8Array[] = [];
  private theme: TerminalScreenTheme | null = null;

  private currentCols = 120;
  private currentRows = 40;
  private lastSentCols = 0;
  private lastSentRows = 0;
  /** A resize could not be measured (hidden tab); the next one is forced. */
  private needsRefit = false;

  private resizeObserver: ResizeObserver | null = null;
  private windowResizeListener: (() => void) | null = null;
  private incomingChain: Promise<void> = Promise.resolve();

  constructor(terminalId: string, sessionId: string) {
    this.terminalId = terminalId;
    this.sessionId = sessionId;
    this.freshId = isFreshTerminalId(terminalId);
  }

  // -------------------------------------------------------------------------
  // React store surface
  // -------------------------------------------------------------------------

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  readonly getSnapshot = (): TerminalViewState => this.state;

  private setState(patch: Partial<TerminalViewState>): void {
    if (this.disposed) return;
    const next = { ...this.state, ...patch };
    let changed = false;
    for (const key of Object.keys(patch) as Array<keyof TerminalViewState>) {
      if (this.state[key] !== next[key]) {
        changed = true;
        break;
      }
    }
    if (!changed) return;
    this.state = next;
    for (const listener of Array.from(this.listeners)) {
      try {
        listener();
      } catch {
        // A broken subscriber must not stop the rest.
      }
    }
  }

  // -------------------------------------------------------------------------
  // Pane attach / detach — never tears down the session
  // -------------------------------------------------------------------------

  attach(container: HTMLElement): void {
    if (this.disposed) return;
    if (this.container && this.container !== container) {
      this.removeScreenFromParent();
    }
    this.container = container;
    this.observeContainer(container);
    this.mountScreenAndTerminal();
    this.ensureXterm();
    if (!this.initialConnectStarted) {
      this.initialConnectStarted = true;
      this.openSocket(this.freshId);
    }
    this.handleContainerResize();
  }

  detach(container?: HTMLElement): void {
    if (container && this.container !== container) return;
    this.unobserveContainer();
    this.removeScreenFromParent();
    this.container = null;
  }

  private mountScreenAndTerminal(): void {
    if (this.disposed || !this.container) return;
    if (!this.screenEl) {
      const el = document.createElement("div");
      el.setAttribute("data-testid", "terminal-screen");
      el.style.width = "100%";
      el.style.height = "100%";
      this.screenEl = el;
    }
    if (this.screenEl.parentElement !== this.container) {
      this.container.appendChild(this.screenEl);
    }
    if (this.terminal && !this.xtermOpened) {
      try {
        this.terminal.open(this.screenEl);
        this.xtermOpened = true;
      } catch {
        // A failed open leaves the error/loading state visible.
      }
    }
  }

  private removeScreenFromParent(): void {
    const parent = this.screenEl?.parentElement;
    if (parent && this.screenEl) parent.removeChild(this.screenEl);
  }

  private observeContainer(container: HTMLElement): void {
    this.unobserveContainer();
    if (typeof ResizeObserver !== "undefined") {
      try {
        this.resizeObserver = new ResizeObserver(() => {
          this.handleContainerResize();
        });
        this.resizeObserver.observe(container);
      } catch {
        this.resizeObserver = null;
      }
    }
    // Also listen to window resize: jsdom has no layout, and some embedded
    // browsers do not notify a ResizeObserver reliably while hidden.
    if (typeof window !== "undefined") {
      this.windowResizeListener = () => this.handleContainerResize();
      window.addEventListener("resize", this.windowResizeListener);
    }
  }

  private unobserveContainer(): void {
    if (this.resizeObserver) {
      try {
        this.resizeObserver.disconnect();
      } catch {
        // ignore
      }
      this.resizeObserver = null;
    }
    if (this.windowResizeListener && typeof window !== "undefined") {
      window.removeEventListener("resize", this.windowResizeListener);
    }
    this.windowResizeListener = null;
  }

  // -------------------------------------------------------------------------
  // Screen (xterm) — lazily loaded, one instance per terminal identity
  // -------------------------------------------------------------------------

  private ensureXterm(): void {
    if (this.disposed || this.terminal || this.xtermLoad) return;
    this.xtermLoad = loadXterm()
      .then(({ xterm, fit }) => {
        if (this.disposed || this.terminal) return;
        const terminal = new xterm.Terminal({
          scrollback: 1000,
          fontSize: 13,
          fontFamily: MONOSPACE_STACK,
          cursorBlink: true,
          ...(this.theme ? { theme: { ...this.theme } } : null),
        });
        const fitAddon = new fit.FitAddon();
        try {
          terminal.loadAddon(fitAddon);
        } catch {
          // The screen still works without fitting.
        }
        this.terminal = terminal;
        this.fitAddon = fitAddon;
        try {
          this.dataDisposable = terminal.onData((data: string) => {
            this.handleTerminalData(data);
          });
        } catch {
          this.dataDisposable = null;
        }
        this.mountScreenAndTerminal();
        this.flushPendingBytes();
        this.handleContainerResize();
      })
      .catch(() => {
        this.xtermLoad = null;
        if (this.disposed) return;
        this.setState({
          phase: "error",
          code: "internal_error",
          message:
            "The terminal screen could not be loaded. Retry to try again.",
          exitCode: null,
          notWriter: false,
          retryable: true,
        });
      });
  }

  setTheme(theme: TerminalScreenTheme): void {
    if (this.disposed) return;
    this.theme = { ...theme };
    if (this.terminal) {
      try {
        this.terminal.options.theme = { ...theme };
      } catch {
        // Keep the previous colours rather than replacing the screen.
      }
    }
  }

  /** True when the attached pane has a real laid-out box (Issue #766). */
  private paneMeasurable(): boolean {
    const container = this.container;
    if (!container) return false;
    return container.clientWidth > 0 && container.clientHeight > 0;
  }

  private fitScreen(): { cols: number; rows: number } | null {
    if (!this.terminal || !this.fitAddon || !this.xtermOpened) return null;
    if (!this.container || !this.screenEl) return null;
    // A hidden tab (display:none) or a zero box has nothing to fit against:
    // never call fit() there, or the screen would be sized from the last
    // known dims and never recover when the box becomes visible.
    if (!this.paneMeasurable()) return null;
    try {
      if (typeof this.fitAddon.proposeDimensions === "function") {
        const proposed = this.fitAddon.proposeDimensions();
        if (!proposed || proposed.cols <= 0 || proposed.rows <= 0) {
          return this.knownDimensions();
        }
      }
      this.fitAddon.fit();
    } catch {
      return this.knownDimensions();
    }
    const cols =
      typeof this.terminal.cols === "number" ? this.terminal.cols : 0;
    const rows =
      typeof this.terminal.rows === "number" ? this.terminal.rows : 0;
    if (cols > 0 && rows > 0) {
      this.currentCols = cols;
      this.currentRows = rows;
      return { cols, rows };
    }
    return this.knownDimensions();
  }

  private knownDimensions(): { cols: number; rows: number } {
    return {
      cols: clampDimension(this.currentCols, MAX_TERMINAL_COLS),
      rows: clampDimension(this.currentRows, MAX_TERMINAL_ROWS),
    };
  }

  private handleContainerResize(): void {
    if (this.disposed) return;
    if (!this.paneMeasurable()) {
      // A hidden tab or a collapsed pane cannot be fitted now: remember that
      // a fit is owed and send nothing (Issue #766).
      this.needsRefit = true;
      return;
    }
    const force = this.needsRefit;
    this.needsRefit = false;
    const dims = this.fitScreen();
    if (dims) {
      this.currentCols = dims.cols;
      this.currentRows = dims.rows;
    }
    if (this.state.phase === "connected") this.sendResize(force);
  }

  private resetScreen(): void {
    this.pendingBytes = [];
    if (!this.terminal) return;
    try {
      if (typeof this.terminal.reset === "function") {
        this.terminal.reset();
      } else if (typeof this.terminal.clear === "function") {
        this.terminal.clear();
      }
    } catch {
      // A reset failure must not abort the replay.
    }
  }

  private writeBytes(bytes: Uint8Array): void {
    if (bytes.byteLength === 0) return;
    if (this.terminal && this.xtermOpened) {
      try {
        this.terminal.write(bytes);
      } catch {
        this.pendingBytes.push(bytes);
      }
      return;
    }
    this.pendingBytes.push(bytes);
  }

  private flushPendingBytes(): void {
    if (!this.terminal || !this.xtermOpened) return;
    if (this.pendingBytes.length === 0) return;
    const queued = this.pendingBytes;
    this.pendingBytes = [];
    for (const bytes of queued) {
      try {
        this.terminal.write(bytes);
      } catch {
        // Drop only the piece the emulator refused; later frames still flow.
      }
    }
  }

  // -------------------------------------------------------------------------
  // Socket lifecycle
  // -------------------------------------------------------------------------

  private openSocket(create: boolean): void {
    if (this.disposed) return;
    this.ensureXterm();
    this.currentCreate = create;
    const token = getToken();
    if (!token) {
      const info = describeTerminalError("unauthorized");
      this.setState({
        phase: "error",
        code: "unauthorized",
        message: info.message,
        exitCode: null,
        notWriter: false,
        retryable: false,
      });
      return;
    }
    const dimensions = this.knownDimensions();
    const url = buildTerminalSocketUrl({
      apiBase: getApiBaseUrl(),
      sessionId: this.sessionId,
      token,
      terminalId: this.terminalId,
      create,
      cols: dimensions.cols,
      rows: dimensions.rows,
    });
    let socket: WebSocket;
    try {
      socket = new WebSocket(url);
    } catch {
      this.setState({
        phase: "error",
        code: "internal_error",
        message: "The terminal connection could not be established. Try again.",
        exitCode: null,
        notWriter: false,
        retryable: true,
      });
      return;
    }
    this.ws = socket;
    try {
      socket.binaryType = "arraybuffer";
    } catch {
      // ignore
    }
    socket.onopen = () => {
      if (this.ws !== socket || this.disposed) return;
    };
    socket.onmessage = (event: MessageEvent) => {
      if (this.ws !== socket || this.disposed) return;
      const data = event.data;
      this.enqueueIncoming(() => this.handleIncoming(socket, data));
    };
    socket.onclose = () => {
      this.handleSocketClosed(socket);
    };
    socket.onerror = () => {
      // Never surface the raw event; the close that follows carries the
      // temporary-disconnect state (or a named error frame already set one).
    };
    this.lastSentCols = 0;
    this.lastSentRows = 0;
    this.setState({
      phase: "connecting",
      code: null,
      message: null,
      exitCode: null,
      notWriter: false,
      retryable: false,
    });
  }

  /** Reconnect / Take control: attach-only, newest attachment owns input. */
  reconnect(): void {
    if (this.disposed) return;
    this.discardSocket(this.ws);
    this.openSocket(false);
  }

  /** Retry after a named retryable error. */
  retry(): void {
    if (this.disposed) return;
    this.discardSocket(this.ws);
    const create = !this.everReady && this.freshId;
    this.openSocket(create);
  }

  private enqueueIncoming(task: () => void | Promise<void>): void {
    this.incomingChain = this.incomingChain
      .then(async () => {
        if (this.disposed) return;
        await task();
      })
      .catch(() => {
        // A malformed frame or failed write must not break later frames.
      });
  }

  private async handleIncoming(
    socket: WebSocket,
    data: unknown,
  ): Promise<void> {
    if (this.ws !== socket || this.disposed) return;
    if (typeof data === "string") {
      this.handleTextMessage(socket, data);
      return;
    }
    const bytes = await binaryMessageBytes(data);
    if (!bytes || this.disposed || this.ws !== socket) return;
    this.writeBytes(bytes);
  }

  private handleTextMessage(socket: WebSocket, text: string): void {
    if (this.ws !== socket || this.disposed) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      return;
    }
    const message = envelope(parsed);
    if (!message) return;
    switch (message.type) {
      case "ready": {
        const hadReady = this.everReady;
        const shouldReset = !this.currentCreate || hadReady;
        this.everReady = true;
        if (shouldReset) this.resetScreen();
        const readyCols = positiveInt(message.cols);
        const readyRows = positiveInt(message.rows);
        if (readyCols !== null && readyRows !== null) {
          this.currentCols = readyCols;
          this.currentRows = readyRows;
        }
        this.setState({
          phase: "connected",
          code: null,
          message: null,
          exitCode: null,
          notWriter: false,
          retryable: false,
        });
        const fitted = this.fitScreen();
        if (fitted) {
          this.currentCols = fitted.cols;
          this.currentRows = fitted.rows;
        } else {
          // No measurable box yet (hidden tab, xterm still loading): the next
          // resize must re-send the fitted dimensions (Issue #766).
          this.needsRefit = true;
        }
        this.lastSentCols = 0;
        this.lastSentRows = 0;
        this.sendResize(true);
        return;
      }
      case "exit": {
        const code = integerOrNull(message.code);
        this.setState({
          phase: "exited",
          code: null,
          message: null,
          exitCode: code,
          notWriter: false,
          retryable: false,
        });
        this.discardSocket(socket);
        return;
      }
      case "error": {
        const code =
          typeof message.code === "string" && message.code
            ? message.code
            : "internal_error";
        if (code === "not_writer") {
          this.setState({ notWriter: true });
          return;
        }
        const info = describeTerminalError(code);
        if (info.unavailable) {
          this.setState({
            phase: "unavailable",
            code,
            message: info.message,
            exitCode: null,
            notWriter: false,
            retryable: false,
          });
        } else {
          this.setState({
            phase: "error",
            code,
            message: info.message,
            exitCode: null,
            notWriter: false,
            retryable: info.retryable,
          });
        }
        this.discardSocket(socket);
        return;
      }
      default:
        return;
    }
  }

  private handleSocketClosed(socket: WebSocket): void {
    if (this.disposed || this.ws !== socket) return;
    this.ws = null;
    const phase = this.state.phase;
    if (
      phase === "exited" ||
      phase === "unavailable" ||
      phase === "error"
    ) {
      return;
    }
    this.setState({
      phase: "disconnected",
      code: null,
      message: DISCONNECTED_MESSAGE,
      exitCode: null,
      notWriter: false,
      retryable: false,
    });
  }

  /** Drop the socket without letting its close fire any state transition. */
  private discardSocket(socket: WebSocket | null): void {
    if (!socket) return;
    if (this.ws === socket) this.ws = null;
    socket.onopen = null;
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    try {
      socket.close();
    } catch {
      // ignore
    }
  }

  // -------------------------------------------------------------------------
  // Control frames
  // -------------------------------------------------------------------------

  /**
   * Type one command into this terminal as if the user had, followed by
   * Enter (Issue #770 — "Run in terminal" on a fallback command).
   *
   * Returns false and sends nothing when the terminal is not connected,
   * another attachment owns input (`notWriter`), the socket is closed or
   * the text is blank.  This is the user's own keystroke in their own
   * shell: nothing is run on their behalf and nothing is retried.
   */
  runCommand(text: string): boolean {
    if (this.disposed) return false;
    if (this.state.phase !== "connected" || this.state.notWriter) {
      return false;
    }
    const trimmed = String(text ?? '').replace(/[\r\n]+$/g, '');
    if (!trimmed.trim()) return false;
    if (!this.ws || this.ws.readyState !== WS_OPEN) return false;
    return this.sendJson({
      type: "input",
      data: encodeTerminalInput(`${trimmed}\r`),
    });
  }

  private sendJson(payload: Record<string, unknown>): boolean {
    const socket = this.ws;
    if (!socket || socket.readyState !== WS_OPEN) return false;
    try {
      socket.send(JSON.stringify(payload));
      return true;
    } catch {
      return false;
    }
  }

  private handleTerminalData(data: string): void {
    if (!data || this.disposed) return;
    if (this.state.phase !== "connected" || this.state.notWriter) return;
    this.sendJson({ type: "input", data: encodeTerminalInput(data) });
  }

  private sendResize(force: boolean): void {
    if (this.state.phase !== "connected") return;
    if (!this.ws || this.ws.readyState !== WS_OPEN) return;
    const { cols, rows } = this.knownDimensions();
    if (!force && cols === this.lastSentCols && rows === this.lastSentRows) {
      return;
    }
    if (this.sendJson({ type: "resize", cols, rows })) {
      this.lastSentCols = cols;
      this.lastSentRows = rows;
    }
  }

  // -------------------------------------------------------------------------
  // Explicit tab close / replacement
  // -------------------------------------------------------------------------

  /**
   * Tab close (chip or tab.close()).  Returns false when the close frame could
   * not be sent (closed/disconnected transport) so the caller can show the
   * cleanup failure instead of leaving a silent orphan.
   */
  closeFromTab(): boolean {
    if (this.disposed) return true;
    const phase = this.state.phase;
    if (phase === "exited" || phase === "unavailable") {
      this.disposeResources();
      return true;
    }
    if (phase === "error" && !this.everReady) {
      this.disposeResources();
      return true;
    }
    const socket = this.ws;
    let ok = false;
    if (socket && socket.readyState === WS_OPEN) {
      try {
        socket.send(JSON.stringify({ type: "close" }));
        ok = true;
      } catch {
        ok = false;
      }
      this.discardSocket(socket);
    } else if (socket && socket.readyState === WS_CONNECTING) {
      this.closeOnceOpen(socket);
      ok = true;
    } else {
      ok = false;
    }
    this.disposeResources();
    return ok;
  }

  private closeOnceOpen(socket: WebSocket): void {
    if (this.ws === socket) this.ws = null;
    socket.onopen = () => {
      try {
        socket.send(JSON.stringify({ type: "close" }));
      } catch {
        // The connection never came up; no process was allocated.
      }
      try {
        socket.close();
      } catch {
        // ignore
      }
    };
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
  }

  /** Replace this tab's terminal in place: best-effort close, then dispose. */
  release(): void {
    if (this.disposed) return;
    const socket = this.ws;
    if (socket && socket.readyState === WS_OPEN) {
      try {
        socket.send(JSON.stringify({ type: "close" }));
      } catch {
        // best effort
      }
    } else if (socket && socket.readyState === WS_CONNECTING) {
      this.closeOnceOpen(socket);
      this.disposeResources();
      return;
    }
    this.discardSocket(socket);
    this.disposeResources();
  }

  private disposeResources(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.unobserveContainer();
    this.removeScreenFromParent();
    try {
      this.dataDisposable?.dispose();
    } catch {
      // ignore
    }
    this.dataDisposable = null;
    try {
      this.fitAddon?.dispose();
    } catch {
      // ignore
    }
    try {
      this.terminal?.dispose();
    } catch {
      // ignore
    }
    this.terminal = null;
    this.fitAddon = null;
    this.screenEl = null;
    this.container = null;
    this.pendingBytes = [];
    this.xtermOpened = false;
    this.ws = null;
  }
}

// ---------------------------------------------------------------------------
// Module-level registry keyed by terminal identity
// ---------------------------------------------------------------------------

const sessions = new Map<string, TerminalSession>();

export function getTerminalSession(
  terminalId: string,
  sessionId: string,
): TerminalSession {
  let session = sessions.get(terminalId);
  if (session && session.sessionId !== sessionId) {
    sessions.delete(terminalId);
    session.release();
    session = undefined;
  }
  if (!session) {
    session = new TerminalSession(terminalId, sessionId);
    sessions.set(terminalId, session);
  }
  return session;
}

/**
 * The live session of one terminal, or null when there is none
 * (Issue #770).  Unlike `getTerminalSession` this never creates one:
 * typing a command into a terminal that is not open must fail instead
 * of allocating a hidden shell.
 */
export function peekTerminalSession(
  terminalId: string,
): TerminalSession | null {
  return sessions.get(terminalId) ?? null;
}

/**
 * Explicit tab close.  Sends `close` when the socket is open, arranges it for
 * a connecting socket, and returns false when no cleanup frame could be sent.
 */
export function closeTerminalSession(terminalId: string): boolean {
  const session = sessions.get(terminalId);
  if (!session) return false;
  sessions.delete(terminalId);
  return session.closeFromTab();
}

/** Replace a tab in place / test teardown: best-effort cleanup, no notice. */
export function releaseTerminalSession(terminalId: string): void {
  const session = sessions.get(terminalId);
  if (!session) return;
  sessions.delete(terminalId);
  session.release();
}

/** Test seam: drop every session without leaving sockets or watchers behind. */
export function resetTerminalSessionsForTests(): void {
  for (const session of sessions.values()) session.release();
  sessions.clear();
}
