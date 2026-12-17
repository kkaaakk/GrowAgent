import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleAlert, Eye, EyeOff, PlugZap } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/shared/StateViews";
import { API_BASE, getStoredToken, hasEnvToken, setStoredToken, USE_MOCKS } from "@/api/config";
import { checkHealth } from "@/api/system";
import { errorMessage } from "@/lib/errors";
import { useUiStore } from "@/stores/uiStore";

const PENDING_ITEMS = [
  "会话重命名：后端暂无 PATCH /sessions/{id}，显示名仅保存在本地浏览器",
  "Memory 管理：后端尚无读取 / 编辑 / 清除接口，真实模式下页面显示「待联调」",
  "引用来源详情：SSE tool 事件不含引用标题与摘录，证据查询接口待后端补充",
  "按次检索开关：/chat 仅接受 session_id / request_id / message / stream，检索由服务端配置",
  "附件上传：对话接口暂不支持附件，当前复用 POST /knowledge/documents 进入个人资料检索",
  "Wiki 长页面：GET /wiki/pages/{path} 默认最多返回 6000 字符，超长页面暂不可编辑",
];

export function SettingsDialog() {
  const open = useUiStore((state) => state.settingsOpen);
  const setOpen = useUiStore((state) => state.setSettingsOpen);
  const queryClient = useQueryClient();
  const [token, setToken] = useState("");
  const [showToken, setShowToken] = useState(false);
  const [testing, setTesting] = useState(false);
  const [health, setHealth] = useState<{ ok: boolean; message: string } | null>(null);

  useEffect(() => {
    if (open) {
      setToken(getStoredToken());
      setHealth(null);
    }
  }, [open]);

  const save = () => {
    setStoredToken(token.trim());
    void queryClient.invalidateQueries();
    toast.success(token.trim() ? "已保存 API Token" : "已清除本地 Token（将使用环境变量配置）");
    setOpen(false);
  };

  const testConnection = async () => {
    setTesting(true);
    setHealth(null);
    try {
      const result = await checkHealth();
      setHealth({
        ok: result.status === "ok",
        message: result.status === "ok" ? "连接正常：GET /health 返回 ok" : `异常响应：${result.status}`,
      });
    } catch (error) {
      setHealth({ ok: false, message: errorMessage(error) });
    } finally {
      setTesting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>设置</DialogTitle>
          <DialogDescription>
            前端通过可配置的 API 前缀连接 GrowAgent 后端；本地开发由 Vite 代理转发。
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          <section className="rounded-lg border border-border/80 bg-secondary/30 p-3">
            <div className="flex items-center justify-between gap-3">
              <div>
                <p className="text-[12.5px] font-medium text-foreground">数据模式</p>
                <p className="mt-0.5 text-[12px] text-muted-foreground">
                  {USE_MOCKS
                    ? "当前构建启用了 VITE_USE_MOCKS=true：所有数据来自开发环境 Mock，仅用于界面与交互演示，不代表真实后端结果。"
                    : "当前为真实后端模式：请求发送到下方 API 前缀，页面顶栏显示「真实后端」。"}
                </p>
              </div>
              <span
                className={
                  USE_MOCKS
                    ? "shrink-0 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-1 text-[11px] font-medium text-amber-900"
                    : "shrink-0 rounded-md border border-border bg-card px-2 py-1 text-[11px] font-medium text-sage-ink"
                }
              >
                {USE_MOCKS ? "Mock 演示" : "真实后端"}
              </span>
            </div>
          </section>

          <section className="space-y-2">
            <label className="block text-[12.5px] font-medium text-foreground" htmlFor="api-base">
              API 前缀
            </label>
            <div className="flex h-9 items-center rounded-md border border-input bg-secondary/50 px-3 font-mono text-[12px] text-muted-foreground">
              {API_BASE}
              <span className="ml-2 text-[11px] text-muted-foreground/70">
                （由环境变量 VITE_API_BASE_URL 配置）
              </span>
            </div>
            <label className="block pt-1 text-[12.5px] font-medium text-foreground" htmlFor="api-token">
              Bearer Token
            </label>
            <div className="relative">
              <Input
                id="api-token"
                type={showToken ? "text" : "password"}
                value={token}
                onChange={(event) => setToken(event.target.value)}
                placeholder={
                  hasEnvToken() ? "已通过 VITE_API_TOKEN 提供，可留空" : "输入 POR_API_TOKENS 中分配给你的 token"
                }
                className="pr-9 font-mono text-[12.5px]"
                autoComplete="off"
              />
              <button
                type="button"
                className="absolute right-2 top-1/2 -translate-y-1/2 rounded p-1 text-muted-foreground hover:text-foreground"
                onClick={() => setShowToken((value) => !value)}
                aria-label={showToken ? "隐藏 Token" : "显示 Token"}
              >
                {showToken ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>
            <p className="text-[11.5px] leading-relaxed text-muted-foreground">
              Token 仅保存在当前浏览器的 localStorage 中，随请求头 Authorization: Bearer 发送。
            </p>
            <div className="flex items-center gap-2 pt-1">
              <Button variant="outline" size="sm" onClick={() => void testConnection()} disabled={testing}>
                {testing ? <Spinner className="h-3.5 w-3.5" /> : <PlugZap className="h-3.5 w-3.5" />}
                测试连接
              </Button>
              {health && (
                <span
                  className={
                    health.ok
                      ? "inline-flex items-center gap-1 text-[12px] text-sage-ink"
                      : "inline-flex items-center gap-1 text-[12px] text-destructive"
                  }
                >
                  {health.ok ? (
                    <CheckCircle2 className="h-3.5 w-3.5" />
                  ) : (
                    <CircleAlert className="h-3.5 w-3.5" />
                  )}
                  {health.message}
                </span>
              )}
            </div>
          </section>

          <section className="space-y-1.5">
            <p className="text-[12.5px] font-medium text-foreground">待联调事项（前端已做适配）</p>
            <ul className="space-y-1 text-[11.5px] leading-relaxed text-muted-foreground">
              {PENDING_ITEMS.map((item) => (
                <li key={item} className="flex gap-1.5">
                  <span className="mt-[7px] h-1 w-1 shrink-0 rounded-full bg-muted-foreground/60" />
                  <span>{item}</span>
                </li>
              ))}
            </ul>
            <p className="pt-1 text-[11px] text-muted-foreground/80">
              完整接口清单与联调说明见前端文档 docs/API_INTEGRATION.md。
            </p>
          </section>
        </div>

        <DialogFooter>
          <Button variant="outline" size="sm" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button size="sm" onClick={save}>
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
