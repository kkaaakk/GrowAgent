import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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
import { Switch } from "@/components/ui/primitives";
import { Spinner } from "@/components/shared/StateViews";
import {
  API_BASE,
  PROXY_AUTH,
  getStoredToken,
  hasEnvToken,
  setStoredToken,
  USE_MOCKS,
} from "@/api/config";
import { checkHealth } from "@/api/system";
import { errorMessage } from "@/lib/errors";
import { useUiStore } from "@/stores/uiStore";
import { useChatStore } from "@/features/chat/chatStore";
import { cancelActiveStreams } from "@/features/chat/useChatRun";
import { getWikiSettings, updateWikiSettings } from "@/features/wiki/api";

export function SettingsDialog() {
  const open = useUiStore((state) => state.settingsOpen);
  const setOpen = useUiStore((state) => state.setSettingsOpen);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [token, setToken] = useState("");
  const [showToken, setShowToken] = useState(false);
  const [testing, setTesting] = useState(false);
  const [health, setHealth] = useState<{ ok: boolean; message: string } | null>(null);

  const wikiSettingsQuery = useQuery({
    queryKey: ["wiki-settings"],
    queryFn: getWikiSettings,
    enabled: open,
    staleTime: 10_000,
  });
  const wikiSettingsMutation = useMutation({
    mutationFn: (autoSave: boolean) => updateWikiSettings(autoSave),
    onSuccess: (data) => {
      queryClient.setQueryData(["wiki-settings"], data);
      toast.success(data.wiki_auto_save ? "已开启 Wiki 自动沉淀" : "已关闭 Wiki 自动沉淀");
    },
    onError: (error) => toast.error(`更新自动沉淀设置失败：${errorMessage(error)}`),
  });

  useEffect(() => {
    if (open) {
      if (!PROXY_AUTH) setToken(getStoredToken());
      setHealth(null);
    }
  }, [open]);

  const save = () => {
    const nextToken = token.trim();
    const previousToken = getStoredToken();
    if (nextToken !== previousToken) {
      // Switching identity must not leak streams, cached queries or Run metadata.
      cancelActiveStreams();
      useChatStore.getState().resetAll();
      queryClient.clear();
      setStoredToken(nextToken);
      setOpen(false);
      navigate("/");
      toast.success(nextToken ? "已保存 API Token 并切换身份，缓存已清空" : "已清除本地 Token，缓存已清空");
      return;
    }
    setOpen(false);
    toast.success(nextToken ? "Token 未变更" : "已清除本地 Token");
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
            {PROXY_AUTH ? "访问身份由服务器验证。" : "配置后端连接与 Agent 行为。"}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-4">
          <section className="rounded-lg border border-border/80 bg-secondary/30 p-3">
            <div className="flex items-center justify-between gap-3">
              <div>
                <p className="text-[12.5px] font-medium text-foreground">数据模式</p>
                <p className="mt-0.5 text-[12px] leading-relaxed text-muted-foreground">
                  {USE_MOCKS
                    ? "当前构建启用了 VITE_USE_MOCKS=true：所有数据来自开发环境 Mock，仅用于界面与交互演示，不代表真实后端结果。"
                    : "会话、Wiki 与 Memory 保存到服务器。检索功能以当前服务配置为准。"}
                </p>
              </div>
              <span
                className={
                  USE_MOCKS
                    ? "shrink-0 rounded-md border border-amber-300/70 bg-amber-50 px-2 py-1 text-[11px] font-medium text-amber-900"
                    : "shrink-0 rounded-md border border-border bg-card px-2 py-1 text-[11px] font-medium text-sage-ink"
                }
              >
                {USE_MOCKS ? "Mock 演示" : "真实服务"}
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
            {!PROXY_AUTH && (
              <>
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
                      hasEnvToken() ? "已通过开发环境 VITE_API_TOKEN 提供，可留空" : "输入 POR_API_TOKENS 中分配给你的 token"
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
                  Token 仅保存在当前浏览器的 localStorage 中，并随请求头 Authorization: Bearer 发送；同一浏览器下的其他脚本可读取它，
                  请勿在公共设备上保存生产凭据。VITE_API_TOKEN 仅作为本地开发便利配置，生产构建不会打包该变量；后端密钥与模型 API Key 只配置在服务端。
                  保存新的 Token 会中止当前生成、清空前端缓存并回到首页，避免不同用户的数据混用。
                </p>
              </>
            )}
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

          <section className="rounded-lg border border-border/80 p-3">
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0">
                <p className="text-[12.5px] font-medium text-foreground">Wiki 自动沉淀</p>
                <p className="mt-0.5 text-[11.5px] leading-relaxed text-muted-foreground">
                  开启后，Agent 在对话中形成值得长期复用的学习总结、确定方案或复盘时，会自主创建或更新 Wiki 页面；
                  关闭后，只有你本轮明确要求保存时才会写入。
                </p>
              </div>
              {wikiSettingsQuery.isLoading ? (
                <Spinner className="h-4 w-4 text-muted-foreground" />
              ) : wikiSettingsQuery.isError ? (
                <Button variant="outline" size="xs" onClick={() => void wikiSettingsQuery.refetch()}>
                  重试
                </Button>
              ) : (
                <Switch
                  checked={wikiSettingsQuery.data?.wiki_auto_save ?? true}
                  disabled={wikiSettingsMutation.isPending}
                  onCheckedChange={(checked) => wikiSettingsMutation.mutate(checked)}
                  aria-label="Wiki 自动沉淀"
                />
              )}
            </div>
          </section>
        </div>

        <DialogFooter>
          <Button variant="outline" size="sm" onClick={() => setOpen(false)}>
            {PROXY_AUTH ? "关闭" : "取消"}
          </Button>
          {!PROXY_AUTH && <Button size="sm" onClick={save}>
            保存
          </Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
