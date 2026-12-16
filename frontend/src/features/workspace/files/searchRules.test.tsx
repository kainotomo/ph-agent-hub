// =============================================================================
// Workspace search helpers tests (Issue #735)
// =============================================================================
// Pure coverage for the default exclusions, rule validation and ordering, the
// versioned per-root preference storage and its malformed-value fallbacks, the
// empty-result filter explanation, the derived result tree and highlighting.
// =============================================================================

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  SEARCH_PREFERENCES_KEY_PREFIX,
  addRule,
  changedSearchPreferences,
  defaultRules,
  defaultSearchPreferences,
  emptyFilterExplanation,
  enabledPaths,
  isDefaultRules,
  normalizeRulePath,
  readSearchPreferences,
  readStoredSearchPreferences,
  removeRule,
  searchPreferencesStorageKey,
  setRuleEnabled,
  writeStoredSearchPreferences,
} from "./searchRules";
import { buildSearchTreeRows, matchRanges } from "./searchTree";

const ROOT = "/srv/repo/app";

beforeEach(() => localStorage.clear());
afterEach(() => localStorage.clear());

describe("search rules", () => {
  it("ships the documented default exclusion set, all enabled", () => {
    const paths = defaultRules().map((rule) => rule.path);
    expect(paths).toEqual([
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
    ]);
    expect(defaultRules().every((rule) => rule.enabled)).toBe(true);
    expect(isDefaultRules(defaultRules())).toBe(true);
    expect(isDefaultRules([...defaultRules(), { path: "logs", enabled: true }])).toBe(false);
  });

  it("refuses blank, glob, absolute and parent rules, and normalizes valid paths", () => {
    expect(normalizeRulePath("")).toEqual({ kind: "invalid", reason: "empty" });
    expect(normalizeRulePath("   ")).toEqual({ kind: "invalid", reason: "empty" });
    expect(normalizeRulePath("*.log")).toEqual({ kind: "invalid", reason: "glob" });
    for (const bad of ["a?b", "a[b]", "a{b}", "a!b"]) {
      expect(normalizeRulePath(bad)).toEqual({ kind: "invalid", reason: "glob" });
    }
    expect(normalizeRulePath("/etc/passwd")).toEqual({ kind: "invalid", reason: "absolute" });
    expect(normalizeRulePath("~/secret")).toEqual({ kind: "invalid", reason: "absolute" });
    expect(normalizeRulePath("a/../b")).toEqual({ kind: "invalid", reason: "parent" });
    expect(normalizeRulePath("a/./b")).toEqual({ kind: "invalid", reason: "parent" });
    expect(normalizeRulePath("  logs//2026/  ")).toEqual({ kind: "ok", path: "logs/2026" });
    expect(normalizeRulePath("./node_modules/")).toEqual({ kind: "ok", path: "node_modules" });
    expect(normalizeRulePath("$RECYCLE.BIN")).toEqual({ kind: "ok", path: "$RECYCLE.BIN" });
  });

  it("adds a rule at the top, enables an existing path, and removes/disables rules", () => {
    const added = addRule(defaultRules(), "logs");
    expect(added.kind).toBe("ok");
    if (added.kind !== "ok") return;
    expect(added.rules[0]).toEqual({ path: "logs", enabled: true });
    expect(added.rules).toHaveLength(defaultRules().length + 1);

    const moved = addRule(added.rules, "node_modules");
    expect(moved.kind).toBe("ok");
    if (moved.kind !== "ok") return;
    expect(moved.rules[0]).toEqual({ path: "node_modules", enabled: true });
    expect(moved.rules.filter((rule) => rule.path === "node_modules")).toHaveLength(1);

    const disabled = setRuleEnabled(added.rules, "logs", false);
    expect(disabled[0]).toEqual({ path: "logs", enabled: false });
    expect(enabledPaths(disabled)).not.toContain("logs");
    expect(removeRule(disabled, "logs").some((rule) => rule.path === "logs")).toBe(false);
  });
});

describe("search preferences storage", () => {
  it("names each root's key with the versioned prefix and an encoded root", () => {
    const key = searchPreferencesStorageKey(ROOT);
    expect(key).toBe(`${SEARCH_PREFERENCES_KEY_PREFIX}:${encodeURIComponent(ROOT)}`);
    expect(key).toContain("workspace-search.v1");
    expect(searchPreferencesStorageKey("/srv/repo/other")).not.toBe(key);
  });

  it("stores only changed fields and reads malformed or partial values as defaults", () => {
    expect(changedSearchPreferences(defaultSearchPreferences())).toBeUndefined();

    const changed = {
      ...defaultSearchPreferences(),
      showHidden: true,
      respectGitignore: false,
    };
    const stored = changedSearchPreferences(changed);
    expect(stored).toEqual({ showHidden: true, respectGitignore: false });

    writeStoredSearchPreferences(ROOT, changed);
    expect(readStoredSearchPreferences(ROOT)).toEqual(changed);
    const raw = JSON.parse(localStorage.getItem(searchPreferencesStorageKey(ROOT))!);
    expect(raw.rules).toBeUndefined();

    // Malformed JSON reads as the defaults.
    localStorage.setItem(searchPreferencesStorageKey(ROOT), "{not json");
    expect(readStoredSearchPreferences(ROOT)).toEqual(defaultSearchPreferences());
    // Malformed fields fall back one at a time.
    expect(readSearchPreferences("nope")).toEqual(defaultSearchPreferences());
    expect(
      readSearchPreferences({ showHidden: "yes", respectGitignore: 1 }),
    ).toEqual(defaultSearchPreferences());
    expect(
      readSearchPreferences({
        showHidden: true,
        rules: [{ path: "*.log", enabled: true }, { path: "logs", enabled: false }, "bad"],
      }),
    ).toMatchObject({
      showHidden: true,
      respectGitignore: true,
      rules: [{ path: "logs", enabled: false }],
    });

    // Returning to the defaults removes the key.
    writeStoredSearchPreferences(ROOT, defaultSearchPreferences());
    expect(localStorage.getItem(searchPreferencesStorageKey(ROOT))).toBeNull();
  });

  it("keeps roots separate", () => {
    writeStoredSearchPreferences(ROOT, {
      ...defaultSearchPreferences(),
      showHidden: true,
    });
    expect(readStoredSearchPreferences(ROOT).showHidden).toBe(true);
    expect(readStoredSearchPreferences("/srv/repo/other").showHidden).toBe(false);
  });
});

describe("empty-result filter explanation", () => {
  it("names only the filters that are active", () => {
    const all = emptyFilterExplanation(defaultSearchPreferences());
    expect(all).toMatch(/hidden entries are not shown/i);
    expect(all).toMatch(/excluded files and directories/i);
    expect(all).toMatch(/\.gitignore/);

    const hiddenOnly = emptyFilterExplanation({
      ...defaultSearchPreferences(),
      showHidden: false,
      rules: [{ path: "logs", enabled: false }],
      respectGitignore: false,
    });
    expect(hiddenOnly).toMatch(/hidden entries are not shown/i);
    expect(hiddenOnly).not.toMatch(/excluded/i);
    expect(hiddenOnly).not.toMatch(/gitignore/i);

    expect(
      emptyFilterExplanation({
        ...defaultSearchPreferences(),
        showHidden: true,
        rules: [],
        respectGitignore: false,
      }),
    ).toBeNull();
  });
});

describe("search result tree and highlighting", () => {
  it("derives ancestor levels, keeps matched directories and orders dirs first naturally", () => {
    const rows = buildSearchTreeRows([
      { path: "src/z.ts", type: "file" },
      { path: "src/a10.ts", type: "file" },
      { path: "src/a2.ts", type: "file" },
      { path: "docs", type: "directory" },
      { path: "README.md", type: "file" },
      { path: "../escape", type: "file" },
    ]);
    expect(rows.map((row) => row.path)).toEqual([
      "docs",
      "src",
      "src/a2.ts",
      "src/a10.ts",
      "src/z.ts",
      "README.md",
    ]);
    expect(rows[0]).toMatchObject({ type: "directory", depth: 0 });
    expect(rows.find((row) => row.path === "src/a2.ts")).toMatchObject({
      name: "a2.ts",
      depth: 1,
    });
  });

  it("finds case-insensitive highlight ranges and highlights nothing for a path query", () => {
    expect(matchRanges("Main.ts", "main")).toEqual([[0, 4]]);
    expect(matchRanges("aMAINbmain", "main")).toEqual([[1, 5], [6, 10]]);
    expect(matchRanges("README.md", "src/main")).toEqual([]);
    expect(matchRanges("file[1].ts", "[1]")).toEqual([[4, 7]]);
    expect(matchRanges("anything", "")).toEqual([]);
  });
});
