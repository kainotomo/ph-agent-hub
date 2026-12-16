// =============================================================================
// PH Agent Hub — Preview failure classification (Issue #736)
// =============================================================================
// The #733 API answers named codes; the preview turns them into the wording
// it shows, decides whether a Retry can possibly help, and recognises a
// directory address so it can be handed to the Files tab instead of
// previewed.
// =============================================================================

import {
  describeFileFailure,
  describeFileFailureDetail,
  type FileFailure,
} from "../files/fileErrors";

export interface PreviewFailure extends FileFailure {
  /** The server's detail line, when it sent one. */
  detail: string | null;
  /** Retrying cannot help for a path/content state. */
  retryable: boolean;
  /** `not_file` whose detail says the path is a directory. */
  directory: boolean;
}

/** Codes that describe the file/path itself; retrying cannot change them. */
const NON_RETRYABLE = new Set([
  "not_text",
  "too_large",
  "not_found",
  "outside_workspace",
  "not_file",
  "invalid_path",
  "permission_denied",
]);

/**
 * `not_text`, `too_large` and `not_file` carry a more useful server detail
 * than the generic code wording ("larger than the N byte limit", "binary"),
 * so use it while still naming the code.  Anything unclassified keeps Retry.
 */
export function describePreviewFailure(error: unknown): PreviewFailure {
  const base = describeFileFailure(error);
  const detail = describeFileFailureDetail(error);
  let message = base.message;

  if (!base.code) {
    message = detail || "The file could not be read.";
  } else if (base.message.startsWith("The directory could not be listed")) {
    message = detail || `The file could not be previewed (${base.code}).`;
  }

  if (
    (base.code === "too_large" || base.code === "not_text") &&
    detail
  ) {
    message = `${detail} (${base.code})`;
  }

  return {
    ...base,
    message,
    detail,
    retryable: !NON_RETRYABLE.has(base.code ?? ""),
    directory:
      base.code === "not_file" &&
      typeof detail === "string" &&
      /directory/i.test(detail),
  };
}
