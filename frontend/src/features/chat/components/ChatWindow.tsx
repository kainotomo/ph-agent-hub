// =============================================================================
// PH Agent Hub — ChatWindow
// =============================================================================
// Scrollable message list; streaming token accumulation; stop-generation
// button (calls DELETE /chat/session/:id/stream); uses useStream hook;
// renders MessageBubble list.
// =============================================================================

import React, { useRef, useState, useCallback, useMemo, useEffect } from "react";
import { Virtuoso, VirtuosoHandle } from "react-virtuoso";
import { Badge, Button, Drawer, Grid, Input, Segmented, Select, Slider, Space, Spin, Empty, Alert, Switch, Tag, Typography, Upload, message, notification } from "antd";
import {
  SendOutlined,
  StopOutlined,
  DownOutlined,
  PaperClipOutlined,
  RobotOutlined,
  EditOutlined,
  CloseOutlined,
  ToolOutlined,
  DatabaseOutlined,
  CloudServerOutlined,
  FileOutlined,
  FolderOutlined,
} from "@ant-design/icons";
import { useQuery, useInfiniteQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { MessageBubble } from "./MessageBubble";
import { useStream, type RunTerminalEvent } from "../hooks/useStream";
import { useRunState } from "../hooks/useRunState";
import { isTerminalPhase, terminalCopy } from "../runStateMachine";
import { useStickToBottom } from "../hooks/useStickToBottom";
import { useStreamingContext } from "../../../providers/StreamingProvider";
import { computeFirstItemIndex, MESSAGES_PER_PAGE } from "../services/messagePaging";
import {
  createSession,
  listMessages,
  buildCursor,
  deleteMessage,
  finalizeSession,
  updateAssistantMessage,
  listAlwaysOnTools,
  getStreamStatus,
  getPendingApprovals,
  decideApproval,
  type PaginatedMessagesResponse,
  type PendingApproval,
} from "../services/chat";
import { AutopilotPanel, INITIAL_AUTOPILOT_STATE, type AutopilotState } from "./AutopilotPanel";
import { getDemoMessages } from "../services/demo";
import { getWidgetMessages } from "../services/widget";
import api, { getToken } from "../../../services/api";
import {
  ModelSelector,
  TemplateSelector,
  SkillSelector,
  PromptLibrary,
  TemporaryChatBadge,
  SessionToolActivation,
  WorkspaceSelector,
  MemoryManager,
  SessionUsageToolbar,
  WorkspaceApprovalCard,
} from "./";
import { AUTO_ROUTE_VALUE } from "./ModelSelector";
import { WorkspaceRail, isWorkspaceRailVisible } from "../../workspace/rail";
import { ComposerReferenceContext } from "../../workspace/reference";
import { useWorkspaceMentions } from "../hooks/useWorkspaceMentions";
import {
  COMPOSER_FILE_PICKER_ID,
  ComposerFilePicker,
} from "./ComposerFilePicker";
import type { ContentPart } from "../utils/buildSteps";
import {
  appendReasoningDelta,
  appendToolStart,
  appendToolResult,
  buildLiveContent,
} from "../utils/liveSegments";

const { TextArea } = Input;
const { Text } = Typography;
const { useBreakpoint } = Grid;

// ---------------------------------------------------------------------------
// Draft persistence helpers
// ---------------------------------------------------------------------------

// Issue #711 — short labels for the session workspace access level shown in
// the header chip.  ``ask`` is the default behaviour and shows no chip.
const WORKSPACE_ACCESS_LABELS: Record<string, string> = {
  read_only: "read only",
  workspace: "write in workspace",
  full: "write in root",
};

const WORKSPACE_ACCESS_COLORS: Record<string, string> = {
  read_only: "default",
  workspace: "geekblue",
  full: "volcano",
};

const DRAFT_PREFIX = "chat-draft:";
const FILES_PREFIX = "chat-files:";
const DRAFT_TTL_MS = 24 * 60 * 60 * 1000; // 24 hours

// A silently dead SSE connection (proxy idle timeout, laptop sleep, deploy)
// never fires onclose, so the chat would spin until a manual refresh.  The
// stream watchdog reports the stall; we resume from the stored cursor a few
// times before giving up and asking for a reload.
const MAX_STALL_RECOVERIES = 3;
const STALL_RECOVERY_WINDOW_MS = 2 * 60 * 1000;

/** Purge sessionStorage draft entries older than DRAFT_TTL_MS. */
function purgeStaleDrafts(): void {
  try {
    const now = Date.now();
    const toRemove: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (!key) continue;
      if (key.startsWith(DRAFT_PREFIX) || key.startsWith(FILES_PREFIX)) {
        const value = sessionStorage.getItem(key);
        if (!value) {
          toRemove.push(key);
        }
      }
    }
    // Also check if a companion "timestamp" key exists and is stale
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (!key) continue;
      if (key.startsWith(DRAFT_PREFIX) || key.startsWith(FILES_PREFIX)) {
        const tsKey = key + ":ts";
        const ts = sessionStorage.getItem(tsKey);
        if (ts) {
          const age = now - parseInt(ts, 10);
          if (age > DRAFT_TTL_MS) {
            toRemove.push(key);
            toRemove.push(tsKey);
          }
        }
      }
    }
    for (const key of toRemove) {
      sessionStorage.removeItem(key);
    }
  } catch {
    // Ignore
  }
}

/** Write a draft entry with a companion timestamp. */
function writeDraft(key: string, value: string): void {
  try {
    sessionStorage.setItem(key, value);
    sessionStorage.setItem(key + ":ts", String(Date.now()));
  } catch {
    // sessionStorage may be full or unavailable
  }
}

/** Read a draft entry. */
function readDraft(key: string): string | null {
  try {
    return sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

/** Remove a draft entry and its companion timestamp. */
function removeDraft(key: string): void {
  try {
    sessionStorage.removeItem(key);
    sessionStorage.removeItem(key + ":ts");
  } catch {
    // Ignore
  }
}

// ---- Run stale-draft cleanup once per session -----------------------------
// Purge on module load to avoid accumulating stale entries across browser
// sessions.  Idempotent — safe to call on every page mount.
purgeStaleDrafts();

// ---------------------------------------------------------------------------
// Pending file info (stored after upload completes)
// ---------------------------------------------------------------------------

interface PendingFile {
  file_id: string;
  original_filename: string;
}

interface ChatWindowProps {
  sessionId: string;
  isTemporary?: boolean;
  selectedModelId?: string;
  selectedTemplateId?: string;
  selectedSkillId?: string;
  temperature?: number | null;
  thinkingEnabled?: boolean | null;
  reasoningEffort?: string | null;
  crossSessionMemoryEnabled?: boolean | null;
  autoRouteEnabled?: boolean;
  autoSelectTools?: boolean;
  embedded?: boolean;
  demo?: boolean;
  widget?: boolean;
  greetingText?: string;
  logoUrl?: string;
  featureFlags?: Record<string, boolean>;
  isPending?: boolean;
  /** Folder a lazily-created session should be filed into (Issue #526).
   * Only used while isPending is true — it rides along with the first
   * message's session_data so the backend creates the session in place. */
  folderId?: string;
  /** Issue #692 — active remote workspace of a persisted session. */
  workspaceConnectionId?: string | null;
  workspaceName?: string | null;
  /** Issue #711 — the session's workspace access level, its directory inside
   * the connection root, and the ceiling the connection allows. */
  workspaceAccess?: string | null;
  workspacePath?: string | null;
  workspaceMaxAccess?: string | null;
  workspaceEffectiveAccess?: string | null;
  onSessionUpdate?: (data: Record<string, unknown>) => void;
  /** Issue #573 — controlled chat-options drawer.  ChatPage owns the state so
   * the mobile trigger can live in the page header row. */
  settingsOpen?: boolean;
  onSettingsOpenChange?: (open: boolean) => void;
}

export const ChatWindow = React.memo(function ChatWindow({
  sessionId,
  isTemporary,
  selectedModelId,
  selectedTemplateId,
  selectedSkillId,
  temperature,
  thinkingEnabled: thinkingEnabledProp = null,
  reasoningEffort: reasoningEffortProp = null,
  crossSessionMemoryEnabled = null,
  autoRouteEnabled = false,
  autoSelectTools = true,
  embedded = false,
  demo = false,
  widget = false,
  greetingText = "",
  logoUrl = "",
  featureFlags = {},
  isPending = false,
  folderId,
  workspaceConnectionId = null,
  workspaceName = null,
  workspaceAccess = null,
  workspacePath = null,
  workspaceMaxAccess = null,
  workspaceEffectiveAccess = null,
  onSessionUpdate,
  settingsOpen: settingsOpenProp,
  onSettingsOpenChange,
}: ChatWindowProps) {
  // ---- Draft persistence for pending (lazy) sessions --------------------
  // When isPending is true, the session doesn't exist on the backend yet,
  // so draft text and files are stored in sessionStorage to survive
  // accidental navigation away and back.

  const [inputValue, setInputValue] = useState(() => {
    if (isPending) {
      return readDraft(DRAFT_PREFIX + sessionId) || "";
    }
    return "";
  });

  // Persist inputValue to sessionStorage for pending sessions
  useEffect(() => {
    if (isPending) {
      if (inputValue) {
        writeDraft(DRAFT_PREFIX + sessionId, inputValue);
      } else {
        removeDraft(DRAFT_PREFIX + sessionId);
      }
    }
  }, [inputValue, isPending, sessionId]);

  const [streamingContent, setStreamingContent] = useState("");
  const [streamingSegments, setStreamingSegments] = useState<ContentPart[]>([]);
  const [streamingMessageId, setStreamingMessageId] = useState<string | null>(null);
  /**
   * True between `message_complete` and the arrival of the persisted assistant
   * row.  During this window `streaming` is already false (the SSE has closed)
   * but the refetch that delivers the persisted row has not landed yet, so
   * Virtuoso must keep following the list or the final message can end up
   * below the fold and appear blank until a manual reload.
   */
  const [handoffPending, setHandoffPending] = useState(false);
  const [streamError, setStreamError] = useState<string | null>(null);
  /**
   * Issue #634 — set when the current turn produced text but ended without
   * persisting it (or errored).  The streamed bubble is then the only copy of
   * the answer, so neither `onClose` nor a late reconnect may clear it.
   */
  const preserveAnswerRef = useRef(false);
  // Issue #609 — the last submitted turn, so a failed/lost run can be
  // retried into the same session without retyping it.
  const lastTurnRef = useRef<{
    content: string;
    fileIds?: string[];
    temperature?: number;
    sessionData?: Record<string, unknown>;
    autopilot: boolean;
    /** Issue #762 — the turn was sent in plan mode (read-only answer). */
    plan?: boolean;
  } | null>(null);
  const [streamingTokens, setStreamingTokens] = useState<{ tokens_in: number; tokens_out: number } | null>(null);
  // Workflow step progress (MAF 1.19.0 multi-step workflows)
  const [workflowSteps, setWorkflowStep] = useState<Record<string, { stepIndex: number; totalSteps: number; status: string; error?: { message: string; type: string } }>>({});
  /** Live elapsed time for the currently streaming assistant response. */
  const [streamingStart, setStreamingStart] = useState<number | null>(null);
  const [streamingDuration, setStreamingDuration] = useState<number | null>(null);

  // Lightweight elapsed-time updater that ticks while streaming.
  // Clears itself when streaming stops, errors, or the stream resets.
  useEffect(() => {
    if (streamingStart === null) return;
    const interval = setInterval(() => {
      setStreamingDuration(Date.now() - streamingStart);
    }, 250);
    return () => clearInterval(interval);
  }, [streamingStart]);

  const [thinkingEnabled, setThinkingEnabled] = useState<boolean | null>(null);
  const [reasoningEffort, setReasoningEffort] = useState<string | null>(
    reasoningEffortProp ?? null,
  );
  const [localCrossSessionMemory, setLocalCrossSessionMemory] = useState<boolean | null>(crossSessionMemoryEnabled);
  const [sessionTemperature, setSessionTemperature] = useState<number | null>(
    temperature ?? null,
  );
  // toolEvents removed — replaced by streamingSegments (Issue #538)
  const [followUpQuestions, setFollowUpQuestions] = useState<string[]>([]);
  const [finalizing, setFinalizing] = useState(false);

  // ---- Autopilot mode (Issue #446) ----------------------------------------
  const [isAutopilotMode, setIsAutopilotMode] = useState(false);
  // ---- Plan mode (Issue #762) ----------------------------------------------
  // One read-only answer: the backend strips the write-capable tools for that
  // run and injects the plan guidance.  Request-scoped, never stored on the
  // session, and mutually exclusive with Goal (autopilot).
  const [isPlanMode, setIsPlanMode] = useState(false);
  // The last plan answer, kept so the user can promote it to a Goal in one
  // click ("Use as goal" puts it in the composer and switches mode).
  const [planReady, setPlanReady] = useState<string | null>(null);
  // ---- Background task mode (Issue #449) -----------------------------------
  const [isBackgroundMode, setIsBackgroundMode] = useState(false);
  const [autopilotState, setAutopilotState] = useState(INITIAL_AUTOPILOT_STATE);
  // Tracks whether the autopilot is in paused state.
  // Set to true in onAutopilotPause, cleared in onAutopilotResume/handleAutopilotResume.
  const autopilotPausedRef = useRef(false);

  /**
   * Issue #762 — the composer's three modes (Chat | Plan | Goal) are mutually
   * exclusive.  "Goal" is the autopilot flag that already existed (Issue
   * #446); "Plan" is the per-message read-only flag.
   */
  const setComposerMode = useCallback(
    (mode: "chat" | "plan" | "goal") => {
      setIsAutopilotMode(mode === "goal");
      setIsPlanMode(mode === "plan");
      if (mode !== "goal") setIsBackgroundMode(false);
    },
    [],
  );

  // When the session doesn't exist yet (isPending), we accumulate settings
  // changes locally and submit them as session_data on the first message.
  const [pendModelId, setPendModelId] = useState<string | undefined>(undefined);
  const [pendTemplateId, setPendTemplateId] = useState<string | undefined>(
    undefined,
  );
  const [pendSkillId, setPendSkillId] = useState<string | undefined>(undefined);
  const [pendAutoRoute, setPendAutoRoute] = useState<boolean>(false);
  const [pendAutoSelectTools, setPendAutoSelectTools] =
    useState<boolean>(true);
  const [pendActiveToolIds, setPendActiveToolIds] = useState<string[]>([]);
  // Issue #687 — account bindings chosen before the session exists.
  const [pendToolAccounts, setPendToolAccounts] = useState<
    Record<string, string>
  >({});
  // Issue #692 — remote workspace chosen before the session exists.
  const [pendWorkspaceId, setPendWorkspaceId] = useState<string | null>(null);
  const [pendWorkspaceName, setPendWorkspaceName] = useState<string | null>(
    null,
  );
  // Issue #711 — the session access level and directory chosen before the
  // session exists.  ``null`` means the defaults (``ask``, the root).
  const [pendWorkspaceAccess, setPendWorkspaceAccess] = useState<string | null>(
    null,
  );
  const [pendWorkspacePath, setPendWorkspacePath] = useState<string | null>(
    null,
  );
  // Pending chat whose session has just been materialised by a workspace pick.
  // Lets the rail mount immediately, before ChatPage's session refetch lands.
  const [materializedPendingWorkspace, setMaterializedPendingWorkspace] =
    useState<{ sessionId: string; connectionId: string } | null>(null);
  const [pendingFlag, setPendingFlag] = useState(isPending);
  // Issue #692 — the badge reflects the buffered pick for a pending session
  // and the persisted session payload otherwise.
  const activeWorkspaceName = pendingFlag ? pendWorkspaceName : workspaceName;
  const materializedWorkspaceConnectionId =
    materializedPendingWorkspace?.sessionId === sessionId
      ? materializedPendingWorkspace.connectionId
      : null;
  // Issue #711 — the access level shown in the toolbar chip.
  const activeWorkspaceAccess = pendingFlag
    ? (pendWorkspaceAccess ?? "ask")
    : (workspaceEffectiveAccess ?? workspaceAccess ?? "ask");
  const activeWorkspaceAccessLabel =
    activeWorkspaceAccess === "ask"
      ? null
      : (WORKSPACE_ACCESS_LABELS[activeWorkspaceAccess] ??
        activeWorkspaceAccess);

  // Issue #754 — referencing a workspace file or folder in the message.  The
  // `@` picker and the Files-tab row action exist exactly when the rail does,
  // so the two surfaces cannot drift: `isWorkspaceRailVisible` is the one rule.
  const canReferenceWorkspace = isWorkspaceRailVisible({
    workspaceConnectionId:
      workspaceConnectionId ?? materializedWorkspaceConnectionId,
    isPending: pendingFlag && !materializedWorkspaceConnectionId,
    demo,
    widget,
    embedded,
  });
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const setTextareaNode = useCallback((node: unknown) => {
    // antd's TextArea forwards a TextAreaRef (`resizableTextArea.textArea` /
    // `nativeElement`); a plain textarea element is accepted too.
    const record = node as {
      resizableTextArea?: { textArea?: HTMLTextAreaElement };
      nativeElement?: unknown;
    } | null;
    const fromResizable = record?.resizableTextArea?.textArea ?? null;
    const native = record?.nativeElement;
    textareaRef.current =
      fromResizable ??
      (native instanceof HTMLTextAreaElement ? native : null) ??
      (node instanceof HTMLTextAreaElement ? node : null);
  }, []);
  const [composerCaret, setComposerCaret] = useState(0);
  const mentions = useWorkspaceMentions({
    sessionId,
    enabled: canReferenceWorkspace,
    value: inputValue,
    caret: composerCaret,
    setValue: setInputValue,
    textareaRef,
  });
  const composerReferenceApi = useMemo(
    () =>
      canReferenceWorkspace
        ? { insertReference: mentions.insertReference }
        : null,
    [canReferenceWorkspace, mentions.insertReference],
  );

  // The composer caret lives in state so the `@` picker knows where the query
  // ends.  Typing updates it directly; this effect covers the programmatic
  // writers (a picked reference, a chip removed, an edited message restored, a
  // plan promoted to the goal) by reading the caret the textarea really has.
  // It runs after the hook's own caret effect, which puts the caret after an
  // inserted token.
  useEffect(() => {
    const element = textareaRef.current;
    setComposerCaret(
      element && document.activeElement === element
        ? (element.selectionStart ?? inputValue.length)
        : inputValue.length,
    );
  }, [inputValue]);

  // Sync pendingFlag with isPending on every change.
  // When navigating from an existing session to a new one (React Router
  // preserves the component), useState(isPending) retains the old value,
  // so we need this effect to keep pendingFlag in sync on both transitions
  // (true→false and false→true).  When isPending becomes false the session
  // has been created on the backend — clear localStorage drafts.
  useEffect(() => {
    setPendingFlag(isPending);
    if (!isPending) {
      removeDraft(DRAFT_PREFIX + sessionId);
      removeDraft(FILES_PREFIX + sessionId);
    }
  }, [isPending, sessionId]);

  // ---- Initialize pending active tools with always-on tools -------------
  // For pending (lazy) sessions, pre-populate the tool activation list
  // with the user's always-on tools so they appear selected in the UI
  // before the first message is sent.
  const { data: alwaysOnIds } = useQuery({
    queryKey: ["always-on-tools"],
    queryFn: listAlwaysOnTools,
    enabled: pendingFlag,
  });
  const alwaysOnInitialized = useRef(false);
  useEffect(() => {
    if (pendingFlag && alwaysOnIds && alwaysOnIds.length > 0 && !alwaysOnInitialized.current) {
      setPendActiveToolIds(alwaysOnIds);
      alwaysOnInitialized.current = true;
    }
  }, [pendingFlag, alwaysOnIds]);

  // ---- Sync skill tools into pending active tools -----------------------
  // When the user selects a skill in pending mode, fetch the skill's
  // tool IDs and merge them into pendActiveToolIds so they appear
  // activated in the UI and get sent with the first message.
  const prevPendSkillRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!pendingFlag) return;
    const newSkill = pendSkillId;
    const oldSkill = prevPendSkillRef.current;
    if (newSkill && newSkill !== oldSkill) {
      prevPendSkillRef.current = newSkill;
      // Fetch the skill's tool IDs
      api<{ items: { id: string; tool_ids: string[] }[] }>("/skills").then((skills) => {
        const skill = skills.items.find((s) => s.id === newSkill);
        if (skill && skill.tool_ids.length > 0) {
          setPendActiveToolIds((prev) => {
            const merged = new Set([...prev, ...skill.tool_ids]);
            return Array.from(merged);
          });
        }
      }).catch(() => {
        // Silently fail — skill tools are a UX convenience
      });
    }
  }, [pendingFlag, pendSkillId]);

  // Intercept settings changes when pending — store locally instead of
  // calling onSessionUpdate (which would 404 since the session doesn't exist).
  const handleSettingsUpdate = useCallback(
    (data: Record<string, unknown>) => {
      if (pendingFlag) {
        if ("selected_model_id" in data)
          setPendModelId(data.selected_model_id as string | undefined);
        if ("selected_template_id" in data)
          setPendTemplateId(data.selected_template_id as string | undefined);
        if ("selected_skill_id" in data)
          setPendSkillId(data.selected_skill_id as string | undefined);
        if ("auto_route_enabled" in data)
          setPendAutoRoute(data.auto_route_enabled as boolean);
        if ("auto_select_tools" in data)
          setPendAutoSelectTools(data.auto_select_tools as boolean);
        if ("temperature" in data)
          setSessionTemperature(data.temperature as number | null);
        if ("thinking_enabled" in data)
          setThinkingEnabled(data.thinking_enabled as boolean | null);
        if ("reasoning_effort" in data)
          setReasoningEffort(data.reasoning_effort as string | null);
        if ("cross_session_retrieval_enabled" in data)
          setLocalCrossSessionMemory(
            data.cross_session_retrieval_enabled as boolean | null,
          );
        return;
      }
      onSessionUpdate?.(data);
    },
    [pendingFlag, onSessionUpdate],
  );

  // Model change handler: "Auto" (__auto__) → null model + auto_route_enabled
  const handleModelChange = useCallback(
    (id: string) => {
      if (id === AUTO_ROUTE_VALUE) {
        handleSettingsUpdate({ selected_model_id: null, auto_route_enabled: true });
      } else {
        handleSettingsUpdate({ selected_model_id: id, auto_route_enabled: false });
      }
    },
    [handleSettingsUpdate],
  );

  // Reasoning-effort dropdown value derived from the effective session state.
  const reasoningEffortValue =
    thinkingEnabled === false ? "none" : (reasoningEffort ?? "default");

  const handleReasoningEffortChange = useCallback(
    (value: string) => {
      if (value === "default") {
        setThinkingEnabled(null);
        setReasoningEffort(null);
        handleSettingsUpdate({ thinking_enabled: null, reasoning_effort: null });
      } else if (value === "none") {
        setThinkingEnabled(false);
        setReasoningEffort(null);
        handleSettingsUpdate({ thinking_enabled: false, reasoning_effort: null });
      } else {
        setThinkingEnabled(true);
        setReasoningEffort(value);
        handleSettingsUpdate({ thinking_enabled: true, reasoning_effort: value });
      }
    },
    [handleSettingsUpdate],
  );
  const virtuosoRef = useRef<VirtuosoHandle>(null);
  const prevLoadingRef = useRef(true);
  const queryClient = useQueryClient();
  const screens = useBreakpoint();

  const isMobile = !screens.md;

  // Selecting a workspace on a pending (lazy) chat materialises the session
  // immediately under its URL id so the session-scoped workspace API (Files,
  // Preview, Terminal) already has a bound workspace.  Without this the rail
  // would stay hidden until the first message created the session.
  const materializingPendingRef = useRef(false);
  const handlePendingWorkspaceChange = useCallback(
    async (id: string | null, name: string | null) => {
      const changed = id !== pendWorkspaceId;
      if (changed) {
        setPendWorkspaceAccess(null);
        setPendWorkspacePath(null);
      }
      setPendWorkspaceId(id);
      setPendWorkspaceName(name);
      if (!pendingFlag || !id || materializingPendingRef.current) return;
      materializingPendingRef.current = true;
      try {
        const created = await createSession({
          id: sessionId,
          title: "New Chat",
          auto_route_enabled: pendAutoRoute,
          auto_select_tools: pendAutoSelectTools,
          selected_model_id: pendModelId || null,
          selected_template_id: pendTemplateId || null,
          selected_skill_id: pendSkillId || null,
          thinking_enabled: thinkingEnabled,
          reasoning_effort: reasoningEffort,
          temperature: sessionTemperature,
          active_tool_ids:
            pendActiveToolIds.length > 0 ? pendActiveToolIds : null,
          tool_accounts:
            Object.keys(pendToolAccounts).length > 0
              ? pendToolAccounts
              : null,
          workspace_connection_id: id,
          workspace_access: changed ? null : pendWorkspaceAccess,
          workspace_path: changed ? null : pendWorkspacePath,
          folder_id: folderId ?? null,
        });
        // The persisted session now backs the same URL id; ChatPage sees
        // isPending=false and the rail can mount beside the chat.
        queryClient.setQueryData(["session", sessionId], created);
        queryClient.invalidateQueries({ queryKey: ["sessions"] });
        setMaterializedPendingWorkspace({
          sessionId,
          connectionId: created.workspace_connection_id ?? id,
        });
      } catch (err) {
        message.error(
          err instanceof Error && err.message
            ? err.message
            : "Could not create the chat session for this workspace",
        );
      } finally {
        materializingPendingRef.current = false;
      }
    },
    [
      pendingFlag,
      pendWorkspaceId,
      pendAutoRoute,
      pendAutoSelectTools,
      pendModelId,
      pendTemplateId,
      pendSkillId,
      thinkingEnabled,
      reasoningEffort,
      sessionTemperature,
      pendActiveToolIds,
      pendToolAccounts,
      pendWorkspaceAccess,
      pendWorkspacePath,
      folderId,
      sessionId,
      queryClient,
    ],
  );

  // Handle finalizing a temporary session to permanent
  const handleFinalize = useCallback(async () => {
    if (!sessionId) return;
    setFinalizing(true);
    try {
      const permanent = await finalizeSession(sessionId);
      queryClient.setQueryData(["session", sessionId], permanent);
      // Removed: session query not needed for lazy sessions
      queryClient.invalidateQueries({ queryKey: ["sessions"] });
      message.success("Chat saved permanently");
    } catch (err) {
      message.error("Failed to save chat permanently");
    } finally {
      setFinalizing(false);
    }
  }, [sessionId, queryClient]);

  // Invalidate session tools when the selected skill changes (backend syncs
  // active tools on skill change, but the sidebar needs to know to refetch).
  const prevSkillRef = useRef(selectedSkillId);
  useEffect(() => {
    if (prevSkillRef.current !== selectedSkillId) {
      prevSkillRef.current = selectedSkillId;
      queryClient.invalidateQueries({ queryKey: ["session-tools", sessionId] });
      queryClient.invalidateQueries({ queryKey: ["skills"] });
    }
  }, [selectedSkillId, sessionId, queryClient]);
  const [toolsOpen, setToolsOpen] = useState(false);
  const [memoryOpen, setMemoryOpen] = useState(false);
  // Issue #573 — the drawer is controlled when the parent supplies state (the
  // mobile trigger lives in the ChatPage header); otherwise it stays internal.
  const [uncontrolledSettingsOpen, setUncontrolledSettingsOpen] = useState(false);
  const settingsOpen = settingsOpenProp ?? uncontrolledSettingsOpen;
  const setSettingsOpen = useCallback(
    (open: boolean) => {
      if (onSettingsOpenChange) onSettingsOpenChange(open);
      else setUncontrolledSettingsOpen(open);
    },
    [onSettingsOpenChange],
  );
  const [pendingFiles, setPendingFiles] = useState<PendingFile[]>([]);
  const [uploading, setUploading] = useState(false);

  // Restore pending files from sessionStorage on mount for pending sessions
  useEffect(() => {
    if (isPending) {
      try {
        const stored = readDraft(FILES_PREFIX + sessionId);
        if (stored) {
          const parsed = JSON.parse(stored) as PendingFile[];
          if (Array.isArray(parsed) && parsed.length > 0) {
            setPendingFiles(parsed);
          }
        }
      } catch {
        // Ignore parse errors
      }
    }
  }, [isPending, sessionId]); // mount only

  // Persist pendingFiles to sessionStorage for pending sessions
  useEffect(() => {
    if (isPending) {
      if (pendingFiles.length > 0) {
        writeDraft(FILES_PREFIX + sessionId, JSON.stringify(pendingFiles));
      } else {
        removeDraft(FILES_PREFIX + sessionId);
      }
    }
  }, [pendingFiles, isPending, sessionId]);

  // Optimistic user message — shown immediately on send, replaced by
  // the real persisted message when the response completes or the
  // stream is stopped / errors out.
  const [pendingUserMessage, setPendingUserMessage] = useState<{
    id: string;
    content: string;
  } | null>(null);

  const [editingMsgId, setEditingMsgId] = useState<string | null>(null);
  const [regeneratingMsgId, setRegeneratingMsgId] = useState<string | null>(null);
  const [ctaDismissed, setCtaDismissed] = useState(false);

  // Welcome suggestions for first-time demo users
  const DEMO_WELCOME_SUGGESTIONS = [
    "What can you do?",
    "Explain multi-tenancy",
    "Write a Python script",
    "Summarize a document",
  ];

  const { streaming, startStream, startRegenerateStream, startEditStream, stopStream, startReconnect, resetStream } = useStream(
    demo ? "demo" : widget ? "widget" : "chat"
  );

  // Issue #609 — explicit state machine for the visible conversation.
  // The transport callbacks below feed it; mount/focus/reconnect reconcile
  // from the server's durable run record instead of trusting a close.
  const runState = useRunState({
    sessionId: demo || widget ? null : (sessionId ?? null),
    enabled: !demo && !widget && !!sessionId,
  });
  const {
    begin: beginRun,
    dispatch: dispatchRunState,
    reconcile: reconcileRunState,
  } = runState;

  // Issue #694 — a paused remote-command approval.  The decision is durable;
  // the fetch on mount/focus makes the card survive a reload.
  const [pendingApproval, setPendingApproval] = useState<PendingApproval | null>(null);
  const [approvalBusy, setApprovalBusy] = useState(false);
  // A fetch that started before an SSE event or a session transition must not
  // overwrite the newer state when it resolves late.
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const approvalRevisionRef = useRef(0);
  // A cancelled/denied request must not reappear from a late stream-close
  // fetch while the backend is still settling it.
  const suppressedApprovalRef = useRef<string | null>(null);

  const refreshPendingApproval = useCallback(async (clearIfEmpty = true) => {
    const currentSession = sessionIdRef.current;
    if (!currentSession || demo || widget) {
      setPendingApproval(null);
      return;
    }
    const revision = approvalRevisionRef.current;
    try {
      const data = await getPendingApprovals(currentSession);
      if (
        sessionIdRef.current !== currentSession ||
        approvalRevisionRef.current !== revision
      ) {
        return;
      }
      const next =
        data.items.find(
          (item) => item.request_id !== suppressedApprovalRef.current,
        ) ?? null;
      if (next) {
        setPendingApproval(next);
      } else if (clearIfEmpty) {
        setPendingApproval(null);
      }
    } catch {
      // No pending approval is the normal state; a network error is retried
      // on the next focus/reconnect.
    }
  }, [sessionId, demo, widget]);

  useEffect(() => {
    approvalRevisionRef.current += 1;
    suppressedApprovalRef.current = null;
    setPendingApproval(null);
    void refreshPendingApproval(true);
  }, [refreshPendingApproval]);

  // Issue #694 — once the run reports `paused`, poll the durable approval
  // row until it is visible.  This covers a missed SSE event, a transient
  // pending lookup that raced the row commit, and the temp→real session-id
  // transition on a brand-new chat.
  useEffect(() => {
    if (runState.snapshot.phase !== "awaiting_approval") return;
    void refreshPendingApproval(false);
    const timer = setInterval(() => void refreshPendingApproval(false), 1000);
    return () => clearInterval(timer);
  }, [runState.snapshot.phase, refreshPendingApproval]);

  useEffect(() => {
    if (demo || widget || !sessionId) return;
    const onFocus = () => void refreshPendingApproval();
    const onVisibility = () => {
      if (document.visibilityState === "visible") void refreshPendingApproval();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [demo, widget, sessionId, refreshPendingApproval]);

  // Issue #604 — tell the status store which conversation is on screen so
  // completion-unread markers clear when the user is actually looking.
  const {
    addStreamingSession,
    setActiveSession,
    streamingSessionIds,
    completionRevisions,
  } = useStreamingContext();
  useEffect(() => {
    setActiveSession(sessionId ?? null);
    return () => setActiveSession(null);
  }, [sessionId, setActiveSession]);

  // Issue #619 — runs are registered explicitly where they are started
  // (send / retry / regenerate), never from a reconnect: a reconnect is a
  // reaction to a status entry, so registering there would let a stale
  // entry keep itself alive.

  // Issue #604 — the backend registry can say this conversation is running
  // even when this tab is not the one streaming it (another tab/device, or
  // we navigated away and back).  Show that state until the reconnect
  // attaches and normal streaming progress takes over.
  const isSessionRunning = !!sessionId && streamingSessionIds.has(sessionId);

  // Issue #604 — when a run for this conversation finishes (in this tab,
  // another tab, or while we were navigated away), refetch its persisted
  // data. The chat SSE stream's `message_complete` is best-effort and is
  // lost when this tab is not attached; the authoritative status stream
  // still reports the finish, so use its per-session revision here. Without
  // this, React Query could keep serving the pre-answer cache (60 s
  // staleTime) and the answer only appeared after a reload.
  const completionRevision = sessionId
    ? (completionRevisions[sessionId] ?? 0)
    : 0;
  const appliedCompletionRevisionsRef = useRef<Record<string, number>>({});
  const reconciledCompletionRevisionsRef = useRef<Record<string, number>>({});
  useEffect(() => {
    if (!sessionId) return;

    // Issue #616 — the status store is authoritative for liveness.  When it
    // reports this conversation's run finished, reconcile the run-state
    // machine from the durable record too: a missed `run_terminal` frame (or
    // a socket that never closed) must not leave the view "thinking".  This
    // is skipped while a newer run is live so a late finish cannot settle it.
    const reconciled =
      reconciledCompletionRevisionsRef.current[sessionId] ?? 0;
    if (completionRevision > reconciled && !isSessionRunning) {
      reconciledCompletionRevisionsRef.current[sessionId] = completionRevision;
      void reconcileRunState();
    }

    const applied = appliedCompletionRevisionsRef.current[sessionId] ?? 0;
    if (completionRevision <= applied) return;
    appliedCompletionRevisionsRef.current[sessionId] = completionRevision;

    queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
    queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
    queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
    queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
    queryClient.invalidateQueries({ queryKey: ["message-step"] });
  }, [
    sessionId,
    completionRevision,
    isSessionRunning,
    reconcileRunState,
    queryClient,
  ]);

  // Issue #609 — inline terminal state, rendered outside the message list so
  // it is visible even when the failed turn produced no assistant bubble.
  const runTerminalCopy = terminalCopy(runState.snapshot);
  // Issue #616 — once the run is terminal (frame, close, or reconciliation)
  // the turn is over: a transport that has not closed yet must not make the
  // conversation look like it is still working.
  const runSettled = isTerminalPhase(runState.snapshot.phase);

  // ---- Issue #521: sticky scroll intent (no auto-scroll on finish) --------
  const scrollToBottom = useCallback(() => {
    virtuosoRef.current?.scrollToIndex({
      index: "LAST",
      align: "end",
      behavior: "smooth",
    });
  }, []);

  const {
    scrollerRef,
    showScrollButton,
    followOutput,
    atBottomStateChange,
    markTurnEnded,
    followNow,
    unseenComplete,
  } = useStickToBottom({
    streaming,
    handoffPending,
    scrollToBottom,
  });

  const {
    data: messagesData,
    isLoading: loadingMessages,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
  } = useInfiniteQuery<
    PaginatedMessagesResponse,
    Error,
    InfiniteData<PaginatedMessagesResponse, string | undefined>,
    ["messages", string],
    string | undefined
  >({
    queryKey: ["messages", sessionId],
    enabled: !!sessionId && (!isPending || demo || widget),
    retry: false,
    // Chat history can change while this conversation is off-screen (a run
    // continues in the background / another tab).  Reconcile on mount even
    // inside the global 60 s staleTime; completionRevisions covers finishes
    // that happen while this window is already mounted.
    refetchOnMount: "always",
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) =>
      demo
        ? getDemoMessages().then((msgs) => ({
            items: msgs.map((m) => ({
              id: m.id,
              session_id: m.session_id,
              sender: m.role as "user" | "assistant",
              content: [{ type: "text" as const, text: m.content }],
              model_id: null,
              model_name: null,
              model_provider: null,
              tool_calls: null,
              tokens_in: null,
              tokens_out: null,
              is_deleted: false,
              created_at: m.created_at,
              updated_at: m.created_at,
            })),
            has_more: false,
          }))
        : widget
          ? getWidgetMessages().then((msgs) => ({
              items: msgs.map((m) => ({
                id: m.id,
                session_id: m.session_id,
                sender: m.role as "user" | "assistant",
                content: [{ type: "text" as const, text: m.content }],
                model_id: null,
                model_name: null,
                model_provider: null,
                tool_calls: null,
                tokens_in: null,
                tokens_out: null,
                is_deleted: false,
                created_at: m.created_at,
                updated_at: m.created_at,
              })),
              has_more: false,
            }))
          : listMessages(sessionId, { before: pageParam, limit: MESSAGES_PER_PAGE }),
    getNextPageParam: (lastPage) =>
      lastPage.has_more && lastPage.items.length > 0
        ? buildCursor(lastPage.items[0])
        : undefined,
    refetchInterval: false,
  });

  // Flatten pages into a single oldest→newest messages array for display.
  // The backend returns each page's items already in chronological
  // (oldest→newest) order, and pages are stored newest-chunk-first (page[0] =
  // most recent, later pages = older).  So we reverse the pages array before
  // flattening to yield a single fully-chronological list (Issue #515 page-
  // flatten ordering bug).  Without the reverse, once older pages load on
  // scroll-up the older messages get appended after (below) the newest ones.
  const messages: any[] = useMemo(
    () => [...(messagesData?.pages ?? [])].reverse().flatMap((p: { items: any[] }) => p.items),
    [messagesData],
  );

  // react-virtuoso's firstItemIndex must stay constant when items are appended
  // at the tail and DECREASE by exactly the number of items prepended at the
  // head. Older pages (pages[1..]) are the only prepends.
  const firstItemIndex = useMemo(
    () => computeFirstItemIndex(messagesData?.pages),
    [messagesData],
  );

  // Allow streaming invalidation to refetch only the latest (first) page
  const refetchLatestPage = useCallback(() => {
    // Re-fetch the latest page by calling the infinite query's refetch
    // with a filter that only refetches the first page index (most recent messages).
    // Fallback: invalidate the query entirely if refetchPages is unavailable.
    queryClient.invalidateQueries({ queryKey: ["messages", sessionId], refetchType: "active" });
    // Message edits/regenerations change a step's stored body (Issue #539), so
    // drop the lazily cached step bodies to avoid rendering stale text.
    queryClient.invalidateQueries({ queryKey: ["message-step"] });
  }, [sessionId, queryClient]);

  // Count user messages for CTA trigger (demo mode only)
  const userMessageCount = (messages || []).filter((m: any) => m.sender === "user").length;

  // Fetch models to determine if selected model supports thinking
  // (skipped in demo mode to avoid 401 triggering auto-refresh)
  interface ModelInfo {
    id: string;
    name: string;
    thinking_enabled: boolean;
    reasoning_effort?: string | null;
    provider: string;
    context_length?: number | null;
  }
  const { data: modelList } = useQuery({
    queryKey: ["models"],
    queryFn: () => api<ModelInfo[]>("/models"),
    // Issue #622 — /models is user-only; embedded guests get 401s.
    enabled: !demo && !widget,
  });
  const effectiveModelId =
    pendingFlag ? (pendModelId ?? undefined) : (selectedModelId ?? undefined);
  const selectedModel = useMemo(
    () => (modelList || []).find((m) => m.id === effectiveModelId),
    [modelList, effectiveModelId],
  );
  const modelSupportsThinking = selectedModel?.thinking_enabled === true;

  // DeepSeek ignores temperature while thinking is enabled (reasoning effort
  // other than "none"). Disable the slider and hint so users aren't misled.
  const temperatureDisabled =
    modelSupportsThinking && reasoningEffortValue !== "none";

  // Resolve the selected model's effective default reasoning effort so the
  // "Default" dropdown option can show what it actually means (Issue #506).
  const resolvedDefaultEffort = useMemo(() => {
    if (!selectedModel) return null;
    if (selectedModel.thinking_enabled === false) return "none";
    if (selectedModel.reasoning_effort) {
      const v = selectedModel.reasoning_effort;
      // Collapse legacy aliases (DeepSeek maps medium/xhigh → high).
      return v === "medium" || v === "xhigh" ? "high" : v;
    }
    // DeepSeek thinking defaults to "high" when the model leaves it unset.
    if (selectedModel.provider === "deepseek") return "high";
    return null;
  }, [selectedModel]);

  const defaultEffortLabel =
    resolvedDefaultEffort === "none"
      ? "Default (None)"
      : resolvedDefaultEffort
        ? `Default (${resolvedDefaultEffort.charAt(0).toUpperCase()}${resolvedDefaultEffort.slice(1)})`
        : "Default";

  const reasoningEffortOptions = useMemo(
    () => [
      { label: defaultEffortLabel, value: "default" },
      { label: "None", value: "none" },
      { label: "Low", value: "low" },
      { label: "High", value: "high" },
      { label: "Max", value: "max" },
    ],
    [defaultEffortLabel],
  );

  // Auto-select a model for pending sessions (no backend session to provide
  // a default yet — mirrors backend create_session logic).
  //
  // Rules:
  //   1. If exactly one model exists → auto-select it.
  //   2. If multiple models exist → auto-select "Auto (Recommended)".
  //
  // NOTE: Must NOT fire when the user has explicitly chosen "Auto" mode or
  // a specific model — the checks for !pendModelId and !pendAutoRoute
  // prevent overriding the user's choice (Issue #400, Issue #479).
  useEffect(() => {
    if (pendingFlag && modelList && modelList.length > 0 && !pendModelId && !pendAutoRoute) {
      if (modelList.length === 1) {
        setPendModelId(modelList[0].id);
      } else {
        setPendAutoRoute(true);
        // pendModelId stays undefined; the model value resolves to
        // AUTO_ROUTE_VALUE via (pendAutoRoute && !pendModelId).
      }
    }
  }, [pendingFlag, modelList, pendModelId, pendAutoRoute]);

  // Reset all streaming state when the session changes (mount with new
  // sessionId or fresh mount). This prevents stale streamingContent,
  // pendingUserMessage, etc. from bleeding into the new session.
  //
  // NOTE: We intentionally do NOT call stopStream(sessionId) in a cleanup
  // effect here.  React StrictMode double-mounts components in dev, so a
  // cleanup-based stopStream would fire DELETE /chat/session/:id/stream on
  // every mount, setting a Redis cancel flag (60 s TTL) that cancels the
  // next message the user sends (Issue #124).  Stream abort on unmount is
  // handled inside useStream.ts, and stale session–switch state is cleared
  // by the state‑reset effect below.
  //
  // Issue #455: Because React reuses the same ChatWindow when navigating
  // between sessions in the same route, the useStream hook's internal
  // streaming state would persist across navigations.  We call
  // resetStream() to clear it without cancelling the background agent.
  useEffect(() => {
    resetStream();
    // Reset reconnect guard so navigating back to this session can
    // re-establish the SSE connection.  Only on sessionId change —
    // NOT when temperature/crossSessionMemory props change during
    // the isPending→session-loaded transition (which would race with
    // handleSend's reconnectAttemptedRef.current=true guard).
    reconnectAttemptedRef.current = false;
    // Clear stopped-session tracking so a new session can reconnect.
    stoppedSessionsRef.current.clear();
    setStreamingContent("");
    setStreamingSegments([]);
    setStreamingMessageId(null);
    setStreamError(null);
    setHandoffPending(false);
    preserveAnswerRef.current = false;
    setFollowUpQuestions([]);
    setStreamingTokens(null);
    setPendingUserMessage(null);
    setEditingMsgId(null);
    setRegeneratingMsgId(null);
    setSessionTemperature(temperature ?? null);
    setThinkingEnabled(thinkingEnabledProp ?? null);
    setReasoningEffort(reasoningEffortProp ?? null);
    setLocalCrossSessionMemory(crossSessionMemoryEnabled ?? null);
    setAutopilotState(INITIAL_AUTOPILOT_STATE);
    setIsAutopilotMode(false);
    // Issue #762 — a new conversation starts in Chat mode with no plan ready.
    setIsPlanMode(false);
    setPlanReady(null);
    queryClient.invalidateQueries({ queryKey: ["memory"] });
  }, [sessionId, queryClient, resetStream]);

  // Sync sessionTemperature and localCrossSessionMemory when their props
  // change (e.g., during the isPending→session-loaded transition).
  // Kept SEPARATE from the reset effect above so prop changes don't
  // reset reconnectAttemptedRef and race with handleSend.
  useEffect(() => {
    setSessionTemperature((prev) => {
      const next = temperature ?? null;
      return prev !== next ? next : prev;
    });
  }, [temperature]);
  useEffect(() => {
    setThinkingEnabled((prev) => {
      const next = thinkingEnabledProp ?? null;
      return prev !== next ? next : prev;
    });
  }, [thinkingEnabledProp]);
  useEffect(() => {
    setReasoningEffort((prev) => {
      const next = reasoningEffortProp ?? null;
      return prev !== next ? next : prev;
    });
  }, [reasoningEffortProp]);
  useEffect(() => {
    setLocalCrossSessionMemory((prev) => {
      const next = crossSessionMemoryEnabled ?? null;
      return prev !== next ? next : prev;
    });
  }, [crossSessionMemoryEnabled]);

  // ---- Issue #455: Reconnect to a running agent on mount -----------------
  // When navigating back to a session where the agent is still running,
  // open a reconnect SSE stream to resume live updates.
  const [reconnecting, setReconnecting] = useState(false);
  const reconnectAttemptedRef = useRef(false);
  const stoppedSessionsRef = useRef(new Set<string>());
  // Bounded stall recovery — see MAX_STALL_RECOVERIES.
  const stallRecoveryRef = useRef({ count: 0, lastAt: 0 });

  useEffect(() => {
    // Only for normal chat sessions — not demo or widget.
    // Skip reconnect if user explicitly stopped this session (Issue #457).
    if (demo || widget || pendingFlag || !sessionId || reconnectAttemptedRef.current || stoppedSessionsRef.current.has(sessionId)) {
      return;
    }

    let cancelled = false;

    const checkAndReconnect = async () => {
      try {
        const status = await getStreamStatus(sessionId);
        if (cancelled) return;
        if (status.active) {
          setReconnecting(true);
          const reconnectHandlers = buildStreamHandlers('reconnect');
          // If the active stream is an autopilot, pre-set the panel state
          // immediately (before autopilot_turn_start arrives) so the panel
          // shows even if that event already scrolled past the buffer.
          if (status.autopilot) {
            setAutopilotState({
              currentTurn: status.current_turn ?? 1,
              maxTurns: status.max_turns ?? 20,
              status: "executing",
            });
            setIsAutopilotMode(true);
          }
          await startReconnect(sessionId, {
            ...reconnectHandlers,
            // Attached: the run may continue for minutes, but the banner
            // must not stay up for its whole duration.
            onStreamStart: () => setReconnecting(false),
            onClose: () => {
              if (!cancelled) {
                setReconnecting(false);
                setAutopilotState(INITIAL_AUTOPILOT_STATE);
                setIsAutopilotMode(false);
                reconnectHandlers.onClose();
              }
            },
          });
        } else if (status.paused) {
          // Stream ended but autopilot is paused — restore the paused
          // state so the panel with resume buttons shows when navigating
          // back to this session (Issue #446).
          setIsAutopilotMode(true);
          setAutopilotState((prev) => ({
            ...prev,
            status: "paused",
            pauseReason: "Autopilot was paused",
          }));
        } else if (status.autopilot && status.run_state) {
          // Stream ended with autopilot in a terminal state (COMPLETED,
          // FAILED, CANCELLED).  Restore the panel showing the outcome
          // so navigating back after an autopilot crash shows the error.
          const terminalStatus = status.run_state === "COMPLETED"
            ? "complete"
            : status.run_state === "FAILED"
              ? "error"
              : "max_turns";
          setIsAutopilotMode(true);
          setAutopilotState((prev) => ({
            ...prev,
            currentTurn: status.current_turn ?? prev.currentTurn,
            maxTurns: status.max_turns ?? prev.maxTurns,
            status: terminalStatus as AutopilotState["status"],
            errorMessage: terminalStatus === "error" && status.run_state
              ? `Autopilot ${status.run_state.toLowerCase()}`
              : undefined,
          }));
        }
      } catch {
        // Stream status check failed — session may not exist yet.
        // This is normal for lazy-created sessions.
      } finally {
        if (!cancelled) {
          setReconnecting(false);
        }
      }
    };

    checkAndReconnect();

    return () => {
      cancelled = true;
    };
    // isSessionRunning is a trigger, not an input: when the status store
    // learns that a run started in this already-open conversation (another
    // tab/device), re-check and attach to it as well.
  }, [
    sessionId,
    demo,
    widget,
    pendingFlag,
    startReconnect,
    queryClient,
    isSessionRunning,
  ]);

  // Auto-scroll to bottom when messages finish loading (existing session)
  useEffect(() => {
    if (prevLoadingRef.current && !loadingMessages && messages?.length) {
      // Small delay to let Virtuoso layout settle
      setTimeout(() => {
        virtuosoRef.current?.scrollToIndex({ index: "LAST", behavior: "auto" });
      }, 50);
    }
    prevLoadingRef.current = loadingMessages;
  }, [loadingMessages, messages]);

  // Clear editing state once the edited message is confirmed gone from the list
  useEffect(() => {
    if (editingMsgId && messages) {
      const stillExists = messages.some((m: any) => m.id === editingMsgId);
      if (!stillExists) {
        setEditingMsgId(null);
      }
    }
  }, [messages, editingMsgId]);

  // In demo mode, when persisted messages arrive from Redis after a stream
  // completes, clear the streaming bubble so the real messages show instead.
  const prevMessagesLenRef = useRef(0);
  useEffect(() => {
    if (demo && messages && messages.length > 0 && messages.length > prevMessagesLenRef.current && streamingMessageId) {
      setStreamingContent("");
      setStreamingSegments([]);
      setStreamingMessageId(null);
    }
    prevMessagesLenRef.current = messages?.length ?? 0;
  }, [demo, messages, streamingMessageId]);

  // ---- Issue #515: Reconciliation effect ---------------------------------
  // When the stream finishes (message_complete), the messages query refetch
  // will eventually land.  The reconciliation effect:
  //   1. Clears the streaming bubble (content, reasoning, tool events, tokens)
  //      if a persisted assistant message with streamingMessageId exists.
  //   2. Ends the follow-output handoff now that the persisted row is in the
  //      list (Virtuoso has already followed it into view via followOutput).
  // We intentionally do NOT add content to message_complete — the refetch is
  // the single source of truth for persisted messages.
  useEffect(() => {
    // Only run in send mode (not demo, not autopilot, not regenerate/edit).
    if (!streamingMessageId || demo || isAutopilotMode || (regeneratingMsgId != null) || (editingMsgId != null)) {
      return;
    }

    const messagesArray = messages || [];
    const hasPersistedStreamingRow = messagesArray.some(
      (m: any) => m.id === streamingMessageId && m.sender === "assistant" && !m.is_deleted,
    );

    if (hasPersistedStreamingRow) {
      // Persisted row has arrived — clear the local bubble and end the
      // handoff window so Virtuoso stops following output.
      setStreamingContent("");
      setStreamingSegments([]);
      setStreamingMessageId(null);
      setStreamingTokens(null);
      setHandoffPending(false);
    }
  }, [messages, streamingMessageId, demo, isAutopilotMode, regeneratingMsgId, editingMsgId]);

  // ---- Fetch follow-up questions after stream closes (Issue #126) -----------
  // The backend now generates follow-up questions in a background task so
  // the SSE stream can close immediately after message_complete.  This
  // helper polls the follow-up endpoint once after a short delay.
  const fetchFollowUpQuestions = useCallback(
    (sid: string, setter: (questions: string[]) => void) => {
      const BASE_URL = import.meta.env.VITE_API_URL || "/api";
      const endpoint = demo
        ? `${BASE_URL}/demo/session/follow-up-questions`
        : widget
          ? `${BASE_URL}/widget/session/follow-up-questions`
          : `${BASE_URL}/chat/session/${sid}/follow-up-questions`;
      setTimeout(async () => {
        try {
          const token = getToken();
          const res = await fetch(
            endpoint,
            { headers: token ? { Authorization: `Bearer ${token}` } : {} },
          );
          if (res.ok) {
            const data = await res.json();
            if (data.questions && data.questions.length > 0) {
              setter(data.questions);
            }
          }
        } catch {
          // Follow-up questions are optional — silently ignore failures
        }
      }, 1500);
    },
    [demo, widget],
  );

  // ---- Shared stream handler factory (Issue #457) ---------------------------
  // Builds the handler object passed to startStream, startReconnect,
  // startRegenerateStream, or startEditStream.  Keeps 4 nearly-identical
  // handler sets in sync without code duplication.
  const buildStreamHandlers = useCallback(
    (mode: 'send' | 'reconnect' | 'regenerate' | 'edit' | 'autopilot') => {
      const isReconnect = mode === 'reconnect';
      const isRegenerate = mode === 'regenerate';
      const isEdit = mode === 'edit';
      const isSend = mode === 'send';
      const isAutopilot = mode === 'autopilot';

      return {
        onToken: (token: string, msgId: string) => {
          setStreamingMessageId((prev) => {
            if (prev === null && isAutopilot) {
              // First token of a new turn — invalidate messages so
              // this turn's persisted user message appears from the DB.
              // Don't clear pendingUserMessage here — the onStreamStart
              // handler already invalidated messages when the SSE
              // connection opened, so the refetch should arrive soon.
              // pendingUserMessage will be cleared naturally by the
              // onMessageComplete / onAutopilotTurnStart refetch cycle.
              refetchLatestPage();
            }
            return prev ?? msgId;
          });
          setStreamingContent((prev) => prev + token);
        },
        onReasoningToken: (delta: string, msgId: string) => {
          setStreamingMessageId((prev) => prev ?? msgId);
          setStreamingSegments((prev) => appendReasoningDelta(prev, delta));
        },
        onToolStart: (data: Record<string, unknown>) => {
          setStreamingSegments((prev) =>
            appendToolStart(prev, data as { tool_name: string; tool_call_id?: string; arguments?: Record<string, unknown>; batch_id?: string })
          );
        },
        onToolResult: (data: Record<string, unknown>) => {
          setStreamingSegments((prev) =>
            appendToolResult(prev, data as { tool_name?: string; tool_call_id?: string; success?: boolean; result_summary?: unknown; batch_id?: string })
          );
        },
        onStepComplete: () => {
          // Refresh the footer immediately instead of waiting for the 3s poll;
          // the backend's live overlay has the in-flight round by now.
          queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
        },
        onFollowUpQuestions: (questions: string[]) => {
          setFollowUpQuestions(questions);
        },
        onTagsUpdated: () => {
          queryClient.invalidateQueries({ queryKey: ["sessions"] });
        },
        // Issue #694 — the run paused for a remote-command approval.
        onChatApprovalRequired: (data: PendingApproval) => {
          approvalRevisionRef.current += 1;
          suppressedApprovalRef.current = null;
          setPendingApproval(data);
        },
        // Issue #635 — non-fatal setup warnings (e.g. a subagent delegate
        // that could not be built).  Suppress on reconnect: the event was
        // already shown when the run started; replaying it would duplicate
        // the toast.
        onWarning: isReconnect
          ? () => { /* already reported when the run started */ }
          : (data: Record<string, unknown>) => {
              const code = String(data.code || "warning");
              notification.warning({
                // Issue #721 — a gated workspace action was skipped because
                // its approval request could not be saved.
                message: code === "subagent_delegate_build_failed"
                  ? "A delegated agent could not be enabled"
                  : code === "workspace_approval_state_error"
                    ? "A workspace action did not run"
                    : "Warning",
                description: String(
                  data.message || "The run continued without it.",
                ),
                placement: "bottomRight",
                duration: 6,
              });
            },
        onMemoryUpdated: isReconnect
          ? () => { /* Sidebar auto-refreshes on session invalidation */ }
          : (data: { action: string; key: string | null; success: boolean; tool_name: string }) => {
              queryClient.invalidateQueries({ queryKey: ["memory", sessionId] });
              if (data.action === "saved") {
                notification.success({
                  message: "Information saved",
                  description: "I'll remember this for next time.",
                  placement: "bottomRight",
                  duration: 4,
                });
              } else if (data.action === "deleted") {
                notification.info({
                  message: "Memory deleted",
                  description: "Memory entry has been removed.",
                  placement: "bottomRight",
                  duration: 4,
                });
              } else if (data.action === "needs_confirmation") {
                notification.warning({
                  message: "Memory confirmation needed",
                  description: "Please confirm the memory in the memory panel.",
                  placement: "bottomRight",
                  duration: 4,
                });
              } else {
                notification.error({
                  message: "Memory update failed",
                  description: data.success === false
                    ? `An error occurred while updating the memory${data.key ? ` ("${data.key}")` : ""}.`
                    : `The memory tool "${data.tool_name}" returned an unexpected action: "${data.action}".`,
                  placement: "bottomRight",
                  duration: 4,
                });
              }
            },
        // ---- Autopilot event handlers -----------------------------------
        onAutopilotTurnStart: (data: { turn: number; max_turns: number }) => {
          // Clear streaming state so each turn appears as its own
          // user → assistant message pair (the DB already has separate
          // messages per turn; the refetch on message_complete will
          // show the previous turn's exchange cleanly).
          setStreamingContent("");
          setStreamingSegments([]);
          setStreamingMessageId(null);
          // Invalidate now so the PREVIOUS turn's persisted messages
          // (user + assistant) appear from the DB.  The NEW turn's user
          // message is being persisted by run_agent_stream right after
          // this event was emitted — by the time the refetch arrives
          // the DB will have it too.
          refetchLatestPage();
          setAutopilotState((prev) => ({
            ...prev,
            currentTurn: data.turn,
            maxTurns: data.max_turns,
            status: "executing" as const,
          }));
          setIsAutopilotMode(true);
        },
        onAutopilotTurnComplete: (_data: { turn: number; max_turns: number }) => {
          // Progress updated on next turn start; nothing extra needed.
        },
        onAutopilotComplete: (data: { summary: string; turn: number }) => {
          setAutopilotState((prev) => ({
            ...prev,
            status: "complete" as const,
            summary: data.summary,
          }));
          refetchLatestPage();
          // Removed: session query not needed for lazy sessions
          queryClient.invalidateQueries({ queryKey: ["sessions"] });
          queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
          queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
        },
        onAutopilotMaxTurns: (_data: { max_turns: number }) => {
          setAutopilotState((prev) => ({
            ...prev,
            status: "max_turns" as const,
          }));
          queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
          // Removed: session query not needed for lazy sessions
          queryClient.invalidateQueries({ queryKey: ["sessions"] });
          queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
          queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
        },
        onAutopilotPause: (data: { reason: string; turn: number }) => {
          autopilotPausedRef.current = true;
          setAutopilotState((prev) => ({
            ...prev,
            status: "paused" as const,
            pauseReason: data.reason,
            currentTurn: data.turn,
          }));
        },
        onAutopilotResume: (data: { turn: number; max_turns: number }) => {
          autopilotPausedRef.current = false;
          setAutopilotState((prev) => ({
            ...prev,
            currentTurn: data.turn,
            maxTurns: data.max_turns,
            status: "executing" as const,
          }));
        },
        // ---- Background task progress (Issue #449) -----------------------
        onProgress: (data: { turn: number; max_turns: number; message: string }) => {
          setAutopilotState((prev) => ({
            ...prev,
            currentTurn: data.turn,
            maxTurns: data.max_turns,
          }));
        },
        // ---- Workflow step progress (MAF 1.19.0 multi-step) ---------------
        onWorkflowStep: (data: {
          step_id: string;
          step_index: number;
          total_steps: number;
          status: "started" | "completed" | "failed" | "bypassed";
          error?: { message: string; type: string };
        }) => {
          setWorkflowStep((prev) => ({
            ...prev,
            [data.step_id]: {
              stepIndex: data.step_index,
              totalSteps: data.total_steps,
              status: data.status,
              error: data.error,
            },
          }));
        },
        // ------------------------------------------------------------------
        onSummarized: isReconnect
          ? () => { /* No notification during reconnect */ }
          : (data: { summarized_message_count: number }) => {
              notification.info({
                message: "Conversation Summarized",
                description: `Compressed ${data.summarized_message_count} earlier messages to save context space.`,
                placement: "topRight",
                duration: 4,
              });
            },
        onMessageComplete: (data: {
          message_id?: string;
          tokens_in?: number;
          tokens_out?: number;
        }) => {
          dispatchRunState({
            type: "message_complete",
            messageId: data.message_id,
          });
          if (isRegenerate) setRegeneratingMsgId(null);
          if (isSend || isEdit || isAutopilot) setPendingUserMessage(null);

          // In normal chat send mode we keep the streaming bubble visible
          // during the handoff to the persisted message.
          // The reconciliation effect clears it once the persisted row arrives.
          if (!isAutopilot && !(isSend && !demo)) setStreamingSegments([]);
          if (data.tokens_in || data.tokens_out) {
            setStreamingTokens({
              tokens_in: data.tokens_in || 0,
              tokens_out: data.tokens_out || 0,
            });
          }
          // Stop the live duration timer — the response is complete.
          setStreamingStart(null);
          setStreamingDuration(null);

          if (isSend && !demo) {
            // Chat mode: keep the streaming bubble visible until the persisted
            // assistant row (with the same message_id) lands in the messages
            // query.  The reconciliation effect clears the bubble then.  We
            // still refetch here to pull in the freshly persisted row.
            //
            // The persisted row arrives asynchronously AFTER the stream closes,
            // so keep Virtuoso following the list until it does.
            setHandoffPending(true);
            refetchLatestPage();
            // Removed: session query not needed for lazy sessions
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
            queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
            // Mark the turn ended so the scroll-to-bottom badge appears
            // if the user is not at the bottom.
            markTurnEnded();
          } else if (isSend && demo) {
            // Demo mode: keep streamingMessageId so the streaming content
            // bubble remains visible as the final message.
            setHandoffPending(false);
            setStreamingMessageId(data.message_id || "demo-response");
            markTurnEnded();
          } else if (isReconnect) {
            // Reconnect: update tokens without clearing streaming state;
            // onClose handles the final cleanup.
            setHandoffPending(false);
            refetchLatestPage();
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            markTurnEnded();
          } else if (isAutopilot) {
            // Autopilot: don't clear streaming state between turns — the
            // autopilot_turn_start/complete events handle the UI.
            setHandoffPending(false);
            refetchLatestPage();
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
          } else {
            // Regenerate / Edit: clear streaming state and refetch.
            setHandoffPending(false);
            setStreamingContent("");
            setStreamingSegments([]);
            setStreamingMessageId(null);
            refetchLatestPage();
            // Removed: session query not needed for lazy sessions
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
            queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
            markTurnEnded();
          }
        },
        onRunTerminal: (data: RunTerminalEvent["data"]) => {
          // Issue #616 — adopt the producer's terminal outcome immediately.
          // The socket closing (or never closing) is not the authority.
          // Issue #634 — a failed/lost run may still have printed the answer
          // (`persist_failed`: produced but not saved).  Keep that bubble.
          if (data.outcome === "failed" || data.outcome === "lost") {
            preserveAnswerRef.current = true;
          }
          dispatchRunState({
            type: "run_terminal",
            outcome: data.outcome,
            errorCode: data.error_code,
            message: data.message,
            messageId: data.message_id,
            persisted: data.persisted,
          });
          // Issue #694 — the approval row is the durable source of truth.
          // The SSE event is best-effort (a cancel/retry can race the stream
          // handover); fetching on the terminal frame guarantees the card
          // appears without a browser refresh.
          if (data.outcome === "paused") {
            void refreshPendingApproval(false);
            setTimeout(() => void refreshPendingApproval(false), 400);
          }
        },
        onTransportError: (err: string) => {
          // The connection dropped mid-run (backend killed, network loss).
          // Close-while-running resolves to `lost` in the state machine —
          // never a silent stop, and never an "agent failed" toast.
          console.warn("Chat stream transport error:", err);
          dispatchRunState({ type: "stream_closed" });
          void reconcileRunState();
        },
        onError: (err: string) => {
          // Issue #634 — the error does not mean nothing was produced; keep
          // whatever streamed before it so the user still has the text.
          preserveAnswerRef.current = true;
          dispatchRunState({ type: "error", message: err });
          if (isRegenerate) setRegeneratingMsgId(null);
          if (isEdit) setEditingMsgId(null);
          if (isSend || isEdit) setPendingUserMessage(null);
          setStreamingTokens(null);
          setStreamError(err);
          // An error aborts the turn — no handoff to a persisted message.
          setHandoffPending(false);
          if (isAutopilot) {
            setIsAutopilotMode(true);
            setAutopilotState((prev) => ({
              ...prev,
              status: "error" as const,
              errorMessage: err,
            }));
          }
          if (!isReconnect) {
            message.error(err || (isEdit ? "Edit failed" : isRegenerate ? "Regenerate failed" : "Request failed"));
          } else {
            console.error("Reconnect stream error:", err);
          }
        },
        // ---- Liveness recovery (Issue #604 follow-up) ---------------------
        // The watchdog aborted a silent stream.  Reconnect from the stored
        // cursor: the server replays only what this tab has not applied, so
        // the answer continues instead of duplicating or requiring a reload.
        onStall: (stalledSessionId: string) => {
          dispatchRunState({ type: "stall" });
          const now = Date.now();
          const state = stallRecoveryRef.current;
          if (now - state.lastAt > STALL_RECOVERY_WINDOW_MS) state.count = 0;
          state.lastAt = now;

          if (state.count >= MAX_STALL_RECOVERIES) {
            // Recovery has given up: the run is `lost` (rendered inline),
            // not a silent spinner.  Clear the tab-local transport so the
            // lost state and its Retry are actually visible (Issue #616);
            // the durable record is reconciled by the status-store effect.
            resetStream();
            setHandoffPending(false);
            setStreamingContent("");
            setStreamingSegments([]);
            setStreamingMessageId(null);
            setStreamingTokens(null);
            setStreamingStart(null);
            setStreamingDuration(null);
            setWorkflowStep({});
            dispatchRunState({ type: "stream_closed" });
            message.error(
              "Lost the live connection to this run. Refresh the page to catch up.",
            );
            queryClient.invalidateQueries({
              queryKey: ["messages", stalledSessionId],
            });
            return;
          }
          state.count += 1;
          setTimeout(() => {
            void startReconnect(
              stalledSessionId,
              buildStreamHandlers("reconnect"),
            );
          }, 750);
        },
        // The resume cursor fell out of the server's replay buffer, so the
        // in-memory partial answer may have a hole.  Reload the persisted
        // message rather than showing a corrupt transcript.
        onResync: () => {
          void reconcileRunState();
          queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
        },
        onClose: () => {
          // Issue #694 — the durable approval row may outlive the SSE event
          // (paused run, replay gap, cancel/retry handover).  A closed stream
          // is a cheap, reliable point to reconcile it.  Do not clear a live
          // card from this fallback; only an empty mount/focus reconciliation
          // may clear.
          void refreshPendingApproval(false);
          setTimeout(() => void refreshPendingApproval(false), 400);
          dispatchRunState({ type: "stream_closed" });
          // The server record is the authority; confirm the outcome when
          // the transport closes (mount/focus also reconcile).
          void reconcileRunState();
          if (isRegenerate) setRegeneratingMsgId(null);
          if (isEdit) setEditingMsgId(null);
          if (isSend || isEdit) setPendingUserMessage(null);
          // Issue #515: in normal chat send mode we keep the streaming bubble
          // visible until the reconciliation effect clears it — clearing here
          // would leave an empty tail before the refetch lands.  For
          // demo/widget/reconnect/autopilot the stream ending is terminal, so
          // clear the bubble immediately.
          if (!(isSend && !demo)) {
            // This stream ending is terminal (demo/widget/reconnect/autopilot)
            // or the turn was not a normal send — cancel any handoff so
            // Virtuoso stops following.  In send mode onClose does NOT cancel
            // the handoff started in onMessageComplete (React batches both into
            // one commit), so Virtuoso keeps following until the persisted row
            // lands.
            setHandoffPending(false);
            // Issue #634 — when the turn failed after printing the answer, the
            // streamed bubble is the only copy: never clear it here (a late
            // reconnect close would otherwise erase a produced answer).
            if (!preserveAnswerRef.current) {
              setStreamingContent("");
              setStreamingSegments([]);
              setStreamingMessageId(null);
              setStreamingTokens(null);
              setWorkflowStep({});
            }
          }
          // Stop the live duration timer when the stream ends.
          setStreamingStart(null);
          setStreamingDuration(null);
          if (isAutopilot) {
            // Do NOT reset autopilotState to INITIAL here.  The individual
            // event handlers (onAutopilotPause, onAutopilotComplete,
            // onAutopilotMaxTurns, onError) already set the correct final
            // status.  Resetting here races with those handlers because
            // React 18 batches state updates across microtask boundaries
            // (the SSE onmessage → onclose gap in fetch-event-source).
            // The user explicitly cancels via handleStop which calls
            // setAutopilotState(INITIAL_AUTOPILOT_STATE) directly.
            // Query invalidation is handled by the individual event
            // handlers (onAutopilotComplete, onAutopilotMaxTurns,
            // onMessageComplete) — no need to repeat it here.
          } else if (!demo) {
            refetchLatestPage();
            // Removed: session query not needed for lazy sessions
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
            queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
          } else {
            refetchLatestPage();
          }
          if (!isReconnect) {
            fetchFollowUpQuestions(sessionId, setFollowUpQuestions);
            // Re-fetch sessions after a delay so auto-generated tags appear
            setTimeout(() => {
              queryClient.invalidateQueries({ queryKey: ["sessions"] });
            }, 3000);
          }
        },
      };
    },
    [
      sessionId, queryClient, demo,
      setStreamingContent, setStreamingSegments, setStreamingMessageId,
      setStreamError, setFollowUpQuestions, setStreamingTokens,
      setPendingUserMessage, setRegeneratingMsgId, setEditingMsgId,
      setHandoffPending,
      fetchFollowUpQuestions, refetchLatestPage,
      startReconnect, resetStream, dispatchRunState, reconcileRunState,
      refreshPendingApproval,
    ],
  );

  const handleSend = useCallback(async () => {
    if (!inputValue.trim() || streaming) return;
    // Clear any stale streaming id / handoff from a previous turn so the
    // optimistic bubble is never suppressed for this new stream.
    setStreamingMessageId(null);
    setHandoffPending(false);
    // Issue #634 — a new turn starts with a clean preserve flag.
    preserveAnswerRef.current = false;
    const content = inputValue.trim();
    // Keep the attachments so a 409 (session busy) can restore the send.
    const filesToRestore = pendingFiles;
    setInputValue("");
    setStreamingContent("");
    setStreamingSegments([]);
    setStreamError(null);
    setFollowUpQuestions([]);
    setStreamingTokens(null);
    beginRun();
    dispatchRunState({ type: "stream_open" });
    if (sessionId) addStreamingSession(sessionId);

    // ---- Edit mode: streaming, like regenerate but on the user message ----
    if (editingMsgId) {
      const msgId = editingMsgId;

      // Show the new user message + thinking dots, same as regenerate.
      // Keep editingMsgId set so the old message stays hidden during streaming.
      setPendingUserMessage({
        id: `pending-edit-${Date.now()}`,
        content,
      });

      // Jump to bottom and re-engage following when editing.
      followNow();

      startEditStream(sessionId, msgId, content, sessionTemperature ?? undefined, {
        ...buildStreamHandlers('edit'),
        onStreamStart: () => {
          // Start the live duration timer for edit mode.
          setStreamingStart(Date.now());
        },
        onMessageComplete(data) {
          // Don't clear editingMsgId here — the refetch hasn't completed yet.
          // It gets cleared by the useEffect below when messages update.
          setPendingUserMessage(null);
          setStreamingContent("");
          setStreamingSegments([]);
          setStreamingMessageId(null);
          if (data.tokens_in || data.tokens_out) {
            setStreamingTokens({ tokens_in: data.tokens_in || 0, tokens_out: data.tokens_out || 0 });
          }
          refetchLatestPage();
          // Removed: session query not needed for lazy sessions
          queryClient.invalidateQueries({ queryKey: ["sessions"] });
          queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
          queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
        },
      });
      return;
    }

    // ---- Normal send mode ----
    // Optimistic: show the user message immediately
    setPendingUserMessage({
      id: `pending-user-${Date.now()}`,
      content,
    });

    const fileIds = pendingFiles.map((f) => f.file_id);
    setPendingFiles([]);

    // Jump to bottom and re-engage following when sending a new message.
    followNow();

    // Build session_data for lazy session creation (Phase 2)
    // This is kept as a fallback even with eager creation (Issue #478):
    // if the eager POST beats the lazy-session POST the backend can
    // still create the session inline.
    const sessionData = pendingFlag
      ? {
          title: "New Chat",
          auto_route_enabled: pendAutoRoute,
          auto_select_tools: pendAutoSelectTools,
          selected_model_id: pendModelId || null,
          selected_template_id: pendTemplateId || null,
          selected_skill_id: pendSkillId || null,
          thinking_enabled: thinkingEnabled,
          reasoning_effort: reasoningEffort,
          temperature: sessionTemperature,
          active_tool_ids: pendActiveToolIds.length > 0 ? pendActiveToolIds : null,
          // Issue #687 — account bindings picked before the session exists.
          tool_accounts:
            Object.keys(pendToolAccounts).length > 0 ? pendToolAccounts : null,
          // Issue #692 — workspace picked before the session exists.
          workspace_connection_id: pendWorkspaceId,
          // Issue #711 — the session's workspace access level and directory.
          workspace_access: pendWorkspaceAccess,
          workspace_path: pendWorkspacePath,
          // Issue #526 — file the lazily-created session into the folder the
          // user started it from.  undefined (no folder pick) becomes null,
          // which means "Unfiled".
          folder_id: folderId ?? null,
        }
      : undefined;

    // Issue #609 — remember this turn so a terminal failure can offer Retry.
    lastTurnRef.current = {
      content,
      fileIds: fileIds.length > 0 ? fileIds : undefined,
      temperature: sessionTemperature ?? undefined,
      sessionData,
      autopilot: isAutopilotMode,
      // Issue #762 — a plan answer is retried as a plan answer.
      plan: isPlanMode && !isAutopilotMode,
    };

    // Prevent the mount-time reconnect effect from firing after
    // we just sent a message.  Without this guard, the effect re-runs
    // when pendingFlag transitions from true → false (lazy session
    // creation) and finds the stream already active via getStreamStatus,
    // causing a spurious "Reconnecting to live session" flash and a
    // duplicate SSE subscription to the bridge.
    reconnectAttemptedRef.current = true;

    // Lazy session creation is handled by the session_data fallback in the
    // SSE POST body below — no separate createSession call needed (which
    // would generate a different server-side ID and create a duplicate).
    if (isAutopilotMode) {
      // ---- Autopilot mode: stream with autopilot flag ----------------------
      setAutopilotState({
        currentTurn: 1,
        maxTurns: 20,
        status: "executing",
      });
      // Jump to bottom and re-engage following when starting autopilot.
      followNow();
      const apHandlers = buildStreamHandlers('autopilot');
      startStream(
        sessionId,
        content,
        fileIds.length > 0 ? fileIds : undefined,
        sessionTemperature ?? undefined,
        sessionData,
        {
          ...apHandlers,
          onSessionBusy: () => {
            // Another client owns this conversation (Issue #604/#609).
            dispatchRunState({ type: "busy" });
            // Do not pretend a run started; restore what the user typed.
            setInputValue(content);
            setPendingFiles(filesToRestore);
            setPendingUserMessage(null);
            setIsAutopilotMode(false);
            setAutopilotState(INITIAL_AUTOPILOT_STATE);
            notification.warning({
              message: "Chat is already running",
              description:
                "This conversation has an active run in another tab or device. Your message was not sent.",
              placement: "bottomRight",
            });
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
          },
          onStreamStart: () => {
            // Backend confirmed session creation — invalidate sidebar so
            // the new session appears immediately.  Clear pendingFlag so
            // the messages query becomes active.  Also invalidate messages
            // so the DB-persisted user message is fetched right away
            // (the backend persists it before opening the SSE connection).
            // Also invalidate the session detail so the parent ChatPage
            // refetches it and sets isPending=false for the messages query.
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
            queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
            setPendingFlag(false);
            // Keep pendingUserMessage — it's the optimistic bubble shown
            // until message_complete clears it.  Clearing it here would
            // leave a brief gap before the DB refetch arrives.
            // Start the live duration timer.
            setStreamingStart(Date.now());
          },
        },
        true,
        isBackgroundMode,
      );
    } else {
      // Normal send in an existing chat — the reconciliation effect will
      // handle clearing the streaming bubble and scrolling once the persisted
      // row arrives.
      const sendHandlers = buildStreamHandlers('send');
      // Issue #762 — plan mode is carried on this one request only.
      setPlanReady(null);
      startStream(
        sessionId,
        content,
        fileIds.length > 0 ? fileIds : undefined,
        sessionTemperature ?? undefined,
        sessionData,
        {
          ...sendHandlers,
          onMessageComplete: (data) => {
            sendHandlers.onMessageComplete?.(data);
            // Keep the plan answer so the "Use as goal" bar can hand it to
            // Goal mode without the user re-typing it.
            if (isPlanMode && data?.content) {
              setPlanReady(data.content);
            }
          },
          onSessionBusy: () => {
            // Another client owns this conversation (Issue #604/#609).
            dispatchRunState({ type: "busy" });
            // Do not pretend a run started; restore what the user typed.
            setInputValue(content);
            setPendingFiles(filesToRestore);
            setPendingUserMessage(null);
            notification.warning({
              message: "Chat is already running",
              description:
                "This conversation has an active run in another tab or device. Your message was not sent.",
              placement: "bottomRight",
            });
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
          },
          onStreamStart: () => {
            // Backend confirmed session creation — invalidate sidebar so
            // the new session appears immediately.  Clear pendingFlag so
            // the messages query becomes active.
            queryClient.invalidateQueries({ queryKey: ["sessions"] });
            queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
            setPendingFlag(false);
            // Keep pendingUserMessage — it's the optimistic bubble shown
            // until message_complete clears it.  Clearing it here would
            // leave a brief gap before the DB refetch arrives.
            // Start the live duration timer.
            setStreamingStart(Date.now());
          },
        },
        // Issue #762 — not autopilot, not background: plan mode only.
        false,
        false,
        isPlanMode,
      );
    }
  }, [inputValue, streaming, sessionId, startStream, queryClient, pendingFiles, editingMsgId, pendingFlag, folderId, pendModelId, pendTemplateId, pendSkillId, pendAutoRoute, pendAutoSelectTools, pendActiveToolIds, pendToolAccounts, pendWorkspaceId, pendWorkspaceAccess, pendWorkspacePath, thinkingEnabled, reasoningEffort, sessionTemperature, isAutopilotMode, isPlanMode, setAutopilotState, beginRun, dispatchRunState, addStreamingSession]);

  /**
   * Issue #609 — retry the last submitted turn after a failed/lost run.
   * Re-submits to the same session with the same content; the optimistic
   * bubble is recreated by the stream's token handler.
   */
  const handleResendLastTurn = useCallback(() => {
    const last = lastTurnRef.current;
    if (streaming || !sessionId) return;
    // A failure loaded from the server record has no in-memory turn; retry
    // the last user message from the transcript instead.
    const fallbackUser = [...(messages ?? [])]
      .reverse()
      .find((m: any) => m.sender === "user" && !m.is_deleted);
    const content =
      last?.content ??
      (fallbackUser ? parseTextFromContent(fallbackUser.content) : "");
    if (!content.trim()) return;

    setStreamError(null);
    setStreamingContent("");
    setStreamingSegments([]);
    setStreamingTokens(null);
    setHandoffPending(false);
    // Issue #694 — a retry is a fresh run, not the stopped one.  Without
    // clearing this the reconnect guard treats the new run as already
    // stopped and a stalled retry cannot recover its approval event.
    stoppedSessionsRef.current.delete(sessionId);
    reconnectAttemptedRef.current = false;
    // Issue #634 — retrying starts a new turn: stop preserving the old bubble.
    preserveAnswerRef.current = false;
    beginRun();
    dispatchRunState({ type: "stream_open" });
    if (sessionId) addStreamingSession(sessionId);
    if (last?.autopilot) {
      setAutopilotState({
        currentTurn: 1,
        maxTurns: 20,
        status: "executing",
      });
    }
    followNow();
    startStream(
      sessionId,
      content,
      last?.fileIds,
      last?.temperature,
      last?.sessionData,
      {
        ...buildStreamHandlers(last?.autopilot ? "autopilot" : "send"),
        // Issue #694 follow-up — a retry starts a fresh run whose user
        // message is persisted by the backend.  The base handlers do not
        // refetch the transcript on stream start, so without this the
        // retried question only appeared after a browser refresh.
        onStreamStart: () => {
          queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
          refetchLatestPage();
          setStreamingStart(Date.now());
        },
        onSessionBusy: () => {
          dispatchRunState({ type: "busy" });
        },
      },
      last?.autopilot ?? false,
      // last?.autopilot is never true together with plan (mutually exclusive).
      undefined,
      last?.plan ?? false,
    );
  }, [
    streaming, sessionId, messages, beginRun, dispatchRunState, startStream,
    buildStreamHandlers, followNow, addStreamingSession, queryClient,
    refetchLatestPage,
  ]);

  const handleStop = async () => {
    // Issue #694 — stopping a paused approval cancels it server-side.  Keep
    // its id suppressed so a late onClose fetch cannot resurrect it.
    suppressedApprovalRef.current = pendingApproval?.request_id ?? null;
    approvalRevisionRef.current += 1;
    setPendingApproval(null);
    // Issue #609 — a manual stop is `cancelled`, not an error.
    dispatchRunState({ type: "cancel_requested" });
    // Clear the streaming ghost bubble immediately for instant UX.
    // The backend will persist the partial response (stopStream sends
    // the cancel signal first), and when the stream ends naturally the
    // onClose handler refetches messages → the partial response becomes
    // a permanent message bubble.
    setStreamingContent("");
    setStreamingSegments([]);
    setStreamingMessageId(null);
    setStreamingTokens(null);
    // A manual stop aborts this turn — no handoff to the persisted message.
    setHandoffPending(false);
    // Stop the live duration timer when the user manually stops.
    setStreamingStart(null);
    setStreamingDuration(null);
    // Mark the turn ended so the scroll-to-bottom badge appears
    // if the user is not at the bottom.
    markTurnEnded();
    // Track that this session was explicitly stopped so reconnecting
    // won't attempt to rejoin a cancelled agent (Issue #457).
    if (sessionId) {
      stoppedSessionsRef.current.add(sessionId);
    }
    setAutopilotState(INITIAL_AUTOPILOT_STATE);
    await stopStream(sessionId);
  };

  // Issue #694 — resolve a paused remote-command approval.  Approve starts a
  // new run on the backend; the client attaches with the normal reconnect
  // stream.  Deny ends the turn and is audited server-side.
  const handleApprovalDecision = async (approved: boolean) => {
    if (!sessionId || !pendingApproval || approvalBusy) return;
    setApprovalBusy(true);
    try {
      await decideApproval(sessionId, pendingApproval.request_id, approved);
      suppressedApprovalRef.current = pendingApproval.request_id;
      approvalRevisionRef.current += 1;
      setPendingApproval(null);
      if (approved) {
        // The paused run is terminal; begin a fresh local run state and
        // attach to the resume run the backend just started.
        beginRun();
        await startReconnect(sessionId, buildStreamHandlers("reconnect"));
      } else {
        dispatchRunState({ type: "cancel_requested" });
        message.success(
          pendingApproval.plan_id ? "Change rejected" : "Command denied",
        );
      }
    } catch (err) {
      message.error(
        err instanceof Error ? err.message : "Could not record the approval decision",
      );
      void refreshPendingApproval(true);
    } finally {
      setApprovalBusy(false);
    }
  };

  const handleCancelApproval = async () => {
    setPendingApproval(null);
    await handleStop();
  };

  const handleAutopilotResume = useCallback((sid: string) => {
    if (!sid) return;
    // After steer resumes the autopilot, reconnect to the new stream.
    // Also invalidate queries so fresh messages + autopilot run state
    // are fetched — this handles the case where the agent already
    // finished before the reconnect SSE could be established.
    autopilotPausedRef.current = false;
    setAutopilotState((prev) => ({
      ...prev,
      status: "executing" as const,
    }));
    const reconnectHandlers = buildStreamHandlers('autopilot');
    startReconnect(sid, reconnectHandlers);
    // Invalidate regardless of reconnect success — the agent may have
    // already completed and the DB has the final messages + run state.
    queryClient.invalidateQueries({ queryKey: ["messages", sid] });
    queryClient.invalidateQueries({ queryKey: ["session", sid] });
    queryClient.invalidateQueries({ queryKey: ["sessions"] });
  }, [startReconnect, queryClient]);

  const handleEdit = useCallback((messageId: string) => {
    const msg = (messages || []).find((m) => m.id === messageId);
    if (msg) {
      const text = parseTextFromContent(msg.content);
      setInputValue(text);
      setEditingMsgId(messageId);
    }
  }, [messages]);

  const handleCancelEdit = useCallback(() => {
    setEditingMsgId(null);
    setInputValue("");
  }, []);

  const handleEditAssistant = useCallback(async (messageId: string, newContent: string) => {
    await updateAssistantMessage(sessionId, messageId, newContent);
    refetchLatestPage();
  }, [sessionId, refetchLatestPage]);

  const handleDelete = useCallback(async (messageId: string) => {
    await deleteMessage(sessionId, messageId);
    refetchLatestPage();
  }, [sessionId, refetchLatestPage]);

  const handleRegenerate = useCallback((messageId: string) => {
    if (streaming) return;
    // Clear any stale streaming id / handoff from a previous turn.
    setStreamingMessageId(null);
    setHandoffPending(false);
    setRegeneratingMsgId(messageId);
    setStreamingContent("");
    setStreamingSegments([]);
    setStreamError(null);
    // Issue #634 — a regenerate starts a new turn with a clean preserve flag.
    preserveAnswerRef.current = false;
    setFollowUpQuestions([]);
    setStreamingTokens(null);
    beginRun();
    dispatchRunState({ type: "stream_open" });
    if (sessionId) addStreamingSession(sessionId);

    // Jump to bottom and re-engage following when regenerating.
    followNow();

    // Build handlers for regenerate mode (without onTagsUpdated)
    const regenerateHandlers: {
      mode?: 'regenerate';
      onToken?: (token: string, msgId: string) => void;
      onReasoningToken?: (delta: string, msgId: string) => void;
      onToolStart?: (data: Record<string, unknown>) => void;
      onToolResult?: (data: Record<string, unknown>) => void;
      onMemoryUpdated?: (data: { action: string; key: string | null; success: boolean; tool_name: string }) => void;
      onStepComplete?: (data: { step_name: string; batch_id?: string; batch_size?: number }) => void;
      onMessageComplete?: (data: { message_id: string; tokens_in?: number; tokens_out?: number }) => void;
      /** Issue #608/#616 — the run's mandatory terminal frame. */
      onRunTerminal?: (data: RunTerminalEvent["data"]) => void;
      onFollowUpQuestions?: (questions: string[]) => void;
      onTagsUpdated?: () => void;
      onStreamStart?: () => void;
      onChatApprovalRequired?: (data: PendingApproval) => void;
      onAutopilotTurnStart?: (data: { turn: number; max_turns: number }) => void;
      onAutopilotTurnComplete?: (data: { turn: number; max_turns: number }) => void;
      onAutopilotComplete?: (data: { summary: string; turn: number }) => void;
      onAutopilotMaxTurns?: (data: { max_turns: number }) => void;
      onAutopilotPause?: (data: { reason: string; turn: number }) => void;
      onAutopilotResume?: (data: { turn: number; max_turns: number }) => void;
      onProgress?: (data: { turn: number; max_turns: number; message: string }) => void;
      onError?: (error: string) => void;
      onClose?: () => void;
    } = {
      onToken: (token: string, msgId: string) => {
        setStreamingMessageId((prev) => prev ?? msgId);
        setStreamingContent((prev) => prev + token);
      },
      onReasoningToken: (delta: string, msgId: string) => {
        setStreamingMessageId((prev) => prev ?? msgId);
        setStreamingSegments((prev) => appendReasoningDelta(prev, delta));
      },
      onToolStart: (data: Record<string, unknown>) => {
        setStreamingSegments((prev) =>
          appendToolStart(prev, data as { tool_name: string; tool_call_id?: string; arguments?: Record<string, unknown>; batch_id?: string })
        );
      },
      onToolResult: (data: Record<string, unknown>) => {
        setStreamingSegments((prev) =>
          appendToolResult(prev, data as { tool_name?: string; tool_call_id?: string; success?: boolean; result_summary?: unknown; batch_id?: string })
        );
      },
      onMemoryUpdated: (data: { action: string; key: string | null; success: boolean; tool_name: string }) => {
        queryClient.invalidateQueries({ queryKey: ["memory", sessionId] });
        if (data.action === "saved") {
          notification.success({
            message: "Information saved",
            description: "I'll remember this for next time.",
            placement: "bottomRight",
            duration: 4,
          });
        } else if (data.action === "deleted") {
          notification.info({
            message: "Memory deleted",
            description: "Memory entry has been removed.",
            placement: "bottomRight",
            duration: 4,
          });
        } else if (data.action === "needs_confirmation") {
          notification.warning({
            message: "Memory confirmation needed",
            description: "Please confirm the memory in the memory panel.",
            placement: "bottomRight",
            duration: 4,
          });
        } else {
          notification.error({
            message: "Memory update failed",
            description: data.success === false
              ? `An error occurred while updating the memory${data.key ? ` ("${data.key}")` : ""}.`
              : `The memory tool "${data.tool_name}" returned an unexpected action: "${data.action}".`,
            placement: "bottomRight",
            duration: 4,
          });
        }
      },
      onStepComplete: () => { /* No UI update needed */ },
      onFollowUpQuestions: (questions: string[]) => {
        setFollowUpQuestions(questions);
      },
      onStreamStart: () => {
        // Start the live duration timer for regenerate mode.
        setStreamingStart(Date.now());
      },
      onAutopilotTurnStart: (data: { turn: number; max_turns: number }) => {
        setStreamingContent("");
        setStreamingSegments([]);
        setStreamingMessageId(null);
        refetchLatestPage();
        setAutopilotState((prev) => ({
          ...prev,
          currentTurn: data.turn,
          maxTurns: data.max_turns,
          status: "executing" as const,
        }));
        setIsAutopilotMode(true);
      },
      onAutopilotTurnComplete: (_data: { turn: number; max_turns: number }) => {
        // Progress updated on next turn start; nothing extra needed.
      },
      onAutopilotComplete: (data: { summary: string; turn: number }) => {
        setAutopilotState((prev) => ({
          ...prev,
          status: "complete" as const,
          summary: data.summary,
        }));
        refetchLatestPage();
        queryClient.invalidateQueries({ queryKey: ["sessions"] });
        queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
        queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
      },
      onAutopilotMaxTurns: (_data: { max_turns: number }) => {
        setAutopilotState((prev) => ({
          ...prev,
          status: "max_turns" as const,
        }));
        queryClient.invalidateQueries({ queryKey: ["messages", sessionId] });
        queryClient.invalidateQueries({ queryKey: ["sessions"] });
        queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
        queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
      },
      onAutopilotPause: (data: { reason: string; turn: number }) => {
        autopilotPausedRef.current = true;
        setAutopilotState((prev) => ({
          ...prev,
          status: "paused" as const,
          pauseReason: data.reason,
          currentTurn: data.turn,
        }));
      },
      onAutopilotResume: (data: { turn: number; max_turns: number }) => {
        autopilotPausedRef.current = false;
        setAutopilotState((prev) => ({
          ...prev,
          currentTurn: data.turn,
          maxTurns: data.max_turns,
          status: "executing" as const,
        }));
      },
      onProgress: (data: { turn: number; max_turns: number; message: string }) => {
        setAutopilotState((prev) => ({
          ...prev,
          currentTurn: data.turn,
          maxTurns: data.max_turns,
        }));
      },
      onChatApprovalRequired: (data: PendingApproval) => {
        approvalRevisionRef.current += 1;
        suppressedApprovalRef.current = null;
        setPendingApproval(data);
      },
      onMessageComplete: (data: { message_id: string; tokens_in?: number; tokens_out?: number }) => {
        dispatchRunState({ type: "message_complete", messageId: data.message_id });
        if (regeneratingMsgId === messageId) setRegeneratingMsgId(null);
        setPendingUserMessage(null);
        if (data.tokens_in || data.tokens_out) {
          setStreamingTokens({
            tokens_in: data.tokens_in || 0,
            tokens_out: data.tokens_out || 0,
          });
        }
        refetchLatestPage();
        queryClient.invalidateQueries({ queryKey: ["sessions"] });
        queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
        queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
      },
      onRunTerminal: (data: RunTerminalEvent["data"]) => {
        // Issue #634 — adopt the producer's terminal outcome in regenerate
        // mode too, and keep a produced-but-unsaved answer on screen.
        if (data.outcome === "failed" || data.outcome === "lost") {
          preserveAnswerRef.current = true;
        }
        dispatchRunState({
          type: "run_terminal",
          outcome: data.outcome,
          errorCode: data.error_code,
          message: data.message,
          messageId: data.message_id,
          persisted: data.persisted,
        });
        if (data.outcome === "paused") {
          void refreshPendingApproval(false);
          setTimeout(() => void refreshPendingApproval(false), 400);
        }
      },
      onError: (err: string) => {
        // Issue #634 — a regenerate failure may still have printed text.
        preserveAnswerRef.current = true;
        dispatchRunState({ type: "error", message: err });
        if (regeneratingMsgId === messageId) setRegeneratingMsgId(null);
        setStreamError(err);
        message.error(err || "Regenerate failed");
      },
      onClose: () => {
        void refreshPendingApproval(false);
        setTimeout(() => void refreshPendingApproval(false), 400);
        dispatchRunState({ type: "stream_closed" });
        if (regeneratingMsgId === messageId) setRegeneratingMsgId(null);
        setPendingUserMessage(null);
        // Issue #634 — keep the produced answer when the run failed after it
        // was printed; the streamed bubble is the only copy.
        if (!preserveAnswerRef.current) {
          setStreamingContent("");
          setStreamingSegments([]);
          setStreamingMessageId(null);
        }
        setStreamingTokens(null);
        setStreamingStart(null);
        setStreamingDuration(null);
        refetchLatestPage();
        queryClient.invalidateQueries({ queryKey: ["sessions"] });
        queryClient.invalidateQueries({ queryKey: ["sessionContext", sessionId] });
        queryClient.invalidateQueries({ queryKey: ["sessionUsage", sessionId] });
      },
    };
    startRegenerateStream(sessionId, messageId, regenerateHandlers);
  }, [streaming, sessionId, startRegenerateStream, queryClient, regeneratingMsgId, refetchLatestPage, beginRun, dispatchRunState, addStreamingSession, refreshPendingApproval]);

  /**
   * The "Generation stopped" banner used to resend the user message, while
   * the message-level Redo regenerates the assistant turn.  The resend path
   * did not reconcile the approval card on a paused retry; make the banner
   * use the same working path, and only fall back to a resend when the last
   * transcript entry is a user message (no assistant row to regenerate).
   */
  const handleRetry = useCallback(() => {
    if (streaming || !sessionId) return;
    const transcript = (messages ?? []).filter((m: any) => !m.is_deleted);
    const last = transcript[transcript.length - 1];
    if (last?.sender === "assistant") {
      handleRegenerate(last.id);
      return;
    }
    handleResendLastTurn();
  }, [
    streaming, sessionId, messages, handleRegenerate, handleResendLastTurn,
  ]);

  // File upload handlers
  const handleFileUpload = useCallback(
    async (file: File) => {
      setUploading(true);
      try {
        const formData = new FormData();
        formData.append("file", file);
        const endpoint = demo
          ? `/demo/session/upload`
          : `/chat/session/${sessionId}/upload`;
        const res = await api<{
          file_id: string;
          original_filename: string;
        }>(endpoint, {
          method: "POST",
          body: formData,
        });
        setPendingFiles((prev) => [
          ...prev,
          {
            file_id: res.file_id,
            original_filename: res.original_filename,
          },
        ]);
        message.success(`${file.name} attached`);
      } catch {
        message.error(`Failed to upload ${file.name}`);
      } finally {
        setUploading(false);
      }
      return false; // Prevent default Upload behavior
    },
    [sessionId, demo],
  );

  const handleRemoveFile = useCallback((fileId: string) => {
    setPendingFiles((prev) => prev.filter((f) => f.file_id !== fileId));
  }, []);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    // An IME composition owns its keys: neither the picker nor Enter-to-send
    // should act on them (Issue #754).
    if (e.nativeEvent?.isComposing) return;
    if (mentions.handleKeyDown(e)) return;
    if (e.key === "Enter" && !e.shiftKey && !isMobile) {
      e.preventDefault();
      handleSend();
    }
  };

  // Load older messages when the user scrolls to the top
  const handleStartReached = useCallback(() => {
    if (hasNextPage && !isFetchingNextPage && !demo && !widget) {
      fetchNextPage();
    }
  }, [hasNextPage, isFetchingNextPage, fetchNextPage, demo, widget]);

  // Build the flat message list — useMemo to avoid re-computation on every render.
  const displayMessages: Array<any> = useMemo(() => {
    // Start with persisted messages minus filtered IDs.
    const base = (messages || []).filter(
      (m: any) => m.id !== regeneratingMsgId && m.id !== editingMsgId,
    );

    // Show the user's message immediately at the bottom (optimistic UI).
    // Skip if the DB already has a user message with the same text — this
    // prevents a brief duplicate when the onStreamStart refetch returns
    // the persisted message before pendingUserMessage is cleared.
    const skipPending = pendingUserMessage && (messages || []).some(
      (m: any) => m.sender === "user" && m.content?.[0]?.text === pendingUserMessage.content,
    );
    if (pendingUserMessage && !skipPending) {
      base.push({
        id: pendingUserMessage.id,
        session_id: sessionId,
        sender: "user" as const,
        content: [{ type: "text", text: pendingUserMessage.content }],
        model_id: null,
        tool_calls: null,
        is_deleted: false,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      });
    }

    // Issue #515: only append the streaming bubble if:
    //   1. It has an id (streamingMessageId is set) — prevents showing the
    //      bubble for demo/static messages that have no id.
    //   2. No persisted row already has this id — dedupes the local bubble
    //      against the persisted row that may have arrived via refetch.
    if (
      (streamingSegments.length > 0 || streamingContent.length > 0) &&
      streamingMessageId &&
      !base.some((m: any) => m.id === streamingMessageId)
    ) {
      const liveContent = buildLiveContent(streamingSegments, streamingContent);
      base.push({
        id: streamingMessageId,
        session_id: sessionId,
        sender: "assistant" as const,
        content: liveContent,
        model_id: selectedModelId || null,
        model_name: selectedModel?.name || null,
        model_provider: selectedModel?.provider || null,
        tool_calls: null,
        tokens_in: streamingTokens?.tokens_in ?? null,
        tokens_out: streamingTokens?.tokens_out ?? null,
        is_deleted: false,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      });
    }
    return base;
  }, [
    messages,
    regeneratingMsgId,
    editingMsgId,
    pendingUserMessage,
    sessionId,
    streamingSegments,
    // Issue #600: the live bubble reads streamingContent below, so it must be a
    // dependency.  Without it the memo keeps returning the array it built for
    // the first token, and the answer text stops updating mid-stream.
    streamingContent,
    streamingMessageId,
    streamingTokens,
    selectedModelId,
    selectedModel,
  ]);

  const latestUserMessageId = useMemo(() => {
    const userMessages = (displayMessages || []).filter((m: any) => m.sender === "user" && !m.is_deleted);
    return userMessages[userMessages.length - 1]?.id ?? null;
  }, [displayMessages]);

  const latestAssistantMessageId = useMemo(() => {
    const assistantMessages = (displayMessages || []).filter((m: any) => m.sender === "assistant" && !m.is_deleted);
    return assistantMessages[assistantMessages.length - 1]?.id ?? null;
  }, [displayMessages]);

  // ---- Issue #784: the composer on a phone is two lines -------------------
  // After the Chat | Plan | Goal control moved beside the message field, a
  // single row left the field almost no width on a phone.  Mobile renders a
  // tools row (mode control, Goal BG button, attach button) above the message
  // row (text field + send button).  Desktop keeps one row, unchanged.
  const showComposerMode = !demo && !widget && !editingMsgId && !isTemporary;
  const showAttachButton = featureFlags.file_upload ?? true;
  const sendLabel = editingMsgId
    ? "Edit & Send"
    : isAutopilotMode
    ? "Start Autopilot"
    : isPlanMode
    ? "Plan"
    : "Send";

  const composerModeControl = showComposerMode ? (
    <div
      style={{
        display: "flex",
        flexDirection: isMobile ? "row" : "column",
        alignItems: isMobile ? "center" : undefined,
        gap: isMobile ? 6 : 2,
      }}
    >
      {/* Composer mode (Issue #762): Chat | Plan | Goal, plus the
          background sub-option of Goal (Issue #449) */}
      <Segmented
        size="small"
        value={isPlanMode ? "plan" : isAutopilotMode ? "goal" : "chat"}
        onChange={(value) =>
          setComposerMode(value as "chat" | "plan" | "goal")
        }
        options={[
          { label: "Chat", value: "chat", title: "Answer normally" },
          {
            label: "Plan",
            value: "plan",
            title:
              "Plan mode: answer with an implementation plan. Write-capable tools are removed for this answer.",
          },
          {
            label: "Goal",
            value: "goal",
            title:
              "Goal mode: work autonomously toward the objective until it is done",
          },
        ]}
        style={{ fontSize: 11 }}
      />
      {/* Background mode toggle (Issue #449) — only when autopilot is active */}
      {isAutopilotMode && (
        <Button
          size="small"
          type={isBackgroundMode ? "primary" : "default"}
          onClick={() => setIsBackgroundMode(!isBackgroundMode)}
          title={
            isBackgroundMode
              ? "Disable background mode"
              : "Run in background: task continues after you close"
          }
          style={{
            fontSize: 11,
            padding: "0 6px",
            height: 22,
            lineHeight: "20px",
            background: isBackgroundMode ? "#722ed1" : undefined,
            borderColor: isBackgroundMode ? "#722ed1" : undefined,
            color: isBackgroundMode ? "#fff" : undefined,
          }}
        >
          {isBackgroundMode ? "BG ON" : "BG"}
        </Button>
      )}
    </div>
  ) : null;

  const composerAttachButton = showAttachButton ? (
    <Upload
      multiple
      showUploadList={false}
      beforeUpload={async (file) => {
        await handleFileUpload(file);
        return false;
      }}
      disabled={streaming || !!editingMsgId}
      accept={
        ".pdf,.csv,.txt,.md,.json,.png,.jpg,.jpeg,.gif,.webp,.xlsx,.docx,.pptx," +
        "application/pdf,text/csv,text/plain,text/markdown," +
        "application/json,image/png,image/jpeg,image/gif,image/webp," +
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet," +
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document," +
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
      }
    >
      <Button
        size={isMobile ? "small" : undefined}
        icon={<PaperClipOutlined aria-hidden="true" />}
        disabled={streaming || !!editingMsgId}
        loading={uploading}
        title="Attach files"
        aria-label="Attach files"
      />
    </Upload>
  ) : null;

  return (
    <ComposerReferenceContext.Provider value={composerReferenceApi}>
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          height: "100%",
          background: "#fff",
        }}
      onDragOver={(e) => {
        e.preventDefault();
        e.stopPropagation();
      }}
      onDrop={async (e) => {
        e.preventDefault();
        e.stopPropagation();
        const files = Array.from(e.dataTransfer.files);
        for (const file of files) {
          await handleFileUpload(file);
        }
      }}
    >
      <style>{`
        @keyframes thinkingDot {
          0%, 80%, 100% { transform: scale(0.6); opacity: 0.4; }
          40% { transform: scale(1); opacity: 1; }
        }
      `}</style>
      {/* Top bar */}
      {embedded ? (
        <div
          style={{
            padding: "4px 12px",
            borderBottom: "1px solid #f0f0f0",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexShrink: 0,
          }}
        >
          <Text strong style={{ fontSize: 14 }}>
            Chat
          </Text>
        </div>
      ) : isMobile ? (
        isTemporary || activeWorkspaceName ? (
          <div
            style={{
              padding: "8px 16px 8px 56px",
              borderBottom: "1px solid #f0f0f0",
              display: "flex",
              alignItems: "center",
              gap: 8,
              flexWrap: "wrap",
            }}
          >
            {isTemporary && (
              <TemporaryChatBadge
                isTemporary={isTemporary}
                onFinalize={handleFinalize}
                loading={finalizing}
              />
            )}
            {activeWorkspaceName && (
              <Tag color="geekblue" icon={<CloudServerOutlined />}>
                {activeWorkspaceName}
              </Tag>
            )}
            {activeWorkspaceName && activeWorkspaceAccessLabel && (
              <Tag color={WORKSPACE_ACCESS_COLORS[activeWorkspaceAccess] ?? "default"}>
                {activeWorkspaceAccessLabel}
              </Tag>
            )}
          </div>
        ) : null
      ) : (
        <div
          style={{
            padding: "8px 16px",
            borderBottom: "1px solid #f0f0f0",
            display: "flex",
            alignItems: "center",
            gap: 8,
            flexWrap: "wrap",
          }}
        >
          {isTemporary !== undefined && (
            <TemporaryChatBadge
              isTemporary={isTemporary}
              onFinalize={handleFinalize}
              loading={finalizing}
            />
          )}
          {activeWorkspaceName && (
            <Tag color="geekblue" icon={<CloudServerOutlined />}>
              {activeWorkspaceName}
            </Tag>
          )}
          {activeWorkspaceName && activeWorkspaceAccessLabel && (
            <Tag color={WORKSPACE_ACCESS_COLORS[activeWorkspaceAccess] ?? "default"}>
              {activeWorkspaceAccessLabel}
            </Tag>
          )}
          <ModelSelector
            value={pendingFlag
              ? (pendAutoRoute && !pendModelId ? AUTO_ROUTE_VALUE : pendModelId)
              : (autoRouteEnabled && !selectedModelId ? AUTO_ROUTE_VALUE : selectedModelId)
            }
            onChange={handleModelChange}
          />
          {modelSupportsThinking && (
            <Select
              size="small"
              style={{ minWidth: 110 }}
              value={reasoningEffortValue}
              options={reasoningEffortOptions}
              onChange={handleReasoningEffortChange}
              placeholder="Reasoning"
              title="Reasoning effort (thinking mode)"
            />
          )}
          <TemplateSelector
            value={pendingFlag ? pendTemplateId : selectedTemplateId}
            onChange={(id) => handleSettingsUpdate({ selected_template_id: id ?? null })}
          />
          <SkillSelector
            value={pendingFlag ? pendSkillId : selectedSkillId}
            onChange={(id) => handleSettingsUpdate({ selected_skill_id: id ?? null })}
          />
          <WorkspaceSelector
            sessionId={sessionId}
            isPending={pendingFlag}
            workspaceConnectionId={workspaceConnectionId}
            workspaceName={workspaceName}
            workspaceAccess={workspaceAccess}
            workspacePath={workspacePath}
            workspaceMaxAccess={workspaceMaxAccess}
            pendingWorkspaceId={pendWorkspaceId}
            pendingWorkspaceAccess={pendWorkspaceAccess}
            pendingWorkspacePath={pendWorkspacePath}
            onPendingWorkspaceAccessChange={(access) =>
              setPendWorkspaceAccess(access)
            }
            onPendingWorkspacePathChange={(path) =>
              setPendWorkspacePath(path)
            }
            onPendingWorkspaceChange={handlePendingWorkspaceChange}
            compact
          />
          <PromptLibrary
            onUse={(resolvedText) => setInputValue(resolvedText)}
          />
          <Button
            size="small"
            onClick={() => setToolsOpen((prev) => !prev)}
          >
            Tools
          </Button>
          <Switch
            size="small"
            checked={localCrossSessionMemory ?? false}
            checkedChildren="🧠 Memory"
            title="Cross-session memory"
            onChange={(v) => {
              setLocalCrossSessionMemory(v);
              handleSettingsUpdate({ cross_session_retrieval_enabled: v });
            }}
          />
          <div style={{ display: "flex", alignItems: "center", gap: 4, minWidth: 120 }}>
            {/* antd 5.29 Slider no longer accepts `title`; keep the native hint on a wrapper. */}
            <span
              style={{ display: "inline-flex", width: 80 }}
              title={temperatureDisabled ? "Temperature is ignored while thinking mode is on (DeepSeek)." : undefined}
            >
            <Slider
              min={0}
              max={2}
              step={0.1}
              value={sessionTemperature ?? 0.7}
              disabled={temperatureDisabled}
              onChange={(v) => {
                const val = v as number;
                setSessionTemperature(val);
                handleSettingsUpdate({ temperature: val });
              }}
              style={{ width: 80, margin: 0 }}
              tooltip={{ open: sessionTemperature !== null ? undefined : false }}
            />
            </span>
          </div>
        </div>
      )}
      {!embedded && (
        <Drawer
          placement="bottom"
          title="Chat Options"
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          height="auto"
          styles={{ body: { paddingBottom: 32 } }}
        >
        <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <ModelSelector
            value={pendingFlag
              ? (pendAutoRoute && !pendModelId ? AUTO_ROUTE_VALUE : pendModelId)
              : (autoRouteEnabled && !selectedModelId ? AUTO_ROUTE_VALUE : selectedModelId)
            }
            onChange={handleModelChange}
          />
          {modelSupportsThinking && (
            <Select
              style={{ width: "100%" }}
              value={reasoningEffortValue}
              options={reasoningEffortOptions}
              onChange={handleReasoningEffortChange}
              placeholder="Reasoning effort (thinking mode)"
              title="Reasoning effort — controls thinking depth. None disables thinking mode."
            />
          )}
          <TemplateSelector
            value={pendingFlag ? pendTemplateId : selectedTemplateId}
            onChange={(id) => handleSettingsUpdate({ selected_template_id: id ?? null })}
          />
          <SkillSelector
            value={pendingFlag ? pendSkillId : selectedSkillId}
            onChange={(id) => handleSettingsUpdate({ selected_skill_id: id ?? null })}
          />
          <PromptLibrary
            onUse={(resolvedText) => setInputValue(resolvedText)}
          />
          <WorkspaceSelector
            sessionId={sessionId}
            isPending={pendingFlag}
            workspaceConnectionId={workspaceConnectionId}
            workspaceName={workspaceName}
            workspaceAccess={workspaceAccess}
            workspacePath={workspacePath}
            workspaceMaxAccess={workspaceMaxAccess}
            pendingWorkspaceId={pendWorkspaceId}
            pendingWorkspaceAccess={pendWorkspaceAccess}
            pendingWorkspacePath={pendWorkspacePath}
            onPendingWorkspaceAccessChange={(access) =>
              setPendWorkspaceAccess(access)
            }
            onPendingWorkspacePathChange={(path) =>
              setPendWorkspacePath(path)
            }
            onPendingWorkspaceChange={handlePendingWorkspaceChange}
          />
          <Button
            icon={<DatabaseOutlined />}
            onClick={() => {
              setSettingsOpen(false);
              setMemoryOpen(true);
            }}
          >
            Memories
          </Button>
          <Button
            icon={<ToolOutlined />}
            onClick={() => {
              setSettingsOpen(false);
              setToolsOpen(true);
            }}
          >
            Tools
          </Button>
          <Switch
            size="small"
            checked={localCrossSessionMemory ?? false}
            checkedChildren="🧠 Memory"
            title="Cross-session memory"
            onChange={(v) => {
              setLocalCrossSessionMemory(v);
              handleSettingsUpdate({ cross_session_retrieval_enabled: v });
            }}
          />
          <div style={{ width: "100%" }}>
            <Space orientation="vertical" style={{ width: "100%" }}>
              {/* antd 5.29 Slider no longer accepts `title`; keep the native hint on a wrapper. */}
              <span
                title={temperatureDisabled ? "Temperature is ignored while thinking mode is on (DeepSeek)." : undefined}
              >
              <Slider
                min={0}
                max={2}
                step={0.1}
                value={sessionTemperature ?? 0.7}
                disabled={temperatureDisabled}
                onChange={(v) => {
                  const val = v as number;
                  setSessionTemperature(val);
                  handleSettingsUpdate({ temperature: val });
                }}
                marks={{ 0: "0", 1: "1", 2: "2" }}
              />
              </span>
            </Space>
          </div>
        </div>
      </Drawer>
      )}

      {!embedded && (
        <MemoryManager
          open={memoryOpen}
          onClose={() => setMemoryOpen(false)}
          sessionId={sessionId}
        />
      )}

      {isSessionRunning && !streaming && !reconnecting && !runSettled && (
        <div style={{ padding: "8px 16px 0", flexShrink: 0 }}>
          <Alert
            message="Agent is running…"
            description="You can switch to another chat — this run keeps going in the background. Progress will appear here when it resumes."
            type="info"
            showIcon
            icon={<Spin size="small" />}
            action={
              <Button size="small" onClick={handleStop}>
                Stop
              </Button>
            }
            style={{ borderLeft: "4px solid #1677ff" }}
          />
        </div>
      )}

      {/* Issue #732 — the transcript column shrinks beside the workspace rail
          (the rail is a sibling of the transcript, never an overlay on
          desktop) and renders nothing for a session with no bound workspace. */}
      <div
        style={{
          display: "flex",
          flex: 1,
          minHeight: 0,
          position: "relative",
        }}
      >
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            flex: 1,
            minWidth: 0,
            minHeight: 0,
          }}
        >
      {/* Messages area */}
      <div style={{ position: "relative", flex: 1 }}>
        <Virtuoso
          ref={virtuosoRef}
          data={displayMessages}
          firstItemIndex={firstItemIndex}
          startReached={handleStartReached}
          // Issue #515: use message id as the item key so Virtuoso can
          // track position when the bubble is replaced by the persisted row.
          computeItemKey={(_index, msg) => msg.id}
          scrollerRef={scrollerRef}
          followOutput={followOutput}
          atBottomThreshold={80}
          atBottomStateChange={atBottomStateChange}
          style={{ height: "100%" }}
          itemContent={(_, msg) => (
            <div style={{ padding: "0 16px" }}>
              <MessageBubble
                key={msg.id}
                message={msg}
                sessionId={sessionId}
                isGuest={widget || demo}
                isLatestUserMessage={msg.sender === "user" && msg.id === latestUserMessageId}
                isLatestAssistantMessage={msg.sender === "assistant" && msg.id === latestAssistantMessageId}
                showFeedback={!embedded && !demo}
                onEdit={
                  msg.sender === "user" && !isTemporary
                    ? handleEdit
                    : undefined
                }
                onEditAssistant={
                  msg.sender === "assistant" && !isTemporary
                    ? handleEditAssistant
                    : undefined
                }
                hasSubsequentMessages={
                  messages
                    ? messages.some(
                        (m: any) =>
                          m.created_at > msg.created_at &&
                          m.id !== regeneratingMsgId &&
                          m.id !== editingMsgId,
                      )
                    : false
                }
                onDelete={
                  !isTemporary
                    ? handleDelete
                    : undefined
                }
                onRegenerate={
                  msg.sender === "assistant" && !isTemporary && messages
                    ? (() => {
                        const assistants = messages.filter(
                          (m: any) => m.sender === "assistant" && !m.is_deleted,
                        );
                        return assistants[assistants.length - 1]?.id === msg.id
                          ? handleRegenerate
                          : undefined;
                      })()
                    : undefined
                }
                disabled={streaming}
                regenerating={regeneratingMsgId === msg.id}
                streaming={msg.id === streamingMessageId}
                streamingDuration={
                  msg.id === streamingMessageId && msg.sender === "assistant"
                    ? streamingDuration
                    : null
                }
              />
            </div>
          )}
          components={{
            Header: () => (
              <>
                {isFetchingNextPage && (
                  <div style={{ padding: "8px 16px", textAlign: "center" }}>
                    <Spin size="small" /> <span style={{ marginLeft: 8, color: "#888", fontSize: 13 }}>Loading earlier messages…</span>
                  </div>
                )}
                {reconnecting && (
                  <div style={{ padding: "0 16px" }}>
                    <Alert
                      message="Reconnecting to live session…"
                      type="info"
                      icon={<Spin size="small" />}
                      showIcon
                      style={{ marginBottom: 8, borderLeft: "4px solid #1677ff" }}
                    />
                  </div>
                )}
                {streaming && workflowSteps && Object.keys(workflowSteps).length > 0 && (
                  <div style={{ padding: "0 16px 8px" }}>
                    <div style={{ background: "#f5f5f5", borderRadius: 8, padding: "8px 12px", fontSize: 13 }}>
                      {Object.values(workflowSteps).length > 0 && (
                        <div style={{ marginBottom: 4, color: "#888" }}>Workflow Steps:</div>
                      )}
                      {Object.entries(workflowSteps).map(([stepId, stepData]) => (
                        <div key={stepId} style={{
                          display: "flex",
                          alignItems: "center",
                          gap: 8,
                          padding: "2px 0",
                          color: stepData.status === "failed" ? "#ff4d4f" : stepData.status === "completed" ? "#52c41a" : "#1677ff",
                        }}>
                          {stepData.status === "completed" ? "✓" : stepData.status === "failed" ? "✗" : stepData.status === "bypassed" ? "↺" : "●"}
                          <span>{stepId}</span>
                          {stepData.error && (
                            <span style={{ color: "#888", fontSize: 12 }}>(error)</span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                {streamError ? (
                  <div style={{ padding: "0 16px" }}>
                    <Alert
                      message="Error"
                      description={streamError}
                      type="error"
                      closable
                      onClose={() => setStreamError(null)}
                      style={{ marginBottom: 12 }}
                    />
                  </div>
                ) : null}
              </>
            ),
            EmptyPlaceholder: () =>
              loadingMessages ? (
                <div style={{ textAlign: "center", padding: 48 }}>
                  <Spin />
                </div>
              ) : demo || widget ? (
                <div
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    alignItems: "center",
                    justifyContent: "center",
                    padding: "48px 32px",
                    textAlign: "center",
                  }}
                >
                  {logoUrl ? (
                    <img
                      src={logoUrl}
                      alt="Logo"
                      style={{
                        maxWidth: 120,
                        maxHeight: 48,
                        marginBottom: 16,
                        objectFit: "contain",
                      }}
                    />
                  ) : (
                    <div style={{ fontSize: 48, marginBottom: 16 }}>
                      👋
                    </div>
                  )}
                  <Text strong style={{ fontSize: 18, marginBottom: 8 }}>
                    {greetingText || (demo ? "I'm an AI assistant. Try asking me:" : "Start a conversation!")}
                  </Text>
                  {demo && (
                    <div
                      style={{
                        display: "flex",
                        flexWrap: "wrap",
                        gap: 8,
                        marginTop: 12,
                        justifyContent: "center",
                      }}
                    >
                      {DEMO_WELCOME_SUGGESTIONS.map((q) => (
                        <Button
                          key={q}
                          size="small"
                          type="default"
                          style={{
                            borderRadius: 16,
                            maxWidth: "100%",
                            whiteSpace: "normal",
                            height: "auto",
                            padding: "4px 12px",
                            textAlign: "left",
                          }}
                          onClick={() => {
                            setInputValue(q);
                            setTimeout(() => {
                              const textarea = document.querySelector(
                                `[data-session-id="${sessionId}"] textarea, #chat-input-${sessionId}`
                              ) as HTMLTextAreaElement;
                              if (textarea) {
                                textarea.focus();
                              }
                            }, 0);
                          }}
                        >
                          {q}
                        </Button>
                      ))}
                    </div>
                  )}
                </div>
              ) : (
                <Empty
                  description="No messages yet. Start a conversation!"
                  style={{ marginTop: 64 }}
                />
              ),
            Footer: () => (
              <>
                {/* Thinking placeholder — shown while streaming but before any
                    content or reasoning.  A terminal turn whose authoritative
                    status already cleared the run must not keep spinning even
                    if the socket lingers (Issue #616). */}
              {streaming && !(runSettled && !isSessionRunning) && streamingSegments.length === 0 && (
                <div style={{ padding: "0 16px", marginBottom: 16 }}>
                  <div style={{ display: "flex", justifyContent: "flex-start", marginBottom: 2 }}>
                    <Space style={{ marginLeft: 4 }} size={2}>
                      <RobotOutlined style={{ color: "#52c41a", fontSize: 11 }} />
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        Assistant
                      </Text>
                    </Space>
                  </div>
                  <div
                    style={{
                      padding: "8px 0",
                    }}
                  >
                    <Space size={4}>
                      {[0, 1, 2].map((i) => (
                        <span
                          key={i}
                          style={{
                            display: "inline-block",
                            width: 8,
                            height: 8,
                            borderRadius: "50%",
                            background: "#bbb",
                            animation: `thinkingDot 1.4s ease-in-out ${i * 0.2}s infinite`,
                          }}
                        />
                      ))}
                      <Text type="secondary" style={{ fontSize: 13, marginLeft: 4 }}>
                        AI is thinking…
                      </Text>
                    </Space>
                  </div>
                </div>
              )}

              {/* Follow-up questions chips */}
              {!streaming && followUpQuestions.length > 0 && (
                <div
                  style={{
                    display: "flex",
                    flexWrap: "wrap",
                    gap: 8,
                    padding: "0 16px 12px",
                    justifyContent: "flex-start",
                  }}
                >
                  {(featureFlags.follow_up_questions ?? true) && followUpQuestions.map((q, i) => (
                    <Button
                      key={i}
                      size="small"
                      type="default"
                      style={{
                        borderRadius: 16,
                        maxWidth: "100%",
                        whiteSpace: "normal",
                        height: "auto",
                        padding: "4px 12px",
                        textAlign: "left",
                      }}
                      onClick={() => {
                        setInputValue(q);
                        setFollowUpQuestions([]);
                        setTimeout(() => {
                          const textarea = document.querySelector(
                            `[data-session-id="${sessionId}"] textarea, #chat-input-${sessionId}`
                          ) as HTMLTextAreaElement;
                          if (textarea) {
                            textarea.focus();
                          }
                        }, 0);
                      }}
                    >
                      {q}
                    </Button>
                  ))}
                </div>
              )}
            </>
          ),
        }}
      />
      {/* Scroll-to-bottom floating button — rendered outside Virtuoso's scroll container.
          NOTE: the positioning lives on the wrapper div, NOT on <Badge>.  antd's
          Badge forwards its `style` prop to the *indicator* (the dot) when it has
          children, so putting it on the Badge left the button in normal flow
          (bottom-left) and misplaced the unseen-completion dot. */}
      {showScrollButton && (
        <div
          style={{
            position: "absolute",
            bottom: 16,
            left: "50%",
            transform: "translateX(-50%)",
            zIndex: 10,
            lineHeight: 0,
          }}
        >
          <Badge dot={unseenComplete} offset={[-2, 0]}>
            <Button
              shape="circle"
              size="small"
              icon={<DownOutlined />}
              onClick={followNow}
              style={{
                boxShadow: "0 2px 8px rgba(0,0,0,0.15)",
              }}
              title="Scroll to bottom"
            />
          </Badge>
        </div>
      )}
      </div>

      {/* Issue #609 — terminal run state, always visible outside the list.
          A closed stream is never enough: the user is told what happened and
          can retry the same turn. */}
      {!demo && !widget && (runTerminalCopy || runState.snapshot.otherClient) && (
        <div style={{ padding: "0 16px 8px" }}>
          {runTerminalCopy && !(streaming && isSessionRunning) ? (
            <Alert
              message={runTerminalCopy.title}
              description={runTerminalCopy.description}
              type={
                runState.snapshot.phase === "cancelled" ? "info" : "error"
              }
              showIcon
              closable
              onClose={() => runState.reset()}
              action={
                runTerminalCopy.retryable ? (
                  <Button size="small" onClick={handleRetry} disabled={streaming}>
                    Retry
                  </Button>
                ) : undefined
              }
              style={{ marginBottom: 8 }}
            />
          ) : null}
          {runState.snapshot.otherClient ? (
            <Alert
              message="Running in another window"
              description={runState.snapshot.reason}
              type="info"
              showIcon
              style={{ marginBottom: 8 }}
            />
          ) : null}
        </div>
      )}

      {/* Autopilot progress panel — outside Virtuoso so it's always visible (Issue #446) */}
      <AutopilotPanel
        state={autopilotState}
        onStop={handleStop}
        sessionId={sessionId}
        onResume={handleAutopilotResume}
      />

      {/* Demo CTA banner — shown after 3+ user messages */}
      {demo && userMessageCount >= 3 && !ctaDismissed && (
        <Alert
          message={
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 12,
              }}
            >
              <span>
                🤖 Like what you see?{" "}
                <strong>Deploy your own instance →</strong>
              </span>
              <Button
                type="primary"
                size="small"
                href="https://github.com/kainotomo/ph-agent-hub"
                target="_blank"
                rel="noopener noreferrer"
              >
                Get Started on GitHub
              </Button>
            </div>
          }
          type="info"
          closable
          onClose={() => setCtaDismissed(true)}
          style={{
            margin: "0 16px 0",
            borderLeft: "4px solid #1677ff",
          }}
        />
      )}

      {/* Input area */}
      <div
        style={{
          padding: "12px 16px",
          paddingBottom: "calc(12px + env(safe-area-inset-bottom, 0px))",
          borderTop: "1px solid #f0f0f0",
        }}
      >
        {pendingApproval && (
          <div style={{ marginBottom: 8 }}>
            <WorkspaceApprovalCard
              approval={pendingApproval}
              busy={approvalBusy}
              onApprove={() => void handleApprovalDecision(true)}
              onDeny={() => void handleApprovalDecision(false)}
              onCancel={() => void handleCancelApproval()}
            />
          </div>
        )}

        {/* Issue #754 — workspace references in this draft.  The message text
            is the source of truth; a chip only mirrors a token. */}
        {mentions.chips.length > 0 && (
          <div
            data-testid="composer-reference-chips"
            style={{ marginBottom: 8, display: "flex", flexWrap: "wrap", gap: 4 }}
          >
            {mentions.chips.map((chip) => (
              <Tag
                key={chip.token}
                icon={
                  chip.type === "directory" ? (
                    <FolderOutlined />
                  ) : (
                    <FileOutlined />
                  )
                }
                closable
                onClose={(event) => {
                  event.preventDefault();
                  mentions.removeChip(chip.token);
                }}
                title={chip.token}
                data-testid="composer-reference-chip"
                color="geekblue"
              >
                <span
                  style={{
                    display: "inline-block",
                    maxWidth: 240,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                    verticalAlign: "bottom",
                  }}
                >
                  {chip.path}
                  {chip.type === "directory" ? "/" : ""}
                </span>
              </Tag>
            ))}
          </div>
        )}

        {/* Pending file chips */}
        {pendingFiles.length > 0 && (
          <div style={{ marginBottom: 8, display: "flex", flexWrap: "wrap", gap: 4 }}>
            {pendingFiles.map((f) => (
              <Tag
                key={f.file_id}
                closable
                onClose={() => handleRemoveFile(f.file_id)}
                color="blue"
              >
                {f.original_filename}
              </Tag>
            ))}
          </div>
        )}

        {/* Edit mode indicator */}
        {editingMsgId && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              marginBottom: 8,
              padding: "4px 12px",
              background: "#fff7e6",
              border: "1px solid #ffd591",
              borderRadius: 6,
            }}
          >
            <EditOutlined style={{ color: "#fa8c16" }} />
            <Text type="secondary" style={{ fontSize: 13, flex: 1 }}>
              Editing message — a new branch will be created
            </Text>
            <Button
              type="text"
              size="small"
              icon={<CloseOutlined aria-hidden="true" />}
              onClick={handleCancelEdit}
              aria-label="Cancel edit"
            />
          </div>
        )}

        {isMobile && (showComposerMode || showAttachButton) && (
          <div
            data-testid="composer-tools-row"
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              width: "100%",
              marginBottom: 8,
            }}
          >
            {composerModeControl}
            {composerAttachButton}
          </div>
        )}
        <div
          data-testid="composer-message-row"
          style={{ display: "flex", alignItems: "flex-end", gap: 8, width: "100%" }}
        >
          {/* Issue #784 — on mobile the composer tooling sits in the tools row
              above, so the message field keeps the full width. */}
          {!isMobile && composerModeControl}
          {!isMobile && composerAttachButton}
          <div style={{ flex: 1, minWidth: 0, position: "relative" }}>
            {mentions.open && (
              <ComposerFilePicker
                items={mentions.items}
                activeIndex={mentions.activeIndex}
                loading={mentions.loading}
                error={mentions.error}
                note={mentions.note}
                emptyLabel={mentions.emptyLabel}
                onPick={mentions.pick}
                onHover={mentions.setActiveIndex}
              />
            )}
            <TextArea
              ref={setTextareaNode}
              value={inputValue}
              onChange={(e) => {
                setInputValue(e.target.value);
                setComposerCaret(
                  e.target.selectionStart ?? e.target.value.length,
                );
              }}
              onKeyUp={(e) =>
                setComposerCaret(
                  e.currentTarget.selectionStart ?? inputValue.length,
                )
              }
              onClick={(e) =>
                setComposerCaret(
                  e.currentTarget.selectionStart ?? inputValue.length,
                )
              }
              onSelect={(e) =>
                setComposerCaret(
                  (e.currentTarget as HTMLTextAreaElement).selectionStart ?? 0,
                )
              }
              {...(mentions.open
                ? {
                    "aria-autocomplete": "list" as const,
                    "aria-expanded": true,
                    "aria-controls": COMPOSER_FILE_PICKER_ID,
                    "aria-activedescendant":
                      mentions.items.length > 0
                        ? `composer-file-option-${Math.min(
                            mentions.activeIndex,
                            mentions.items.length - 1,
                          )}`
                        : undefined,
                  }
                : {})}
              onKeyDown={handleKeyDown}
              placeholder={
                editingMsgId
                  ? "Edit message…"
                  : isAutopilotMode
                  ? "Describe your goal… (autopilot)"
                  : isPlanMode
                  ? "Describe what to plan… (plan mode, read-only)"
                  : isTemporary
                  ? "Type a message…"
                  : isMobile
                  ? "Type a message…"
                  : "Type a message… (Enter to send, Shift+Enter for new line)"
              }
              autoSize={{ minRows: 1, maxRows: 6 }}
              disabled={streaming}
              style={{ resize: "none", width: "100%" }}
            />
          </div>
          {streaming ? (
            <Space size={4}>
              {streaming ? (
                // Issue #808 — the stop glyph is decorative, like the send
                // glyph below.  An Ant Design icon renders its own aria-label
                // (`stop`), which the accessible-name computation concatenated
                // with the button text (`stop Stop`).
                <Button
                  danger
                  icon={<StopOutlined aria-hidden="true" />}
                  onClick={handleStop}
                  aria-label={isMobile ? "Stop" : undefined}
                  title={isMobile ? "Stop" : undefined}
                >
                  {isMobile ? undefined : "Stop"}
                </Button>
              ) : (
                <Button
                  type="primary"
                  loading
                  disabled
                >
                  Sending…
                </Button>
              )}
              <Spin size="small" />
            </Space>
          ) : (
            // Issue #803 — the send glyph is decorative.  An Ant Design icon
            // renders its own aria-label (`send`), which the accessible-name
            // computation concatenated with the button text (`send Send`).
            <Button
              type="primary"
              icon={
                editingMsgId ? (
                  <EditOutlined aria-hidden="true" />
                ) : isAutopilotMode ? (
                  <RobotOutlined aria-hidden="true" />
                ) : (
                  <SendOutlined aria-hidden="true" />
                )
              }
              onClick={handleSend}
              disabled={!inputValue.trim()}
              aria-label={isMobile ? sendLabel : undefined}
              title={isMobile ? sendLabel : undefined}
            >
              {isMobile ? undefined : sendLabel}
            </Button>
          )}
        </div>
        {/* Issue #762 — the plan → goal handoff.  A finished plan answer can
            be promoted to the Goal mode objective in one click (the plan is
            placed in the composer so it can be trimmed before sending). */}
        {planReady && !streaming && !editingMsgId && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              marginTop: 6,
              padding: "4px 10px",
              background: "#f6ffed",
              border: "1px solid #b7eb8f",
              borderRadius: 6,
            }}
          >
            <Text type="secondary" style={{ fontSize: 12, flex: 1 }}>
              Plan ready — hand it to Goal mode to execute it autonomously
            </Text>
            <Button
              size="small"
              type="primary"
              icon={<RobotOutlined aria-hidden="true" />}
              onClick={() => {
                setInputValue(planReady);
                setComposerMode("goal");
                setPlanReady(null);
              }}
            >
              Use as goal
            </Button>
            <Button
              size="small"
              type="text"
              icon={<CloseOutlined aria-hidden="true" />}
              onClick={() => setPlanReady(null)}
              title="Dismiss"
              aria-label="Dismiss"
            />
          </div>
        )}
        {!pendingFlag && !demo && !widget && (
          <SessionUsageToolbar
            sessionId={sessionId}
            streaming={streaming}
            compact={isMobile}
          />
        )}
      </div>
        </div>

        {/* Issue #732 — the rail: a sibling of the transcript on desktop, an
            overlay on a narrow viewport.  It renders nothing when the session
            has no bound workspace. */}
        <WorkspaceRail
          sessionId={sessionId}
          workspaceConnectionId={
            workspaceConnectionId ?? materializedWorkspaceConnectionId
          }
          workspaceName={activeWorkspaceName}
          workspacePath={
            workspacePath ?? (pendingFlag ? pendWorkspacePath : null)
          }
          isPending={pendingFlag && !materializedWorkspaceConnectionId}
          demo={demo}
          widget={widget}
          embedded={embedded}
          overlay={isMobile}
        />
      </div>

      {/* Tools drawer */}
      {!embedded && (
        <SessionToolActivation
          sessionId={sessionId}
          open={toolsOpen}
          onClose={() => setToolsOpen(false)}
          selectedSkillId={selectedSkillId}
          autoSelectTools={pendingFlag ? pendAutoSelectTools : autoSelectTools}
          onAutoSelectToolsChange={(v) => handleSettingsUpdate({ auto_select_tools: v })}
          isPending={pendingFlag}
          pendingActiveToolIds={pendActiveToolIds}
          onPendingToolToggle={(toolId, checked) => {
            setPendActiveToolIds((prev) =>
              checked
                ? [...prev, toolId]
                : prev.filter((id) => id !== toolId)
            );
          }}
          pendingToolAccounts={pendToolAccounts}
          onPendingToolAccountChange={(toolId, credentialId) => {
            setPendToolAccounts((prev) => {
              const next = { ...prev };
              if (credentialId) {
                next[toolId] = credentialId;
              } else {
                delete next[toolId];
              }
              return next;
            });
          }}
        />
      )}
      </div>
    </ComposerReferenceContext.Provider>
  );
});

// ---------------------------------------------------------------------------
// Helper
// ---------------------------------------------------------------------------

function parseTextFromContent(content: unknown): string {
  if (!content) return "";
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .filter((c) => c && typeof c === "object" && c.type === "text")
      .map((c) => c.text || "")
      .join("");
  }
  return "";
}

export default ChatWindow;
