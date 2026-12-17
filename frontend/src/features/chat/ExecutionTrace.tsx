import { ChevronRight } from "lucide-react";
import { LoadingDots } from "@/components/shared/StateViews";
import type { ExecutionStep, TurnMeta } from "./chatStore";

const RUNNING_LABELS: Record<string, string> = {
  search_knowledge: "正在检索个人资料…",
  read_document: "正在读取资料原文…",
  read_evidence: "正在核对证据原文…",
  list_files: "正在查看成长 Wiki…",
  search_files: "正在搜索成长 Wiki…",
  read_file: "正在读取 Wiki 页面…",
  write_file: "正在写入成长 Wiki…",
  edit_file: "正在更新成长 Wiki…",
  ask_learning: "正在委托 Learning 子 Agent 分析…",
  ask_career: "正在委托 Career 子 Agent 分析…",
  web_search: "正在检索网络资料…",
  tavily_search: "正在检索网络资料…",
};

const WIKI_WRITE = new Set(["write_file", "edit_file"]);
const RETRIEVAL = new Set(["search_knowledge", "read_document", "web_search", "tavily_search"]);

export function toolRunningLabel(name: string): string {
  return RUNNING_LABELS[name] ?? `正在调用工具 ${name}…`;
}

export function isWikiWriteTool(name: string): boolean {
  return WIKI_WRITE.has(name);
}

export function isRetrievalTool(name: string): boolean {
  return RETRIEVAL.has(name);
}

export function retrievalToolCount(steps: ExecutionStep[]): number {
  return steps.filter((step) => step.kind === "tool" && step.name && RETRIEVAL.has(step.name)).length;
}

function summaryLabel(steps: ExecutionStep[]): string | null {
  const toolSteps = steps.filter((step) => step.kind === "tool");
  const agentSteps = steps.filter((step) => step.kind === "agent");
  if (toolSteps.length === 0 && agentSteps.length <= 1) return null;
  const names = new Set(toolSteps.map((step) => step.name ?? ""));
  const anyWiki = [...names].some((name) => WIKI_WRITE.has(name));
  const anyRetrieval = [...names].some((name) => RETRIEVAL.has(name));
  const anyDelegation = [...names].some((name) => name.startsWith("ask_"));
  const failed = toolSteps.some((step) => step.status === "failed");
  let label = "已完成工具调用";
  if (anyWiki) label = "已完成并沉淀到 Wiki";
  else if (anyRetrieval) label = "已完成检索与分析";
  else if (anyDelegation) label = "已完成多 Agent 协作";
  return failed ? `${label}（含失败步骤）` : label;
}

export interface ExecutionTraceProps {
  meta: TurnMeta;
  streaming: boolean;
  hasText?: boolean;
  onOpen: () => void;
}

/**
 * Single-line, low-emphasis execution status. No background, border or card.
 * Ordinary Q&A without tools or delegation shows nothing after completion.
 */
export function ExecutionTrace({
  meta,
  streaming,
  hasText = false,
  onOpen,
}: ExecutionTraceProps) {
  if (streaming) {
    const running = [...meta.steps]
      .reverse()
      .find((step) => step.kind === "tool" && step.status === "running");
    if (meta.steps.length === 0 && hasText) return null;
    let label: string;
    if (running?.name) {
      label = toolRunningLabel(running.name);
    } else if (meta.steps.some((step) => step.kind === "tool")) {
      label = "正在整理检索结果…";
    } else if (meta.steps.length === 0) {
      label = "正在理解问题…";
    } else {
      label = "正在分析相关问题…";
    }
    return (
      <div className="mb-2 flex items-center gap-1.5 text-[12px] leading-5 text-muted-foreground">
        <LoadingDots className="text-primary/70" />
        <span>{label}</span>
      </div>
    );
  }

  if (meta.status === "error") return null;

  const label = summaryLabel(meta.steps);
  if (!label) return null;

  return (
    <button
      type="button"
      onClick={onOpen}
      className="group -ml-0.5 mb-1.5 inline-flex items-center gap-0.5 rounded px-0.5 py-0.5 text-[12px] leading-5 text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/30"
      title="查看执行详情"
    >
      <span>{label}</span>
      <ChevronRight className="h-3.5 w-3.5 opacity-70 transition-transform group-hover:translate-x-0.5" />
    </button>
  );
}
