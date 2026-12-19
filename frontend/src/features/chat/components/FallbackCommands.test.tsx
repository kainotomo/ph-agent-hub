// =============================================================================
// PH Agent Hub — fallback command buttons (Issue #770)
// =============================================================================
// A confined workspace tool result carries `fallback_commands`; these tests pin
// the parsing rule and that a click types the command into the user's terminal
// (and nothing is offered when there is no rail or no ready terminal).
// =============================================================================

import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const terminal = vi.hoisted(() => ({
  status: { hasRail: true, hasTab: true, ready: true },
  run: vi.fn((_sessionId: string, _command: string) => true),
}));

vi.mock("../../workspace/terminal/runInTerminal", () => ({
  useWorkspaceTerminalStatus: () => terminal.status,
  runInWorkspaceTerminal: (sessionId: string, command: string) =>
    terminal.run(sessionId, command),
}));

import {
  FallbackCommands,
  extractFallbackCommands,
} from "./FallbackCommands";

const COMMANDS = [
  "git push -u origin issue/770",
  "gh pr create --repo owner/repo --head issue/770 --base main --fill",
];

describe("extractFallbackCommands", () => {
  it("reads the fallback_commands array from a JSON result string", () => {
    const output = JSON.stringify({
      error_kind: "insufficient_permissions",
      fallback_commands: COMMANDS,
    });
    expect(extractFallbackCommands(output)).toEqual(COMMANDS);
  });

  it("returns nothing for plain text, other JSON shapes and bad JSON", () => {
    expect(extractFallbackCommands("Command failed")).toEqual([]);
    expect(extractFallbackCommands(undefined)).toEqual([]);
    expect(extractFallbackCommands(42)).toEqual([]);
    expect(extractFallbackCommands(JSON.stringify({ ok: true }))).toEqual([]);
    expect(extractFallbackCommands('{"fallback_commands": "nope"}')).toEqual([]);
    expect(extractFallbackCommands("{not json")).toEqual([]);
  });

  it("drops blank and non-string entries", () => {
    const output = JSON.stringify({
      fallback_commands: ["git push", "   ", 7, null, "git tag v1"],
    });
    expect(extractFallbackCommands(output)).toEqual(["git push", "git tag v1"]);
  });
});

describe("FallbackCommands", () => {
  beforeEach(() => {
    terminal.status = { hasRail: true, hasTab: true, ready: true };
    terminal.run.mockClear();
    terminal.run.mockReturnValue(true);
  });

  it("renders one labelled button per command", () => {
    render(<FallbackCommands sessionId="sess-1" commands={COMMANDS} />);
    const buttons = screen.getAllByRole("button", { name: /Run in terminal/ });
    expect(buttons).toHaveLength(2);
    expect(
      screen.getByLabelText(`Run in terminal: ${COMMANDS[0]}`),
    ).toBeInTheDocument();
    expect(screen.getByText(COMMANDS[1])).toBeInTheDocument();
  });

  it("types the clicked command into the terminal", async () => {
    const user = userEvent.setup();
    render(<FallbackCommands sessionId="sess-1" commands={COMMANDS} />);

    await user.click(screen.getByLabelText(`Run in terminal: ${COMMANDS[1]}`));

    expect(terminal.run).toHaveBeenCalledWith("sess-1", COMMANDS[1]);
    expect(screen.getByRole("status").textContent).toContain(
      `Sent to the terminal: ${COMMANDS[1]}`,
    );
  });

  it("disables the buttons until the terminal is ready", () => {
    terminal.status = { hasRail: true, hasTab: false, ready: false };
    render(<FallbackCommands sessionId="sess-1" commands={COMMANDS} />);
    for (const button of screen.getAllByRole("button")) {
      expect(button).toBeDisabled();
    }
  });

  it("renders nothing for a session with no workspace rail", () => {
    terminal.status = { hasRail: false, hasTab: false, ready: false };
    const { container } = render(
      <FallbackCommands sessionId="sess-1" commands={COMMANDS} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when there are no commands", () => {
    const { container } = render(
      <FallbackCommands sessionId="sess-1" commands={[]} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
