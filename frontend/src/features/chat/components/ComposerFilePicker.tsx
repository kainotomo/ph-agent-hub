// =============================================================================
// PH Agent Hub — composer file picker (Issue #754)
// =============================================================================
// The popover the `@` mention list draws above the message box.  Presentational
// only: `useWorkspaceMentions` owns the request, the active row and what
// picking does.  The listbox id is exported so the textarea can point
// `aria-controls` / `aria-activedescendant` at it.
// =============================================================================

import { FileOutlined, FolderOutlined } from "@ant-design/icons";
import type { MentionItem } from "./composerMentions";

export const COMPOSER_FILE_PICKER_ID = "composer-file-picker";

export function composerFileOptionId(index: number): string {
  return `composer-file-option-${index}`;
}

interface ComposerFilePickerProps {
  items: readonly MentionItem[];
  activeIndex: number;
  loading: boolean;
  error: string | null;
  note: string | null;
  emptyLabel: string;
  onPick: (item: MentionItem) => void;
  onHover: (index: number) => void;
}

export function ComposerFilePicker({
  items,
  activeIndex,
  loading,
  error,
  note,
  emptyLabel,
  onPick,
  onHover,
}: ComposerFilePickerProps) {
  const active =
    activeIndex >= 0 && activeIndex < items.length ? activeIndex : -1;

  let status: string | null = null;
  if (note) status = note;
  else if (loading) status = "Searching…";
  else if (items.length === 0 && !error) status = emptyLabel;

  return (
    <div
      id={COMPOSER_FILE_PICKER_ID}
      role="listbox"
      aria-label="Workspace files"
      data-testid="composer-file-picker"
      style={{
        position: "absolute",
        left: 0,
        right: 0,
        bottom: "calc(100% + 4px)",
        maxHeight: 260,
        overflowY: "auto",
        background: "#fff",
        border: "1px solid #d9d9d9",
        borderRadius: 6,
        boxShadow: "0 6px 16px rgba(0, 0, 0, 0.12)",
        zIndex: 20,
        padding: 4,
      }}
    >
      {error ? (
        <div
          role="alert"
          data-testid="composer-file-picker-error"
          style={{
            padding: "4px 8px",
            fontSize: 12,
            color: "#a8071a",
          }}
        >
          {error}
        </div>
      ) : null}
      {items.map((item, index) => (
        <div
          key={`${item.type}:${item.path}`}
          id={composerFileOptionId(index)}
          role="option"
          aria-selected={index === active}
          data-testid={`composer-file-option-${index}`}
          data-path={item.path}
          data-type={item.type}
          onMouseEnter={() => onHover(index)}
          // Keep the caret (and the trigger) in the textarea while clicking.
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => onPick(item)}
          style={{
            display: "flex",
            alignItems: "center",
            gap: 4,
            height: 28,
            padding: "0 8px",
            fontSize: 12,
            borderRadius: 4,
            cursor: "pointer",
            whiteSpace: "nowrap",
            background: index === active ? "#e6f4ff" : "transparent",
          }}
        >
          {item.type === "directory" ? <FolderOutlined /> : <FileOutlined />}
          <span
            title={item.path}
            style={{ overflow: "hidden", textOverflow: "ellipsis" }}
          >
            {item.path}
            {item.type === "directory" ? "/" : ""}
          </span>
        </div>
      ))}
      {status ? (
        <div
          role="note"
          data-testid="composer-file-picker-status"
          style={{ padding: "4px 8px", fontSize: 11, color: "#8c8c8c" }}
        >
          {status}
        </div>
      ) : null}
    </div>
  );
}
