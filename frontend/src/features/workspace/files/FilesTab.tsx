// =============================================================================
// PH Agent Hub — Workspace Files tab (Issue #734)
// =============================================================================
// A lazy tree rooted at the session's workspace root (resolved server-side from
// the session binding).  One directory is listed per expansion, through the
// #733 session file API; collapsing and re-expanding lists it again and
// restores already-expanded descendants.  Reload refreshes the root and the
// visible expanded levels in place — rows stay drawn and the current row stays
// marked.  There is no watching and no polling.
//
// Hidden entries: the listing is always fetched with `include_hidden=true` and
// filtered here until the eye toggle is used.  That is what lets an
// all-hidden directory say so (the #733 listing carries no hidden count), and
// it keeps the "one list request per expanded directory" rule: the toggle
// itself never needs another request.
// =============================================================================

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  ReactNode,
} from "react";
import { Button, Tooltip } from "antd";
import {
  CaretDownOutlined,
  CaretRightOutlined,
  EyeInvisibleOutlined,
  EyeOutlined,
  FileOutlined,
  FileTextOutlined,
  FolderOpenOutlined,
  FolderOutlined,
  CloseOutlined,
  LoadingOutlined,
  ReloadOutlined,
  SearchOutlined,
  SettingOutlined,
} from "@ant-design/icons";
import {
  listSessionFiles,
  searchSessionFiles,
  type SessionFileEntry,
  type SessionFileListing,
  type SessionFileSearchResult,
} from "../../../services/workspaces";
import { openWorkspacePreview } from "../preview/navigation";
import { useComposerReference } from "../reference";
import { useWorkspaceSession, useWorkspaceTab } from "../rail/useWorkspaceRail";
import {
  describeFileFailure,
  describeFileFailureDetail,
  type FileFailure,
} from "./fileErrors";
import {
  ancestorsOf,
  expandedDescendants,
  joinRelative,
  normaliseRelativePath,
  readExpandedParams,
  visibleExpandedPaths,
} from "./paths";
import { SearchRulesPanel } from "./SearchRulesPanel";
import {
  changedSearchPreferences,
  defaultRules,
  emptyFilterExplanation,
  enabledPaths,
  readStoredSearchPreferences,
  sameRules,
  writeStoredSearchPreferences,
  type ExclusionRule,
  type SearchPreferences,
} from "./searchRules";
import {
  buildSearchTreeRows,
  matchRanges,
  type SearchTreeRow,
} from "./searchTree";
import type { FilesTabParams } from "./types";

interface ListingState {
  listing?: SessionFileListing;
  loading?: boolean;
  error?: FileFailure | null;
}

interface VisibleRow {
  entry: SessionFileEntry;
  path: string;
  depth: number;
}

interface SearchViewState {
  /** The last settled answer; kept drawn while a newer search is running. */
  result?: SessionFileSearchResult;
  /** The query the settled result answered (for highlighting with it). */
  query?: string;
  loading: boolean;
  error?: FileFailure | null;
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const record = error as { name?: unknown; code?: unknown };
  return record.name === "AbortError" || record.code === "ERR_CANCELED";
}

export function FilesTab() {
  const tab = useWorkspaceTab<FilesTabParams>();
  const session = useWorkspaceSession();
  // Issue #754 — the composer of the session this rail belongs to, or `null`
  // when there is none (a Files tab rendered without a chat composer).  `null`
  // is what hides the "reference in the message" action and its `R` key.
  const composerReference = useComposerReference();

  // Issue #736 — the preview hands a directory address to the Files tab
  // through `params.path`.  It is view state (not identity): expand its
  // ancestor chain (and the folder itself), list the needed levels, then mark
  // and scroll to that row.  A malformed or absolute path is ignored.
  const requestedPath =
    typeof tab.params.path === "string"
      ? normaliseRelativePath(tab.params.path)
      : null;
  const initialExpandedState = (() => {
    const base = readExpandedParams(tab.params.expanded);
    if (!requestedPath) return base;
    const chain = [...ancestorsOf(requestedPath), requestedPath];
    const next = base.slice();
    for (const item of chain) {
      if (!next.includes(item)) next.push(item);
    }
    return next;
  })();
  const [expanded, setExpanded] = useState<string[]>(initialExpandedState);
  const [listings, setListings] = useState<Record<string, ListingState>>({});
  // The search field's text and whether the field is expanded live in the
  // tab's in-memory state (kept across tab switches and rail collapse, never
  // persisted across a page reload).
  const [query, setQuery] = useState<string>(() =>
    typeof tab.state.query === "string" ? tab.state.query : "",
  );
  const [searchOpen, setSearchOpen] = useState<boolean>(
    () => tab.state.searchOpen === true,
  );
  const [searchState, setSearchState] = useState<SearchViewState>({
    loading: false,
  });
  const [retryNonce, setRetryNonce] = useState(0);
  const [searchCurrentPath, setSearchCurrentPath] = useState<string | null>(
    null,
  );
  const [rulesOpen, setRulesOpen] = useState(false);
  const [draftRules, setDraftRules] = useState<ExclusionRule[]>(() =>
    defaultRules(),
  );
  const [backendRuleError, setBackendRuleError] = useState<string | null>(null);
  const initialCurrentPath =
    typeof tab.state.currentPath === "string"
      ? tab.state.currentPath
      : requestedPath;
  const [currentPath, setCurrentPath] = useState<string | null>(
    initialCurrentPath,
  );

  const rowRefs = useRef(new Map<string, HTMLDivElement>());
  const searchRowRefs = useRef(new Map<string, HTMLDivElement>());
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const settingsButtonRef = useRef<HTMLButtonElement | null>(null);
  const treeRef = useRef<HTMLDivElement | null>(null);
  const mounted = useRef(true);
  const requestSeq = useRef(0);
  const searchSeq = useRef(0);
  const searchAbort = useRef<AbortController | null>(null);
  const latestRequest = useRef<Record<string, number>>({});
  const initialExpanded = useRef(expanded);
  const initialRequestedPath = useRef(requestedPath);
  const lastHandledPath = useRef(requestedPath);
  const pendingScrollPath = useRef<string | null>(requestedPath);
  const tabRef = useRef(tab);
  tabRef.current = tab;
  const rulesOpenRef = useRef(rulesOpen);
  rulesOpenRef.current = rulesOpen;
  const storedCurrentPath = useRef<string | null>(initialCurrentPath);
  const initialScrollTop = useRef(
    typeof tab.state.scrollTop === "number" ? tab.state.scrollTop : 0,
  );
  const scrollTopRef = useRef(initialScrollTop.current);
  const scrollRestored = useRef(initialScrollTop.current <= 0);
  const wasSearchActive = useRef(false);
  const wasSearchOpen = useRef(searchOpen);
  // The browser learns the real workspace root from the listing, so the
  // preference key follows that absolute path.  Before it answers (or if the
  // listing fails) the session binding's connection + folder is a stable
  // stand-in that still keeps preferences separate per root.
  const workspaceRootKey =
    listings[""]?.listing?.absolute_path ||
    `${session.connectionId}:${session.workspacePath ?? ""}`;
  const [preferences, setPreferences] = useState<SearchPreferences>(() =>
    readStoredSearchPreferences(workspaceRootKey),
  );
  const loadedRootRef = useRef(workspaceRootKey);
  const showHidden = preferences.showHidden;

  // A later page render may resolve the real root: re-read the stored choice.
  useEffect(() => {
    if (loadedRootRef.current === workspaceRootKey) return;
    loadedRootRef.current = workspaceRootKey;
    setPreferences((previous) => {
      // A choice the reader made before the listing named the real root wins
      // and moves under that root's key; otherwise the root's stored value
      // (or its default) applies.
      if (changedSearchPreferences(previous) !== undefined) {
        writeStoredSearchPreferences(workspaceRootKey, previous);
        return previous;
      }
      return readStoredSearchPreferences(workspaceRootKey);
    });
  }, [workspaceRootKey]);

  const updatePreferences = useCallback(
    (patch: Partial<SearchPreferences>) => {
      setPreferences((previous) => {
        const next = { ...previous, ...patch };
        writeStoredSearchPreferences(workspaceRootKey, next);
        return next;
      });
    },
    [workspaceRootKey],
  );

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      latestRequest.current = {};
      // The rail panel unmounts while collapsed; keep the scroll position in
      // the tab's live (never persisted) state so re-expanding resumes it.
      tabRef.current.setState({ scrollTop: scrollTopRef.current });
    };
  }, []);

  // The current row is live tab state too: it survives a tab switch, and a
  // rail collapse/expand, but not a page reload.
  useEffect(() => {
    if (storedCurrentPath.current === currentPath) return;
    storedCurrentPath.current = currentPath;
    tabRef.current.setState({ currentPath });
  }, [currentPath]);

  useEffect(() => {
    if (scrollRestored.current) return;
    const element = treeRef.current;
    if (!element) return;
    if (element.scrollHeight > initialScrollTop.current) {
      element.scrollTop = initialScrollTop.current;
      scrollRestored.current = true;
    }
  }, [listings]);

  const fetchDirectory = useCallback(
    (path: string) => {
      const token = requestSeq.current + 1;
      requestSeq.current = token;
      latestRequest.current[path] = token;
      setListings((prev) => {
        const current = prev[path];
        return {
          ...prev,
          [path]: { listing: current?.listing, error: null, loading: true },
        };
      });
      // `include_hidden=true` always: the tree filters dotfiles itself so the
      // toggle is instant and an all-hidden directory is distinguishable.
      listSessionFiles(session.sessionId, path, true)
        .then((listing) => {
          if (!mounted.current || latestRequest.current[path] !== token) {
            return;
          }
          setListings((prev) => ({
            ...prev,
            [path]: { listing, loading: false, error: null },
          }));
        })
        .catch((error: unknown) => {
          if (!mounted.current || latestRequest.current[path] !== token) {
            return;
          }
          setListings((prev) => ({
            ...prev,
            [path]: {
              listing: prev[path]?.listing,
              loading: false,
              error: describeFileFailure(error),
            },
          }));
        });
    },
    [session.sessionId],
  );

  // First render (and a page-reload remount): list the root and every
  // persisted expanded level that is actually visible.
  useEffect(() => {
    fetchDirectory("");
    for (const path of visibleExpandedPaths(initialExpanded.current)) {
      fetchDirectory(path);
    }
    if (initialRequestedPath.current) {
      // Persist the chain the directory hand-off opened, so a reload keeps it.
      tabRef.current.setParams({ expanded: initialExpanded.current });
    }
  }, [fetchDirectory]);

  // A later `path` param (an existing Files tab focused by the preview's
  // directory hand-off) expands/lists only the levels it newly needs, marks
  // the target row and scrolls it into view once drawn.
  useEffect(() => {
    if (requestedPath === lastHandledPath.current) return;
    lastHandledPath.current = requestedPath;
    if (!requestedPath) return;
    const chain = [...ancestorsOf(requestedPath), requestedPath];
    const next = expanded.slice();
    const added: string[] = [];
    for (const item of chain) {
      if (!next.includes(item)) {
        next.push(item);
        added.push(item);
      }
    }
    if (added.length > 0) {
      setExpanded(next);
      tab.setParams({ expanded: next });
      for (const item of added) fetchDirectory(item);
    }
    setCurrentPath(requestedPath);
    pendingScrollPath.current = requestedPath;
  }, [requestedPath, expanded, fetchDirectory, tab]);

  // Bring the folder the preview handed over into view after its row exists.
  useEffect(() => {
    const target = pendingScrollPath.current;
    if (!target) return;
    const row = rowRefs.current.get(target);
    if (!row) return;
    pendingScrollPath.current = null;
    if (typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ block: "nearest" });
    }
  }, [listings, expanded, currentPath, showHidden]);

  const toggleDirectory = useCallback(
    (path: string) => {
      const isOpen = expanded.includes(path);
      const next = isOpen
        ? expanded.filter((item) => item !== path)
        : [...expanded, path];
      setExpanded(next);
      // Persist expanded levels through #732's tab params.  The definition's
      // identityParams keeps the tab id (and therefore the mounted body)
      // stable across this update.
      tab.setParams({ expanded: next });
      if (!isOpen) {
        fetchDirectory(path);
        for (const descendant of expandedDescendants(path, next)) {
          fetchDirectory(descendant);
        }
      }
    },
    [expanded, fetchDirectory, tab],
  );

  const reload = useCallback(() => {
    fetchDirectory("");
    for (const path of visibleExpandedPaths(expanded)) {
      fetchDirectory(path);
    }
  }, [expanded, fetchDirectory]);

  const toggleHidden = useCallback(() => {
    const next = !preferences.showHidden;
    updatePreferences({ showHidden: next });
    // #734 also wrote this toggle into the tab params; keep doing so for the
    // old layout shape, but the authoritative per-root choice is the stored
    // versioned preference read above.
    tab.setParams({ showHidden: next });
  }, [preferences.showHidden, tab, updatePreferences]);

  const openPreview = useCallback(
    (path: string) => {
      // The shared helper bumps the preview navigation revision so the same
      // file opened again is still delivered to its existing tab.  When no
      // preview tab is registered the shell's openTab is a deliberate no-op.
      openWorkspacePreview(session.sessionId, path);
    },
    [session.sessionId],
  );

  // Keep the search text and expansion flag in live tab state (never params).
  useEffect(() => {
    tabRef.current.setState({ query, searchOpen });
  }, [query, searchOpen]);

  const trimmedQuery = query.trim();
  const searchActive = trimmedQuery !== "";
  const enabledRulePaths = useMemo(
    () => enabledPaths(preferences.rules),
    [preferences.rules],
  );
  const enabledRulesKey = enabledRulePaths.join("\u0000");

  // One search per Files pane: a changed query, filter or Retry aborts the
  // previous request and ignores any late answer.  The previous result stays
  // drawn while the new one runs.
  useEffect(() => {
    searchAbort.current?.abort();
    const controller = new AbortController();
    searchAbort.current = controller;
    const seq = searchSeq.current + 1;
    searchSeq.current = seq;
    if (!trimmedQuery) {
      setSearchState({ loading: false });
      return () => {
        controller.abort();
      };
    }
    setSearchState((previous) => ({
      result: previous.result,
      query: previous.query,
      loading: true,
      error: null,
    }));
    searchSessionFiles(session.sessionId, {
      query: trimmedQuery,
      includeHidden: preferences.showHidden,
      respectGitignore: preferences.respectGitignore,
      exclude: enabledRulePaths,
      signal: controller.signal,
    })
      .then((result) => {
        if (controller.signal.aborted || seq !== searchSeq.current) return;
        setBackendRuleError(null);
        setSearchState({
          result,
          query: trimmedQuery,
          loading: false,
          error: null,
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || seq !== searchSeq.current) return;
        if (isAbortError(error)) return;
        const failure = describeFileFailure(error);
        setSearchState({ loading: false, error: failure });
        setBackendRuleError(
          failure.code === "invalid_exclude_rule"
            ? (describeFileFailureDetail(error) ?? failure.message)
            : null,
        );
      });
    return () => {
      controller.abort();
    };
  }, [
    trimmedQuery,
    preferences.showHidden,
    preferences.respectGitignore,
    enabledRulesKey,
    retryNonce,
    session.sessionId,
  ]);

  // Search results preserve the tree exactly: it stays mounted (hidden), and
  // this restores its scroll offset when the field is cleared.
  useLayoutEffect(() => {
    if (searchActive) {
      if (!wasSearchActive.current && treeRef.current) {
        scrollTopRef.current = treeRef.current.scrollTop;
      }
    } else if (wasSearchActive.current && treeRef.current) {
      treeRef.current.scrollTop = scrollTopRef.current;
    }
    wasSearchActive.current = searchActive;
  }, [searchActive]);

  // Expanding the magnifier moves focus into the new field.
  useEffect(() => {
    if (searchOpen && !wasSearchOpen.current) {
      searchInputRef.current?.focus();
    }
    wasSearchOpen.current = searchOpen;
  }, [searchOpen]);

  const expandedSet = useMemo(() => new Set(expanded), [expanded]);

  const visibleRows = useMemo<VisibleRow[]>(() => {
    const rows: VisibleRow[] = [];
    const walk = (dirPath: string, depth: number) => {
      const listing = listings[dirPath]?.listing;
      if (!listing) return;
      for (const entry of listing.entries) {
        if (!showHidden && entry.name.startsWith(".")) continue;
        const path = joinRelative(dirPath, entry.name);
        rows.push({ entry, path, depth });
        if (entry.type === "directory" && expandedSet.has(path)) {
          walk(path, depth + 1);
        }
      }
    };
    walk("", 0);
    return rows;
  }, [expandedSet, listings, showHidden]);

  const visiblePaths = useMemo(
    () => visibleRows.map((row) => row.path),
    [visibleRows],
  );
  const rovingPath =
    currentPath && visiblePaths.includes(currentPath)
      ? currentPath
      : (visiblePaths[0] ?? null);

  const activateRow = useCallback(
    (row: VisibleRow) => {
      if (row.entry.type === "directory") {
        toggleDirectory(row.path);
      } else if (row.entry.type === "file") {
        openPreview(row.path);
      }
    },
    [openPreview, toggleDirectory],
  );

  const focusRow = useCallback((path: string) => {
    setCurrentPath(path);
    rowRefs.current.get(path)?.focus();
  }, []);

  const handleRowKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>, row: VisibleRow) => {
      const key = event.key;
      // Issue #754 — "R" references this row in the message box.
      if (
        (key === "r" || key === "R") &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        composerReference &&
        row.entry.type !== "other"
      ) {
        event.preventDefault();
        composerReference.insertReference({
          path: row.path,
          type: row.entry.type === "directory" ? "directory" : "file",
        });
        return;
      }
      if (key === "Enter" || key === " ") {
        event.preventDefault();
        setCurrentPath(row.path);
        activateRow(row);
        return;
      }
      if (
        key !== "ArrowDown" &&
        key !== "ArrowUp" &&
        key !== "ArrowLeft" &&
        key !== "ArrowRight" &&
        key !== "Home" &&
        key !== "End"
      ) {
        return;
      }
      event.preventDefault();
      const index = visiblePaths.indexOf(row.path);
      let next: string | null = null;
      if (key === "ArrowDown") {
        next =
          visiblePaths[Math.min(index + 1, visiblePaths.length - 1)] ?? null;
      } else if (key === "ArrowUp") {
        next = visiblePaths[Math.max(index - 1, 0)] ?? null;
      } else if (key === "Home") {
        next = visiblePaths[0] ?? null;
      } else if (key === "End") {
        next = visiblePaths[visiblePaths.length - 1] ?? null;
      } else if (key === "ArrowRight") {
        if (row.entry.type === "directory") {
          if (!expandedSet.has(row.path)) {
            toggleDirectory(row.path);
            return;
          }
          const child = visibleRows[index + 1];
          if (child && child.depth > row.depth) next = child.path;
        }
      } else if (key === "ArrowLeft") {
        if (row.entry.type === "directory" && expandedSet.has(row.path)) {
          toggleDirectory(row.path);
          return;
        }
        if (row.path.includes("/")) {
          next = row.path.slice(0, row.path.lastIndexOf("/"));
        }
      }
      if (next) focusRow(next);
    },
    [
      activateRow,
      composerReference,
      expandedSet,
      focusRow,
      toggleDirectory,
      visiblePaths,
      visibleRows,
    ],
  );

  // -------------------------------------------------------------------------
  // Workspace search (Issue #735)
  // -------------------------------------------------------------------------

  const searchResult = searchState.result;
  const searchResultQuery = searchState.query ?? trimmedQuery;
  const searchRows = useMemo<SearchTreeRow[]>(
    () =>
      searchResult ? buildSearchTreeRows(searchResult.matches) : [],
    [searchResult],
  );
  const searchRowPaths = useMemo(
    () => searchRows.map((row) => row.path),
    [searchRows],
  );
  const searchRovingPath =
    searchCurrentPath && searchRowPaths.includes(searchCurrentPath)
      ? searchCurrentPath
      : (searchRowPaths[0] ?? null);

  const focusSearchRow = useCallback((path: string) => {
    setSearchCurrentPath(path);
    searchRowRefs.current.get(path)?.focus();
  }, []);

  const clearSearch = useCallback(() => {
    setQuery("");
    setSearchCurrentPath(null);
    searchInputRef.current?.focus();
  }, []);

  const openRules = useCallback(() => {
    setDraftRules(preferences.rules.map((rule) => ({ ...rule })));
    rulesOpenRef.current = true;
    setRulesOpen(true);
  }, [preferences.rules]);

  const closeRules = useCallback(
    (refocus: "input" | "trigger" | null) => {
      if (!rulesOpenRef.current) return;
      rulesOpenRef.current = false;
      setRulesOpen(false);
      // Save the draft rules now that the panel is closing.  A no-op when the
      // draft matches what is already stored.
      if (!sameRules(preferences.rules, draftRules)) {
        updatePreferences({
          rules: draftRules.map((rule) => ({ ...rule })),
        });
      }
      if (refocus === "input") searchInputRef.current?.focus();
      else if (refocus === "trigger") settingsButtonRef.current?.focus();
    },
    [draftRules, preferences.rules, updatePreferences],
  );

  const handleSettingsClick = useCallback(() => {
    if (rulesOpenRef.current) closeRules("trigger");
    else openRules();
  }, [closeRules, openRules]);

  const handleRulesChange = useCallback(
    (next: readonly ExclusionRule[]) => {
      setDraftRules(next.map((rule) => ({ ...rule })));
      setBackendRuleError(null);
    },
    [],
  );

  const handleRespectIgnore = useCallback(
    (value: boolean) => updatePreferences({ respectGitignore: value }),
    [updatePreferences],
  );

  const handleToggleSearchOpen = useCallback(() => {
    if (searchOpen) {
      // Collapsing the field must still save an open rules draft.
      if (rulesOpenRef.current) closeRules(null);
      setSearchOpen(false);
    } else {
      setSearchOpen(true);
    }
  }, [closeRules, searchOpen]);

  const handleSearchInputKeyDown = (
    event: ReactKeyboardEvent<HTMLInputElement>,
  ) => {
    if (event.key !== "ArrowDown") return;
    const first = searchRows[0]?.path;
    if (!first) return;
    event.preventDefault();
    focusSearchRow(first);
  };

  const handleSearchRowKeyDown = (
    event: ReactKeyboardEvent<HTMLDivElement>,
    row: SearchTreeRow,
  ) => {
    const key = event.key;
    // Issue #754 — "R" references this row in the message box.
    if (
      (key === "r" || key === "R") &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      composerReference
    ) {
      event.preventDefault();
      composerReference.insertReference({
        path: row.path,
        type: row.type === "directory" ? "directory" : "file",
      });
      return;
    }
    if (key === "Enter" || key === " ") {
      event.preventDefault();
      setSearchCurrentPath(row.path);
      if (row.type === "file") openPreview(row.path);
      return;
    }
    if (key !== "ArrowDown" && key !== "ArrowUp") return;
    event.preventDefault();
    const index = searchRowPaths.indexOf(row.path);
    if (key === "ArrowDown") {
      const next = searchRowPaths[index + 1];
      if (next) focusSearchRow(next);
      return;
    }
    // ↑ on the first row returns focus to the field.
    if (index <= 0) {
      searchInputRef.current?.focus();
      return;
    }
    focusSearchRow(searchRowPaths[index - 1]);
  };

  // Escape closes the rules panel first and only then clears non-empty search
  // text; both prevent the rail shell's Escape-to-collapse.
  const handleTabKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (
        event.key !== "Escape" ||
        event.defaultPrevented ||
        event.nativeEvent.isComposing
      ) {
        return;
      }
      if (rulesOpenRef.current) {
        event.preventDefault();
        event.stopPropagation();
        closeRules("input");
        return;
      }
      if (query !== "") {
        event.preventDefault();
        event.stopPropagation();
        clearSearch();
      }
    },
    [clearSearch, closeRules, query],
  );

  const retryDirectory = useCallback(
    (path: string) => {
      if (path === "") {
        reload();
        return;
      }
      fetchDirectory(path);
    },
    [fetchDirectory, reload],
  );

  const indent = (depth: number) => ({ paddingLeft: 8 + depth * 14 });

  const note = (
    testId: string,
    dirPath: string,
    depth: number,
    text: string,
  ): ReactNode => (
    <div
      key={`${testId}:${dirPath}`}
      role="note"
      data-testid={testId}
      data-path={dirPath}
      style={{ ...indent(depth), fontSize: 12, color: "#8c8c8c" }}
    >
      {text}
    </div>
  );

  const errorLine = (
    dirPath: string,
    depth: number,
    failure: FileFailure,
  ): ReactNode => (
    <div
      key={`error:${dirPath}`}
      role="note"
      data-testid="workspace-files-error"
      data-path={dirPath}
      data-code={failure.code ?? undefined}
      style={{
        ...indent(depth),
        display: "flex",
        alignItems: "center",
        gap: 4,
        fontSize: 12,
        color: failure.connection ? "#874d00" : "#a8071a",
      }}
    >
      <span>{failure.message}</span>
      <Button
        type="link"
        size="small"
        aria-label="Retry"
        data-testid="workspace-files-retry"
        onClick={() => retryDirectory(dirPath)}
        style={{ padding: 0, height: "auto" }}
      >
        Retry
      </Button>
    </div>
  );

  const renderRow = (
    entry: SessionFileEntry,
    path: string,
    depth: number,
  ): ReactNode => {
    const isDirectory = entry.type === "directory";
    const isExpanded = isDirectory && expandedSet.has(path);
    const isOther = entry.type === "other";
    const isCurrent = currentPath === path;
    return (
      <div
        key={`row:${path}`}
        ref={(element) => {
          if (element) {
            rowRefs.current.set(path, element);
          } else {
            rowRefs.current.delete(path);
          }
        }}
        role="treeitem"
        data-testid={`workspace-files-row-${path}`}
        data-path={path}
        data-type={entry.type}
        aria-level={depth + 1}
        aria-expanded={isDirectory ? isExpanded : undefined}
        aria-current={isCurrent ? "true" : undefined}
        aria-disabled={isOther ? true : undefined}
        tabIndex={rovingPath === path ? 0 : -1}
        onClick={() => {
          setCurrentPath(path);
          if (isOther) return;
          activateRow({ entry, path, depth });
        }}
        onFocus={() => setCurrentPath(path)}
        onKeyDown={(event) =>
          handleRowKeyDown(event, { entry, path, depth })
        }
        style={{
          ...indent(depth),
          display: "flex",
          alignItems: "center",
          gap: 4,
          height: 24,
          fontSize: 12,
          cursor: isOther ? "default" : "pointer",
          color: isOther ? "#bfbfbf" : "inherit",
          userSelect: "none",
          whiteSpace: "nowrap",
          outlineOffset: -2,
        }}
      >
        {isDirectory ? (
          <>
            {isExpanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
            {isExpanded ? <FolderOpenOutlined /> : <FolderOutlined />}
          </>
        ) : (
          <FileOutlined />
        )}
        <span
          title={entry.name}
          style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" }}
        >
          {entry.name}
        </span>
        {composerReference && !isOther ? (
          <button
            type="button"
            tabIndex={-1}
            aria-label={`Reference ${path} in the message`}
            title="Reference in the message (R)"
            data-testid={`workspace-files-reference-${path}`}
            onClick={(event) => {
              event.stopPropagation();
              composerReference.insertReference({
                path,
                type: isDirectory ? "directory" : "file",
              });
            }}
            style={{
              marginLeft: "auto",
              display: "inline-flex",
              alignItems: "center",
              padding: "0 2px",
              border: "none",
              background: "transparent",
              color: "#1677ff",
              cursor: "pointer",
              fontSize: 12,
              lineHeight: 1,
            }}
          >
            <FileTextOutlined />
          </button>
        ) : null}
      </div>
    );
  };

  const renderContents = (dirPath: string, depth: number): ReactNode[] => {
    const nodes: ReactNode[] = [];
    const state = listings[dirPath];
    if (state?.error) {
      nodes.push(errorLine(dirPath, depth, state.error));
    }
    const listing = state?.listing;
    if (!listing) {
      if (!state?.error) {
        nodes.push(
          note("workspace-files-loading", dirPath, depth, "Loading…"),
        );
      }
      return nodes;
    }
    const allEntries = listing.entries;
    const entries = showHidden
      ? allEntries
      : allEntries.filter((entry) => !entry.name.startsWith("."));
    for (const entry of entries) {
      const path = joinRelative(dirPath, entry.name);
      nodes.push(renderRow(entry, path, depth));
      if (entry.type === "directory" && expandedSet.has(path)) {
        nodes.push(...renderContents(path, depth + 1));
      }
    }
    if (listing.truncated) {
      nodes.push(
        note(
          "workspace-files-truncated",
          dirPath,
          depth,
          "Listing was cut off at the server cap; some entries are not shown.",
        ),
      );
    }
    if (entries.length === 0) {
      if (allEntries.length === 0) {
        nodes.push(
          note(
            "workspace-files-empty",
            dirPath,
            depth,
            "This directory is empty.",
          ),
        );
      } else {
        nodes.push(
          note(
            "workspace-files-all-hidden",
            dirPath,
            depth,
            "Hidden entries are not shown.",
          ),
        );
      }
    }
    return nodes;
  };

  const renderHighlightedName = (name: string): ReactNode => {
    const ranges = matchRanges(name, searchResultQuery);
    if (ranges.length === 0) return name;
    const parts: ReactNode[] = [];
    let cursor = 0;
    ranges.forEach(([start, end], index) => {
      if (start > cursor) parts.push(name.slice(cursor, start));
      parts.push(
        <mark
          key={`mark:${index}`}
          data-testid="workspace-files-search-highlight"
          style={{ background: "#ffe58f", padding: 0 }}
        >
          {name.slice(start, end)}
        </mark>,
      );
      cursor = end;
    });
    if (cursor < name.length) parts.push(name.slice(cursor));
    return parts;
  };

  const renderSearchRow = (row: SearchTreeRow): ReactNode => {
    const isDirectory = row.type === "directory";
    return (
      <div
        key={`search-row:${row.path}`}
        ref={(element) => {
          if (element) {
            searchRowRefs.current.set(row.path, element);
          } else {
            searchRowRefs.current.delete(row.path);
          }
        }}
        role="treeitem"
        data-testid={`workspace-files-search-row-${row.path}`}
        data-path={row.path}
        data-type={row.type}
        aria-level={row.depth + 1}
        aria-expanded={isDirectory ? true : undefined}
        tabIndex={searchRovingPath === row.path ? 0 : -1}
        onClick={() => {
          setSearchCurrentPath(row.path);
          if (row.type === "file") openPreview(row.path);
        }}
        onFocus={() => setSearchCurrentPath(row.path)}
        onKeyDown={(event) => handleSearchRowKeyDown(event, row)}
        style={{
          ...indent(row.depth),
          display: "flex",
          alignItems: "center",
          gap: 4,
          height: 24,
          fontSize: 12,
          cursor: isDirectory ? "default" : "pointer",
          userSelect: "none",
          whiteSpace: "nowrap",
          outlineOffset: -2,
        }}
      >
        {isDirectory ? (
          <>
            <CaretDownOutlined />
            <FolderOpenOutlined />
          </>
        ) : (
          <FileOutlined />
        )}
        <span
          title={row.path}
          style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" }}
        >
          {renderHighlightedName(row.name)}
        </span>
        {composerReference ? (
          <button
            type="button"
            tabIndex={-1}
            aria-label={`Reference ${row.path} in the message`}
            title="Reference in the message (R)"
            data-testid={`workspace-files-search-reference-${row.path}`}
            onClick={(event) => {
              event.stopPropagation();
              composerReference.insertReference({
                path: row.path,
                type: row.type === "directory" ? "directory" : "file",
              });
            }}
            style={{
              marginLeft: "auto",
              display: "inline-flex",
              alignItems: "center",
              padding: "0 2px",
              border: "none",
              background: "transparent",
              color: "#1677ff",
              cursor: "pointer",
              fontSize: 12,
              lineHeight: 1,
            }}
          >
            <FileTextOutlined />
          </button>
        ) : null}
      </div>
    );
  };

  const renderSearchContents = (): ReactNode => {
    const { result, loading, error } = searchState;
    if (error) {
      return (
        <div
          role="alert"
          data-testid="workspace-files-search-error"
          data-code={error.code ?? undefined}
          style={{
            display: "flex",
            alignItems: "center",
            gap: 6,
            padding: "4px 8px",
            fontSize: 12,
            color: error.connection ? "#874d00" : "#a8071a",
          }}
        >
          <span>{error.message}</span>
          <Button
            type="link"
            size="small"
            aria-label="Retry search"
            data-testid="workspace-files-search-retry"
            onClick={() => setRetryNonce((value) => value + 1)}
            style={{ padding: 0, height: "auto" }}
          >
            Retry
          </Button>
        </div>
      );
    }
    if (result) {
      const empty = result.matches.length === 0;
      const explanation = empty ? emptyFilterExplanation(preferences) : null;
      return (
        <>
          {searchRows.length > 0 && (
            <div
              role="tree"
              aria-label="Search results"
              data-testid="workspace-files-search-tree"
            >
              {searchRows.map(renderSearchRow)}
            </div>
          )}
          {empty && (
            <div
              role="note"
              data-testid="workspace-files-search-empty"
              style={{
                padding: "4px 8px",
                fontSize: 12,
                color: "#8c8c8c",
              }}
            >
              <span>No matches.</span>
              {explanation && <span> {explanation}</span>}
            </div>
          )}
          {result.truncated && (
            <div
              role="note"
              data-testid="workspace-files-search-truncated"
              style={{
                padding: "4px 8px",
                fontSize: 12,
                color: "#8c8c8c",
              }}
            >
              Showing only the first {result.limit} results; the rest were
              truncated.
            </div>
          )}
          {result.incomplete && (
            <div
              role="note"
              data-testid="workspace-files-search-incomplete"
              style={{
                padding: "4px 8px",
                fontSize: 12,
                color: "#8c8c8c",
              }}
            >
              The search is incomplete: it passed its file limit, or some
              directories could not be read.
            </div>
          )}
        </>
      );
    }
    if (loading) {
      return (
        <div
          role="note"
          data-testid="workspace-files-search-searching"
          style={{ padding: "4px 8px", fontSize: 12, color: "#8c8c8c" }}
        >
          Searching…
        </div>
      );
    }
    return null;
  };

  const rootAbsolute = listings[""]?.listing?.absolute_path;
  const rootLabel = rootAbsolute || session.workspacePath || "/";
  const loadingAny = Object.values(listings).some((state) => state.loading);

  return (
    <div
      data-testid="workspace-files-tab"
      onKeyDown={handleTabKeyDown}
      style={{
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        height: "100%",
      }}
    >
      <div
        data-testid="workspace-files-header"
        style={{
          display: "flex",
          flexDirection: "column",
          borderBottom: "1px solid #f0f0f0",
          flexShrink: 0,
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 4,
            padding: "4px 8px",
          }}
        >
          <span
            data-testid="workspace-files-root"
            title={rootLabel}
            style={{
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
              fontSize: 12,
              fontWeight: 600,
              maxWidth: "55%",
            }}
          >
            {rootLabel}
          </span>
          {/* Issue #735 mounts the workspace search controls in this slot. */}
          <div
            data-testid="workspace-files-search-slot"
            style={{
              flex: 1,
              minWidth: 0,
              display: "flex",
              alignItems: "center",
              gap: 4,
            }}
          >
            <Tooltip
              title={searchOpen ? "Hide search" : "Search workspace files"}
            >
              <Button
                type="text"
                size="small"
                icon={<SearchOutlined />}
                aria-label="Search workspace files"
                aria-expanded={searchOpen}
                data-testid="workspace-files-search-toggle"
                onClick={handleToggleSearchOpen}
              />
            </Tooltip>
          </div>
          <Tooltip
            title={showHidden ? "Hide hidden entries" : "Show hidden entries"}
          >
            <Button
              type="text"
              size="small"
              icon={showHidden ? <EyeOutlined /> : <EyeInvisibleOutlined />}
              aria-label="Show hidden entries"
              aria-pressed={showHidden}
              data-testid="workspace-files-hidden-toggle"
              onClick={toggleHidden}
            />
          </Tooltip>
          <Button
            type="text"
            size="small"
            icon={<ReloadOutlined />}
            aria-label="Reload workspace files"
            data-testid="workspace-files-reload"
            onClick={reload}
          />
        </div>
        {searchOpen && (
          <div
            data-testid="workspace-files-search-bar"
            style={{
              display: "flex",
              alignItems: "center",
              gap: 4,
              padding: "0 8px 4px",
              position: "relative",
            }}
          >
            <input
              ref={searchInputRef}
              type="search"
              value={query}
              placeholder="Search files"
              aria-label="Search files"
              autoComplete="off"
              spellCheck={false}
              data-testid="workspace-files-search-input"
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={handleSearchInputKeyDown}
              style={{
                flex: 1,
                minWidth: 0,
                padding: "2px 6px",
                border: "1px solid #d9d9d9",
                borderRadius: 4,
                fontSize: 12,
              }}
            />
            {query !== "" && (
              <Tooltip title="Clear search">
                <Button
                  type="text"
                  size="small"
                  icon={<CloseOutlined />}
                  aria-label="Clear search"
                  data-testid="workspace-files-search-clear"
                  onClick={clearSearch}
                />
              </Tooltip>
            )}
            <Tooltip
              title={showHidden ? "Hide hidden entries" : "Show hidden entries"}
            >
              <Button
                type="text"
                size="small"
                icon={showHidden ? <EyeOutlined /> : <EyeInvisibleOutlined />}
                aria-label="Show hidden entries"
                aria-pressed={showHidden}
                data-testid="workspace-files-search-hidden-toggle"
                onClick={toggleHidden}
              />
            </Tooltip>
            <Tooltip title="Search settings">
              <Button
                ref={settingsButtonRef}
                type="text"
                size="small"
                icon={<SettingOutlined />}
                aria-label="Search settings"
                aria-haspopup="dialog"
                aria-expanded={rulesOpen}
                data-testid="workspace-files-search-settings"
                onMouseDown={(event) => {
                  // Pressing the trigger while the panel is open must not
                  // blur-close the panel before this click can toggle it.
                  if (rulesOpen) event.preventDefault();
                }}
                onClick={handleSettingsClick}
              />
            </Tooltip>
            {rulesOpen && (
              <SearchRulesPanel
                rules={draftRules}
                respectGitignore={preferences.respectGitignore}
                backendError={backendRuleError}
                triggerRef={settingsButtonRef}
                onChange={handleRulesChange}
                onRespectGitignore={handleRespectIgnore}
                onRequestClose={closeRules}
              />
            )}
          </div>
        )}
      </div>
      <div
        role="status"
        aria-live="polite"
        data-testid="workspace-files-search-status"
        style={{
          flexShrink: 0,
          minHeight: searchActive ? 18 : 0,
          display: "flex",
          alignItems: "center",
          gap: 4,
          padding: searchActive ? "2px 8px" : 0,
          fontSize: 11,
          color: "#8c8c8c",
        }}
      >
        {searchActive && searchResult && !searchState.error && (
          <span>
            Results: {searchResult.matches.length}
          </span>
        )}
        {searchActive && searchState.loading && (
          <span
            data-testid="workspace-files-search-spinner"
            aria-label="Searching"
            style={{ display: "inline-flex", alignItems: "center" }}
          >
            <LoadingOutlined spin />
          </span>
        )}
      </div>
      <div
        style={{
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {searchActive && (
          <div
            data-testid="workspace-files-search-results"
            role="region"
            aria-label="Search results"
            aria-busy={searchState.loading || undefined}
            style={{
              flex: 1,
              minHeight: 0,
              overflow: "auto",
              padding: "4px 0",
            }}
          >
            {renderSearchContents()}
          </div>
        )}
        <div
          ref={treeRef}
          role="tree"
          aria-label="Workspace files"
          data-testid="workspace-files-tree"
          aria-busy={loadingAny || undefined}
          hidden={searchActive}
          onScroll={(event) => {
            scrollTopRef.current = event.currentTarget.scrollTop;
          }}
          style={{
            display: searchActive ? "none" : undefined,
            flex: 1,
            minHeight: 0,
            overflow: "auto",
            padding: "4px 0",
          }}
        >
          {renderContents("", 0)}
        </div>
      </div>
    </div>
  );
}

export default FilesTab;
