// =============================================================================
// PH Agent Hub — fallback commands as one-click terminal input (Issue #770)
// =============================================================================
// A confined workspace session cannot push to GitHub itself: the hub tools
// answer with `fallback_commands` for the user to run in their own shell.
// This renders those commands with a **Run in terminal** button that types the
// command into the session's open Terminal tab — the user's own keystroke.
//
// It never allocates a terminal and never runs anything without a click: with
// no Terminal tab the buttons are disabled and say what to open first.
// =============================================================================

import { useState } from "react";
import { Button, Space, Tooltip, Typography } from "antd";
import { CodeOutlined } from "@ant-design/icons";
import {
  runInWorkspaceTerminal,
  useWorkspaceTerminalStatus,
} from "../../workspace/terminal/runInTerminal";

const { Text } = Typography;

/**
 * The `fallback_commands` array carried by a tool result, or `[]`.
 *
 * Only a JSON object string with a non-empty list of non-blank strings counts;
 * anything else (plain text, another JSON shape, a parse failure) yields `[]`
 * so the ordinary result rendering is untouched.
 */
export function extractFallbackCommands(output: unknown): string[] {
  if (typeof output !== "string") return [];
  const trimmed = output.trim();
  if (!trimmed.startsWith("{")) return [];
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== "object") return [];
    const commands = (parsed as { fallback_commands?: unknown }).fallback_commands;
    if (!Array.isArray(commands)) return [];
    return commands.filter(
      (command): command is string =>
        typeof command === "string" && command.trim().length > 0,
    );
  } catch {
    return [];
  }
}

interface FallbackCommandsProps {
  sessionId: string;
  commands: string[];
}

export function FallbackCommands({ sessionId, commands }: FallbackCommandsProps) {
  const status = useWorkspaceTerminalStatus(sessionId);
  const [notice, setNotice] = useState<string | null>(null);

  if (commands.length === 0) return null;
  // No workspace rail => no shell to type into: leave the result's plain
  // rendering alone.
  if (!status.hasRail) return null;

  const disabled = !status.ready;
  const reason = !status.hasTab
    ? "Open the Terminal tab in the workspace rail first"
    : "The terminal is not connected yet";

  const run = (command: string) => {
    const ok = runInWorkspaceTerminal(sessionId, command);
    setNotice(
      ok
        ? `Sent to the terminal: ${command}`
        : "Nothing was typed — the terminal is not ready.",
    );
  };

  return (
    <div
      data-testid="fallback-commands"
      style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 4 }}
    >
      {commands.map((command) => (
        <Space key={command} size={6} wrap style={{ maxWidth: "100%" }}>
          <Text code style={{ fontSize: 12, whiteSpace: "pre-wrap" }}>
            {command}
          </Text>
          <Tooltip title={disabled ? reason : "Type this into the Terminal tab"}>
            <Button
              size="small"
              icon={<CodeOutlined />}
              disabled={disabled}
              aria-label={`Run in terminal: ${command}`}
              onClick={() => run(command)}
            >
              Run in terminal
            </Button>
          </Tooltip>
        </Space>
      ))}
      {notice && (
        <Text type="secondary" style={{ fontSize: 11 }} role="status">
          {notice}
        </Text>
      )}
    </div>
  );
}
