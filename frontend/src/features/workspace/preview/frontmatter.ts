// =============================================================================
// PH Agent Hub — Markdown frontmatter (Issue #736)
// =============================================================================
// A leading `---` block closed by `---` or `...` is split off the Markdown
// source.  An unterminated block is not frontmatter: it stays Markdown.  The
// YAML parser itself is lazy-loaded by the view, so a block with no frontmatter
// never pays for it.  String values show their resolved text; other values
// keep their authored YAML source.
// =============================================================================

export interface FrontmatterSplit {
  /** The block's inner source (delimiters excluded). */
  block: string;
  /** The Markdown after the closing delimiter. */
  body: string;
}

export interface FrontmatterEntry {
  key: string;
  value: string;
}

export type YamlModule = typeof import("yaml");

export function splitFrontmatter(text: string): FrontmatterSplit | null {
  if (!text) return null;
  const lines = text.split(/\r?\n/);
  if (!lines.length || lines[0].trim() !== "---") return null;
  let close = -1;
  for (let index = 1; index < lines.length; index += 1) {
    const line = lines[index].trim();
    if (line === "---" || line === "...") {
      close = index;
      break;
    }
  }
  if (close === -1) return null;
  return {
    block: lines.slice(1, close).join("\n"),
    body: lines.slice(close + 1).join("\n"),
  };
}

/**
 * Parse the block into a flat top-level key/value list.  Returns `null` for
 * invalid YAML or a non-mapping document, which the view shows verbatim.
 * An empty block returns an empty list (it shows nothing).
 */
export function parseFrontmatterEntries(
  block: string,
  YAML: YamlModule,
): FrontmatterEntry[] | null {
  if (!block.trim()) return [];
  let document: ReturnType<YamlModule["parseDocument"]>;
  try {
    document = YAML.parseDocument(block);
  } catch {
    return null;
  }
  if (document.errors && document.errors.length > 0) return null;
  const root = document.contents;
  if (root === null || root === undefined) return [];
  if (!YAML.isMap(root)) return null;

  const entries: FrontmatterEntry[] = [];
  for (const pair of root.items) {
    const keyNode = pair.key as { value?: unknown } | null;
    const key =
      keyNode && typeof keyNode.value === "string"
        ? keyNode.value
        : String(keyNode?.value ?? "");
    if (!key) continue;
    const valueNode = pair.value as
      | { range?: [number, number, number]; value?: unknown }
      | null;
    // String scalars show their resolved text (folded/multiline included).
    if (
      valueNode &&
      typeof valueNode.value === "string" &&
      YAML.isScalar(valueNode as never)
    ) {
      entries.push({ key, value: valueNode.value });
      continue;
    }
    const range = valueNode?.range;
    if (range) {
      entries.push({ key, value: block.slice(range[0], range[1]).trimEnd() });
      continue;
    }
    // Fallback: render the resolved value as YAML.
    try {
      const resolved = document.toJSON() as Record<string, unknown>;
      entries.push({
        key,
        value: YAML.stringify(resolved[key]).trimEnd(),
      });
    } catch {
      return null;
    }
  }
  return entries;
}
