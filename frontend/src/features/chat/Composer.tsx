import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUp, Check, FileText, Globe, Library, Loader2, Paperclip, Square, X } from "lucide-react";
import { toast } from "sonner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/primitives";
import { USE_MOCKS } from "@/api/config";
import { getCapabilities } from "@/api/system";
import { errorMessage } from "@/lib/errors";
import { cn, formatBytes } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import { getDocument, uploadDocument } from "@/features/documents/api";
import type { ChatRequestOptions } from "@/types/api";

interface AttachmentChip {
  id: string;
  name: string;
  size: number;
  status: "uploading" | "ready" | "failed";
  documentId?: string;
  detail?: string;
}

const ACCEPT =
  ".pdf,.docx,.pptx,.md,.markdown,.txt,.json,.png,.jpg,.jpeg";

export type ComposerSendOptions = ChatRequestOptions;

export interface ComposerProps {
  onSend: (
    message: string,
    options?: ComposerSendOptions,
  ) => Promise<boolean | void> | boolean | void;
  onStop?: () => void;
  isStreaming?: boolean;
  disabled?: boolean;
  autoFocus?: boolean;
  variant?: "hero" | "docked";
  placeholder?: string;
}

export function Composer({
  onSend,
  onStop,
  isStreaming = false,
  disabled = false,
  autoFocus = false,
  variant = "docked",
  placeholder = "向 GrowAgent 提问，或描述你正在推进的学习与项目…",
}: ComposerProps) {
  const [value, setValue] = useState("");
  const [attachments, setAttachments] = useState<AttachmentChip[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const retrievalPrefs = useUiStore((state) => state.retrievalPrefs);
  const setRetrievalPrefs = useUiStore((state) => state.setRetrievalPrefs);

  const capabilitiesQuery = useQuery({
    queryKey: ["capabilities"],
    queryFn: getCapabilities,
    staleTime: 60_000,
    retry: 1,
  });
  const capabilities = USE_MOCKS
    ? { personal: true, web: true }
    : (capabilitiesQuery.data?.retrieval ?? { personal: false, web: false });
  const capabilitiesLoading = !USE_MOCKS && capabilitiesQuery.isLoading;

  const resize = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    const max = variant === "hero" ? 240 : 190;
    el.style.height = `${Math.min(el.scrollHeight, max)}px`;
  }, [variant]);

  useEffect(() => {
    resize();
  }, [value, resize]);

  useEffect(() => {
    if (autoFocus) {
      const timer = window.setTimeout(() => textareaRef.current?.focus(), 60);
      return () => window.clearTimeout(timer);
    }
  }, [autoFocus]);

  useEffect(() => {
    const waiting = attachments.filter((chip) => chip.status === "uploading" && chip.documentId);
    if (!waiting.length || !capabilities.personal) return;
    let active = true;
    const timer = window.setTimeout(async () => {
      const states = await Promise.all(waiting.map(async (chip) => {
        try {
          const doc = await getDocument(chip.documentId!);
          if (doc.processing_status === "ready") return { ...chip, status: "ready" as const, detail: "可检索" };
          if (doc.processing_status === "failed") {
            return { ...chip, status: "failed" as const, detail: doc.processing_error || "请在个人资料中重试" };
          }
          return { ...chip, detail: doc.processing_status === "pending" ? "等待索引" : "索引中…" };
        } catch (error) {
          return { ...chip, status: "failed" as const, detail: errorMessage(error) };
        }
      }));
      if (active) setAttachments((prev) => prev.map((chip) => states.find((s) => s.id === chip.id) ?? chip));
    }, 2500);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [attachments, capabilities.personal]);

  const uploading = attachments.some((chip) => chip.status === "uploading");

  const submit = async () => {
    const text = value.trim();
    if (!text || disabled || submitting || isStreaming || uploading) return;
    if (attachments.length && (!retrievalPrefs.personal || !capabilities.personal || attachments.some((chip) => chip.status === "failed"))) {
      toast.error("请开启个人资料检索并移除失败附件，或移除附件后直接提问");
      return;
    }
    const readyAttachments = attachments
      .filter((chip) => chip.status === "ready" && chip.documentId)
      .map((chip) => chip.documentId as string);
    setSubmitting(true);
    try {
      const ok = await onSend(text, {
        retrieval: {
          personal: retrievalPrefs.personal && capabilities.personal,
          web: retrievalPrefs.web && capabilities.web,
        },
        attachments: capabilities.personal && readyAttachments.length ? readyAttachments : undefined,
      });
      if (ok !== false) {
        setValue("");
        setAttachments([]);
        requestAnimationFrame(resize);
      }
    } finally {
      setSubmitting(false);
    }
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      if (event.nativeEvent.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      void submit();
    }
  };

  const handleFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    const list = Array.from(files).slice(0, 5);
    for (const file of list) {
      const chipId = `${Date.now()}-${Math.random().toString(16).slice(2)}`;
      setAttachments((prev) => [
        ...prev,
        { id: chipId, name: file.name, size: file.size, status: "uploading" },
      ]);
      try {
        const result = await uploadDocument(file);
        const doc = result.document;
        if (doc.processing_status === "failed") {
          setAttachments((prev) =>
            prev.map((chip) =>
              chip.id === chipId
                ? {
                    ...chip,
                    status: "failed",
                    detail: doc.processing_error || "索引失败（不可检索）",
                  }
                : chip,
            ),
          );
          toast.error(`「${file.name}」已上传，但索引失败，暂不可检索：${doc.processing_error || "未知原因"}`);
        } else if (doc.processing_status === "ready") {
          setAttachments((prev) =>
            prev.map((chip) =>
              chip.id === chipId
                ? {
                    ...chip,
                    status: "ready",
                    documentId: doc.document_id,
                    detail: result.duplicate ? "已存在，复用原资料" : "已保存至个人资料，可检索",
                  }
                : chip,
            ),
          );
          toast.success(
            result.duplicate
              ? `「${file.name}」已存在于个人资料，已关联本轮提问`
              : `「${file.name}」已保存至个人资料并完成索引，已关联本轮提问`,
          );
        } else {
          setAttachments((prev) =>
            prev.map((chip) =>
              chip.id === chipId
                ? result.duplicate && doc.processing_status === "pending"
                  ? { ...chip, status: "failed", detail: "已有待处理原件，请先在个人资料中确认索引" }
                  : { ...chip, status: "uploading", documentId: doc.document_id, detail: "已上传，索引处理中…" }
                : chip,
            ),
          );
        }
      } catch (error) {
        setAttachments((prev) =>
          prev.map((chip) =>
            chip.id === chipId ? { ...chip, status: "failed", detail: errorMessage(error) } : chip,
          ),
        );
        toast.error(`上传「${file.name}」失败：${errorMessage(error)}`);
      }
    }
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const unlinkChip = (id: string) => {
    setAttachments((prev) => prev.filter((chip) => chip.id !== id));
  };

  const canSend =
    value.trim().length > 0 && !disabled && !submitting && !isStreaming && !uploading;

  const personalReason = capabilities.personal
    ? "允许本轮按需检索你上传的个人资料（开启表示允许使用，不会强制调用）"
    : capabilitiesLoading
      ? "正在检查服务端检索能力…"
      : "服务端未启用个人资料检索（POR_ENABLE_RAG），无法在单次请求中开启";
  const webReason = capabilities.web
    ? "允许本轮按需检索公开网页（开启表示允许使用，不会强制调用）"
    : capabilitiesLoading
      ? "正在检查服务端检索能力…"
      : "服务端未启用网络检索（POR_ENABLE_TAVILY / TAVILY_API_KEY），无法在单次请求中开启";

  return (
    <div className={cn("w-full", variant === "hero" ? "max-w-[760px]" : "max-w-[780px]")}>
      <div
        className={cn(
          "border border-border bg-card transition-colors focus-within:border-primary/45 focus-within:ring-2 focus-within:ring-primary/10",
          variant === "hero"
            ? "rounded-2xl shadow-[0_10px_30px_-22px_rgb(34_35_31/0.35)]"
            : "rounded-xl shadow-[0_4px_16px_-12px_rgb(34_35_31/0.3)]",
        )}
      >
        {attachments.length > 0 && (
          <div className="flex flex-wrap gap-1.5 px-3 pt-2.5">
            {attachments.map((chip) => (
              <span
                key={chip.id}
                className={cn(
                  "inline-flex max-w-full items-center gap-1.5 rounded-md border px-2 py-1 text-[11.5px]",
                  chip.status === "failed"
                    ? "border-red-200 bg-red-50 text-destructive"
                    : chip.status === "ready"
                      ? "border-border bg-accent/70 text-sage-ink"
                      : "border-border bg-secondary/70 text-muted-foreground",
                )}
                title={
                  chip.status === "ready"
                    ? `${chip.detail} · 移除仅取消本轮关联，不会删除个人资料中的文件`
                    : chip.detail
                }
              >
                {chip.status === "uploading" ? (
                  <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
                ) : chip.status === "ready" ? (
                  <Check className="h-3 w-3 shrink-0" />
                ) : (
                  <FileText className="h-3 w-3 shrink-0" />
                )}
                <span className="truncate">{chip.name}</span>
                <span className="shrink-0 opacity-70">
                  {formatBytes(chip.size)}
                  {chip.status === "uploading"
                    ? ` · ${chip.detail ?? "上传解析中…"}`
                    : chip.detail
                      ? ` · ${chip.detail}`
                      : ""}
                </span>
                <button
                  type="button"
                  className="ml-0.5 shrink-0 rounded p-0.5 opacity-60 transition-opacity hover:opacity-100"
                  onClick={() => unlinkChip(chip.id)}
                  aria-label={`取消本轮关联 ${chip.name}`}
                  title="取消本轮关联（不会删除个人资料中的文件）"
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))}
          </div>
        )}

        <textarea
          ref={textareaRef}
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          rows={variant === "hero" ? 2 : 1}
          disabled={disabled}
          className={cn(
            "w-full resize-none bg-transparent text-foreground outline-none placeholder:text-muted-foreground/70 disabled:cursor-not-allowed disabled:opacity-60",
            variant === "hero"
              ? "min-h-[68px] px-4 pb-1 pt-3.5 text-[15px] leading-relaxed"
              : "min-h-[44px] px-3.5 pb-1 pt-3 text-[14.5px] leading-relaxed",
          )}
          aria-label="输入消息"
        />

        <div
          className={cn(
            "flex items-center justify-between gap-2",
            variant === "hero" ? "px-2.5 pb-2.5" : "px-2 pb-2",
          )}
        >
          <div className="flex min-w-0 flex-wrap items-center gap-1">
            <RetrievalButton
              icon={<Library className="h-3.5 w-3.5" />}
              label="个人资料"
              checked={retrievalPrefs.personal && capabilities.personal}
              available={capabilities.personal}
              loading={capabilitiesLoading}
              onCheckedChange={(checked) => setRetrievalPrefs({ personal: checked })}
              tooltip={personalReason}
            />
            <RetrievalButton
              icon={<Globe className="h-3.5 w-3.5" />}
              label="网络检索"
              checked={retrievalPrefs.web && capabilities.web}
              available={capabilities.web}
              loading={capabilitiesLoading}
              onCheckedChange={(checked) => setRetrievalPrefs({ web: checked })}
              tooltip={webReason}
            />
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {capabilities.personal && (
              <>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <button
                      type="button"
                      onClick={() => fileInputRef.current?.click()}
                      className="inline-flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
                      aria-label="添加附件"
                      disabled={disabled}
                    >
                      {uploading ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                      ) : (
                        <Paperclip className="h-4 w-4" />
                      )}
                    </button>
                  </TooltipTrigger>
                  <TooltipContent>
                    附件会保存并建立索引。云端模式会将文本发送至百炼和向量库，本轮只检索附件。
                  </TooltipContent>
                </Tooltip>
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  accept={ACCEPT}
                  className="hidden"
                  onChange={(event) => void handleFiles(event.target.files)}
                />
              </>
            )}
            {isStreaming ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    onClick={onStop}
                    className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-card text-foreground transition-colors hover:bg-secondary"
                    aria-label="停止生成"
                  >
                    <Square className="h-3.5 w-3.5 fill-current" />
                  </button>
                </TooltipTrigger>
                <TooltipContent>
                  停止生成：断开当前 SSE 连接，后端会取消本次未完成的 Run
                </TooltipContent>
              </Tooltip>
            ) : (
              <button
                type="button"
                onClick={() => void submit()}
                disabled={!canSend}
                className={cn(
                  "inline-flex h-8 w-8 items-center justify-center rounded-lg transition-colors",
                  canSend
                    ? "bg-primary text-primary-foreground hover:bg-primary/90"
                    : "bg-secondary text-muted-foreground/50",
                )}
                aria-label="发送"
              >
                {submitting ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <ArrowUp className="h-4 w-4" />
                )}
              </button>
            )}
          </div>
        </div>
      </div>

      <div
        className={cn(
          "mt-1.5 flex items-center justify-between gap-3 px-1 text-[11px] text-muted-foreground/75",
          variant === "docked" && "hidden sm:flex",
        )}
      >
        <span>Enter 发送 · Shift + Enter 换行</span>
        {capabilities.personal && <span>附件会保存至个人资料</span>}
      </div>
    </div>
  );
}

function RetrievalButton({
  icon,
  label,
  checked,
  available,
  loading,
  onCheckedChange,
  tooltip,
}: {
  icon: React.ReactNode;
  label: string;
  checked: boolean;
  available: boolean;
  loading: boolean;
  onCheckedChange: (checked: boolean) => void;
  tooltip: string;
}) {
  const button = (
    <button
      type="button"
      aria-pressed={checked}
      disabled={!available || loading}
      onClick={() => onCheckedChange(!checked)}
      className={cn(
        "inline-flex h-7 select-none items-center gap-1.5 rounded-md border px-2 text-[12px] transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
        checked && available
          ? "border-primary/35 bg-accent/80 text-sage-ink"
          : "border-transparent text-muted-foreground hover:bg-secondary/70 hover:text-foreground",
        !available && "cursor-not-allowed border-transparent text-muted-foreground/55 hover:bg-transparent hover:text-muted-foreground/55",
      )}
    >
      <span className={cn(checked && available ? "text-sage-ink" : "text-muted-foreground")}>
        {icon}
      </span>
      <span>{label}</span>
      {checked && available && <Check className="h-3 w-3" />}
    </button>
  );
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={available ? -1 : 0}
          className="rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
        >
          {button}
        </span>
      </TooltipTrigger>
      <TooltipContent>{tooltip}</TooltipContent>
    </Tooltip>
  );
}
