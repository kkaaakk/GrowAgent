import { useNavigate } from "react-router-dom";
import { FileText, Info, MessageSquare } from "lucide-react";
import { EmptyState } from "@/components/shared/StateViews";
import { useUiStore } from "@/stores/uiStore";
import type { WikiSource } from "@/types/api";

export function WikiSourcesPanel({
  path,
  title,
  sources,
}: {
  path: string;
  title: string;
  sources: WikiSource[];
}) {
  const navigate = useNavigate();
  const closeDetail = useUiStore((state) => state.closeDetail);

  if (sources.length === 0) {
    return (
      <div className="p-4">
        <EmptyState
          className="py-10"
          icon={<Info className="h-4 w-4" />}
          title="该条目暂无来源记录"
          description="来源由后端在创建或更新 Wiki 页面时，根据真实 Run 与会话信息写入 Front Matter；手动新建的页面可能没有来源。"
        />
      </div>
    );
  }

  return (
    <div className="space-y-3 overflow-y-auto p-4">
      <p className="break-all font-mono text-[11px] text-muted-foreground">wiki/{path}</p>
      <p className="text-[12px] leading-relaxed text-muted-foreground">
        以下来源由后端 <span className="font-mono text-[11px]">wiki.prepare_page</span> 根据真实运行数据写入，模型提供的来源不会被直接信任。
      </p>
      {sources.map((source, index) => {
        const key = `${source.session_id ?? ""}-${source.run_id ?? ""}-${source.document_id ?? ""}-${index}`;
        return (
          <article key={key} className="rounded-lg border border-border/80 p-3">
            <div className="mb-2 flex items-center gap-1.5">
              <span className="inline-flex h-4 min-w-4 items-center justify-center rounded bg-secondary px-1 text-[10.5px] font-medium text-muted-foreground">
                {index + 1}
              </span>
              <span className="text-[12px] font-medium text-foreground">{title || "关联来源"}</span>
            </div>
            <dl className="space-y-1.5 text-[12px]">
              {source.session_id && (
                <div className="flex gap-2">
                  <dt className="w-16 shrink-0 text-muted-foreground">会话</dt>
                  <dd className="min-w-0 break-all font-mono text-[11px] text-foreground/90">
                    {source.session_id}
                  </dd>
                </div>
              )}
              {source.run_id && (
                <div className="flex gap-2">
                  <dt className="w-16 shrink-0 text-muted-foreground">Run</dt>
                  <dd className="min-w-0 break-all font-mono text-[11px] text-foreground/90">
                    {source.run_id}
                  </dd>
                </div>
              )}
              {source.document_id && (
                <div className="flex gap-2">
                  <dt className="w-16 shrink-0 text-muted-foreground">资料</dt>
                  <dd className="min-w-0 break-all font-mono text-[11px] text-foreground/90">
                    {source.document_id}
                  </dd>
                </div>
              )}
              {source.chunk_id && (
                <div className="flex gap-2">
                  <dt className="w-16 shrink-0 text-muted-foreground">Chunk</dt>
                  <dd className="min-w-0 break-all font-mono text-[11px] text-foreground/90">
                    {source.chunk_id}
                  </dd>
                </div>
              )}
              {source.locator && (
                <div className="flex gap-2">
                  <dt className="w-16 shrink-0 text-muted-foreground">定位</dt>
                  <dd className="min-w-0 break-all text-[11.5px] text-foreground/90">
                    {source.locator}
                  </dd>
                </div>
              )}
            </dl>
            <div className="mt-2.5 flex flex-wrap items-center gap-3">
              {source.session_id && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
                  onClick={() => {
                    navigate(`/chat/${source.session_id}`);
                    closeDetail();
                  }}
                >
                  <MessageSquare className="h-3 w-3" />
                  前往来源会话
                </button>
              )}
              {source.document_id && (
                <button
                  type="button"
                  className="inline-flex items-center gap-1 text-[12px] text-primary hover:underline"
                  onClick={() => {
                    navigate(`/documents?doc=${encodeURIComponent(source.document_id as string)}`);
                    closeDetail();
                  }}
                >
                  <FileText className="h-3 w-3" />
                  查看个人资料
                </button>
              )}
            </div>
          </article>
        );
      })}
      <div className="flex items-start gap-2 rounded-lg bg-secondary/60 px-3 py-2.5 text-[11.5px] leading-relaxed text-muted-foreground">
        <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
        <p>
          Wiki 的来源记录只保存会话、Run、资料与定位标识；如对应会话已被删除，跳转后会提示会话不存在。
        </p>
      </div>
    </div>
  );
}
