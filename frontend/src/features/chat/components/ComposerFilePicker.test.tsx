// =============================================================================
// PH Agent Hub — composer file picker tests (Issue #754)
// =============================================================================
// The popover is presentational: it renders the listbox, marks the active
// option, reports hover/pick and draws the status/error/empty lines.  All of
// the behaviour (requests, keys, what picking does) lives in the hook and is
// covered by useWorkspaceMentions.test.tsx.
// =============================================================================

import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  COMPOSER_FILE_PICKER_ID,
  ComposerFilePicker,
  composerFileOptionId,
} from "./ComposerFilePicker";
import type { MentionItem } from "./composerMentions";

const ITEMS: MentionItem[] = [
  { path: "src", type: "directory" },
  { path: "README.md", type: "file" },
];

function renderPicker(overrides: Record<string, unknown> = {}) {
  const onPick = vi.fn();
  const onHover = vi.fn();
  render(
    <ComposerFilePicker
      items={ITEMS}
      activeIndex={0}
      loading={false}
      error={null}
      note={null}
      emptyLabel="No matching files"
      onPick={onPick}
      onHover={onHover}
      {...overrides}
    />,
  );
  return { onPick, onHover };
}

afterEach(() => {
  cleanup();
});

describe("ComposerFilePicker", () => {
  it("draws a listbox whose options name the files and folders", () => {
    renderPicker();
    const list = screen.getByRole("listbox");
    expect(list).toHaveAttribute("id", COMPOSER_FILE_PICKER_ID);

    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveAttribute(
      "id",
      composerFileOptionId(0),
    );
    expect(options[0]).toHaveTextContent("src/");
    expect(options[1]).toHaveTextContent("README.md");
  });

  it("marks exactly the active option as selected", () => {
    renderPicker({ activeIndex: 1 });
    const options = screen.getAllByRole("option");
    expect(options[0]).toHaveAttribute("aria-selected", "false");
    expect(options[1]).toHaveAttribute("aria-selected", "true");
  });

  it("reports hover and pick with the clicked entry", async () => {
    const user = userEvent.setup();
    const { onPick, onHover } = renderPicker();

    await user.hover(screen.getByTestId("composer-file-option-1"));
    expect(onHover).toHaveBeenCalledWith(1);

    await user.click(screen.getByTestId("composer-file-option-1"));
    expect(onPick).toHaveBeenCalledWith(ITEMS[1]);
  });

  it("keeps focus in the composer when an option is pressed", () => {
    renderPicker();
    const option = screen.getByTestId("composer-file-option-0");
    const event = new MouseEvent("mousedown", {
      bubbles: true,
      cancelable: true,
    });
    option.dispatchEvent(event);
    // The handler cancelled the default so the textarea never loses focus.
    expect(event.defaultPrevented).toBe(true);
  });

  it("reports an error, a loading state, an empty result and a note", () => {
    const { unmount } = render(
      <ComposerFilePicker
        items={[]}
        activeIndex={0}
        loading={false}
        error="This workspace connection is disabled. (connection_disabled)"
        note={null}
        emptyLabel="No matching files"
        onPick={vi.fn()}
        onHover={vi.fn()}
      />,
    );
    expect(screen.getByTestId("composer-file-picker-error")).toHaveTextContent(
      "connection_disabled",
    );
    // An error is not also reported as "no matching files".
    expect(screen.queryByTestId("composer-file-picker-status")).toBeNull();
    unmount();

    renderPicker({ items: [], loading: true });
    expect(
      screen.getByTestId("composer-file-picker-status"),
    ).toHaveTextContent("Searching…");
    cleanup();

    renderPicker({ items: [], loading: false });
    expect(
      screen.getByTestId("composer-file-picker-status"),
    ).toHaveTextContent("No matching files");
    cleanup();

    renderPicker({ note: "…and 12 more" });
    expect(
      screen.getByTestId("composer-file-picker-status"),
    ).toHaveTextContent("…and 12 more");
  });
});
