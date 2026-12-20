// =============================================================================
// PH Agent Hub — MessageBubble
// =============================================================================
// Renders user/assistant message; markdown via react-markdown+remark-gfm;
// code blocks via react-syntax-highlighter; includes MessageFeedback;
// process fold via ProcessSteps (Issue #538).
// =============================================================================

import React, { useState, useEffect } from "react";
import { Typography, Space, Tag, Button, Popconfirm, App, Spin, Input } from "antd";
import {
  UserOutlined,
  RobotOutlined,
  EditOutlined,
  DeleteOutlined,
  RedoOutlined,
  FileOutlined,
  CopyOutlined,
  CompressOutlined,
  CheckOutlined,
  CloseOutlined,
} from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { MessageFeedback } from "./MessageFeedback";
import type { MessageData } from "../services/chat";
import { listMessageUploads } from "../services/chat";
import { getToken } from "../../../services/api";
import { buildSteps } from "../utils/buildSteps";
import { formatElapsedClock } from "../utils/formatMetrics";
import { ProcessSteps } from "./ProcessSteps";

const { Text } = Typography;

function textUtilsToString(items: { text?: string }[]): string {
  return items.map((item) => item.text || "").join("\n").trim();
}

function truncateMessagePreview(text: string): string {
  const compact = text.replace(/\s+/g, " ").trim();
  const maxChars = 700;
  if (compact.length <= maxChars) return compact;
  return `${compact.slice(0, maxChars).trimEnd()}…`;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

interface MessageBubbleProps {
  message: MessageData;
  sessionId: string;
  showFeedback?: boolean;
  onEdit?: (messageId: string) => void;
  onDelete?: (messageId: string) => void;
  onRegenerate?: (messageId: string) => void;
  onEditAssistant?: (messageId: string, newContent: string) => Promise<void>;
  hasSubsequentMessages?: boolean;
  disabled?: boolean;
  regenerating?: boolean;
  streaming?: boolean;
  isLatestUserMessage?: boolean;
  isLatestAssistantMessage?: boolean;
  /** Live elapsed duration for the currently streaming assistant message (ms since start). */
  streamingDuration?: number | null;
  /** Guest (widget/demo) sessions cannot authorize user-only endpoints. */
  isGuest?: boolean;
}

// ── Lazy-loaded syntax highlighter ──────────────────────────────────────
// react-syntax-highlighter is ~771 KB. Only load it when a code block with
// a language tag is actually rendered (most messages have no code blocks).
function CodeBlock({ language, children }: { language: string; children: string }) {
  const [Highlighter, setHighlighter] = useState<React.ComponentType<any> | null>(null);
  const [style, setStyle] = useState<any>(null);

  useEffect(() => {
    Promise.all([
      import("react-syntax-highlighter/dist/esm/prism") as Promise<typeof import("react-syntax-highlighter/dist/esm/prism")>,
      import("react-syntax-highlighter/dist/esm/styles/prism") as Promise<typeof import("react-syntax-highlighter/dist/esm/styles/prism")>,
    ]).then(([hl, styleMod]) => {
      setHighlighter(() => (hl as any).default);
      setStyle((styleMod as any).oneDark);
    });
  }, []);

  if (!Highlighter || !style) {
    return (
      <pre
        style={{
          background: "#1e1e1e",
          color: "#d4d4d4",
          padding: 12,
          borderRadius: 6,
          overflow: "auto",
          fontSize: 13,
          fontFamily: "monospace",
        }}
      >
        <code>{children}</code>
      </pre>
    );
  }

  return (
    <Highlighter style={style} language={language} PreTag="div">
      {children}
    </Highlighter>
  );
}

function MessageBubbleInner({
  message,
  sessionId,
  showFeedback = true,
  onEdit,
  onDelete,
  onRegenerate,
  onEditAssistant,
  hasSubsequentMessages,
  disabled,
  regenerating,
  streaming,
  isLatestUserMessage = false,
  isLatestAssistantMessage = false,
  streamingDuration,
  isGuest = false,
}: MessageBubbleProps) {
  const isUser = message.sender === "user";
  const isSystem = message.sender === "system";
  const isAssistant = message.sender === "assistant";

  // Issue #538: build ordered process steps from content
  const turn = isAssistant ? buildSteps(message.content) : null;
  const answerText = turn ? turn.answer : "";

  // For user messages, derive textItems from content directly.
  // For assistant messages, use text steps from the process.
  // Issue #785 — a system message is the conversation summary; its text
  // lives directly on the message, exactly like a user message.
  const textItems = isUser || isSystem
    ? (message.content || []).filter((c: any) => c.type === "text").map((c: any) => ({ text: c.text }))
    : (turn ? turn.process.filter((s) => s.kind === "text").map((s) => ({ text: s.text })) : []);
  const rawText = textUtilsToString(textItems);
  const previewText = truncateMessagePreview(rawText);
  const isLatestVisibleMessage = isUser ? isLatestUserMessage : !isSystem && isLatestAssistantMessage;
  const shouldCollapseText = !isLatestVisibleMessage && rawText.length > 0 && (rawText.length > 700 || rawText.split(/\r?\n/).length > 8);

  // Inline editing state for assistant messages
  const [isEditingAssistant, setIsEditingAssistant] = useState(false);
  const [isExpandedText, setIsExpandedText] = useState(false);
  const [editContent, setEditContent] = useState("");
  const [savingEdit, setSavingEdit] = useState(false);

  // Reset editing state when the message changes (e.g. after Virtuoso remount)
  useEffect(() => {
    if (isEditingAssistant) {
      setIsEditingAssistant(false);
      setEditContent("");
    }
  }, [message.id]);

  useEffect(() => {
    setIsExpandedText(false);
  }, [message.id]);

  const bubbleStyle: React.CSSProperties = {
    padding: "12px 16px",
    borderRadius: 12,
    marginBottom: 8,
    ...(isSystem
      ? {
          maxWidth: "80%",
          background: "#fffbe6",
          border: "1px solid #ffe58f",
          marginLeft: "auto",
          marginRight: "auto",
          textAlign: "center",
        }
      : isUser
      ? {
          maxWidth: "80%",
          background: "#1677ff",
          color: "#fff",
          marginLeft: "auto",
          borderBottomRightRadius: 4,
        }
      : {
          background: "transparent",
          padding: 0,
          borderRadius: 0,
        }),
  };

  const { message: messageApi, modal } = App.useApp();

  // Fetch attached files for user messages
  const { data: attachedFiles } = useQuery({
    queryKey: ["message-uploads", message.id],
    queryFn: () => listMessageUploads(sessionId, message.id),
    enabled: isUser && !isGuest,
    staleTime: Infinity,
  });

  return (
    <div style={{ marginBottom: 16 }} data-testid={`msg-${message.id}`}>
      {/* Sender indicator */}
      <div style={{ display: "flex", justifyContent: isUser ? "flex-end" : "flex-start", marginBottom: 2 }}>
        <Space style={{ marginLeft: isUser ? undefined : 4 }} size={2}>
          {isUser ? (
            <UserOutlined style={{ color: "#1677ff", fontSize: 11 }} />
          ) : isSystem ? (
            <CompressOutlined style={{ color: "#faad14", fontSize: 11 }} />
          ) : (
            <RobotOutlined style={{ color: "#52c41a", fontSize: 11 }} />
          )}
          <Text type="secondary" style={{ fontSize: 11 }}>
            {isUser ? "You" : isSystem ? "Summary" : "Assistant"}
          </Text>
          {message.created_at && (
            <Text type="secondary" style={{ fontSize: 10, color: "#bbb" }}>
              · {new Date(message.created_at).toLocaleString()}
            </Text>
          )}
          {!isUser && (message.model_name || message.model_id) && (
            <Text type="secondary" style={{ fontSize: 10, color: "#bbb" }}>
              · {message.model_name || message.model_id?.slice(0, 8)}
              {message.model_provider && ` (${message.model_provider})`}
            </Text>
          )}
          {/* Live response timer — shown only while streaming and only for the active assistant message. */}
          {streaming && streamingDuration !== null && streamingDuration !== undefined && streamingDuration > 0 && (
            <Text type="secondary" style={{ fontSize: 10, color: "#bbb" }} data-testid="streaming-duration">
              · {formatElapsedClock(streamingDuration)}
            </Text>
          )}
        </Space>
      </div>

      {/* Bubble */}
      <div style={bubbleStyle}>
        {/* Issue #538: process fold — one line per turn with ordered steps */}
        {turn && turn.process.length > 0 && (
          <ProcessSteps
            key={message.id}
            steps={turn.process}
            sessionId={sessionId}
            messageId={message.id}
            allowLazyFetch={!isGuest}
          />
        )}

        {/* Inline edit mode for assistant messages */}
        {isEditingAssistant && !isUser ? (
          <div style={{ maxWidth: 750 }}>
            <Input.TextArea
              value={editContent}
              onChange={(e) => setEditContent(e.target.value)}
              autoSize={{ minRows: 4, maxRows: 20 }}
              style={{ marginBottom: 8 }}
              disabled={savingEdit}
            />
            <Space>
              <Button
                type="primary"
                size="small"
                icon={<CheckOutlined />}
                loading={savingEdit}
                onClick={async () => {
                  if (!onEditAssistant) return;
                  setSavingEdit(true);
                  try {
                    await onEditAssistant(message.id, editContent);
                    setIsEditingAssistant(false);
                  } catch {
                    messageApi.error("Failed to save edit");
                  } finally {
                    setSavingEdit(false);
                  }
                }}
              >
                Save
              </Button>
              <Button
                size="small"
                icon={<CloseOutlined />}
                onClick={() => setIsEditingAssistant(false)}
                disabled={savingEdit}
              >
                Cancel
              </Button>
            </Space>
          </div>
        ) : (
          <>
            {(isAssistant ? answerText.trim().length > 0 : textItems.length > 0) ? (
              <div style={isUser ? undefined : { maxWidth: 750 }}>
                {isUser ? (
                  <Text style={{ color: "#fff", whiteSpace: "pre-wrap" }}>
                    {shouldCollapseText && !isExpandedText ? previewText : textItems.map((item) => item.text || "").join("\n")}
                  </Text>
                ) : isSystem ? (
                  <div className="markdown-body" style={{ fontSize: 13, textAlign: "left" }}>
                    <ReactMarkdown remarkPlugins={[remarkGfm]}>
                      {shouldCollapseText && !isExpandedText
                        ? previewText
                        : textItems.map((item) => item.text || "").join("\n")}
                    </ReactMarkdown>
                  </div>
                ) : (
                  <div className="markdown-body" style={{ fontSize: 14 }}>
                    {shouldCollapseText && !isExpandedText ? (
                      <Text style={{ whiteSpace: "pre-wrap", color: "#333" }}>
                        {previewText}
                      </Text>
                    ) : (
                      <ReactMarkdown
                        remarkPlugins={[remarkGfm]}
                        components={{
                          code({ className, children, ...props }) {
                            const match = /language-(\w+)/.exec(
                              className || "",
                            );
                            const codeStr = String(children).replace(
                              /\n$/,
                              "",
                            );
                            if (match) {
                              return (
                                <CodeBlock language={match[1]}>
                                  {codeStr}
                                </CodeBlock>
                              );
                            }
                            return (
                              <code
                                className={className}
                                {...(props as Record<string, unknown>)}
                              >
                                {children}
                              </code>
                            );
                          },
                        }}
                      >
                        {answerText}
                      </ReactMarkdown>
                    )}
                  </div>
                )}
                {shouldCollapseText && (
                  <div style={{ marginTop: 8 }}>
                    <Button
                      type="link"
                      size="small"
                      onClick={() => setIsExpandedText((v) => !v)}
                      style={{ padding: 0, color: isUser ? "#fff" : undefined }}
                    >
                      {isExpandedText ? "Show less" : "Show more"}
                    </Button>
                  </div>
                )}
              </div>
            ) : null}
          </>
        )}

        {/* Attached files (user messages only) */}
        {isUser && attachedFiles && attachedFiles.length > 0 && (
          <div style={{ marginTop: 8, display: "flex", flexWrap: "wrap", gap: 4 }}>
            {attachedFiles.map((f) => (
              <Tag
                key={f.file_id}
                icon={<FileOutlined />}
                color="default"
                style={{ cursor: "pointer", margin: 0 }}
                onClick={async (e) => {
                  e.stopPropagation();
                  try {
                    const BASE_URL = import.meta.env.VITE_API_URL || "/api";
                    const token = getToken();
                    const res = await fetch(
                      `${BASE_URL}/chat/session/${sessionId}/upload/${f.file_id}/download`,
                      {
                        headers: token
                          ? { Authorization: `Bearer ${token}` }
                          : {},
                      },
                    );
                    if (!res.ok) return;
                    const blob = await res.blob();
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement("a");
                    a.href = url;
                    a.download = f.original_filename;
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                    URL.revokeObjectURL(url);
                  } catch {
                    // Silently fail
                  }
                }}
              >
                {f.original_filename}
              </Tag>
            ))}
          </div>
        )}
      </div>

      {/* Actions row (assistant messages only) */}
      {!isUser && (
        <Space
          style={{ marginLeft: 4, marginTop: 2 }}
          size="small"
        >
          {showFeedback && (
            <MessageFeedback
              sessionId={sessionId}
              messageId={message.id}
            />
          )}
          <Button
            type="text"
            size="small"
            icon={<CopyOutlined />}
            onClick={() => {
              const text = answerText;
              navigator.clipboard.writeText(text).then(() => {
                messageApi.success("Copied to clipboard");
              }).catch(() => {
                messageApi.error("Failed to copy");
              });
            }}
            disabled={disabled}
          />
          {onEditAssistant && (
            <Button
              type="text"
              size="small"
              icon={<EditOutlined />}
              onClick={() => {
                const text = answerText;
                if (hasSubsequentMessages) {
                  modal.confirm({
                    title: "Edit this response?",
                    content:
                      "Editing this response will remove the messages that follow it. Continue?",
                    onOk: () => {
                      try {
                        setEditContent(text);
                        setIsEditingAssistant(true);
                      } catch (err) {
                        console.error("Failed to enter edit mode:", err);
                      }
                    },
                    onCancel: () => {
                      // Modal dismissed — no state changes needed
                    },
                  });
                } else {
                  setEditContent(text);
                  setIsEditingAssistant(true);
                }
              }}
              disabled={disabled || isEditingAssistant}
            />
          )}
          {onRegenerate && (
            <Button
              type="text"
              size="small"
              icon={regenerating ? <Spin size="small" /> : <RedoOutlined />}
              onClick={() => onRegenerate(message.id)}
              disabled={disabled || regenerating}
            />
          )}
          {onDelete && (
            <Popconfirm
              title={hasSubsequentMessages ? "Delete this message and all that follow?" : "Delete this message?"}
              description={hasSubsequentMessages ? "This will also remove all messages after this one." : undefined}
              onConfirm={() => onDelete(message.id)}
            >
              <Button
                type="text"
                size="small"
                icon={<DeleteOutlined />}
                danger
                disabled={disabled}
              />
            </Popconfirm>
          )}
        </Space>
      )}

      {/* Actions row (user messages only) */}
      {isUser && (
        <div style={{ display: "flex", justifyContent: "flex-end", marginTop: 2 }}>
        <Space size="small">
          <Button
            type="text"
            size="small"
            icon={<CopyOutlined />}
            onClick={() => {
              const text = textItems.map((t) => t.text || "").join("\n");
              navigator.clipboard.writeText(text).then(() => {
                messageApi.success("Copied to clipboard");
              }).catch(() => {
                messageApi.error("Failed to copy");
              });
            }}
            disabled={disabled}
          />
          {onEdit && (
            <Button
              type="text"
              size="small"
              icon={<EditOutlined />}
              onClick={() => onEdit(message.id)}
              disabled={disabled}
            />
          )}
          {onDelete && (
            <Popconfirm
              title="Delete this message?"
              onConfirm={() => onDelete(message.id)}
            >
              <Button
                type="text"
                size="small"
                icon={<DeleteOutlined />}
                danger
                disabled={disabled}
              />
            </Popconfirm>
          )}
        </Space>
        </div>
      )}
    </div>
  );
}

export const MessageBubble = React.memo(MessageBubbleInner, (prev, next) =>
  prev.message.id === next.message.id &&
  prev.message.content === next.message.content &&
  prev.message.model_name === next.message.model_name &&
  prev.streaming === next.streaming &&
  prev.streamingDuration === next.streamingDuration &&
  prev.isLatestUserMessage === next.isLatestUserMessage &&
  prev.isLatestAssistantMessage === next.isLatestAssistantMessage &&
  prev.showFeedback === next.showFeedback &&
  prev.regenerating === next.regenerating &&
  prev.disabled === next.disabled &&
  prev.onEdit === next.onEdit &&
  prev.onDelete === next.onDelete &&
  prev.onRegenerate === next.onRegenerate &&
  prev.onEditAssistant === next.onEditAssistant &&
  prev.hasSubsequentMessages === next.hasSubsequentMessages &&
  prev.sessionId === next.sessionId &&
  prev.isGuest === next.isGuest
);

export default MessageBubble;
