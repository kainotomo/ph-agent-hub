// =============================================================================
// PH Agent Hub — Workspace rail tab registration seam (Issue #732)
// =============================================================================
// Every workspace tab module registers itself here at import time by calling
// registerWorkspaceTab() from `../rail`:
//
//   Issue #734  files      — lazy workspace tree
//   Issue #735  search     — workspace search (header of the Files tab)
//   Issue #736  preview    — read-only file preview
//   Issue #738  terminal   — SSH PTY terminal
//
// WorkspaceRail imports this module for its side effects, so a new tab never
// needs an edit to the shell.
//
// #734 files — registered below; #735/#736/#738 add their imports here.
// =============================================================================

import "../files";
import "../preview";
import "../terminal";

export {};
