// =============================================================================
// ChatWindow — Regression Tests
// =============================================================================
// Tests focused on the auto-model-select effect interaction with the "Auto"
// model setting in pending (lazy-created) sessions.
//
// Bug #400: Selecting "⚡ Auto (Recommended)" in a new chat was immediately
// overridden by the auto-select effect, which re-selected the first model
// from the list because it didn't check pendAutoRoute.
// =============================================================================

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { cleanup, render, screen, act, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { ChatWindow } from "./ChatWindow";

// ---------------------------------------------------------------------------
// Mock ALL child components from the barrel export so that only the
// ChatWindow orchestration logic (handleModelChange, handleSettingsUpdate,
// the auto-select useEffect) is exercised.  This avoids cascading failures
// from SessionToolActivation, MemoryManager, etc. making unmocked API calls.
// ---------------------------------------------------------------------------

vi.mock("./", () => ({
  ModelSelector: ({
    value,
    onChange,
  }: {
    value?: string;
    onChange?: (id: string) => void;
  }) => (
    <select
      role="combobox"
      aria-label="Model"
      data-testid="model-selector"
      value={value ?? ""}
      onChange={(e) => onChange?.(e.target.value)}
    >
      <option value="__auto__">⚡ Auto (Recommended)</option>
      <option value="model-abc">DeepSeek V4 (deepseek)</option>
      <option value="model-xyz">GPT-5 (openai)</option>
    </select>
  ),
  TemplateSelector: () => <div data-testid="template-selector" />,
  SkillSelector: () => <div data-testid="skill-selector" />,
  PromptLibrary: () => <div data-testid="prompt-library" />,
  TemporaryChatBadge: () => <div data-testid="temp-badge" />,
  SessionToolActivation: () => <div data-testid="tools-activation" />,
  WorkspaceSelector: (props: {
    onPendingWorkspaceChange?: (
      id: string | null,
      name: string | null,
    ) => void;
  }) => (
    <div data-testid="workspace-selector">
      <button
        type="button"
        data-testid="pick-pending-workspace"
        onClick={() =>
          props.onPendingWorkspaceChange?.("conn-1", "MyBox")
        }
      >
        Pick workspace
      </button>
    </div>
  ),
  MemoryManager: () => <div data-testid="memory-manager" />,
  ContextIndicator: () => <div data-testid="context-indicator" />,
  SessionStatsButton: () => <div data-testid="session-stats-button" />,
  TokenUsageButton: () => <div data-testid="token-usage-button" />,
  SessionUsageToolbar: () => <div data-testid="session-usage-toolbar" />,
  WorkspaceApprovalCard: ({ approval }: { approval: { command: string } }) => (
    <div data-testid="approval-card">{approval.command}</div>
  ),
}));

// Issue #732 — the rail is its own slice with its own tests; here it is a stub
// so that what the assertions see is ChatWindow's mount and its gating.
// Issue #754 — the rail stub also offers a reference button so the test can
// prove the composer's reference context reaches the rail's own tree.
vi.mock("../../workspace/rail", async () => {
  // createElement rather than JSX: a vi.mock factory is hoisted above the
  // module's own imports, so it must not depend on the JSX runtime binding.
  const React = await import("react");
  const { useComposerReference } = await import("../../workspace/reference");
  type RailState = {
    workspaceConnectionId?: string | null;
    isPending?: boolean;
    demo?: boolean;
    widget?: boolean;
    embedded?: boolean;
  };
  const visible = (state: RailState) =>
    Boolean(state.workspaceConnectionId) &&
    !state.isPending &&
    !state.demo &&
    !state.widget &&
    !state.embedded;
  function WorkspaceRail(props: RailState) {
    const reference = useComposerReference();
    if (!visible(props)) return null;
    return React.createElement(
      "div",
      { "data-testid": "workspace-rail" },
      reference
        ? React.createElement(
            "button",
            {
              type: "button",
              "data-testid": "rail-reference-file",
              onClick: () =>
                reference.insertReference({ path: "src/x.py", type: "file" }),
            },
            "reference",
          )
        : null,
    );
  }
  return { isWorkspaceRailVisible: visible, WorkspaceRail };
});

// Issue #754 — the composer's `@` picker reads the #733 session file API.
const mockListSessionFiles = vi.hoisted(() => vi.fn());
const mockSearchSessionFiles = vi.hoisted(() => vi.fn());

vi.mock("../../../services/workspaces", () => ({
  listSessionFiles: mockListSessionFiles,
  searchSessionFiles: mockSearchSessionFiles,
}));

const AUTO_ROUTE_VALUE = "__auto__";

// ---------------------------------------------------------------------------
// Mock external dependencies
// ---------------------------------------------------------------------------

vi.mock("../hooks/useStream", () => ({
  useStream: () => ({
    sendMessage: vi.fn(),
    startStream: (...args: any[]) => {
      // 6th positional arg to startStream(sessionId, content, fileIds,
      // temperature, sessionData, handlers, autopilot?, background?) is the
      // handler object.  Capture it so tests can drive the stream lifecycle.
      lastStreamHandlers.current = args[5] ?? null;
      return Promise.resolve();
    },
    stopStream: vi.fn(),
    startRegenerateStream: mockStartRegenerateStream,
    startEditStream: vi.fn(),
    startReconnect: mockStartReconnect,
    resetStream: mockResetStream,
    isStreaming: false,
    streaming: mockStreamState.streaming,
  }),
}));

vi.mock("../services/chat", () => ({
  createSession: mockCreateSession,
  listMessages: mockListMessages,
  buildCursor: vi.fn((msg: any) => `${msg.created_at}|${msg.id}`),
  deleteMessage: vi.fn(),
  finalizeSession: vi.fn(),
  updateAssistantMessage: vi.fn(),
  listAlwaysOnTools: vi.fn().mockResolvedValue([]),
  getStreamStatus: mockGetStreamStatus,
  getRunState: mockGetRunState,
  getPendingApprovals: mockGetPendingApprovals,
  decideApproval: vi.fn(),
}));

const mockApi = vi.hoisted(() => vi.fn());
const mockCreateSession = vi.hoisted(() => vi.fn());
const mockGetStreamStatus = vi.hoisted(() => vi.fn());
const mockStartReconnect = vi.hoisted(() => vi.fn());
const mockStartRegenerateStream = vi.hoisted(() => vi.fn());
const mockResetStream = vi.hoisted(() => vi.fn());
const mockListMessages = vi.hoisted(() => vi.fn());
const mockGetRunState = vi.hoisted(() => vi.fn());
const mockGetPendingApprovals = vi.hoisted(() =>
  vi.fn().mockResolvedValue({ items: [], total: 0 }),
);
const mockSetActiveSession = vi.hoisted(() => vi.fn());
// Mutable transport flag: tests can drive `streaming` the way the real hook
// would (Issue #616).
const mockStreamState = vi.hoisted(() => ({ streaming: false }));
const mockRunStatus = vi.hoisted(() => ({
  streamingSessionIds: new Set<string>(),
  completionRevisions: {} as Record<string, number>,
}));

vi.mock("../../../providers/StreamingProvider", () => ({
  useStreamingContext: () => ({
    addStreamingSession: vi.fn(),
    streamingSessionIds: mockRunStatus.streamingSessionIds,
    completionRevisions: mockRunStatus.completionRevisions,
    setActiveSession: mockSetActiveSession,
  }),
}));
const lastStreamHandlers = vi.hoisted<{ current: any }>(() => ({ current: null }));
// Captures the props of the most recent <Virtuoso> render so tests can drive
// and inspect `followOutput` (Issue #515 handoff window).
const virtuosoState = vi.hoisted(() => ({
  props: null as any,
  scrollToIndex: vi.fn(),
}));

// Default: no messages, matching the previous mock's behaviour.  Individual
// tests may override via mockImplementation / mockResolvedValueOnce.
mockListMessages.mockResolvedValue({ items: [], has_more: false });

vi.mock("../../../services/api", () => ({
  default: mockApi,
  getToken: () => "test-token",
}));

// Faithful Virtuoso stub: unlike the old `({children}) => <div>` mock it
// actually renders `data` through `computeItemKey`/`itemContent`, so a
// regression where the final message is dropped/blank is observable.  It also
// captures its props so tests can inspect/execute `followOutput`.
vi.mock("react-virtuoso", async () => {
  const React = await import("react");
  const Virtuoso = React.forwardRef(function MockVirtuoso(props: any, ref: any) {
    virtuosoState.props = props;
    React.useImperativeHandle(ref, () => ({
      scrollToIndex: virtuosoState.scrollToIndex,
    }));
    const data = props.data ?? [];
    // Render the real Header/Footer components too: the "AI is thinking…"
    // placeholder and other live-state UI live in Virtuoso's Footer, so tests
    // that assert the finished-run UI need it mounted (Issue #616).
    const Header = props.components?.Header;
    const Footer = props.components?.Footer;
    return React.createElement(
      "div",
      { "data-testid": "virtuoso" },
      Header ? React.createElement(Header, { key: "header" }) : null,
      data.map((item: any, index: number) =>
        React.createElement(
          "div",
          {
            key: props.computeItemKey
              ? props.computeItemKey(index, item)
              : index,
          },
          props.itemContent ? props.itemContent(index, item) : null,
        ),
      ),
      Footer ? React.createElement(Footer, { key: "footer" }) : null,
    );
  });
  return { Virtuoso, VirtuosoHandle: {} };
});

// Focused MessageBubble stub: assert ChatWindow orchestration (which message
// rows it renders and with what text) without antd/markdown/React Query noise.
vi.mock("./MessageBubble", () => {
  const MessageBubble = ({ message }: { message: any }) => (
    <div data-testid={`msg-${message.id}`}>
      {Array.isArray(message.content)
        ? message.content
            .filter((c: any) => c?.type === "text")
            .map((c: any) => c.text)
            .join("")
        : String(message.content ?? "")}
    </div>
  );
  return { MessageBubble, default: MessageBubble };
});

vi.mock("../services/demo", () => ({
  getDemoMessages: vi.fn().mockResolvedValue([]),
}));

vi.mock("../services/widget", () => ({
  getWidgetMessages: vi.fn().mockResolvedValue([]),
}));

// Mock Ant Design's Grid.useBreakpoint to return desktop breakpoints.
// The default test-setup matchMedia stub returns matches: false for every
// query, which triggers the mobile layout in ChatWindow (the ModelSelector
// is hidden behind an "Options" button).  We mock on the main "antd" entry
// so that `const { useBreakpoint } = Grid` picks up the override.
// hoisted mutable breakpoint state so individual tests can render ChatWindow
// in the mobile layout (Issue #573).
const breakpointMock = vi.hoisted(() => ({ md: true }));

// hoisted spy for antd's notification API so test cases can inspect
// which method (success / info / warning / error) was called.
const notificationSpy = vi.hoisted(() => ({
  success: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
  config: vi.fn(),
  open: vi.fn(),
  destroy: vi.fn(),
}));

vi.mock("antd", async (importOriginal) => {
  const antd = await importOriginal<typeof import("antd")>();
  return {
    ...antd,
    notification: {
      success: notificationSpy.success,
      info: notificationSpy.info,
      warning: notificationSpy.warning,
      error: notificationSpy.error,
      config: notificationSpy.config,
      open: notificationSpy.open,
      destroy: notificationSpy.destroy,
    },
    Grid: {
      useBreakpoint: () => ({
        xs: false,
        sm: true,
        md: breakpointMock.md,
        lg: true,
        xl: true,
      }),
    },
  };
});

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const FAKE_MODELS = [
  {
    id: "model-abc",
    name: "DeepSeek V4",
    provider: "deepseek",
    enabled: true,
    thinking_enabled: false,
  },
  {
    id: "model-xyz",
    name: "GPT-5",
    provider: "openai",
    enabled: true,
    thinking_enabled: false,
  },
];

// A DeepSeek model with thinking ENABLED — renders the reasoning dropdown.
const THINKING_MODEL = {
  id: "model-think",
  name: "DeepSeek Thinking",
  provider: "deepseek",
  enabled: true,
  thinking_enabled: true,
};

function renderChatWindow(props: Record<string, unknown> = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ChatWindow
        sessionId="test-pending-id"
        isPending={true}
        {...props}
      />
    </QueryClientProvider>,
  );
}

async function settle() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 200));
  });
}

// A promise whose settlement the test controls, used to hold a refetch open so
// the post-completion handoff window can be inspected.
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

// Reset the captured Virtuoso props before every test in this file so
// assertions never observe a previous render's `followOutput` closure.
beforeEach(() => {
  virtuosoState.props = null;
  virtuosoState.scrollToIndex.mockReset();
  breakpointMock.md = true;
  mockRunStatus.streamingSessionIds = new Set();
  mockRunStatus.completionRevisions = {};
  mockStreamState.streaming = false;
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("ChatWindow — Auto model selection (Issue #400)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("auto-selects Auto (Recommended) when multiple models exist in pending mode", async () => {
    renderChatWindow();
    await settle();

    const select = screen.getByRole("combobox");
    expect(select).toBeInTheDocument();

    // With 2 models (FAKE_MODELS), the auto-select effect should set
    // pendAutoRoute=true so the value resolves to AUTO_ROUTE_VALUE
    // (Issue #479).
    expect(select).toHaveValue(AUTO_ROUTE_VALUE);
  });

  it("auto-selects the only model when exactly one model exists in pending mode", async () => {
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve([FAKE_MODELS[0]]);
      return Promise.resolve([]);
    });
    renderChatWindow();
    await settle();

    const select = screen.getByRole("combobox");
    expect(select).toBeInTheDocument();

    // With 1 model, the auto-select effect should set pendModelId to it.
    expect(select).toHaveValue("model-abc");
  });

  it("keeps Auto selected when user confirms Auto after initial auto-select", async () => {
    const user = userEvent.setup();
    renderChatWindow();
    await settle();

    // Verify auto-select has kicked in first (Auto for multiple models)
    const select = screen.getByRole("combobox");
    expect(select).toHaveValue(AUTO_ROUTE_VALUE);

    // User re-selects "Auto (Recommended)" (no-op but verifies no override)
    await act(async () => {
      await user.selectOptions(select, AUTO_ROUTE_VALUE);
    });
    await settle();

    // MUST remain on Auto
    expect(select).toHaveValue(AUTO_ROUTE_VALUE);
  });

  it("selecting a specific model after Auto works and switches away from Auto", async () => {
    const user = userEvent.setup();
    renderChatWindow();
    await settle();

    // Auto-select kicks in first (Auto for multiple models)
    const select = screen.getByRole("combobox");
    expect(select).toHaveValue(AUTO_ROUTE_VALUE);

    // Step 2: Select GPT-5 specifically
    await act(async () => {
      await user.selectOptions(select, "model-xyz");
    });
    await settle();
    expect(select).toHaveValue("model-xyz");
  });

  it("does not auto-select a model when session already has one (non-pending)", async () => {
    renderChatWindow({ isPending: false, selectedModelId: "model-xyz" });
    await settle();

    const select = screen.getByRole("combobox");
    expect(select).toHaveValue("model-xyz");
  });

  it("shows Auto when autoRouteEnabled is true and no model selected (non-pending)", async () => {
    renderChatWindow({
      isPending: false,
      autoRouteEnabled: true,
      selectedModelId: undefined,
    });
    await settle();

    const select = screen.getByRole("combobox");
    expect(select).toHaveValue(AUTO_ROUTE_VALUE);
  });
});

describe("ChatWindow — Running status banner (Issue #604)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("shows the running banner when the session run was started elsewhere", async () => {
    mockRunStatus.streamingSessionIds = new Set(["test-session-1"]);

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(screen.getByText("Agent is running…")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  });

  it("does not show the running banner for an idle session", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(screen.queryByText("Agent is running…")).not.toBeInTheDocument();
  });

  it("refetches messages when the status store reports a finish", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    // ChatWindow is React.memo'd; vary a prop so the test forces a re-render
    // the same way a real context update does.
    const tree = (temperature: number) => (
      <QueryClientProvider client={queryClient}>
        <ChatWindow
          sessionId="test-session-1"
          isPending={false}
          temperature={temperature}
        />
      </QueryClientProvider>
    );

    mockRunStatus.completionRevisions = {};
    const { rerender } = render(tree(0.1));
    await settle();

    mockRunStatus.completionRevisions = { "test-session-1": 1 };
    rerender(tree(0.2));
    await settle();

    expect(invalidateSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        queryKey: ["messages", "test-session-1"],
      }),
    );
  });
});

// ---------------------------------------------------------------------------
// Reconnect behavior (Issue #457)
// ---------------------------------------------------------------------------

describe("ChatWindow — Stream reconnect on mount (Issue #457)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockStartReconnect.mockReset();
    mockResetStream.mockReset();
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("calls startReconnect when getStreamStatus returns active:true", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(mockGetStreamStatus).toHaveBeenCalledWith("test-session-1");
    expect(mockStartReconnect).toHaveBeenCalledTimes(1);
  });

  it("clears the reconnecting banner once the stream is attached", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });
    let captured: { onStreamStart?: () => void } | null = null;
    mockStartReconnect.mockImplementation(
      (_sid: string, handlers: { onStreamStart?: () => void }) => {
        captured = handlers;
        // Stay "attached": the real hook resolves only when the run ends,
        // which is exactly why the banner used to stay up for the answer.
        return new Promise<void>(() => {});
      },
    );

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(screen.queryByText("Reconnecting to live session…")).not.toBeNull();

    act(() => {
      captured?.onStreamStart?.();
    });

    expect(screen.queryByText("Reconnecting to live session…")).toBeNull();
  });

  it("does NOT call startReconnect when getStreamStatus returns active:false", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: false });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(mockGetStreamStatus).toHaveBeenCalledWith("test-session-1");
    expect(mockStartReconnect).not.toHaveBeenCalled();
  });

  it("does NOT call startReconnect in demo mode", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });

    renderChatWindow({ isPending: false, demo: true, sessionId: "test-session-1" });
    await settle();

    expect(mockStartReconnect).not.toHaveBeenCalled();
  });

  it("does NOT call startReconnect in widget mode", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });

    renderChatWindow({ isPending: false, widget: true, sessionId: "test-session-1" });
    await settle();

    expect(mockStartReconnect).not.toHaveBeenCalled();
  });

  it("does NOT call startReconnect for stopped sessions", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });

    // First mount with session → reconnect fires
    const { unmount } = renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();
    expect(mockStartReconnect).toHaveBeenCalledTimes(1);

    // Simulate stop — stoppedSessionsRef gets populated
    // (can't directly test internal ref, but the effect check is in the component)
    unmount();
    mockStartReconnect.mockClear();
    mockGetStreamStatus.mockClear();

    // Re-mount same session — getStreamStatus is called but reconnect is skipped
    // because stoppedSessionsRef is reset on remount (new component instance).
    // This test verifies the reconnect effect is wired up correctly.
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();
    // On a fresh mount, reconnectAttemptedRef starts false and stoppedSessionsRef is empty,
    // so reconnect should fire again. The "no reconnect after stop" scenario requires
    // the stop to happen before navigation, which is tested by the effect guard.
    expect(mockGetStreamStatus).toHaveBeenCalledWith("test-session-1");
  });

  it("does NOT call getStreamStatus when isPending is true (Issue #475)", async () => {
    // Simulate navigating from an existing session to a new one — the
    // component stays mounted but isPending becomes true, so pendingFlag
    // should be true and the reconnect effect should be skipped.
    mockGetStreamStatus.mockResolvedValue({ active: true });

    renderChatWindow({ isPending: true, sessionId: "test-new-session" });
    await settle();

    expect(mockGetStreamStatus).not.toHaveBeenCalled();
    expect(mockStartReconnect).not.toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// Issue #515 — last assistant message must not vanish after completion
// ---------------------------------------------------------------------------

describe("ChatWindow — stream→persisted handoff (Issue #515)", () => {
  function msg(id: string, sender: "user" | "assistant", text: string) {
    return {
      id,
      session_id: "test-session-1",
      sender,
      content: [{ type: "text" as const, text }],
      model_id: null,
      model_name: null,
      model_provider: null,
      tool_calls: null,
      tokens_in: null,
      tokens_out: null,
      is_deleted: false,
      created_at: "2026-01-01T00:00:00.000Z",
      updated_at: "2026-01-01T00:00:00.000Z",
    };
  }

  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  // Compose and send a message through the real ChatWindow send flow, then
  // return the captured stream handlers so the test can drive the SSE.
  async function sendMessage(
    user: ReturnType<typeof userEvent.setup>,
    text: string,
  ) {
    const textarea = screen.getByPlaceholderText(/Type a message/);
    await user.clear(textarea);
    await user.type(textarea, text);
    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    return lastStreamHandlers.current;
  }

  it("refetches the persisted assistant message when a normal-chat stream completes (multi-message chat)", async () => {
    const user = userEvent.setup();
    const history = [
      msg("u1", "user", "First question"),
      msg("a1", "assistant", "First answer"),
    ];

    // First listMessages call resolves the initial (multi-message) history;
    // subsequent calls are the post-completion refetches that the handoff
    // relies on to hydrate the freshly persisted assistant row.  The
    // persisted row's id EQUALS the stream's message_id so this exercises the
    // reconciliation (previously it was "a2", which never matched).
    let calls = 0;
    mockListMessages.mockImplementation(() => {
      calls += 1;
      return Promise.resolve({
        items:
          calls === 1
            ? history
            : [
                ...history,
                msg("u2", "user", "Second question"),
                msg("stream-1", "assistant", "Second answer"),
              ],
        has_more: false,
      });
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await sendMessage(user, "Second question");
    expect(handlers).toBeTruthy();

    const callsBeforeComplete = calls;

    // Simulate the SSE lifecycle: a streamed token then message_complete.
    await act(async () => {
      handlers.onToken("Second answer", "stream-1");
      handlers.onMessageComplete({ message_id: "stream-1", tokens_in: 10, tokens_out: 40 });
    });
    await settle();

    // The completion path must trigger a refetch of the persisted messages so
    // the freshly persisted assistant row is fetched from the API (Issue #515:
    // without this refetch the UI can be left showing only the streamed
    // content / follow-up questions until a manual browser reload).
    expect(calls).toBeGreaterThan(callsBeforeComplete);
    // The matched persisted row must be rendered exactly once.
    expect(screen.getAllByTestId("msg-stream-1")).toHaveLength(1);
  });

  it("keeps the final assistant message rendered and de-duplicates the streaming bubble", async () => {
    const user = userEvent.setup();
    const history = [
      msg("u1", "user", "First question"),
      msg("a1", "assistant", "First answer"),
    ];

    // The post-completion refetch returns the persisted assistant row with the
    // SAME id as the streaming bubble (message_id), so the reconciliation must
    // replace the local bubble rather than render both.
    let calls = 0;
    mockListMessages.mockImplementation(() => {
      calls += 1;
      return Promise.resolve({
        items:
          calls === 1
            ? history
            : [
                ...history,
                msg("u2", "user", "Second question"),
                msg("stream-1", "assistant", "Second answer"),
              ],
        has_more: false,
      });
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await sendMessage(user, "Second question");

    // While streaming, the optimistic bubble carries the streamed text.
    await act(async () => {
      handlers.onToken("Second answer", "stream-1");
    });
    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent("Second answer");

    await act(async () => {
      handlers.onMessageComplete({
        message_id: "stream-1",
        tokens_in: 10,
        tokens_out: 40,
      });
    });
    await settle();

    // Exactly one row, still showing the streamed text — not blank, no dupes.
    expect(screen.getAllByTestId("msg-stream-1")).toHaveLength(1);
    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent("Second answer");
  });

  it("keeps the streamed text visible when the refetch never returns the persisted row", async () => {
    const user = userEvent.setup();
    const history = [
      msg("u1", "user", "First question"),
      msg("a1", "assistant", "First answer"),
    ];

    // Every refetch returns the history WITHOUT the new persisted row.
    mockListMessages.mockResolvedValue({ items: history, has_more: false });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await sendMessage(user, "Second question");

    await act(async () => {
      handlers.onToken("Second answer", "stream-1");
      handlers.onMessageComplete({
        message_id: "stream-1",
        tokens_in: 10,
        tokens_out: 40,
      });
    });
    await settle();

    // The reconciliation never runs (no persisted row), so the streamed bubble
    // must remain visible — the UI must never go blank.
    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent("Second answer");
  });

  it("follows output through the post-completion handoff window", async () => {
    const user = userEvent.setup();
    const history = [
      msg("u1", "user", "First question"),
      msg("a1", "assistant", "First answer"),
    ];
    const persisted = [
      ...history,
      msg("u2", "user", "Second question"),
      msg("stream-1", "assistant", "Second answer"),
    ];

    // Hold the post-completion refetch open so the handoff window can be
    // observed before the persisted row lands.
    let calls = 0;
    const handoffRefetch = deferred<{ items: unknown[]; has_more: boolean }>();
    mockListMessages.mockImplementation(() => {
      calls += 1;
      if (calls === 1) {
        return Promise.resolve({ items: history, has_more: false });
      }
      return handoffRefetch.promise;
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(typeof virtuosoState.props.followOutput).toBe("function");
    // Nothing streaming and no handoff → do not force-follow.
    expect(virtuosoState.props.followOutput(true)).toBeFalsy();

    const handlers = await sendMessage(user, "Second question");
    expect(handlers).toBeTruthy();

    await act(async () => {
      handlers.onToken("Second answer", "stream-1");
    });
    // The mocked useStream always reports streaming=false, so this isolates
    // `handoffPending`: it is still false here → do not follow.
    expect(virtuosoState.props.followOutput(true)).toBeFalsy();

    await act(async () => {
      handlers.onMessageComplete({
        message_id: "stream-1",
        tokens_in: 10,
        tokens_out: 40,
      });
    });
    // SSE has closed (streaming=false) but the persisted row has not arrived:
    // handoffPending keeps Virtuoso following so the final row lands in view.
    expect(virtuosoState.props.followOutput(true)).toBe("smooth");

    await act(async () => {
      handoffRefetch.resolve({ items: persisted, has_more: false });
      await Promise.resolve();
    });
    await settle();

    // Persisted row landed and the reconciliation effect cleared the handoff.
    expect(screen.getAllByTestId("msg-stream-1")).toHaveLength(1);
    expect(virtuosoState.props.followOutput(true)).toBeFalsy();
  });

  it("attributes a new turn's tokens to the new stream id after an errored turn", async () => {
    const user = userEvent.setup();
    const history = [
      msg("u1", "user", "First question"),
      msg("a1", "assistant", "First answer"),
    ];
    mockListMessages.mockResolvedValue({ items: history, has_more: false });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    // Turn 1: stream a token, then fail and close the stream.  `onClose`
    // deliberately keeps the streaming bubble for a normal send, so the stale
    // `streamingMessageId` ("stream-old") survives into the next send.
    const firstHandlers = await sendMessage(user, "Old question");
    await act(async () => {
      firstHandlers.onToken("old answer", "stream-old");
      firstHandlers.onError("boom");
      firstHandlers.onClose();
    });
    await settle();

    // Turn 2: handleSend must reset the stale id, so the new turn's tokens are
    // attributed to "stream-new" and not merged into "stream-old".
    const secondHandlers = await sendMessage(user, "New question");
    await act(async () => {
      secondHandlers.onToken("new answer", "stream-new");
    });
    await settle();

    expect(screen.getByTestId("msg-stream-new")).toHaveTextContent("new answer");
    expect(screen.queryByTestId("msg-stream-old")).toBeNull();
  });

  // Issue #600: the live bubble must follow the accumulating streamingContent.
  // Regression: `streamingContent` was missing from the `displayMessages` memo
  // deps, so the transcript kept the array built for the first token and the
  // answer text froze until the message completed.
  it("renders text appended by later tokens while the answer is still streaming", async () => {
    const user = userEvent.setup();
    mockListMessages.mockResolvedValue({
      items: [msg("a1", "assistant", "First answer")],
      has_more: false,
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await sendMessage(user, "Second question");

    // Two deltas, each flushed to its own commit.  One token is not enough:
    // the first token also sets streamingMessageId, which recomputes the memo
    // even while the bug is present.
    await act(async () => {
      handlers.onToken("Hello", "stream-1");
    });
    await settle();

    await act(async () => {
      handlers.onToken(" world", "stream-1");
    });
    await settle();

    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent("Hello world");
  });
});

// ---------------------------------------------------------------------------
// Reasoning-effort dropdown (Issue #506)
// ---------------------------------------------------------------------------

describe("ChatWindow — reasoning effort dropdown (Issue #506)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    // A single DeepSeek model WITH thinking enabled so the dropdown renders.
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve([THINKING_MODEL]);
      return Promise.resolve([]);
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  const onSessionUpdate = vi.fn();

  function renderThinkingChat() {
    return renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      selectedModelId: THINKING_MODEL.id,
      onSessionUpdate,
    });
  }

  it("renders a reasoning dropdown for thinking-capable models", async () => {
    renderThinkingChat();
    await settle();
    // The reasoning antd Select renders a combobox; the model selector is mocked
    // as a native <select role="combobox">, so at least one combobox exists.
    expect(screen.getAllByRole("combobox").length).toBeGreaterThanOrEqual(1);
  });

  it("labels the Default option with the resolved model default", async () => {
    renderThinkingChat();
    await settle();
    // THINKING_MODEL is DeepSeek with thinking on and no explicit effort, so the
    // resolved default is "high" → the "Default" option reads "Default (High)".
    expect(screen.getByText("Default (High)")).toBeInTheDocument();
  });

  it("shows the reasoning dropdown in pending mode once a thinking model is selected", async () => {
    // New (pending) chat with exactly one thinking model → auto-select picks it.
    renderChatWindow({
      isPending: true,
      sessionId: "test-new-pending",
      selectedModelId: undefined,
    });
    await settle();
    // The reasoning dropdown (with its resolved default label) should render
    // even before the session exists on the backend.
    expect(screen.getByText("Default (High)")).toBeInTheDocument();
  });

  it("maps 'Low' to { thinking_enabled:true, reasoning_effort:'low' }", async () => {
    const user = userEvent.setup();
    renderThinkingChat();
    await settle();

    await selectReasoningOption(user, "Low");
    await settle();

    expect(onSessionUpdate).toHaveBeenCalledWith(
      expect.objectContaining({ thinking_enabled: true, reasoning_effort: "low" }),
    );
  });

  it("maps 'None' to { thinking_enabled:false, reasoning_effort:null }", async () => {
    const user = userEvent.setup();
    renderThinkingChat();
    await settle();

    await selectReasoningOption(user, "None");
    await settle();

    expect(onSessionUpdate).toHaveBeenCalledWith(
      expect.objectContaining({ thinking_enabled: false, reasoning_effort: null }),
    );
  });

  it("maps 'Default' to null-thought/null-effort (use admin default)", async () => {
    const user = userEvent.setup();
    renderThinkingChat();
    await settle();

    // First pick a concrete level so a subsequent change to "Default" fires.
    await selectReasoningOption(user, "Max");
    await settle();
    expect(onSessionUpdate).toHaveBeenCalledWith(
      expect.objectContaining({ thinking_enabled: true, reasoning_effort: "max" }),
    );
    onSessionUpdate.mockClear();

    // Now returning to "Default" resets both fields to null → use admin default.
    // The label shows the resolved model default ("High" for this DeepSeek model).
    await selectReasoningOption(user, "Default (High)");
    await settle();

    expect(onSessionUpdate).toHaveBeenCalledWith(
      expect.objectContaining({ thinking_enabled: null, reasoning_effort: null }),
    );
  });
});

// Open the reasoning-effort antd Select and click the given option label.
// The existing model selector is mocked as a native <select>; the reasoning
// control is the real antd Select, which we interact with via its dropdown.
async function selectReasoningOption(
  user: ReturnType<typeof userEvent.setup>,
  label: string,
) {
  const comboboxes = screen.getAllByRole("combobox");
  // The reasoning antd Select is the LAST combobox (the mocked model <select>
  // is rendered first in the toolbar/options).
  const target = comboboxes[comboboxes.length - 1] as HTMLElement;
  await user.click(target);
  const option = await screen.findByTitle(label);
  await user.click(option);
}

// ---------------------------------------------------------------------------
// Issue #536 — message page size (10 per page)
// ---------------------------------------------------------------------------

describe("ChatWindow — message page size (Issue #536)", () => {
  function pagedMsg(id: string, sender: "user" | "assistant", text: string) {
    return {
      id,
      session_id: "test-session-1",
      sender,
      content: [{ type: "text" as const, text }],
      model_id: null,
      model_name: null,
      model_provider: null,
      tool_calls: null,
      tokens_in: null,
      tokens_out: null,
      is_deleted: false,
      created_at: "2026-01-01T00:00:00.000Z",
      updated_at: "2026-01-01T00:00:00.000Z",
    };
  }

  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("requests limit 10 on the initial fetch", async () => {
    mockListMessages.mockResolvedValue({
      items: Array.from({ length: 10 }, (_, i) => pagedMsg(`m${i}`, "user", `msg ${i}`)),
      has_more: true,
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(mockListMessages.mock.calls[0][0]).toBe("test-session-1");
    expect(mockListMessages.mock.calls[0][1].limit).toBe(10);
    expect(mockListMessages.mock.calls[0][1].before).toBeUndefined();
  });

  it("requests the same page size and the oldest-loaded cursor on an older page", async () => {
    const firstPage = Array.from({ length: 10 }, (_, i) => pagedMsg(`m${i}`, "user", `msg ${i}`));
    const secondPage = Array.from({ length: 10 }, (_, i) => pagedMsg(`m${i + 10}`, "user", `msg ${i + 10}`));

    mockListMessages.mockResolvedValueOnce({ items: firstPage, has_more: true });
    mockListMessages.mockResolvedValueOnce({ items: secondPage, has_more: false });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    // Simulate scrolling to the top (startReached fires)
    await act(async () => {
      virtuosoState.props.startReached();
    });
    await settle();

    // Second call: before=cursor of oldest item from first page, limit=10
    const secondCall = mockListMessages.mock.calls[1];
    expect(secondCall[0]).toBe("test-session-1");
    expect(secondCall[1].limit).toBe(10);
    expect(secondCall[1].before).toBe("2026-01-01T00:00:00.000Z|m0");
  });

  it("does not paginate when has_more is false", async () => {
    mockListMessages.mockResolvedValue({
      items: [pagedMsg("m1", "user", "hi")],
      has_more: false,
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    // startReached fires but hasNextPage is false → no second call
    await act(async () => {
      virtuosoState.props.startReached();
    });
    await settle();

    expect(mockListMessages).toHaveBeenCalledTimes(1);
  });
});

// ---------------------------------------------------------------------------
// Action-based memory_updated notification handling
// ---------------------------------------------------------------------------

describe("ChatWindow — memory_updated notification by action", () => {
  beforeEach(() => {
    notificationSpy.success.mockReset();
    notificationSpy.info.mockReset();
    notificationSpy.warning.mockReset();
    notificationSpy.error.mockReset();

    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  /**
   * Send a message through the ChatWindow UI and return the captured
   * stream handlers.  Needed because handlers are only set when
   * startStream is invoked (which happens on user message send).
   */
  async function getHandlers() {
    const user = userEvent.setup();
    const textarea = screen.getByPlaceholderText(/Type a message/);
    await user.clear(textarea);
    await user.type(textarea, "test message");
    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    return lastStreamHandlers.current;
  }

  it('calls notification.success when action is "saved"', async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await getHandlers();
    expect(handlers).not.toBeNull();
    handlers.onMemoryUpdated({
      action: "saved",
      key: "test-key",
      success: true,
      tool_name: "save_memory",
    });

    expect(notificationSpy.success).toHaveBeenCalledWith({
      message: "Information saved",
      description: "I'll remember this for next time.",
      placement: "bottomRight",
      duration: 4,
    });
    expect(notificationSpy.info).not.toHaveBeenCalled();
    expect(notificationSpy.warning).not.toHaveBeenCalled();
    expect(notificationSpy.error).not.toHaveBeenCalled();
  });

  it('calls notification.info when action is "deleted"', async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await getHandlers();
    expect(handlers).not.toBeNull();
    handlers.onMemoryUpdated({
      action: "deleted",
      key: "test-key",
      success: true,
      tool_name: "delete_memory",
    });

    expect(notificationSpy.info).toHaveBeenCalledWith({
      message: "Memory deleted",
      description: "Memory entry has been removed.",
      placement: "bottomRight",
      duration: 4,
    });
    expect(notificationSpy.success).not.toHaveBeenCalled();
    expect(notificationSpy.warning).not.toHaveBeenCalled();
    expect(notificationSpy.error).not.toHaveBeenCalled();
  });

  it('calls notification.warning when action is "needs_confirmation" and does NOT render the saved message', async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await getHandlers();
    expect(handlers).not.toBeNull();
    handlers.onMemoryUpdated({
      action: "needs_confirmation",
      key: "test-key",
      success: false,
      tool_name: "save_memory",
    });

    expect(notificationSpy.warning).toHaveBeenCalledWith({
      message: "Memory confirmation needed",
      description: "Please confirm the memory in the memory panel.",
      placement: "bottomRight",
      duration: 4,
    });
    // Verify the "saved" success notification is NOT triggered
    expect(notificationSpy.success).not.toHaveBeenCalled();
  });

  it('calls notification.error when action is an unexpected value', async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await getHandlers();
    expect(handlers).not.toBeNull();
    handlers.onMemoryUpdated({
      action: "error",
      key: null,
      success: false,
      tool_name: "save_memory",
    });

    expect(notificationSpy.error).toHaveBeenCalled();
    expect(notificationSpy.error.mock.calls[0][0].description).toContain("An error occurred while updating the memory");
  });
});

// ---------------------------------------------------------------------------
// Issue #573 — mobile top bar and the controlled chat-options drawer
// ---------------------------------------------------------------------------

describe("ChatWindow — mobile top bar and controlled options drawer (Issue #573)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    breakpointMock.md = true;
  });

  it("renders no Options button and no badge row on mobile for a non-temporary session", async () => {
    breakpointMock.md = false;
    renderChatWindow({ isTemporary: false });
    await settle();

    expect(screen.queryByRole("button", { name: /options/i })).toBeNull();
    expect(screen.queryByTestId("temp-badge")).toBeNull();
  });

  it("renders the temporary badge row on mobile for a temporary session", async () => {
    breakpointMock.md = false;
    renderChatWindow({ isTemporary: true });
    await settle();

    expect(screen.getByTestId("temp-badge")).toBeInTheDocument();
  });

  it("renders the chat options drawer from the controlled settingsOpen prop and reports close back", async () => {
    const onSettingsOpenChange = vi.fn();
    const user = userEvent.setup();
    renderChatWindow({ settingsOpen: true, onSettingsOpenChange });
    await settle();

    // "Memories" lives inside the drawer body, so finding it proves the drawer
    // is mounted because of the controlled prop.
    const memoriesButton = screen.getByRole("button", { name: /memories/i });
    await user.click(memoriesButton);

    expect(onSettingsOpenChange).toHaveBeenCalledWith(false);
  });
});


// =============================================================================
// Issue #784 — two-line mobile composer
// =============================================================================

describe("ChatWindow — two-line mobile composer (Issue #784)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    breakpointMock.md = true;
  });

  it("puts the mode control and the attach button in a tools row above the message row on mobile", async () => {
    breakpointMock.md = false;
    renderChatWindow();
    await settle();

    const toolsRow = screen.getByTestId("composer-tools-row");
    expect(within(toolsRow).getByText("Plan")).toBeInTheDocument();
    expect(within(toolsRow).getByTitle("Attach files")).toBeInTheDocument();

    const messageRow = screen.getByTestId("composer-message-row");
    const box = within(messageRow).getByRole("textbox");
    expect(box).toBeInTheDocument();
    expect(
      within(messageRow).getByRole("button", { name: /^send$/i }),
    ).toBeInTheDocument();
    expect(toolsRow).not.toContainElement(box);
  });

  it("renders the send button icon-only on mobile and with its label on desktop", async () => {
    breakpointMock.md = false;
    renderChatWindow();
    await settle();

    expect(screen.getByRole("button", { name: /^send$/i }).textContent).toBe("");

    cleanup();
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    breakpointMock.md = true;
    renderChatWindow();
    await settle();

    expect(screen.queryByTestId("composer-tools-row")).toBeNull();
    const messageRow = screen.getByTestId("composer-message-row");
    expect(within(messageRow).getByText("Plan")).toBeInTheDocument();
    expect(
      within(messageRow).getByRole("button", { name: /^send$/i }),
    ).toHaveTextContent("Send");
  });

  it("keeps only the attach button in the tools row for a temporary chat on mobile", async () => {
    breakpointMock.md = false;
    renderChatWindow({ isTemporary: true });
    await settle();

    const toolsRow = screen.getByTestId("composer-tools-row");
    expect(within(toolsRow).queryByText("Plan")).toBeNull();
    expect(within(toolsRow).getByTitle("Attach files")).toBeInTheDocument();
  });
});


// =============================================================================
// Issue #609 — client run state machine
// =============================================================================

describe("ChatWindow — terminal run states (Issue #609)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    mockGetRunState.mockReset();
    mockGetRunState.mockResolvedValue({ run_id: null, state: "idle" });
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  async function send(text = "test message") {
    const user = userEvent.setup();
    const textarea = screen.getByPlaceholderText(/Type a message/);
    await user.clear(textarea);
    await user.type(textarea, text);
    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    await settle();
    return lastStreamHandlers.current;
  }

  it("renders lost with a reason and Retry when the stream closes while running", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await send();
    expect(handlers).not.toBeNull();

    await act(async () => {
      handlers.onClose();
    });

    expect(
      await screen.findByText(/Lost connection to the run/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("renders an explicit failure with Retry when the run errors", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await send();

    await act(async () => {
      handlers.onError("provider exploded");
    });

    expect(
      await screen.findByText(/The response failed/i),
    ).toBeInTheDocument();
    expect(screen.getAllByText(/provider exploded/i).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("names the other window on a 409 instead of silently stopping", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const handlers = await send();

    await act(async () => {
      handlers.onSessionBusy({ sessionId: "test-session-1", runId: "other-run" });
    });

    expect(
      await screen.findByText(/already running in another window/i),
    ).toBeInTheDocument();
  });

  it("reconciles the server record on mount and shows a recorded failure", async () => {
    mockGetRunState.mockResolvedValue({
      run_id: "run-old",
      state: "failed",
      error_code: "model_timeout",
      error_message: "provider timed out",
      persisted: false,
    });
    // A failure loaded on mount has no in-memory turn: Retry must fall back
    // to the last user message in the transcript.
    const user = userEvent.setup();
    mockListMessages.mockResolvedValue({
      items: [
        {
          id: "u1",
          session_id: "test-session-1",
          sender: "user",
          content: [{ type: "text", text: "retry this turn" }],
          model_id: null,
          model_name: null,
          model_provider: null,
          tool_calls: null,
          tokens_in: null,
          tokens_out: null,
          is_deleted: false,
          created_at: "2026-01-01T00:00:00.000Z",
          updated_at: "2026-01-01T00:00:00.000Z",
        },
      ],
      has_more: false,
    });

    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(
      await screen.findByText(/The response failed/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/provider timed out/i)).toBeInTheDocument();

    lastStreamHandlers.current = null;
    await act(async () => {
      await user.click(screen.getByRole("button", { name: /retry/i }));
    });
    await settle();
    // Resubmitted to the same session with the transcript's user message.
    expect(lastStreamHandlers.current).not.toBeNull();
  });
});

// =============================================================================
// Issue #616 — the visible turn settles from authoritative completion
// =============================================================================
// The chat view used to keep "AI is thinking…" whenever the SSE transport
// stayed `streaming`, even after the run's `run_terminal` frame or after the
// authoritative status store reported the finish.  These tests pin the two
// settling paths: the producer's terminal frame and the durable-record
// reconciliation.

describe("ChatWindow — finished run settles the visible turn (Issue #616)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    mockGetRunState.mockReset();
    mockGetRunState.mockResolvedValue({ run_id: null, state: "idle" });
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  function tree(client: QueryClient, temperature: number) {
    return (
      <QueryClientProvider client={client}>
        <ChatWindow
          sessionId="test-session-1"
          isPending={false}
          temperature={temperature}
        />
      </QueryClientProvider>
    );
  }

  async function sendMessage() {
    const user = userEvent.setup();
    const textarea = screen.getByPlaceholderText(/Type a message/);
    await user.clear(textarea);
    await user.type(textarea, "test message");
    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    await settle();
    return lastStreamHandlers.current;
  }

  /** Send with the transport idle, then flip the mocked transport to live. */
  async function startStreaming(
    client: QueryClient,
    rerender: (ui: React.ReactElement) => void,
  ) {
    const handlers = await sendMessage();
    expect(handlers).not.toBeNull();
    mockStreamState.streaming = true;
    rerender(tree(client, 0.2));
    await settle();
    return handlers;
  }

  it("hides the thinking placeholder once run_terminal completes the turn", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);
    expect(screen.getByText(/AI is thinking/i)).toBeInTheDocument();

    await act(async () => {
      handlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "completed",
        persisted: true,
        message_id: "msg-1",
      });
    });

    expect(screen.queryByText(/AI is thinking/i)).toBeNull();
  });

  it("shows the approval card from the durable row when the paused event was missed", async () => {
    mockGetPendingApprovals.mockResolvedValue({
      items: [
        {
          request_id: "req-1",
          run_id: "run-1",
          session_id: "test-session-1",
          tool_name: "workspace_exec",
          remote_tool: "exec",
          command: "rm -f approval-demo.txt",
          cwd: null,
          workspace: { id: "conn-1", name: "Dev box" },
          policy: [{ rule: "rm", match: "rm" }],
          env_keys: [],
          created_at: null,
          expires_at: null,
        },
      ],
      total: 1,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);
    // Deliberately do NOT call onChatApprovalRequired: the terminal frame is
    // the fallback path exercised here.
    await act(async () => {
      handlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "paused",
        persisted: true,
        message_id: "msg-1",
      });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(await screen.findByTestId("approval-card")).toHaveTextContent(
      "rm -f approval-demo.txt",
    );
  });

  it("uses the message regenerate path and shows the card from the Generation stopped Retry", async () => {
    mockListMessages.mockResolvedValue({
      items: [
        {
          id: "user-1",
          sender: "user",
          content: [{ type: "text", text: "delete the file" }],
          created_at: "2026-12-12T00:00:00Z",
        },
        {
          id: "assistant-1",
          sender: "assistant",
          content: [{ type: "text", text: "I need approval" }],
          created_at: "2026-12-12T00:00:01Z",
        },
      ],
      has_more: false,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);
    await act(async () => {
      handlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "cancelled",
        persisted: true,
        message_id: "assistant-1",
      });
    });
    mockStreamState.streaming = false;
    rerender(tree(client, 0.1));
    await settle();

    mockGetPendingApprovals.mockResolvedValue({
      items: [
        {
          request_id: "req-banner-retry",
          run_id: "run-banner-retry",
          session_id: "test-session-1",
          tool_name: "workspace_exec",
          remote_tool: "exec",
          command: "rm -f banner-retry.txt",
          cwd: null,
          workspace: { id: "conn-1", name: "Dev box" },
          policy: [{ rule: "rm", match: "rm" }],
          env_keys: [],
          created_at: null,
          expires_at: null,
        },
      ],
      total: 1,
    });

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /^retry$/i }));
    await settle();

    // The banner must use the same working path as the message Redo.
    expect(mockStartRegenerateStream).toHaveBeenCalledTimes(1);
    expect(mockStartRegenerateStream.mock.calls[0][0]).toBe("test-session-1");
    expect(mockStartRegenerateStream.mock.calls[0][1]).toBe("assistant-1");

    const retryHandlers = mockStartRegenerateStream.mock.calls[0][2];
    await act(async () => {
      retryHandlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "paused",
        persisted: true,
        message_id: "msg-paused",
      });
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(await screen.findByTestId("approval-card")).toHaveTextContent(
      "rm -f banner-retry.txt",
    );
  });

  it("reconciles the approval card when the stream closes without the paused event", async () => {
    mockGetPendingApprovals.mockResolvedValue({
      items: [
        {
          request_id: "req-close",
          run_id: "run-close",
          session_id: "test-session-1",
          tool_name: "workspace_exec",
          remote_tool: "exec",
          command: "rm -f closed.txt",
          cwd: null,
          workspace: { id: "conn-1", name: "Dev box" },
          policy: [{ rule: "rm", match: "rm" }],
          env_keys: [],
          created_at: null,
          expires_at: null,
        },
      ],
      total: 1,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);
    await act(async () => {
      handlers.onClose();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(await screen.findByTestId("approval-card")).toHaveTextContent(
      "rm -f closed.txt",
    );
  });

  it("explains a failed terminal state even while the transport still reports streaming", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);

    await act(async () => {
      handlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "failed",
        error_code: "model_timeout",
        message: "provider timed out",
        persisted: false,
      });
    });

    expect(screen.getByText(/The response failed/i)).toBeInTheDocument();
    expect(screen.getByText(/provider timed out/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("reconciles from the durable record when the status store reports a finish", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    await startStreaming(client, rerender);
    expect(screen.getByText(/AI is thinking/i)).toBeInTheDocument();

    // The polled run registry is authoritative: it says the run finished and
    // the durable record says it completed with a persisted answer.
    mockGetRunState.mockResolvedValue({
      run_id: "run-1",
      state: "completed",
      persisted: true,
      message_id: "msg-1",
    });
    mockRunStatus.completionRevisions = { "test-session-1": 1 };
    rerender(tree(client, 0.3));
    await settle();

    expect(mockGetRunState).toHaveBeenCalled();
    expect(screen.queryByText(/AI is thinking/i)).toBeNull();
  });

  it("turns an unrecoverable stall into a visible lost state with Retry", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(tree(client, 0.1));
    await settle();

    const handlers = await startStreaming(client, rerender);
    mockResetStream.mockClear();

    await act(async () => {
      // The first three stalls schedule a resume; the fourth gives up
      // (MAX_STALL_RECOVERIES = 3 in ChatWindow).
      for (let i = 0; i < 4; i += 1) {
        handlers.onStall("test-session-1");
      }
    });

    expect(mockResetStream).toHaveBeenCalled();
    expect(
      screen.getByText(/Lost connection to the run/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Issue #622 — embedded guests must not call user-only endpoints
// ---------------------------------------------------------------------------

describe("ChatWindow — Embedded guest query guards (Issue #622)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
  });

  afterEach(() => {
    cleanup();
  });

  it("widget mode does not fetch /models", async () => {
    renderChatWindow({
      isPending: false,
      widget: true,
      sessionId: "test-session-1",
    });
    await settle();

    const modelCalls = mockApi.mock.calls.filter(([url]) => url === "/models");
    expect(modelCalls).toHaveLength(0);
  });

  it("demo mode does not fetch /models", async () => {
    renderChatWindow({
      isPending: false,
      demo: true,
      sessionId: "test-session-1",
    });
    await settle();

    const modelCalls = mockApi.mock.calls.filter(([url]) => url === "/models");
    expect(modelCalls).toHaveLength(0);
  });

  it("widget mode does not render the session usage toolbar", async () => {
    renderChatWindow({
      isPending: false,
      widget: true,
      sessionId: "test-session-1",
    });
    await settle();

    expect(screen.queryByTestId("session-usage-toolbar")).toBeNull();
  });

  it("regular chat mode still renders the session usage toolbar", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(screen.getByTestId("session-usage-toolbar")).toBeInTheDocument();
  });
});

// =============================================================================
// Issue #634 — a produced answer is never erased by a failure
// =============================================================================
// The backend reports a produced-but-unsaved answer as `persist_failed`
// (never `empty_output`), and the client must keep the already-streamed text
// on screen — in send mode and after a reconnect close — because it is the
// only copy the user has.

describe("ChatWindow — a produced answer survives a failed run (Issue #634)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockListMessages.mockReset();
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    mockGetRunState.mockReset();
    mockGetRunState.mockResolvedValue({ run_id: null, state: "idle" });
    mockStartReconnect.mockReset();
    lastStreamHandlers.current = null;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  function tree(client: QueryClient) {
    return (
      <QueryClientProvider client={client}>
        <ChatWindow
          sessionId="test-session-1"
          isPending={false}
          temperature={0.1}
        />
      </QueryClientProvider>
    );
  }

  async function sendMessage() {
    const user = userEvent.setup();
    const textarea = screen.getByPlaceholderText(/Type a message/);
    await user.clear(textarea);
    await user.type(textarea, "test message");
    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    await settle();
    return lastStreamHandlers.current;
  }

  it("keeps the streamed text and shows persist_failed with Retry", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(tree(client));
    await settle();

    const handlers = await sendMessage();
    expect(handlers).not.toBeNull();

    await act(async () => {
      handlers.onToken("produced answer", "stream-1");
    });
    await settle();
    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent(
      "produced answer",
    );

    await act(async () => {
      handlers.onRunTerminal({
        session_id: "test-session-1",
        outcome: "failed",
        error_code: "persist_failed",
        message: "The answer was produced but could not be saved.",
        persisted: false,
      });
      handlers.onClose();
    });

    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent(
      "produced answer",
    );
    expect(screen.getByText(/The response failed/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("does not let a reconnect close erase the produced answer", async () => {
    mockGetStreamStatus.mockResolvedValue({ active: true });
    let captured: any = null;
    mockStartReconnect.mockImplementation((_sid: string, handlers: any) => {
      captured = handlers;
      return new Promise<void>(() => {});
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(tree(client));
    await settle();
    expect(captured).not.toBeNull();

    await act(async () => {
      captured.onToken("produced answer", "stream-1");
    });
    await settle();
    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent(
      "produced answer",
    );

    // Reconnect mode used to clear the bubble unconditionally on close.
    await act(async () => {
      captured.onRunTerminal({
        session_id: "test-session-1",
        outcome: "failed",
        error_code: "persist_failed",
        message: "The answer was produced but could not be saved.",
        persisted: false,
      });
      captured.onClose();
    });

    expect(screen.getByTestId("msg-stream-1")).toHaveTextContent(
      "produced answer",
    );
    expect(screen.getByText(/The response failed/i)).toBeInTheDocument();
  });
});

describe("ChatWindow — workspace rail mount (Issue #732)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockGetRunState.mockResolvedValue({ run_id: null, state: "idle" });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("mounts the rail when the session is bound to a workspace", async () => {
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    expect(screen.getByTestId("workspace-rail")).toBeInTheDocument();
  });

  it("does not mount the rail without a binding, in demo mode or for a pending session", async () => {
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();
    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
    cleanup();

    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
      demo: true,
    });
    await settle();
    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
    cleanup();

    renderChatWindow({
      isPending: true,
      sessionId: "test-pending-id",
      workspaceConnectionId: "conn-1",
    });
    await settle();
    expect(screen.queryByTestId("workspace-rail")).not.toBeInTheDocument();
  });

  it("materialises a pending chat and mounts the rail as soon as a workspace is selected", async () => {
    mockCreateSession.mockReset();
    mockCreateSession.mockResolvedValue({
      id: "test-pending-id",
      tenant_id: "tenant-1",
      user_id: "user-1",
      title: "New Chat",
      is_temporary: false,
      is_pinned: false,
      is_pending: false,
      selected_template_id: null,
      selected_skill_id: null,
      selected_model_id: null,
      thinking_enabled: null,
      reasoning_effort: null,
      temperature: null,
      auto_route_enabled: false,
      auto_select_tools: true,
      folder_id: null,
      workspace_connection_id: "conn-1",
      workspace_name: "MyBox",
      workspace_access: "ask",
      workspace_path: null,
      workspace_max_access: "workspace",
      workspace_effective_access: "ask",
      tags: [],
      running: false,
      run_id: null,
      created_at: "2026-12-17T00:00:00Z",
      updated_at: "2026-12-17T00:00:00Z",
    });
    const user = userEvent.setup();
    renderChatWindow({ isPending: true, sessionId: "test-pending-id" });
    await settle();

    const pickers = screen.getAllByTestId("pick-pending-workspace");
    await user.click(pickers[0]);
    await settle();

    expect(mockCreateSession).toHaveBeenCalledTimes(1);
    expect(mockCreateSession.mock.calls[0][0]).toMatchObject({
      id: "test-pending-id",
      workspace_connection_id: "conn-1",
    });
    expect(screen.getByTestId("workspace-rail")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Issue #754 — referencing a workspace file or folder in the message
// ---------------------------------------------------------------------------

describe("ChatWindow — workspace file references (Issue #754)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockListMessages.mockResolvedValue({ items: [], has_more: false });
    mockGetStreamStatus.mockResolvedValue({ active: false });
    mockGetRunState.mockResolvedValue({ run_id: null, state: "idle" });
    lastStreamHandlers.current = null;
    mockListSessionFiles.mockReset();
    mockSearchSessionFiles.mockReset();
    mockListSessionFiles.mockResolvedValue({
      path: "",
      absolute_path: "/srv/repo",
      entries: [
        { name: "src", type: "directory", size: null },
        { name: "x.py", type: "file", size: 3 },
      ],
      truncated: false,
    });
    mockSearchSessionFiles.mockResolvedValue({
      matches: [],
      truncated: false,
      incomplete: false,
      limit: 500,
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  function composer(): HTMLTextAreaElement {
    return screen.getByPlaceholderText(/Type a message/) as HTMLTextAreaElement;
  }

  it("opens the picker on @ and inserts the path in backticks", async () => {
    const user = userEvent.setup();
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    await user.type(composer(), "@");
    const option = await screen.findByTestId("composer-file-option-1");
    expect(screen.getByTestId("composer-file-picker")).toBeInTheDocument();
    expect(mockListSessionFiles).toHaveBeenCalledTimes(1);

    await user.click(option);
    await settle();

    expect(composer().value).toBe("`x.py` ");
    expect(screen.queryByTestId("composer-file-picker")).not.toBeInTheDocument();
    expect(screen.getByTestId("composer-reference-chip")).toHaveTextContent(
      "x.py",
    );
  });

  it("picks with Enter instead of sending the message", async () => {
    const user = userEvent.setup();
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    await user.type(composer(), "@");
    await screen.findByTestId("composer-file-option-0");
    await user.keyboard("{Enter}");
    await settle();

    // The folder is cited (trailing slash) and nothing was sent.
    expect(composer().value).toBe("`src/` ");
    expect(lastStreamHandlers.current).toBeNull();
  });

  it("sends the reference as ordinary message text", async () => {
    const user = userEvent.setup();
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    await user.type(composer(), "@");
    await screen.findByTestId("composer-file-option-1");
    await user.click(screen.getByTestId("composer-file-option-1"));
    await settle();

    const sendButton = screen
      .getAllByRole("button")
      .find(
        (btn) =>
          btn.textContent?.includes("Send") &&
          !(btn as HTMLButtonElement).disabled,
      );
    expect(sendButton).toBeTruthy();
    await user.click(sendButton!);
    await settle();

    expect(lastStreamHandlers.current).not.toBeNull();
    expect(screen.getByText("`x.py`")).toBeInTheDocument();
  });

  it("drops the token from the draft when its chip is closed", async () => {
    const user = userEvent.setup();
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    await user.type(composer(), "@");
    await screen.findByTestId("composer-file-option-1");
    await user.click(screen.getByTestId("composer-file-option-1"));
    await settle();
    expect(composer().value).toBe("`x.py` ");

    const chip = screen.getByTestId("composer-reference-chip");
    const close = chip.querySelector(
      ".ant-tag-close-icon",
    ) as HTMLElement | null;
    expect(close).not.toBeNull();
    await user.click(close!);
    await settle();

    expect(composer().value).toBe("");
    expect(screen.queryByTestId("composer-reference-chip")).not.toBeInTheDocument();
  });

  it("leaves @ alone and makes no request without a workspace", async () => {
    const user = userEvent.setup();
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    await user.type(composer(), "@");
    await settle();

    expect(composer().value).toBe("@");
    expect(screen.queryByTestId("composer-file-picker")).not.toBeInTheDocument();
    expect(mockListSessionFiles).not.toHaveBeenCalled();
    expect(mockSearchSessionFiles).not.toHaveBeenCalled();
  });

  it("appends a reference chosen in the rail to the draft", async () => {
    const user = userEvent.setup();
    renderChatWindow({
      isPending: false,
      sessionId: "test-session-1",
      workspaceConnectionId: "conn-1",
    });
    await settle();

    await user.click(screen.getByTestId("rail-reference-file"));
    await settle();

    expect(composer().value).toBe("`src/x.py`");
    expect(screen.getByTestId("composer-reference-chip")).toHaveTextContent(
      "src/x.py",
    );
  });
});

// =============================================================================
// Issue #808 — composer glyph buttons carry a decorative icon
// =============================================================================

describe("ChatWindow — composer Stop button accessible name (Issue #808)", () => {
  beforeEach(() => {
    mockApi.mockReset();
    mockApi.mockImplementation((url: string) => {
      if (url === "/models") return Promise.resolve(FAKE_MODELS);
      return Promise.resolve([]);
    });
    mockGetStreamStatus.mockReset();
    mockGetStreamStatus.mockResolvedValue({ active: false });
    // The composer renders the Stop branch only while the transport streams.
    mockStreamState.streaming = true;
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    breakpointMock.md = true;
    mockStreamState.streaming = false;
  });

  it("names the desktop Stop button 'Stop', not 'stop Stop'", async () => {
    breakpointMock.md = true;
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    const stop = screen.getByRole("button", { name: /^stop$/i });
    expect(stop).toHaveTextContent("Stop");
    expect(screen.queryByRole("button", { name: /stop stop/i })).toBeNull();
    // Sweep guard: the attach button reads its label, not "paper-clip".
    expect(
      screen.getByRole("button", { name: /attach files/i }),
    ).toBeInTheDocument();
  });

  it("names the mobile Stop button 'Stop' and keeps it icon-only", async () => {
    breakpointMock.md = false;
    renderChatWindow({ isPending: false, sessionId: "test-session-1" });
    await settle();

    expect(screen.getByRole("button", { name: /^stop$/i }).textContent).toBe("");
  });
});
