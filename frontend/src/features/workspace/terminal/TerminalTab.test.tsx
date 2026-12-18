// =============================================================================
// Workspace terminal tab tests (Issue #738)
// =============================================================================
// Acceptance coverage against a mock WebSocket and mocked @xterm modules:
// create/identity, input encoding, output replay/writes, resize, exit,
// reload reattach, unavailable, close, not_writer/Take control, named errors,
// temporary disconnect/Reconnect, rename and rail collapse survival.
// =============================================================================

import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { message } from "antd";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { setToken } from "../../../services/api";
import {
  railLayoutKey,
  saveRailLayout,
} from "../rail/layout";
import { tabInstanceId } from "../rail/paramsKey";
import { getSessionRailStore } from "../rail/store";
import { WorkspaceRail } from "../rail/WorkspaceRail";
import { resetTerminalIdentityForTests } from "./identity";
import { encodeTerminalInput } from "./protocol";
import { resetTerminalSessionsForTests } from "./sessionManager";
import { resetXtermLoaderForTests } from "./xtermLoader";

const xtermMocks = vi.hoisted(() => {
  class MockTerminal {
    static instances: MockTerminal[] = [];
    cols = 80;
    rows = 24;
    writes: Uint8Array[] = [];
    dataHandlers: Array<(data: string) => void> = [];
    resetCount = 0;
    disposed = false;
    opened = false;
    parent: HTMLElement | null = null;
    options: Record<string, unknown>;

    constructor(options: Record<string, unknown> = {}) {
      this.options = options;
      MockTerminal.instances.push(this);
    }

    loadAddon(addon: {
      activate?: (terminal: MockTerminal) => void;
      dispose?: () => void;
    }): void {
      addon.activate?.(this);
    }

    open(parent: HTMLElement): void {
      this.opened = true;
      this.parent = parent;
    }

    onData(handler: (data: string) => void): { dispose: () => void } {
      this.dataHandlers.push(handler);
      return { dispose: () => {} };
    }

    write(data: Uint8Array | string): void {
      this.writes.push(
        typeof data === "string" ? new TextEncoder().encode(data) : data,
      );
    }

    reset(): void {
      this.resetCount += 1;
    }

    clear(): void {
      this.resetCount += 1;
    }

    dispose(): void {
      this.disposed = true;
    }

    emitData(data: string): void {
      for (const handler of [...this.dataHandlers]) handler(data);
    }
  }

  class MockFitAddon {
    static instances: MockFitAddon[] = [];
    terminal: MockTerminal | null = null;
    proposed: { cols: number; rows: number } | undefined = undefined;
    fitCount = 0;
    disposed = false;

    constructor() {
      MockFitAddon.instances.push(this);
    }

    activate(terminal: MockTerminal): void {
      this.terminal = terminal;
    }

    fit(): void {
      this.fitCount += 1;
      if (this.terminal && this.proposed) {
        this.terminal.cols = this.proposed.cols;
        this.terminal.rows = this.proposed.rows;
      }
    }

    proposeDimensions(): { cols: number; rows: number } | undefined {
      return this.proposed;
    }

    dispose(): void {
      this.disposed = true;
    }
  }

  return { MockTerminal, MockFitAddon };
});

vi.mock("@xterm/xterm", () => ({ Terminal: xtermMocks.MockTerminal }));
vi.mock("@xterm/addon-fit", () => ({ FitAddon: xtermMocks.MockFitAddon }));

const workspaceMocks = vi.hoisted(() => ({
  getWorkspace: vi.fn(),
  testWorkspace: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => workspaceMocks);

function connection(overrides: Record<string, unknown> = {}) {
  return {
    id: "conn-1",
    tenant_id: "tenant-1",
    owner_user_id: null,
    name: "MyBox",
    host: "devbox.local",
    port: 22,
    ssh_user: "phalo",
    root_path: "/srv/repo",
    host_key_fingerprint: null,
    enabled: true,
    review_mode: "destructive",
    max_session_access: "workspace",
    shared: false,
    can_manage: true,
    has_credential: true,
    credential_fingerprint: null,
    last_used_at: null,
    last_error: null,
    helper_version: "1.0.0",
    helper_protocol: "phub-remote/3",
    helper_sha256: null,
    helper_installed_at: null,
    helper_checked_at: null,
    helper_expected_version: "1.0.0",
    helper_expected_protocol: "phub-remote/3",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  readonly url: string;
  readyState = 0;
  binaryType: BinaryType = "blob";
  sent: string[] = [];
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.({} as Event);
  }

  send(data: string): void {
    if (this.readyState !== 1) throw new Error("socket is not open");
    this.sent.push(data);
  }

  close(): void {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.onclose?.({} as CloseEvent);
  }

  message(data: unknown): void {
    this.onmessage?.({ data } as MessageEvent);
  }

  serverClose(): void {
    this.readyState = 3;
    this.onclose?.({} as CloseEvent);
  }
}

const originals = {
  WebSocket: (globalThis as unknown as { WebSocket?: typeof WebSocket })
    .WebSocket,
};

let sessionCounter = 0;

function nextSession(): string {
  sessionCounter += 1;
  return `terminal-test-${sessionCounter}`;
}

function renderRail(sessionId: string) {
  return render(
    <WorkspaceRail
      sessionId={sessionId}
      workspaceConnectionId="conn-1"
      workspaceName="MyBox"
      workspacePath="app"
    />,
  );
}

function openTerminal(sessionId: string) {
  const store = getSessionRailStore(sessionId);
  const id = store.openTab("terminal");
  if (!id) throw new Error("terminal tab did not open");
  return { store, id };
}

async function waitForSocket(index = 0): Promise<MockWebSocket> {
  await waitFor(() =>
    expect(MockWebSocket.instances.length).toBeGreaterThan(index),
  );
  return MockWebSocket.instances[index]!;
}

async function sendServerText(
  ws: MockWebSocket,
  payload: Record<string, unknown>,
): Promise<void> {
  await act(async () => {
    ws.message(JSON.stringify(payload));
    await Promise.resolve();
    await Promise.resolve();
  });
}

function sentFrames(ws: MockWebSocket): Array<Record<string, unknown>> {
  return ws.sent.map(
    (raw) => JSON.parse(raw) as Record<string, unknown>,
  );
}

async function openAndReady(
  ws: MockWebSocket,
  terminalId?: string,
): Promise<void> {
  act(() => {
    ws.open();
  });
  await sendServerText(ws, {
    type: "ready",
    terminal_id: terminalId ?? "",
    cols: 80,
    rows: 24,
  });
  await waitFor(() =>
    expect(screen.queryByTestId("terminal-status")).not.toBeInTheDocument(),
  );
}

async function waitForScreen(): Promise<InstanceType<typeof xtermMocks.MockTerminal>> {
  await waitFor(() =>
    expect(xtermMocks.MockTerminal.instances.length).toBeGreaterThan(0),
  );
  return xtermMocks.MockTerminal.instances[0]!;
}

// jsdom has no layout: every element reports a 0x0 box, which the fit guard
// (Issue #766) rightly refuses to fit against.  Give the suite a measurable
// default box; a test shrinks one element to 0x0 with Object.defineProperty.
const LAYOUT_WIDTH = 800;
const LAYOUT_HEIGHT = 600;

beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() {
      return LAYOUT_WIDTH;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", {
    configurable: true,
    get() {
      return LAYOUT_HEIGHT;
    },
  });
});

beforeEach(() => {
  localStorage.clear();
  setToken("test+jwt/=");
  resetTerminalIdentityForTests();
  resetTerminalSessionsForTests();
  resetXtermLoaderForTests();
  xtermMocks.MockTerminal.instances.length = 0;
  xtermMocks.MockFitAddon.instances.length = 0;
  MockWebSocket.instances.length = 0;
  (globalThis as unknown as { WebSocket: typeof WebSocket }).WebSocket =
    MockWebSocket as unknown as typeof WebSocket;
  workspaceMocks.getWorkspace.mockReset();
  workspaceMocks.getWorkspace.mockResolvedValue(connection());
  workspaceMocks.testWorkspace.mockReset();
});

afterEach(() => {
  cleanup();
  resetTerminalSessionsForTests();
  setToken(null);
  resetTerminalIdentityForTests();
  localStorage.clear();
});

afterAll(() => {
  (globalThis as unknown as { WebSocket?: typeof WebSocket }).WebSocket =
    originals.WebSocket;
  // Drop the suite's layout stub so the Element.prototype getters (0x0) are
  // back for every other file.
  delete (HTMLElement.prototype as unknown as Record<string, unknown>)
    .clientWidth;
  delete (HTMLElement.prototype as unknown as Record<string, unknown>)
    .clientHeight;
});

describe("Workspace terminal — allocation identity", () => {
  it("writes a UUID before allocation and connects with create=1", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const savedId = store.getSnapshot().tabs[0]!.params.terminalId;

    expect(typeof savedId).toBe("string");
    expect(savedId).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    );
    // No socket exists yet: the identity is chosen before allocation.
    expect(MockWebSocket.instances).toHaveLength(0);

    renderRail(sessionId);
    const ws = await waitForSocket();
    const url = new URL(ws.url);

    expect(url.protocol).toBe("ws:");
    expect(url.pathname).toBe(
      `/api/workspace/sessions/${sessionId}/terminal`,
    );
    expect(url.searchParams.get("terminal_id")).toBe(savedId);
    expect(url.searchParams.get("create")).toBe("1");
    expect(url.searchParams.get("token")).toBe("test+jwt/=");
    expect(url.searchParams.get("cols")).toBeTruthy();
    expect(url.searchParams.get("rows")).toBeTruthy();
  });

  it("opens a second tab with a fresh identity, and an explicit id focuses it", () => {
    const sessionId = nextSession();
    const store = getSessionRailStore(sessionId);
    const first = store.openTab("terminal");
    const second = store.openTab("terminal", {});
    expect(first).not.toBeNull();
    expect(second).not.toBeNull();
    expect(second).not.toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(2);

    const firstParams = store.getSnapshot().tabs[0]!.params;
    const again = store.openTab("terminal", firstParams);
    expect(again).toBe(first);
    expect(store.getSnapshot().tabs).toHaveLength(2);
  });
});

describe("Workspace terminal — input, output and resize", () => {
  it("encodes typed input, including Tab and Ctrl-C, as base64", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;

    act(() => {
      terminal.emitData("ls -la\r");
      terminal.emitData("\t");
      terminal.emitData("\x03");
    });

    const inputs = sentFrames(ws).filter((frame) => frame.type === "input");
    expect(inputs).toEqual([
      { type: "input", data: encodeTerminalInput("ls -la\r") },
      { type: "input", data: encodeTerminalInput("\t") },
      { type: "input", data: encodeTerminalInput("\x03") },
    ]);
  });

  it("writes binary output frames to xterm in order without dropping the tail", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;

    await act(async () => {
      ws.message(new Uint8Array([104, 105]).buffer);
      ws.message(new Uint8Array([33, 10]));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() => expect(terminal.writes).toHaveLength(2));
    expect(Array.from(terminal.writes[0]!)).toEqual([104, 105]);
    expect(Array.from(terminal.writes[1]!)).toEqual([33, 10]);
  });

  it("fits and sends a resize frame when the container changes", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);

    // A ready message always sends the current dimensions first.
    await waitFor(() =>
      expect(
        sentFrames(ws).some(
          (frame) =>
            frame.type === "resize" &&
            frame.cols === 80 &&
            frame.rows === 24,
        ),
      ).toBe(true),
    );

    const fit = xtermMocks.MockFitAddon.instances[0]!;
    fit.proposed = { cols: 110, rows: 35 };
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });

    await waitFor(() =>
      expect(
        sentFrames(ws).some(
          (frame) =>
            frame.type === "resize" &&
            frame.cols === 110 &&
            frame.rows === 35,
        ),
      ).toBe(true),
    );
  });
});

describe("Workspace terminal — exit and New terminal", () => {
  it("shows the exit code and New terminal without reconnecting", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);

    await sendServerText(ws, { type: "exit", code: 1 });

    const exitBar = await screen.findByTestId("terminal-exit");
    expect(exitBar).toHaveTextContent("Exit code: 1");
    expect(screen.getByTestId("terminal-new")).toHaveTextContent(
      "New terminal",
    );
    // No automatic reconnect or allocation.
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(screen.getByTestId("terminal-screen")).toBeInTheDocument();
  });

  it("New terminal replaces the identity in place and allocates a fresh one", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const oldId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, oldId);
    await sendServerText(ws, { type: "exit", code: 0 });
    await screen.findByTestId("terminal-exit");

    await user.click(screen.getByTestId("terminal-new"));

    await waitFor(() =>
      expect(MockWebSocket.instances).toHaveLength(2),
    );
    const nextId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    expect(nextId).not.toBe(oldId);
    expect(store.getSnapshot().tabs).toHaveLength(1);
    const nextUrl = new URL(MockWebSocket.instances[1]!.url);
    expect(nextUrl.searchParams.get("terminal_id")).toBe(nextId);
    expect(nextUrl.searchParams.get("create")).toBe("1");
  });
});

describe("Workspace terminal — reload / reattach", () => {
  it("reattaches a saved identity without create and never allocates a missing one", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const savedId = "11111111-1111-4111-8111-111111111111";
    const tabId = tabInstanceId("terminal", { terminalId: savedId });
    saveRailLayout(sessionId, {
      expanded: true,
      width: 380,
      activeTabId: tabId,
      tabs: [
        {
          id: tabId,
          kind: "terminal",
          params: { terminalId: savedId },
          title: "Terminal",
          titlePinned: false,
        },
      ],
    });

    renderRail(sessionId);
    const ws = await waitForSocket();
    const url = new URL(ws.url);
    expect(url.searchParams.get("terminal_id")).toBe(savedId);
    expect(url.searchParams.has("create")).toBe(false);

    act(() => {
      ws.open();
    });
    await sendServerText(ws, {
      type: "error",
      code: "terminal_not_found",
      message: "The terminal is no longer available.",
    });

    await waitFor(() =>
      expect(screen.getByTestId("terminal-unavailable")).toBeInTheDocument(),
    );
    // Do not allocate automatically after the saved target is missing.
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(screen.getByTestId("terminal-unavailable")).toHaveTextContent(
      "no longer available",
    );

    await user.click(screen.getByTestId("terminal-new"));
    await waitFor(() =>
      expect(MockWebSocket.instances).toHaveLength(2),
    );
    const nextUrl = new URL(MockWebSocket.instances[1]!.url);
    expect(nextUrl.searchParams.get("create")).toBe("1");
    expect(nextUrl.searchParams.get("terminal_id")).not.toBe(savedId);
  });
});

describe("Workspace terminal — close", () => {
  it("sends close and removes the tab", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;

    await user.click(screen.getByTestId("workspace-tab-close-terminal"));

    expect(store.getSnapshot().tabs).toHaveLength(0);
    expect(screen.queryByTestId("terminal-tab")).not.toBeInTheDocument();
    expect(sentFrames(ws)).toContainEqual({ type: "close" });
    await waitFor(() => expect(terminal.disposed).toBe(true));
  });

  it("shows an error instead of connecting when there is no token", async () => {
    const sessionId = nextSession();
    openTerminal(sessionId);
    setToken(null);
    renderRail(sessionId);

    const panel = await screen.findByTestId("terminal-error");
    expect(panel).toHaveAttribute("data-code", "unauthorized");
    expect(panel).toHaveTextContent("Sign in again");
    expect(MockWebSocket.instances).toHaveLength(0);
  });

  it("reports a cleanup failure instead of silently orphaning the process", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    act(() => {
      ws.serverClose();
    });
    await screen.findByTestId("terminal-disconnected");

    const errorSpy = vi
      .spyOn(message, "error")
      .mockImplementation(
        (() => undefined) as unknown as typeof message.error,
      );
    try {
      await user.click(screen.getByTestId("workspace-tab-close-terminal"));
      expect(store.getSnapshot().tabs).toHaveLength(0);
      expect(errorSpy).toHaveBeenCalledWith(
        expect.stringContaining("Could not close the terminal"),
      );
    } finally {
      errorSpy.mockRestore();
    }
  });
});

describe("Workspace terminal — single writer", () => {
  it("blocks input after not_writer and Take control reattaches without create", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;

    act(() => {
      terminal.emitData("a");
    });
    expect(sentFrames(ws)).toContainEqual({
      type: "input",
      data: encodeTerminalInput("a"),
    });

    await sendServerText(ws, { type: "error", code: "not_writer" });
    const banner = await screen.findByTestId("terminal-not-writer");
    expect(banner).toHaveTextContent("Another window is controlling");
    expect(screen.getByTestId("terminal-take-control")).toHaveTextContent(
      "Take control",
    );

    ws.sent.length = 0;
    act(() => {
      terminal.emitData("blocked");
    });
    expect(
      sentFrames(ws).filter((frame) => frame.type === "input"),
    ).toHaveLength(0);

    await user.click(screen.getByTestId("terminal-take-control"));
    await waitFor(() =>
      expect(MockWebSocket.instances).toHaveLength(2),
    );
    const reattached = MockWebSocket.instances[1]!;
    const url = new URL(reattached.url);
    expect(url.searchParams.get("terminal_id")).toBe(terminalId);
    expect(url.searchParams.has("create")).toBe(false);

    await openAndReady(reattached, terminalId);
    await waitFor(() =>
      expect(
        screen.queryByTestId("terminal-not-writer"),
      ).not.toBeInTheDocument(),
    );
    act(() => {
      terminal.emitData("z");
    });
    expect(sentFrames(reattached)).toContainEqual({
      type: "input",
      data: encodeTerminalInput("z"),
    });
  });
});

describe("Workspace terminal — named errors", () => {
  it("renders the named message instead of a blank terminal and offers Retry", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    act(() => {
      ws.open();
    });
    await sendServerText(ws, {
      type: "error",
      code: "host_unreachable",
      message: "raw transport diagnostic should never appear",
    });

    const panel = await screen.findByTestId("terminal-error");
    expect(panel).toHaveAttribute("data-code", "host_unreachable");
    expect(panel).toHaveTextContent("could not be reached");
    expect(panel).not.toHaveTextContent("raw transport diagnostic");
    expect(screen.getByTestId("terminal-retry")).toBeInTheDocument();
    expect(MockWebSocket.instances).toHaveLength(1);

    await user.click(screen.getByTestId("terminal-retry"));
    await waitFor(() =>
      expect(MockWebSocket.instances).toHaveLength(2),
    );
    const retryUrl = new URL(MockWebSocket.instances[1]!.url);
    expect(retryUrl.searchParams.get("terminal_id")).toBe(terminalId);
    expect(retryUrl.searchParams.get("create")).toBe("1");
  });

  it("shows the terminal_limit allocation failure with Retry", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    act(() => {
      ws.open();
    });
    await sendServerText(ws, {
      type: "error",
      code: "terminal_limit",
      message: "Too many terminals.",
    });

    const panel = await screen.findByTestId("terminal-error");
    expect(panel).toHaveAttribute("data-code", "terminal_limit");
    expect(panel).toHaveTextContent("as many terminals open as it allows");
    expect(screen.getByTestId("terminal-retry")).toBeInTheDocument();
    expect(screen.getByTestId("terminal-new")).toBeInTheDocument();
    expect(terminalId).toBeTruthy();
  });
});

describe("Workspace terminal — temporary disconnect", () => {
  it("keeps the screen, offers Reconnect and reattaches without create", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;
    await act(async () => {
      ws.message(new Uint8Array([111, 107]));
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    await waitFor(() => expect(terminal.writes.length).toBeGreaterThan(0));

    act(() => {
      ws.serverClose();
    });

    const banner = await screen.findByTestId("terminal-disconnected");
    expect(banner).toHaveTextContent("Reconnect");
    expect(screen.getByTestId("terminal-screen")).toBeInTheDocument();
    expect(terminal.disposed).toBe(false);
    // No automatic reconnect.
    expect(MockWebSocket.instances).toHaveLength(1);

    await user.click(screen.getByTestId("terminal-reconnect"));
    await waitFor(() =>
      expect(MockWebSocket.instances).toHaveLength(2),
    );
    const reattached = MockWebSocket.instances[1]!;
    const url = new URL(reattached.url);
    expect(url.searchParams.get("terminal_id")).toBe(terminalId);
    expect(url.searchParams.has("create")).toBe(false);
    // The screen is the same xterm instance and still visible.
    expect(xtermMocks.MockTerminal.instances).toHaveLength(1);
    expect(terminal.disposed).toBe(false);
    expect(screen.getByTestId("terminal-screen")).toBeInTheDocument();
  });
});

describe("Workspace terminal — rail collapse and rename", () => {
  it("collapsing the rail does not close the terminal and remounting keeps the screen", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);
    const terminal = xtermMocks.MockTerminal.instances[0]!;

    await user.click(screen.getByTestId("workspace-rail-collapse"));

    expect(sentFrames(ws).some((frame) => frame.type === "close")).toBe(false);
    expect(ws.readyState).toBe(1);
    expect(terminal.disposed).toBe(false);
    expect(screen.queryByTestId("terminal-tab")).not.toBeInTheDocument();
    expect(screen.queryByTestId("terminal-screen")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("workspace-rail-expand"));
    await waitFor(() =>
      expect(screen.getByTestId("terminal-screen")).toBeInTheDocument(),
    );
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(xtermMocks.MockTerminal.instances).toHaveLength(1);
    expect(terminal.disposed).toBe(false);
    expect(terminal.opened).toBe(true);
    expect(sentFrames(ws).some((frame) => frame.type === "close")).toBe(false);
  });

  it("double-clicking the title renames the tab and persists the title", async () => {
    const user = userEvent.setup();
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    renderRail(sessionId);
    await waitForSocket();
    await waitForScreen();

    await user.dblClick(screen.getByTestId("workspace-tab-title-terminal"));
    const input = screen.getByTestId("workspace-tab-rename-input");
    await user.clear(input);
    await user.type(input, "Build logs{Enter}");

    await waitFor(() =>
      expect(screen.getByTestId("workspace-tab-title-terminal")).toHaveTextContent(
        "Build logs",
      ),
    );
    const tab = store.getSnapshot().tabs[0]!;
    expect(tab.title).toBe("Build logs");
    expect(tab.titlePinned).toBe(true);
    const stored = JSON.parse(
      localStorage.getItem(railLayoutKey(sessionId)) ?? "null",
    ) as { tabs: Array<{ title: string; titlePinned: boolean }> };
    expect(stored.tabs[0]!.title).toBe("Build logs");
    expect(stored.tabs[0]!.titlePinned).toBe(true);
  });
});

// ---------------------------------------------------------------------------
// Layout and fit (Issue #766)
// ---------------------------------------------------------------------------

describe("Workspace terminal — layout and fit", () => {
  it("sits in a non-scrolling fill panel and is not sized by a percentage height", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);

    const root = screen.getByTestId("terminal-tab");
    const panel = root.closest('[role="tabpanel"]') as HTMLElement;
    expect(panel).toBeTruthy();

    // The panel gives the body the whole box and never scrolls it.
    expect(panel.style.overflow).toBe("hidden");
    expect(panel.style.display).toBe("flex");
    expect(panel.style.flexDirection).toBe("column");

    // The body takes its box with flex:1 — no percentage height.
    expect(root.style.display).toBe("flex");
    expect(root.style.flexDirection).toBe("column");
    expect(root.style.height).toBe("");
    expect(root.style.minHeight).toMatch(/^0(px)?$/);
    expect(root.style.flex || root.style.flexGrow).toBeTruthy();
  });

  it("sends no fit and no resize frame while the pane has no measurable box", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);

    const container = screen.getByTestId("terminal-screen-container");
    const fit = xtermMocks.MockFitAddon.instances[0]!;
    // A hidden tab: the pane reports a 0x0 box.
    Object.defineProperty(container, "clientWidth", {
      configurable: true,
      value: 0,
    });
    Object.defineProperty(container, "clientHeight", {
      configurable: true,
      value: 0,
    });

    const fitsBefore = fit.fitCount;
    const resizeFrames = () =>
      sentFrames(ws).filter((frame) => frame.type === "resize");
    const resizesBefore = resizeFrames().length;
    fit.proposed = { cols: 110, rows: 35 };

    act(() => {
      window.dispatchEvent(new Event("resize"));
    });

    expect(fit.fitCount).toBe(fitsBefore);
    expect(resizeFrames()).toHaveLength(resizesBefore);

    // The box becomes measurable again: one resize frame, with the fit.
    Object.defineProperty(container, "clientWidth", {
      configurable: true,
      value: LAYOUT_WIDTH,
    });
    Object.defineProperty(container, "clientHeight", {
      configurable: true,
      value: LAYOUT_HEIGHT,
    });
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });

    await waitFor(() =>
      expect(
        resizeFrames().filter(
          (frame) => frame.cols === 110 && frame.rows === 35,
        ),
      ).toHaveLength(1),
    );
  });

  it("clamps fitted dimensions to the server's 500x200 PTY bound", async () => {
    const sessionId = nextSession();
    const { store } = openTerminal(sessionId);
    const terminalId = String(store.getSnapshot().tabs[0]!.params.terminalId);
    renderRail(sessionId);
    const ws = await waitForSocket();
    await waitForScreen();
    await openAndReady(ws, terminalId);

    const fit = xtermMocks.MockFitAddon.instances[0]!;
    fit.proposed = { cols: 900, rows: 400 };
    act(() => {
      window.dispatchEvent(new Event("resize"));
    });

    await waitFor(() =>
      expect(
        sentFrames(ws).some(
          (frame) =>
            frame.type === "resize" &&
            frame.cols === 500 &&
            frame.rows === 200,
        ),
      ).toBe(true),
    );
    expect(
      sentFrames(ws).filter(
        (frame) =>
          frame.type === "resize" &&
          (Number(frame.cols) > 500 || Number(frame.rows) > 200),
      ),
    ).toEqual([]);
  });
});
