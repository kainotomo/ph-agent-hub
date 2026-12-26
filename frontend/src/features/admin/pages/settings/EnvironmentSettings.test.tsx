// =============================================================================
// PH Agent Hub — EnvironmentSettings Tests (Issue #765)
// =============================================================================
// The screen is rendered from the backend schema: it must show the field
// metadata, keep an environment-pinned field read-only, badge restart-required
// fields and save only what the admin changed.
// =============================================================================

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { EnvironmentSettings } from "./EnvironmentSettings";
import type { SettingsSchema } from "../../services/admin";

const { mockGetSchema, mockUpdateSettings } = vi.hoisted(() => ({
  mockGetSchema: vi.fn(),
  mockUpdateSettings: vi.fn(),
}));

vi.mock("../../services/admin", () => ({
  getSettingsSchema: (...args: unknown[]) => mockGetSchema(...args),
  // Issue #803 — TanStack Query calls mutationFn(variables, context); the
  // real updateSettings takes one argument, so the spy mirrors that.
  updateSettings: (settings: Record<string, string>) =>
    mockUpdateSettings(settings),
}));

const SCHEMA: SettingsSchema = {
  precedence: "environment",
  refresh_seconds: 30,
  categories: [
    {
      id: "agent",
      title: "Agent loop",
      description: "Step and token budgets of the agent loop.",
      fields: [
        {
          key: "AGENT_MAX_STEPS",
          label: "Max steps",
          description: "Maximum number of tool-call rounds.",
          type: "int",
          default: 50,
          min: 1,
          max: 500,
          unit: "rounds",
          restart_required: false,
          deprecated: false,
          value: 50,
          source: "default",
        },
        {
          key: "AGENT_LOOP_DETECTION_ENABLED",
          label: "Loop detection",
          description: "Terminate a turn when the same tool call repeats.",
          type: "bool",
          default: true,
          min: null,
          max: null,
          unit: null,
          restart_required: false,
          deprecated: false,
          value: true,
          source: "db",
        },
        {
          key: "LOGIN_RATE_LIMIT",
          label: "Login rate limit",
          description: "Per-IP limit for the login endpoint.",
          type: "rate_limit",
          default: "5/minute",
          min: null,
          max: null,
          unit: null,
          restart_required: true,
          deprecated: false,
          value: "5/minute",
          source: "env",
        },
      ],
    },
  ],
};

function renderComponent() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <EnvironmentSettings />
    </QueryClientProvider>,
  );
}

describe("EnvironmentSettings", () => {
  beforeEach(() => {
    mockGetSchema.mockResolvedValue(SCHEMA);
    mockUpdateSettings.mockResolvedValue({ settings: {} });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders the categories from the schema", async () => {
    renderComponent();
    expect(await screen.findByText("Agent loop")).toBeInTheDocument();
    expect(screen.getByText("3 settings")).toBeInTheDocument();
  });

  it("marks an environment-pinned field read-only", async () => {
    const user = userEvent.setup();
    renderComponent();
    await screen.findByText("Agent loop");
    await user.click(screen.getByText("Agent loop"));

    const input = await screen.findByLabelText("LOGIN_RATE_LIMIT");
    expect(input).toBeDisabled();
    expect(input).toHaveValue("5/minute");
    expect(screen.getAllByText("set by environment").length).toBeGreaterThan(0);
    expect(screen.getByText("restart required")).toBeInTheDocument();
  });

  it("saves only the field the admin changed", async () => {
    const user = userEvent.setup();
    renderComponent();
    await screen.findByText("Agent loop");
    await user.click(screen.getByText("Agent loop"));

    const input = await screen.findByLabelText("AGENT_MAX_STEPS");
    await user.clear(input);
    await user.type(input, "25");

    const save = screen.getByRole("button", {
      name: /save environment settings/i,
    });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);

    await waitFor(() => expect(mockUpdateSettings).toHaveBeenCalledTimes(1));
    expect(mockUpdateSettings).toHaveBeenCalledWith({ AGENT_MAX_STEPS: "25" });
  });
});
