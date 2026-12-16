// =============================================================================
// PH Agent Hub — Paged text source for the preview (Issue #736)
// =============================================================================
// The first read is page 1 through the #733 read endpoint; later pages append
// to the accumulated prefix.  Every restart increments a generation token, so
// a late answer from a retired request can never paint.  A newer `version` on
// a page past the first restarts from page 1 instead of mixing versions.
// =============================================================================

import { useCallback, useEffect, useRef, useState } from "react";
import { readSessionFile } from "../../../services/workspaces";
import { describePreviewFailure, type PreviewFailure } from "./failure";

export interface TextSourceState {
  lines: string[];
  eof: boolean;
  version: string | null;
  loading: boolean;
  loaded: boolean;
  error: PreviewFailure | null;
}

const EMPTY: TextSourceState = {
  lines: [],
  eof: false,
  version: null,
  loading: false,
  loaded: false,
  error: null,
};

export interface TextSource extends TextSourceState {
  /** Request the next page; a no-op at eof or while a page is in flight. */
  loadMore: () => void;
  /** Retry the failed read (fresh when nothing is drawn, next page otherwise). */
  retry: () => void;
  /** Re-read page 1 from scratch, retiring older requests. */
  reload: () => void;
}

export function useTextSource(
  sessionId: string,
  path: string,
  enabled: boolean,
): TextSource {
  const [state, setState] = useState<TextSourceState>(EMPTY);
  const stateRef = useRef<TextSourceState>(EMPTY);
  const generation = useRef(0);
  const mounted = useRef(true);
  const sessionRef = useRef(sessionId);
  const pathRef = useRef(path);
  const enabledRef = useRef(enabled);
  sessionRef.current = sessionId;
  pathRef.current = path;
  enabledRef.current = enabled;

  const publish = useCallback((next: TextSourceState) => {
    stateRef.current = next;
    if (mounted.current) setState(next);
  }, []);

  const begin = useCallback(() => {
    const token = (generation.current += 1);
    publish({
      lines: [],
      eof: false,
      version: null,
      loading: true,
      loaded: false,
      error: null,
    });
    readSessionFile(sessionRef.current, pathRef.current, 1)
      .then((page) => {
        if (!mounted.current || token !== generation.current) return;
        const lines = page.lines > 0 ? page.text.split("\n") : [];
        publish({
          lines,
          eof: page.eof,
          version: page.version,
          loading: false,
          loaded: true,
          error: null,
        });
      })
      .catch((error: unknown) => {
        if (!mounted.current || token !== generation.current) return;
        publish({
          lines: [],
          eof: false,
          version: null,
          loading: false,
          loaded: true,
          error: describePreviewFailure(error),
        });
      });
  }, [publish]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      generation.current += 1;
    };
  }, []);

  useEffect(() => {
    if (!enabled) {
      generation.current += 1;
      publish({ ...EMPTY });
      return;
    }
    begin();
    return () => {
      generation.current += 1;
    };
  }, [enabled, sessionId, path, begin, publish]);

  const loadMore = useCallback(() => {
    if (!enabledRef.current) return;
    const current = stateRef.current;
    if (current.loading || current.eof) return;
    if (!current.version) return;
    const token = generation.current;
    const offset = current.lines.length + 1;
    publish({ ...current, loading: true, error: null });
    readSessionFile(sessionRef.current, pathRef.current, offset)
      .then((page) => {
        if (!mounted.current || token !== generation.current) return;
        const latest = stateRef.current;
        if (page.version !== latest.version) {
          // The file changed under us: never mix two versions.
          begin();
          return;
        }
        const added = page.lines > 0 ? page.text.split("\n") : [];
        publish({
          lines: latest.lines.concat(added),
          eof: page.eof || added.length === 0,
          version: latest.version,
          loading: false,
          loaded: true,
          error: null,
        });
      })
      .catch((error: unknown) => {
        if (!mounted.current || token !== generation.current) return;
        const latest = stateRef.current;
        publish({
          ...latest,
          loading: false,
          loaded: true,
          error: describePreviewFailure(error),
        });
      });
  }, [begin, publish]);

  const retry = useCallback(() => {
    const current = stateRef.current;
    if (current.lines.length === 0) {
      begin();
      return;
    }
    publish({ ...current, error: null });
    loadMore();
  }, [begin, loadMore, publish]);

  const reload = useCallback(() => {
    begin();
  }, [begin]);

  return { ...state, loadMore, retry, reload };
}
