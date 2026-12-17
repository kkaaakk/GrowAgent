import { useLocation } from "react-router-dom";
import { PanelLeftOpen } from "lucide-react";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/primitives";
import { cn } from "@/lib/utils";
import { USE_MOCKS } from "@/api/config";
import { useUiStore } from "@/stores/uiStore";
import { useSessionTitle } from "@/features/chat/useSessionTitle";

export function TopBar() {
  const location = useLocation();
  const collapsed = useUiStore((state) => state.sidebarCollapsed);
  const setCollapsed = useUiStore((state) => state.setSidebarCollapsed);
  const setSettingsOpen = useUiStore((state) => state.setSettingsOpen);

  const activeSessionId = location.pathname.startsWith("/chat/")
    ? decodeURIComponent(location.pathname.slice("/chat/".length)).split("/")[0]
    : null;
  const sessionTitle = useSessionTitle(activeSessionId);

  let title = "新对话";
  if (location.pathname.startsWith("/chat/")) title = sessionTitle;
  else if (location.pathname.startsWith("/documents")) title = "个人资料";
  else if (location.pathname.startsWith("/wiki")) title = "成长 Wiki";
  else if (location.pathname.startsWith("/memory")) title = "我的记忆";

  return (
    <header className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-border/70 bg-background px-3 sm:px-4">
      <div className="flex min-w-0 items-center gap-2">
        {collapsed && (
          <button
            type="button"
            onClick={() => setCollapsed(false)}
            className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
            aria-label="展开侧边栏"
          >
            <PanelLeftOpen className="h-4 w-4" />
          </button>
        )}
        <span className="truncate text-[13.5px] font-medium text-foreground/90">{title}</span>
      </div>

      <div className="flex shrink-0 items-center gap-1.5">
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              onClick={() => setSettingsOpen(true)}
              className={cn(
                "inline-flex h-7 items-center gap-1.5 rounded-full border px-2.5 text-[11.5px] transition-colors",
                USE_MOCKS
                  ? "border-amber-300/70 bg-amber-50/80 text-amber-900 hover:bg-amber-100/70"
                  : "border-border bg-card text-muted-foreground hover:bg-secondary/70 hover:text-foreground",
              )}
            >
              <span
                className={cn(
                  "h-1.5 w-1.5 rounded-full",
                  USE_MOCKS ? "bg-amber-500" : "bg-primary",
                )}
              />
              {USE_MOCKS ? "演示数据 · Mock" : "真实后端"}
            </button>
          </TooltipTrigger>
          <TooltipContent>
            {USE_MOCKS
              ? "当前为开发环境 Mock 演示数据，不代表真实后端结果"
              : "当前连接真实 FastAPI 后端，点击查看连接与 Token 设置"}
          </TooltipContent>
        </Tooltip>
      </div>
    </header>
  );
}
