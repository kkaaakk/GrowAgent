import { useCallback, useEffect, useRef, useState } from "react";
import { BookOpen, Check, Copy, Quote, RotateCcw, Sparkles } from "lucide-react";
import { copyText } from "@/lib/utils";
import type { RunDetailTab } from "@/stores/uiStore";
import type { TurnMeta } from "./chatStore";
import { citedReferenceCount } from "./chatStore";

export interface AnswerActionsProps {
  content: string;
  meta: TurnMeta;
  onRegenerate?: () => void;
  onOpenDetail: (tab: RunDetailTab) => void;
  canRegenerate?: boolean;
  /** "again" asks the question again as a new turn; "retry" retries a failed/aborted turn. */
  actionKind?: "again" | "retry";
}

const actionClass =
  "inline-flex h-7 items-center gap-1.5 rounded-md px-1.5 text-[12px] text-muted-foreground transition-colors hover:bg-secondary/70 hover:text-foreground disabled:pointer-events-none disabled:opacity-45 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30";

export function AnswerActions({
  content,
  meta,
  onRegenerate,
  onOpenDetail,
  canRegenerate = true,
  actionKind = "again",
}: AnswerActionsProps) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (timer.current) window.clearTimeout(timer.current);
    },
    [],
  );

  const onCopy = useCallback(async () => {
    if (!content) return;
    const ok = await copyText(content);
    if (!ok) return;
    setCopied(true);
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), 1600);
  }, [content]);

  const citedCount = citedReferenceCount(meta);
  const wikiUpdates = meta.wikiUpdates ?? [];
  const memoryStatus = meta.memoryUpdate?.status;
  const memoryChanged = memoryStatus === "updated" || memoryStatus === "deleted";
  const settledTotal = wikiUpdates.length + (memoryChanged ? 1 : 0);

  let settledLabel = "";
  if (settledTotal > 1) {
    settledLabel = `已沉淀 ${settledTotal} 项`;
  } else if (wikiUpdates.length === 1) {
    settledLabel = "Wiki 已更新";
  } else if (memoryChanged) {
    settledLabel = "记忆已更新";
  }

  const actionLabel = actionKind === "retry" ? "重试" : "再次提问";
  const actionTitle =
    actionKind === "retry"
      ? "重新发送这条问题并生成新的回答"
      : "把这条问题作为新消息再次发送（不会替换当前回答）";

  return (
    <div className="-ml-1.5 mt-2 flex flex-wrap items-center gap-0.5">
      {content && (
        <button type="button" className={actionClass} onClick={() => void onCopy()} title="复制回答">
          {copied ? <Check className="h-3.5 w-3.5 text-primary" /> : <Copy className="h-3.5 w-3.5" />}
          <span>{copied ? "已复制" : "复制"}</span>
        </button>
      )}
      {onRegenerate && (
        <button
          type="button"
          className={actionClass}
          onClick={onRegenerate}
          disabled={!canRegenerate}
          title={actionTitle}
        >
          <RotateCcw className="h-3.5 w-3.5" />
          <span>{actionLabel}</span>
        </button>
      )}
      {citedCount > 0 && (
        <button
          type="button"
          className={actionClass}
          onClick={() => onOpenDetail("sources")}
          title="查看回答实际引用的来源"
        >
          <Quote className="h-3.5 w-3.5" />
          <span>来源 {citedCount}</span>
        </button>
      )}
      {settledTotal > 0 && (
        <button
          type="button"
          className={actionClass}
          onClick={() => onOpenDetail("settled")}
          title="查看 Wiki / Memory 更新详情"
        >
          {wikiUpdates.length > 0 ? (
            <BookOpen className="h-3.5 w-3.5" />
          ) : (
            <Sparkles className="h-3.5 w-3.5" />
          )}
          <span>{settledLabel}</span>
        </button>
      )}
    </div>
  );
}
