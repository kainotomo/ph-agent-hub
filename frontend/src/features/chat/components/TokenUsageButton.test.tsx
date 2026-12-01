import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TokenUsageButton } from "./TokenUsageButton";
import type { SessionUsageData } from "../services/chat";

const baseUsage: SessionUsageData = {
  turns: 10,
  steps: 42,
  tool_steps: 17,
  tool_calls: 57,
  budget_exceeded_turns: 0,
  tokens_in: 1755349,
  tokens_out: 36808,
  tokens_total: 1798557,
  cached_input_tokens: 1718912,
  uncached_input_tokens: 42837,
  cache_write_tokens: 0,
  cache_hit_percent: 97.6,
  llm_time_ms: 12000,
  tool_time_ms: 3000,
  avg_ttft_ms: 250,
  tps: 150,
  has_timing_data: true,
  timing_model: "round",
};

describe("TokenUsageButton", () => {
  it("renders populated button label with DSH numbers", () => {
    render(
      <TokenUsageButton usage={baseUsage} isLoading={false} isError={false} />
    );

    const button = screen.getByTestId("token-usage-button");
    expect(button).toHaveTextContent("1.8M tok");
    expect(button).toHaveTextContent("Cache hit 98%");
  });

  it("opens popover and shows all token usage details", async () => {
    render(
      <TokenUsageButton usage={baseUsage} isLoading={false} isError={false} />
    );

    const button = screen.getByTestId("token-usage-button");
    await userEvent.click(button);

    expect(screen.getByTestId("token-usage-popover")).toBeInTheDocument();
    expect(screen.getByText("Token usage")).toBeInTheDocument();
    expect(screen.getByText("1,798,557 tok total")).toBeInTheDocument();
    expect(screen.getByText("98%")).toBeInTheDocument();
    expect(screen.getByText("42,837 tok")).toBeInTheDocument();
    expect(screen.getByText("1,718,912 tok")).toBeInTheDocument();
    expect(screen.getByText("36,808 tok")).toBeInTheDocument();
  });

  it("shows '—' when there is no prompt-side token data", async () => {
    const nullUsage = {
      ...baseUsage,
      tokens_in: 0,
      cached_input_tokens: 0,
      tokens_out: 100,
      tokens_total: 100,
      cache_hit_percent: null,
    };
    render(
      <TokenUsageButton usage={nullUsage} isLoading={false} isError={false} />
    );

    const button = screen.getByTestId("token-usage-button");
    expect(button).toHaveTextContent("Cache hit —");

    // Open popover
    await userEvent.click(button);
    // Use document.querySelector for popover (antd Popover renders in a portal)
    const popover = document.querySelector('[data-testid="token-usage-popover"]');
    expect(popover).toBeInTheDocument();
    expect(popover!.textContent).not.toContain("Cache hit");
  });

  it("never rounds a partial cache hit to 100%", async () => {
    const almostCached = {
      ...baseUsage,
      tokens_in: 1000,
      cached_input_tokens: 996,
      tokens_out: 0,
      tokens_total: 1000,
    };
    render(
      <TokenUsageButton usage={almostCached} isLoading={false} isError={false} />
    );

    const button = screen.getByTestId("token-usage-button");
    expect(button).toHaveTextContent("Cache hit 99.6%");
    expect(button).not.toHaveTextContent("Cache hit 100%");
  });

  it("shows a cache-write row only when the provider reported one", async () => {
    const withWrite = {
      ...baseUsage,
      tokens_in: 1000,
      cached_input_tokens: 200,
      cache_write_tokens: 100,
      tokens_out: 50,
      tokens_total: 1050,
    };
    render(
      <TokenUsageButton usage={withWrite} isLoading={false} isError={false} />
    );

    await userEvent.click(screen.getByTestId("token-usage-button"));
    expect(screen.getByText("Cache write")).toBeInTheDocument();
    expect(screen.getByText("100 tok")).toBeInTheDocument();
  });

  it("hides the usage pill when nothing was billed", () => {
    const empty = {
      ...baseUsage,
      tokens_in: 0,
      tokens_out: 0,
      tokens_total: 0,
      cached_input_tokens: 0,
      cache_write_tokens: 0,
    };
    render(
      <TokenUsageButton usage={empty} isLoading={false} isError={false} />
    );

    expect(screen.queryByTestId("token-usage-button")).not.toBeInTheDocument();
  });

  it("shows loading state when isLoading is true", () => {
    render(
      <TokenUsageButton usage={baseUsage} isLoading={true} isError={false} />
    );

    expect(screen.getByTestId("token-usage-loading")).toBeInTheDocument();
  });

  it("shows error state when isError is true", () => {
    render(
      <TokenUsageButton usage={baseUsage} isLoading={false} isError={true} />
    );

    expect(screen.getByTestId("token-usage-error")).toBeInTheDocument();
  });
});
