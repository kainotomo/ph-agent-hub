import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ProcessSteps, toolCallFileReference } from "./ProcessSteps";
import { registerWorkspaceTab } from "../../workspace/rail/registry";
import { getSessionRailStore } from "../../workspace/rail/store";

// --- Mock module --------------------------------------------------------
// vi.mock is hoisted, so we use vi.hoisted for the shared state.
const mocked = vi.hoisted(() => ({
  fetchPromise: null as Promise<any> | null,
  resolveFetch: null as ((v: any) => void) | null,
}));

vi.mock("../services/chat", async () => {
  if (!mocked.fetchPromise) {
    mocked.fetchPromise = new Promise<any>((resolve) => {
      mocked.resolveFetch = resolve;
    });
  }
  return {
    getMessageStep: vi.fn(() => mocked.fetchPromise),
  };
});

import { getMessageStep } from "../services/chat";

function createQueryClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

function renderProcessSteps(props: Partial<React.ComponentProps<typeof ProcessSteps>>) {
  const queryClient = createQueryClient();
  const defaultProps: React.ComponentProps<typeof ProcessSteps> = {
    steps: [],
    sessionId: "session-1",
    messageId: "msg-1",
    ...props,
  };
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <ProcessSteps {...defaultProps} />
      </QueryClientProvider>,
    ),
  };
}

function resetFetchPromise() {
  if (mocked.resolveFetch) {
    mocked.resolveFetch!({ index: 0, type: "reasoning", full_text: "resolved" });
    mocked.resolveFetch = null;
  }
  mocked.fetchPromise = new Promise<any>((resolve) => {
    mocked.resolveFetch = resolve;
  });
}

describe("ProcessSteps", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetFetchPromise();
  });

  afterEach(() => {
    resetFetchPromise();
  });

  it("renders nothing when no steps", () => {
    renderProcessSteps({ steps: [] });
    const buttons = screen.queryAllByRole("button");
    expect(buttons.length).toBe(0);
  });

  it("shows fold header when there are steps", () => {
    const steps = [
      { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "Thinking…" },
      { kind: "tool_call" as const, key: "tool_call:1", index: 1, name: "search" },
      { kind: "tool_result" as const, key: "tool_result:2", index: 2, name: "search" },
    ];
    renderProcessSteps({ steps });
    const button = screen.getByRole("button");
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("shows descriptive text in fold header when there are multiple steps", () => {
    const steps = [
      { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "Thinking…" },
      { kind: "tool_call" as const, key: "tool_call:1", index: 1, name: "search" },
      { kind: "tool_result" as const, key: "tool_result:2", index: 2, name: "search" },
    ];
    renderProcessSteps({ steps });
    const button = screen.getByRole("button");
    // With reasoning + tools, summarizeProcess returns "Thought for a while - 1 tool call"
    expect(button.textContent).toContain("1 tool call");
  });

  it("uses the turn summary for a single reasoning step instead of its text (Issue #591)", () => {
    const steps = [
      {
        kind: "reasoning" as const,
        key: "reasoning:0",
        index: 0,
        text: "Secret chain of thought",
        summary: "Secret chain of thought",
      },
    ];
    renderProcessSteps({ steps });
    const button = screen.getByRole("button");
    expect(button).toHaveTextContent("Thought for a while");
    expect(button).not.toHaveTextContent("Secret chain of thought");
  });

  it("uses the step count for a single non-reasoning step", () => {
    const steps = [
      {
        kind: "text" as const,
        key: "text:0",
        index: 0,
        text: "Interim note",
        summary: "Interim note",
      },
    ];
    renderProcessSteps({ steps });
    const button = screen.getByRole("button");
    expect(button).toHaveTextContent("1 step");
    expect(button).not.toHaveTextContent("Interim note");
  });

  it("opens and closes the fold on click", async () => {
    const user = userEvent.setup();
    const steps = [
      { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "Thinking…" },
    ];
    renderProcessSteps({ steps });

    const button = screen.getByRole("button");
    expect(button).toHaveAttribute("aria-expanded", "false");

    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");

    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  describe("lazy-fetch behavior", () => {
    it("renders a thinking-only fold (no tool calls)", async () => {
      const user = userEvent.setup();
      const steps = [
        {
          kind: "reasoning" as const,
          key: "reasoning:0",
          index: 0,
          summary: "Only thinking here",
          chars: 999,
        },
      ];

      renderProcessSteps({ steps });

      const foldButton = screen.getByRole("button");
      await user.click(foldButton);

      // The reasoning row must exist even though there are no tool calls.
      expect(screen.getByTestId("step-row-reasoning")).toBeInTheDocument();
    });

    it("shows the summary (not just the char count) in the step header", async () => {
      const user = userEvent.setup();
      const steps = [
        {
          kind: "reasoning" as const,
          key: "reasoning:0",
          index: 0,
          summary: "Preview of thinking",
          chars: 1234,
        },
        { kind: "tool_call" as const, key: "tool_call:1", index: 1, name: "search" },
      ];

      renderProcessSteps({ steps });

      await user.click(screen.getByRole("button"));

      // Fold header is the summarizeProcess text; the step row must show the
      // reasoning preview rather than falling back to "<chars> chars".
      expect(screen.getByText("Preview of thinking")).toBeInTheDocument();
      expect(screen.queryByText("1234 chars")).not.toBeInTheDocument();
    });

    it("shows the summary and a retry affordance when the fetch fails", async () => {
      const user = userEvent.setup();
      let rejectFetch!: (e: unknown) => void;
      mocked.fetchPromise = new Promise<any>((_resolve, reject) => {
        rejectFetch = reject;
      });

      const steps = [
        {
          kind: "reasoning" as const,
          key: "reasoning:0",
          index: 0,
          summary: "Preview text",
          chars: 99,
        },
      ];

      renderProcessSteps({ steps });

      await user.click(screen.getByRole("button"));
      await user.click(screen.getByTestId("step-row-reasoning"));

      rejectFetch(new Error("network"));

      await waitFor(() => {
        expect(screen.getByTestId("step-fetch-error")).toBeInTheDocument();
      });
      expect(
        within(screen.getByTestId("step-fetch-error")).getByText("Preview text"),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
    });

    it("fetches full body when a reasoning step is expanded", async () => {
      const user = userEvent.setup();
      const steps = [
        { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "..." },
      ];

      renderProcessSteps({ steps });

      // 1. Click fold button → opens fold body with step rows.
      const foldButton = screen.getByRole("button");
      await user.click(foldButton);
      expect(foldButton).toHaveAttribute("aria-expanded", "true");

      // 2. Click step row button → should trigger lazy fetch.
      const stepButton = screen.getByTestId("step-row-reasoning");
      await user.click(stepButton);

      // useQuery enabled = needsFetch && open → should have fired.
      await waitFor(() => {
        expect(getMessageStep).toHaveBeenCalledWith("session-1", "msg-1", 0);
      });

      // 3. Resolve the promise → full body renders.
      const newValue = {
        index: 0,
        type: "reasoning",
        full_text: "Deep reasoning text that was not in the summary.",
      };
      mocked.resolveFetch!(newValue);
      resetFetchPromise(); // prepare for next test

      await waitFor(() => {
        expect(
          screen.getByText("Deep reasoning text that was not in the summary."),
        ).toBeInTheDocument();
      });
    });

    it("shows loading spinner during fetch", async () => {
      const user = userEvent.setup();
      const steps = [
        { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "..." },
      ];

      renderProcessSteps({ steps });

      // Open fold, then open step row.
      await user.click(screen.getByRole("button"));
      await user.click(screen.getByTestId("step-row-reasoning"));

      // While the promise is pending, should see loading.
      await waitFor(() => {
        expect(screen.getByText(/Loading/)).toBeInTheDocument();
      });
    });

    it("does not fetch when step already has full text", async () => {
      const user = userEvent.setup();
      const steps = [
        {
          kind: "reasoning" as const,
          key: "reasoning:0",
          index: 0,
          text: "Full reasoning text here",
          summary: "...",
        },
      ];

      renderProcessSteps({ steps });

      await user.click(screen.getAllByRole("button")[0]);
      await user.click(screen.getByTestId("step-row-reasoning"));

      // needsFetch is false because step.text exists.
      expect(getMessageStep).not.toHaveBeenCalled();
    });

    it("does not fetch when step already has full output", async () => {
      const user = userEvent.setup();
      const steps = [
        {
          kind: "tool_result" as const,
          key: "tool_result:0",
          index: 0,
          output: "result data",
          name: "search",
        },
      ];

      renderProcessSteps({ steps });

      await user.click(screen.getByRole("button"));
      await user.click(screen.getByTestId("step-row-tool_result"));

      expect(getMessageStep).not.toHaveBeenCalled();
      expect(screen.getByText("result data")).toBeInTheDocument();
    });

    it("caches fetched step within staleTime", async () => {
      const user = userEvent.setup();
      const steps = [
        { kind: "reasoning" as const, key: "reasoning:0", index: 0, summary: "..." },
      ];

      renderProcessSteps({ steps });

      // Open fold + step row.
      await user.click(screen.getByRole("button"));
      await user.click(screen.getByTestId("step-row-reasoning"));

      await waitFor(() => {
        expect(getMessageStep).toHaveBeenCalled();
      });

      // Close fold and re-open.
      await user.click(screen.getAllByRole("button")[0]);
      expect(screen.getAllByRole("button")[0]).toHaveAttribute("aria-expanded", "false");

      await user.click(screen.getAllByRole("button")[0]);
      await user.click(screen.getByTestId("step-row-reasoning"));

      // Should still be cached — no second call.
      expect(getMessageStep).toHaveBeenCalledTimes(1);
    });
  });
});

// ---------------------------------------------------------------------------
// Delegated sub-agent rendering (Issue #574)
// ---------------------------------------------------------------------------

function subagentStep(payloadOverrides: Record<string, unknown> = {}) {
  return {
    kind: "tool_result" as const,
    key: "tool_result:0",
    index: 0,
    name: "delegate_to_researcher",
    output: "child answer",
    subagent: {
      name: "Researcher",
      status: "complete",
      model_role: "@general",
      model_name: "Cheap Model",
      tools: ["web_search"],
      omitted: ["send_email"],
      duration_ms: 1500,
      tokens_in: 10,
      tokens_out: 5,
      prompt: "Find the answer.",
      steps: [
        { type: "reasoning", text: "Let me think" },
        { type: "function_call", name: "web_search", arguments: { q: "x" } },
        { type: "function_result", name: "web_search", output: "found" },
      ],
      ...payloadOverrides,
    },
  };
}

describe("ProcessSteps subagent rendering", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetFetchPromise();
  });

  afterEach(() => {
    resetFetchPromise();
  });

  async function expandSubagent(payloadOverrides: Record<string, unknown> = {}) {
    const user = userEvent.setup();
    renderProcessSteps({ steps: [subagentStep(payloadOverrides)] });
    await user.click(screen.getByRole("button")); // open the process fold
    const row = screen.getByTestId("subagent-row");
    await user.click(within(row).getByTestId("subagent-header"));
    return { user, row, body: screen.getByTestId("subagent-body") };
  }

  it("renders a subagent row with persona name and done status", async () => {
    const user = userEvent.setup();
    renderProcessSteps({ steps: [subagentStep()] });
    await user.click(screen.getByRole("button"));

    const row = screen.getByTestId("subagent-row");
    expect(row.textContent).toContain("Researcher");
    expect(row.textContent).toContain("done");
    expect(row.textContent).toContain("1.5s");
    expect(row.textContent).toContain("15 tok");
    expect(screen.queryByTestId("subagent-body")).not.toBeInTheDocument();
  });

  it("shows the parent brief and tool chips when expanded", async () => {
    const { body } = await expandSubagent();

    expect(within(body).getByTestId("subagent-prompt").textContent).toContain(
      "Find the answer.",
    );
    expect(body.textContent).toContain("@general");
    expect(body.textContent).toContain("Cheap Model");
    expect(body.textContent).toContain("web_search");
    expect(body.textContent).toContain("send_email — omitted");
  });

  it("renders the nested child timeline", async () => {
    const { user, body } = await expandSubagent();

    expect(body.textContent).toContain("Let me think");
    expect(
      within(body).getAllByTestId("step-row-tool_result").length,
    ).toBeGreaterThan(0);

    // Nested rows collapse like parent rows; expanding one reveals its body.
    await user.click(within(body).getByTestId("step-row-tool_result"));
    expect(body.textContent).toContain("found");
  });

  it("does not lazy-fetch nested step bodies", async () => {
    await expandSubagent();
    expect(getMessageStep).not.toHaveBeenCalled();
  });

  it("shows a working indicator while running", async () => {
    const user = userEvent.setup();
    renderProcessSteps({ steps: [subagentStep({ status: "running" })] });
    await user.click(screen.getByRole("button"));

    const row = screen.getByTestId("subagent-row");
    expect(row.textContent).toContain("working…");
    expect(row.textContent).not.toContain("done");
  });

  it("surfaces the error message on failure", async () => {
    const { body } = await expandSubagent({
      status: "error",
      error: "Subagent exceeded the 300s time limit.",
    });

    expect(within(body).getByTestId("subagent-error").textContent).toContain(
      "time limit",
    );
  });

  it("notes truncated activity", async () => {
    const { body } = await expandSubagent({ steps_truncated: true });
    expect(body.textContent).toContain("truncated");
  });

  it("renders a plain tool result without a subagent fold", async () => {
    const user = userEvent.setup();
    renderProcessSteps({
      steps: [
        {
          kind: "tool_result" as const,
          key: "tool_result:0",
          index: 0,
          name: "web_search",
          output: "plain",
        },
      ],
    });
    await user.click(screen.getByRole("button"));

    expect(screen.queryByTestId("subagent-row")).not.toBeInTheDocument();
    expect(screen.getByTestId("step-row-tool_result")).toBeInTheDocument();
  });

  it("renders a nested subagent inside the child that delegated it (Issue #757)", async () => {
    const user = userEvent.setup();
    renderProcessSteps({
      steps: [
        subagentStep({
          steps: [
            {
              type: "function_call",
              name: "delegate_to_coder",
              id: "inner-call",
            },
            {
              type: "function_result",
              name: "delegate_to_coder",
              id: "inner-call",
              output: "coded",
              subagent: {
                name: "Coder",
                status: "complete",
                depth: 1,
                steps: [],
              },
            },
          ],
        }),
      ],
    });
    await user.click(screen.getByRole("button"));

    let rows = screen.getAllByTestId("subagent-row");
    expect(rows).toHaveLength(1);
    await user.click(within(rows[0]).getByTestId("subagent-header"));

    rows = screen.getAllByTestId("subagent-row");
    expect(rows).toHaveLength(2);
    expect(rows[1].textContent).toContain("Coder");
    expect(rows[1].textContent).toContain("depth 1");
  });

  it("shows the provider for a child that ran on an external provider (Issue #760)", async () => {
    const user = userEvent.setup();
    renderProcessSteps({ steps: [subagentStep({ provider: "a2a" })] });
    await user.click(screen.getByRole("button"));

    const row = screen.getByTestId("subagent-row");
    expect(row.textContent).toContain("via a2a");
  });

  it("does not repeat the provider for the in-process hub child", async () => {
    const user = userEvent.setup();
    renderProcessSteps({ steps: [subagentStep({ provider: "hub" })] });
    await user.click(screen.getByRole("button"));

    const row = screen.getByTestId("subagent-row");
    expect(row.textContent).not.toContain("via hub");
  });
});

// ---------------------------------------------------------------------------
// Issue #622 — guest embeds must not call the user-only step endpoint
// ---------------------------------------------------------------------------

describe("ProcessSteps — guest mode (Issue #622)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetFetchPromise();
  });

  it("never fetches step bodies when allowLazyFetch is false", async () => {
    const user = userEvent.setup();
    const steps = [
      {
        kind: "reasoning" as const,
        key: "reasoning:0",
        index: 0,
        summary: "Guest preview",
        chars: 99,
      },
    ];

    renderProcessSteps({ steps, allowLazyFetch: false });

    // Open the fold, then the summary-only step row.
    await user.click(screen.getByRole("button"));
    await user.click(screen.getByTestId("step-row-reasoning"));
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(getMessageStep).not.toHaveBeenCalled();
    // The summary/fallback text is still shown without the fetch.
    expect(screen.getAllByText("Guest preview").length).toBeGreaterThan(0);
  });
});

// ---------------------------------------------------------------------------
// Issue #736 — a tool call's file path opens the workspace preview
// ---------------------------------------------------------------------------

describe("ProcessSteps — tool-call file references (Issue #736)", () => {
  it.each([
    [{ path: "src/app.ts", line: 7 }, { path: "src/app.ts", line: 7 }],
    [{ file_path: "src/app.ts", start_line: 7 }, { path: "src/app.ts", line: 7 }],
    [{ filePath: "src/app.ts", offset: 3 }, { path: "src/app.ts", line: 3 }],
    [{ path: "src/app.ts" }, { path: "src/app.ts", line: null }],
    [{ path: "/src/app.ts", line: 0 }, { path: "/src/app.ts", line: null }],
    [{ query: "src/app.ts" }, null],
    [{ path: 42 }, null],
    [undefined, null],
  ])("recognises %j as %j", (args, expected) => {
    expect(
      toolCallFileReference(args as Record<string, unknown> | undefined),
    ).toEqual(expected);
  });

  it("renders an accessible file link that opens the preview at its line and keeps the JSON args", async () => {
    const user = userEvent.setup();
    const unregister = registerWorkspaceTab({
      id: "@test/process-preview",
      kind: "preview",
      title: () => "Preview",
      icon: null,
      guide: { order: 0, description: "test preview" },
      render: () => null,
    });
    const sessionId = "process-file-link-session";
    try {
      const steps = [
        {
          kind: "tool_call" as const,
          key: "tool_call:0",
          index: 0,
          name: "read_file",
          args: { path: "src/app.ts", line: 7 },
        },
      ];
      renderProcessSteps({ steps, sessionId });

      await user.click(screen.getByRole("button"));
      await user.click(screen.getByTestId("step-row-tool_call"));
      const link = await screen.findByTestId("process-file-link");
      expect(link).toHaveTextContent("src/app.ts:7");
      expect(link.tagName).toBe("BUTTON");
      expect(link).toHaveAccessibleName(/src\/app\.ts:7/);
      // The JSON args display is still rendered.
      expect(screen.getByText(/"path": "src\/app\.ts"/)).toBeInTheDocument();
      expect(screen.getByText(/"line": 7/)).toBeInTheDocument();

      await user.click(link);
      const store = getSessionRailStore(sessionId);
      const tabs = store
        .getSnapshot()
        .tabs.filter((tab) => tab.kind === "preview");
      expect(tabs).toHaveLength(1);
      expect(tabs[0].params).toMatchObject({
        path: "src/app.ts",
        line: 7,
      });
      expect(typeof tabs[0].params.nav).toBe("number");
    } finally {
      unregister();
      localStorage.clear();
    }
  });
});
