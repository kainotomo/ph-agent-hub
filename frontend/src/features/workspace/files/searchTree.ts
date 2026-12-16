// =============================================================================
// PH Agent Hub — Search result tree and name highlighting (Issue #735)
// =============================================================================
// The search API answers with flat matching entries only.  The Files tab needs
// every ancestor directory level to draw a tree, so this module synthesizes
// those levels from the match paths and gives the tree a stable order (the
// directories first at each level, then natural name order).  It also finds
// the case-insensitive query occurrences inside one entry name for the
// highlight; a query containing `/` matches paths and therefore highlights
// nothing across names, which is expected.
// =============================================================================

import type { SessionFileSearchMatch } from "../../../services/workspaces";

/** One row of the pruned result tree. */
export interface SearchTreeRow {
  /** Workspace-relative path, `/`-separated. */
  path: string;
  /** The last path segment, as the row draws it. */
  name: string;
  type: "file" | "directory";
  /** 0 for a root-level entry. */
  depth: number;
}

type SearchEntryType = SessionFileSearchMatch["type"];

interface TreeNode {
  name: string;
  type: SearchEntryType;
  children: Map<string, TreeNode>;
}

const collator = new Intl.Collator(undefined, {
  numeric: true,
  sensitivity: "base",
});

function compareNodes(left: TreeNode, right: TreeNode): number {
  if (left.type !== right.type) return left.type === "directory" ? -1 : 1;
  const byName = collator.compare(left.name, right.name);
  if (byName !== 0) return byName;
  return left.name < right.name ? -1 : left.name > right.name ? 1 : 0;
}

/**
 * Build the fully expanded rows of a result tree: every ancestor level kept,
 * directories first at each level, natural name order, the matched directory
 * itself also a row.  Malformed / non-relative match paths are skipped rather
 * than drawn outside the root.
 */
export function buildSearchTreeRows(
  matches: readonly SessionFileSearchMatch[],
): SearchTreeRow[] {
  const root: TreeNode = { name: "", type: "directory", children: new Map() };
  for (const match of matches) {
    if (typeof match.path !== "string") continue;
    if (match.path.startsWith("/")) continue;
    const parts = match.path.split("/");
    if (
      parts.some(
        (part) => part === "" || part === "." || part === "..",
      )
    ) {
      continue;
    }
    if (parts.length === 0) continue;
    let parent = root;
    for (let index = 0; index < parts.length; index += 1) {
      const name = parts[index];
      const last = index === parts.length - 1;
      const type: SearchEntryType =
        last && (match.type === "file" || match.type === "directory")
          ? match.type
          : "directory";
      let node = parent.children.get(name);
      if (!node) {
        node = { name, type, children: new Map() };
        parent.children.set(name, node);
      } else if (!last || type === "directory") {
        node.type = "directory";
      }
      parent = node;
    }
  }
  const rows: SearchTreeRow[] = [];
  const walk = (node: TreeNode, parentPath: string, depth: number) => {
    const children = [...node.children.values()].sort(compareNodes);
    for (const child of children) {
      const path = parentPath ? `${parentPath}/${child.name}` : child.name;
      rows.push({
        path,
        name: child.name,
        type: child.type,
        depth,
      });
      if (child.type === "directory") walk(child, path, depth + 1);
    }
  };
  walk(root, "", 0);
  return rows;
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Where the query occurs in one name, for highlighting.  Matching ignores
 * case; the ranges index the name as given.  An empty query has no
 * occurrence.
 */
export function matchRanges(
  name: string,
  query: string,
): readonly (readonly [number, number])[] {
  if (query === "") return [];
  let pattern: RegExp;
  try {
    pattern = new RegExp(escapeRegExp(query), "giu");
  } catch {
    return [];
  }
  return [...name.matchAll(pattern)].map(
    (match) => [match.index, match.index + match[0].length] as const,
  );
}
