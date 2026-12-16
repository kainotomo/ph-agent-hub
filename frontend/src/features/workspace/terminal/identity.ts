// =============================================================================
// PH Agent Hub — Workspace terminal identity (Issue #738)
// =============================================================================
// Every terminal tab carries a UUID minted in the browser before allocation
// (#737 accepts a client-chosen id with `create=1`).  That is what lets a
// reloaded page reattach to the same process (or discover it is gone) without
// allocating a replacement.
//
// The "fresh" set distinguishes an id this page intends to allocate from an id
// restored from the persisted rail layout: only the former may be sent with
// `create=1`, so a restored-but-missing terminal is reported unavailable and
// is never silently recreated.
// =============================================================================

const freshIds = new Set<string>();

/** A UUID v4; `crypto.randomUUID` with a random-bytes/Math.random fallback. */
export function newTerminalId(): string {
  let id = "";
  try {
    if (
      typeof crypto !== "undefined" &&
      typeof crypto.randomUUID === "function"
    ) {
      id = crypto.randomUUID();
    }
  } catch {
    id = "";
  }
  if (!id) {
    const bytes = new Uint8Array(16);
    let filled = false;
    try {
      if (
        typeof crypto !== "undefined" &&
        typeof crypto.getRandomValues === "function"
      ) {
        crypto.getRandomValues(bytes);
        filled = true;
      }
    } catch {
      filled = false;
    }
    if (!filled) {
      for (let i = 0; i < bytes.length; i++) {
        bytes[i] = Math.floor(Math.random() * 256);
      }
    }
    // RFC 4122 version 4 / variant 1.
    bytes[6] = (bytes[6]! & 0x0f) | 0x40;
    bytes[8] = (bytes[8]! & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
    id = `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex
      .slice(6, 8)
      .join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10, 16).join("")}`;
  }
  if (id) freshIds.add(id.toLowerCase());
  return id;
}

/** True when this id was minted in this page and may be allocated. */
export function isFreshTerminalId(id: string): boolean {
  return freshIds.has(id.toLowerCase());
}

/** Test seam: forget which ids this page minted. */
export function resetTerminalIdentityForTests(): void {
  freshIds.clear();
}
