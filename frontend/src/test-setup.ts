// =============================================================================
// Vitest Setup — runs before every test file
// =============================================================================
// 1. Import jest-dom matchers (toBeInTheDocument, toHaveTextContent, etc.)
// 2. Polyfill matchMedia (Ant Design uses it for responsive breakpoints)
// 3. Cancel timers a test file leaves behind before the jsdom globals are
//    removed (Issue #725)
// =============================================================================

import { afterAll, afterEach, vi } from "vitest";
import { cleanup } from "@testing-library/react";

import "@testing-library/jest-dom/vitest";

// -----------------------------------------------------------------------------
// Timer leak guard (Issue #725)
// -----------------------------------------------------------------------------
// Vitest tears the jsdom environment down as soon as a file's hooks finish: it
// closes the window and deletes `window` / `document` from the global scope.
// Callbacks that outlive that boundary then run with no `window` at all.
//
// React is a reliable source of such callbacks: its scheduler hands work to
// Node's `setImmediate`, and jsdom's `requestAnimationFrame` polyfill drives
// pending frames from its own Node `setInterval(1000 / 60)` while components
// (antd, rc-util, …) keep requesting frames. A timer that fires between the
// last hook and teardown therefore schedules React work whose immediate runs
// after the globals are gone, and React throws
//
//     ReferenceError: window is not defined
//     at performWorkOnRootViaSchedulerTask (react-dom-client.development.js)
//     at Immediate.performWorkUntilDeadline (scheduler.development.js)
//
// from `schedulerEvent = window.event`. Every assertion in the file passed,
// but Vitest records an unhandled error and exits 1 — intermittently, and
// against a different test file on every run.
//
// Yielding to the event loop cannot make that deterministic (the jsdom frame
// interval keeps firing every ~16 ms until teardown), so instead each file's
// timers are tracked and whatever is still pending is cancelled at the end of
// the file, while the jsdom globals are still alive.
type TimerGlobals = {
  setTimeout: (
    handler: (...args: unknown[]) => void,
    ms?: number,
    ...args: unknown[]
  ) => unknown;
  clearTimeout: (handle: unknown) => void;
  setInterval: (
    handler: (...args: unknown[]) => void,
    ms?: number,
    ...args: unknown[]
  ) => unknown;
  clearInterval: (handle: unknown) => void;
  setImmediate?: (
    callback: (...args: unknown[]) => void,
    ...args: unknown[]
  ) => unknown;
  clearImmediate?: (handle: unknown) => void;
};

const timerGlobals = globalThis as unknown as TimerGlobals;
const pendingTimers = new Map<unknown, () => void>();

const realSetTimeout = timerGlobals.setTimeout;
const realClearTimeout = timerGlobals.clearTimeout;
const realSetInterval = timerGlobals.setInterval;
const realClearInterval = timerGlobals.clearInterval;
const realSetImmediate = timerGlobals.setImmediate;
const realClearImmediate = timerGlobals.clearImmediate;

timerGlobals.setTimeout = (handler, ms, ...args) => {
  let handle: unknown;
  handle = realSetTimeout(() => {
    pendingTimers.delete(handle);
    handler(...args);
  }, ms);
  pendingTimers.set(handle, () => realClearTimeout(handle));
  return handle;
};

timerGlobals.setInterval = (handler, ms, ...args) => {
  const handle = realSetInterval(handler, ms, ...args);
  pendingTimers.set(handle, () => realClearInterval(handle));
  return handle;
};

// `setImmediate` exists in Node but not in the DOM typings the app compiles
// against, hence the optional access above.
if (realSetImmediate && realClearImmediate) {
  timerGlobals.setImmediate = (callback, ...args) => {
    let handle: unknown;
    handle = realSetImmediate(() => {
      pendingTimers.delete(handle);
      callback(...args);
    });
    pendingTimers.set(handle, () => realClearImmediate(handle));
    return handle;
  };
}

/** Cancel every timer this test file still has queued. */
function cancelPendingTimers(): void {
  for (const clear of pendingTimers.values()) {
    clear();
  }
  pendingTimers.clear();
}

// Ant Design uses window.matchMedia for responsive breakpoints.
// jsdom does not implement it, so we provide a minimal stub.
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: (query: string): MediaQueryList => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }),
});

// antd 6 measures components through @rc-component/resize-observer, which
// jsdom does not implement. Without a stub every component that observes its
// size throws "ResizeObserver is not defined" during mount.
if (typeof globalThis.ResizeObserver === "undefined") {
  class ResizeObserverStub {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
  }
  Object.defineProperty(globalThis, "ResizeObserver", {
    writable: true,
    configurable: true,
    value: ResizeObserverStub,
  });
}

// Same story for IntersectionObserver (virtualised lists / lazy panes).
if (typeof globalThis.IntersectionObserver === "undefined") {
  class IntersectionObserverStub {
    observe(): void {}
    unobserve(): void {}
    disconnect(): void {}
    takeRecords(): [] {
      return [];
    }
    readonly root = null;
    readonly rootMargin = "";
    readonly thresholds: readonly number[] = [];
  }
  Object.defineProperty(globalThis, "IntersectionObserver", {
    writable: true,
    configurable: true,
    value: IntersectionObserverStub,
  });
}

// This environment does not expose a working localStorage (Node's
// experimental implementation shadows jsdom's unless --localstorage-file is
// passed).  Storage-backed UI — e.g. remembered folder collapse state
// (Issue #526) — needs a real one to be testable.
if (typeof globalThis.localStorage === "undefined") {
  const store = new Map<string, string>();
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => (store.has(key) ? store.get(key)! : null),
      setItem: (key: string, value: string) => {
        store.set(key, String(value));
      },
      removeItem: (key: string) => {
        store.delete(key);
      },
      clear: () => {
        store.clear();
      },
      key: (index: number) => Array.from(store.keys())[index] ?? null,
      get length() {
        return store.size;
      },
    },
  });
}

// -----------------------------------------------------------------------------
// Teardown boundary (Issue #725)
// -----------------------------------------------------------------------------
// Unmount, then flush pending work, then cancel whatever is left so the file
// cannot outlive its jsdom environment.
//
// The flush alternates between `setImmediate` and `setTimeout(0)`: React's
// scheduler runs in the loop's *check* phase while a timer resolves in the
// *timers* phase of the next iteration, so a round advances the loop once and
// picks up callbacks that re-queue themselves.
//
// The flush runs in `afterAll`, not `afterEach`: Vitest runs hooks stack-wise
// (LIFO), so a file's own trailing hooks — including RTL's auto-cleanup, which
// is registered later than this file's per-test hook — may still unmount and
// queue work after an afterEach flush has returned. `afterAll` is the last
// thing to run before the environment is torn down, and cancelling the
// remaining timers there is what makes the boundary deterministic: see the
// timer leak guard above for why flushing alone was not enough.
//
// `cleanup()` is called explicitly in afterEach rather than relying on RTL's
// auto-cleanup because hook order is LIFO and the auto hook may be registered
// earlier; the later RTL call is then a harmless no-op.
async function flushPendingWork(): Promise<void> {
  const scheduleImmediate = timerGlobals.setImmediate;
  for (let round = 0; round < 3; round++) {
    if (scheduleImmediate) {
      await new Promise<void>((resolve) => {
        scheduleImmediate(resolve as (...args: unknown[]) => void);
      });
    }
    await new Promise<void>((resolve) => setTimeout(resolve, 0));
  }
}

afterEach(() => {
  // Unmount here: whatever that queues is flushed by afterAll below.
  cleanup();

  // A file that left fake timers installed would starve the flush's timer.
  if (vi.isFakeTimers()) vi.useRealTimers();
});

afterAll(async () => {
  await flushPendingWork();

  // Nothing created by this file may run once the jsdom globals are gone.
  cancelPendingTimers();

  // Flushing can itself queue a trailing callback; one more round lets it run
  // while `window` still exists, then cancellation closes the file.
  await flushPendingWork();
  cancelPendingTimers();
});
