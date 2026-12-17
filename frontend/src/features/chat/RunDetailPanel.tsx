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
import { cn, formatDuration, formatTokens } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import type { UsageReceipt } from "@/types/api";
import type { ExecutionStep, TurnMeta } from "./chatStore";
import { isRetrievalTool, retrievalToolCount, toolRunningLabel } from "./ExecutionTrace";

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

const ROUTE_LABELS: Record<string, string> = {
  learning: "Learning · 学习辅导",
  career: "Career · 职业发展",
  manager: "Manager · 综合协作",
};

export function toolDisplayName(name: string): string {
  return TOOL_NAMES[name] ?? name;
}

function routeLabel(route?: string) {
  if (!route) return "—";
  return ROUTE_LABELS[route] ?? route;
}

export function RunDetailPanel({ meta, metaKey }: { meta: TurnMeta | null; metaKey: string }) {
  const navigate = useNavigate();
  const tab = useUiStore((state) =>
    state.detail?.kind === "run" ? state.detail.tab : "overview",
  );
  const openRunDetail = useUiStore((state) => state.openRunDetail);
  const closeDetail = useUiStore((state) => state.closeDetail);
  const sessionId = useUiStore((state) =>
    state.detail?.kind === "run" ? state.detail.sessionId : "",
  );

  if (!meta) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <EmptyState
          icon={<Info className="h-4 w-4" />}
          title="暂无执行详情"
          description="执行与来源信息仅在本次页面会话中保留；刷新页面后历史消息只包含最终问答正文。"
        />
      </div>
    );
  }

  const references = meta.references ?? [];
  const referenceCount = meta.referencesSupported
    ? references.length
    : retrievalToolCount(meta.steps);
  const wikiCount = meta.wikiUpdates?.length ?? 0;
  const settledCount = wikiCount + (meta.memoryUpdate && meta.memoryUpdate.status ? 1 : 0);

  const tabs: { key: "overview" | "sources" | "settled"; label: string; count?: number }[] = [
    { key: "overview", label: "执行过程" },
    { key: "sources", label: "引用来源", count: referenceCount },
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
        {tab === "sources" && <SourcesTab meta={meta} />}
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

  return (
    <div className="space-y-6">
      <section>
        <SectionTitle>执行概览</SectionTitle>
        <dl className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-lg border border-border/80 p-3">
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
              usage
                ? `${usage.model_calls} / ${usage.tool_calls} / ${usage.search_calls}`
                : "—"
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
              meta.memoryReadChars != null
                ? `${meta.memoryReadChars} 字符快照`
                : usage?.memory?.read?.error
                  ? `读取失败（${usage.memory.read.error}）`
                  : "—"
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
        {usage?.memory?.read?.error && (
          <p className="mt-2 text-[11.5px] leading-relaxed text-warning">
            Memory 读取失败只记录原因，不影响本轮回答。
          </p>
        )}
        {usage?.memory?.update && "error" in usage.memory.update && usage.memory.update.error && (
          <p className="mt-2 text-[11.5px] leading-relaxed text-warning">
            Memory 更新失败（{usage.memory.update.error}），已提交回答不受影响。
          </p>
        )}
      </section>

      <section>
        <SectionTitle icon={<Layers className="h-3.5 w-3.5" />}>执行步骤</SectionTitle>
        {steps.length === 0 ? (
          <p className="text-[12.5px] text-muted-foreground">本次回答未记录 Agent 移交或工具调用。</p>
        ) : (
          <ol className="relative space-y-2.5 border-l border-border pl-4">
            {steps.map((step) => (
              <StepRow key={step.id} step={step} />
            ))}
          </ol>
        )}
        <p className="mt-2.5 text-[11.5px] leading-relaxed text-muted-foreground/85">
          步骤来自本次 POST /chat 的真实 SSE 事件（agent / tool），耗时按客户端收到事件的时间差计算；不包含模型内部思维链。
        </p>
      </section>

      <section>
        <SectionTitle icon={<CircleDot className="h-3.5 w-3.5" />}>调用回执</SectionTitle>
        {receipts.length === 0 ? (
          <p className="text-[12.5px] text-muted-foreground">后端未返回调用回执。</p>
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
            <>
              <p className="flex items-center gap-1.5 text-[12.5px] text-foreground">
                <Bot className="h-3.5 w-3.5 text-muted-foreground" />
                {step.previous
                  ? `Handoff：${step.previous} → ${step.agent}`
                  : `启动 Agent：${step.agent}`}
              </p>
            </>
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

function SourcesTab({ meta }: { meta: TurnMeta }) {
  const navigate = useNavigate();
  const closeDetail = useUiStore((state) => state.closeDetail);
  const references = meta.references ?? [];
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
          description="只有实际触发资料或网络检索并返回来源时，回答底部才会展示来源入口。"
        />
      );
    }
    return (
      <div className="space-y-3">
        {references.map((ref, index) => (
          <article key={ref.id} className="rounded-lg border border-border/80 p-3">
            <div className="mb-1.5 flex items-center gap-1.5">
              <span className="inline-flex h-4 min-w-4 items-center justify-center rounded bg-secondary px-1 text-[10.5px] font-medium text-muted-foreground">
                {index + 1}
              </span>
              <Badge variant={ref.kind === "web" ? "secondary" : ref.kind === "personal" ? "success" : "outline"}>
                {ref.kind === "web" ? (
                  <>
                    <Globe className="h-3 w-3" />
                    网络检索
                  </>
                ) : ref.kind === "personal" ? (
                  <>
                    <FileText className="h-3 w-3" />
                    个人资料
                  </>
                ) : (
                  "工具"
                )}
              </Badge>
              {ref.score != null && (
                <span className="ml-auto font-mono text-[10.5px] text-muted-foreground">
                  score {ref.score.toFixed(2)}
                </span>
              )}
            </div>
            <h4 className="text-[13px] font-medium leading-snug text-foreground">{ref.title}</h4>
            <p className="mt-1.5 line-clamp-4 text-[12.5px] leading-relaxed text-muted-foreground">
              {ref.snippet}
            </p>
            {ref.locator && (
              <p className="mt-2 break-all font-mono text-[10.5px] leading-relaxed text-muted-foreground/85">
                {ref.locator}
              </p>
            )}
            <div className="mt-2.5 flex items-center gap-3">
              {ref.document_id && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
                  onClick={() => {
                    navigate(`/documents?doc=${encodeURIComponent(ref.document_id as string)}`);
                    closeDetail();
                  }}
                >
                  <FileText className="h-3 w-3" />
                  查看个人资料原文
                </button>
              )}
              {ref.url && (
                <a
                  href={ref.url}
                  target="_blank"
                  rel="noreferrer noopener"
                  className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
                >
                  <ExternalLink className="h-3 w-3" />
                  打开网页来源
                </a>
              )}
            </div>
          </article>
        ))}
        <p className="pt-1 text-[11px] leading-relaxed text-muted-foreground/85">
          来源为开发环境 Mock 演示数据（VITE_USE_MOCKS=true），用于验证引用详情栏交互；真实后端的引用详情接口仍待 Phase 03 完成后联调。
        </p>
      </div>
    );
  }

  if (retrievalSteps.length === 0) {
    return (
      <EmptyState
        className="py-10"
        icon={<FileText className="h-4 w-4" />}
        title="本次回答没有引用来源"
        description="本次执行未触发个人资料或网络检索调用。"
      />
    );
  }

  return (
    <div className="space-y-3">
      <div className="flex gap-2 rounded-lg border border-amber-200/70 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
        <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <p>
          当前 SSE 的 tool 事件仅包含工具名、Agent、状态与 call_id，尚未下发引用标题、摘录、原文定位和证据分页接口；以下为本次回答的真实检索调用记录，来源详情待后端暴露接口后补充。
        </p>
      </div>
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
      <p className="text-[11.5px] leading-relaxed text-muted-foreground/85">
        证据原文已由后端保存在 PostgreSQL（por_app.growth_evidence），当前未提供按 Run 查询证据的 HTTP 接口。
      </p>
    </div>
  );
}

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
        description="普通问答不会写入 Wiki 或更新 Memory。只有 Agent 真实调用 Wiki 写入工具，或系统在提交后更新了 Memory 时，这里才会出现记录。"
      />
    );
  }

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
            更新来源于本次真实工具调用（write_file / edit_file）与 Run 前后 Wiki 页面列表比对，时间与来源由后端程序写入 Front Matter。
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
              <dl className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-lg border border-border/80 p-3">
                <InfoRow
                  label="更新结果"
                  value={
                    memory.status === "updated"
                      ? "已更新"
                      : memory.status === "deleted"
                        ? `已删除相关条目${memory.deleted_lines ? `（${memory.deleted_lines} 行）` : ""}`
                        : "无变化（unchanged）"
                  }
                />
                <InfoRow label="维护耗时" value={memory.ms != null ? formatDuration(memory.ms) : "—"} />
                <InfoRow
                  label="用户画像字符"
                  value={memory.profile_chars != null ? `${memory.profile_chars}` : "—"}
                />
                <InfoRow
                  label="学习与进展字符"
                  value={memory.progress_chars != null ? `${memory.progress_chars}` : "—"}
                />
                <InfoRow label="辅助模型调用" value={memory.calls != null ? `${memory.calls} 次` : "—"} />
                <InfoRow
                  label="Memory 读取"
                  value={meta.memoryReadChars != null ? `${meta.memoryReadChars} 字符` : "—"}
                />
              </dl>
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
            Memory 由系统在回答提交后使用 qwen-flash 维护 profile.md / progress.md；业务 Agent 不能写入 Memory。
          </p>
        </section>
      )}
    </div>
  );
}
