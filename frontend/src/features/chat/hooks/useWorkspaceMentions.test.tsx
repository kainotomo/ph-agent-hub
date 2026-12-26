// =============================================================================
// PH Agent Hub — useWorkspaceMentions tests (Issue #754)
// =============================================================================
// The `@` picker's behaviour: when it is enabled, what it requests, the one
// in-flight request rule, the keyboard contract (Enter must still send when
// there is nothing to pick), the plain-text token, and the chips that mirror
// the draft.  The #733 session file API is mocked.
// =============================================================================

import { act, renderHook, waitFor } from "@testing-library/react";
import { useLayoutEffect, useState } from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  RefObject,
} from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MENTION_DEBOUNCE_MS,
  MENTION_RESULT_CAP,
  useWorkspaceMentions,
} from "./useWorkspaceMentions";
import type {
  SessionFileEntry,
  SessionFileListing,
  SessionFileSearchResult,
} from "../../../services/workspaces";

const workspaceMocks = vi.hoisted(() => ({
  listSessionFiles: vi.fn(),
  searchSessionFiles: vi.fn(),
}));

vi.mock("../../../services/workspaces", () => workspaceMocks);

function listing(
  entries: SessionFileEntry[],
  overrides: Partial<SessionFileListing> = {},
): SessionFileListing {
  return {
    path: "",
    absolute_path: "/srv/repo",
    entries,
    truncated: false,
    ...overrides,
  };
}

function searchResult(
  paths: Array<{ path: string; type: "file" | "directory" }>,
  overrides: Partial<SessionFileSearchResult> = {},
): SessionFileSearchResult {
  return {
    matches: paths,
    truncated: false,
    incomplete: false,
    limit: 500,
    ...overrides,
  };
}

const created: HTMLElement[] = [];

function setup(initial = "", enabled = true) {
  const textarea = document.createElement("textarea");
  document.body.appendChild(textarea);
  created.push(textarea);
  const textareaRef = {
    current: textarea,
  } as RefObject<HTMLTextAreaElement | null>;
  const setter = { current: (_value: string) => {} };
  const view = renderHook(() => {
    const [value, setValue] = useState(initial);
    setter.current = setValue;
    // Issue #803 — a controlled textarea receives `value` from React during
    // the commit, before the hook's passive effect runs.  This element is not
    // rendered by React, and jsdom clamps setSelectionRange to
    // textarea.value.length, so mirror the value write here.
    useLayoutEffect(() => {
      textarea.value = value;
    }, [value]);
    const api = useWorkspaceMentions({
      sessionId: "sess-1",
      enabled,
      value,
      caret: value.length,
      setValue,
      textareaRef,
    });
    return { api, value };
  });
  return {
    view,
    textarea,
    type: (next: string) =>
      act(() => {
        setter.current(next);
      }),
  };
}

function key(
  name: string,
  options: { composing?: boolean } = {},
): ReactKeyboardEvent<HTMLTextAreaElement> {
  return {
    key: name,
    nativeEvent: { isComposing: options.composing === true },
    preventDefault: vi.fn(),
  } as unknown as ReactKeyboardEvent<HTMLTextAreaElement>;
}

async function flush() {
  await act(async () => {
    await Promise.resolve();
  });
  await act(async () => {
    await Promise.resolve();
  });
}

beforeEach(() => {
  workspaceMocks.listSessionFiles.mockReset();
  workspaceMocks.searchSessionFiles.mockReset();
  workspaceMocks.listSessionFiles.mockResolvedValue(
    listing([
      { name: "src", type: "directory", size: null },
      { name: "README.md", type: "file", size: 12 },
      { name: "socket", type: "other", size: null },
    ]),
  );
  workspaceMocks.searchSessionFiles.mockResolvedValue(searchResult([]));
});

afterEach(() => {
  while (created.length > 0) created.pop()?.remove();
});

describe("useWorkspaceMentions — availability", () => {
  it("is inert when the session has no visible workspace rail", async () => {
    const { view, type } = setup("", false);
    expect(view.result.current.api.open).toBe(false);

    await type("@src");
    await flush();

    expect(view.result.current.api.open).toBe(false);
    expect(view.result.current.api.items).toEqual([]);
    expect(workspaceMocks.listSessionFiles).not.toHaveBeenCalled();
    expect(workspaceMocks.searchSessionFiles).not.toHaveBeenCalled();
    // Enter must still send the message.
    expect(view.result.current.api.handleKeyDown(key("Enter"))).toBe(false);
  });

  it("opens for a bare @ and lists the workspace root once", async () => {
    const { view } = setup("@");

    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );
    expect(workspaceMocks.listSessionFiles).toHaveBeenCalledTimes(1);
    expect(workspaceMocks.listSessionFiles).toHaveBeenCalledWith(
      "sess-1",
      "",
      false,
    );
    // Entries of type `other` are never offered.
    expect(view.result.current.api.items).toEqual([
      { path: "src", type: "directory" },
      { path: "README.md", type: "file" },
    ]);
    expect(view.result.current.api.open).toBe(true);
  });

  it("caps a long listing and says how many entries were left out", async () => {
    const entries: SessionFileEntry[] = [];
    for (let index = 0; index < MENTION_RESULT_CAP + 7; index += 1) {
      entries.push({ name: `file-${index}.txt`, type: "file", size: 1 });
    }
    workspaceMocks.listSessionFiles.mockResolvedValue(listing(entries));
    const { view } = setup("@");

    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(MENTION_RESULT_CAP),
    );
    expect(view.result.current.api.note).toBe("…and 7 more");
  });

  it("surfaces the server truncation flag instead of hiding it", async () => {
    workspaceMocks.listSessionFiles.mockResolvedValue(
      listing([{ name: "a.txt", type: "file", size: 1 }], {
        truncated: true,
      }),
    );
    const { view } = setup("@");

    await waitFor(() =>
      expect(view.result.current.api.note).toMatch(/cut off/i),
    );
  });
});

describe("useWorkspaceMentions — requests", () => {
  it("debounces a typed query and sends one search request", async () => {
    vi.useFakeTimers();
    try {
      workspaceMocks.searchSessionFiles.mockResolvedValue(
        searchResult([{ path: "src/main.ts", type: "file" }]),
      );
      const { view } = setup("@ma");

      expect(workspaceMocks.searchSessionFiles).not.toHaveBeenCalled();
      expect(view.result.current.api.loading).toBe(true);

      await act(async () => {
        vi.advanceTimersByTime(MENTION_DEBOUNCE_MS);
      });
      await flush();

      expect(workspaceMocks.searchSessionFiles).toHaveBeenCalledTimes(1);
      const [sessionId, options] =
        workspaceMocks.searchSessionFiles.mock.calls[0];
      expect(sessionId).toBe("sess-1");
      expect(options).toMatchObject({
        query: "ma",
        includeHidden: false,
        respectGitignore: true,
      });
      expect(Array.isArray(options.exclude)).toBe(true);
      expect(options.exclude).toContain("node_modules");
      expect(view.result.current.api.items).toEqual([
        { path: "src/main.ts", type: "file" },
      ]);
      expect(view.result.current.api.loading).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores a late answer for a query the user has already changed", async () => {
    vi.useFakeTimers();
    try {
      let resolveFirst: (value: SessionFileSearchResult) => void = () => {};
      const first = new Promise<SessionFileSearchResult>((resolve) => {
        resolveFirst = resolve;
      });
      workspaceMocks.searchSessionFiles
        .mockReturnValueOnce(first)
        .mockResolvedValueOnce(
          searchResult([{ path: "second.ts", type: "file" }]),
        );

      const { view, type } = setup("@a");
      await act(async () => {
        vi.advanceTimersByTime(MENTION_DEBOUNCE_MS);
      });
      expect(workspaceMocks.searchSessionFiles).toHaveBeenCalledTimes(1);

      await type("@ab");
      await act(async () => {
        vi.advanceTimersByTime(MENTION_DEBOUNCE_MS);
      });
      await flush();
      expect(view.result.current.api.items).toEqual([
        { path: "second.ts", type: "file" },
      ]);

      // The first request's answer arrives after it was superseded.
      await act(async () => {
        resolveFirst(searchResult([{ path: "first.ts", type: "file" }]));
      });
      await flush();
      expect(view.result.current.api.items).toEqual([
        { path: "second.ts", type: "file" },
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("turns a failed request into one classified line, never a throw", async () => {
    workspaceMocks.listSessionFiles.mockRejectedValue(
      Object.assign(new Error("refused"), {
        status: 409,
        code: "connection_disabled",
      }),
    );
    const { view } = setup("@");

    await waitFor(() => expect(view.result.current.api.error).toBeTruthy());
    expect(view.result.current.api.error).toMatch(/disabled/i);
    expect(view.result.current.api.error).toMatch(/connection_disabled/);
    expect(view.result.current.api.items).toEqual([]);
    expect(view.result.current.api.loading).toBe(false);
  });

  it("says so when the search matched nothing", async () => {
    vi.useFakeTimers();
    try {
      const { view } = setup("@zzz");
      await act(async () => {
        vi.advanceTimersByTime(MENTION_DEBOUNCE_MS);
      });
      await flush();

      expect(workspaceMocks.searchSessionFiles).toHaveBeenCalledTimes(1);
      expect(view.result.current.api.items).toEqual([]);
      expect(view.result.current.api.loading).toBe(false);
      expect(view.result.current.api.emptyLabel).toBe("No matching files");
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("useWorkspaceMentions — keyboard and picking", () => {
  it("picks the active entry on Enter and inserts the plain-text token", async () => {
    const { view } = setup("@");
    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );

    let consumed = false;
    await act(async () => {
      consumed = view.result.current.api.handleKeyDown(key("Enter"));
    });

    expect(consumed).toBe(true);
    expect(view.result.current.value).toBe("`src/` ");
    // The trigger is gone, so the picker is closed.
    expect(view.result.current.api.open).toBe(false);
    expect(view.result.current.api.chips).toEqual([
      { token: "`src/`", path: "src", type: "directory" },
    ]);
  });

  it("moves the active row with the arrow keys and wraps around", async () => {
    const { view } = setup("@");
    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );

    await act(async () => {
      view.result.current.api.handleKeyDown(key("ArrowDown"));
    });
    expect(view.result.current.api.activeIndex).toBe(1);

    await act(async () => {
      view.result.current.api.handleKeyDown(key("ArrowDown"));
    });
    expect(view.result.current.api.activeIndex).toBe(0);

    await act(async () => {
      view.result.current.api.handleKeyDown(key("ArrowUp"));
    });
    expect(view.result.current.api.activeIndex).toBe(1);

    await act(async () => {
      view.result.current.api.handleKeyDown(key("Tab"));
    });
    expect(view.result.current.value).toBe("`README.md` ");
  });

  it("closes on Escape without touching the text, and reopens when the query changes", async () => {
    const { view, type } = setup("@");
    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );

    await act(async () => {
      view.result.current.api.handleKeyDown(key("Escape"));
    });
    expect(view.result.current.api.open).toBe(false);
    expect(view.result.current.value).toBe("@");

    await type("@s");
    expect(view.result.current.api.open).toBe(true);
  });

  it("lets Enter through when there is nothing to pick", async () => {
    workspaceMocks.listSessionFiles.mockResolvedValue(listing([]));
    const { view } = setup("@");
    await waitFor(() =>
      expect(view.result.current.api.loading).toBe(false),
    );
    expect(view.result.current.api.items).toEqual([]);
    expect(view.result.current.api.handleKeyDown(key("Enter"))).toBe(false);
    expect(view.result.current.api.handleKeyDown(key("Tab"))).toBe(false);
  });

  it("ignores keys that belong to an IME composition", async () => {
    const { view } = setup("@");
    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );
    expect(
      view.result.current.api.handleKeyDown(key("Enter", { composing: true })),
    ).toBe(false);
    expect(view.result.current.value).toBe("@");
  });

  it("leaves the caret after the token it inserted", async () => {
    const { view, textarea } = setup("see @");
    await waitFor(() =>
      expect(view.result.current.api.items).toHaveLength(2),
    );

    await act(async () => {
      view.result.current.api.handleKeyDown(key("Enter"));
    });
    await flush();

    expect(view.result.current.value).toBe("see `src/` ");
    expect(textarea.selectionStart).toBe("see `src/` ".length);
    expect(textarea.selectionEnd).toBe("see `src/` ".length);
  });
});

describe("useWorkspaceMentions — rail insertion and chips", () => {
  it("appends a reference to an empty draft and separates it otherwise", async () => {
    const { view } = setup("");
    await act(async () => {
      view.result.current.api.insertReference({
        path: "src/api/chat.py",
        type: "file",
      });
    });
    expect(view.result.current.value).toBe("`src/api/chat.py`");

    await act(async () => {
      view.result.current.api.insertReference({
        path: "docs//",
        type: "directory",
      });
    });
    expect(view.result.current.value).toBe("`src/api/chat.py` `docs/`");

    // A draft that already ends in whitespace gets no second space.
    const { view: spaced } = setup("please read ");
    await act(async () => {
      spaced.result.current.api.insertReference({
        path: "README.md",
        type: "file",
      });
    });
    expect(spaced.result.current.value).toBe("please read `README.md`");
  });

  it("keeps one chip per token and drops a chip whose token left the draft", async () => {
    const { view, type } = setup("read ");
    await act(async () => {
      view.result.current.api.insertReference({
        path: "README.md",
        type: "file",
      });
    });
    await act(async () => {
      view.result.current.api.insertReference({
        path: "README.md",
        type: "file",
      });
    });
    expect(view.result.current.api.chips).toHaveLength(1);

    await type("read something else");
    expect(view.result.current.api.chips).toEqual([]);
  });

  it("removes the token and one adjacent space when a chip is closed", async () => {
    const { view } = setup("read ");
    await act(async () => {
      view.result.current.api.insertReference({
        path: "README.md",
        type: "file",
      });
    });
    expect(view.result.current.value).toBe("read `README.md`");

    await act(async () => {
      view.result.current.api.removeChip("`README.md`");
    });
    expect(view.result.current.value).toBe("read");
    expect(view.result.current.api.chips).toEqual([]);
  });
});
