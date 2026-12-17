import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, Eye, FilePenLine, RefreshCw, Save } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { MarkdownContent } from "@/components/shared/MarkdownContent";
import { ErrorState, Spinner } from "@/components/shared/StateViews";
import { ApiError, errorMessage } from "@/lib/errors";
import {
  buildPageContent,
  normalizeWikiPath,
  stripFrontMatter,
  suggestWikiPath,
} from "@/lib/markdown";
import { cn } from "@/lib/utils";
import type { WikiPageReadResponse } from "@/types/api";
import { saveWikiPage } from "./api";

export interface WikiEditorProps {
  mode: "create" | "edit";
  page?: WikiPageReadResponse;
  onCancel: () => void;
  onSaved: (path: string) => void;
}

function splitTags(value: string): string[] {
  return value
    .split(/[,，、]/)
    .map((tag) => tag.trim())
    .filter(Boolean);
}

export function WikiEditor({ mode, page, onCancel, onSaved }: WikiEditorProps) {
  const queryClient = useQueryClient();
  const isCreate = mode === "create";

  const initial = useMemo(() => {
    if (isCreate) {
      return { title: "", path: "", summary: "", tags: "", body: "" };
    }
    return {
      title: page?.metadata.title ?? "",
      path: page?.path ?? "",
      summary: page?.metadata.summary ?? "",
      tags: (page?.metadata.tags ?? []).join(", "),
      body: stripFrontMatter(page?.content ?? ""),
    };
  }, [isCreate, page?.content, page?.metadata, page?.path]);

  const [title, setTitle] = useState(initial.title);
  const [path, setPath] = useState(initial.path);
  const [pathTouched, setPathTouched] = useState(!isCreate);
  const [summary, setSummary] = useState(initial.summary);
  const [tagsInput, setTagsInput] = useState(initial.tags);
  const [body, setBody] = useState(initial.body);
  const [baseline, setBaseline] = useState(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<{ message: string; conflict?: boolean } | null>(null);

  useEffect(() => {
    if (isCreate || page?.version === undefined) return;
    const next = {
      title: page.metadata.title ?? "",
      path: page.path,
      summary: page.metadata.summary ?? "",
      tags: (page.metadata.tags ?? []).join(", "),
      body: stripFrontMatter(page.content ?? ""),
    };
    setTitle(next.title);
    setPath(next.path);
    setSummary(next.summary);
    setTagsInput(next.tags);
    setBody(next.body);
    setBaseline(next);
    // Reset only when the server version changes (e.g. conflict reload).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isCreate, page?.version]);

  const dirty = useMemo(() => {
    if (isCreate) {
      return Boolean(title.trim() || body.trim() || path.trim() || summary.trim() || tagsInput.trim());
    }
    return (
      title.trim() !== baseline.title.trim() ||
      summary.trim() !== baseline.summary.trim() ||
      tagsInput.trim() !== baseline.tags.trim() ||
      body !== baseline.body
    );
  }, [baseline, body, isCreate, path, summary, tagsInput, title]);

  const normalizedPath = normalizeWikiPath(path);
  const pathError = isCreate
    ? !normalizedPath
      ? "请填写条目路径"
      : normalizedPath === "index.md"
        ? "index.md 由程序维护，不能作为条目路径"
        : !normalizedPath.endsWith(".md")
          ? "路径必须以 .md 结尾"
          : normalizedPath.includes("..") || normalizedPath.includes("\\") || normalizedPath.startsWith("/")
            ? "请使用 wiki/ 下的相对路径，不能包含 .. 或反斜杠"
            : null
    : null;

  const titleError = !title.trim() ? "请填写条目标题" : null;
  const bodyError = !body.trim() ? "正文不能为空" : null;
  const canSave = !saving && !pathError && !titleError && !bodyError;

  const submit = async () => {
    if (!canSave) return;
    setSaving(true);
    setError(null);
    try {
      const content = buildPageContent({
        title: title.trim(),
        summary: summary.trim(),
        tags: splitTags(tagsInput),
        body,
      });
      if (isCreate) {
        const result = await saveWikiPage(normalizedPath, { content });
        await queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
        toast.success("已创建知识条目");
        onSaved(result.path);
      } else if (page) {
        const result = await saveWikiPage(page.path, {
          content,
          expectedVersion: page.version,
        });
        await queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
        await queryClient.invalidateQueries({ queryKey: ["wiki-page", page.path] });
        toast.success("已保存修改");
        onSaved(result.path);
      }
    } catch (err) {
      const message = errorMessage(err);
      if (err instanceof ApiError && err.status === 409) {
        setError({
          message: isCreate
            ? `路径「${normalizedPath}」已存在同名条目，请修改路径后再保存。`
            : "保存失败：页面已被其他操作更新（版本冲突）。为避免覆盖最新内容，请重新加载后再编辑。",
          conflict: true,
        });
      } else {
        setError({ message: `保存失败：${message}` });
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="shrink-0 border-b border-border/70 px-6 pb-4 pt-5 sm:px-8">
        <div className="mb-3 flex items-center justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2 text-[12px] text-muted-foreground">
            <FilePenLine className="h-3.5 w-3.5" />
            {isCreate ? "新建知识条目" : "编辑 Wiki 条目"}
            {dirty && (
              <span className="inline-flex items-center gap-1 text-warning">
                <span className="h-1.5 w-1.5 rounded-full bg-warning" />
                未保存
              </span>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <Button variant="ghost" size="sm" onClick={onCancel} disabled={saving}>
              <ArrowLeft className="h-3.5 w-3.5" />
              取消
            </Button>
            <Button size="sm" onClick={() => void submit()} disabled={!canSave} title={isCreate ? "创建条目" : "保存修改"}>
              {saving ? <Spinner className="h-3.5 w-3.5" /> : <Save className="h-3.5 w-3.5" />}
              {isCreate ? "创建条目" : "保存修改"}
            </Button>
          </div>
        </div>

        <div className="space-y-2.5">
          <div className={cn("grid gap-2.5", isCreate && "sm:grid-cols-2")}>
            <div>
              <label htmlFor="wiki-title" className="mb-1 block text-[12px] font-medium text-foreground">
                标题 <span className="text-destructive">*</span>
              </label>
              <Input
                id="wiki-title"
                value={title}
                onChange={(event) => {
                  const value = event.target.value;
                  setTitle(value);
                  if (isCreate && !pathTouched) {
                    setPath(value.trim() ? suggestWikiPath(value) : "");
                  }
                }}
                placeholder="例如：PulseFlow 幂等设计总结"
                maxLength={200}
                autoFocus={isCreate}
              />
              {titleError && title.length === 0 && (
                <p className="mt-1 text-[11.5px] text-muted-foreground/80">{titleError}（填写后可保存）</p>
              )}
            </div>
            {isCreate ? (
              <div>
                <label htmlFor="wiki-path" className="mb-1 block text-[12px] font-medium text-foreground">
                  条目路径 <span className="text-destructive">*</span>
                </label>
                <div className="flex items-center gap-1.5">
                  <span className="shrink-0 font-mono text-[11.5px] text-muted-foreground">wiki/</span>
                  <Input
                    id="wiki-path"
                    value={path}
                    onChange={(event) => {
                      setPath(event.target.value);
                      setPathTouched(true);
                    }}
                    placeholder="learning/notes.md"
                    className="font-mono text-[12px]"
                    maxLength={200}
                  />
                </div>
                {path && pathError && <p className="mt-1 text-[11.5px] text-destructive">{pathError}</p>}
              </div>
            ) : (
              <p className="self-end break-all pb-1.5 font-mono text-[11.5px] text-muted-foreground">
                wiki/{page?.path}
              </p>
            )}
          </div>
          <div className="grid gap-2.5 sm:grid-cols-[1fr_220px]">
            <div>
              <label htmlFor="wiki-summary" className="mb-1 block text-[12px] font-medium text-foreground">
                摘要（可选）
              </label>
              <Input
                id="wiki-summary"
                value={summary}
                onChange={(event) => setSummary(event.target.value)}
                placeholder="用一两句话概括这个条目的内容，留空时由后端根据正文自动生成"
                maxLength={600}
              />
            </div>
            <div>
              <label htmlFor="wiki-tags" className="mb-1 block text-[12px] font-medium text-foreground">
                标签（可选，逗号分隔）
              </label>
              <Input
                id="wiki-tags"
                value={tagsInput}
                onChange={(event) => setTagsInput(event.target.value)}
                placeholder="学习笔记, 概率论"
              />
            </div>
          </div>
          {!isCreate && (
            <p className="text-[11.5px] leading-relaxed text-muted-foreground">
              保存时由后端写入更新时间并保留创建时间、来源记录与来源校验；正文与元数据一并提交，需携带当前版本号避免覆盖他人更新。
            </p>
          )}
        </div>

        {error && (
          <div className="mt-3">
            <ErrorState compact message={error.message} />
            {error.conflict && !isCreate && (
              <Button
                variant="outline"
                size="xs"
                className="mt-2 bg-card"
                onClick={async () => {
                  if (page) {
                    await queryClient.invalidateQueries({ queryKey: ["wiki-page", page.path] });
                    await queryClient.refetchQueries({ queryKey: ["wiki-page", page.path] });
                  }
                  setError(null);
                }}
              >
                <RefreshCw className="h-3 w-3" />
                放弃本地修改并重新加载
              </Button>
            )}
          </div>
        )}
      </div>

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 p-4 sm:px-6 lg:grid-cols-2">
        <div className="flex min-h-[260px] flex-col">
          <div className="mb-1.5 flex items-center justify-between px-0.5">
            <label htmlFor="wiki-body" className="text-[12px] font-medium text-muted-foreground">
              Markdown 正文
            </label>
            <span className="text-[11px] text-muted-foreground/70">支持 GFM 表格、代码块、数学公式</span>
          </div>
          <textarea
            id="wiki-body"
            value={body}
            onChange={(event) => setBody(event.target.value)}
            placeholder={"# 标题\n\n在这里写下知识内容…\n\n- 要点一\n- 要点二"}
            spellCheck={false}
            className="min-h-0 w-full flex-1 resize-none rounded-lg border border-input bg-card p-3.5 font-mono text-[12.5px] leading-relaxed text-foreground shadow-sm outline-none transition-colors placeholder:text-muted-foreground/60 focus-visible:border-primary/60 focus-visible:ring-2 focus-visible:ring-primary/15"
          />
          {!body.trim() && (
            <p className="mt-1 text-[11.5px] text-muted-foreground/80">{bodyError}（填写后可保存）</p>
          )}
        </div>

        <div className="flex min-h-[260px] flex-col">
          <div className="mb-1.5 flex items-center gap-1.5 px-0.5 text-[12px] font-medium text-muted-foreground">
            <Eye className="h-3.5 w-3.5" />
            实时预览
          </div>
          <div
            className={cn(
              "min-h-0 flex-1 overflow-y-auto rounded-lg border border-border bg-card px-4 py-3.5",
            )}
          >
            {body.trim() ? (
              <MarkdownContent content={body} />
            ) : (
              <p className="pt-4 text-center text-[12.5px] text-muted-foreground/70">
                在左侧输入 Markdown，这里会实时渲染表格、代码块与公式预览。
              </p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
