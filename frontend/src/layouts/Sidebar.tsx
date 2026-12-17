import { useEffect, useState } from "react";
import { Link, NavLink, useLocation, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  BookOpen,
  Brain,
  Files,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plus,
  Settings,
  Sprout,
  Trash2,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { ConfirmDialog, Spinner } from "@/components/shared/StateViews";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/primitives";
import { errorMessage } from "@/lib/errors";
import { cn, formatDate } from "@/lib/utils";
import { useUiStore } from "@/stores/uiStore";
import { deleteSession, listSessions, renameSession } from "@/features/chat/api";
import type { SessionItem } from "@/types/api";

const NAV_ITEMS = [
  { to: "/documents", label: "个人资料", icon: Files },
  { to: "/wiki", label: "成长 Wiki", icon: BookOpen },
  { to: "/memory", label: "我的记忆", icon: Brain },
];

export function Sidebar() {
  const collapsed = useUiStore((state) => state.sidebarCollapsed);
  const setCollapsed = useUiStore((state) => state.setSidebarCollapsed);
  const toggleSidebar = useUiStore((state) => state.toggleSidebar);
  const setSettingsOpen = useUiStore((state) => state.setSettingsOpen);
  const navigate = useNavigate();
  const location = useLocation();

  useEffect(() => {
    if (window.innerWidth < 960 && !collapsed) {
      // Only auto-collapse once on first load in narrow windows.
      if (!window.sessionStorage.getItem("growagent.autoCollapsed")) {
        window.sessionStorage.setItem("growagent.autoCollapsed", "1");
        setCollapsed(true);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const sessionsQuery = useQuery({
    queryKey: ["sessions"],
    queryFn: listSessions,
    staleTime: 15_000,
    retry: 1,
  });

  const activeSessionId = location.pathname.startsWith("/chat/")
    ? decodeURIComponent(location.pathname.slice("/chat/".length)).split("/")[0]
    : null;

  return (
    <aside
      className={cn(
        "flex h-full shrink-0 flex-col border-r border-border/80 bg-sidebar transition-[width] duration-200",
        collapsed ? "w-[56px]" : "w-[260px]",
      )}
    >
      <div
        className={cn(
          "flex h-12 items-center border-b border-border/60 px-3",
          collapsed ? "justify-center" : "justify-between",
        )}
      >
        {!collapsed && (
          <Link
            to="/"
            className="flex items-center gap-2 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
          >
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-primary text-primary-foreground">
              <Sprout className="h-4 w-4" />
            </span>
            <span className="text-[15px] font-semibold tracking-tight text-foreground">
              GrowAgent
            </span>
          </Link>
        )}
        {collapsed && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Link
                to="/"
                className="flex h-7 w-7 items-center justify-center rounded-lg bg-primary text-primary-foreground"
                aria-label="GrowAgent 首页"
              >
                <Sprout className="h-4 w-4" />
              </Link>
            </TooltipTrigger>
            <TooltipContent>GrowAgent · 新对话</TooltipContent>
          </Tooltip>
        )}
        {!collapsed && (
          <button
            type="button"
            onClick={toggleSidebar}
            className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
            aria-label="折叠侧边栏"
          >
            <PanelLeftClose className="h-4 w-4" />
          </button>
        )}
      </div>

      {collapsed && (
        <div className="flex justify-center pt-2">
          <button
            type="button"
            onClick={toggleSidebar}
            className="rounded-md p-1.5 text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
            aria-label="展开侧边栏"
          >
            <PanelLeftOpen className="h-4 w-4" />
          </button>
        </div>
      )}

      <div className={cn("px-2.5 pt-3", collapsed && "px-2")}>
        {collapsed ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                onClick={() => navigate("/")}
                className="flex h-8 w-9 items-center justify-center rounded-lg border border-border bg-card text-foreground transition-colors hover:bg-secondary"
                aria-label="新建对话"
              >
                <Plus className="h-4 w-4" />
              </button>
            </TooltipTrigger>
            <TooltipContent>新建对话</TooltipContent>
          </Tooltip>
        ) : (
          <button
            type="button"
            onClick={() => navigate("/")}
            className="flex h-9 w-full items-center gap-2 rounded-lg border border-border bg-card px-3 text-[13.5px] font-medium text-foreground shadow-sm transition-colors hover:border-primary/35 hover:bg-card/80"
          >
            <Plus className="h-4 w-4 text-primary" />
            新建对话
          </button>
        )}
      </div>

      <nav className={cn("mt-3 space-y-0.5 px-2", collapsed && "px-2")}>
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = location.pathname.startsWith(item.to);
          const link = (
            <NavLink
              key={item.to}
              to={item.to}
              className={cn(
                "flex items-center gap-2.5 rounded-md px-2.5 py-2 text-[13.5px] transition-colors",
                collapsed && "justify-center px-0",
                active
                  ? "nav-active font-medium"
                  : "text-muted-foreground hover:bg-secondary/70 hover:text-foreground",
              )}
            >
              <Icon className={cn("h-4 w-4 shrink-0", active && "text-sage-ink")} />
              {!collapsed && <span>{item.label}</span>}
            </NavLink>
          );
          if (!collapsed) return link;
          return (
            <Tooltip key={item.to}>
              <TooltipTrigger asChild>{link}</TooltipTrigger>
              <TooltipContent side="right">{item.label}</TooltipContent>
            </Tooltip>
          );
        })}
      </nav>

      {!collapsed && (
        <div className="mt-5 flex min-h-0 flex-1 flex-col">
          <div className="flex items-center justify-between px-4 pb-1.5">
            <span className="text-[11.5px] font-medium tracking-wide text-muted-foreground/85">
              历史会话
            </span>
            {sessionsQuery.data && sessionsQuery.data.length > 0 && (
              <span className="text-[11px] tabular-nums text-muted-foreground/70">
                {sessionsQuery.data.length}
              </span>
            )}
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-3">
            {sessionsQuery.isLoading && (
              <div className="flex items-center gap-2 px-2.5 py-2 text-[12.5px] text-muted-foreground">
                <Spinner className="h-3.5 w-3.5" />
                加载会话…
              </div>
            )}
            {sessionsQuery.isError && (
              <div className="px-2.5 py-2 text-[12.5px] text-muted-foreground">
                <p>会话列表加载失败</p>
                <button
                  type="button"
                  className="mt-1 text-primary underline-offset-2 hover:underline"
                  onClick={() => void sessionsQuery.refetch()}
                >
                  重试
                </button>
              </div>
            )}
            {sessionsQuery.data && sessionsQuery.data.length === 0 && (
              <p className="px-2.5 py-3 text-[12.5px] leading-relaxed text-muted-foreground/80">
                暂无历史会话，发送第一条消息后会出现在这里。
              </p>
            )}
            <div className="space-y-0.5">
              {sessionsQuery.data?.map((session) => (
                <SessionRow
                  key={session.session_id}
                  session={session}
                  active={session.session_id === activeSessionId}
                />
              ))}
            </div>
          </div>
        </div>
      )}

      {collapsed && <div className="flex-1" />}

      <div className={cn("border-t border-border/60 p-2", collapsed && "flex justify-center")}>
        {collapsed ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <button
                type="button"
                onClick={() => setSettingsOpen(true)}
                className="rounded-md p-2 text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
                aria-label="设置"
              >
                <Settings className="h-4 w-4" />
              </button>
            </TooltipTrigger>
            <TooltipContent side="right">设置</TooltipContent>
          </Tooltip>
        ) : (
          <button
            type="button"
            onClick={() => setSettingsOpen(true)}
            className="flex w-full items-center gap-2.5 rounded-md px-2.5 py-2 text-[13.5px] text-muted-foreground transition-colors hover:bg-secondary/70 hover:text-foreground"
          >
            <Settings className="h-4 w-4" />
            <span className="flex-1 text-left">设置</span>
            <span className="text-[10.5px] text-muted-foreground/60">v0.3F</span>
          </button>
        )}
      </div>
    </aside>
  );
}

function SessionRow({ session, active }: { session: SessionItem; active: boolean }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const title = session.title?.trim() || "新对话";

  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const [deleteOpen, setDeleteOpen] = useState(false);

  const renameMutation = useMutation({
    mutationFn: (value: string) => renameSession(session.session_id, value),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      setRenameOpen(false);
      toast.success("已重命名会话");
    },
    onError: (error) => {
      toast.error(`重命名会话失败：${errorMessage(error)}`);
    },
  });

  const deleteMutation = useMutation({
    mutationFn: () => deleteSession(session.session_id),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: ["history", session.session_id] });
      void queryClient.invalidateQueries({ queryKey: ["sessions"] });
      setDeleteOpen(false);
      toast.success("会话已删除");
      if (active) navigate("/");
    },
    onError: (error) => {
      toast.error(`删除会话失败：${errorMessage(error)}`);
      setDeleteOpen(false);
    },
  });

  const openRename = () => {
    setRenameValue(title === "新对话" ? "" : title);
    setRenameOpen(true);
  };

  const saveRename = () => {
    const value = renameValue.trim();
    if (!value) {
      toast.info("请输入会话名称");
      return;
    }
    if (value === title) {
      setRenameOpen(false);
      return;
    }
    renameMutation.mutate(value);
  };

  return (
    <>
      <div
        className={cn(
          "group relative flex items-center rounded-md pr-1 transition-colors",
          active ? "nav-active" : "hover:bg-secondary/60",
        )}
      >
        <button
          type="button"
          onClick={() => navigate(`/chat/${session.session_id}`)}
          className="flex min-w-0 flex-1 items-center gap-2 px-2.5 py-2 text-left"
          title={title}
        >
          <span
            className={cn(
              "h-1.5 w-1.5 shrink-0 rounded-full",
              active ? "bg-primary" : "bg-transparent",
            )}
          />
          <span
            className={cn(
              "truncate text-[13px]",
              active ? "font-medium text-sage-ink" : "text-foreground/85",
            )}
          >
            {title}
          </span>
        </button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              className={cn(
                "inline-flex h-6 w-6 shrink-0 items-center justify-center rounded text-muted-foreground transition-opacity hover:bg-card hover:text-foreground focus:opacity-100",
                active ? "opacity-100" : "opacity-0 group-hover:opacity-100 data-[state=open]:opacity-100",
              )}
              aria-label="会话操作"
            >
              <MoreHorizontal className="h-3.5 w-3.5" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-36">
            <DropdownMenuItem onSelect={openRename}>
              <Pencil />
              重命名
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              onSelect={() => setDeleteOpen(true)}
              className="text-destructive focus:bg-red-50 focus:text-destructive [&_svg]:text-destructive"
            >
              <Trash2 />
              删除会话
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <Dialog open={renameOpen} onOpenChange={setRenameOpen}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle>重命名会话</DialogTitle>
            <DialogDescription>
              会话标题保存在服务端，刷新页面或更换浏览器后保持一致；不会修改历史对话正文。
            </DialogDescription>
          </DialogHeader>
          <Input
            value={renameValue}
            onChange={(event) => setRenameValue(event.target.value)}
            placeholder="输入会话名称（留空恢复默认标题）"
            maxLength={80}
            onKeyDown={(event) => {
              if (event.key === "Enter") saveRename();
            }}
            autoFocus
          />
          <p className="text-[11.5px] text-muted-foreground">
            创建于 {session.created_at ? formatDate(session.created_at) : "—"} · 会话 ID{" "}
            <span className="font-mono">{session.session_id.slice(0, 8)}</span>
          </p>
          <DialogFooter>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setRenameOpen(false)}
              disabled={renameMutation.isPending}
            >
              取消
            </Button>
            <Button
              size="sm"
              onClick={saveRename}
              disabled={renameMutation.isPending || !renameValue.trim()}
            >
              {renameMutation.isPending ? <Spinner className="h-3 w-3" /> : null}
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <ConfirmDialog
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        title="删除会话"
        description={
          <>
            <p>
              将删除会话「{title}」的全部消息、Run 记录与工具原文引用，且不可恢复。跨会话长期记忆不受影响。
            </p>
            {active && <p className="text-destructive/90">这是当前正在查看的会话。</p>}
          </>
        }
        confirmLabel="删除会话"
        loading={deleteMutation.isPending}
        onConfirm={() => deleteMutation.mutate()}
      />
    </>
  );
}
