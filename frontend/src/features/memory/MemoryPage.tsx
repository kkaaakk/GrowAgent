import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Brain,
  Check,
  DatabaseZap,
  FileText,
  Pencil,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  UserRound,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/primitives";
import { ConfirmDialog, EmptyState, ErrorState, PageHeader, PageLoading, Spinner } from "@/components/shared/StateViews";
import { MarkdownContent } from "@/components/shared/MarkdownContent";
import { ApiError, errorMessage } from "@/lib/errors";
import { cn, formatDateTime } from "@/lib/utils";
import type { MemoryFile, MemoryFileName } from "@/types/api";
import {
  MEMORY_API_AVAILABLE,
  MEMORY_ENDPOINT_PROPOSAL,
  clearMemoryFile,
  listMemoryFiles,
  saveMemoryFile,
} from "./api";

const CHAR_LIMITS: Record<MemoryFileName, number> = { profile: 6000, progress: 8000 };

const FILE_DOC: Record<MemoryFileName, { description: string; icon: typeof UserRound }> = {
  profile: {
    description: "稳定背景、明确说出的长期目标、稳定偏好与知识基础",
    icon: UserRound,
  },
  progress: {
    description: "当前学习与项目进度、近期计划与待解决问题",
    icon: FileText,
  },
};

export function MemoryPage() {
  if (!MEMORY_API_AVAILABLE) return <MemoryUnavailable />;
  return <MemoryWorkspace />;
}

/* --------------------------- Live mode: pending API --------------------------- */

function MemoryUnavailable() {
  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto">
      <div className="mx-auto w-full max-w-[880px] px-5 py-6 sm:px-8">
        <PageHeader
          title="我的记忆"
          description="GrowAgent 在长期交互中维护的两份 Markdown 记忆文件，用于跨会话了解你的背景、目标与进展。"
          actions={<Badge variant="warning">接口待联调</Badge>}
        />

        <div className="mt-5 rounded-xl border border-amber-200/70 bg-amber-50/50 px-4 py-3.5">
          <div className="flex items-start gap-2.5">
            <DatabaseZap className="mt-0.5 h-4 w-4 shrink-0 text-amber-800" />
            <div className="min-w-0 text-[12.5px] leading-relaxed text-amber-950">
              <p className="font-medium">后端尚未提供 Memory 管理接口，真实模式下暂不能查看、编辑或清除记忆</p>
              <p className="mt-1 text-amber-900/85">
                当前后端（Phase 02 文件式 Memory）只在服务端工作空间维护{" "}
                <span className="font-mono text-[11.5px]">memory/profile.md</span> 与{" "}
                <span className="font-mono text-[11.5px]">memory/progress.md</span>
                ，由系统在回答提交后调用 qwen-flash 自动更新，业务 Agent 不能写入；但{" "}
                <span className="font-mono text-[11.5px]">src/por/api.py</span>{" "}
                中没有暴露任何读取或管理这两个文件的 HTTP 路由。前端不会直接访问服务端文件系统，也不会伪造保存成功。
              </p>
              <p className="mt-1 text-amber-900/85">
                每一次真实对话后，回答底部的「记忆已更新」提示与执行详情中的 Memory 统计仍来自真实的{" "}
                <span className="font-mono text-[11.5px]">done.usage.memory.update</span>
                （只在 System 确实修改了记忆文件时展示）。
              </p>
            </div>
          </div>
        </div>

        <div className="mt-4 grid gap-3 sm:grid-cols-2">
          {(["profile", "progress"] as MemoryFileName[]).map((name) => {
            const doc = FILE_DOC[name];
            const Icon = doc.icon;
            return (
              <div key={name} className="rounded-lg border border-border bg-card p-4">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="flex h-7 w-7 items-center justify-center rounded-md bg-secondary text-muted-foreground">
                      <Icon className="h-3.5 w-3.5" />
                    </span>
                    <div>
                      <p className="text-[13px] font-medium text-foreground">
                        {name === "profile" ? "用户画像" : "学习与项目进展"}
                      </p>
                      <p className="font-mono text-[11px] text-muted-foreground">
                        memory/{name}.md
                      </p>
                    </div>
                  </div>
                  <Badge variant="outline">仅系统维护</Badge>
                </div>
                <p className="mt-2.5 text-[12px] leading-relaxed text-muted-foreground">
                  {doc.description}
                </p>
              </div>
            );
          })}
        </div>

        <div className="mt-5 rounded-lg border border-border/80 bg-card p-4">
          <h2 className="text-[13px] font-medium text-foreground">前端适配层预留的接口契约（待后端实现）</h2>
          <p className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
            联调接入只需后端按以下契约提供路由，前端无需改动页面结构即可从「待联调」切换为可用状态；也可直接使用开发环境 Mock 预览完整交互（VITE_USE_MOCKS=true，页面会明确标注演示数据）。
          </p>
          <ul className="mt-2.5 space-y-1.5">
            {MEMORY_ENDPOINT_PROPOSAL.map((item) => (
              <li key={item} className="flex items-start gap-2 font-mono text-[11.5px] leading-relaxed text-foreground/85">
                <span className="mt-[7px] h-1 w-1 shrink-0 rounded-full bg-muted-foreground/60" />
                <span className="break-all">{item}</span>
              </li>
            ))}
          </ul>
          <p className="mt-2.5 text-[11.5px] leading-relaxed text-muted-foreground/85">
            设计要点：返回值沿用后端 workspace 读取结构的 <span className="font-mono">version</span>（SHA-256），保存与清除时
            <span className="font-mono"> 校验 expected_version </span>，冲突返回 409，与 Wiki 页面版本校验保持一致；写入沿用用户级锁与原子替换。
          </p>
        </div>

        <div className="mt-4 flex items-start gap-2 rounded-lg bg-secondary/45 px-3.5 py-3 text-[12px] leading-relaxed text-muted-foreground">
          <Brain className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <p>
            为什么不在前端通过 Wiki 或文件工具间接修改 Memory？后端权限设计明确禁止业务 Agent 与通用文件工具写入
            <span className="font-mono text-[11.5px]"> memory/</span>
            ，Memory 只能由系统维护逻辑更新；绕过该边界会破坏 Phase 02 的隔离与审计设计。
          </p>
        </div>
      </div>
    </div>
  );
}

/* ---------------------------- Mock mode: full UI ---------------------------- */

function MemoryWorkspace() {
  const [activeName, setActiveName] = useState<MemoryFileName>("profile");
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<{ message: string; conflict?: boolean } | null>(null);
  const [clearOpen, setClearOpen] = useState(false);
  const queryClient = useQueryClient();

  const filesQuery = useQuery({
    queryKey: ["memory-files"],
    queryFn: listMemoryFiles,
    staleTime: 5_000,
  });

  const files = filesQuery.data ?? [];
  const active = files.find((item) => item.name === activeName) ?? files[0];

  useEffect(() => {
    setEditing(false);
    setError(null);
  }, [activeName]);

  const limit = CHAR_LIMITS[activeName];
  const overLimit = draft.length > limit;

  const saveMutation = useMutation({
    mutationFn: (input: { name: MemoryFileName; content: string; version: string | null }) =>
      saveMemoryFile(input.name, input.content, input.version),
    onSuccess: (updated) => {
      queryClient.setQueryData<MemoryFile[]>(["memory-files"], (old) =>
        (old ?? []).map((item) => (item.name === updated.name ? updated : item)),
      );
      void queryClient.invalidateQueries({ queryKey: ["memory-files"] });
      setEditing(false);
      setError(null);
      toast.success(`已保存「${updated.label}」`);
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 409) {
        setError({ message: "保存失败：记忆文件已被系统或其他操作更新（版本冲突）。请刷新最新内容后再编辑。", conflict: true });
      } else {
        setError({ message: `保存失败：${errorMessage(err)}` });
      }
    },
  });

  const clearMutation = useMutation({
    mutationFn: (input: { name: MemoryFileName; version: string | null }) =>
      clearMemoryFile(input.name, input.version),
    onSuccess: (updated) => {
      queryClient.setQueryData<MemoryFile[]>(["memory-files"], (old) =>
        (old ?? []).map((item) => (item.name === updated.name ? updated : item)),
      );
      void queryClient.invalidateQueries({ queryKey: ["memory-files"] });
      setClearOpen(false);
      setEditing(false);
      setError(null);
      toast.success(`已清除「${updated.label}」`);
    },
    onError: (err) => {
      toast.error(`清除失败：${errorMessage(err)}`);
      setClearOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["memory-files"] });
    },
  });

  const startEdit = () => {
    if (!active) return;
    setDraft(active.content);
    setError(null);
    setEditing(true);
  };

  const reloadLatest = async () => {
    setError(null);
    setEditing(false);
    await queryClient.invalidateQueries({ queryKey: ["memory-files"] });
    await filesQuery.refetch();
  };

  const content = useMemo(() => active?.content ?? "", [active]);

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[900px] flex-col px-5 py-6 sm:px-8">
        <PageHeader
          title="我的记忆"
          description="GrowAgent 在长期交互中维护的两份 Markdown 记忆文件，用于跨会话了解你的背景、目标与进展。系统在回答提交后自动合并更新，你也可以在此手动修正。"
          actions={<Badge variant="warning">Mock 演示数据</Badge>}
        />

        <div className="mt-4 rounded-lg border border-amber-200/70 bg-amber-50/55 px-3.5 py-2.5 text-[12px] leading-relaxed text-amber-950">
          当前为开发环境 Mock 演示（VITE_USE_MOCKS=true）：以下两份记忆文件为合成示例数据，保存与清除只作用于浏览器内存中的 Mock 服务，不代表真实用户记忆。真实后端尚未提供 Memory 管理接口，详见 docs/API_INTEGRATION.md。
        </div>

        {filesQuery.isLoading ? (
          <PageLoading label="正在加载记忆文件…" />
        ) : filesQuery.isError ? (
          <ErrorState
            className="my-10"
            message={`加载记忆失败：${errorMessage(filesQuery.error)}`}
            onRetry={() => void filesQuery.refetch()}
          />
        ) : active ? (
          <>
            <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
              <Tabs
                value={active.name}
                onValueChange={(value) => {
                  if (editing) {
                    setEditing(false);
                    setError(null);
                  }
                  setActiveName(value as MemoryFileName);
                }}
              >
                <TabsList>
                  {files.map((file) => {
                    const Icon = FILE_DOC[file.name].icon;
                    return (
                      <TabsTrigger key={file.name} value={file.name}>
                        <Icon className="h-3.5 w-3.5" />
                        {file.label}
                      </TabsTrigger>
                    );
                  })}
                </TabsList>
              </Tabs>
              <div className="flex items-center gap-1.5">
                {!editing ? (
                  <>
                    <Button variant="outline" size="sm" onClick={startEdit} disabled={!content.trim()}>
                      <Pencil className="h-3.5 w-3.5" />
                      编辑
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="text-muted-foreground hover:bg-red-50 hover:text-destructive"
                      onClick={() => setClearOpen(true)}
                      disabled={!content.trim()}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                      清除记忆
                    </Button>
                  </>
                ) : (
                  <>
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => {
                        setEditing(false);
                        setError(null);
                      }}
                      disabled={saveMutation.isPending}
                    >
                      <RotateCcw className="h-3.5 w-3.5" />
                      取消
                    </Button>
                    <Button
                      size="sm"
                      onClick={() =>
                        saveMutation.mutate({
                          name: active.name,
                          content: draft,
                          version: active.version,
                        })
                      }
                      disabled={saveMutation.isPending || overLimit}
                    >
                      {saveMutation.isPending ? (
                        <Spinner className="h-3.5 w-3.5" />
                      ) : (
                        <Save className="h-3.5 w-3.5" />
                      )}
                      保存修改
                    </Button>
                  </>
                )}
              </div>
            </div>

            <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] text-muted-foreground">
              <span className="font-mono">memory/{active.fileName}</span>
              <span className="hidden h-3 w-px bg-border sm:block" />
              <span>{FILE_DOC[active.name].description}</span>
              <span className="hidden h-3 w-px bg-border sm:block" />
              <span>最近更新 {formatDateTime(active.updated_at)}</span>
              {active.version && (
                <span className="font-mono text-[10.5px] text-muted-foreground/75">
                  v {active.version.slice(0, 8)}
                </span>
              )}
            </div>

            {error && (
              <div className="mt-3 space-y-2">
                <ErrorState compact message={error.message} />
                {error.conflict && (
                  <Button variant="outline" size="xs" className="bg-card" onClick={() => void reloadLatest()}>
                    <RefreshCw className="h-3 w-3" />
                    重新加载最新记忆
                  </Button>
                )}
              </div>
            )}

            <div className="mt-3 flex min-h-[420px] flex-1 flex-col rounded-xl border border-border bg-card">
              {editing ? (
                <>
                  <div className="flex items-center justify-between border-b border-border/70 px-4 py-2 text-[11.5px] text-muted-foreground">
                    <span>编辑 Markdown（直接覆盖文件内容）</span>
                    <span className={cn("tabular-nums", overLimit && "text-destructive")}>
                      {draft.length} / {limit} 字符
                    </span>
                  </div>
                  {overLimit && (
                    <p className="border-b border-red-200/60 bg-red-50/60 px-4 py-1.5 text-[11.5px] text-destructive">
                      超出该文件长度上限 {limit} 字符，后端会拒绝写入并保留旧文件，请压缩后再保存。
                    </p>
                  )}
                  <textarea
                    value={draft}
                    onChange={(event) => setDraft(event.target.value)}
                    spellCheck={false}
                    className="min-h-[380px] w-full flex-1 resize-y rounded-b-xl bg-card p-4 font-mono text-[12.8px] leading-relaxed text-foreground outline-none placeholder:text-muted-foreground/60"
                    placeholder="在此编写 Markdown 记忆内容…"
                  />
                </>
              ) : content.trim() ? (
                <div className="flex-1 px-5 py-4 sm:px-7">
                  <MarkdownContent content={content} />
                </div>
              ) : (
                <EmptyState
                  className="flex-1 py-14"
                  icon={<Check className="h-4 w-4" />}
                  title="当前记忆为空"
                  description="这份记忆文件当前没有内容。点击「编辑」手动添加，或在对话中告诉 GrowAgent 你的背景、目标与进展，系统会自动维护。"
                  action={
                    <Button size="sm" variant="outline" onClick={startEdit}>
                      <Pencil className="h-3.5 w-3.5" />
                      编辑记忆
                    </Button>
                  }
                />
              )}
            </div>

            <p className="mt-3 text-[11.5px] leading-relaxed text-muted-foreground/85">
              Memory 由系统在每次回答提交后使用 qwen-flash 维护：<span className="font-mono">profile.md</span> 保存稳定背景、长期目标、稳定偏好与知识基础；
              <span className="font-mono"> progress.md</span> 保存当前进度、近期计划与待解决问题。历史会话中已经保存的消息不会因清除记忆而被修改。
            </p>

            <ConfirmDialog
              open={clearOpen}
              onOpenChange={setClearOpen}
              title={`清除「${active.label}」`}
              description={
                <>
                  <p>
                    将清空 <span className="font-mono text-[11.5px]">memory/{active.fileName}</span>{" "}
                    的全部内容，后续对话中 GrowAgent 不再使用这份记忆中的信息。
                  </p>
                  <p>历史会话中已保存的旧消息不会被删除；之后的新对话仍可能使系统重新沉淀新的记忆。</p>
                  <p className="text-destructive/90">清除后可以在下一次编辑中手动恢复，但无法自动还原。</p>
                </>
              }
              confirmLabel="清除记忆"
              loading={clearMutation.isPending}
              onConfirm={() => clearMutation.mutate({ name: active.name, version: active.version })}
            />
          </>
        ) : null}
      </div>
    </div>
  );
}
