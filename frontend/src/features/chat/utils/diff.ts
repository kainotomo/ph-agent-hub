// =============================================================================
// PH Agent Hub — unified diff helpers (Issue #695)
// =============================================================================
// The helper returns a bounded unified diff inside a fenced code block. These
// pure functions split the surrounding output and classify diff lines for the
// viewer. No diff parsing is used for applying a change; the remote plan is
// authoritative.
// =============================================================================

export interface DiffLine {
  kind: "add" | "del" | "context" | "meta";
  text: string;
}

export interface ExtractedDiff {
  before: string;
  diff: string;
  after: string;
}

const DIFF_FENCE = /```diff\r?\n([\s\S]*?)```/;

/** Split a tool result into text before/after its first fenced diff block. */
export function extractDiffBlock(output: string): ExtractedDiff | null {
  const match = DIFF_FENCE.exec(output);
  if (!match) return null;
  return {
    before: output.slice(0, match.index).trimEnd(),
    diff: match[1],
    after: output.slice(match.index + match[0].length).trimStart(),
  };
}

/** Classify unified-diff lines for rendering. */
export function parseUnifiedDiff(diff: string): DiffLine[] {
  const lines: DiffLine[] = [];
  for (const raw of diff.replace(/\r\n/g, "\n").split("\n")) {
    if (raw === "") continue;
    if (
      raw.startsWith("+++") ||
      raw.startsWith("---") ||
      raw.startsWith("@@") ||
      raw.startsWith("\\ No newline")
    ) {
      lines.push({ kind: "meta", text: raw });
    } else if (raw.startsWith("+")) {
      lines.push({ kind: "add", text: raw.slice(1) });
    } else if (raw.startsWith("-")) {
      lines.push({ kind: "del", text: raw.slice(1) });
    } else if (raw.startsWith(" ")) {
      lines.push({ kind: "context", text: raw.slice(1) });
    } else {
      lines.push({ kind: "meta", text: raw });
    }
  }
  return lines;
}

/** Count added/removed lines for a compact header. */
export function diffStats(diff: string): { additions: number; deletions: number } {
  let additions = 0;
  let deletions = 0;
  for (const line of parseUnifiedDiff(diff)) {
    if (line.kind === "add") additions += 1;
    if (line.kind === "del") deletions += 1;
  }
  return { additions, deletions };
}
