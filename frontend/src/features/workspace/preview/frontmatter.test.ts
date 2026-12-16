// =============================================================================
// Frontmatter split/parse tests (Issue #736)
// =============================================================================

import { describe, expect, it } from "vitest";
import * as YAML from "yaml";
import {
  parseFrontmatterEntries,
  splitFrontmatter,
} from "./frontmatter";

describe("splitFrontmatter", () => {
  it("splits a leading block closed by ---", () => {
    expect(
      splitFrontmatter("---\ntitle: Hello\n---\n# Body\n"),
    ).toEqual({ block: "title: Hello", body: "# Body\n" });
  });

  it("accepts ... as the closing delimiter", () => {
    expect(splitFrontmatter("---\na: 1\n...\nBody")).toEqual({
      block: "a: 1",
      body: "Body",
    });
  });

  it("leaves an unterminated block as Markdown (no split)", () => {
    expect(splitFrontmatter("---\ntitle: Hello\n# Heading")).toBeNull();
  });

  it("ignores a block that is not on the first line", () => {
    expect(splitFrontmatter("# Title\n---\na: 1\n---\n")).toBeNull();
  });

  it("returns no split for text without frontmatter", () => {
    expect(splitFrontmatter("# Just Markdown")).toBeNull();
    expect(splitFrontmatter("")).toBeNull();
  });
});

describe("parseFrontmatterEntries", () => {
  it("returns top-level key/value pairs with strings resolved", () => {
    const entries = parseFrontmatterEntries(
      "title: Hello\ndescription: >\n  folded\n  text\n",
      YAML,
    );
    expect(entries).toEqual([
      { key: "title", value: "Hello" },
      { key: "description", value: "folded text\n" },
    ]);
  });

  it("keeps non-string values as their authored YAML", () => {
    const entries = parseFrontmatterEntries(
      "tags:\n  - a\n  - b\ncount: 2\nnested:\n  x: 1\n",
      YAML,
    );
    expect(entries).toEqual([
      { key: "tags", value: "- a\n  - b" },
      { key: "count", value: "2" },
      { key: "nested", value: "x: 1" },
    ]);
  });

  it("returns null for invalid YAML", () => {
    expect(parseFrontmatterEntries("title: [unclosed", YAML)).toBeNull();
  });

  it("returns null for a non-mapping document", () => {
    expect(parseFrontmatterEntries("- a\n- b\n", YAML)).toBeNull();
    expect(parseFrontmatterEntries("just a scalar", YAML)).toBeNull();
  });

  it("returns an empty list for an empty or comment-only block", () => {
    expect(parseFrontmatterEntries("", YAML)).toEqual([]);
    expect(parseFrontmatterEntries("# only a comment\n", YAML)).toEqual([]);
  });
});
