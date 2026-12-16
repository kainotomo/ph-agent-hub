// =============================================================================
// PH Agent Hub — PDF preview (Issue #736)
// =============================================================================
// PDF uses the browser's own PDF viewer in an iframe over a Blob URL from the
// #733 bytes endpoint (the bytes are fetched completely under the server's
// cap).  That gives paged, selectable text and the browser's zoom for free,
// with no pdfjs-dist package in the app bundle; the toolbar's zoom control
// scales the embedded viewer.  A lazy pdfjs-dist renderer was considered and
// deliberately not added for this issue (see CHANGELOG).
// =============================================================================

import type { CSSProperties } from "react";
import type { ZoomValue } from "./ZoomControl";

interface PdfPreviewProps {
  url: string;
  title: string;
  zoom: ZoomValue;
}

export function PdfPreview({ url, title, zoom }: PdfPreviewProps) {
  const frameStyle: CSSProperties = {
    display: "block",
    width: "100%",
    height: "100%",
    minHeight: 480,
    border: "none",
    background: "#f5f5f5",
  };
  if (zoom !== "fit") {
    // CSS `zoom` scales the embedded viewer (pages and its own controls);
    // the surrounding scroll container handles the overflow.
    (frameStyle as CSSProperties & { zoom: number }).zoom = zoom / 100;
  }
  return (
    <div
      data-testid="preview-pdf"
      style={{
        flex: 1,
        minHeight: 0,
        overflow: "auto",
        display: "flex",
      }}
    >
      <iframe
        data-testid="preview-pdf-frame"
        title={title || "PDF"}
        src={url}
        style={frameStyle}
      />
    </div>
  );
}
