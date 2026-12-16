// =============================================================================
// PH Agent Hub — Files tab path helpers (Issue #734)
// =============================================================================
// Paths are always relative to the session workspace root.  These helpers do
// not replace the server's confinement: they only keep the client's expanded
// set and request paths shaped the same way the API expects.
// =============================================================================

/** Join a parent directory and the entry name the API returned. */
export function joinRelative(parent: string, name: string): string {
  return parent ? `${parent}/${name}` : name;
}

/** A restored path is usable only when it is relative and has no `..`. */
export function normaliseRelativePath(value: string): string | null {
  if (!value || value.startsWith("/") || value.endsWith("/")) return null;
  const segments = value.split("/");
  for (const segment of segments) {
    if (!segment || segment === "." || segment === "..") return null;
  }
  return value;
}

/** Every ancestor directory of `path`, root-first. */
export function ancestorsOf(path: string): string[] {
  const segments = path.split("/");
  const ancestors: string[] = [];
  for (let index = 1; index < segments.length; index += 1) {
    ancestors.push(segments.slice(0, index).join("/"));
  }
  return ancestors;
}

/** Expanded directories whose parent chain is expanded too (i.e. visible). */
export function visibleExpandedPaths(expanded: readonly string[]): string[] {
  const set = new Set(expanded);
  return expanded.filter((path) =>
    ancestorsOf(path).every((ancestor) => set.has(ancestor)),
  );
}

/**
 * Expanded descendants under `path` that become visible once `path` expands.
 * A descendant whose intermediate directory is collapsed stays hidden until
 * that directory is expanded itself.
 */
export function expandedDescendants(
  path: string,
  expanded: readonly string[],
): string[] {
  const set = new Set(expanded);
  const prefix = path ? `${path}/` : "";
  return expanded.filter((candidate) => {
    if (candidate === path || !candidate.startsWith(prefix)) return false;
    return ancestorsOf(candidate).every(
      (ancestor) => ancestor === path || set.has(ancestor),
    );
  });
}

/** Read the persisted expanded list defensively (stored params are untrusted). */
export function readExpandedParams(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  for (const value of raw) {
    if (typeof value !== "string") continue;
    const path = normaliseRelativePath(value);
    if (path && !out.includes(path)) out.push(path);
  }
  return out;
}
