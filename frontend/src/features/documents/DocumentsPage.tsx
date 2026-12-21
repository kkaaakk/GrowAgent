import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  Download,
  Eye,
  FileImage,
  FileText,
  FileUp,
  Loader2,
  Presentation,
  RefreshCw,
  RotateCcw,
  Search,
  Trash2,
  Upload,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/primitives";
import { EmptyState, ErrorState, ConfirmDialog, PageHeader, PageLoading, Spinner } from "@/components/shared/StateViews";
import { MarkdownContent } from "@/components/shared/MarkdownContent";
import { ApiError, errorMessage } from "@/lib/errors";
import { cn, formatBytes, formatDateTime } from "@/lib/utils";
import { getCapabilities, USE_MOCKS } from "@/api/system";
import type { DocumentStatus, KnowledgeDocument } from "@/types/api";
import {
  deleteDocument,
  fetchDocumentFile,
  getDocument,
  isImagePreviewable,
  isPdf,
  isTextPreviewable,
  listDocuments,
  reprocessDocument,
  uploadDocument,
} from "./api";

const STATUS_META: Record<
  DocumentStatus,
  { label: string; variant: "warning" | "success" | "destructive" | "secondary"; description: string }
> = {
  pending: { label: "待处理", variant: "warning", description: "文件已上传，等待解析索引" },
  processing: { label: "索引中", variant: "secondary", description: "正在解析、分块与建立检索索引" },
  ready: { label: "可检索", variant: "success", description: "已完成解析索引，可被 Agent 检索引用" },
  failed: { label: "索引失败", variant: "destructive", description: "文件已上传，但解析或索引失败，未被标记为可检索" },
};

function fileIcon(doc: Pick<KnowledgeDocument, "file_type">) {
  const type = doc.file_type.toLowerCase();
  if (isImagePreviewable(doc)) return <FileImage className="h-4 w-4" />;
  if (type === "pptx" || type === "ppt") return <Presentation className="h-4 w-4" />;
  return <FileText className="h-4 w-4" />;
}

function StatusBadge({ status }: { status: DocumentStatus }) {
  const meta = STATUS_META[status];
  return (
    <Badge variant={meta.variant} className="gap-1 px-2 py-1 text-[11.5px]">
      {status === "processing" && <Loader2 className="h-3 w-3 animate-spin" />}
      {meta.label}
    </Badge>
  );
}

export function DocumentsPage() {
  const capabilities = useQuery({ queryKey: ["capabilities"], queryFn: getCapabilities, staleTime: 60_000 });
  const rag = USE_MOCKS || capabilities.data?.retrieval.personal === true;
  const [searchParams, setSearchParams] = useSearchParams();
  const activeDocId = searchParams.get("doc");
  const [searchInput, setSearchInput] = useState("");
  const [search, setSearch] = useState("");
  const [uploadOpen, setUploadOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<KnowledgeDocument | null>(null);
  const [reprocessingId, setReprocessingId] = useState<string | null>(null);
  const queryClient = useQueryClient();

  useEffect(() => {
    const timer = window.setTimeout(() => setSearch(searchInput.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const listQuery = useQuery({
    queryKey: ["documents", search],
    queryFn: () => listDocuments({ title: search || undefined, page: 1, pageSize: 100 }),
    staleTime: 5_000,
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? [];
      return rag && items.some((item) => item.processing_status === "pending" || item.processing_status === "processing")
        ? 3000
        : false;
    },
  });

  const dataItems = listQuery.data?.items;
  const items = useMemo(() => dataItems ?? [], [dataItems]);
  const counts = useMemo(() => {
    const result = { total: listQuery.data?.total ?? 0, ready: 0, busy: 0, failed: 0 };
    items.forEach((item) => {
      if (item.processing_status === "ready") result.ready += 1;
      else if (item.processing_status === "failed") result.failed += 1;
      else result.busy += 1;
    });
    return result;
  }, [items, listQuery.data?.total]);

  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteDocument(id),
    onSuccess: (_data, id) => {
      toast.success("文件已删除");
      queryClient.removeQueries({ queryKey: ["document", id] });
      void queryClient.invalidateQueries({ queryKey: ["documents"] });
      setDeleteTarget(null);
      if (activeDocId === id) {
        const next = new URLSearchParams(searchParams);
        next.delete("doc");
        setSearchParams(next, { replace: true });
      }
    },
    onError: (error) => {
      toast.error(`删除失败：${errorMessage(error)}`);
      setDeleteTarget(null);
    },
  });

  const retry = async (doc: KnowledgeDocument) => {
    if (reprocessingId) return;
    if (!window.confirm("确认处理这份资料？云端模式会将文本发送至百炼和向量库。")) return;
    setReprocessingId(doc.document_id);
    try {
      const updated = await reprocessDocument(doc.document_id);
      if (updated.processing_status === "ready") {
        toast.success(`「${doc.title}」重新索引完成，可被 Agent 检索`);
      } else if (updated.processing_status === "failed") {
        toast.error(`「${doc.title}」重新索引失败：${updated.processing_error || "未知原因"}`);
      } else {
        toast.info(`「${doc.title}」已开始重新索引`);
      }
      void queryClient.invalidateQueries({ queryKey: ["documents"] });
      void queryClient.invalidateQueries({ queryKey: ["document", doc.document_id] });
    } catch (error) {
      toast.error(`重新索引失败：${errorMessage(error)}`);
    } finally {
      setReprocessingId(null);
    }
  };

  const openDoc = (id: string) => {
    const next = new URLSearchParams(searchParams);
    next.set("doc", id);
    setSearchParams(next);
  };

  const closeDoc = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("doc");
    setSearchParams(next, { replace: true });
  };

  return (
    <div className="flex h-full min-h-0 flex-col overflow-y-auto">
      <div className="mx-auto w-full max-w-[1080px] px-5 py-6 sm:px-8">
        <PageHeader
          title="个人资料"
          description={rag ? "上传后需等待解析与索引完成才能检索。" : "当前仅管理原件，Agent 无法检索或引用这些文件。"}
          actions={
            <>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => void listQuery.refetch()}
                disabled={listQuery.isFetching}
                title="刷新列表"
              >
                <RefreshCw className={cn("h-3.5 w-3.5", listQuery.isFetching && "animate-spin")} />
                刷新
              </Button>
              <Button size="sm" onClick={() => setUploadOpen(true)}>
                <Upload className="h-3.5 w-3.5" />
                上传资料
              </Button>
            </>
          }
        />

        <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
          <div className="relative w-full max-w-[320px]">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={searchInput}
              onChange={(event) => setSearchInput(event.target.value)}
              placeholder="按文件名称搜索…"
              className="h-8 pl-8 pr-8 text-[13px]"
              aria-label="按文件名称搜索"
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
          <div className="flex items-center gap-3 text-[12px] text-muted-foreground">
            <span>共 {counts.total} 份</span>
            {rag && (
              <>
                <span className="h-3 w-px bg-border" />
                <span>可检索 {counts.ready}</span>
                <span>处理中 {counts.busy}</span>
                <span>失败 {counts.failed}</span>
              </>
            )}
          </div>
        </div>

        <div className="mt-3 overflow-hidden rounded-lg border border-border bg-card">
          {listQuery.isLoading ? (
            <PageLoading label="正在加载个人资料…" />
          ) : listQuery.isError ? (
            <ErrorState
              className="my-8"
              message={errorMessage(listQuery.error)}
              onRetry={() => void listQuery.refetch()}
            />
          ) : items.length === 0 ? (
            <EmptyState
              className="py-12"
              icon={<FileUp className="h-4 w-4" />}
              title={search ? "未找到匹配的资料" : "还没有个人资料"}
              description={
                search
                  ? `没有标题包含「${search}」的文件，可尝试更换关键词。`
                  : !rag ? "可上传、查看和下载原件。" : "上传课程笔记、简历或项目文档，完成索引后即可在对话中被 Agent 检索并引用。"
              }
              action={
                search ? (
                  <Button variant="outline" size="sm" onClick={() => setSearchInput("")}>
                    清除搜索
                  </Button>
                ) : (
                  <Button size="sm" onClick={() => setUploadOpen(true)}>
                    <Upload className="h-3.5 w-3.5" />
                    上传第一份资料
                  </Button>
                )
              }
            />
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[820px] border-collapse text-left">
                <thead>
                  <tr className="border-b border-border bg-secondary/40 text-[11.5px] text-muted-foreground">
                    <th className="px-4 py-2.5 font-medium">文件名称</th>
                    <th className="w-[72px] px-3 py-2.5 font-medium">类型</th>
                    <th className="w-[86px] px-3 py-2.5 font-medium">大小</th>
                    <th className="w-[146px] px-3 py-2.5 font-medium">上传时间</th>
                    <th className="w-[104px] px-3 py-2.5 font-medium">处理状态</th>
                    <th className="w-[126px] px-4 py-2.5 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((doc) => (
                    <tr
                      key={doc.document_id}
                      className="group border-b border-border/60 text-[13px] last:border-b-0 hover:bg-secondary/25"
                    >
                      <td className="px-4 py-3">
                        <button
                          type="button"
                          onClick={() => openDoc(doc.document_id)}
                          className="flex min-w-0 max-w-full items-start gap-2.5 text-left"
                        >
                          <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-border/70 bg-secondary/60 text-muted-foreground">
                            {fileIcon(doc)}
                          </span>
                          <span className="min-w-0">
                            <span className="block truncate font-medium text-foreground group-hover:text-sage-ink">
                              {doc.title}
                            </span>
                            <span className="mt-0.5 block truncate text-[11.5px] text-muted-foreground">
                              {doc.file_name}
                            </span>
                          </span>
                        </button>
                      </td>
                      <td className="px-3 py-3">
                        <span className="font-mono text-[11.5px] uppercase text-muted-foreground">
                          {doc.file_type}
                        </span>
                      </td>
                      <td className="px-3 py-3 whitespace-nowrap text-[12.5px] tabular-nums text-muted-foreground">
                        {formatBytes(doc.file_size)}
                      </td>
                      <td className="px-3 py-3 whitespace-nowrap text-[12.5px] tabular-nums text-muted-foreground">
                        {formatDateTime(doc.created_at)}
                      </td>
                      <td className="px-3 py-3">
                        {!rag ? <Badge>已保存原件</Badge> : doc.processing_status === "failed" ? (
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <span>
                                <StatusBadge status={doc.processing_status} />
                              </span>
                            </TooltipTrigger>
                            <TooltipContent>{doc.processing_error || "索引失败"}</TooltipContent>
                          </Tooltip>
                        ) : (
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <span>
                                <StatusBadge status={doc.processing_status} />
                              </span>
                            </TooltipTrigger>
                            <TooltipContent>
                              {STATUS_META[doc.processing_status].description}
                              {doc.processing_status === "ready" && ` · ${doc.chunk_count} 个分块`}
                            </TooltipContent>
                          </Tooltip>
                        )}
                      </td>
                      <td className="px-4 py-3">
                        <div className="flex items-center justify-end gap-0.5">
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <button
                                type="button"
                                onClick={() => openDoc(doc.document_id)}
                                className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
                                aria-label="查看原文"
                              >
                                <Eye className="h-3.5 w-3.5" />
                              </button>
                            </TooltipTrigger>
                            <TooltipContent>查看原文</TooltipContent>
                          </Tooltip>
                          {rag && (doc.processing_status === "failed" || doc.processing_status === "pending") && (
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <button
                                  type="button"
                                  onClick={() => void retry(doc)}
                                  disabled={reprocessingId === doc.document_id}
                                  className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground disabled:opacity-50"
                                  aria-label="重新索引"
                                >
                                  {reprocessingId === doc.document_id ? (
                                    <Spinner className="h-3.5 w-3.5" />
                                  ) : (
                                    <RotateCcw className="h-3.5 w-3.5" />
                                  )}
                                </button>
                              </TooltipTrigger>
                              <TooltipContent>重新解析并索引</TooltipContent>
                            </Tooltip>
                          )}
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <button
                                type="button"
                                onClick={() => setDeleteTarget(doc)}
                                className="inline-flex h-7 w-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-red-50 hover:text-destructive"
                                aria-label="删除文件"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            </TooltipTrigger>
                            <TooltipContent>删除文件</TooltipContent>
                          </Tooltip>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        {rag && counts.failed > 0 && (
          <p className="mt-2.5 text-[11.5px] leading-relaxed text-muted-foreground">
            索引失败的文件不会被 Agent 检索或引用；可点击行内重试按钮重新解析，或查看失败原因后重新上传。
          </p>
        )}
      </div>

      <UploadDialog rag={rag} open={uploadOpen} onOpenChange={setUploadOpen} />

      {activeDocId && (
        <DocumentDetailDialog
          rag={rag}
          documentId={activeDocId}
          onClose={closeDoc}
          onRetry={retry}
          reprocessing={reprocessingId === activeDocId}
        />
      )}

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title="删除个人资料"
        description={
          <>
            <p>
              将删除文件「{deleteTarget?.title}」（{deleteTarget?.file_name}）的数据库记录、原始文件以及可见向量索引，删除后 Agent 将无法再检索到它。
            </p>
            <p className="text-destructive/90">此操作不可恢复。</p>
          </>
        }
        confirmLabel="删除文件"
        loading={deleteMutation.isPending}
        onConfirm={() => {
          if (deleteTarget) deleteMutation.mutate(deleteTarget.document_id);
        }}
      />
    </div>
  );
}

/* ------------------------------ Upload dialog ------------------------------ */

function UploadDialog({
  rag,
  open,
  onOpenChange,
}: {
  rag: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open) {
      setFile(null);
      setTitle("");
      setError(null);
      setUploading(false);
    }
  }, [open]);

  const pickFile = useCallback((next: File | null) => {
    setError(null);
    setFile(next);
  }, []);

  const submit = async () => {
    if (!file || uploading) return;
    setUploading(true);
    setError(null);
    try {
      const result = await uploadDocument(file, title);
      const doc = result.document;
      void queryClient.invalidateQueries({ queryKey: ["documents"] });
      if (result.duplicate) {
        toast.info(`内容已存在：已复用原文档「${doc.title}」`);
      } else if (!rag) {
        toast.success("原件已保存，未建立检索索引");
      } else if (doc.processing_status === "ready") {
        toast.success(`「${doc.title}」已上传并完成索引，可被 Agent 检索`);
      } else if (doc.processing_status === "failed") {
        toast.error(`「${doc.title}」已上传，但索引失败：${doc.processing_error || "未知原因"}`);
      } else {
        toast.info(`「${doc.title}」已上传，正在后台解析索引…`);
      }
      onOpenChange(false);
    } catch (err) {
      const message = errorMessage(err);
      setError(message);
      if (err instanceof ApiError && err.status === 413) {
        toast.error("文件过大，超出后端允许的上传上限");
      }
    } finally {
      setUploading(false);
    }
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (uploading) return;
        onOpenChange(next);
      }}
    >
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>上传个人资料</DialogTitle>
          <DialogDescription>
            支持 PDF、DOCX、PPTX、Markdown、TXT、JSON、PNG/JPEG。{rag ? "上传后将建立索引。云端模式会将文本发送至百炼和向量库。" : "仅保存原件。"}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3.5">
          <div
            onDragOver={(event) => {
              event.preventDefault();
              setDragOver(true);
            }}
            onDragLeave={() => setDragOver(false)}
            onDrop={(event) => {
              event.preventDefault();
              setDragOver(false);
              const dropped = event.dataTransfer.files?.[0];
              if (dropped) pickFile(dropped);
            }}
            onClick={() => !uploading && inputRef.current?.click()}
            className={cn(
              "flex cursor-pointer flex-col items-center justify-center gap-2 rounded-lg border border-dashed px-4 py-7 text-center transition-colors",
              dragOver ? "border-primary/60 bg-accent/50" : "border-border bg-secondary/25 hover:border-primary/40 hover:bg-secondary/40",
              uploading && "pointer-events-none opacity-70",
            )}
            role="button"
            tabIndex={0}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") inputRef.current?.click();
            }}
          >
            <span className="flex h-9 w-9 items-center justify-center rounded-full bg-card text-muted-foreground shadow-sm">
              <FileUp className="h-4 w-4" />
            </span>
            {file ? (
              <>
                <p className="max-w-full truncate text-[13.5px] font-medium text-foreground">{file.name}</p>
                <p className="text-[12px] text-muted-foreground">
                  {formatBytes(file.size)} · 点击或拖拽可更换文件
                </p>
              </>
            ) : (
              <>
                <p className="text-[13.5px] text-foreground">
                  点击选择文件，或将文件拖拽到此处
                </p>
                <p className="text-[12px] text-muted-foreground">单次上传一份资料</p>
              </>
            )}
          </div>
          <input
            ref={inputRef}
            type="file"
            className="hidden"
            accept=".pdf,.docx,.pptx,.md,.markdown,.txt,.json,.csv,.png,.jpg,.jpeg"
            onChange={(event) => pickFile(event.target.files?.[0] ?? null)}
          />

          <div className="space-y-1.5">
            <label className="block text-[12.5px] font-medium text-foreground" htmlFor="doc-title">
              资料标题（可选）
            </label>
            <Input
              id="doc-title"
              value={title}
              onChange={(event) => setTitle(event.target.value)}
              placeholder={file ? file.name.replace(/\.[^.]+$/, "") : "默认使用文件名"}
              disabled={uploading}
              maxLength={300}
            />
          </div>

          {uploading && (
            <div className="flex items-start gap-2 rounded-lg border border-border bg-secondary/40 px-3 py-2.5 text-[12.5px] leading-relaxed text-muted-foreground">
              <Loader2 className="mt-0.5 h-3.5 w-3.5 shrink-0 animate-spin text-primary" />
              <p>
                {rag ? "正在上传…" : "正在上传原件…"}
              </p>
            </div>
          )}
          {error && <ErrorState compact message={`上传失败：${error}`} />}
        </div>

        <DialogFooter>
          <Button variant="outline" size="sm" onClick={() => onOpenChange(false)} disabled={uploading}>
            取消
          </Button>
          <Button size="sm" onClick={() => void submit()} disabled={!file || uploading}>
            {uploading ? <Spinner className="h-3.5 w-3.5" /> : <Upload className="h-3.5 w-3.5" />}
            {uploading ? "上传中…" : rag ? "上传并解析" : "保存原件"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/* --------------------------- Document detail modal --------------------------- */

function DocumentDetailDialog({
  rag,
  documentId,
  onClose,
  onRetry,
  reprocessing,
}: {
  rag: boolean;
  documentId: string;
  onClose: () => void;
  onRetry: (doc: KnowledgeDocument) => void;
  reprocessing: boolean;
}) {
  const detailQuery = useQuery({
    queryKey: ["document", documentId],
    queryFn: () => getDocument(documentId),
    refetchInterval: ({ state }) =>
      rag && ["pending", "processing"].includes(state.data?.processing_status ?? "") ? 2500 : false,
    retry: 0,
  });
  const doc = detailQuery.data;

  const [previewState, setPreviewState] = useState<{
    loading: boolean;
    error: string | null;
    text?: string;
    url?: string;
    contentType?: string;
    fileName?: string;
    blob?: Blob;
  }>({ loading: false, error: null });

  const docId = doc?.document_id;
  const docType = doc?.file_type;
  const docStatus = doc?.processing_status;

  useEffect(() => {
    if (!docId || !docType) return;
    const typed = { file_type: docType };
    let cancelled = false;
    let objectUrl: string | null = null;
    setPreviewState({ loading: true, error: null });
    fetchDocumentFile(docId)
      .then(async (payload) => {
        if (cancelled) return;
        if (isTextPreviewable(typed)) {
          const text = payload.text ?? (await payload.blob.text());
          setPreviewState({
            loading: false,
            error: null,
            text,
            fileName: payload.fileName,
            contentType: payload.contentType,
            blob: payload.blob,
          });
        } else if (isPdf(typed) || isImagePreviewable(typed)) {
          objectUrl = URL.createObjectURL(payload.blob);
          setPreviewState({
            loading: false,
            error: null,
            url: objectUrl,
            fileName: payload.fileName,
            contentType: payload.contentType,
            blob: payload.blob,
          });
        } else {
          setPreviewState({
            loading: false,
            error: null,
            fileName: payload.fileName,
            contentType: payload.contentType,
            blob: payload.blob,
          });
        }
      })
      .catch((error) => {
        if (!cancelled) setPreviewState({ loading: false, error: errorMessage(error) });
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [docId, docType, docStatus]);

  const download = () => {
    const { blob, fileName } = previewState;
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = fileName || doc?.file_name || "download";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[88vh] max-w-3xl flex-col gap-0 overflow-hidden p-0">
        <DialogHeader className="shrink-0 border-b border-border px-5 py-4 pr-10">
          <DialogTitle className="flex items-center gap-2 text-[15px]">
            <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-secondary text-muted-foreground">
              {doc ? fileIcon(doc) : <FileText className="h-4 w-4" />}
            </span>
            <span className="truncate">{doc?.title ?? "资料详情"}</span>
          </DialogTitle>
          <DialogDescription asChild>
            <div className="text-[12px] text-muted-foreground">
              {doc ? (
                <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span className="font-mono">{doc.file_name}</span>
                  <span>{doc.file_type.toUpperCase()}</span>
                  <span>{formatBytes(doc.file_size)}</span>
                  <span>上传于 {formatDateTime(doc.created_at)}</span>
                </span>
              ) : (
                "正在加载资料信息…"
              )}
            </div>
          </DialogDescription>
        </DialogHeader>

        {detailQuery.isLoading ? (
          <div className="flex flex-1 items-center justify-center py-16">
            <PageLoading label="正在加载资料详情…" />
          </div>
        ) : detailQuery.isError ? (
          <div className="flex flex-1 items-center justify-center p-6">
            <ErrorState message={errorMessage(detailQuery.error)} onRetry={() => void detailQuery.refetch()} />
          </div>
        ) : doc ? (
          <>
            <div className="flex shrink-0 flex-wrap items-center gap-x-4 gap-y-2 border-b border-border/70 bg-secondary/25 px-5 py-2.5 text-[12px] text-muted-foreground">
              <span className="flex items-center gap-1.5">
                {rag ? <StatusBadge status={doc.processing_status} /> : "已保存原件"}
              </span>
              {rag && doc.processing_status === "ready" && (
                <>
                  <span>
                    索引完成于 {formatDateTime(doc.indexed_at)} · {doc.chunk_count} 个分块
                  </span>
                </>
              )}
              {rag && doc.processing_status === "failed" && (
                <span className="text-destructive">失败原因：{doc.processing_error || "未知"}</span>
              )}
              {doc.category && <span>分类：{doc.category}</span>}
              {doc.organization && <span>机构：{doc.organization}</span>}
            </div>

            <div className="min-h-0 flex-1 overflow-auto bg-background/60 px-5 py-4">
              {previewState.loading ? (
                <div className="flex items-center justify-center gap-2 py-12 text-[13px] text-muted-foreground">
                  <Spinner className="h-4 w-4" /> 正在加载原文…
                </div>
              ) : previewState.error ? (
                <ErrorState message={`原文加载失败：${previewState.error}`} />
              ) : isTextPreviewable(doc) ? (
                doc.file_type === "md" || doc.file_type === "markdown" ? (
                  <MarkdownContent content={previewState.text ?? ""} className="mx-auto max-w-2xl py-2" />
                ) : (
                  <pre className="whitespace-pre-wrap break-words rounded-lg border border-border/70 bg-card p-4 font-mono text-[12.5px] leading-relaxed text-foreground/90">
                    {previewState.text}
                  </pre>
                )
              ) : isPdf(doc) && previewState.url ? (
                <iframe
                  src={previewState.url}
                  title={doc.title}
                  className="h-[56vh] w-full rounded-lg border border-border/70 bg-card"
                />
              ) : isImagePreviewable(doc) && previewState.url ? (
                <div className="flex justify-center">
                  <img
                    src={previewState.url}
                    alt={doc.title}
                    className="max-h-[56vh] rounded-lg border border-border/70 bg-card object-contain"
                  />
                </div>
              ) : (
                <div className="flex flex-col items-center justify-center gap-2 py-12 text-center">
                  <FileText className="h-5 w-5 text-muted-foreground" />
                  <p className="text-[13.5px] text-foreground">该格式暂不支持在浏览器内预览</p>
                  <p className="text-[12px] text-muted-foreground">
                    {doc.file_type.toUpperCase()} 原文可通过右下角「下载原文件」保存后查看。
                  </p>
                </div>
              )}
            </div>

            <DialogFooter className="shrink-0 items-center justify-between gap-2 border-t border-border px-5 py-3 sm:justify-between">
              <div className="flex items-center gap-2">
                <Button variant="outline" size="sm" onClick={download} disabled={!previewState.blob}>
                  <Download className="h-3.5 w-3.5" />
                  下载原文件
                </Button>
                {rag && (doc.processing_status === "failed" || doc.processing_status === "pending") && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => onRetry(doc)}
                    disabled={reprocessing}
                  >
                    {reprocessing ? <Spinner className="h-3.5 w-3.5" /> : <RotateCcw className="h-3.5 w-3.5" />}
                    重新索引
                  </Button>
                )}
              </div>
              <Button size="sm" onClick={onClose}>
                关闭
              </Button>
            </DialogFooter>
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}
