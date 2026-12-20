// =============================================================================
// PH Agent Hub — useStream Hook
// =============================================================================
// fetchEventSource wrapper; handles token/tool_start/tool_result/
// step_complete/message_complete/error/heartbeat events per
// streaming-protocol.md §5.
// POST to /chat/session/:id/message with Accept: text/event-stream.
// =============================================================================

import { useState, useCallback, useEffect, useRef } from "react";
import {
  fetchEventSource,
  EventStreamContentType,
} from "@microsoft/fetch-event-source";
import { getToken, refreshAccessToken } from "../../../services/api";
import { useStreamingContext } from "../../../providers/StreamingProvider";
import { describeHttpError, readJsonResponse, serverErrorMessage } from "../../../shared/utils/http";

const BASE_URL = import.meta.env.VITE_API_URL || "/api";

// ---------------------------------------------------------------------------
// Liveness + resume (Issue #604 follow-up)
// ---------------------------------------------------------------------------
// The backend stamps every event with a per-run monotonic `seq` and an SSE
// `id` of the form `<run_id>:<seq>`.  Two things depend on it:
//
//   * Dedupe — a reconnect replays the in-process buffer, which may include
//     tokens this tab already rendered.  Applying them again duplicates the
//     answer, so events at or below the stored cursor are dropped.
//   * Resume — the reconnect request forwards the cursor so the server
//     continues after it instead of replaying everything.
//
// The watchdog closes the remaining hole: a silently dead SSE connection
// (proxy, sleep, deploy) produces no onclose/onerror, so the UI would spin
// forever until a manual refresh.  A run that is alive emits at least a
// heartbeat every 15 s; 40 s of silence is treated as a dead link.

/** Silence (ms) after which an apparently-live stream is considered dead. */
const STALL_TIMEOUT_MS = 25_000;

/** How often the watchdog samples the last-event timestamp. */
const WATCHDOG_INTERVAL_MS = 5_000;

/**
 * Explicit terminal message for a rejected/expired credential (Issue #610).
 * The chat stream must never end a turn silently because the access token
 * was stale — the user needs to know that signing in again is the fix.
 */
export const AUTH_EXPIRED_MESSAGE =
  "Your session expired. Please sign in again.";

/**
 * Retry a request once with a freshly refreshed access token.
 *
 * The refresh itself is single-flight in `services/api`, so two streams
 * (or two tabs) that both hit 401 share one `/auth/refresh` call and one
 * rotated refresh token.  Only 401 is retried: a re-POST of anything else
 * could create a second message.
 *
 * Returns `{response, authExpired}` where `authExpired` is true when the
 * retried request was still unauthorised or no token could be obtained.
 */
async function fetchWithAuthRetry(
  input: RequestInfo | URL,
  init: RequestInit | undefined,
): Promise<{ response: Response; authExpired: boolean }> {
  let response = await fetch(input, init);
  if (response.status !== 401) return { response, authExpired: false };

  const fresh = await refreshAccessToken();
  if (!fresh) return { response, authExpired: true };

  const headers = new Headers(init?.headers);
  headers.set("Authorization", `Bearer ${fresh}`);
  response = await fetch(input, { ...init, headers });
  return { response, authExpired: response.status === 401 };
}

interface StreamCursor {
  runId: string;
  seq: number;
}

/** Extract `{runId, seq}` from an SSE `id`, or `null` for synthetic events. */
export function parseStreamCursor(
  id: string | undefined | null,
): StreamCursor | null {
  if (!id) return null;
  const separator = id.lastIndexOf(":");
  if (separator <= 0) return null;
  const seq = Number(id.slice(separator + 1));
  if (!Number.isFinite(seq) || seq <= 0) return null;
  return { runId: id.slice(0, separator), seq };
}

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface TokenEvent {
  event: "token";
  data: {
    session_id: string;
    message_id: string;
    delta: string;
    step_name?: string;
  };
}

export interface ToolStartEvent {
  event: "tool_start";
  data: {
    session_id: string;
    message_id: string;
    tool_name: string;
    tool_call_id: string;
    arguments: Record<string, unknown>;
    /** Issue #447 — present when multiple tools execute in parallel */
    batch_id?: string;
  };
}

export interface ToolResultEvent {
  event: "tool_result";
  data: {
    session_id: string;
    message_id: string;
    tool_call_id: string;
    tool_name: string;
    success: boolean;
    result_summary: unknown;
    /** Issue #447 — present when multiple tools execute in parallel */
    batch_id?: string;
  };
}

export interface MemoryUpdatedEvent {
  event: "memory_updated";
  data: {
    session_id: string;
    message_id: string;
    tool_name: string;
    action: string;
    key: string | null;
    success: boolean;
  };
}

export interface StepCompleteEvent {
  event: "step_complete";
  data: {
    session_id: string;
    message_id: string;
    step_name: string;
    /** Issue #447 — present when the step contained a parallel batch */
    batch_id?: string;
    /** Issue #447 — number of tools in the parallel batch */
    batch_size?: number;
  };
}

export interface MessageCompleteEvent {
  event: "message_complete";
  data: {
    session_id: string;
    message_id: string;
    content: string;
    model_id: string;
    model_name?: string;
    model_provider?: string;
    tokens_in?: number;
    tokens_out?: number;
    /** Issue #595 — per-turn telemetry. */
    input_tokens?: number;
    output_tokens?: number;
    cache_hits?: number;
    steps?: number;
    tool_calls?: number;
    budget_exceeded?: boolean;
    budget?: {
      max_steps: number;
      max_input_tokens: number;
      warn_ratio: number;
      max_steps_source: string;
      max_input_tokens_source: string;
    } | null;
    /** Workflow: final status of the overall workflow run */
    outcome?: "completed" | "paused";
    /** Workflow: list of pending request IDs when workflow is paused */
    pending_request_ids?: string[];
  };
}

/**
 * Issue #608/#616 — the producer's mandatory terminal frame.
 *
 * Always the last event of a chat/regenerate/edit run.  The web client
 * settles the visible turn from it instead of trusting the socket to close,
 * which is what stranded "AI is thinking…" when a stream was aborted by the
 * stall watchdog or a `stream_resync` (Issue #616).
 */
export interface RunTerminalEvent {
  event: "run_terminal";
  data: {
    session_id: string;
    outcome: "completed" | "failed" | "cancelled" | "lost" | "paused" | string;
    error_code?: string | null;
    message?: string | null;
    message_id?: string | null;
    persisted?: boolean;
    tokens_in?: number;
    tokens_out?: number;
    cache_hit_tokens?: number;
  };
}

/** Issue #595 — emitted at the warning threshold of a run budget. */
export interface BudgetWarningEvent {
  event: "budget_warning";
  data: {
    session_id: string;
    message_id: string;
    kind: "steps" | "input_tokens";
    consumed: number;
    budget: number;
    percent: number | null;
    steps: number;
    tool_calls: number;
    input_tokens: number;
    output_tokens: number;
    cache_hits: number;
  };
}

/** Issue #595 — emitted when a run is stopped at a run budget. */
export interface BudgetExceededEvent {
  event: "budget_exceeded";
  data: BudgetWarningEvent["data"];
}

/**
 * Issue #653 — emitted once per turn when cumulative provider-reported input
 * tokens cross a multiple of the model window, independent of the (possibly
 * unlimited) `max_input_tokens` budget.
 */
export interface ContextPressureEvent {
  event: "context_pressure";
  data: {
    kind: "context_pressure";
    context_length: number;
    multiplier: number;
    threshold: number;
    steps: number;
    tool_calls: number;
    input_tokens: number;
    output_tokens: number;
    cache_hits: number;
  };
}

export interface ReasoningTokenEvent {
  event: "reasoning_token";
  data: {
    session_id: string;
    message_id: string;
    delta: string;
  };
}

export interface ErrorEvent {
  event: "error";
  data: {
    session_id: string;
    message_id: string;
    error: string;
  };
}

export interface FollowUpQuestionsEvent {
  event: "follow_up_questions";
  data: {
    session_id: string;
    message_id: string;
    questions: string[];
  };
}

export interface SummarizedEvent {
  event: "summarized";
  data: {
    session_id: string;
    message_id: string;
    summary: string;
    summarized_message_count: number;
    tokens_saved: number;
  };
}

export interface TagsUpdatedEvent {
  event: "tags_updated";
  data: {
    session_id: string;
    tags: string[];
  };
}

export interface HeartbeatEvent {
  event: "heartbeat";
  data: Record<string, never>;
}

export interface StreamStartEvent {
  event: "stream_start";
  data: {
    session_id: string;
    message_id: string;
  };
}

// ---- Autopilot events (Issue #446) ---------------------------------------

export interface AutopilotTurnStartEvent {
  event: "autopilot_turn_start";
  data: {
    turn: number;
    max_turns: number;
    message?: string;
  };
}

export interface AutopilotTurnCompleteEvent {
  event: "autopilot_turn_complete";
  data: {
    turn: number;
    max_turns: number;
  };
}

export interface AutopilotCompleteEvent {
  event: "autopilot_complete";
  data: {
    summary: string;
    turn: number;
  };
}

export interface AutopilotMaxTurnsEvent {
  event: "autopilot_max_turns";
  data: {
    max_turns: number;
    session_id: string;
    message: string;
  };
}

export interface AutopilotPauseEvent {
  event: "autopilot_pause";
  data: {
    reason: string;
    turn: number;
  };
}

export interface AutopilotResumeEvent {
  event: "autopilot_resume";
  data: {
    turn: number;
    max_turns: number;
  };
}

// ---- Background task progress (Issue #449) --------------------------------

export interface ProgressEvent {
  event: "progress";
  data: {
    turn: number;
    max_turns: number;
    message: string;
  };
}

// ---- Workflow step events (MAF 1.19.0 multi-step workflows) ---------------

export interface WorkflowStepEvent {
  event: "workflow_step";
  data: {
    workflow_key?: string;
    step_id: string;
    step_index: number;
    total_steps: number;
    status: "started" | "completed" | "failed" | "bypassed";
    error?: {
      message: string;
      type: string;
    };
  };
}

// ---- Workflow approval requests -------------------------------------------

export interface WorkflowApprovalRequiredEvent {
  event: "workflow_approval_required";
  data: {
    type: "function_approval_request";
    request_id: string;
    step_id: string;
    tool_name: string | null;
    arguments: unknown;
  };
}

// Issue #694 — a plain chat run paused for a remote-workspace command approval.
export interface ChatApprovalRequiredEvent {
  event: "chat_approval_required";
  data: {
    type: "function_approval_request";
    request_id: string;
    run_id: string;
    session_id: string;
    tool_name: string;
    remote_tool: string;
    command: string;
    cwd: string | null;
    workspace: {
      id: string;
      name: string;
      host?: string | null;
      root_path?: string | null;
    };
    policy: Array<{ rule: string; match: string }>;
    env_keys: string[];
    created_at: string | null;
    expires_at: string | null;
    [key: string]: unknown;
  };
}

export type StreamEvent =
  | TokenEvent
  | ToolStartEvent
  | ToolResultEvent
  | MemoryUpdatedEvent
  | StepCompleteEvent
  | MessageCompleteEvent
  | RunTerminalEvent
  | BudgetWarningEvent
  | BudgetExceededEvent
  | ContextPressureEvent
  | ReasoningTokenEvent
  | FollowUpQuestionsEvent
  | SummarizedEvent
  | TagsUpdatedEvent
  | StreamStartEvent
  | AutopilotTurnStartEvent
  | AutopilotTurnCompleteEvent
  | AutopilotCompleteEvent
  | AutopilotMaxTurnsEvent
  | AutopilotPauseEvent
  | AutopilotResumeEvent
  | ProgressEvent
  | WorkflowStepEvent
  | ErrorEvent
  | HeartbeatEvent;

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

export function useStream(apiPrefix: string = "chat") {
  const [streaming, setStreaming] = useState(false);
  const [streamingSessionId, setStreamingSessionId] = useState<string | null>(
    null,
  );
  const abortRef = useRef<AbortController | null>(null);

  // Issue #604 follow-up — resume + liveness state.
  // Cursors are per session because one hook instance serves the visible
  // conversation while runs for other sessions continue in the background.
  const cursorsRef = useRef<Record<string, StreamCursor>>({});
  const lastEventAtRef = useRef<number>(0);
  const watchdogRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const clearWatchdog = useCallback(() => {
    if (watchdogRef.current !== null) {
      clearInterval(watchdogRef.current);
      watchdogRef.current = null;
    }
  }, []);

  /**
   * Is *controller* still the stream this tab is showing?
   *
   * A stream can be superseded by a resume/send before its old callbacks
   * drain.  Only the active stream may change `streaming`, touch the status
   * store, or run the caller's terminal cleanup — otherwise a late callback
   * from a previous conversation can clear a live spinner or revive a dead
   * one (Issue #616).
   */
  const isActiveStream = useCallback(
    (controller: AbortController): boolean => abortRef.current === controller,
    [],
  );

  /**
   * Abort a stream that has gone silent.  The caller reconnects from the
   * stored cursor, so recovery is a resume rather than a replay.
   *
   * `fetchEventSource` resolves silently when its signal is aborted and never
   * calls `onclose`, so the tab-local state MUST be settled here: relying on
   * the abort path was what left `streaming` stuck forever after a stall
   * (Issue #616).
   */
  const armWatchdog = useCallback(
    (
      sessionId: string,
      controller: AbortController,
      onStall?: (sessionId: string) => void,
    ) => {
      clearWatchdog();
      lastEventAtRef.current = Date.now();
      watchdogRef.current = setInterval(() => {
        if (Date.now() - lastEventAtRef.current < STALL_TIMEOUT_MS) return;
        // A superseded stream's watchdog must never fire: the new stream owns
        // the state (and armed its own watchdog when it opened).
        if (abortRef.current !== controller) {
          clearWatchdog();
          return;
        }
        clearWatchdog();
        controller.abort();
        abortRef.current = null;
        setStreaming(false);
        setStreamingSessionId(null);
        // Do not remove the status-store entry: the run may still be alive
        // server-side (a silent link, not a finished run).  The authoritative
        // status poll owns that spinner, and the caller resumes from its
        // cursor via `onStall`.
        onStall?.(sessionId);
      }, WATCHDOG_INTERVAL_MS);
    },
    [clearWatchdog],
  );

  // Stop the watchdog when the component goes away (navigation/unmount).
  useEffect(() => clearWatchdog, [clearWatchdog]);

  /**
   * Record an incoming SSE event and report whether it is new.
   *
   * Returns `false` for an event the tab has already applied — a replay
   * after reconnect, or a duplicate delivery — so the message is never
   * doubled.  Synthetic events without an id (heartbeat, resync) always
   * pass and still count as liveness.
   */
  const acceptEvent = useCallback(
    (sessionId: string, id: string | undefined | null): boolean => {
      lastEventAtRef.current = Date.now();
      const cursor = parseStreamCursor(id);
      if (!cursor) return true;
      const previous = cursorsRef.current[sessionId];
      if (
        previous &&
        previous.runId === cursor.runId &&
        cursor.seq <= previous.seq
      ) {
        return false;
      }
      cursorsRef.current[sessionId] = cursor;
      return true;
    },
    [],
  );

  // Issue #455 — share streaming state with sidebar via context.
  // addStreamingSession: called when a stream starts (regardless of session).
  // removeStreamingSession: called when a stream ends for this session.
  const { addStreamingSession, removeStreamingSession, getRunId } =
    useStreamingContext();

  // Abort any in-flight SSE stream when the hook unmounts. Without this,
  // @microsoft/fetch-event-source reconnects on document visibility change
  // after navigation, re-POSTing the message (Issue #124).
  //
  // Issue #455: We intentionally do NOT call stopStream here — the agent
  // should keep running in the background.  We only abort the local SSE
  // subscription so the component doesn't leak memory.
  //
  // IMPORTANT: Do NOT clear the streaming context here.  When the user
  // navigates from /chat/:sessionId to /chat (no session), ChatWindow
  // unmounts and this cleanup runs.  If we cleared context here, the
  // sidebar spinner would disappear even though the agent is still
  // running in the background.  Context is only cleared on actual
  // stream end (message_complete event, onerror, stopStream).
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  const startStream = useCallback(
    async (
      sessionId: string,
      content: string,
      fileIds: string[] | undefined,
      temperature: number | undefined,
      sessionData: Record<string, unknown> | undefined,
      handlers: {
        onToken?: (token: string, messageId: string) => void;
        onToolStart?: (data: ToolStartEvent["data"]) => void;
        onToolResult?: (data: ToolResultEvent["data"]) => void;
        onMemoryUpdated?: (data: MemoryUpdatedEvent["data"]) => void;
        onStepComplete?: (data: StepCompleteEvent["data"]) => void;
        onMessageComplete?: (data: MessageCompleteEvent["data"]) => void;
        /** Issue #608/#616 — the run's mandatory terminal frame. */
        onRunTerminal?: (data: RunTerminalEvent["data"]) => void;
        onReasoningToken?: (delta: string, messageId: string) => void;
        onFollowUpQuestions?: (questions: string[]) => void;
        onSummarized?: (data: SummarizedEvent["data"]) => void;
        onTagsUpdated?: (data?: TagsUpdatedEvent["data"]) => void;
        onStreamStart?: () => void;
        onAutopilotTurnStart?: (data: AutopilotTurnStartEvent["data"]) => void;
        onAutopilotTurnComplete?: (data: AutopilotTurnCompleteEvent["data"]) => void;
        onAutopilotComplete?: (data: AutopilotCompleteEvent["data"]) => void;
        onAutopilotMaxTurns?: (data: AutopilotMaxTurnsEvent["data"]) => void;
        onAutopilotPause?: (data: AutopilotPauseEvent["data"]) => void;
        onAutopilotResume?: (data: AutopilotResumeEvent["data"]) => void;
        onProgress?: (data: ProgressEvent["data"]) => void;
        onWorkflowStep?: (data: WorkflowStepEvent["data"]) => void;
        onWorkflowApprovalRequired?: (data: WorkflowApprovalRequiredEvent["data"]) => void;
        /** Issue #694 — a chat run paused for a remote-workspace command approval. */
        onChatApprovalRequired?: (data: ChatApprovalRequiredEvent["data"]) => void;
        /** Delegated sub-agent progress event (Issue #574). */
        onSubagentEvent?: (
          name: string,
          data: Record<string, unknown>,
        ) => void;
        /** Non-fatal setup warning, e.g. a delegate build failure (#635). */
        onWarning?: (data: Record<string, unknown>) => void;
        onError?: (error: string, messageId: string) => void;
        /** A transport failure (network drop, killed backend), as opposed to
         *  a producer `error` event.  The run is `lost`, not failed (#609). */
        onTransportError?: (error: string) => void;
        /** A second client tried to send while a run is active (HTTP 409). */
        onSessionBusy?: (info: {
          sessionId: string;
          runId: string | null;
        }) => void;
        /** The stream went silent past the stall timeout; the caller should
         *  resume from the stored cursor. */
        onStall?: (sessionId: string) => void;
        /** The server reported that the resume cursor fell outside the
         *  replay buffer — reload persisted state instead of trusting the
         *  partial text held in memory. */
        onResync?: (event: { event?: string; data: string; id?: string }) => void;
        onClose?: () => void;
      },
      autopilot?: boolean,
      background?: boolean,
      plan?: boolean,
    ) => {
      const controller = new AbortController();
      abortRef.current = controller;
      setStreaming(true);
      setStreamingSessionId(sessionId);
      addStreamingSession(sessionId);
      handlers.onStreamStart?.();

      // Issue #604 — a second tab/device sending to a busy session gets
      // HTTP 409 with the active run_id.  Remember that so the error path
      // can attach to the existing run instead of reporting a failure or
      // removing the spinner.
      let sessionBusy = false;
      // Issue #610 — true when a 401 survived the single refresh/retry.
      // The stream must surface it instead of closing silently.
      let authExpired = false;

      const token = getToken();

      const isSessionInPath = apiPrefix === "chat";
      const messageUrl = isSessionInPath
        ? `${BASE_URL}/chat/session/${sessionId}/message`
        : `${BASE_URL}/${apiPrefix}/session/message`;

      // For non-chat modes (demo, widget), use regular fetch instead of
      // fetchEventSource, which has issues with SSE POST requests.
      if (!isSessionInPath) {
        try {
          // Don't use AbortController for demo — it conflicts with
          // React StrictMode's lifecycle and causes signal aborts.
          const res = await fetch(messageUrl, {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Accept: "application/json",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            body: JSON.stringify({
              content,
              file_ids: fileIds || [],
              ...(temperature !== undefined ? { temperature } : {}),
              ...(sessionData ? { session_data: sessionData } : {}),
              ...(autopilot ? { autopilot: true } : {}),
              ...(background ? { background: true } : {}),
              ...(plan ? { plan: true } : {}),
            }),
          });
          if (!res.ok) {
            // Issue #622 — a plain-text 500 must surface as a readable
            // error, never as a JSON parse failure with empty content.
            throw new Error(await describeHttpError(res));
          }
          const data = await readJsonResponse<{
            message_id?: string;
            content?: string;
          }>(res);
          // Call onMessageComplete first so it finalizes the message
          // without clearing content (the demo mode onMessageComplete
          // handler sets the final content from the data).
          handlers.onMessageComplete?.({
            session_id: sessionId,
            message_id: data.message_id || "",
            content: data.content || "",
            model_id: "",
            model_name: "",
          });
          // Deliver tokens so the streaming UI shows the response
          handlers.onToken?.(data.content || "", data.message_id || "");
        } catch (err) {
          handlers.onError?.(
            err instanceof Error ? err.message : String(err),
            "",
          );
        } finally {
          setStreaming(false);
          setStreamingSessionId(null);
          removeStreamingSession(sessionId);
          handlers.onClose?.();
        }
        return;
      }

      try {
        await fetchEventSource(
          messageUrl,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Accept: "text/event-stream",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            body: JSON.stringify({
              content,
              file_ids: fileIds || [],
              ...(temperature !== undefined ? { temperature } : {}),
              ...(sessionData ? { session_data: sessionData } : {}),
              ...(autopilot ? { autopilot: true } : {}),
              ...(background ? { background: true } : {}),
              ...(plan ? { plan: true } : {}),
            }),
            // Issue #610 — refresh once on 401 and retry the same POST.
            // Issue #604 — inspect 409s before fetch-event-source turns
            // them into a generic "Request failed with status 409".
            fetch: async (input, init) => {
              const { response, authExpired: expired } =
                await fetchWithAuthRetry(input, init);
              authExpired = expired;
              if (response.status === 409) {
                let busyRunId: string | null = null;
                try {
                  const payload = await response.clone().json();
                  busyRunId =
                    typeof payload?.run_id === "string"
                      ? payload.run_id
                      : null;
                } catch {
                  // Body is optional; the status SSE will reconcile.
                }
                sessionBusy = true;
                addStreamingSession(sessionId, busyRunId);
                handlers.onSessionBusy?.({ sessionId, runId: busyRunId });
              }
              return response;
            },
            openWhenHidden: true,
            signal: controller.signal,
            async onopen(response) {
              // A superseded stream must not claim this tab's transport
              // state (Issue #616).
              if (!isActiveStream(controller)) return;
              if (
                response.ok &&
                response.headers
                  .get("content-type")
                  ?.includes(EventStreamContentType)
              ) {
                // Backend has confirmed the connection — session exists
                // and message was persisted.  Fire the callback so
                // callers can invalidate sidebar, etc.
                addStreamingSession(
                  sessionId,
                  response.headers.get("x-run-id"),
                );
                armWatchdog(sessionId, controller, handlers.onStall);
                handlers.onStreamStart?.();
                return;
              }
              // Not an SSE response — #609/#610 require an explicit terminal
              // state instead of a silent close.  The agent may still be
              // running in the background; onClose still runs so the caller
              // can refetch, but the user is told what happened.
              if (authExpired || response.status === 401) {
                handlers.onError?.(AUTH_EXPIRED_MESSAGE, "");
                handlers.onClose?.();
                return;
              }
              if (sessionBusy) {
                // Another client owns the session (Issue #604): keep its
                // spinner and let the status poll reconcile.
                handlers.onClose?.();
                return;
              }
              if (response.status === 404) {
                handlers.onError?.(
                  "This conversation no longer exists. Refresh the page to continue.",
                  "",
                );
                handlers.onClose?.();
                return;
              }
              // Issue #788 — a rejected start (422 attachment guard, 413
              // too-large, …) carries an actionable `detail`.  Prefer it over
              // the bare HTTP status; keep the generic sentence otherwise.
              let serverDetail: string | null = null;
              if (!response.ok) {
                try {
                  serverDetail = await serverErrorMessage(response.clone());
                } catch {
                  serverDetail = null;
                }
              }
              handlers.onError?.(
                serverDetail ||
                  (response.ok
                    ? "The server did not start a response stream. Please try again."
                    : `The server could not start the response (HTTP ${response.status}). Please try again.`),
                "",
              );
              handlers.onClose?.();
            },
            onmessage(ev) {
              // Ignore events from a stream this tab has already replaced.
              if (!isActiveStream(controller)) return;
              // Drop replays of events this tab already rendered and keep
              // the liveness clock fresh (Issue #604 follow-up).
              if (!acceptEvent(sessionId, ev.id)) return;
              if (ev.event === "stream_resync") {
                // The cursor fell out of the replay buffer: the partial text
                // in memory may have a hole, so stop and let the caller
                // reload the persisted message.  The abort path of
                // fetchEventSource is silent (no onclose), so settle the
                // local state here or the view spins forever (Issue #616).
                clearWatchdog();
                controller.abort();
                abortRef.current = null;
                setStreaming(false);
                setStreamingSessionId(null);
                handlers.onResync?.(ev);
                return;
              }
              try {
                const parsed = JSON.parse(ev.data);
                switch (ev.event) {
                  case "token":
                    handlers.onToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "tool_start":
                    handlers.onToolStart?.(parsed);
                    break;
                  case "tool_result":
                    handlers.onToolResult?.(parsed);
                    break;
                  case "memory_updated":
                    handlers.onMemoryUpdated?.(parsed);
                    break;
                  case "step_complete":
                    handlers.onStepComplete?.(parsed);
                    break;
                  case "message_complete":
                    handlers.onMessageComplete?.(parsed);
                    break;
                  case "subagent_start":
                  case "subagent_token":
                  case "subagent_reasoning_token":
                  case "subagent_tool_start":
                  case "subagent_tool_result":
                  case "subagent_complete":
                  case "subagent_error":
                    handlers?.onSubagentEvent?.(ev.event, parsed);
                    break;
                  case "chat_approval_required":
                    handlers.onChatApprovalRequired?.(parsed);
                    break;
                  case "workflow_approval_required":
                    handlers.onWorkflowApprovalRequired?.(parsed);
                    break;
                  case "reasoning_token":
                    handlers.onReasoningToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "follow_up_questions":
                    handlers.onFollowUpQuestions?.(parsed.questions || []);
                    break;
                  case "summarized":
                    handlers.onSummarized?.(parsed);
                    break;
                  case "warning":
                    handlers.onWarning?.(parsed);
                    break;
                  case "tags_updated":
                    handlers.onTagsUpdated?.(parsed);
                    break;
                  case "autopilot_turn_start":
                    handlers.onAutopilotTurnStart?.(parsed);
                    break;
                  case "autopilot_turn_complete":
                    handlers.onAutopilotTurnComplete?.(parsed);
                    break;
                  case "autopilot_complete":
                    handlers.onAutopilotComplete?.(parsed);
                    break;
                  case "autopilot_max_turns":
                    handlers.onAutopilotMaxTurns?.(parsed);
                    break;
                  case "autopilot_pause":
                    handlers.onAutopilotPause?.(parsed);
                    break;
                  case "autopilot_resume":
                    handlers.onAutopilotResume?.(parsed);
                    break;
                  case "progress":
                    handlers.onProgress?.(parsed);
                    break;
                  case "workflow_step":
                    handlers.onWorkflowStep?.(parsed);
                    break;
                  case "error":
                    handlers.onError?.(parsed.message || parsed.error || "Unknown error", parsed.message_id);
                    break;
                  case "run_terminal":
                    // The producer's last frame: the turn is over even if the
                    // socket lingers.  Settle the local transport and let the
                    // caller adopt the recorded outcome (Issue #616).
                    handlers.onRunTerminal?.(parsed);
                    removeStreamingSession(sessionId);
                    setStreaming(false);
                    setStreamingSessionId(null);
                    break;
                  case "heartbeat":
                    // Ignore heartbeats
                    break;
                }
              } catch {
                // Ignore parse errors on individual events
              }
            },
            onclose() {
              // A stream this tab already replaced must not clear the state
              // or run cleanup for the current turn (Issue #616).
              if (!isActiveStream(controller)) return;
              abortRef.current = null;
              clearWatchdog();
              // Always remove from active set — the stream has ended
              // regardless of how (natural end or error).  An intentional
              // abort never reaches here (the library resolves silently and
              // the aborting path settles the state itself).
              removeStreamingSession(sessionId);
              setStreaming(false);
              setStreamingSessionId(null);
              handlers.onClose?.();
            },
            onerror(_err) {
              // A superseded stream must not report into the current turn.
              if (!isActiveStream(controller)) throw _err;
              clearWatchdog();
              // IMPORTANT: must THROW to prevent fetchEventSource from
              // scheduling a retry.  When onerror returns (doesn't throw),
              // the library schedules create() via setTimeout(1000), which
              // sends a SECOND POST with the same body — causing duplicate
              // messages or ERR_ABORTED on the retried request (Issue #478).
              //
              // On throw, the library's inner catch calls reject(InnerErr),
              // which rejects the outer promise and lands in the catch
              // block below.  No retry.
              if (controller.signal.aborted) {
                // Intentional abort (cleanup, stopStream) — clean up
                // silently.  The outer catch will call handlers.onClose.
                setStreaming(false);
                setStreamingSessionId(null);
                throw _err;
              }
              if (sessionBusy) {
                // Another client owns the session — keep the sidebar
                // spinner and let the status stream report the real run.
                setStreaming(false);
                setStreamingSessionId(null);
                throw _err;
              }
              // Actual transport error — report it and throw to reject the
              // promise.  The outer catch calls onClose for final cleanup.
              const errMsg =
                _err instanceof Error ? _err.message : String(_err);
              removeStreamingSession(sessionId);
              setStreaming(false);
              setStreamingSessionId(null);
              // A transport failure is not a producer failure: the client
              // state machine turns a close-while-running into `lost` and
              // renders the reason (#609).  Fall back to onError for callers
              // that have not adopted the state machine yet.
              if (handlers.onTransportError) {
                handlers.onTransportError(errMsg);
              } else {
                handlers.onError?.(errMsg, "");
              }
              throw _err;
            },
          },
        );
      } catch (err) {
        // A superseded stream must not run the new turn's cleanup.
        if (!isActiveStream(controller)) return;
        // When onerror threw: onError was already called inside onerror.
        // We still call onClose so the caller can run query invalidation
        // and final cleanup (onError only does state reset + toast).
        if (sessionBusy) {
          // Keep the busy session's spinner; it is owned by another run.
          handlers.onClose?.();
        } else if (!controller.signal.aborted) {
          handlers.onClose?.();
          removeStreamingSession(sessionId);
        } else {
          // Intentional abort: the onerror handler already cleaned up
          // streaming state.  We still fire onClose so the caller can
          // run final cleanup (query invalidation, etc.).
          handlers.onClose?.();
        }
        if (abortRef.current === controller) abortRef.current = null;
        setStreaming(false);
        setStreamingSessionId(null);
      }
    },
    [acceptEvent, armWatchdog, clearWatchdog, isActiveStream],
  );

  const stopStream = useCallback(
    async (sessionId: string) => {
      // Capture the controller BEFORE the cancel round-trip.  A Retry can
      // start a new stream while the DELETE is in flight; the safety-net
      // abort must never kill that newer stream.
      const controller = abortRef.current;
      // 1. Tell the backend to cancel via Redis flag — the agent runner
      //    checks this on every token yield, breaks, persists the partial
      //    response, and ends the stream normally.
      try {
        const token = getToken();
        const runId = getRunId(sessionId);
        const streamUrl = apiPrefix === "chat"
          ? `${BASE_URL}/chat/session/${sessionId}/stream${
              runId ? `?run_id=${encodeURIComponent(runId)}` : ""
            }`
          : `${BASE_URL}/${apiPrefix}/session/stream`;
        await fetch(streamUrl, {
          method: "DELETE",
          headers: token ? { Authorization: `Bearer ${token}` } : {},
        });
      } catch {
        // Best effort
      }
      // Only clear the active set for THIS stream.  A retry may already
      // have registered its own stream while the DELETE was in flight.
      if (abortRef.current === controller) {
        removeStreamingSession(sessionId);
      }
      // 2. Schedule a safety-net abort in case the backend doesn't finish
      //    within 2 s (e.g. stuck in a long tool call).  When the backend
      //    shuts down cleanly the onclose handler fires and does the final
      //    setStreaming(false) + setStreamingSessionId(null).
      if (controller) {
        setTimeout(() => {
          if (abortRef.current === controller && !controller.signal.aborted) {
            controller.abort();
            setStreaming(false);
            setStreamingSessionId(null);
          }
        }, 2000);
      } else if (abortRef.current === controller) {
        setStreaming(false);
        setStreamingSessionId(null);
      }
    },
    [apiPrefix, getRunId],
  );

  const startReconnect = useCallback(
    async (
      sessionId: string,
      handlers: {
        onToken?: (token: string, messageId: string) => void;
        onToolStart?: (data: ToolStartEvent["data"]) => void;
        onToolResult?: (data: ToolResultEvent["data"]) => void;
        onMemoryUpdated?: (data: MemoryUpdatedEvent["data"]) => void;
        onStepComplete?: (data: StepCompleteEvent["data"]) => void;
        onMessageComplete?: (data: MessageCompleteEvent["data"]) => void;
        /** Issue #608/#616 — the run's mandatory terminal frame. */
        onRunTerminal?: (data: RunTerminalEvent["data"]) => void;
        onReasoningToken?: (delta: string, messageId: string) => void;
        onFollowUpQuestions?: (questions: string[]) => void;
        onSummarized?: (data: SummarizedEvent["data"]) => void;
        onTagsUpdated?: (data?: TagsUpdatedEvent["data"]) => void;
        onStreamStart?: () => void;
        onAutopilotTurnStart?: (data: AutopilotTurnStartEvent["data"]) => void;
        onAutopilotTurnComplete?: (data: AutopilotTurnCompleteEvent["data"]) => void;
        onAutopilotComplete?: (data: AutopilotCompleteEvent["data"]) => void;
        onAutopilotMaxTurns?: (data: AutopilotMaxTurnsEvent["data"]) => void;
        onAutopilotPause?: (data: AutopilotPauseEvent["data"]) => void;
        onAutopilotResume?: (data: AutopilotResumeEvent["data"]) => void;
        onProgress?: (data: ProgressEvent["data"]) => void;
        onWorkflowStep?: (data: WorkflowStepEvent["data"]) => void;
        onWorkflowApprovalRequired?: (data: WorkflowApprovalRequiredEvent["data"]) => void;
        /** Issue #694 — a chat run paused for a remote-workspace command approval. */
        onChatApprovalRequired?: (data: ChatApprovalRequiredEvent["data"]) => void;
        /** Delegated sub-agent progress event (Issue #574). */
        onSubagentEvent?: (
          name: string,
          data: Record<string, unknown>,
        ) => void;
        /** Non-fatal setup warning, e.g. a delegate build failure (#635). */
        onWarning?: (data: Record<string, unknown>) => void;
        onError?: (error: string, messageId: string) => void;
        /** A second client tried to send while a run is active (HTTP 409). */
        onSessionBusy?: (info: {
          sessionId: string;
          runId: string | null;
        }) => void;
        /** The stream went silent past the stall timeout; the caller should
         *  resume from the stored cursor. */
        onStall?: (sessionId: string) => void;
        /** The server reported that the resume cursor fell outside the
         *  replay buffer — reload persisted state instead of trusting the
         *  partial text held in memory. */
        onResync?: (event: { event?: string; data: string; id?: string }) => void;
        onClose?: () => void;
      },
    ): Promise<void> => {
      const controller = new AbortController();
      abortRef.current = controller;
      // Issue #610 — a stale token must not end the reconnect silently.
      let reconnectAuthExpired = false;

      // IMPORTANT: Do NOT set streaming=true yet — wait until onopen
      // confirms the SSE connection is live.  This prevents a race where
      // startReconnect sets streaming=true, then immediately an onerror/
      // onclose fires (because the agent finished between getStreamStatus
      // and the reconnect request), leaving streaming=true with no actual
      // SSE stream.
      //
      // streamingSessionId and context are set inside onopen.
      const token = getToken();

      const reconnectCursor = cursorsRef.current[sessionId];
      const resumeQuery = reconnectCursor
        ? `?since_seq=${reconnectCursor.seq}&since_run=${encodeURIComponent(reconnectCursor.runId)}`
        : "";
      try {
        await fetchEventSource(
          `${BASE_URL}/chat/session/${sessionId}/stream${resumeQuery}`,
          {
            method: "GET",
            headers: {
              Accept: "text/event-stream",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            openWhenHidden: true,
            signal: controller.signal,
            // Issue #610 — 401 on the idempotent events GET: refresh once
            // and reopen with the same cursor.
            fetch: async (input, init) => {
              const result = await fetchWithAuthRetry(input, init);
              reconnectAuthExpired = result.authExpired;
              return result.response;
            },
            async onopen(response) {
              // A superseded stream must not claim this tab's transport
              // state (Issue #616).
              if (!isActiveStream(controller)) return;
              if (
                response.ok &&
                response.headers
                  .get("content-type")
                  ?.includes(EventStreamContentType)
              ) {
                // SSE connection confirmed — now signal that streaming is live.
                setStreaming(true);
                setStreamingSessionId(sessionId);
                addStreamingSession(sessionId);
                armWatchdog(sessionId, controller, handlers.onStall);
                // The "reconnecting" indicator is about attaching, not about
                // the run: it must clear as soon as the stream is open, not
                // when the answer finishes.
                handlers.onStreamStart?.();
                return;
              }
              // Agent finished between status check and reconnect request.
              // Backend returns 200 OK with {"active": false} as JSON.
              // May also include autopilot_state for panel recovery.
              if (response.ok) {
                // Try to read the response body for autopilot state.
                response.clone().json().then(body => {
                  if (body && body.autopilot_state) {
                    // Fire the appropriate synthetic event so the
                    // autopilot panel transitions to the correct final
                    // state.  The error handler now updates autopilotState
                    // to status: "error" (see buildStreamHandlers).
                    const state = body.autopilot_state;
                    if (state === "COMPLETED") {
                      handlers.onAutopilotComplete?.({
                        summary: "",
                        turn: 0,
                      });
                    } else if (state === "FAILED" || state === "CANCELLED") {
                      handlers.onError?.(
                        `Autopilot ${state.toLowerCase()}`,
                        "",
                      );
                    } else if (state === "PAUSED") {
                      handlers.onAutopilotPause?.({
                        reason: "Autopilot was paused",
                        turn: 0,
                      });
                    }
                  }
                }).catch(() => {
                  // Ignore parse errors — fall through to normal close.
                });
                handlers.onClose?.();
                return;
              }
              // Issue #610 — a stale token is an explicit failure, never a
              // silent close.
              if (reconnectAuthExpired || response.status === 401) {
                handlers.onError?.(AUTH_EXPIRED_MESSAGE, "");
                handlers.onClose?.();
                return;
              }
              // If the stream is not available (agent already finished),
              // treat it as a normal close.
              if (response.status === 404 || response.status === 400) {
                handlers.onError?.(
                  "This conversation no longer exists. Refresh the page to continue.",
                  "",
                );
                handlers.onClose?.();
                return;
              }
              // Issue #788 — show the server's own sentence when there is one.
              let resumeDetail: string | null = null;
              if (!response.ok) {
                try {
                  resumeDetail = await serverErrorMessage(response.clone());
                } catch {
                  resumeDetail = null;
                }
              }
              handlers.onError?.(
                resumeDetail ||
                  `Could not resume the response (HTTP ${response.status}). Please try again.`,
                "",
              );
              handlers.onClose?.();
            },
            onmessage(ev) {
              // Ignore events from a stream this tab has already replaced.
              if (!isActiveStream(controller)) return;
              // The reconnect replays the server buffer; events this tab
              // already applied must not be re-appended (Issue #604
              // follow-up).
              if (!acceptEvent(sessionId, ev.id)) return;
              if (ev.event === "stream_resync") {
                // Aborting a fetchEventSource stream is silent (no onclose),
                // so settle the transport here instead of leaving the view
                // "thinking" (Issue #616).
                clearWatchdog();
                controller.abort();
                abortRef.current = null;
                setStreaming(false);
                setStreamingSessionId(null);
                handlers.onResync?.(ev);
                return;
              }
              try {
                const parsed = JSON.parse(ev.data);
                switch (ev.event) {
                  case "token":
                    handlers.onToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "tool_start":
                    handlers.onToolStart?.(parsed);
                    break;
                  case "tool_result":
                    handlers.onToolResult?.(parsed);
                    break;
                  case "memory_updated":
                    handlers.onMemoryUpdated?.(parsed);
                    break;
                  case "step_complete":
                    handlers.onStepComplete?.(parsed);
                    break;
                  case "message_complete":
                    handlers.onMessageComplete?.(parsed);
                    break;
                  case "subagent_start":
                  case "subagent_token":
                  case "subagent_reasoning_token":
                  case "subagent_tool_start":
                  case "subagent_tool_result":
                  case "subagent_complete":
                  case "subagent_error":
                    handlers?.onSubagentEvent?.(ev.event, parsed);
                    break;
                  case "chat_approval_required":
                    handlers.onChatApprovalRequired?.(parsed);
                    break;
                  case "workflow_approval_required":
                    handlers.onWorkflowApprovalRequired?.(parsed);
                    break;
                  case "reasoning_token":
                    handlers.onReasoningToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "follow_up_questions":
                    handlers.onFollowUpQuestions?.(parsed.questions || []);
                    break;
                  case "summarized":
                    handlers.onSummarized?.(parsed);
                    break;
                  case "warning":
                    handlers.onWarning?.(parsed);
                    break;
                  case "tags_updated":
                    handlers.onTagsUpdated?.(parsed);
                    break;
                  case "autopilot_turn_start":
                    handlers.onAutopilotTurnStart?.(parsed);
                    break;
                  case "autopilot_turn_complete":
                    handlers.onAutopilotTurnComplete?.(parsed);
                    break;
                  case "autopilot_complete":
                    handlers.onAutopilotComplete?.(parsed);
                    break;
                  case "autopilot_max_turns":
                    handlers.onAutopilotMaxTurns?.(parsed);
                    break;
                  case "autopilot_pause":
                    handlers.onAutopilotPause?.(parsed);
                    break;
                  case "autopilot_resume":
                    handlers.onAutopilotResume?.(parsed);
                    break;
                  case "workflow_step":
                    handlers.onWorkflowStep?.(parsed);
                    break;
                  case "error":
                    handlers.onError?.(parsed.message || parsed.error || "Unknown error", parsed.message_id);
                    break;
                  case "run_terminal":
                    // The producer's last frame: the turn is over even if the
                    // socket lingers.  Settle the local transport and let the
                    // caller adopt the recorded outcome (Issue #616).
                    handlers.onRunTerminal?.(parsed);
                    removeStreamingSession(sessionId);
                    setStreaming(false);
                    setStreamingSessionId(null);
                    break;
                  case "heartbeat":
                    break;
                }
              } catch {
                // Ignore parse errors on individual events
              }
            },
            onclose() {
              // A superseded stream must not clear the current turn.
              if (!isActiveStream(controller)) return;
              abortRef.current = null;
              clearWatchdog();
              if (!controller.signal.aborted) {
                removeStreamingSession(sessionId);
              }
              setStreaming(false);
              setStreamingSessionId(null);
              handlers.onClose?.();
            },
            onerror(_err) {
              // A superseded stream must not report into the current turn.
              if (!isActiveStream(controller)) return;
              abortRef.current = null;
              clearWatchdog();
              if (controller.signal.aborted) {
                setStreaming(false);
                setStreamingSessionId(null);
                handlers.onClose?.();
                return;
              }
              removeStreamingSession(sessionId);
              setStreaming(false);
              setStreamingSessionId(null);
              handlers.onClose?.();
              // Don't throw — prevents fetchEventSource retry loop.
            },
          },
        );
      } catch (err) {
        if (!isActiveStream(controller)) return;
        if (!controller.signal.aborted) {
          handlers.onError?.(String(err), "");
          removeStreamingSession(sessionId);
        }
        if (abortRef.current === controller) abortRef.current = null;
        setStreaming(false);
        setStreamingSessionId(null);
      }
    },
    [acceptEvent, armWatchdog, clearWatchdog, isActiveStream],
  );

  const startRegenerateStream = useCallback(
    async (
      sessionId: string,
      messageId: string,
      handlers: {
        onToken?: (token: string, messageId: string) => void;
        onToolStart?: (data: ToolStartEvent["data"]) => void;
        onToolResult?: (data: ToolResultEvent["data"]) => void;
        onMemoryUpdated?: (data: MemoryUpdatedEvent["data"]) => void;
        onStepComplete?: (data: StepCompleteEvent["data"]) => void;
        onMessageComplete?: (data: MessageCompleteEvent["data"]) => void;
        /** Issue #608/#616 — the run's mandatory terminal frame. */
        onRunTerminal?: (data: RunTerminalEvent["data"]) => void;
        onReasoningToken?: (delta: string, messageId: string) => void;
        onFollowUpQuestions?: (questions: string[]) => void;
        onSummarized?: (data: SummarizedEvent["data"]) => void;
        onTagsUpdated?: (data?: TagsUpdatedEvent["data"]) => void;
        onStreamStart?: () => void;
        onAutopilotTurnStart?: (data: AutopilotTurnStartEvent["data"]) => void;
        onAutopilotTurnComplete?: (data: AutopilotTurnCompleteEvent["data"]) => void;
        onAutopilotComplete?: (data: AutopilotCompleteEvent["data"]) => void;
        onAutopilotMaxTurns?: (data: AutopilotMaxTurnsEvent["data"]) => void;
        onAutopilotPause?: (data: AutopilotPauseEvent["data"]) => void;
        onAutopilotResume?: (data: AutopilotResumeEvent["data"]) => void;
        onProgress?: (data: ProgressEvent["data"]) => void;
        onWorkflowStep?: (data: WorkflowStepEvent["data"]) => void;
        onWorkflowApprovalRequired?: (data: WorkflowApprovalRequiredEvent["data"]) => void;
        /** Issue #694 — a chat run paused for a remote-workspace command approval. */
        onChatApprovalRequired?: (data: ChatApprovalRequiredEvent["data"]) => void;
        /** Delegated sub-agent progress event (Issue #574). */
        onSubagentEvent?: (
          name: string,
          data: Record<string, unknown>,
        ) => void;
        /** Non-fatal setup warning, e.g. a delegate build failure (#635). */
        onWarning?: (data: Record<string, unknown>) => void;
        onError?: (error: string, messageId: string) => void;
        /** A second client tried to send while a run is active (HTTP 409). */
        onSessionBusy?: (info: {
          sessionId: string;
          runId: string | null;
        }) => void;
        /** The stream went silent past the stall timeout; the caller should
         *  resume from the stored cursor. */
        onStall?: (sessionId: string) => void;
        /** The server reported that the resume cursor fell outside the
         *  replay buffer — reload persisted state instead of trusting the
         *  partial text held in memory. */
        onResync?: (event: { event?: string; data: string; id?: string }) => void;
        onClose?: () => void;
      } | undefined,
    ) => {
      const controller = new AbortController();
      abortRef.current = controller;
      setStreaming(true);
      setStreamingSessionId(sessionId);
      addStreamingSession(sessionId);

      const token = getToken();

      try {
        await fetchEventSource(
          `${BASE_URL}/chat/session/${sessionId}/message/${messageId}/regenerate`,
          {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              Accept: "text/event-stream",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            openWhenHidden: true,
            signal: controller.signal,
            async onopen(response) {
              // A superseded stream must not claim this tab's transport
              // state (Issue #616).
              if (!isActiveStream(controller)) return;
              if (
                response.ok &&
                response.headers
                  .get("content-type")
                  ?.includes(EventStreamContentType)
              ) {
                return;
              }
            },
            onmessage(ev) {
              // Ignore events from a stream this tab has already replaced.
              if (!isActiveStream(controller)) return;
              try {
                const parsed = JSON.parse(ev.data);
                switch (ev.event) {
                  case "token":
                    if (handlers) handlers.onToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "tool_start":
                    if (handlers) handlers.onToolStart?.(parsed);
                    break;
                  case "tool_result":
                    if (handlers) handlers.onToolResult?.(parsed);
                    break;
                  case "memory_updated":
                    if (handlers) handlers.onMemoryUpdated?.(parsed);
                    break;
                  case "step_complete":
                    if (handlers) handlers.onStepComplete?.(parsed);
                    break;
                  case "message_complete":
                    if (handlers) handlers.onMessageComplete?.(parsed);
                    break;
                  case "subagent_start":
                  case "subagent_token":
                  case "subagent_reasoning_token":
                  case "subagent_tool_start":
                  case "subagent_tool_result":
                  case "subagent_complete":
                  case "subagent_error":
                    handlers?.onSubagentEvent?.(ev.event, parsed);
                    break;
                  case "chat_approval_required":
                    if (handlers) handlers.onChatApprovalRequired?.(parsed);
                    break;
                  case "workflow_approval_required":
                    if (handlers) handlers.onWorkflowApprovalRequired?.(parsed);
                    break;
                  case "reasoning_token":
                    if (handlers) handlers.onReasoningToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "follow_up_questions":
                    if (handlers) handlers.onFollowUpQuestions?.(parsed.questions || []);
                    break;
                  case "summarized":
                    if (handlers) handlers.onSummarized?.(parsed);
                    break;
                  case "warning":
                    if (handlers) handlers.onWarning?.(parsed);
                    break;
                  case "tags_updated":
                    if (handlers) handlers.onTagsUpdated?.(parsed);
                    break;
                  case "workflow_step":
                    if (handlers) handlers.onWorkflowStep?.(parsed);
                    break;
                  case "error":
                    if (handlers) handlers.onError?.(parsed.message || parsed.error || "Unknown error", parsed.message_id);
                    break;
                  case "run_terminal":
                    // The producer's last frame: the turn is over even if the
                    // socket lingers (Issue #616).
                    if (handlers) {
                      handlers.onRunTerminal?.(parsed);
                      removeStreamingSession(sessionId);
                    }
                    setStreaming(false);
                    setStreamingSessionId(null);
                    break;
                  case "heartbeat":
                    break;
                }
              } catch {
                // Ignore parse errors on individual events
              }
            },
            onclose() {
              // A superseded stream must not clear the current turn.
              if (!isActiveStream(controller)) return;
              abortRef.current = null;
              if (!controller.signal.aborted) {
                removeStreamingSession(sessionId);
              }
              setStreaming(false);
              setStreamingSessionId(null);
              if (handlers) handlers.onClose?.();
            },
            onerror(_err) {
              // A superseded stream must not report into the current turn.
              if (!isActiveStream(controller)) return;
              abortRef.current = null;
              if (controller.signal.aborted) {
                setStreaming(false);
                setStreamingSessionId(null);
                if (handlers) handlers.onClose?.();
                return;
              }
              removeStreamingSession(sessionId);
              setStreaming(false);
              setStreamingSessionId(null);
              if (handlers) handlers.onClose?.();
              // Don't throw — prevents fetchEventSource retry loop.
            },
          },
        );
      } catch (err) {
        // A superseded stream must not run the new turn's cleanup.
        if (!isActiveStream(controller)) return;
        if (!controller.signal.aborted) {
          if (handlers) handlers.onError?.(String(err), "");
          removeStreamingSession(sessionId);
        }
        if (abortRef.current === controller) abortRef.current = null;
        setStreaming(false);
        setStreamingSessionId(null);
      }
    },
    [isActiveStream],
  );

  const startEditStream = useCallback(
    async (
      sessionId: string,
      messageId: string,
      content: string,
      temperature: number | undefined,
      handlers: {
        onToken?: (token: string, messageId: string) => void;
        onToolStart?: (data: ToolStartEvent["data"]) => void;
        onToolResult?: (data: ToolResultEvent["data"]) => void;
        onMemoryUpdated?: (data: MemoryUpdatedEvent["data"]) => void;
        onStepComplete?: (data: StepCompleteEvent["data"]) => void;
        onMessageComplete?: (data: MessageCompleteEvent["data"]) => void;
        /** Issue #608/#616 — the run's mandatory terminal frame. */
        onRunTerminal?: (data: RunTerminalEvent["data"]) => void;
        onReasoningToken?: (delta: string, messageId: string) => void;
        onFollowUpQuestions?: (questions: string[]) => void;
        onSummarized?: (data: SummarizedEvent["data"]) => void;
        onTagsUpdated?: (data?: TagsUpdatedEvent["data"]) => void;
        onStreamStart?: () => void;
        onWorkflowStep?: (data: WorkflowStepEvent["data"]) => void;
        onWorkflowApprovalRequired?: (data: WorkflowApprovalRequiredEvent["data"]) => void;
        /** Issue #694 — a chat run paused for a remote-workspace command approval. */
        onChatApprovalRequired?: (data: ChatApprovalRequiredEvent["data"]) => void;
        /** Delegated sub-agent progress event (Issue #574). */
        onSubagentEvent?: (
          name: string,
          data: Record<string, unknown>,
        ) => void;
        /** Non-fatal setup warning, e.g. a delegate build failure (#635). */
        onWarning?: (data: Record<string, unknown>) => void;
        onError?: (error: string, messageId: string) => void;
        /** A second client tried to send while a run is active (HTTP 409). */
        onSessionBusy?: (info: {
          sessionId: string;
          runId: string | null;
        }) => void;
        /** The stream went silent past the stall timeout; the caller should
         *  resume from the stored cursor. */
        onStall?: (sessionId: string) => void;
        /** The server reported that the resume cursor fell outside the
         *  replay buffer — reload persisted state instead of trusting the
         *  partial text held in memory. */
        onResync?: (event: { event?: string; data: string; id?: string }) => void;
        onClose?: () => void;
      },
    ) => {
      const controller = new AbortController();
      abortRef.current = controller;
      setStreaming(true);
      setStreamingSessionId(sessionId);
      addStreamingSession(sessionId);

      const token = getToken();

      try {
        await fetchEventSource(
          `${BASE_URL}/chat/session/${sessionId}/message/${messageId}`,
          {
            method: "PUT",
            headers: {
              "Content-Type": "application/json",
              Accept: "text/event-stream",
              ...(token ? { Authorization: `Bearer ${token}` } : {}),
            },
            body: JSON.stringify({
              content,
              ...(temperature !== undefined ? { temperature } : {}),
            }),
            openWhenHidden: true,
            signal: controller.signal,
            async onopen(response) {
              if (
                response.ok &&
                response.headers
                  .get("content-type")
                  ?.includes(EventStreamContentType)
              ) {
                // Backend confirmed edit — start the duration timer.
                handlers.onStreamStart?.();
                return;
              }
            },
            onmessage(ev) {
              // Ignore events from a stream this tab has already replaced.
              if (!isActiveStream(controller)) return;
              try {
                const parsed = JSON.parse(ev.data);
                switch (ev.event) {
                  case "token":
                    handlers.onToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "tool_start":
                    handlers.onToolStart?.(parsed);
                    break;
                  case "tool_result":
                    handlers.onToolResult?.(parsed);
                    break;
                  case "memory_updated":
                    handlers.onMemoryUpdated?.(parsed);
                    break;
                  case "step_complete":
                    handlers.onStepComplete?.(parsed);
                    break;
                  case "message_complete":
                    handlers.onMessageComplete?.(parsed);
                    break;
                  case "subagent_start":
                  case "subagent_token":
                  case "subagent_reasoning_token":
                  case "subagent_tool_start":
                  case "subagent_tool_result":
                  case "subagent_complete":
                  case "subagent_error":
                    handlers?.onSubagentEvent?.(ev.event, parsed);
                    break;
                  case "chat_approval_required":
                    handlers.onChatApprovalRequired?.(parsed);
                    break;
                  case "workflow_approval_required":
                    handlers.onWorkflowApprovalRequired?.(parsed);
                    break;
                  case "reasoning_token":
                    handlers.onReasoningToken?.(parsed.delta, parsed.message_id);
                    break;
                  case "follow_up_questions":
                    handlers.onFollowUpQuestions?.(parsed.questions || []);
                    break;
                  case "summarized":
                    handlers.onSummarized?.(parsed);
                    break;
                  case "warning":
                    handlers.onWarning?.(parsed);
                    break;
                  case "tags_updated":
                    handlers.onTagsUpdated?.(parsed);
                    break;
                  case "workflow_step":
                    handlers.onWorkflowStep?.(parsed);
                    break;
                  case "error":
                    handlers.onError?.(parsed.message || parsed.error || "Unknown error", parsed.message_id);
                    break;
                  case "run_terminal":
                    // The producer's last frame: the turn is over even if the
                    // socket lingers.  Settle the local transport and let the
                    // caller adopt the recorded outcome (Issue #616).
                    handlers.onRunTerminal?.(parsed);
                    removeStreamingSession(sessionId);
                    setStreaming(false);
                    setStreamingSessionId(null);
                    break;
                  case "heartbeat":
                    break;
                }
              } catch {
                // Ignore parse errors on individual events
              }
            },
            onclose() {
              if (!controller.signal.aborted) {
                removeStreamingSession(sessionId);
              }
              setStreaming(false);
              setStreamingSessionId(null);
              if (handlers) handlers.onClose?.();
            },
            onerror(_err) {
              if (controller.signal.aborted) {
                setStreaming(false);
                setStreamingSessionId(null);
                if (handlers) handlers.onClose?.();
                return;
              }
              removeStreamingSession(sessionId);
              setStreaming(false);
              setStreamingSessionId(null);
              if (handlers) handlers.onClose?.();
              // Don't throw — prevents fetchEventSource retry loop.
            },
          },
        );
      } catch (err) {
        if (!controller.signal.aborted) {
          handlers?.onError?.(String(err), "");
          removeStreamingSession(sessionId);
        }
        setStreaming(false);
        setStreamingSessionId(null);
      }
    },
    [],
  );

  // Issue #455: when the parent component reuses this hook across session
  // navigations (same route, different param), the old fetchEventSource is
  // still alive (the cleanup effect only fires on unmount, not on session
  // change).  This creates TWO connections to the same bridge and stale
  // onclose/onerror callbacks that override the new streaming state.
  //
  // We therefore abort the old SSE connection here.  This is safe: it only
  // closes the LOCAL fetchEventSource — the background agent task on the
  // backend continues running independently.
  //
  // IMPORTANT: Do NOT touch the streaming context here — the sidebar
  // spinner must persist when navigating away from a running session.
  const resetStream = useCallback(() => {
    // Disarm the watchdog first: a stall timer left behind by the previous
    // session must never fire (and reconnect) after the user has moved on
    // (Issue #616).
    clearWatchdog();
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    setStreaming(false);
    setStreamingSessionId(null);
  }, [clearWatchdog]);

  return {
    streaming,
    streamingSessionId,
    resetStream,
    startStream,
    startRegenerateStream,
    startEditStream,
    stopStream,
    startReconnect,
  };
}

// ---------------------------------------------------------------------------
// Workflow approval helpers
// ---------------------------------------------------------------------------

export interface WorkflowApprovalBody {
  approvals: Array<{ request_id: string; approved: boolean }>;
}

/**
 * POST to /api/chat/session/{sessionId}/workflow/resume with approval decisions.
 * The backend generates the message_id itself — callers must NOT supply one.
 * Returns the raw Response so the caller can attach SSE handling.
 */
export async function resumeWorkflowApproval(
  sessionId: string,
  body: WorkflowApprovalBody,
): Promise<Response> {
  const token = getToken();
  return fetch(`${BASE_URL}/chat/session/${sessionId}/workflow/resume`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: JSON.stringify(body),
  });
}

export default useStream;
