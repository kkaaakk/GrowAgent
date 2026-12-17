import { X } from "lucide-react";
import { useUiStore } from "@/stores/uiStore";
import { useChatStore, resolveMeta } from "@/features/chat/chatStore";
import { RunDetailPanel } from "@/features/chat/RunDetailPanel";
import { WikiSourcesPanel } from "@/features/wiki/WikiSourcesPanel";

export function DetailPanel() {
  const detail = useUiStore((state) => state.detail);
  const closeDetail = useUiStore((state) => state.closeDetail);
  const meta = useChatStore((state) =>
    detail && detail.kind === "run"
      ? resolveMeta(state, detail.sessionId, detail.metaKey)
      : null,
  );

  if (!detail) return null;

  return (
    <aside className="flex h-full w-[384px] shrink-0 animate-slide-in-right flex-col border-l border-border bg-card max-xl:w-[352px]">
      <div className="flex h-12 shrink-0 items-center justify-between border-b border-border px-4">
        <div className="min-w-0">
          <h2 className="truncate text-[13.5px] font-medium text-foreground">
            {detail.kind === "run" ? "执行与详情" : "关联来源"}
          </h2>
        </div>
        <button
          type="button"
          onClick={closeDetail}
          className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
          aria-label="关闭详情栏"
        >
          <X className="h-4 w-4" />
        </button>
      </div>
      <div className="flex min-h-0 flex-1 flex-col">
        {detail.kind === "run" ? (
          <RunDetailPanel meta={meta} metaKey={detail.metaKey} />
        ) : (
          <WikiSourcesPanel
            path={detail.path}
            title={detail.title}
            sources={detail.sources}
          />
        )}
      </div>
    </aside>
  );
}
