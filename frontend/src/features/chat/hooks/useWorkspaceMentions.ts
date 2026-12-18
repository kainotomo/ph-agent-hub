// =============================================================================
// PH Agent Hub — composer workspace mentions (Issue #754)
// =============================================================================
// The `@` file picker behind the message box.  Everything it needs already
// exists: the #733 session file API the Files tab uses (one root listing for an
// empty query, the search endpoint for a typed query) and the #734 wording for
// a failed request.  A picked entry becomes plain text in the message — the
// path in backticks — so nothing is read, uploaded or persisted differently.
//
// Availability is decided by ChatWindow (`isWorkspaceRailVisible`) and passed
// in as `enabled`.  With `enabled` false the hook is inert: no request, no
// open picker, and `handleKeyDown` declines so Enter still sends.
// =============================================================================

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  KeyboardEvent as ReactKeyboardEvent,
  RefObject,
} from "react";

import {
  listSessionFiles,
  searchSessionFiles,
} from "../../../services/workspaces";
import { describeFileFailure } from "../../workspace/files/fileErrors";
import { defaultRules, enabledPaths } from "../../workspace/files/searchRules";
import {
  workspaceReferenceToken,
  type WorkspaceReference,
} from "../../workspace/reference";
import {
  addReferenceChip,
  applyMention,
  findMentionTrigger,
  pruneReferenceChips,
  removeReferenceToken,
  type MentionItem,
  type ReferenceChipState,
} from "../components/composerMentions";

/** How long a typed query waits before the search request is sent. */
export const MENTION_DEBOUNCE_MS = 250;
/** How many entries the picker draws at most. */
export const MENTION_RESULT_CAP = 50;

export interface WorkspaceMentionsOptions {
  sessionId: string;
  /** True only while the session's workspace rail is visible. */
  enabled: boolean;
  /** The composer's current text. */
  value: string;
  /** The composer caret, as ChatWindow tracks it. */
  caret: number;
  setValue: (value: string) => void;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
}

export interface WorkspaceMentions {
  /** The picker is open (an `@` trigger exists and was not dismissed). */
  open: boolean;
  items: MentionItem[];
  activeIndex: number;
  setActiveIndex: (index: number) => void;
  loading: boolean;
  error: string | null;
  note: string | null;
  emptyLabel: string;
  /** Returns true when the key was consumed by the picker. */
  handleKeyDown: (event: ReactKeyboardEvent<HTMLTextAreaElement>) => boolean;
  pick: (item: MentionItem) => void;
  close: () => void;
  chips: ReferenceChipState[];
  insertReference: (ref: WorkspaceReference) => void;
  removeChip: (token: string) => void;
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const record = error as { name?: unknown; code?: unknown };
  return record.name === "AbortError" || record.code === "ERR_CANCELED";
}

export function useWorkspaceMentions(
  options: WorkspaceMentionsOptions,
): WorkspaceMentions {
  const { sessionId, enabled, value, caret, setValue, textareaRef } = options;

  const trigger = useMemo(
    () => (enabled ? findMentionTrigger(value, caret) : null),
    [enabled, value, caret],
  );
  // Escape closes the picker for *this* trigger only: typing another character
  // changes the key and re-opens it.
  const triggerKey = trigger ? `${trigger.start}:${trigger.query}` : null;
  const [dismissedKey, setDismissedKey] = useState<string | null>(null);
  const open = trigger !== null && dismissedKey !== triggerKey;

  const [items, setItems] = useState<MentionItem[]>([]);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const [chips, setChips] = useState<ReferenceChipState[]>([]);

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);
  const pendingCaretRef = useRef<number | null>(null);

  const query = trigger ? trigger.query : "";
  const trimmedQuery = query.trim();

  // Reset the active row whenever the query changes, and forget a dismissal
  // once the mention text is gone (so the same `@word` can open the picker
  // again later).
  useEffect(() => {
    setActiveIndex(0);
  }, [triggerKey]);

  useEffect(() => {
    if (triggerKey === null) setDismissedKey(null);
  }, [triggerKey]);

  // One request in flight: a changed query aborts the previous one and a late
  // answer is ignored.  An empty query lists the workspace root (one request
  // per open); a typed query searches after a short pause.
  useEffect(() => {
    if (!open) {
      abortRef.current?.abort();
      abortRef.current = null;
      setLoading(false);
      setError(null);
      setNote(null);
      setItems((previous) => (previous.length === 0 ? previous : []));
      return;
    }

    const controller = new AbortController();
    abortRef.current?.abort();
    abortRef.current = controller;
    const seq = seqRef.current + 1;
    seqRef.current = seq;
    setLoading(true);
    setError(null);

    const settle = (nextItems: MentionItem[], nextNote: string | null) => {
      if (controller.signal.aborted || seq !== seqRef.current) return;
      setItems(nextItems);
      setNote(nextNote);
      setLoading(false);
      setActiveIndex(0);
    };

    const fail = (reason: unknown) => {
      if (controller.signal.aborted || seq !== seqRef.current) return;
      if (isAbortError(reason)) return;
      setItems([]);
      setNote(null);
      setError(describeFileFailure(reason).message);
      setLoading(false);
    };

    const load = (current: string) => {
      if (current === "") {
        return listSessionFiles(sessionId, "", false)
          .then((listing) => {
            const all: MentionItem[] = [];
            for (const entry of listing.entries) {
              if (entry.type !== "file" && entry.type !== "directory") {
                continue;
              }
              all.push({ path: entry.name, type: entry.type });
            }
            const capped = all.slice(0, MENTION_RESULT_CAP);
            const notes: string[] = [];
            if (all.length > capped.length) {
              notes.push(`…and ${all.length - capped.length} more`);
            }
            if (listing.truncated) {
              notes.push("The listing was cut off at the server limit.");
            }
            settle(capped, notes.length > 0 ? notes.join(" ") : null);
          })
          .catch(fail);
      }
      return searchSessionFiles(sessionId, {
        query: current,
        includeHidden: false,
        respectGitignore: true,
        exclude: enabledPaths(defaultRules()),
        signal: controller.signal,
      })
        .then((result) => {
          const all: MentionItem[] = result.matches.map((match) => ({
            path: match.path,
            type: match.type,
          }));
          const capped = all.slice(0, MENTION_RESULT_CAP);
          const notes: string[] = [];
          if (all.length > capped.length) {
            notes.push(`…and ${all.length - capped.length} more`);
          }
          if (result.truncated) {
            notes.push(`More than ${result.limit} matches — refine the query.`);
          }
          if (result.incomplete) {
            notes.push(
              "The search did not finish; fewer matches may be shown.",
            );
          }
          settle(capped, notes.length > 0 ? notes.join(" ") : null);
        })
        .catch(fail);
    };

    let timer: ReturnType<typeof setTimeout> | null = null;
    if (trimmedQuery === "") {
      void load("");
    } else {
      timer = setTimeout(() => {
        void load(trimmedQuery);
      }, MENTION_DEBOUNCE_MS);
    }

    return () => {
      if (timer !== null) clearTimeout(timer);
      controller.abort();
    };
  }, [open, trimmedQuery, sessionId]);

  // Put the caret after the token React just wrote into the textarea.
  useEffect(() => {
    const target = pendingCaretRef.current;
    if (target === null) return;
    pendingCaretRef.current = null;
    const element = textareaRef.current;
    if (element && typeof element.setSelectionRange === "function") {
      element.setSelectionRange(target, target);
    }
  }, [value, textareaRef]);

  // A chip never outlives its token.
  useEffect(() => {
    setChips((previous) => {
      const next = pruneReferenceChips(previous, value);
      return next === previous ? previous : next;
    });
  }, [value]);

  const pick = useCallback(
    (item: MentionItem) => {
      if (!trigger) return;
      const token = workspaceReferenceToken(item);
      const next = applyMention(value, trigger, token);
      pendingCaretRef.current = next.caret;
      setValue(next.text);
      setChips((previous) => addReferenceChip(previous, item));
    },
    [setValue, trigger, value],
  );

  const close = useCallback(() => {
    if (triggerKey) setDismissedKey(triggerKey);
  }, [triggerKey]);

  const handleKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLTextAreaElement>): boolean => {
      if (event.nativeEvent && event.nativeEvent.isComposing) return false;
      if (!open) return false;
      const key = event.key;
      if (key === "ArrowDown" || key === "ArrowUp") {
        event.preventDefault();
        if (items.length === 0) return true;
        setActiveIndex((index) => {
          const count = items.length;
          const step = key === "ArrowDown" ? 1 : -1;
          return (((index + step) % count) + count) % count;
        });
        return true;
      }
      if (key === "Escape") {
        event.preventDefault();
        if (triggerKey) setDismissedKey(triggerKey);
        return true;
      }
      if (key === "Enter" || key === "Tab") {
        // Nothing to pick: Enter must still send the message.
        if (items.length === 0) return false;
        event.preventDefault();
        const index = Math.min(Math.max(activeIndex, 0), items.length - 1);
        pick(items[index]);
        return true;
      }
      return false;
    },
    [activeIndex, items, open, pick, triggerKey],
  );

  const insertReference = useCallback(
    (ref: WorkspaceReference) => {
      const token = workspaceReferenceToken(ref);
      const separator = value === "" || /\s$/.test(value) ? "" : " ";
      setValue(value + separator + token);
      setChips((previous) => addReferenceChip(previous, ref));
    },
    [setValue, value],
  );

  const removeChip = useCallback(
    (token: string) => {
      setValue(removeReferenceToken(value, token));
    },
    [setValue, value],
  );

  const emptyLabel =
    trimmedQuery === ""
      ? "This workspace has no files here."
      : "No matching files";

  return useMemo(
    () => ({
      open,
      items,
      activeIndex,
      setActiveIndex,
      loading,
      error,
      note,
      emptyLabel,
      handleKeyDown,
      pick,
      close,
      chips,
      insertReference,
      removeChip,
    }),
    [
      open,
      items,
      activeIndex,
      loading,
      error,
      note,
      emptyLabel,
      handleKeyDown,
      pick,
      close,
      chips,
      insertReference,
      removeChip,
    ],
  );
}
