// =============================================================================
// Preview renderer selection tests (Issue #736)
// =============================================================================

import { describe, expect, it } from "vitest";
import {
  basename,
  codeInfoFor,
  extensionOf,
  isUnsupportedBinary,
  rendererOptions,
} from "./renderers";

describe("preview renderer selection", () => {
  it.each([
    ["README.md", ["markdown", "text"]],
    ["docs/Guide.MD", ["markdown", "text"]],
    ["CHANGELOG.markdown", ["markdown", "text"]],
    ["src/app.ts", ["code", "text"]],
    ["src/App.TSX", ["code", "text"]],
    ["src/main.PY", ["code", "text"]],
    ["config/values.Json", ["code", "text"]],
    ["deploy/stack.YML", ["code", "text"]],
    ["styles/site.scss", ["code", "text"]],
    ["logo.svg", ["image", "text"]],
    ["logo.SVG", ["image", "text"]],
    ["photo.png", ["image"]],
    ["photo.JPEG", ["image"]],
    ["anim.gif", ["image"]],
    ["icon.ico", ["image"]],
    ["paper.pdf", ["pdf"]],
    ["paper.PDF", ["pdf"]],
    ["notes.txt", ["text"]],
    ["Makefile", ["text"]],
    ["unknown.someweirdsuffix", ["text"]],
  ])("selects by suffix case-insensitively: %s", (path, expected) => {
    expect(rendererOptions(path)).toEqual(expected);
  });

  it.each([
    "archive.zip",
    "setup.EXE",
    "bundle.tar.gz",
    "lib.so",
    "favicon.woff2",
    "song.mp3",
    "clip.mp4",
    "report.docx",
    "sheet.xlsx",
    "slides.pptx",
    "data.sqlite",
  ])("treats %s as known binary with no renderer", (path) => {
    expect(rendererOptions(path)).toEqual([]);
    expect(isUnsupportedBinary(path)).toBe(true);
  });

  it("does not treat an empty path or a plain file as unsupported binary", () => {
    expect(rendererOptions("")).toEqual([]);
    expect(isUnsupportedBinary("")).toBe(false);
    expect(isUnsupportedBinary("notes.txt")).toBe(false);
  });

  it("maps code suffixes to a highlighter language and a label", () => {
    expect(codeInfoFor("src/app.ts")).toEqual({
      language: "typescript",
      label: "TypeScript",
    });
    expect(codeInfoFor("src/app.PY")).toEqual({
      language: "python",
      label: "Python",
    });
    expect(codeInfoFor("README.md")).toBeNull();
  });

  it("derives a basename and a lower-cased suffix", () => {
    expect(basename("src/features/App.TSX")).toBe("App.TSX");
    expect(basename("src/features/")).toBe("features");
    expect(basename("")).toBe("");
    expect(extensionOf("src/App.TSX")).toBe("tsx");
    expect(extensionOf("Makefile")).toBe("");
    expect(extensionOf(".env")).toBe("");
  });
});
