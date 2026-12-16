// =============================================================================
// PH Agent Hub — Workspace terminal lazy xterm loader (Issue #738)
// =============================================================================
// xterm.js + FitAddon are loaded only when a terminal view mounts; a dynamic
// import keeps them out of the entry chunk.  A failed import is not cached so
// Retry can try again (the reference implementation needed a page reload).
// =============================================================================

export interface LoadedXterm {
  xterm: typeof import("@xterm/xterm");
  fit: typeof import("@xterm/addon-fit");
}

let loaded: Promise<LoadedXterm> | null = null;

export function loadXterm(): Promise<LoadedXterm> {
  if (loaded) return loaded;
  loaded = Promise.all([
    import("@xterm/xterm"),
    import("@xterm/addon-fit"),
    // The stylesheet is part of the same lazy screen; a CSS load failure must
    // not make the screen unusable.
    import("@xterm/xterm/css/xterm.css").catch(() => undefined),
  ])
    .then(([xterm, fit]) => ({ xterm, fit }))
    .catch((error) => {
      loaded = null;
      throw error;
    });
  return loaded;
}

/** Test seam: allow a test to install a fresh loader (and re-attempt). */
export function resetXtermLoaderForTests(): void {
  loaded = null;
}
