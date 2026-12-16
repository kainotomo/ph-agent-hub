// =============================================================================
// PH Agent Hub — Workspace search rules and preferences (Issue #735)
// =============================================================================
// A rule names a file or directory the search leaves out, by name (no `/`) or
// by workspace-relative path (with `/`).  The list is newest first; a rule
// removed and added again is a new entry at the top.  This module owns the
// default list, the client-side validation of typed rules, and the per-root
// browser-storage shape of the search preferences.
//
// Preferences are stored per workspace root under a versioned key whose value
// keeps only the fields that differ from the defaults.  A missing, malformed
// or partial stored value therefore reads as the default for every field it
// does not carry — a later default change reaches roots the reader left alone.
// =============================================================================

/** Characters that would turn a literal path into a glob rule. */
const GLOB = /[*?[\]{}!]/;

/** One exclusion rule as the settings list shows and stores it. */
export interface ExclusionRule {
  /** Normalized name or `/`-separated workspace-relative path. */
  path: string;
  /** Whether the search leaves this path out now. */
  enabled: boolean;
}

/** Why a typed rule path was refused. */
export type RuleInvalidReason =
  | "empty"
  | "nul"
  | "absolute"
  | "parent"
  | "glob";

export type RulePathResult =
  | { kind: "ok"; path: string }
  | { kind: "invalid"; reason: RuleInvalidReason };

/** The search panel's persisted choices. */
export interface SearchPreferences {
  /** Exclusion rules, newest first. */
  rules: readonly ExclusionRule[];
  /** Whether results include hidden entries. */
  showHidden: boolean;
  /** Whether the search honours ignore files (`.gitignore`, etc.). */
  respectGitignore: boolean;
}

/**
 * Names excluded until the reader changes the list, in the order a restore
 * lists them (the same set dsh ships): version-control / package-manager /
 * build output directories, then macOS and Windows metadata entries.
 */
const DEFAULT_EXCLUDED_PATHS: readonly string[] = [
  ".git",
  ".hg",
  ".next",
  ".pnpm-store",
  ".svn",
  ".turbo",
  ".yarn",
  "build",
  "coverage",
  "dist",
  "node_modules",
  ".DS_Store",
  ".Spotlight-V100",
  ".Trashes",
  ".fseventsd",
  "Thumbs.db",
  "desktop.ini",
  "$RECYCLE.BIN",
  "System Volume Information",
];

/**
 * The localStorage key prefix for search preferences.  The suffix is
 * `:` + encodeURIComponent(workspaceRoot), so each root has its own versioned
 * key and two spellings of one root cannot collide with another root's key.
 */
export const SEARCH_PREFERENCES_KEY_PREFIX =
  "phub.sidebar-files.workspace-search.v1";

/** The storage key one workspace root's search preferences live under. */
export function searchPreferencesStorageKey(root: string): string {
  return `${SEARCH_PREFERENCES_KEY_PREFIX}:${encodeURIComponent(root)}`;
}

/**
 * Normalize a typed rule path: trim it, turn `\` into `/`, merge repeated
 * `/`, and drop leading `./`, trailing `/`, and whitespace at either edge.
 * Internal whitespace stays unchanged.  Refuses an empty path, NUL, an
 * absolute path, `.`/`..` segments and glob characters.
 */
export function normalizeRulePath(input: string): RulePathResult {
  const slashed = input.trim().replace(/\\/g, "/");
  if (slashed === "") return { kind: "invalid", reason: "empty" };
  if (slashed.includes("\0")) return { kind: "invalid", reason: "nul" };
  const relative = slashed.replace(/\/{2,}/g, "/").replace(/^(?:\s|\.\/)+/, "");
  if (
    slashed.startsWith("/") ||
    /^(?:\/|~|[A-Za-z]:)/.test(relative)
  ) {
    return { kind: "invalid", reason: "absolute" };
  }
  // Anchor the suffix scan at the start so long internal whitespace is not
  // scanned repeatedly.
  const path = relative.replace(/^(.*[^\s/])?[\s/]*$/s, "$1");
  if (GLOB.test(path)) return { kind: "invalid", reason: "glob" };
  if (path === "") return { kind: "invalid", reason: "empty" };
  if (
    path
      .split("/")
      .some((segment) => segment === "." || segment === "..")
  ) {
    return { kind: "invalid", reason: "parent" };
  }
  return { kind: "ok", path };
}

/** The wording shown below the add field for a refused typed rule. */
export function ruleInvalidMessage(reason: RuleInvalidReason): string {
  switch (reason) {
    case "empty":
      return "Enter a name or workspace-relative path.";
    case "nul":
      return "The path cannot contain a NUL character.";
    case "absolute":
      return "Use a path relative to the workspace.";
    case "parent":
      return "The path cannot contain . or .. segments.";
    case "glob":
      return "The path cannot contain wildcards * ? [ ] { } !.";
  }
}

/** The default rule list, every rule enabled, in default order. */
export function defaultRules(): ExclusionRule[] {
  return DEFAULT_EXCLUDED_PATHS.map((path) => ({ path, enabled: true }));
}

/** The preferences before the reader changes anything. */
export function defaultSearchPreferences(): SearchPreferences {
  return {
    rules: defaultRules(),
    showHidden: false,
    respectGitignore: true,
  };
}

/**
 * Add a typed rule at the top of the list, enabled.  A path that is already
 * listed, enabled or not, moves to the top instead of being listed twice.
 */
export function addRule(
  rules: readonly ExclusionRule[],
  input: string,
):
  | { kind: "ok"; rules: readonly ExclusionRule[] }
  | { kind: "invalid"; reason: RuleInvalidReason } {
  const normalized = normalizeRulePath(input);
  if (normalized.kind === "invalid") return normalized;
  const { path } = normalized;
  return {
    kind: "ok",
    rules: [{ path, enabled: true }, ...rules.filter((rule) => rule.path !== path)],
  };
}

/** Remove one rule; an unlisted path leaves the list as it was. */
export function removeRule(
  rules: readonly ExclusionRule[],
  path: string,
): readonly ExclusionRule[] {
  return rules.filter((rule) => rule.path !== path);
}

/** Enable or disable one rule in place. */
export function setRuleEnabled(
  rules: readonly ExclusionRule[],
  path: string,
  enabled: boolean,
): readonly ExclusionRule[] {
  return rules.map((rule) =>
    rule.path === path && rule.enabled !== enabled
      ? { path, enabled }
      : rule,
  );
}

/** The paths the search leaves out, in list order. */
export function enabledPaths(rules: readonly ExclusionRule[]): string[] {
  return rules.filter((rule) => rule.enabled).map((rule) => rule.path);
}

/** Whether a rule list equals the default list: same paths, same order, all enabled. */
export function isDefaultRules(rules: readonly ExclusionRule[]): boolean {
  const defaults = DEFAULT_EXCLUDED_PATHS;
  return (
    rules.length === defaults.length &&
    rules.every(
      (rule, index) => rule.path === defaults[index] && rule.enabled,
    )
  );
}

/** Exact equality of two rule lists (paths, order and enabled flags). */
export function sameRules(
  left: readonly ExclusionRule[],
  right: readonly ExclusionRule[],
): boolean {
  return (
    left.length === right.length &&
    left.every(
      (rule, index) =>
        rule.path === right[index].path &&
        rule.enabled === right[index].enabled,
    )
  );
}

/**
 * Read preferences from a parsed stored value.  Any earlier build or the
 * reader may have written it: each field is read on its own, so a missing or
 * mistyped field takes the current default.  A value that is not an object
 * gives every default.  Inside `rules`, values that are not objects with a
 * string `path` and a boolean `enabled`, or whose path is refused, or that
 * repeat an earlier path, are dropped; an empty list stays empty.
 */
export function readSearchPreferences(value: unknown): SearchPreferences {
  const defaults = defaultSearchPreferences();
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return defaults;
  }
  const field = (name: string): unknown =>
    Object.prototype.hasOwnProperty.call(value, name)
      ? Object.getOwnPropertyDescriptor(value, name)?.value
      : undefined;
  const rules = field("rules");
  const showHidden = field("showHidden");
  const respectGitignore = field("respectGitignore");
  return {
    rules: Array.isArray(rules) ? readRules(rules) : defaults.rules,
    showHidden:
      typeof showHidden === "boolean" ? showHidden : defaults.showHidden,
    respectGitignore:
      typeof respectGitignore === "boolean"
        ? respectGitignore
        : defaults.respectGitignore,
  };
}

function readRules(rules: readonly unknown[]): ExclusionRule[] {
  const parsed: ExclusionRule[] = [];
  for (const rule of rules) {
    if (
      typeof rule !== "object" ||
      rule === null ||
      !("path" in rule) ||
      !("enabled" in rule)
    ) {
      continue;
    }
    const { path, enabled } = rule as { path: unknown; enabled: unknown };
    if (typeof path !== "string" || typeof enabled !== "boolean") continue;
    const normalized = normalizeRulePath(path);
    if (
      normalized.kind === "invalid" ||
      parsed.some((kept) => kept.path === normalized.path)
    ) {
      continue;
    }
    parsed.push({ path: normalized.path, enabled });
  }
  return parsed;
}

/**
 * The fields that differ from the defaults, as browser storage keeps them:
 * unchanged fields are left out so a later build's default reaches them.
 * Returns `undefined` when nothing differs.
 */
export function changedSearchPreferences(
  preferences: SearchPreferences,
): Partial<SearchPreferences> | undefined {
  const defaults = defaultSearchPreferences();
  const changed: {
    -readonly [K in keyof SearchPreferences]?: SearchPreferences[K];
  } = {};
  if (!isDefaultRules(preferences.rules)) {
    changed.rules = preferences.rules.map((rule) => ({
      path: rule.path,
      enabled: rule.enabled,
    }));
  }
  if (preferences.showHidden !== defaults.showHidden) {
    changed.showHidden = preferences.showHidden;
  }
  if (preferences.respectGitignore !== defaults.respectGitignore) {
    changed.respectGitignore = preferences.respectGitignore;
  }
  return Object.keys(changed).length === 0 ? undefined : changed;
}

/** Read one root's preferences; malformed or unavailable storage reads defaults. */
export function readStoredSearchPreferences(root: string): SearchPreferences {
  try {
    if (typeof localStorage === "undefined") return defaultSearchPreferences();
    const raw = localStorage.getItem(searchPreferencesStorageKey(root));
    if (raw === null) return defaultSearchPreferences();
    return readSearchPreferences(JSON.parse(raw));
  } catch {
    return defaultSearchPreferences();
  }
}

/** Write one root's preferences, removing the key when everything is default. */
export function writeStoredSearchPreferences(
  root: string,
  preferences: SearchPreferences,
): void {
  try {
    if (typeof localStorage === "undefined") return;
    const changed = changedSearchPreferences(preferences);
    const key = searchPreferencesStorageKey(root);
    if (changed === undefined) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(changed));
  } catch {
    // Storage unavailable: the search keeps working in memory.
  }
}

/**
 * The plain-words explanation of why an empty result may still hide matches,
 * naming only the filters that are active.  Returns `null` when no filter was
 * on.
 */
export function emptyFilterExplanation(
  preferences: SearchPreferences,
): string | null {
  const parts: string[] = [];
  if (!preferences.showHidden) parts.push("hidden entries are not shown");
  if (enabledPaths(preferences.rules).length > 0) {
    parts.push("excluded files and directories are not searched");
  }
  if (preferences.respectGitignore) {
    parts.push(
      "entries ignored by ignore files such as .gitignore are not searched",
    );
  }
  if (parts.length === 0) return null;
  const list = parts.join("; ");
  return `Some entries may be missing: ${list}.`;
}
