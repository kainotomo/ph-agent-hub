// =============================================================================
// WorkspaceDiff / unified diff helpers — Unit Tests (Issue #695)
// =============================================================================

import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import { WorkspaceDiff } from "./WorkspaceDiff";
import { diffStats, extractDiffBlock, parseUnifiedDiff } from "../utils/diff";

const DIFF = [
  "--- a/src/a.py",
  "+++ b/src/a.py",
  "@@ -1,3 +1,3 @@",
  " one",
  "-two",
  "+TWO",
  " three",
].join("\n");

describe("parseUnifiedDiff", () => {
  it("classifies headers, hunks, additions, removals and context", () => {
    const lines = parseUnifiedDiff(DIFF);
    expect(lines[0].kind).toBe("meta");
    expect(lines.some((line) => line.kind === "add" && line.text === "TWO")).toBe(true);
    expect(lines.some((line) => line.kind === "del" && line.text === "two")).toBe(true);
    expect(lines.some((line) => line.kind === "context" && line.text === "one")).toBe(true);
    expect(diffStats(DIFF)).toEqual({ additions: 1, deletions: 1 });
  });
});

describe("extractDiffBlock", () => {
  it("splits a tool result around its fenced diff", () => {
    const output = [
      "[edit_file path=src/a.py op=update bytes=5 mode=0644 before_sha256=a after_sha256=b additions=1 deletions=1 diff_truncated=false]",
      "```diff",
      DIFF,
      "```",
    ].join("\n");
    const extracted = extractDiffBlock(output);
    expect(extracted).not.toBeNull();
    expect(extracted?.before).toContain("edit_file");
    expect(extracted?.diff).toContain("+TWO");
    expect(extracted?.after).toBe("");
  });

  it("returns null when there is no diff block", () => {
    expect(extractDiffBlock("plain output")).toBeNull();
  });
});

describe("WorkspaceDiff", () => {
  it("renders counts and the changed lines", () => {
    render(<WorkspaceDiff diff={DIFF} />);
    expect(screen.getByTestId("workspace-diff")).toBeInTheDocument();
    expect(screen.getByText("+1")).toBeInTheDocument();
    expect(screen.getByText("-1")).toBeInTheDocument();
    expect(screen.getByText("+TWO")).toBeInTheDocument();
    expect(screen.getByText("-two")).toBeInTheDocument();
  });

  it("warns when the preview was truncated", () => {
    render(<WorkspaceDiff diff={DIFF} truncated />);
    expect(screen.getByText(/preview truncated/i)).toBeInTheDocument();
  });
});
