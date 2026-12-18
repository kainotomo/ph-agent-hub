// =============================================================================
// PH Agent Hub — ProcessSteps
// =============================================================================
// Renders a single process fold per assistant turn.
//
// Fold header: summarizeProcess(steps) — a stable turn summary.  It never
// renders a step body (Issue #591); raw reasoning stays in the expandable
// Thinking row.
// Body: ordered step rows (reasoning, tool_call, tool_result, text).
//
// Lazy-fetch (Issue #539):
//   When content is summary-only (no full text/output), StepRow fetches the
//   full body on expand via GET /session/…/message/…/step/:index.
//
// Props:
//   steps: ProcessStep[] — the ordered process steps for this turn.
//   sessionId: string — session id for lazy fetch.
//   messageId: string — message id for lazy fetch.
//   streaming?: boolean — true while the turn is streaming.
//
// Open state:
//   Always starts closed; user toggles with click.
//   Arrow shows → when closed, ↓ when open.
//
// Step rows:
//   Native <button aria-expanded> header + conditionally mounted body.
//   Per-row open state + separate lazy-fetch state.
//
// Parallel batch:
//   parallel rows render "⚡ Running {n} tools in parallel…" header
//   followed by member rows with paddingLeft: 12.
//   Non-parallel batches render member rows flat.
// =============================================================================

import { useState } from "react";
import {
  CaretDownOutlined,
  CaretRightOutlined,
  BulbOutlined,
  ToolOutlined,
  CheckOutlined,
  CloseOutlined,
  FileTextOutlined,
  RobotOutlined,
} from "@ant-design/icons";
import { Tag, Spin, Button } from "antd";
import type { ProcessStep, ProcessRowBatch } from "../utils/buildSteps";
import {
  buildSubagentSteps,
  groupProcessRows,
  reasoningSummary,
  summarizeProcess,
} from "../utils/buildSteps";
import { getMessageStep } from "../services/chat";
import { useQuery } from "@tanstack/react-query";
import { extractDiffBlock } from "../utils/diff";
import { WorkspaceDiff } from "./WorkspaceDiff";
import { openWorkspacePreview } from "../../workspace/preview/navigation";
import {
  FallbackCommands,
  extractFallbackCommands,
} from "./FallbackCommands";

// ---------------------------------------------------------------------------
// Internal: tool-call file references (Issue #736)
// ---------------------------------------------------------------------------

interface ToolFileReference {
  path: string;
  line: number | null;
}

/** The line a tool call points at, when it is a positive integer. */
function toolCallLine(args: Record<string, unknown>): number | null {
  for (const key of ["line", "start_line", "offset"]) {
    const value = args[key];
    if (typeof value === "number" && Number.isInteger(value) && value > 0) {
      return value;
    }
  }
  return null;
}

/**
 * The file a tool call targets, from the argument names the built-in tools
 * use.  The workspace preview opens the path and, when present, the line.
 */
export function toolCallFileReference(
  args: Record<string, unknown> | undefined,
): ToolFileReference | null {
  if (!args || typeof args !== "object") return null;
  for (const key of ["path", "file_path", "filePath"]) {
    const value = args[key];
    if (typeof value === "string" && value.trim()) {
      return { path: value, line: toolCallLine(args) };
    }
  }
  return null;
}

function ToolFileLink({
  reference,
  sessionId,
}: {
  reference: ToolFileReference;
  sessionId: string;
}) {
  const label = `${reference.path}${
    reference.line === null ? "" : `:${reference.line}`
  }`;
  return (
    <button
      type="button"
      data-testid="process-file-link"
      title={`Open ${label} in the workspace preview`}
      onClick={() =>
        openWorkspacePreview(sessionId, reference.path, reference.line)
      }
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        marginBottom: 4,
        padding: 0,
        border: "none",
        background: "transparent",
        color: "#1677ff",
        cursor: "pointer",
        fontFamily: "inherit",
        fontSize: 12,
        textAlign: "left",
        maxWidth: "100%",
        overflowWrap: "anywhere",
      }}
    >
      <FileTextOutlined style={{ fontSize: 12 }} />
      <span>{label}</span>
    </button>
  );
}

// ---------------------------------------------------------------------------
// Internal: StepRow (lazy-fetch)
// ---------------------------------------------------------------------------

function StepRow({
  step,
  sessionId,
  messageId,
  nested = false,
  allowLazyFetch = true,
}: {
  step: ProcessStep;
  sessionId: string;
  messageId: string;
  /** Nested sub-agent rows carry their bodies inline and never lazy-fetch. */
  nested?: boolean;
  /** Guest sessions cannot call the user-only step endpoint (Issue #622). */
  allowLazyFetch?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const toggle = () => setOpen((v) => !v);

  const fileReference =
    step.kind === "tool_call" ? toolCallFileReference(step.args) : null;

  // Headers always show summary preview from the compact content.

  // Lazy-fetch full body on expand.
  // We only need to fetch when the part is summary-only (no text/output
  // already present) AND the step is expanded.
  const needsFetch =
    allowLazyFetch &&
    !nested &&
    ((step.kind === "reasoning" && !step.text) ||
      (step.kind === "tool_result" && step.output === undefined) ||
      (step.kind === "text" && !step.text));

  const { data: fullStep, isLoading, isError, refetch } = useQuery({
    queryKey: ["message-step", messageId, step.index],
    queryFn: () => getMessageStep(sessionId, messageId, step.index),
    enabled: needsFetch && open,
    staleTime: 10_000, // avoid refetching within 10s
  });

  // Merge full body into step for rendering.
  const displayText = fullStep?.full_text ?? step.text ?? step.summary;
  const displayOutput = fullStep?.full_output ?? step.output;
  const diffOutput =
    typeof displayOutput === "string" ? extractDiffBlock(displayOutput) : null;
  // Issue #770 — a tool result that answers with `fallback_commands` gets one
  // "Run in terminal" button per command (the user's own keystroke).
  const fallbackCommands =
    step.kind === "tool_result" ? extractFallbackCommands(displayOutput) : [];
  // Shown when the body is not (yet) available — keeps the row informative
  // even if the lazy fetch fails.
  const fallbackText =
    step.kind === "tool_result"
      ? step.outputSummary ??
        (step.outputChars ? `${step.outputChars} chars` : "(no output)")
      : displayText || "(no content)";

  const header = (
    <button
      type="button"
      aria-expanded={open}
      onClick={toggle}
      data-testid={`step-row-${step.kind}`}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 6,
        width: "100%",
        textAlign: "left",
        border: "none",
        background: "transparent",
        padding: "4px 0",
        cursor: "pointer",
        fontSize: 13,
        color: "#333",
        fontFamily: "inherit",
      }}
    >
      <span style={{ fontSize: 10, color: "#999", flexShrink: 0 }}>
        {open ? <CaretDownOutlined /> : <CaretRightOutlined />}
      </span>
      {step.kind === "reasoning" && (
        <>
          <BulbOutlined style={{ color: "#722ed1", fontSize: 13 }} />
          <span style={{ color: "#531dab", fontWeight: 500 }}>Thinking</span>
          <span
            style={{
              color: "#888",
              fontSize: 12,
              whiteSpace: "nowrap",
              overflow: "hidden",
              textOverflow: "ellipsis",
              marginLeft: 4,
              maxWidth: 300,
            }}
            title={displayText}
          >
            {step.summary
              ? step.summary
              : step.chars
                ? `${step.chars} chars`
                : reasoningSummary(step.text || "", false)}
          </span>
        </>
      )}
      {step.kind === "tool_call" && (
        <>
          <ToolOutlined style={{ color: "#1677ff", fontSize: 13 }} />
          <Tag color="blue" style={{ margin: 0, fontSize: 12 }}>
            {step.name || "tool"}
          </Tag>
        </>
      )}
      {step.kind === "tool_result" && (
        <>
          <ToolOutlined style={{ color: "#52c41a", fontSize: 13 }} />
          <Tag
            color={step.isError ? "red" : "green"}
            style={{ margin: 0, fontSize: 12 }}
          >
            {step.isError ? <CloseOutlined /> : <CheckOutlined />}{" "}
            {step.name || "result"}
          </Tag>
          {(step.outputSummary || step.outputChars) && (
            <span
              style={{
                color: "#888",
                fontSize: 12,
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
                marginLeft: 4,
                maxWidth: 200,
              }}
              title={step.outputSummary}
            >
              {step.outputSummary || `${step.outputChars} chars`}
            </span>
          )}
        </>
      )}
      {step.kind === "text" && (
        <>
          <FileTextOutlined style={{ color: "#888", fontSize: 13 }} />
          <span style={{ color: "#666", fontSize: 12 }}>
            {step.summary ||
              step.text?.split("\n")[0]?.slice(0, 60) ||
              "(text)"}
          </span>
        </>
      )}
    </button>
  );

  return (
    <div style={{ marginBottom: 4 }}>
      {header}
      {open && (
        <div
          style={{
            marginLeft: 20,
            marginTop: 2,
            maxHeight: 300,
            overflow: "auto",
            borderLeft: "3px solid #d3adf7",
            padding: "4px 12px",
          }}
        >
          {isLoading ? (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 6,
                fontSize: 12,
                color: "#888",
              }}
            >
              <Spin size="small" /> Loading…
            </div>
          ) : isError ? (
            <div data-testid="step-fetch-error">
              <div
                style={{
                  fontSize: 12,
                  whiteSpace: "pre-wrap",
                  margin: 0,
                  color: "#999",
                }}
              >
                {fallbackText}
              </div>
              <Button
                type="link"
                size="small"
                style={{ padding: 0, fontSize: 12 }}
                onClick={() => refetch()}
              >
                Retry
              </Button>
            </div>
          ) : (
            <>
              {step.kind === "reasoning" && (
                <div
                  style={{
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    margin: 0,
                    color: "#531dab",
                  }}
                >
                  {displayText}
                </div>
              )}
              {step.kind === "tool_call" && (
                <>
                  {fileReference && sessionId && (
                    <ToolFileLink
                      reference={fileReference}
                      sessionId={sessionId}
                    />
                  )}
                  <pre
                    style={{
                      fontSize: 12,
                      margin: 0,
                      maxHeight: 200,
                      overflow: "auto",
                      whiteSpace: "pre-wrap",
                      color: "#333",
                    }}
                  >
                    {step.args
                      ? JSON.stringify(step.args, null, 2)
                      : "(no arguments)"}
                  </pre>
                </>
              )}
              {step.kind === "tool_result" && (
                <div
                  style={{
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    margin: 0,
                    color: "#333",
                    maxHeight: 200,
                    overflow: "auto",
                  }}
                >
                  {diffOutput ? (
                    <>
                      {diffOutput.before && (
                        <div style={{ marginBottom: 6 }}>{diffOutput.before}</div>
                      )}
                      <WorkspaceDiff diff={diffOutput.diff} />
                      {diffOutput.after && <div>{diffOutput.after}</div>}
                    </>
                  ) : displayOutput !== undefined ? (
                    typeof displayOutput === "string" ? (
                      displayOutput
                    ) : (
                      JSON.stringify(displayOutput)
                    )
                  ) : (
                    "(no output)"
                  )}
                  {fallbackCommands.length > 0 && (
                    <FallbackCommands
                      sessionId={sessionId}
                      commands={fallbackCommands}
                    />
                  )}
                </div>
              )}
              {step.kind === "text" && (
                <div
                  style={{
                    fontSize: 12,
                    whiteSpace: "pre-wrap",
                    margin: 0,
                    color: "#333",
                    maxHeight: 200,
                    overflow: "auto",
                  }}
                >
                  {displayText}
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Internal: SubagentRow (Issue #574)
// ---------------------------------------------------------------------------
// Renders a delegated sub-agent as its own fold: header shows the persona,
// live status, duration and tokens; the body shows the parent's brief, the
// inherited/omitted tool chips, and the child's nested timeline.
// ---------------------------------------------------------------------------

function SubagentRow({
  step,
  sessionId,
}: {
  step: ProcessStep;
  sessionId: string;
}) {
  const [open, setOpen] = useState(false);
  const sub = step.subagent;
  if (!sub) return null;

  const status = sub.status ?? "complete";
  const running = status === "running";
  const failed = status === "error";
  const nestedSteps = buildSubagentSteps(sub.steps);
  const rows = groupProcessRows(nestedSteps);
  const duration =
    typeof sub.duration_ms === "number"
      ? `${(sub.duration_ms / 1000).toFixed(1)}s`
      : null;
  const tokens = (sub.tokens_in ?? 0) + (sub.tokens_out ?? 0);
  const meta = [
    duration,
    tokens > 0 ? `${tokens} tok` : null,
    typeof sub.depth === "number" && sub.depth > 0 ? `depth ${sub.depth}` : null,
    // Issue #760 — a child that ran on an external provider says so.
    sub.provider && sub.provider !== "hub" ? `via ${sub.provider}` : null,
  ].filter(Boolean) as string[];

  return (
    <div style={{ marginBottom: 4 }} data-testid="subagent-row">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        data-testid="subagent-header"
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          width: "100%",
          textAlign: "left",
          border: "none",
          background: "transparent",
          padding: "4px 0",
          cursor: "pointer",
          fontSize: 13,
          color: "#333",
          fontFamily: "inherit",
        }}
      >
        <span style={{ fontSize: 10, color: "#999", flexShrink: 0 }}>
          {open ? <CaretDownOutlined /> : <CaretRightOutlined />}
        </span>
        <RobotOutlined style={{ color: "#722ed1", fontSize: 13 }} />
        <Tag color="purple" style={{ margin: 0, fontSize: 12 }}>
          Subagent
        </Tag>
        <span style={{ color: "#531dab", fontWeight: 500 }}>
          {sub.name || "sub-agent"}
        </span>
        {running && <Spin size="small" />}
        {running && <span style={{ color: "#888", fontSize: 12 }}>working…</span>}
        {!running && failed && (
          <Tag color="red" style={{ margin: 0, fontSize: 12 }}>
            <CloseOutlined /> error
          </Tag>
        )}
        {!running && !failed && (
          <Tag color="green" style={{ margin: 0, fontSize: 12 }}>
            <CheckOutlined /> done
          </Tag>
        )}
        {meta.length > 0 && (
          <span style={{ color: "#888", fontSize: 12 }}>{meta.join(" · ")}</span>
        )}
      </button>

      {open && (
        <div
          data-testid="subagent-body"
          style={{
            marginLeft: 20,
            marginTop: 2,
            maxHeight: 320,
            overflow: "auto",
            borderLeft: "3px solid #d3adf7",
            padding: "4px 12px",
          }}
        >
          {sub.prompt && (
            <div
              data-testid="subagent-prompt"
              style={{
                fontSize: 12,
                fontStyle: "italic",
                color: "#666",
                whiteSpace: "pre-wrap",
                marginBottom: 6,
              }}
            >
              “
              {sub.prompt.length > 300
                ? `${sub.prompt.slice(0, 300)}…`
                : sub.prompt}
              ”
            </div>
          )}

          <div style={{ marginBottom: 6 }}>
            {sub.model_role && (
              <Tag style={{ fontSize: 11 }}>
                {sub.model_role}
                {sub.model_name ? ` → ${sub.model_name}` : ""}
              </Tag>
            )}
            {(sub.tools ?? []).map((t) => (
              <Tag key={`tool-${t}`} color="blue" style={{ fontSize: 11 }}>
                {t}
              </Tag>
            ))}
            {(sub.omitted ?? []).map((t) => (
              <Tag key={`omitted-${t}`} style={{ fontSize: 11, color: "#999" }}>
                {t} — omitted
              </Tag>
            ))}
          </div>

          {sub.error && (
            <div
              data-testid="subagent-error"
              style={{ fontSize: 12, color: "#cf1322", marginBottom: 6 }}
            >
              {sub.error}
            </div>
          )}

          {rows.length === 0 ? (
            <div style={{ fontSize: 12, color: "#999" }}>
              (no sub-agent activity recorded)
            </div>
          ) : (
            rows.map((row, i) => {
              if (row.type === "step") {
                // Issue #757 — a child that delegated further carries its
                // own children as nested subagent payloads on its delegate
                // steps; render them as nested folds too.
                if (row.step.kind === "tool_result" && row.step.subagent) {
                  return (
                    <SubagentRow
                      key={row.step.key}
                      step={row.step}
                      sessionId={sessionId}
                    />
                  );
                }
                return (
                  <StepRow
                    key={row.step.key}
                    step={row.step}
                    sessionId={sessionId}
                    messageId=""
                    nested
                  />
                );
              }
              const batch = row as ProcessRowBatch;
              return (
                <div key={`subagent-batch-${i}`}>
                  {batch.steps.map((s) =>
                    s.kind === "tool_result" && s.subagent ? (
                      <SubagentRow
                        key={s.key}
                        step={s}
                        sessionId={sessionId}
                      />
                    ) : (
                      <StepRow
                        key={s.key}
                        step={s}
                        sessionId={sessionId}
                        messageId=""
                        nested
                      />
                    ),
                  )}
                </div>
              );
            })
          )}

          {sub.steps_truncated && (
            <div style={{ fontSize: 11, color: "#999" }}>
              …earlier sub-agent activity truncated
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface ProcessStepsProps {
  steps: ProcessStep[];
  sessionId: string;
  messageId: string;
  /** Guest sessions keep summary/fallback text but skip user-only fetches. */
  allowLazyFetch?: boolean;
}

export function ProcessSteps({
  steps,
  sessionId,
  messageId,
  allowLazyFetch = true,
}: ProcessStepsProps) {
  const [open, setOpen] = useState(false);
  const bodyId = `process-fold-${messageId}`;

  if (steps.length === 0) return null;

  const rows = groupProcessRows(steps);

  return (
    <div style={{ marginBottom: 8 }}>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((v) => !v)}
        style={{
          display: "flex",
          alignItems: "center",
          gap: 6,
          width: "100%",
          textAlign: "left",
          border: "none",
          background: "transparent",
          padding: "4px 0",
          cursor: "pointer",
          fontSize: 12,
          color: "#888",
          fontFamily: "inherit",
        }}
      >
        {open ? <CaretDownOutlined style={{ fontSize: 10 }} /> : <CaretRightOutlined style={{ fontSize: 10 }} />}
        <span>{summarizeProcess(steps)}</span>
        {rows.length > 1 && (
          <span style={{ marginLeft: 4, color: "#aaa" }}>
            {rows.length} step{rows.length === 1 ? "" : "s"}
          </span>
        )}
      </button>
      {open && (
        <div id={bodyId} style={{ paddingLeft: 16 }}>
          {rows.map((row, i) => {
            if (row.type === "step") {
              // Delegated sub-agent results render as their own nested fold.
              if (row.step.kind === "tool_result" && row.step.subagent) {
                return (
                  <SubagentRow
                    key={row.step.key}
                    step={row.step}
                    sessionId={sessionId}
                  />
                );
              }
              return (
                <StepRow
                  key={row.step.key}
                  step={row.step}
                  sessionId={sessionId}
                  messageId={messageId}
                  allowLazyFetch={allowLazyFetch}
                />
              );
            }
            const batch = row as ProcessRowBatch;
            return (
              <div key={i}>
                {batch.parallel && (
                  <div
                    style={{
                      fontSize: 11,
                      color: "#1677ff",
                      marginBottom: 4,
                      fontWeight: 500,
                    }}
                  >
                    ⚡ Running {batch.steps.length} tools in parallel…
                  </div>
                )}
                {batch.steps.map((s) =>
                  s.kind === "tool_result" && s.subagent ? (
                    <SubagentRow
                      key={s.key}
                      step={s}
                      sessionId={sessionId}
                    />
                  ) : (
                    <StepRow
                      key={s.key}
                      step={s}
                      sessionId={sessionId}
                      messageId={messageId}
                      allowLazyFetch={allowLazyFetch}
                    />
                  ),
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export default ProcessSteps;
