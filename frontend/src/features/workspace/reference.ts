// =============================================================================
// PH Agent Hub — workspace file references (Issue #754)
// =============================================================================
// A reference in a message is a *pointer*, not an attachment: the session-root-
// relative path in single backticks ("`src/api/chat.py`", "`src/api/`" for a
// folder).  It travels as ordinary message text, so persistence, edit, retry,
// export/import and every model see it without a schema change.  Nothing is
// read, uploaded or stored on the user's behalf — the agent opens the file with
// its own workspace tools, under the session's access level and review rules.
//
// `ComposerReferenceContext` is the one channel the right rail uses to append
// a reference to the composer of the same session (the Files tab row action).
// It is `null` whenever the rail is not visible, which is what hides the action
// — the rail and the reference feature share one availability rule.
// =============================================================================

import { createContext, useContext } from "react";

export type WorkspaceReferenceType = "file" | "directory";

export interface WorkspaceReference {
  /** Workspace-relative path, `/`-separated, no leading or trailing slash. */
  path: string;
  type: WorkspaceReferenceType;
}

/** Normalise a reference path: no leading and no trailing slash. */
export function normaliseReferencePath(path: string): string {
  return path.replace(/^\/+/, "").replace(/\/+$/, "");
}

/**
 * The text inserted into the message: the path in single backticks, a folder
 * with a trailing slash.  A path containing a backtick is inserted unwrapped so
 * it cannot break out of the code span.
 */
export function workspaceReferenceToken(ref: WorkspaceReference): string {
  const clean = normaliseReferencePath(ref.path);
  const shown = ref.type === "directory" ? `${clean}/` : clean;
  return shown.includes("`") ? shown : `\`${shown}\``;
}

/** What the composer offers the rail: append a reference to the draft. */
export interface ComposerReferenceApi {
  insertReference(ref: WorkspaceReference): void;
}

export const ComposerReferenceContext =
  createContext<ComposerReferenceApi | null>(null);

/** The composer of this session, or `null` when there is none. */
export function useComposerReference(): ComposerReferenceApi | null {
  return useContext(ComposerReferenceContext);
}
