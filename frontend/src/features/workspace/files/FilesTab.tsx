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

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  FolderOpenOutlined,
  FolderOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import {
  listSessionFiles,
  type SessionFileEntry,
  type SessionFileListing,
} from "../../../services/workspaces";
import { getWorkspaceTabByKind } from "../rail/registry";
import { useWorkspaceSession, useWorkspaceTab } from "../rail/useWorkspaceRail";
import { describeFileFailure, type FileFailure } from "./fileErrors";
import {
  expandedDescendants,
  joinRelative,
  readExpandedParams,
  visibleExpandedPaths,
} from "./paths";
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

export function FilesTab() {
  const tab = useWorkspaceTab<FilesTabParams>();
  const session = useWorkspaceSession();

  const [expanded, setExpanded] = useState<string[]>(() =>
    readExpandedParams(tab.params.expanded),
  );
  const [showHidden, setShowHidden] = useState<boolean>(
    () => tab.params.showHidden === true,
  );
  const [listings, setListings] = useState<Record<string, ListingState>>({});
  const initialCurrentPath =
    typeof tab.state.currentPath === "string" ? tab.state.currentPath : null;
  const [currentPath, setCurrentPath] = useState<string | null>(
    initialCurrentPath,
  );

  const rowRefs = useRef(new Map<string, HTMLDivElement>());
  const treeRef = useRef<HTMLDivElement | null>(null);
  const mounted = useRef(true);
  const requestSeq = useRef(0);
  const latestRequest = useRef<Record<string, number>>({});
  const initialExpanded = useRef(expanded);
  const tabRef = useRef(tab);
  tabRef.current = tab;
  const storedCurrentPath = useRef<string | null>(initialCurrentPath);
  const initialScrollTop = useRef(
    typeof tab.state.scrollTop === "number" ? tab.state.scrollTop : 0,
  );
  const scrollTopRef = useRef(initialScrollTop.current);
  const scrollRestored = useRef(initialScrollTop.current <= 0);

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
  }, [fetchDirectory]);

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
    const next = !showHidden;
    setShowHidden(next);
    tab.setParams({ showHidden: next });
  }, [showHidden, tab]);

  const openPreview = useCallback(
    (path: string) => {
      // The preview tab is Issue #736.  Until it registers, opening a file is
      // a deliberate no-op, never a crash.
      if (!getWorkspaceTabByKind("preview")) return;
      session.openTab("preview", { path });
    },
    [session],
  );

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
      expandedSet,
      focusRow,
      toggleDirectory,
      visiblePaths,
      visibleRows,
    ],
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
          style={{ overflow: "hidden", textOverflow: "ellipsis" }}
        >
          {entry.name}
        </span>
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

  const rootAbsolute = listings[""]?.listing?.absolute_path;
  const rootLabel = rootAbsolute || session.workspacePath || "/";
  const loadingAny = Object.values(listings).some((state) => state.loading);

  return (
    <div
      data-testid="workspace-files-tab"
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
          alignItems: "center",
          gap: 4,
          padding: "4px 8px",
          borderBottom: "1px solid #f0f0f0",
          flexShrink: 0,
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
        {/* Issue #735 mounts the workspace search field in this reserved slot. */}
        <div
          data-testid="workspace-files-search-slot"
          style={{ flex: 1, minWidth: 0 }}
        />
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
      <div
        ref={treeRef}
        role="tree"
        aria-label="Workspace files"
        data-testid="workspace-files-tree"
        aria-busy={loadingAny || undefined}
        onScroll={(event) => {
          scrollTopRef.current = event.currentTarget.scrollTop;
        }}
        style={{ flex: 1, minHeight: 0, overflow: "auto", padding: "4px 0" }}
      >
        {renderContents("", 0)}
      </div>
    </div>
  );
}

export default FilesTab;
