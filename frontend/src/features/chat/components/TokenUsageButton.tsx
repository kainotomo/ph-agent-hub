// =============================================================================
// PH Agent Hub — TokenUsageButton
// =============================================================================
// Pure presentational component showing token usage stats.
// No data fetching, no query hooks, no service imports (except SessionUsageData type).
// =============================================================================

import React from "react";
import { Button, Popover, Spin, Typography } from "antd";
import { ThunderboltOutlined } from "@ant-design/icons";
import type { SessionUsageData } from "../services/chat";
import { formatCacheHitPercent, formatTokensCompact, formatTokensExact } from "../utils/formatMetrics";

const { Text } = Typography;

export interface TokenUsageButtonProps {
  usage?: SessionUsageData;
  isLoading: boolean;
  isError: boolean;
  /** Issue #573 — icon-only rendering for the single-line phone toolbar. */
  compact?: boolean;
}

export const TokenUsageButton = React.memo(function TokenUsageButton({
  usage,
  isLoading,
  isError,
  compact = false,
}: TokenUsageButtonProps) {
  // Loading state
  if (isLoading) {
    return (
      <div data-testid="token-usage-loading">
        <Spin size="small" />
      </div>
    );
  }

  // Error state
  if (isError) {
    return (
      <div data-testid="token-usage-error">
        <Text style={{ fontSize: 12, color: "#8c8c8c" }}>n/a</Text>
      </div>
    );
  }

  // DSH hides the usage pill until the session actually billed something.
  if (
    usage &&
    usage.tokens_total === 0 &&
    (usage.cache_write_tokens ?? 0) === 0
  ) {
    return null;
  }

  // Normal state — text button with popover
  const cacheHitText = formatCacheHitPercent(
    // `null` means the session never reported a cache field; 0 means a real
    // cache miss and must render as 0%.
    usage!.cache_hit_percent == null ? null : usage!.cached_input_tokens,
    usage!.tokens_in,
  );
  const buttonLabel = `${formatTokensCompact(usage!.tokens_total)} tok · Cache hit ${cacheHitText}`;

  const popoverContent = (
    <div data-testid="token-usage-popover" style={{ minWidth: 220 }}>
      <Text strong style={{ fontSize: 13, display: "block", marginBottom: 8 }}>
        Token usage
      </Text>
      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
        <div style={{ display: "flex", justifyContent: "space-between" }}>
          <Text style={{ fontSize: 12 }}>{formatTokensExact(usage!.tokens_total)} tok total</Text>
        </div>
        {cacheHitText !== "\u2014" && (
          <div style={{ display: "flex", justifyContent: "space-between" }}>
            <Text style={{ fontSize: 12 }}>Cache hit</Text>
            <Text style={{ fontSize: 12 }}>{cacheHitText}</Text>
          </div>
        )}
        {usage!.tokens_in > 0 && (
          <>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <Text style={{ fontSize: 12 }}>Uncached input</Text>
              <Text style={{ fontSize: 12 }}>{formatTokensExact(usage!.uncached_input_tokens)} tok</Text>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between" }}>
              <Text style={{ fontSize: 12 }}>Cached input</Text>
              <Text style={{ fontSize: 12 }}>{formatTokensExact(usage!.cached_input_tokens)} tok</Text>
            </div>
            {(usage!.cache_write_tokens ?? 0) > 0 && (
              <div style={{ display: "flex", justifyContent: "space-between" }}>
                <Text style={{ fontSize: 12 }}>Cache write</Text>
                <Text style={{ fontSize: 12 }}>{formatTokensExact(usage!.cache_write_tokens)} tok</Text>
              </div>
            )}
          </>
        )}
        {usage!.tokens_out > 0 && (
          <div style={{ display: "flex", justifyContent: "space-between" }}>
            <Text style={{ fontSize: 12 }}>Output</Text>
            <Text style={{ fontSize: 12 }}>{formatTokensExact(usage!.tokens_out)} tok</Text>
          </div>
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
        data-testid="token-usage-button"
        type="text"
        size="small"
        icon={compact ? <ThunderboltOutlined /> : undefined}
        aria-label={compact ? `Token usage: ${buttonLabel}` : undefined}
        title={compact ? buttonLabel : undefined}
        style={{ fontSize: 12, ...(compact ? { paddingInline: 6 } : null) }}
      >
        {compact ? null : buttonLabel}
      </Button>
    </Popover>
  );
});

export default TokenUsageButton;
