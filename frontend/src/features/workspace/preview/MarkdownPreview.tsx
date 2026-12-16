// =============================================================================
// PH Agent Hub — Markdown preview (Issue #736)
// =============================================================================
// react-markdown + remark-gfm, with a leading YAML frontmatter block shown as
// a key/value list above the body.  Invalid YAML and non-mapping documents
// show the block verbatim; an unterminated block stays Markdown.  The parser
// is lazy-loaded only when a document actually has frontmatter.
// =============================================================================

import { useEffect, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  parseFrontmatterEntries,
  splitFrontmatter,
  type FrontmatterEntry,
  type YamlModule,
} from "./frontmatter";

interface FrontmatterBlockProps {
  source: string;
}

type FrontmatterState =
  | { status: "loading" }
  | { status: "ready"; entries: FrontmatterEntry[] }
  | { status: "invalid" };

function FrontmatterBlock({ source }: FrontmatterBlockProps) {
  const [state, setState] = useState<FrontmatterState>({ status: "loading" });

  useEffect(() => {
    let alive = true;
    setState({ status: "loading" });
    import("yaml")
      .then((YAML) => {
        if (!alive) return;
        const entries = parseFrontmatterEntries(source, YAML as YamlModule);
        setState(entries ? { status: "ready", entries } : { status: "invalid" });
      })
      .catch(() => {
        if (alive) setState({ status: "invalid" });
      });
    return () => {
      alive = false;
    };
  }, [source]);

  if (state.status === "ready") {
    if (state.entries.length === 0) return null;
    return (
      <dl
        data-testid="preview-frontmatter"
        style={{
          margin: "0 0 12px",
          padding: "8px 10px",
          border: "1px solid #f0f0f0",
          borderRadius: 6,
          background: "#fafafa",
          fontSize: 12,
          display: "grid",
          gridTemplateColumns: "auto 1fr",
          columnGap: 12,
          rowGap: 4,
        }}
      >
        {state.entries.map((entry, index) => (
          <div key={`${entry.key}:${index}`} style={{ display: "contents" }}>
            <dt
              style={{
                color: "#8c8c8c",
                fontWeight: 600,
                whiteSpace: "nowrap",
              }}
            >
              {entry.key}
            </dt>
            <dd style={{ margin: 0, whiteSpace: "pre-wrap" }}>
              {entry.value}
            </dd>
          </div>
        ))}
      </dl>
    );
  }

  if (state.status === "loading") {
    // Stand in with the verbatim block while the parser chunk loads.
    return (
      <pre
        data-testid="preview-frontmatter-loading"
        style={{
          margin: "0 0 12px",
          padding: "8px 10px",
          border: "1px solid #f0f0f0",
          borderRadius: 6,
          background: "#fafafa",
          fontSize: 12,
          whiteSpace: "pre-wrap",
        }}
      >
        {`---\n${source}\n---`}
      </pre>
    );
  }

  return (
    <pre
      data-testid="preview-frontmatter-raw"
      style={{
        margin: "0 0 12px",
        padding: "8px 10px",
        border: "1px solid #f0f0f0",
        borderRadius: 6,
        background: "#fafafa",
        fontSize: 12,
        whiteSpace: "pre-wrap",
      }}
    >
      {`---\n${source}\n---`}
    </pre>
  );
}

interface MarkdownPreviewProps {
  text: string;
}

export function MarkdownPreview({ text }: MarkdownPreviewProps) {
  const split = useMemo(() => splitFrontmatter(text), [text]);
  return (
    <div data-testid="preview-markdown" className="markdown-body" style={{ padding: "8px 12px" }}>
      {split && split.block.trim() !== "" && (
        <FrontmatterBlock source={split.block} />
      )}
      <ReactMarkdown remarkPlugins={[remarkGfm]}>
        {split ? split.body : text}
      </ReactMarkdown>
    </div>
  );
}
