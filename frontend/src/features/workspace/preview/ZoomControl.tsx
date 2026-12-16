// =============================================================================
// PH Agent Hub — Image / PDF zoom control (Issue #736)
// =============================================================================
// Fit width is the default; percent choices scale the image (intrinsic CSS
// pixel size) or the embedded native PDF viewer.  The choice lives with the
// preview tab body (not persisted across a page reload).
// =============================================================================

export type ZoomValue = "fit" | number;

export const ZOOM_OPTIONS: ZoomValue[] = ["fit", 50, 75, 100, 125, 150, 200];

interface ZoomControlProps {
  value: ZoomValue;
  onChange: (value: ZoomValue) => void;
}

export function ZoomControl({ value, onChange }: ZoomControlProps) {
  return (
    <select
      aria-label="Zoom"
      data-testid="preview-zoom"
      value={String(value)}
      onChange={(event) => {
        const raw = event.target.value;
        const next: ZoomValue = raw === "fit" ? "fit" : Number(raw);
        if (next === "fit" || Number.isFinite(next)) onChange(next);
      }}
      style={{
        fontSize: 12,
        padding: "2px 4px",
        border: "1px solid #d9d9d9",
        borderRadius: 4,
        background: "#fff",
      }}
    >
      {ZOOM_OPTIONS.map((option) => (
        <option key={String(option)} value={String(option)}>
          {option === "fit" ? "Fit width" : `${option}%`}
        </option>
      ))}
    </select>
  );
}
