import { useCallback, useEffect, useRef, useState } from "react";
import { BookOpen, Check, Copy, Quote, RotateCcw, Sparkles } from "lucide-react";
import { copyText } from "@/lib/utils";
import type { RunDetailTab } from "@/stores/uiStore";
import type { TurnMeta } from "./chatStore";
import { retrievalToolCount } from "./ExecutionTrace";

export interface AnswerActionsProps {
  content: string;
  meta: TurnMeta;
  onRegenerate?: () => void;
  onOpenDetail: (tab: RunDetailTab) => void;
  canRegenerate?: boolean;
}

const actionClass =
  "inline-flex h-7 items-center gap-1.5 rounded-md px-1.5 text-[12px] text-muted-foreground transition-colors hover:bg-secondary/70 hover:text-foreground disabled:pointer-events-none disabled:opacity-45 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30";

export function AnswerActions({
  content,
  meta,
  onRegenerate,
  onOpenDetail,
  canRegenerate = true,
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

  const referenceCount =
    meta.referencesSupported && meta.references
      ? meta.references.length
      : retrievalToolCount(meta.steps);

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
    settledLabel =
      memoryStatus === "deleted" && meta.memoryUpdate?.deleted_lines
        ? `记忆已更新（删除 ${meta.memoryUpdate.deleted_lines} 行）`
        : "记忆已更新";
  }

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
          title="基于同一条用户消息重新生成回答"
        >
          <RotateCcw className="h-3.5 w-3.5" />
          <span>重新生成</span>
        </button>
      )}
      {referenceCount > 0 && (
        <button
          type="button"
          className={actionClass}
          onClick={() => onOpenDetail("sources")}
          title="查看引用来源"
        >
          <Quote className="h-3.5 w-3.5" />
          <span>来源 {referenceCount}</span>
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
