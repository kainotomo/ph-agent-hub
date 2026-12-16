// =============================================================================
// PH Agent Hub — Workspace search rules panel (Issue #735)
// =============================================================================
// Floats under the search field.  The parent owns the draft rule list so that
// closing the panel — through its close button, Escape, focus leaving it or a
// press outside — saves the edits exactly once, including a click on the
// settings control that opened it.  The respect-ignore choice is saved as soon
// as it changes, like the hidden-entries control in the search field.  A rule
// the client refuses, or a backend `invalid_exclude_rule`, is named below the
// add field.
// =============================================================================

import { useEffect, useId, useRef, useState } from "react";
import type {
  FocusEvent as ReactFocusEvent,
  KeyboardEvent as ReactKeyboardEvent,
  RefObject,
} from "react";
import { Button } from "antd";
import { PlusOutlined } from "@ant-design/icons";
import {
  addRule,
  defaultRules,
  isDefaultRules,
  removeRule,
  ruleInvalidMessage,
  setRuleEnabled,
  type ExclusionRule,
  type RuleInvalidReason,
} from "./searchRules";

export type RulesCloseFocus = "input" | "trigger" | null;

interface SearchRulesPanelProps {
  /** The draft rules (newest first). */
  rules: readonly ExclusionRule[];
  respectGitignore: boolean;
  /** A backend `invalid_exclude_rule` detail, if the last search refused one. */
  backendError?: string | null;
  /** The control that opened the panel; focus moving to it does not close it. */
  triggerRef: RefObject<HTMLElement | null>;
  onChange: (rules: readonly ExclusionRule[]) => void;
  onRespectGitignore: (value: boolean) => void;
  onRequestClose: (refocus: RulesCloseFocus) => void;
}

export function SearchRulesPanel({
  rules,
  respectGitignore,
  backendError,
  triggerRef,
  onChange,
  onRespectGitignore,
  onRequestClose,
}: SearchRulesPanelProps) {
  const [text, setText] = useState("");
  const [invalid, setInvalid] = useState<RuleInvalidReason | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);
  const addRef = useRef<HTMLInputElement | null>(null);
  const titleId = useId();
  const errorId = useId();

  const requestClose = (refocus: RulesCloseFocus) => {
    onRequestClose(refocus);
  };

  // A press outside the panel (and outside its trigger) saves and closes it.
  useEffect(() => {
    const onPointerDown = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (panelRef.current?.contains(target)) return;
      if (triggerRef.current?.contains(target)) return;
      onRequestClose(null);
    };
    document.addEventListener("mousedown", onPointerDown, true);
    document.addEventListener("touchstart", onPointerDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown, true);
      document.removeEventListener("touchstart", onPointerDown, true);
    };
  }, [onRequestClose, triggerRef]);

  const keepFocus = () => {
    addRef.current?.focus();
  };

  const submitRule = () => {
    const added = addRule(rules, text);
    if (added.kind === "invalid") {
      setInvalid(added.reason);
      return;
    }
    onChange(added.rules);
    setText("");
    setInvalid(null);
  };

  const handleBlur = (event: ReactFocusEvent<HTMLElement>) => {
    const next = event.relatedTarget;
    if (
      next instanceof Node &&
      (event.currentTarget.contains(next) ||
        triggerRef.current?.contains(next))
    ) {
      return;
    }
    // Focus left the panel: save and close.  (`relatedTarget` is null when
    // focus moved to a non-focusable target or out of the document.)
    requestClose(null);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (
      event.key !== "Escape" ||
      event.nativeEvent.isComposing ||
      event.defaultPrevented
    ) {
      return;
    }
    // Keep Escape from the search field and the rail's collapse handler.
    event.preventDefault();
    event.stopPropagation();
    requestClose("input");
  };

  const message =
    invalid !== null
      ? ruleInvalidMessage(invalid)
      : backendError?.trim()
        ? backendError.trim()
        : null;

  return (
    <section
      ref={panelRef}
      role="dialog"
      aria-labelledby={titleId}
      tabIndex={-1}
      data-testid="workspace-files-search-rules-panel"
      onKeyDown={handleKeyDown}
      onBlur={handleBlur}
      style={{
        position: "absolute",
        top: "100%",
        left: 0,
        right: 0,
        zIndex: 30,
        display: "flex",
        flexDirection: "column",
        gap: 6,
        padding: "8px 10px",
        background: "#fff",
        border: "1px solid #f0f0f0",
        borderRadius: 6,
        boxShadow: "0 6px 16px rgba(0,0,0,0.12)",
        fontSize: 12,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
        <span id={titleId} style={{ fontWeight: 600, flex: 1, minWidth: 0 }}>
          Excluded files and directories
        </span>
        {!isDefaultRules(rules) && (
          <Button
            type="text"
            size="small"
            aria-label="Restore default list"
            data-testid="workspace-files-search-restore-rules"
            onClick={() => {
              keepFocus();
              onChange(defaultRules());
            }}
          >
            Restore defaults
          </Button>
        )}
        <Button
          type="text"
          size="small"
          aria-label="Close search settings"
          data-testid="workspace-files-search-settings-close"
          onClick={() => requestClose("trigger")}
        >
          Close
        </Button>
      </div>
      <div style={{ color: "#8c8c8c" }}>
        Only affects search results, not the file tree.
      </div>
      <label
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          cursor: "pointer",
        }}
      >
        <input
          type="checkbox"
          checked={respectGitignore}
          data-testid="workspace-files-search-respect-ignore"
          onChange={(event) => onRespectGitignore(event.target.checked)}
        />
        <span>Respect ignore files (.gitignore, etc.)</span>
      </label>
      <div style={{ display: "flex", alignItems: "center", gap: 4 }}>
        <input
          ref={addRef}
          type="text"
          value={text}
          placeholder="Add file or directory"
          aria-label="Add file or directory"
          aria-invalid={invalid !== null}
          aria-describedby={message ? errorId : undefined}
          autoComplete="off"
          spellCheck={false}
          autoFocus
          data-testid="workspace-files-search-rule-input"
          onChange={(event) => {
            setText(event.target.value);
            setInvalid(null);
          }}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
            event.preventDefault();
            submitRule();
          }}
          style={{
            flex: 1,
            minWidth: 0,
            padding: "2px 6px",
            border: "1px solid #d9d9d9",
            borderRadius: 4,
            fontSize: 12,
          }}
        />
        <Button
          type="text"
          size="small"
          icon={<PlusOutlined />}
          aria-label="Add exclusion rule"
          data-testid="workspace-files-search-rule-add"
          onClick={submitRule}
        />
      </div>
      {message && (
        <div
          id={errorId}
          role="alert"
          data-testid="workspace-files-search-rule-error"
          style={{ color: "#a8071a" }}
        >
          {message}
        </div>
      )}
      <ul
        style={{
          listStyle: "none",
          margin: 0,
          padding: 0,
          maxHeight: 180,
          overflow: "auto",
          display: "flex",
          flexDirection: "column",
          gap: 2,
        }}
      >
        {rules.map((rule) => (
          <li
            key={rule.path}
            data-testid={`workspace-files-search-rule-${rule.path}`}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 4,
              opacity: rule.enabled ? 1 : 0.55,
            }}
          >
            <label
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                flex: 1,
                minWidth: 0,
                cursor: "pointer",
              }}
            >
              <input
                type="checkbox"
                checked={rule.enabled}
                aria-label={`Exclude ${rule.path}`}
                data-testid={`workspace-files-search-rule-toggle-${rule.path}`}
                onChange={(event) =>
                  onChange(
                    setRuleEnabled(rules, rule.path, event.target.checked),
                  )
                }
              />
              <span style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                {rule.path}
              </span>
            </label>
            <Button
              type="text"
              size="small"
              aria-label={`Remove ${rule.path}`}
              data-testid={`workspace-files-search-rule-remove-${rule.path}`}
              onClick={() => {
                keepFocus();
                onChange(removeRule(rules, rule.path));
              }}
            >
              Remove
            </Button>
          </li>
        ))}
      </ul>
    </section>
  );
}
