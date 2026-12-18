// =============================================================================
// PH Agent Hub — composer @-mention parsing tests (Issue #754)
// =============================================================================
// Pure text rules behind the picker: where an `@` trigger begins and ends, what
// picking replaces, what a reference token looks like and how the chip list
// follows the draft.
// =============================================================================

import { describe, expect, it } from "vitest";

import {
  addReferenceChip,
  applyMention,
  findMentionTrigger,
  MENTION_QUERY_MAX,
  pruneReferenceChips,
  removeReferenceToken,
  type ReferenceChipState,
} from "./composerMentions";
import {
  normaliseReferencePath,
  workspaceReferenceToken,
} from "../../workspace/reference";

describe("findMentionTrigger", () => {
  it("finds a trigger at the start of the text", () => {
    expect(findMentionTrigger("@", 1)).toEqual({ start: 0, end: 1, query: "" });
    expect(findMentionTrigger("@src/api", 8)).toEqual({
      start: 0,
      end: 8,
      query: "src/api",
    });
  });

  it("finds a trigger after a space, a newline or an opening bracket", () => {
    expect(findMentionTrigger("look at @chat", 14)?.query).toBe("chat");
    expect(findMentionTrigger("one\ntwo @chat", 13)?.query).toBe("chat");
    expect(findMentionTrigger("(@chat", 6)?.query).toBe("chat");
    expect(findMentionTrigger("see [@a.py]", 10)).toEqual({
      start: 5,
      end: 10,
      query: "a.py",
    });
  });

  it("is not a trigger inside an e-mail address or a word", () => {
    expect(findMentionTrigger("me@example.com", 14)).toBeNull();
    expect(findMentionTrigger("user@host", 9)).toBeNull();
  });

  it("does not trigger across a backtick or a whitespace", () => {
    expect(findMentionTrigger("`@chat`", 6)).toBeNull();
    expect(findMentionTrigger("@src api", 8)).toBeNull();
    expect(findMentionTrigger("@a and @b", 4)).toBeNull();
  });

  it("does not trigger once the query is absurdly long", () => {
    const long = "@" + "a".repeat(MENTION_QUERY_MAX + 1);
    expect(findMentionTrigger(long, long.length)).toBeNull();
    const atLimit = "@" + "a".repeat(MENTION_QUERY_MAX);
    expect(findMentionTrigger(atLimit, atLimit.length)?.query).toHaveLength(
      MENTION_QUERY_MAX,
    );
  });

  it("reads the query up to the caret, not to the end of the text", () => {
    expect(findMentionTrigger("@chat.py more", 5)).toEqual({
      start: 0,
      end: 5,
      query: "chat",
    });
  });

  it("clamps a caret outside the text", () => {
    expect(findMentionTrigger("@a", 99)).toEqual({ start: 0, end: 2, query: "a" });
    expect(findMentionTrigger("@a", -5)).toBeNull();
  });
});

describe("applyMention", () => {
  it("replaces the trigger with the token and a trailing space at the end", () => {
    const trigger = findMentionTrigger("@ch", 3)!;
    expect(applyMention("@ch", trigger, "`src/chat.py`")).toEqual({
      text: "`src/chat.py` ",
      caret: 14,
    });
  });

  it("adds no extra space before closing punctuation or existing whitespace", () => {
    const trigger = findMentionTrigger("@ch)", 3)!;
    expect(applyMention("@ch)", trigger, "`chat.py`").text).toBe("`chat.py`)");
    const spaced = findMentionTrigger("@ch and more", 3)!;
    expect(applyMention("@ch and more", spaced, "`chat.py`").text).toBe(
      "`chat.py` and more",
    );
  });

  it("inserts the space when a word follows immediately", () => {
    const trigger = findMentionTrigger("see @ch", 7)!;
    expect(applyMention("see @chnow", trigger, "`chat.py`").text).toBe(
      "see `chat.py` now",
    );
  });

  it("keeps the text before and after in place", () => {
    const text = "please read @sr and explain";
    const trigger = findMentionTrigger(text, 15)!;
    expect(applyMention(text, trigger, "`src/`").text).toBe(
      "please read `src/` and explain",
    );
  });
});

describe("workspaceReferenceToken", () => {
  it("wraps a file path in single backticks", () => {
    expect(workspaceReferenceToken({ path: "src/api/chat.py", type: "file" })).toBe(
      "`src/api/chat.py`",
    );
  });

  it("always gives a folder exactly one trailing slash", () => {
    expect(workspaceReferenceToken({ path: "src/api", type: "directory" })).toBe(
      "`src/api/`",
    );
    expect(workspaceReferenceToken({ path: "src/api/", type: "directory" })).toBe(
      "`src/api/`",
    );
  });

  it("leaves a path containing a backtick unwrapped", () => {
    expect(workspaceReferenceToken({ path: "odd`name.txt", type: "file" })).toBe(
      "odd`name.txt",
    );
  });

  it("normalises leading and trailing slashes off a path", () => {
    expect(normaliseReferencePath("/src/api/")).toBe("src/api");
    expect(normaliseReferencePath("src")).toBe("src");
  });
});

describe("reference chips", () => {
  const file = { path: "src/chat.py", type: "file" as const };

  it("adds a chip once and ignores a repeat", () => {
    const once = addReferenceChip([], file);
    expect(once).toEqual([
      { token: "`src/chat.py`", path: "src/chat.py", type: "file" },
    ]);
    expect(addReferenceChip(once, file)).toBe(once);
  });

  it("drops a chip whose token has left the draft", () => {
    const chips: ReferenceChipState[] = addReferenceChip([], file);
    expect(pruneReferenceChips(chips, "read `src/chat.py` now")).toBe(chips);
    expect(pruneReferenceChips(chips, "read nothing")).toEqual([]);
  });

  it("removes the token and one adjacent space", () => {
    expect(removeReferenceToken("see `src/chat.py` now", "`src/chat.py`")).toBe(
      "see now",
    );
    expect(removeReferenceToken("`src/chat.py` now", "`src/chat.py`")).toBe(
      "now",
    );
    expect(removeReferenceToken("see `src/chat.py`", "`src/chat.py`")).toBe(
      "see",
    );
    expect(removeReferenceToken("nothing here", "`src/chat.py`")).toBe(
      "nothing here",
    );
  });

  it("removes only the first of two identical tokens", () => {
    expect(
      removeReferenceToken("`a.py` and `a.py`", "`a.py`"),
    ).toBe("and `a.py`");
  });
});
