import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ArrowDown, RotateCcw } from "lucide-react";
import type { ChatMessage } from "@/types/api";
import { MarkdownContent } from "@/components/shared/MarkdownContent";
import { Button } from "@/components/ui/button";
import { ErrorState, LoadingDots, PageLoading } from "@/components/shared/StateViews";
import { cn } from "@/lib/utils";
import type { RunDetailTab } from "@/stores/uiStore";
import { AnswerActions } from "./AnswerActions";
import { ExecutionTrace } from "./ExecutionTrace";
import type { LocalTurn, StreamState, TurnMeta } from "./chatStore";

export interface MessageListProps {
  sessionId: string;
  messages: ChatMessage[];
  historyLoading: boolean;
  historyError: string | null;
  onRetryHistory: () => void;
  stream: StreamState | undefined;
  localTurns: LocalTurn[];
  metaMap: Record<string, TurnMeta>;
  onRegenerate: (userMessage: string) => void;
  onOpenDetail: (metaKey: string, tab: RunDetailTab) => void;
  regenerateDisabled?: boolean;
}

function UserBubble({ content }: { content: string }) {
  return (
    <div className="flex justify-end">
      <div className="max-w-[84%] whitespace-pre-wrap break-words rounded-2xl rounded-br-md bg-secondary px-3.5 py-2 text-[14.5px] leading-relaxed text-foreground">
        {content}
      </div>
    </div>
  );
}

function findPrecedingUser(messages: ChatMessage[], assistantIndex: number): string {
  for (let i = assistantIndex - 1; i >= 0; i--) {
    if (messages[i].role === "user") return messages[i].content;
  }
  return "";
}

export function MessageList({
  sessionId,
  messages,
  historyLoading,
  historyError,
  onRetryHistory,
  stream,
  localTurns,
  metaMap,
  onRegenerate,
  onOpenDetail,
  regenerateDisabled = false,
}: MessageListProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const pinnedRef = useRef(true);
  const [showJump, setShowJump] = useState(false);

  const streamingText = stream?.assistantText ?? "";
  const streamStepCount = stream?.meta.steps.length ?? 0;
  const lastMessage = messages[messages.length - 1];
  const lastContentLength = lastMessage?.content.length ?? 0;

  const scrollToBottom = (smooth = false) => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  };

  useLayoutEffect(() => {
    pinnedRef.current = true;
    setShowJump(false);
    scrollToBottom(false);
  }, [sessionId]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (pinnedRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [messages.length, lastContentLength, streamingText, streamStepCount, localTurns.length, historyLoading]);

  useEffect(() => {
    if (!pinnedRef.current && (streamingText || stream)) {
      setShowJump(true);
    }
  }, [streamingText, stream]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    const pinned = distance < 96;
    pinnedRef.current = pinned;
    if (pinned) setShowJump(false);
  };

  if (historyLoading && messages.length === 0 && !stream) {
    return <PageLoading label="正在加载历史消息…" />;
  }

  if (historyError) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <ErrorState message={historyError} onRetry={onRetryHistory} />
      </div>
    );
  }

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="h-full overflow-y-auto overscroll-contain"
      >
        <div className="mx-auto w-full max-w-[788px] px-5 pb-8 pt-6 sm:px-8">
          {messages.map((message, index) => {
            if (message.role === "user") {
              return (
                <div key={`u-${index}`} className="mb-5">
                  <UserBubble content={message.content} />
                </div>
              );
            }
            const metaKey = `h${index}`;
            const meta = metaMap[metaKey];
            const precedingUser = findPrecedingUser(messages, index);
            return (
              <div key={`a-${index}`} className="mb-7 animate-fade-in">
                <MarkdownContent content={message.content} />
                {meta && (
                  <ExecutionTrace
                    meta={meta}
                    streaming={false}
                    onOpen={() => onOpenDetail(metaKey, "overview")}
                  />
                )}
                {meta && (
                  <AnswerActions
                    content={message.content}
                    meta={meta}
                    onRegenerate={precedingUser ? () => onRegenerate(precedingUser) : undefined}
                    onOpenDetail={(tab) => onOpenDetail(metaKey, tab)}
                    canRegenerate={!regenerateDisabled}
                  />
                )}
                {!meta && (
                  <AnswerActions
                    content={message.content}
                    meta={{ steps: [], status: "done" }}
                    onRegenerate={precedingUser ? () => onRegenerate(precedingUser) : undefined}
                    onOpenDetail={(tab) => onOpenDetail(metaKey, tab)}
                    canRegenerate={!regenerateDisabled}
                  />
                )}
              </div>
            );
          })}

          {localTurns.map((turn) => (
            <div key={turn.id} className="mb-7">
              <div className="mb-5">
                <UserBubble content={turn.userMessage} />
              </div>
              <div className="animate-fade-in">
                {turn.status === "aborted" && (
                  <>
                    {turn.content ? (
                      <MarkdownContent content={turn.content} />
                    ) : (
                      <p className="text-[14px] text-muted-foreground">已停止生成，未产生回答内容。</p>
                    )}
                    <p className="mt-2 text-[12px] text-muted-foreground">
                      已停止生成 · 本次回答未写入会话历史
                    </p>
                  </>
                )}
                {turn.status === "error" && (
                  <div className="rounded-lg border border-red-200/70 bg-red-50/50 px-3.5 py-3">
                    <p className="text-[13.5px] font-medium text-destructive">回答生成失败</p>
                    <p className="mt-1 text-[13px] leading-relaxed text-destructive/90">
                      {turn.error || "Agent 执行失败，请稍后重试。"}
                    </p>
                    <Button
                      variant="outline"
                      size="xs"
                      className="mt-2.5 bg-card"
                      onClick={() => onRegenerate(turn.userMessage)}
                      disabled={regenerateDisabled}
                    >
                      <RotateCcw className="h-3 w-3" />
                      重新生成
                    </Button>
                  </div>
                )}
                <AnswerActions
                  content={turn.content}
                  meta={turn.meta}
                  onRegenerate={() => onRegenerate(turn.userMessage)}
                  onOpenDetail={(tab) => onOpenDetail(turn.id, tab)}
                  canRegenerate={!regenerateDisabled}
                />
              </div>
            </div>
          ))}

          {stream && (
            <div className="mb-4">
              <div className="mb-5">
                <UserBubble content={stream.userMessage} />
              </div>
              <div className="animate-fade-in">
                <ExecutionTrace
                  meta={stream.meta}
                  streaming
                  onOpen={() => onOpenDetail("stream", "overview")}
                />
                {stream.assistantText ? (
                  <MarkdownContent content={stream.assistantText} streaming />
                ) : (
                  <div className="flex items-center gap-2 py-1 text-[13px] text-muted-foreground/80">
                    <LoadingDots />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
      </div>

      {showJump && (
        <div className="pointer-events-none absolute inset-x-0 bottom-3 flex justify-center">
          <button
            type="button"
            onClick={() => {
              pinnedRef.current = true;
              setShowJump(false);
              scrollToBottom(true);
            }}
            className={cn(
              "pointer-events-auto inline-flex items-center gap-1.5 rounded-full border border-border bg-card px-3 py-1.5 text-[12px] text-muted-foreground shadow-sm transition-colors hover:text-foreground",
            )}
          >
            <ArrowDown className="h-3.5 w-3.5" />
            回到底部
          </button>
        </div>
      )}
    </div>
  );
}
