// =============================================================================
// PH Agent Hub — server timestamp parsing tests (Issue #793)
// =============================================================================

import { describe, expect, it } from "vitest";

import { parseServerDate } from "./datetime";

describe("parseServerDate", () => {
  it("treats a Z-suffixed string as UTC", () => {
    expect(parseServerDate("2026-12-21T05:30:35Z").toISOString()).toBe(
      "2026-12-21T05:30:35.000Z",
    );
  });

  it("treats an offset-less string as UTC, not local time", () => {
    expect(parseServerDate("2026-12-21T05:30:35").toISOString()).toBe(
      "2026-12-21T05:30:35.000Z",
    );
  });

  it("keeps an explicit numeric offset", () => {
    expect(parseServerDate("2026-12-21T07:30:35+02:00").toISOString()).toBe(
      "2026-12-21T05:30:35.000Z",
    );
  });

  it("returns an invalid date for an empty string", () => {
    expect(Number.isNaN(parseServerDate("").getTime())).toBe(true);
  });
});
