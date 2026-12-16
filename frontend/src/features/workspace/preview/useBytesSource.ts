// =============================================================================
// PH Agent Hub — Complete-bytes source for the preview (Issue #736)
// =============================================================================
// Images and PDF read the complete file through the #733 bytes endpoint under
// the server's cap (an oversized answer is `too_large`, never a partial
// file).  Every created Blob URL is revoked on reload, mode change and
// unmount; older in-flight answers are retired by the generation token.
// =============================================================================

import { useCallback, useEffect, useRef, useState } from "react";
import { readSessionFileBytes } from "../../../services/workspaces";
import { describePreviewFailure, type PreviewFailure } from "./failure";

export interface BytesSourceState {
  /** Blob URL of the complete bytes, `null` until they arrive. */
  url: string | null;
  loading: boolean;
  loaded: boolean;
  error: PreviewFailure | null;
}

const EMPTY: BytesSourceState = {
  url: null,
  loading: false,
  loaded: false,
  error: null,
};

export interface BytesSource extends BytesSourceState {
  retry: () => void;
  reload: () => void;
}

function unreachable(): PreviewFailure {
  return {
    code: null,
    message: "This browser cannot display the file bytes.",
    connection: false,
    detail: null,
    retryable: true,
    directory: false,
  };
}

export function useBytesSource(
  sessionId: string,
  path: string,
  enabled: boolean,
): BytesSource {
  const [state, setState] = useState<BytesSourceState>(EMPTY);
  const stateRef = useRef<BytesSourceState>(EMPTY);
  const urlRef = useRef<string | null>(null);
  const generation = useRef(0);
  const mounted = useRef(true);
  const sessionRef = useRef(sessionId);
  const pathRef = useRef(path);
  sessionRef.current = sessionId;
  pathRef.current = path;

  const publish = useCallback((next: BytesSourceState) => {
    stateRef.current = next;
    if (mounted.current) setState(next);
  }, []);

  const revoke = useCallback(() => {
    const old = urlRef.current;
    if (!old) return;
    urlRef.current = null;
    try {
      URL.revokeObjectURL(old);
    } catch {
      // A revoked/unknown URL cannot be revoked again; nothing to do.
    }
  }, []);

  const begin = useCallback(() => {
    const token = (generation.current += 1);
    revoke();
    publish({ url: null, loading: true, loaded: false, error: null });
    readSessionFileBytes(sessionRef.current, pathRef.current)
      .then((blob) => {
        if (!mounted.current || token !== generation.current) return;
        if (typeof URL.createObjectURL !== "function") {
          publish({
            url: null,
            loading: false,
            loaded: true,
            error: unreachable(),
          });
          return;
        }
        const url = URL.createObjectURL(blob);
        urlRef.current = url;
        publish({ url, loading: false, loaded: true, error: null });
      })
      .catch((error: unknown) => {
        if (!mounted.current || token !== generation.current) return;
        publish({
          url: null,
          loading: false,
          loaded: true,
          error: describePreviewFailure(error),
        });
      });
  }, [publish, revoke]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      generation.current += 1;
      revoke();
    };
  }, [revoke]);

  useEffect(() => {
    if (!enabled) {
      generation.current += 1;
      revoke();
      publish({ ...EMPTY });
      return;
    }
    begin();
    return () => {
      generation.current += 1;
    };
  }, [enabled, sessionId, path, begin, publish, revoke]);

  const retry = useCallback(() => {
    begin();
  }, [begin]);

  const reload = useCallback(() => {
    begin();
  }, [begin]);

  return { ...state, retry, reload };
}
