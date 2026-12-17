import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  AlertTriangle,
  BookOpen,
  Clock,
  Link2,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Switch, Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/primitives";
import { ConfirmDialog, EmptyState, ErrorState, PageLoading, Spinner } from "@/components/shared/StateViews";
import { MarkdownContent } from "@/components/shared/MarkdownContent";
import { ApiError, errorMessage } from "@/lib/errors";
import { stripFrontMatter } from "@/lib/markdown";
import { cn, formatDate, formatDateTime, formatRelativeTime } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import type { WikiPageSummary } from "@/types/api";
import {
  deleteWikiPage,
  getWikiSettings,
  listWikiPages,
  readWikiPage,
  updateWikiSettings,
} from "./api";
import { WikiEditor } from "./WikiEditor";

export function WikiPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const path = searchParams.get("path");
  const isNew = searchParams.get("new") === "1";
  const wantEdit = searchParams.get("mode") === "edit";
  const [searchInput, setSearchInput] = useState("");
  const [deleteOpen, setDeleteOpen] = useState(false);
  const queryClient = useQueryClient();
  const openWikiSources = useUiStore((state) => state.openWikiSources);

  const pagesQuery = useQuery({
    queryKey: ["wiki-pages"],
    queryFn: listWikiPages,
    staleTime: 5_000,
    refetchOnWindowFocus: true,
  });
  const settingsQuery = useQuery({
    queryKey: ["wiki-settings"],
    queryFn: getWikiSettings,
    staleTime: 10_000,
  });
  const pageQuery = useQuery({
    queryKey: ["wiki-page", path],
    queryFn: () => readWikiPage(path as string),
    enabled: Boolean(path) && !isNew,
    retry: 0,
    staleTime: 5_000,
  });

  const dataItems = pagesQuery.data?.items;
  const pages = useMemo(() => dataItems ?? [], [dataItems]);
  const activeSummary = pages.find((item) => item.path === path);
  const filtered = useMemo(() => {
    const q = searchInput.trim().toLowerCase();
    if (!q) return pages;
    return pages.filter((item) =>
      [item.title, item.summary, item.path, ...item.tags].join(" ").toLowerCase().includes(q),
    );
  }, [pages, searchInput]);

  const settingsMutation = useMutation({
    mutationFn: (autoSave: boolean) => updateWikiSettings(autoSave),
    onSuccess: (data) => {
      queryClient.setQueryData(["wiki-settings"], data);
      toast.success(data.wiki_auto_save ? "已开启 Wiki 自动沉淀" : "已关闭 Wiki 自动沉淀");
    },
    onError: (error) => toast.error(`更新自动沉淀设置失败：${errorMessage(error)}`),
  });

  const deleteMutation = useMutation({
    mutationFn: (input: { path: string; version: string }) => deleteWikiPage(input.path, input.version),
    onSuccess: (_data, input) => {
      toast.success("知识条目已删除");
      queryClient.removeQueries({ queryKey: ["wiki-page", input.path] });
      void queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
      setDeleteOpen(false);
      setSearchParams({});
    },
    onError: (error) => {
      toast.error(`删除失败：${errorMessage(error)}`);
      setDeleteOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["wiki-page", path] });
    },
  });

  const goList = () => setSearchParams({});
  const goRead = (target: string) => setSearchParams({ path: target });
  const goEdit = (target: string) => setSearchParams({ path: target, mode: "edit" });
  const goNew = () => setSearchParams({ new: "1" });

  const page = pageQuery.data;
  const truncated = page?.next_offset != null;
  const isEditing = Boolean(path) && wantEdit && !isNew && Boolean(page) && !truncated;

  let rightContent: React.ReactNode;
  if (isNew) {
    rightContent = (
      <WikiEditor mode="create" onCancel={goList} onSaved={(saved) => goRead(saved)} />
    );
  } else if (isEditing && page) {
    rightContent = (
      <WikiEditor
        mode="edit"
        page={page}
        onCancel={() => goRead(page.path)}
        onSaved={(saved) => goRead(saved)}
      />
    );
  } else if (path) {
    if (pageQuery.isLoading) {
      rightContent = <PageLoading label="正在读取知识条目…" />;
    } else if (pageQuery.isError) {
      const notFound = pageQuery.error instanceof ApiError && pageQuery.error.status === 404;
      rightContent = (
        <div className="flex h-full flex-col items-center justify-center gap-3 p-6 text-center">
          <ErrorState
            message={
              notFound
                ? `条目「${path}」不存在或已被删除`
                : `读取条目失败：${errorMessage(pageQuery.error)}`
            }
            onRetry={notFound ? undefined : () => void pageQuery.refetch()}
          />
          <Button variant="outline" size="sm" onClick={goList}>
            返回 Wiki 目录
          </Button>
        </div>
      );
    } else if (page) {
      rightContent = (
        <div className="flex h-full min-h-0 flex-col">
          <div className="min-h-0 flex-1 overflow-y-auto">
            <div className="mx-auto w-full max-w-[788px] px-6 py-7 sm:px-10">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <span className="break-all font-mono text-[11.5px] text-muted-foreground">
                  wiki/{page.path}
                </span>
                <div className="flex items-center gap-1">
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <span>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={truncated}
                          onClick={() => goEdit(page.path)}
                          title={truncated ? "页面超过接口单次读取上限，暂不可编辑" : "编辑正文"}
                        >
                          <Pencil className="h-3.5 w-3.5" />
                          编辑
                        </Button>
                      </span>
                    </TooltipTrigger>
                    <TooltipContent>
                      {truncated
                        ? "当前接口最多返回 6000 字符，为避免保存时截断内容，已禁用编辑"
                        : "编辑 Markdown 正文并实时预览"}
                    </TooltipContent>
                  </Tooltip>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() =>
                      openWikiSources({
                        path: page.path,
                        title: page.metadata.title,
                        sources: page.metadata.sources ?? [],
                      })
                    }
                  >
                    <Link2 className="h-3.5 w-3.5" />
                    关联来源
                    {(page.metadata.sources?.length ?? 0) > 0 && (
                      <span className="text-[11px] tabular-nums text-muted-foreground">
                        {page.metadata.sources.length}
                      </span>
                    )}
                  </Button>
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Button
                        variant="ghost"
                        size="iconSm"
                        className="hover:bg-red-50 hover:text-destructive"
                        onClick={() => setDeleteOpen(true)}
                        aria-label="删除条目"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </TooltipTrigger>
                    <TooltipContent>删除知识条目</TooltipContent>
                  </Tooltip>
                </div>
              </div>

              <h1 className="mt-3 text-balance text-[23px] font-semibold leading-snug tracking-tight text-foreground">
                {page.metadata.title || activeSummary?.title || page.path}
              </h1>

              <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12px] text-muted-foreground">
                <span className="inline-flex items-center gap-1">
                  <Clock className="h-3 w-3" />
                  更新于 {page.metadata.updated_at || formatDate(page.metadata.updated_at)}
                </span>
                {page.metadata.created_at && <span>创建于 {formatDate(page.metadata.created_at)}</span>}
                {page.metadata.tags.map((tag) => (
                  <Badge key={tag} variant="secondary" className="font-normal">
                    {tag}
                  </Badge>
                ))}
                {activeSummary && activeSummary.valid === false && (
                  <Badge variant="warning" className="gap-1">
                    <AlertTriangle className="h-3 w-3" />
                    Front Matter 元数据异常
                  </Badge>
                )}
              </div>

              {page.metadata.summary && (
                <p className="mt-3 rounded-lg bg-secondary/50 px-3.5 py-2.5 text-[12.5px] leading-relaxed text-muted-foreground">
                  {page.metadata.summary}
                </p>
              )}

              {truncated && (
                <div className="mt-3 flex items-start gap-2 rounded-lg border border-amber-200/70 bg-amber-50/60 px-3 py-2.5 text-[12px] leading-relaxed text-amber-900">
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                  <p>
                    当前后端 GET /wiki/pages/{"{path}"} 默认最多返回 {page.total_chars ?? "6000"} 字符中的 6000 字符（next_offset 不为空），以下为截断内容，且已禁用编辑以避免保存时丢失后半部分。待后端支持分页读取后恢复完整阅读与编辑。
                  </p>
                </div>
              )}

              <div className="my-5 h-px bg-border/80" />

              <MarkdownContent content={stripFrontMatter(page.content)} className="pb-10" />
            </div>
          </div>
        </div>
      );
    }
  } else {
    rightContent = (
      <div className="flex h-full items-center justify-center p-8">
        <div className="max-w-sm text-center">
          <div className="mx-auto mb-3.5 flex h-11 w-11 items-center justify-center rounded-xl bg-accent text-sage-ink">
            <BookOpen className="h-5 w-5" />
          </div>
          <h2 className="text-[17px] font-semibold text-foreground">成长 Wiki</h2>
          <p className="mt-2 text-[13px] leading-relaxed text-muted-foreground">
            这里沉淀你与 GrowAgent 在长期交互中共同形成的知识成果，例如学习总结、项目设计决策、面试复盘与职业发展分析。
          </p>
          <div className="mt-4 flex items-center justify-center gap-2">
            <Button size="sm" onClick={goNew}>
              <Plus className="h-3.5 w-3.5" />
              新建知识条目
            </Button>
            {pages.length > 0 && (
              <span className="text-[12px] text-muted-foreground">或从左侧选择已有条目</span>
            )}
          </div>
          <p className="mt-4 text-[11.5px] leading-relaxed text-muted-foreground/80">
            Agent 会在对话中自主判断是否沉淀；你也可以关闭「自动沉淀」或在此手动维护。
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0">
      {/* Wiki list */}
      <div className="flex w-[292px] shrink-0 flex-col border-r border-border/80 bg-card/40 max-lg:w-[248px]">
        <div className="shrink-0 space-y-2.5 px-3.5 pb-3 pt-4">
          <div className="flex items-center justify-between gap-2">
            <h1 className="text-[14.5px] font-semibold tracking-tight text-foreground">
              成长 Wiki
            </h1>
            <span className="text-[11.5px] tabular-nums text-muted-foreground">
              {pages.length} 个条目
            </span>
          </div>
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
              placeholder="搜索标题、摘要、标签…"
              className="h-8 pl-8 pr-8 text-[12.5px]"
              aria-label="搜索 Wiki 条目"
            />
            {searchInput && (
              <button
                type="button"
                onClick={() => setSearchInput("")}
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-0.5 text-muted-foreground hover:text-foreground"
                aria-label="清除搜索"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
          <Button variant="outline" size="sm" className="w-full" onClick={goNew}>
            <Plus className="h-3.5 w-3.5" />
            新建条目
          </Button>
          <div className="flex items-center justify-between gap-2 rounded-md bg-secondary/45 px-2.5 py-1.5">
            <div className="min-w-0">
              <p className="text-[12px] font-medium text-foreground">自动沉淀</p>
              <p className="text-[10.5px] text-muted-foreground">
                允许 Agent 在对话中写入 Wiki
              </p>
            </div>
            {settingsQuery.isLoading ? (
              <Spinner className="h-3.5 w-3.5 text-muted-foreground" />
            ) : settingsQuery.isError ? (
              <button
                type="button"
                className="text-[11px] text-primary hover:underline"
                onClick={() => void settingsQuery.refetch()}
              >
                重试
              </button>
            ) : (
              <Switch
                checked={settingsQuery.data?.wiki_auto_save ?? true}
                disabled={settingsMutation.isPending}
                onCheckedChange={(checked) => settingsMutation.mutate(checked)}
                aria-label="自动沉淀"
              />
            )}
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
          {pagesQuery.isLoading && (
            <div className="space-y-1.5 px-1 pt-1">
              {[0, 1, 2].map((index) => (
                <div key={index} className="space-y-1.5 rounded-md px-2 py-2">
                  <div className="h-3 w-3/4 animate-pulse rounded bg-secondary" />
                  <div className="h-2.5 w-11/12 animate-pulse rounded bg-secondary/70" />
                </div>
              ))}
            </div>
          )}
          {pagesQuery.isError && (
            <div className="px-2 py-4 text-[12px] text-muted-foreground">
              <p>加载 Wiki 列表失败：{errorMessage(pagesQuery.error)}</p>
              <button
                type="button"
                className="mt-1.5 inline-flex items-center gap-1 text-primary hover:underline"
                onClick={() => void pagesQuery.refetch()}
              >
                <RefreshCw className="h-3 w-3" />
                重试
              </button>
            </div>
          )}
          {pagesQuery.data && pages.length === 0 && (
            <EmptyState
              className="px-3 py-8"
              icon={<BookOpen className="h-4 w-4" />}
              title="还没有知识条目"
              description="在对话中让 Agent 沉淀学习总结，或点击上方「新建条目」手动记录。"
            />
          )}
          {pagesQuery.data && pages.length > 0 && filtered.length === 0 && (
            <div className="px-2 py-5 text-center text-[12px] text-muted-foreground">
              <p>没有匹配「{searchInput.trim()}」的条目</p>
              <button
                type="button"
                className="mt-1 text-primary hover:underline"
                onClick={() => setSearchInput("")}
              >
                清除搜索
              </button>
            </div>
          )}
          <div className="space-y-0.5">
            {filtered.map((item) => (
              <WikiListItem
                key={item.path}
                item={item}
                active={item.path === path && !isNew}
                onClick={() => goRead(item.path)}
              />
            ))}
          </div>
        </div>

        <div className="shrink-0 border-t border-border/60 px-4 py-2.5 text-[10.5px] leading-relaxed text-muted-foreground/80">
          页面保存在工作空间 wiki/ 目录，元数据与索引由程序维护。
        </div>
      </div>

      {/* Reader / editor */}
      <div className="min-w-0 flex-1 overflow-hidden bg-background">{rightContent}</div>

      <ConfirmDialog
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        title="删除 Wiki 条目"
        description={
          <>
            <p>
              将删除条目「{page?.metadata.title || path}」（wiki/{page?.path}），并自动刷新 wiki/index.md 索引。此操作不可恢复。
            </p>
            <p>历史会话中已经保存的消息不会被修改。</p>
          </>
        }
        confirmLabel="删除条目"
        loading={deleteMutation.isPending}
        onConfirm={() => {
          if (page) deleteMutation.mutate({ path: page.path, version: page.version });
        }}
      />
    </div>
  );
}

function WikiListItem({
  item,
  active,
  onClick,
}: {
  item: WikiPageSummary;
  active: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "block w-full rounded-md px-2.5 py-2 text-left transition-colors",
        active ? "bg-accent/85" : "hover:bg-secondary/55",
      )}
    >
      <div className="flex items-start justify-between gap-2">
        <span
          className={cn(
            "truncate text-[13px]",
            active ? "font-medium text-sage-ink" : "font-medium text-foreground/90",
          )}
        >
          {item.title}
        </span>
        <span
          className="shrink-0 pt-0.5 text-[10.5px] text-muted-foreground/70"
          title={formatDateTime(item.updated_at)}
        >
          {formatRelativeTime(item.updated_at)}
        </span>
      </div>
      {item.summary && (
        <p className="mt-0.5 line-clamp-2 text-[11.5px] leading-relaxed text-muted-foreground">
          {item.summary}
        </p>
      )}
      <div className="mt-1.5 flex flex-wrap items-center gap-1">
        {item.tags.slice(0, 3).map((tag) => (
          <span
            key={tag}
            className="rounded bg-secondary px-1.5 py-0.5 text-[10.5px] leading-none text-muted-foreground"
          >
            {tag}
          </span>
        ))}
        {!item.valid && (
          <span className="rounded bg-amber-50 px-1.5 py-0.5 text-[10.5px] leading-none text-amber-800">
            元数据异常
          </span>
        )}
      </div>
    </button>
  );
}
