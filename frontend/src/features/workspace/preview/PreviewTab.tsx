// =============================================================================
// PH Agent Hub — Workspace file preview tab (Issue #736)
// =============================================================================
// One read-only preview tab per workspace-relative file path.  Renderer
// selection is by suffix (case-insensitively), with per-tab alternatives.
// Text sources are paged through the #733 read endpoint; images and PDF read
// complete bytes through the bytes endpoint.  Reload re-reads only this tab,
// keeps its scroll offset and retires in-flight requests.  The chat's
// `file:line` deep link is delivered once per navigation revision and waits
// (loading pages) until the line is present.  A directory is handed to the
// Files tab instead of being previewed.
// =============================================================================

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { ReactNode, UIEvent as ReactUIEvent } from "react";
import { Button } from "antd";
import {
  CopyOutlined,
  FileOutlined,
  LoadingOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import { getWorkspaceTabByKind } from "../rail/registry";
import {
  useWorkspaceSession,
  useWorkspaceTab,
} from "../rail/useWorkspaceRail";
import { CodePreview } from "./CodePreview";
import { ImagePreview } from "./ImagePreview";
import { MarkdownPreview } from "./MarkdownPreview";
import { PdfPreview } from "./PdfPreview";
import { TextPreview } from "./TextPreview";
import { ZoomControl, type ZoomValue } from "./ZoomControl";
import {
  basename,
  codeInfoFor,
  isTextRenderer,
  rendererLabel,
  rendererOptions,
  supportsLineReveal,
} from "./renderers";
import type { PreviewFailure } from "./failure";
import { REVEAL_STYLE } from "./sourceStyle";
import type { PreviewRendererId, PreviewTabParams } from "./types";
import { useBytesSource } from "./useBytesSource";
import { useTextSource } from "./useTextSource";

function LoadingIndicator({ label }: { label: string }) {
  return (
    <div
      role="status"
      aria-live="polite"
      data-testid="preview-loading"
      style={{
        display: "flex",
        alignItems: "center",
        gap: 6,
        padding: 12,
        fontSize: 12,
        color: "#8c8c8c",
      }}
    >
      <LoadingOutlined spin aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}

function FailurePanel({
  failure,
  onRetry,
  inline = false,
}: {
  failure: PreviewFailure;
  onRetry: () => void;
  inline?: boolean;
}) {
  return (
    <div
      role="alert"
      data-testid="preview-error"
      data-code={failure.code ?? undefined}
      data-inline={inline ? "true" : undefined}
      style={{
        display: "flex",
        flexDirection: inline ? "row" : "column",
        alignItems: inline ? "center" : "center",
        gap: 8,
        padding: inline ? "8px 12px" : 24,
        textAlign: inline ? "left" : "center",
        color: failure.connection ? "#874d00" : "#a8071a",
        fontSize: 12,
      }}
    >
      {!inline && (
        <FileOutlined style={{ fontSize: 32, color: "#bfbfbf" }} />
      )}
      <div style={{ lineHeight: 1.5 }}>
        <span>{failure.message}</span>
        {failure.retryable && (
          <Button
            type="link"
            size="small"
            aria-label="Retry"
            data-testid="preview-retry"
            onClick={onRetry}
            style={{ padding: inline ? "0 0 0 6px" : 0, height: "auto" }}
          >
            Retry
          </Button>
        )}
      </div>
    </div>
  );
}

function EmptyMessage({
  testId,
  title,
  detail,
}: {
  testId: string;
  title: string;
  detail: string;
}) {
  return (
    <div
      data-testid={testId}
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        gap: 6,
        padding: 24,
        textAlign: "center",
        color: "#8c8c8c",
        fontSize: 12,
      }}
    >
      <FileOutlined style={{ fontSize: 32, color: "#bfbfbf" }} />
      <strong style={{ color: "#595959" }}>{title}</strong>
      <span>{detail}</span>
    </div>
  );
}

interface PendingNavigation {
  nav: number;
  line: number;
}

export function PreviewTab() {
  const tab = useWorkspaceTab<PreviewTabParams>();
  const session = useWorkspaceSession();
  const tabRef = useRef(tab);
  tabRef.current = tab;

  const path = typeof tab.params.path === "string" ? tab.params.path : "";
  const options = useMemo(() => rendererOptions(path), [path]);
  const unsupported = Boolean(path) && options.length === 0;

  const storedRenderer =
    typeof tab.state.renderer === "string" ? tab.state.renderer : null;
  const renderer: PreviewRendererId | null =
    storedRenderer &&
    options.includes(storedRenderer as PreviewRendererId)
      ? (storedRenderer as PreviewRendererId)
      : (options[0] ?? null);

  const textEnabled = Boolean(path) && renderer !== null && isTextRenderer(renderer);
  const bytesEnabled =
    Boolean(path) && (renderer === "image" || renderer === "pdf");

  const textSource = useTextSource(session.sessionId, path, textEnabled);
  const bytesSource = useBytesSource(session.sessionId, path, bytesEnabled);

  const [zoom, setZoom] = useState<ZoomValue>("fit");
  const [revealLine, setRevealLine] = useState<number | null>(null);
  const [pendingNav, setPendingNav] = useState<PendingNavigation | null>(null);
  const consumedNavRef = useRef<number | null>(
    typeof tab.state.navConsumed === "number" ? tab.state.navConsumed : null,
  );
  const routedRef = useRef(false);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const scrollTopRef = useRef<number>(
    typeof tab.state.scrollTop === "number" ? tab.state.scrollTop : 0,
  );
  const restoreScrollRef = useRef(scrollTopRef.current > 0);

  const wrap = tab.state.wrap !== false;
  const codeInfo = renderer === "code" ? codeInfoFor(path) : null;

  const failure: PreviewFailure | null = textEnabled
    ? textSource.error
    : bytesEnabled
      ? bytesSource.error
      : null;

  const filesTabAvailable = Boolean(getWorkspaceTabByKind("files"));
  const routesToFiles = failure?.directory === true && filesTabAvailable;

  // Scroll offset is live tab state (not persisted across a page reload) so
  // it survives tab switches and a rail collapse/expand.
  useEffect(
    () => () => {
      tabRef.current.setState({ scrollTop: scrollTopRef.current });
    },
    [],
  );

  // Newer navigation: consume the revision once and either wait for the line
  // (page in until present or eof) or answer immediately for a renderer with
  // no source lines (Markdown/image/PDF) simply by clearing the old reveal.
  useEffect(() => {
    const rawNav = tab.params.nav;
    if (typeof rawNav !== "number" || !Number.isFinite(rawNav)) return;
    if (consumedNavRef.current === rawNav) return;
    consumedNavRef.current = rawNav;
    const rawLine = tab.params.line;
    const line =
      typeof rawLine === "number" && Number.isInteger(rawLine) && rawLine > 0
        ? rawLine
        : null;
    setRevealLine(null);
    if (
      line === null ||
      !renderer ||
      !supportsLineReveal(renderer) ||
      !textEnabled
    ) {
      setPendingNav(null);
      tabRef.current.setState({ navConsumed: rawNav });
      return;
    }
    setPendingNav({ nav: rawNav, line });
  }, [tab.params.nav, tab.params.line, renderer, textEnabled]);

  // A pending line only makes sense while a line-addressed renderer is shown;
  // switching to Markdown/image/PDF answers it without moving the body.
  useEffect(() => {
    if (!pendingNav) return;
    if (!renderer || !supportsLineReveal(renderer) || !textEnabled) {
      setPendingNav(null);
      tabRef.current.setState({ navConsumed: pendingNav.nav });
    }
  }, [pendingNav, renderer, textEnabled]);

  // Load pages until the target line is present (or eof), then reveal it.
  useEffect(() => {
    if (!pendingNav) return;
    if (!renderer || !supportsLineReveal(renderer) || !textEnabled) return;
    // A failed page stops the walk until the reader retries it.
    if (textSource.error) return;
    if (textSource.lines.length >= pendingNav.line) {
      setRevealLine(pendingNav.line);
      setPendingNav(null);
      tabRef.current.setState({ navConsumed: pendingNav.nav });
      return;
    }
    if (textSource.eof) {
      setPendingNav(null);
      tabRef.current.setState({ navConsumed: pendingNav.nav });
      return;
    }
    if (!textSource.loading) textSource.loadMore();
  }, [pendingNav, renderer, textEnabled, textSource]);

  // Bring the revealed source line into view once it has been drawn.
  useEffect(() => {
    if (revealLine === null) return;
    const container = scrollRef.current;
    if (!container) return;
    const line = container.querySelector<HTMLElement>(
      `[data-line="${revealLine}"][data-line-revealed="true"]`,
    );
    if (line && typeof line.scrollIntoView === "function") {
      line.scrollIntoView({ block: "center", inline: "nearest" });
    }
  }, [revealLine, textSource.lines.length, renderer]);

  // A directory address is not previewed: open the Files tab at that folder
  // and close this preview tab (replace-in-place via the tabs' focus rules).
  useEffect(() => {
    if (!routesToFiles || routedRef.current || !path) return;
    routedRef.current = true;
    const filesTabId = session.openTab("files", { path });
    if (filesTabId) {
      tabRef.current.close();
    } else {
      routedRef.current = false;
    }
  }, [routesToFiles, path, session]);

  const contentReady = textEnabled
    ? textSource.lines.length > 0
    : bytesEnabled
      ? Boolean(bytesSource.url)
      : false;

  // Restore the remembered offset once the content that can hold it is drawn.
  useLayoutEffect(() => {
    if (!restoreScrollRef.current || !contentReady) return;
    const element = scrollRef.current;
    if (!element) return;
    element.scrollTop = scrollTopRef.current;
    restoreScrollRef.current = false;
  }, [contentReady, renderer]);

  const retry = useCallback(() => {
    if (textEnabled) textSource.retry();
    else if (bytesEnabled) bytesSource.retry();
  }, [textEnabled, bytesEnabled, textSource, bytesSource]);

  const handleReload = () => {
    if (!path || !renderer) return;
    scrollTopRef.current = scrollRef.current?.scrollTop ?? scrollTopRef.current;
    restoreScrollRef.current = true;
    setRevealLine(null);
    if (pendingNav) {
      tabRef.current.setState({ navConsumed: pendingNav.nav });
      setPendingNav(null);
    }
    if (textEnabled) textSource.reload();
    else bytesSource.reload();
  };

  const handleRendererChange = (next: string) => {
    if (!options.includes(next as PreviewRendererId)) return;
    setRevealLine(null);
    tabRef.current.setState({ renderer: next });
  };

  const copySource = () => {
    const source = textSource.lines.join("\n");
    try {
      const result = navigator.clipboard?.writeText(source);
      if (result) void result.catch(() => {});
    } catch {
      // Clipboard unavailable: the control is a no-op, never a page error.
    }
  };

  const handleScroll = (event: ReactUIEvent<HTMLDivElement>) => {
    const element = event.currentTarget;
    scrollTopRef.current = element.scrollTop;
    if (!textEnabled || !textSource.loaded) return;
    if (textSource.loading || textSource.eof || textSource.error) return;
    if (element.scrollHeight <= element.clientHeight) return;
    if (
      element.scrollTop + element.clientHeight >=
      element.scrollHeight - 64
    ) {
      textSource.loadMore();
    }
  };

  const initialTextLoading =
    textSource.loading || (!textSource.loaded && !textSource.error);
  const initialBytesLoading =
    bytesSource.loading || (!bytesSource.loaded && !bytesSource.error);

  let body: ReactNode = null;

  if (!path) {
    body = (
      <EmptyMessage
        testId="preview-no-file"
        title="No file selected"
        detail="Choose a file from the Files tab to preview it."
      />
    );
  } else if (unsupported) {
    body = (
      <EmptyMessage
        testId="preview-unsupported"
        title="Unsupported preview"
        detail="This file type has no preview renderer."
      />
    );
  } else if (routesToFiles) {
    body = (
      <div
        role="status"
        data-testid="preview-routing-to-files"
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          padding: 12,
          fontSize: 12,
          color: "#8c8c8c",
        }}
      >
        <LoadingOutlined spin aria-hidden="true" />
        <span>Opening this folder in the Files tab…</span>
      </div>
    );
  } else if (textEnabled) {
    const lines = textSource.lines;
    if (failure && lines.length === 0) {
      body = <FailurePanel failure={failure} onRetry={retry} />;
    } else if (initialTextLoading && lines.length === 0) {
      body = <LoadingIndicator label="Loading file…" />;
    } else if (
      lines.length === 0 &&
      textSource.loaded &&
      !failure &&
      textSource.eof
    ) {
      body = (
        <EmptyMessage
          testId="preview-empty"
          title="This file is empty"
          detail="The file has no text lines."
        />
      );
    } else if (textSource.loaded || lines.length > 0) {
      body = (
        <div data-testid="preview-text-content">
          {lines.length > 0 && renderer === "markdown" && (
            <MarkdownPreview text={lines.join("\n")} />
          )}
          {lines.length > 0 && renderer === "code" && (
            <CodePreview
              source={lines.join("\n")}
              lines={lines}
              language={codeInfo?.language ?? "text"}
              revealLine={revealLine}
              wrap={wrap}
            />
          )}
          {lines.length > 0 && renderer === "text" && (
            <TextPreview lines={lines} revealLine={revealLine} wrap={wrap} />
          )}
          {failure && lines.length > 0 && (
            <FailurePanel failure={failure} onRetry={retry} inline />
          )}
          {textSource.loading && lines.length > 0 && (
            <LoadingIndicator label="Loading more…" />
          )}
          {!textSource.eof && !failure && textSource.loaded && (
            <div style={{ padding: "4px 12px 12px" }}>
              <Button
                size="small"
                data-testid="preview-load-more"
                loading={textSource.loading}
                disabled={textSource.loading}
                onClick={textSource.loadMore}
              >
                Load more
              </Button>
            </div>
          )}
        </div>
      );
    }
  } else if (bytesEnabled) {
    if (failure && !bytesSource.url) {
      body = <FailurePanel failure={failure} onRetry={retry} />;
    } else if (initialBytesLoading && !bytesSource.url) {
      body = (
        <LoadingIndicator
          label={renderer === "pdf" ? "Loading PDF…" : "Loading image…"}
        />
      );
    } else if (bytesSource.url && renderer === "image") {
      body = (
        <ImagePreview
          url={bytesSource.url}
          alt={basename(path) || "Image"}
          zoom={zoom}
        />
      );
    } else if (bytesSource.url && renderer === "pdf") {
      body = (
        <PdfPreview
          url={bytesSource.url}
          title={basename(path) || "PDF"}
          zoom={zoom}
        />
      );
    }
  }

  const directory = path.includes("/")
    ? path.slice(0, path.lastIndexOf("/") + 1)
    : "";
  const base = basename(path) || (path ? path : "Preview");

  return (
    <div
      data-testid="workspace-preview"
      style={{
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        height: "100%",
      }}
    >
      <style>{REVEAL_STYLE}</style>
      <div
        data-testid="preview-header"
        style={{
          display: "flex",
          flexDirection: "column",
          gap: 4,
          padding: "4px 8px",
          borderBottom: "1px solid #f0f0f0",
          flexShrink: 0,
        }}
      >
        <div
          data-testid="preview-path"
          title={path || "Preview"}
          style={{
            display: "flex",
            alignItems: "baseline",
            minWidth: 0,
            fontSize: 12,
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {directory && (
            <span style={{ color: "#8c8c8c" }}>{directory}</span>
          )}
          <span style={{ fontWeight: 600 }}>{base}</span>
        </div>
        <div
          data-testid="preview-toolbar"
          style={{
            display: "flex",
            alignItems: "center",
            flexWrap: "wrap",
            gap: 4,
          }}
        >
          {options.length > 1 && renderer && (
            <select
              aria-label="Renderer"
              data-testid="preview-renderer-picker"
              value={renderer}
              onChange={(event) => handleRendererChange(event.target.value)}
              style={{
                fontSize: 12,
                padding: "2px 4px",
                border: "1px solid #d9d9d9",
                borderRadius: 4,
                background: "#fff",
              }}
            >
              {options.map((option) => (
                <option key={option} value={option}>
                  {rendererLabel(option)}
                </option>
              ))}
            </select>
          )}
          {renderer === "code" && codeInfo && (
            <span
              data-testid="preview-language"
              style={{ fontSize: 11, color: "#8c8c8c" }}
            >
              {codeInfo.label}
            </span>
          )}
          {(renderer === "code" || renderer === "text") && (
            <Button
              size="small"
              type={wrap ? "primary" : "text"}
              aria-label="Wrap lines"
              aria-pressed={wrap}
              data-testid="preview-wrap-toggle"
              onClick={() =>
                tabRef.current.setState({ wrap: !wrap })
              }
            >
              Wrap
            </Button>
          )}
          {(renderer === "image" || renderer === "pdf") && (
            <ZoomControl value={zoom} onChange={setZoom} />
          )}
          {renderer === "code" && (
            <Button
              size="small"
              type="text"
              icon={<CopyOutlined />}
              aria-label="Copy source"
              data-testid="preview-copy-code"
              disabled={textSource.lines.length === 0}
              onClick={copySource}
            />
          )}
          <Button
            size="small"
            type="text"
            icon={<ReloadOutlined />}
            aria-label="Reload file"
            data-testid="preview-reload"
            onClick={handleReload}
          />
        </div>
      </div>
      <div
        ref={scrollRef}
        data-testid="preview-scroll"
        onScroll={handleScroll}
        style={{
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          display: "flex",
          flexDirection: "column",
        }}
      >
        {body}
      </div>
    </div>
  );
}

export default PreviewTab;
