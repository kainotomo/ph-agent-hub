// =============================================================================
// PH Agent Hub — SessionStatsButton
// =============================================================================
// Pure presentational component showing session usage stats.
// No data fetching, no query hooks, no service imports (except SessionUsageData type).
// =============================================================================

import React from "react";
import { Button, Popover, Spin, Typography } from "antd";
import { BarChartOutlined } from "@ant-design/icons";
import type { SessionUsageData } from "../services/chat";
import { formatDuration, formatTps } from "../utils/formatMetrics";

const { Text } = Typography;

export interface SessionStatsButtonProps {
  usage?: SessionUsageData;
  isLoading: boolean;
  isError: boolean;
  /** Issue #573 — icon-only rendering for the single-line phone toolbar. */
  compact?: boolean;
}

export const SessionStatsButton = React.memo(function SessionStatsButton({
  usage,
  isLoading,
  isError,
  compact = false,
}: SessionStatsButtonProps) {
  // Loading state
  if (isLoading) {
    return (
      <div data-testid="session-stats-loading">
        <Spin size="small" />
      </div>
    );
  }

  // Error state
  if (isError) {
    return (
      <div data-testid="session-stats-error">
        <Text style={{ fontSize: 12, color: "#8c8c8c" }}>n/a</Text>
      </div>
    );
  }

  // DSH hides the activity pill until the session has at least one turn/step.
  if (usage && usage.turns === 0 && usage.steps === 0) {
    return null;
  }

  // Normal state — text button with popover
  const buttonLabel = `${usage!.turns} turns · ${usage!.steps} steps · ${formatTps(usage!.tps)}`;

  const timingNote = (() => {
    switch (usage!.timing_model) {
      case "turn":
        return "Legacy timing: turn wall minus tool time; TTFT/TPS unavailable.";
      case "workflow_executor":
        return "Workflow executor time includes tool execution; TTFT/TPS unavailable.";
      case "mixed":
        return "Mixed timing sources: round-based and legacy/workflow turns.";
      case "none":
        return "No timing data recorded for this session.";
      default:
        return null;
    }
  })();

  const row = (label: string, value: string) => (
    <div style={{ display: "flex", justifyContent: "space-between" }}>
      <Text style={{ fontSize: 12 }}>{label}</Text>
      <Text style={{ fontSize: 12 }}>{value}</Text>
    </div>
  );

  const popoverContent = (
    <div data-testid="session-stats-popover" style={{ minWidth: 240 }}>
      <Text strong style={{ fontSize: 13, display: "block", marginBottom: 8 }}>
        Session statistics
      </Text>
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        {usage!.llm_time_ms > 0 && row("LLM time", formatDuration(usage!.llm_time_ms))}
        {usage!.tool_time_ms > 0 && row("Tool time", formatDuration(usage!.tool_time_ms))}
        {usage!.avg_ttft_ms != null && row("Avg time to first token (TTFT)", formatDuration(usage!.avg_ttft_ms))}
        {usage!.tps != null && row("Tokens per second (TPS)", formatTps(usage!.tps))}
        {(usage!.steps > 0 || usage!.tool_calls > 0) &&
          row("Steps / tool calls", `${usage!.steps} / ${usage!.tool_calls}`)}
        {usage!.budget_exceeded_turns > 0 &&
          row("Budget-exceeded turns", String(usage!.budget_exceeded_turns))}
        {timingNote != null && (
          <Text style={{ fontSize: 11, color: "#8c8c8c", marginTop: 4, display: "block" }}>
            {timingNote}
          </Text>
        )}
      </div>
    </div>
  );

  return (
    <Popover
      content={popoverContent}
      trigger="click"
      placement="topLeft"
    >
      <Button
        data-testid="session-stats-button"
        type="text"
        size="small"
        icon={compact ? <BarChartOutlined /> : undefined}
        aria-label={compact ? `Session statistics: ${buttonLabel}` : undefined}
        title={compact ? buttonLabel : undefined}
        style={{ fontSize: 12, ...(compact ? { paddingInline: 6 } : null) }}
      >
        {compact ? null : buttonLabel}
      </Button>
    </Popover>
  );
});

export default SessionStatsButton;
