// =============================================================================
// PH Agent Hub — Image preview (Issue #736)
// =============================================================================
// The complete bytes are shown through a Blob URL in an `<img>`.  SVG uses
// the same `<img>` element, never innerHTML/object/iframe, so SVG scripts can
// never execute or reach the application DOM.  Fit width is the default; a
// percent zoom uses the image's intrinsic CSS-pixel size, and a left-drag
// pans when the scaled image overflows the viewport.
// =============================================================================

import { useEffect, useRef, useState } from "react";
import type { CSSProperties, PointerEvent as ReactPointerEvent } from "react";
import type { ZoomValue } from "./ZoomControl";

interface ImagePreviewProps {
  url: string;
  alt: string;
  zoom: ZoomValue;
}

interface NaturalSize {
  width: number;
  height: number;
}

export function ImagePreview({ url, alt, zoom }: ImagePreviewProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const [natural, setNatural] = useState<NaturalSize | null>(null);
  const [panning, setPanning] = useState(false);

  useEffect(() => {
    // A new Blob URL is a new image: forget the previous intrinsic size.
    setNatural(null);
  }, [url]);

  useEffect(
    () => () => {
      setPanning(false);
    },
    [],
  );

  let imageStyle: CSSProperties;
  if (zoom === "fit") {
    imageStyle = {
      display: "block",
      maxWidth: "100%",
      height: "auto",
      width: "auto",
      margin: "0 auto",
    };
  } else if (natural) {
    imageStyle = {
      display: "block",
      width: Math.round((natural.width * zoom) / 100),
      maxWidth: "none",
      height: "auto",
      margin: "0 auto",
    };
  } else {
    imageStyle = {
      display: "block",
      width: `${zoom}%`,
      maxWidth: "none",
      height: "auto",
      margin: "0 auto",
    };
  }

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    const element = scrollRef.current;
    if (!element) return;
    if (
      element.scrollWidth <= element.clientWidth &&
      element.scrollHeight <= element.clientHeight
    ) {
      return;
    }
    event.preventDefault();
    const start = {
      x: event.clientX,
      y: event.clientY,
      left: element.scrollLeft,
      top: element.scrollTop,
    };
    setPanning(true);
    const handleMove = (moveEvent: PointerEvent) => {
      element.scrollLeft = start.left - (moveEvent.clientX - start.x);
      element.scrollTop = start.top - (moveEvent.clientY - start.y);
    };
    const handleUp = () => {
      setPanning(false);
      document.removeEventListener("pointermove", handleMove);
      document.removeEventListener("pointerup", handleUp);
      document.removeEventListener("pointercancel", handleUp);
    };
    document.addEventListener("pointermove", handleMove);
    document.addEventListener("pointerup", handleUp);
    document.addEventListener("pointercancel", handleUp);
  };

  return (
    <div
      ref={scrollRef}
      data-testid="preview-image-scroll"
      onPointerDown={handlePointerDown}
      style={{
        flex: 1,
        minHeight: 0,
        overflow: "auto",
        cursor: panning ? "grabbing" : undefined,
        padding: 12,
      }}
    >
      <img
        data-testid="preview-image"
        src={url}
        alt={alt}
        draggable={false}
        onLoad={(event) => {
          const image = event.currentTarget;
          if (image.naturalWidth > 0 && image.naturalHeight > 0) {
            setNatural({
              width: image.naturalWidth,
              height: image.naturalHeight,
            });
          }
        }}
        style={imageStyle}
      />
    </div>
  );
}
