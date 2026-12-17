import { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import {
  ArrowUpRight,
  BookOpen,
  Bot,
  Brain,
  CheckCircle2,
  CircleDot,
  Clock,
  ExternalLink,
  FileText,
  Globe,
  Info,
  Layers,
  Wrench,
  XCircle,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { EmptyState, LoadingDots } from "@/components/shared/StateViews";
import { USE_MOCKS } from "@/api/config";
import { cn, formatDateTime, formatDuration, formatTokens } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import type { MemoryFileName, ReferenceItem, UsageReceipt } from "@/types/api";
import type { ExecutionStep, TurnMeta } from "./chatStore";
import { citedReferenceCount } from "./chatStore";
import { isRetrievalTool, toolRunningLabel } from "./ExecutionTrace";

const TOOL_NAMES: Record<string, string> = {
  search_knowledge: "检索个人资料",
  read_document: "读取资料原文",
  read_evidence: "核对证据原文",
  list_files: "列出 Wiki / Memory 文件",
  search_files: "搜索 Wiki 文件",
  read_file: "读取 Wiki 页面",
  write_file: "创建 Wiki 页面",
  edit_file: "更新 Wiki 页面",
  ask_learning: "委托 Learning 子 Agent",
  ask_career: "委托 Career 子 Agent",
  web_search: "网络检索",
  tavily_search: "网络检索",
};

function toolDisplayName(name: string): string {
  return TOOL_NAMES[name] ?? name;
}

const ROUTE_LABELS: Record<string, string> = {
  learning: "Learning · 学习辅导",
  career: "Career · 职业发展",
  manager: "Manager · 综合协作",
};

function routeLabel(route?: string) {
  if (!route) return "—";
  return ROUTE_LABELS[route] ?? route;
}

export function RunDetailPanel({ meta, metaKey }: { meta: TurnMeta | null; metaKey: string }) {
  const navigate = useNavigate();
  const detail = useUiStore((state) => (state.detail?.kind === "run" ? state.detail : null));
  const tab = detail?.tab ?? "overview";
  const focusRef = detail?.focusRef;
  const openRunDetail = useUiStore((state) => state.openRunDetail);
  const closeDetail = useUiStore((state) => state.closeDetail);
  const sessionId = detail?.sessionId ?? "";

  if (!meta) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <EmptyState
          icon={<Info className="h-4 w-4" />}
          title={metaKey === "stream" ? "正在执行" : "暂无执行详情"}
          description={
            metaKey === "stream"
              ? "本轮执行完成后会在此展示来源、步骤与沉淀记录。"
              : "旧版本历史消息未记录 Run 关联信息，仅展示正文；新一轮回答会自动恢复执行详情与引用来源。"
          }
        />
      </div>
    );
  }

  const citedCount = citedReferenceCount(meta);
  const wikiCount = meta.wikiUpdates?.length ?? 0;
  const memoryStatus = meta.memoryUpdate?.status;
  const settledCount =
    wikiCount + (memoryStatus === "updated" || memoryStatus === "deleted" ? 1 : 0);

  const tabs: { key: "overview" | "sources" | "settled"; label: string; count?: number }[] = [
    { key: "overview", label: "执行过程" },
    { key: "sources", label: "引用来源", count: citedCount },
    { key: "settled", label: "沉淀记录", count: settledCount },
  ];

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="border-b border-border px-4 pt-3">
        <div className="mb-2.5 flex flex-wrap items-center gap-2">
          <StatusPill status={meta.status} />
          {meta.runId && (
            <span className="font-mono text-[11px] text-muted-foreground" title={`Run ID: ${meta.runId}`}>
              Run {meta.runId.slice(0, 8)}
            </span>
          )}
          {meta.route && (
            <span className="text-[11.5px] text-muted-foreground">{routeLabel(meta.route)}</span>
          )}
        </div>
        <div className="flex gap-4">
          {tabs.map((item) => (
            <button
              key={item.key}
              type="button"
              onClick={() => openRunDetail({ sessionId, metaKey, tab: item.key })}
              className={cn(
                "-mb-px border-b-2 pb-2 text-[12.5px] transition-colors",
                tab === item.key
                  ? "border-primary font-medium text-foreground"
                  : "border-transparent text-muted-foreground hover:text-foreground",
              )}
            >
              {item.label}
              {item.count ? (
                <span className="ml-1 text-[11px] tabular-nums text-muted-foreground">
                  {item.count}
                </span>
              ) : null}
            </button>
          ))}
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4">
        {tab === "overview" && <OverviewTab meta={meta} />}
        {tab === "sources" && <SourcesTab meta={meta} focusRef={focusRef} />}
        {tab === "settled" && (
          <SettledTab
            meta={meta}
            onOpenWiki={(path) => {
              navigate(`/wiki?path=${encodeURIComponent(path)}`);
              closeDetail();
            }}
            onOpenMemory={() => {
              navigate("/memory");
              closeDetail();
            }}
          />
        )}
      </div>
    </div>
  );
}

function StatusPill({ status }: { status: TurnMeta["status"] }) {
  const config = {
    streaming: { label: "生成中", className: "bg-accent text-sage-ink border-transparent" },
    done: { label: "已完成", className: "bg-accent text-sage-ink border-transparent" },
    aborted: { label: "已停止", className: "bg-secondary text-muted-foreground border-border" },
    error: { label: "失败", className: "bg-red-50 text-destructive border-red-200/70" },
  }[status];
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium leading-none",
        config.className,
      )}
    >
      {status === "streaming" && <LoadingDots className="scale-90" />}
      {config.label}
    </span>
  );
}

function InfoRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-[11.5px] text-muted-foreground">{label}</dt>
      <dd className="mt-0.5 break-words text-[13px] leading-snug text-foreground">{value}</dd>
    </div>
  );
}

function SectionTitle({ children, icon }: { children: React.ReactNode; icon?: React.ReactNode }) {
  return (
    <h3 className="mb-2 flex items-center gap-1.5 text-[12px] font-medium text-muted-foreground">
      {icon}
      {children}
    </h3>
  );
}

function OverviewTab({ meta }: { meta: TurnMeta }) {
  const usage = meta.usage;
  const steps = meta.steps;
  const receipts = usage?.receipts ?? [];
  const memoryReadError = usage?.memory?.read?.error;
  const memoryUpdateError =
    usage?.memory?.update && "error" in usage.memory.update
      ? usage.memory.update.error
      : undefined;

  return (
    <div className="space-y-6">
      <section>
        <SectionTitle icon={<Layers className="h-3.5 w-3.5" />}>本轮做了什么</SectionTitle>
        {steps.length === 0 ? (
          <p className="text-[12.5px] leading-relaxed text-muted-foreground">
            {meta.status === "streaming"
              ? "正在处理问题，尚未产生工具调用或 Agent 移交。"
              : "本次回答直接完成，未触发工具调用或 Agent 移交。"}
          </p>
        ) : (
          <ol className="relative space-y-2.5 border-l border-border pl-4">
            {steps.map((step) => (
              <StepRow key={step.id} step={step} />
            ))}
          </ol>
        )}
        {steps.length > 0 && (
          <p className="mt-2.5 text-[11.5px] leading-relaxed text-muted-foreground/85">
            步骤记录来自本次 Run 的真实事件（Agent 移交与工具调用），不包含模型内部思维链。
          </p>
        )}
        {(memoryReadError || memoryUpdateError) && (
          <div className="mt-2.5 space-y-1 text-[11.5px] leading-relaxed text-warning">
            {memoryReadError && <p>Memory 读取失败（{memoryReadError}），不影响本轮已提交回答。</p>}
            {memoryUpdateError && <p>Memory 更新失败（{memoryUpdateError}），已提交回答不受影响。</p>}
          </div>
        )}
      </section>

      <details className="group rounded-lg border border-border/80">
        <summary className="cursor-pointer list-none px-3 py-2.5 text-[12px] font-medium text-muted-foreground transition-colors hover:text-foreground">
          <span className="inline-flex items-center gap-1.5">
            <CircleDot className="h-3.5 w-3.5" />
            技术指标与调用回执
            <span className="text-[11px] font-normal text-muted-foreground/70">（Token、耗时、模型调用）</span>
          </span>
        </summary>
        <div className="space-y-4 border-t border-border/70 px-3 pb-3 pt-3">
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3">
            <InfoRow label="路由" value={routeLabel(meta.route)} />
            <InfoRow label="最终 Agent" value={meta.agent ?? "—"} />
            <InfoRow
              label="总耗时"
              value={
                meta.elapsedMs != null ? (
                  <span className="inline-flex items-center gap-1">
                    <Clock className="h-3 w-3 text-muted-foreground" />
                    {formatDuration(meta.elapsedMs)}
                  </span>
                ) : (
                  "—"
                )
              }
            />
            <InfoRow
              label="模型 / 工具 / 检索"
              value={
                usage ? `${usage.model_calls} / ${usage.tool_calls} / ${usage.search_calls}` : "—"
              }
            />
            <InfoRow
              label="Token 用量"
              value={
                usage
                  ? usage.total_tokens == null
                    ? "未知（模型未返回用量）"
                    : `${formatTokens(usage.total_tokens)}（入 ${formatTokens(usage.input_tokens)} / 出 ${formatTokens(usage.output_tokens)}）`
                  : "—"
              }
            />
            <InfoRow
              label="Memory 读取"
              value={
                meta.memoryReadChars != null ? `${meta.memoryReadChars} 字符快照` : "—"
              }
            />
            <InfoRow
              label="Wiki 自动沉淀"
              value={
                meta.wikiAutoSave == null
                  ? "—"
                  : `${meta.wikiAutoSave ? "开启" : "关闭"}${
                      meta.wikiExplicitSave ? " · 本轮为显式保存请求" : ""
                    }`
              }
            />
            <InfoRow label="状态" value={<StatusPill status={meta.status} />} />
          </dl>

          <section>
            <SectionTitle icon={<CircleDot className="h-3.5 w-3.5" />}>调用回执</SectionTitle>
            {receipts.length === 0 ? (
              <p className="text-[12px] text-muted-foreground">后端未返回调用回执。</p>
            ) : (
              <div className="overflow-hidden rounded-lg border border-border/80">
                <table className="w-full text-left text-[12px]">
                  <thead className="bg-secondary/60 text-[11.5px] text-muted-foreground">
                    <tr>
                      <th className="px-2.5 py-1.5 font-medium">组件</th>
                      <th className="px-2 py-1.5 font-medium">状态</th>
                      <th className="px-2 py-1.5 text-right font-medium">耗时</th>
                      <th className="px-2.5 py-1.5 text-right font-medium">Token</th>
                    </tr>
                  </thead>
                  <tbody>
                    {receipts.map((receipt, index) => (
                      <ReceiptRow key={`${receipt.component}-${receipt.call_id ?? index}`} receipt={receipt} />
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {usage && usage.unknown_model_usage > 0 && (
              <p className="mt-1.5 text-[11px] text-muted-foreground">
                {usage.unknown_model_usage} 次模型调用未返回用量，Token 合计仅代表已知部分。
              </p>
            )}
          </section>
        </div>
      </details>
    </div>
  );
}

function StepRow({ step }: { step: ExecutionStep }) {
  const running = step.status === "running";
  const failed = step.status === "failed";
  const duration =
    step.kind === "tool" && step.endedAt != null
      ? formatDuration(step.endedAt - step.startedAt)
      : null;
  return (
    <li className="relative">
      <span
        className={cn(
          "absolute -left-[23px] top-0.5 flex h-3.5 w-3.5 items-center justify-center rounded-full border bg-card",
          failed ? "border-red-300 text-destructive" : "border-border text-primary",
        )}
      >
        {failed ? (
          <XCircle className="h-2.5 w-2.5" />
        ) : running ? (
          <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary" />
        ) : (
          <CheckCircle2 className="h-2.5 w-2.5" />
        )}
      </span>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          {step.kind === "agent" ? (
            <p className="flex items-center gap-1.5 text-[12.5px] text-foreground">
              <Bot className="h-3.5 w-3.5 text-muted-foreground" />
              {step.previous
                ? `转交：${step.previous} → ${step.agent}`
                : `开始由 ${step.agent} 处理`}
            </p>
          ) : (
            <>
              <p className="flex items-center gap-1.5 text-[12.5px] text-foreground">
                <Wrench className="h-3.5 w-3.5 text-muted-foreground" />
                {running && step.name ? toolRunningLabel(step.name) : null}
                {!running && (
                  <>
                    {toolDisplayName(step.name ?? "")}
                    <span className="font-mono text-[11px] text-muted-foreground">
                      {step.name}
                    </span>
                  </>
                )}
              </p>
              <p className="mt-0.5 text-[11.5px] text-muted-foreground">
                Agent {step.agent}
                {step.callId ? ` · call ${step.callId.slice(0, 10)}` : ""}
                {failed ? " · 调用失败" : ""}
              </p>
            </>
          )}
        </div>
        {duration && (
          <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
            {duration}
          </span>
        )}
      </div>
    </li>
  );
}

function ReceiptRow({ receipt }: { receipt: UsageReceipt }) {
  const isModel = receipt.kind === "model";
  const statusLabel =
    receipt.status === "returned"
      ? "完成"
      : receipt.status === "failed"
        ? "失败"
        : receipt.status === "admitted"
          ? "已准入"
          : "未确认";
  return (
    <tr className="border-t border-border/60">
      <td className="px-2.5 py-1.5">
        <div className="flex items-center gap-1.5">
          <span
            className={cn(
              "inline-flex h-4 w-4 items-center justify-center rounded",
              isModel ? "bg-accent text-sage-ink" : "bg-secondary text-muted-foreground",
            )}
          >
            {isModel ? <Bot className="h-2.5 w-2.5" /> : <Wrench className="h-2.5 w-2.5" />}
          </span>
          <span className="font-mono text-[11.5px] text-foreground">{receipt.component}</span>
        </div>
      </td>
      <td className="px-2 py-1.5 text-[11.5px] text-muted-foreground">{statusLabel}</td>
      <td className="px-2 py-1.5 text-right font-mono text-[11.5px] tabular-nums text-muted-foreground">
        {receipt.ms != null ? formatDuration(receipt.ms) : "—"}
      </td>
      <td className="px-2.5 py-1.5 text-right font-mono text-[11.5px] tabular-nums text-muted-foreground">
        {receipt.total_tokens != null ? formatTokens(receipt.total_tokens) : "—"}
      </td>
    </tr>
  );
}

function ReferenceCard({
  reference,
  index,
  focused,
}: {
  reference: ReferenceItem;
  index?: number;
  focused?: boolean;
}) {
  const navigate = useNavigate();
  const closeDetail = useUiStore((state) => state.closeDetail);
  const ref = useRef<HTMLElement>(null);

  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: "nearest" });
  }, [focused]);

  const cited = reference.cited === true;
  return (
    <article
      ref={ref}
      className={cn(
        "rounded-lg border p-3 transition-shadow",
        focused ? "border-primary/50 ring-2 ring-primary/15" : "border-border/80",
        !cited && "bg-secondary/20",
      )}
    >
      <div className="mb-1.5 flex flex-wrap items-center gap-1.5">
        {index != null && (
          <span className="inline-flex h-4 min-w-4 items-center justify-center rounded bg-secondary px-1 text-[10.5px] font-medium text-muted-foreground">
            {index}
          </span>
        )}
        <Badge variant={reference.kind === "web" ? "secondary" : reference.kind === "personal" ? "success" : "outline"}>
          {reference.kind === "web" ? (
            <>
              <Globe className="h-3 w-3" />
              网络检索
            </>
          ) : reference.kind === "personal" ? (
            <>
              <FileText className="h-3 w-3" />
              个人资料
            </>
          ) : (
            "工具结果"
          )}
        </Badge>
        <Badge variant={cited ? "success" : "outline"}>{cited ? "回答已引用" : "仅检索未引用"}</Badge>
      </div>
      <h4 className="text-[13px] font-medium leading-snug text-foreground">{reference.title}</h4>
      <p className="mt-1.5 line-clamp-4 whitespace-pre-wrap text-[12.5px] leading-relaxed text-muted-foreground">
        {reference.snippet}
      </p>
      {reference.locator && (
        <p className="mt-2 break-all font-mono text-[10.5px] leading-relaxed text-muted-foreground/85">
          {reference.locator}
        </p>
      )}
      <div className="mt-2.5 flex flex-wrap items-center gap-3">
        {reference.document_id && (
          <button
            type="button"
            className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
            onClick={() => {
              navigate(`/documents?doc=${encodeURIComponent(reference.document_id as string)}`);
              closeDetail();
            }}
          >
            <FileText className="h-3 w-3" />
            查看个人资料原文
          </button>
        )}
        {reference.url && (
          <a
            href={reference.url}
            target="_blank"
            rel="noreferrer noopener"
            className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
          >
            <ExternalLink className="h-3 w-3" />
            打开网页来源
          </a>
        )}
      </div>
      {reference.mock && (
        <p className="mt-2 text-[10.5px] text-muted-foreground/80">Mock 演示数据（非真实来源）</p>
      )}
    </article>
  );
}

function SourcesTab({ meta, focusRef }: { meta: TurnMeta; focusRef?: string }) {
  const references = meta.references ?? [];
  const cited = references.filter((item) => item.cited === true);
  const retrievedOnly = references.filter((item) => item.cited !== true);
  const retrievalSteps = meta.steps.filter(
    (step) => step.kind === "tool" && step.name && isRetrievalTool(step.name),
  );

  if (meta.referencesSupported) {
    if (references.length === 0) {
      return (
        <EmptyState
          className="py-10"
          icon={<FileText className="h-4 w-4" />}
          title="本次回答没有引用来源"
          description="本轮未检索到可引用的个人资料或网页证据，因此没有来源记录。"
        />
      );
    }
    return (
      <div className="space-y-4">
        <div>
          <SectionTitle icon={<CheckCircle2 className="h-3.5 w-3.5" />}>
            回答实际引用的来源（{cited.length}）
          </SectionTitle>
          {cited.length === 0 ? (
            <p className="rounded-lg border border-border/80 bg-secondary/25 px-3 py-2.5 text-[12px] leading-relaxed text-muted-foreground">
              本轮检索到 {retrievedOnly.length} 条证据，但回答正文中没有标注有效引用。下方仅列出检索到的证据，不计入引用来源数量。
            </p>
          ) : (
            <div className="space-y-3">
              {cited.map((reference, index) => (
                <ReferenceCard
                  key={reference.id}
                  reference={reference}
                  index={index + 1}
                  focused={focusRef === reference.id}
                />
              ))}
            </div>
          )}
        </div>

        {retrievedOnly.length > 0 && (
          <details open={cited.length === 0} className="group">
            <summary className="mb-2 cursor-pointer list-none text-[12px] font-medium text-muted-foreground transition-colors hover:text-foreground">
              本轮检索获得的证据（未在回答中引用 · {retrievedOnly.length}）
            </summary>
            <div className="space-y-3">
              {retrievedOnly.map((reference) => (
                <ReferenceCard
                  key={reference.id}
                  reference={reference}
                  focused={focusRef === reference.id}
                />
              ))}
            </div>
          </details>
        )}

        <p className="pt-1 text-[11px] leading-relaxed text-muted-foreground/85">
          {USE_MOCKS || references.some((item) => item.mock)
            ? "当前为 Mock 演示数据（VITE_USE_MOCKS=true），仅用于验证引用交互。"
            : "来源由后端保存的本轮证据与回答引用校验生成：只有与回答中真实证据 ID 匹配的记录才计为「回答已引用」，未引用证据单独列出。"}
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex gap-2 rounded-lg border border-amber-200/70 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
        <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <p>暂时无法读取本轮引用来源（接口不可用或执行尚未结束）。以下为记录到的检索工具调用。</p>
      </div>
      {retrievalSteps.length === 0 ? (
        <EmptyState
          className="py-8"
          icon={<FileText className="h-4 w-4" />}
          title="本次没有检索调用"
          description="本次执行未触发个人资料或网络检索。"
        />
      ) : (
        <ol className="space-y-2">
          {retrievalSteps.map((step) => (
            <li key={step.id} className="rounded-lg border border-border/80 p-3">
              <div className="flex items-center justify-between gap-2">
                <p className="flex items-center gap-1.5 text-[13px] font-medium text-foreground">
                  {step.name === "web_search" || step.name === "tavily_search" ? (
                    <Globe className="h-3.5 w-3.5 text-muted-foreground" />
                  ) : (
                    <FileText className="h-3.5 w-3.5 text-muted-foreground" />
                  )}
                  {toolDisplayName(step.name ?? "")}
                </p>
                <Badge variant={step.status === "failed" ? "destructive" : "secondary"}>
                  {step.status === "running" ? "执行中" : step.status === "failed" ? "失败" : "完成"}
                </Badge>
              </div>
              <p className="mt-1 text-[11.5px] text-muted-foreground">
                Agent {step.agent}
                {step.callId ? ` · call ${step.callId}` : ""}
                {step.endedAt != null ? ` · ${formatDuration(step.endedAt - step.startedAt)}` : ""}
              </p>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

const MEMORY_LABELS: Record<MemoryFileName, string> = {
  profile: "用户画像（profile.md）",
  progress: "学习与项目进展（progress.md）",
};

function SettledTab({
  meta,
  onOpenWiki,
  onOpenMemory,
}: {
  meta: TurnMeta;
  onOpenWiki: (path: string) => void;
  onOpenMemory: () => void;
}) {
  const wikiUpdates = meta.wikiUpdates ?? [];
  const memory = meta.memoryUpdate;
  const memoryHasResult = Boolean(memory && (memory.status || memory.error));

  if (wikiUpdates.length === 0 && !memoryHasResult) {
    return (
      <EmptyState
        className="py-10"
        icon={<BookOpen className="h-4 w-4" />}
        title="本次没有沉淀知识"
        description="普通问答不会写入 Wiki 或更新 Memory。只有 Agent 真实写入 Wiki，或系统在提交后更新了 Memory 时，这里才会出现记录。"
      />
    );
  }

  const changedFiles = memory?.changed_files ?? [];
  const memoryChanged = memory?.status === "updated" || memory?.status === "deleted";

  return (
    <div className="space-y-6">
      {wikiUpdates.length > 0 && (
        <section>
          <SectionTitle icon={<BookOpen className="h-3.5 w-3.5" />}>成长 Wiki 更新</SectionTitle>
          <ul className="space-y-2">
            {wikiUpdates.map((item) => (
              <li
                key={item.path}
                className="flex items-start justify-between gap-2 rounded-lg border border-border/80 p-3"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-1.5">
                    <Badge variant={item.action === "created" ? "success" : "secondary"}>
                      {item.action === "created" ? "新建" : "更新"}
                    </Badge>
                    <p className="truncate text-[13px] font-medium text-foreground">{item.title}</p>
                  </div>
                  <p className="mt-1 break-all font-mono text-[11px] text-muted-foreground">
                    wiki/{item.path}
                  </p>
                  {item.updated_at && (
                    <p className="mt-1 text-[11px] text-muted-foreground/80">
                      记录时间 {formatDateTime(item.updated_at)}
                    </p>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => onOpenWiki(item.path)}
                  className="inline-flex shrink-0 items-center gap-1 text-[12px] text-primary hover:underline"
                >
                  打开条目
                  <ArrowUpRight className="h-3 w-3" />
                </button>
              </li>
            ))}
          </ul>
          <p className="mt-2 text-[11px] leading-relaxed text-muted-foreground/85">
            更新由后端在 Wiki 写入成功后直接记录（路径、标题、变更类型、版本与时间），不再依赖前端列表比对；若 Run 后续异常或取消，已写出的文件变更仍会保留记录。
          </p>
        </section>
      )}

      {memoryHasResult && memory && (
        <section>
          <SectionTitle icon={<Brain className="h-3.5 w-3.5" />}>长期 Memory 更新</SectionTitle>
          {memory.error ? (
            <div className="rounded-lg border border-amber-200/70 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
              Memory 更新失败（{memory.error}）。失败只记录原因，不影响已提交的回答。
            </div>
          ) : (
            <>
              <div className="rounded-lg border border-border/80 p-3">
                <p className="text-[13px] font-medium leading-snug text-foreground">
                  {memory.status === "updated"
                    ? changedFiles.length
                      ? `已更新：${changedFiles.map((name) => MEMORY_LABELS[name] ?? name).join("、")}`
                      : "长期记忆已更新"
                    : memory.status === "deleted"
                      ? changedFiles.length
                        ? `已删除相关记忆条目：${changedFiles.map((name) => MEMORY_LABELS[name] ?? name).join("、")}`
                        : "已删除相关记忆条目"
                      : "长期记忆无变化"}
                </p>
                <p className="mt-1.5 text-[11.5px] leading-relaxed text-muted-foreground">
                  {memory.status === "unchanged"
                    ? "系统判断本轮没有值得长期保留的新增或变更，两份记忆文件保持不变。"
                    : memory.status === "deleted"
                      ? "用户要求忘记或删除的信息已从对应记忆文件中移除；历史对话正文不受影响。"
                      : "系统在回答提交后更新了对应记忆文件；业务 Agent 不能直接写入 Memory。"}
                </p>
                <p className="mt-2 text-[11px] text-muted-foreground/75">
                  {memory.ms != null && `维护耗时 ${formatDuration(memory.ms)}`}
                  {memory.deleted_lines ? ` · 删除 ${memory.deleted_lines} 行` : ""}
                  {memory.profile_chars != null ? ` · 画像 ${memory.profile_chars} 字符` : ""}
                  {memory.progress_chars != null ? ` · 进展 ${memory.progress_chars} 字符` : ""}
                </p>
              </div>
              <button
                type="button"
                onClick={onOpenMemory}
                className="mt-2.5 inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
              >
                <Brain className="h-3 w-3" />
                前往「我的记忆」查看
              </button>
            </>
          )}
          <p className="mt-2 text-[11px] leading-relaxed text-muted-foreground/85">
            Memory 由系统在回答提交后使用轻量模型维护 profile.md / progress.md；可在「我的记忆」中查看、编辑或清除。
          </p>
        </section>
      )}

      {memoryChanged === false && !memory?.error && memory?.status === "unchanged" && (
        <p className="text-[11px] leading-relaxed text-muted-foreground/75">
          统计栏只展示 Memory 维护摘要；完整记忆内容可在「我的记忆」中查看。
        </p>
      )}
    </div>
  );
}
