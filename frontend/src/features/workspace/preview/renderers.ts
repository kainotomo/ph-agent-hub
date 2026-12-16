// =============================================================================
// PH Agent Hub — Preview renderer selection (Issue #736)
// =============================================================================
// Selection is by suffix, case-insensitively.  The first option is the
// default; the others are the toolbar's alternatives.  Text-compatible
// sources always offer Plain text; binary images and PDF do not.  A suffix
// known to be binary with no renderer returns no options so the tab shows the
// unsupported state without issuing a read.
// =============================================================================

import type { PreviewRendererId } from "./types";

export interface CodeInfo {
  language: string;
  label: string;
}

const CODE_SUFFIXES: Record<string, CodeInfo> = {
  ts: { language: "typescript", label: "TypeScript" },
  tsx: { language: "tsx", label: "TSX" },
  js: { language: "javascript", label: "JavaScript" },
  mjs: { language: "javascript", label: "JavaScript" },
  cjs: { language: "javascript", label: "JavaScript" },
  jsx: { language: "jsx", label: "JSX" },
  py: { language: "python", label: "Python" },
  go: { language: "go", label: "Go" },
  json: { language: "json", label: "JSON" },
  yml: { language: "yaml", label: "YAML" },
  yaml: { language: "yaml", label: "YAML" },
  sql: { language: "sql", label: "SQL" },
  sh: { language: "bash", label: "Shell" },
  bash: { language: "bash", label: "Shell" },
  zsh: { language: "bash", label: "Shell" },
  css: { language: "css", label: "CSS" },
  html: { language: "markup", label: "HTML" },
  htm: { language: "markup", label: "HTML" },
  xml: { language: "markup", label: "XML" },
  toml: { language: "toml", label: "TOML" },
  ini: { language: "ini", label: "INI" },
  conf: { language: "ini", label: "Config" },
  c: { language: "c", label: "C" },
  h: { language: "c", label: "C" },
  cpp: { language: "cpp", label: "C++" },
  cc: { language: "cpp", label: "C++" },
  cxx: { language: "cpp", label: "C++" },
  hpp: { language: "cpp", label: "C++" },
  java: { language: "java", label: "Java" },
  rb: { language: "ruby", label: "Ruby" },
  rs: { language: "rust", label: "Rust" },
  php: { language: "php", label: "PHP" },
  kt: { language: "kotlin", label: "Kotlin" },
  kts: { language: "kotlin", label: "Kotlin" },
  scss: { language: "scss", label: "SCSS" },
  less: { language: "less", label: "Less" },
};

const IMAGE_SUFFIXES = new Set([
  "png",
  "jpg",
  "jpeg",
  "gif",
  "webp",
  "bmp",
  "ico",
  "svg",
]);

const MARKDOWN_SUFFIXES = new Set(["md", "markdown"]);

/**
 * Suffixes known to be binary with no registered renderer.  These must show
 * the unsupported state without issuing any read, stat or bytes request.
 */
const BINARY_SUFFIXES = new Set([
  "zip",
  "exe",
  "gz",
  "tar",
  "7z",
  "rar",
  "bin",
  "so",
  "dll",
  "dylib",
  "jar",
  "class",
  "o",
  "a",
  "pyc",
  "woff",
  "woff2",
  "eot",
  "ttf",
  "otf",
  "mp3",
  "mp4",
  "mov",
  "webm",
  "wav",
  "flac",
  "ogg",
  "m4a",
  "aac",
  "opus",
  "avi",
  "mkv",
  "doc",
  "docx",
  "xls",
  "xlsx",
  "ppt",
  "pptx",
  "odt",
  "ods",
  "odp",
  "sqlite",
  "db",
  "tgz",
  "bz2",
  "xz",
  "zst",
  "wasm",
  "whl",
  "egg",
  "dmg",
  "iso",
  "msi",
  "deb",
  "rpm",
  "psd",
  "heic",
  "tif",
  "tiff",
]);

const RENDERER_LABELS: Record<PreviewRendererId, string> = {
  markdown: "Markdown",
  code: "Code",
  text: "Plain text",
  image: "Image",
  pdf: "PDF",
};

export function basename(path: string): string {
  if (!path) return "";
  const cleaned = path.replace(/[\\/]+$/, "");
  if (!cleaned) return "";
  const parts = cleaned.split(/[\\/]/);
  return parts[parts.length - 1] || "";
}

/** Lower-cased suffix without the dot, `""` when there is none. */
export function extensionOf(path: string): string {
  const base = basename(path);
  const index = base.lastIndexOf(".");
  if (index <= 0 || index === base.length - 1) return "";
  return base.slice(index + 1).toLowerCase();
}

/** Renderer choices for a path, default first; empty means unsupported. */
export function rendererOptions(path: string): PreviewRendererId[] {
  if (!path) return [];
  const suffix = extensionOf(path);
  if (BINARY_SUFFIXES.has(suffix)) return [];
  if (IMAGE_SUFFIXES.has(suffix)) {
    return suffix === "svg" ? ["image", "text"] : ["image"];
  }
  if (suffix === "pdf") return ["pdf"];
  if (MARKDOWN_SUFFIXES.has(suffix)) return ["markdown", "text"];
  if (CODE_SUFFIXES[suffix]) return ["code", "text"];
  return ["text"];
}

/** True for a suffix the preview knows to be binary but cannot render. */
export function isUnsupportedBinary(path: string): boolean {
  return Boolean(path) && rendererOptions(path).length === 0;
}

export function rendererLabel(renderer: PreviewRendererId): string {
  return RENDERER_LABELS[renderer];
}

export function isTextRenderer(renderer: PreviewRendererId): boolean {
  return renderer === "markdown" || renderer === "code" || renderer === "text";
}

/** Whether a renderer draws source lines that a `file:line` can reveal. */
export function supportsLineReveal(renderer: PreviewRendererId): boolean {
  return renderer === "code" || renderer === "text";
}

export function codeInfoFor(path: string): CodeInfo | null {
  return CODE_SUFFIXES[extensionOf(path)] ?? null;
}

