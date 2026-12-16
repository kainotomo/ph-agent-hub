// =============================================================================
// PH Agent Hub — Workspace tab strip (Issue #732)
// =============================================================================
// A `tablist` of one chip per open tab: active chip highlighted, a close
// control per chip, roving focus with automatic activation (ArrowLeft /
// ArrowRight with wrap, Home / End).  The add control lives beside the
// tablist, not inside it, so the tablist contains only `role="tab"` elements.
// =============================================================================

import { useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { CloseOutlined } from "@ant-design/icons";
import { panelDomId, tabDomId } from "./layout";
import { getWorkspaceTabByKind } from "./registry";
import type { WorkspaceTabInstance } from "./types";

interface WorkspaceTabStripProps {
  tabs: readonly WorkspaceTabInstance[];
  activeTabId: string | null;
  onSelect: (id: string) => void;
  onClose: (id: string) => void;
  /**
   * Commit an inline rename (`null` clears the override and restores the
   * derived title).  Omit to make titles read-only.
   */
  onRename?: (id: string, title: string | null) => void;
}

export function WorkspaceTabStrip({
  tabs,
  activeTabId,
  onSelect,
  onClose,
  onRename,
}: WorkspaceTabStripProps) {
  const [editing, setEditing] = useState<{
    id: string;
    draft: string;
  } | null>(null);
  const editingRef = useRef<{ id: string; draft: string } | null>(null);
  const skipBlurFor = useRef<string | null>(null);

  const beginRename = (id: string, title: string) => {
    if (!onRename) return;
    skipBlurFor.current = null;
    const next = { id, draft: title };
    editingRef.current = next;
    setEditing(next);
  };

  const finishRename = (
    id: string,
    value: string,
    commit: boolean,
  ) => {
    const current = editingRef.current;
    if (!current || current.id !== id) return;
    editingRef.current = null;
    setEditing(null);
    if (!commit || !onRename) return;
    const trimmed = value.trim();
    onRename(id, trimmed ? trimmed : null);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (tabs.length === 0) return;
    const currentIndex = Math.max(
      0,
      tabs.findIndex((tab) => tab.id === activeTabId),
    );
    let nextIndex: number | null = null;
    switch (event.key) {
      case "ArrowRight":
        nextIndex = (currentIndex + 1) % tabs.length;
        break;
      case "ArrowLeft":
        nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
        break;
      case "Home":
        nextIndex = 0;
        break;
      case "End":
        nextIndex = tabs.length - 1;
        break;
      default:
        return;
    }
    event.preventDefault();
    const next = tabs[nextIndex];
    if (!next) return;
    onSelect(next.id);
    // The chip already exists in the DOM (only its props change), so focus
    // can move immediately.
    const element = document.getElementById(tabDomId(next.id));
    if (element) element.focus();
  };

  return (
    <div
      role="tablist"
      aria-label="Workspace tabs"
      aria-orientation="horizontal"
      data-testid="workspace-tablist"
      onKeyDown={handleKeyDown}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 2,
        flex: 1,
        minWidth: 0,
        overflowX: "auto",
      }}
    >
      {tabs.map((tab) => {
        const active = tab.id === activeTabId;
        const definition = getWorkspaceTabByKind(tab.kind);
        return (
          <div
            key={tab.id}
            role="tab"
            id={tabDomId(tab.id)}
            aria-selected={active}
            aria-controls={panelDomId(tab.id)}
            tabIndex={active ? 0 : -1}
            data-testid={`workspace-tab-${tab.kind}`}
            onClick={() => onSelect(tab.id)}
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 4,
              maxWidth: 160,
              padding: "2px 6px",
              borderRadius: 4,
              cursor: "pointer",
              fontSize: 12,
              border: active ? "1px solid #1677ff" : "1px solid #e8e8e8",
              background: active ? "#e6f4ff" : "#fff",
              color: active ? "#0958d9" : "inherit",
              flexShrink: 0,
            }}
          >
            {definition?.icon}
            {editing?.id === tab.id ? (
              <input
                type="text"
                data-testid="workspace-tab-rename-input"
                aria-label={`Rename ${tab.title}`}
                value={editing.draft}
                autoFocus
                onClick={(event) => event.stopPropagation()}
                onDoubleClick={(event) => event.stopPropagation()}
                onFocus={(event) => event.currentTarget.select()}
                onChange={(event) => {
                  const next = { id: tab.id, draft: event.target.value };
                  editingRef.current = next;
                  setEditing(next);
                }}
                onKeyDown={(event) => {
                  // Never let typing/arrow keys reach the tablist's roving
                  // keyboard navigation.
                  event.stopPropagation();
                  if (event.key === "Enter") {
                    event.preventDefault();
                    finishRename(tab.id, event.currentTarget.value, true);
                  } else if (event.key === "Escape") {
                    event.preventDefault();
                    skipBlurFor.current = tab.id;
                    finishRename(tab.id, event.currentTarget.value, false);
                  }
                }}
                onBlur={(event) => {
                  if (skipBlurFor.current === tab.id) {
                    skipBlurFor.current = null;
                    return;
                  }
                  finishRename(tab.id, event.currentTarget.value, true);
                }}
                style={{
                  width: 90,
                  minWidth: 0,
                  padding: "0 2px",
                  border: "1px solid #1677ff",
                  borderRadius: 2,
                  outline: "none",
                  background: "#fff",
                  color: "inherit",
                  font: "inherit",
                  fontSize: 12,
                }}
              />
            ) : (
              <span
                data-testid={`workspace-tab-title-${tab.kind}`}
                style={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
                title={tab.title}
                onClick={(event) => {
                  // A single click still selects the chip, but the second
                  // click of a double-click must not re-select/focus the
                  // chip while its title is being renamed.
                  if (event.detail > 1) event.stopPropagation();
                }}
                onDoubleClick={(event) => {
                  if (!onRename) return;
                  event.stopPropagation();
                  event.preventDefault();
                  beginRename(tab.id, tab.title);
                }}
              >
                {tab.title}
              </span>
            )}
            <button
              type="button"
              aria-label={`Close ${tab.title}`}
              data-testid={`workspace-tab-close-${tab.kind}`}
              onClick={(event) => {
                event.stopPropagation();
                onClose(tab.id);
              }}
              style={{
                border: "none",
                background: "transparent",
                padding: 0,
                lineHeight: 1,
                cursor: "pointer",
                display: "inline-flex",
                color: "inherit",
                opacity: 0.7,
              }}
            >
              <CloseOutlined style={{ fontSize: 10 }} />
            </button>
          </div>
        );
      })}
    </div>
  );
}

export default WorkspaceTabStrip;
