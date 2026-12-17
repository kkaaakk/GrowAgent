import { useEffect, useMemo } from "react";
import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, Sprout } from "lucide-react";
import { toast } from "sonner";
import { ApiError, errorMessage } from "@/lib/errors";
import { resolveReferenceId } from "@/lib/citations";
import { Button } from "@/components/ui/button";
import { ErrorState, PageLoading } from "@/components/shared/StateViews";
import { useUiStore, type RunDetailTab } from "@/stores/uiStore";
import { Composer, type ComposerSendOptions } from "./Composer";
import { MessageList } from "./MessageList";
import type { ChatMessage } from "@/types/api";
import { getSessionHistory } from "./api";
import { useChatStore, type LocalTurn, type TurnMeta } from "./chatStore";
import { fetchRunMeta } from "./runMeta";
import { useChatRun } from "./useChatRun";

const SUGGESTIONS = [
  { label: "用篮球例子讲讲条件概率", prompt: "我是统计学专业大三学生，喜欢用篮球举例。请教我条件概率。" },
  {
    label: "结合我的资料分析岗位准备重点",
    prompt: "结合我的个人资料，帮我分析数据分析实习岗位需要重点准备什么？",
  },
  { label: "把学习总结沉淀到 Wiki", prompt: "请把这次条件概率的学习总结沉淀到成长 Wiki 里。" },
];

const EMPTY_TURNS: LocalTurn[] = [];
const EMPTY_META: Record<string, TurnMeta> = {};
const EMPTY_MESSAGES: ChatMessage[] = [];

function HeroGreeting() {
  return (
    <div className="mb-7 flex flex-col items-center text-center">
      <div className="mb-4 flex h-10 w-10 items-center justify-center rounded-xl bg-primary text-primary-foreground shadow-sm">
        <Sprout className="h-5 w-5" />
      </div>
      <h1 className="text-balance text-[25px] font-semibold tracking-tight text-foreground sm:text-[27px]">
        有什么想一起推进的？
      </h1>
      <p className="mt-2 max-w-md text-[13.5px] leading-relaxed text-muted-foreground">
        学习、项目与职业发展都可以从这里开始。GrowAgent 会参考你的个人资料、成长 Wiki 与长期记忆来回答。
      </p>
    </div>
  );
}

function EmptyConversation({
  onSend,
  onStop,
  isStreaming,
}: {
  onSend: (message: string, options?: ComposerSendOptions) => Promise<boolean>;
  onStop: () => void;
  isStreaming: boolean;
}) {
  return (
    <div className="flex h-full flex-col items-center justify-center overflow-y-auto px-4 py-10">
      <div className="flex w-full flex-col items-center">
        <HeroGreeting />
        <Composer
          variant="hero"
          autoFocus
          onSend={onSend}
          onStop={onStop}
          isStreaming={isStreaming}
        />
        <div className="mt-5 flex max-w-[760px] flex-wrap items-center justify-center gap-2">
          {SUGGESTIONS.map((item) => (
            <button
              key={item.label}
              type="button"
              onClick={() => void onSend(item.prompt)}
              className="rounded-full border border-border bg-card/70 px-3 py-1.5 text-[12.5px] text-muted-foreground transition-colors hover:border-primary/35 hover:text-foreground"
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}

export function ChatPage() {
  const { sessionId } = useParams<{ sessionId: string }>();
  const activeSessionId = sessionId ?? null;
  const { sendMessage, regenerate, stop, isStreaming } = useChatRun(activeSessionId);

  const stream = useChatStore((state) =>
    activeSessionId ? state.streams[activeSessionId] : undefined,
  );
  const localTurns = useChatStore((state) =>
    activeSessionId ? (state.localTurns[activeSessionId] ?? EMPTY_TURNS) : EMPTY_TURNS,
  );
  const metaMap = useChatStore((state) =>
    activeSessionId ? (state.runMeta[activeSessionId] ?? EMPTY_META) : EMPTY_META,
  );

  const historyQuery = useQuery({
    queryKey: ["history", activeSessionId],
    queryFn: () => getSessionHistory(activeSessionId as string),
    enabled: Boolean(activeSessionId),
    staleTime: 10_000,
    retry: 1,
  });

  const history = useMemo(() => historyQuery.data ?? EMPTY_MESSAGES, [historyQuery.data]);

  // Restore Run metadata (references / trace / usage / wiki & memory updates)
  // for committed historical answers, keyed by stable run_id rather than index.
  useEffect(() => {
    if (!activeSessionId) return;
    const existing = useChatStore.getState().runMeta[activeSessionId] ?? {};
    const missing = Array.from(
      new Set(
        history
          .filter((message) => message.role === "assistant" && message.run_id)
          .map((message) => message.run_id as string),
      ),
    ).filter((runId) => !existing[runId]);
    if (missing.length === 0) return;
    let cancelled = false;
    void (async () => {
      for (const runId of missing) {
        const meta = await fetchRunMeta(runId);
        if (cancelled) return;
        if (meta) useChatStore.getState().hydrateRun(activeSessionId, runId, meta);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [history, activeSessionId]);

  if (!activeSessionId) {
    return <EmptyConversation onSend={sendMessage} onStop={stop} isStreaming={isStreaming} />;
  }

  const historyError = historyQuery.error ? errorMessage(historyQuery.error) : null;
  const isNotFound =
    historyQuery.error instanceof ApiError && historyQuery.error.status === 404;

  if (isNotFound) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-4 px-6 text-center">
        <p className="text-[15px] font-medium text-foreground">该会话不存在或已被删除</p>
        <p className="text-[13px] text-muted-foreground">
          {historyError} · 会话可能已在其他窗口删除
        </p>
        <Button asChild size="sm">
          <Link to="/">
            <ArrowLeft className="h-3.5 w-3.5" />
            返回新对话
          </Link>
        </Button>
      </div>
    );
  }

  if (historyQuery.isLoading && history.length === 0 && !stream) {
    return <PageLoading label="正在加载历史消息…" />;
  }

  if (historyQuery.isError && history.length === 0) {
    return (
      <div className="flex h-full items-center justify-center p-6">
        <ErrorState
          message={historyError ?? "加载会话失败"}
          onRetry={() => void historyQuery.refetch()}
        />
      </div>
    );
  }

  const isEmptyConversation =
    !historyQuery.isLoading && history.length === 0 && !stream && localTurns.length === 0;

  if (isEmptyConversation) {
    return <EmptyConversation onSend={sendMessage} onStop={stop} isStreaming={isStreaming} />;
  }

  const openDetail = (
    metaKey: string,
    tab: RunDetailTab,
    focusRef?: string,
  ) => {
    useUiStore
      .getState()
      .openRunDetail({ sessionId: activeSessionId, metaKey, tab, focusRef });
  };

  const handleCitationClick = (metaKey: string | undefined, token: string) => {
    if (!metaKey) return;
    const meta = metaKey === "stream" ? stream?.meta : metaMap[metaKey];
    const refId = resolveReferenceId(token, meta?.references);
    if (!refId) {
      toast.info("该引用标识未匹配到本轮已验证来源，已忽略。");
      return;
    }
    openDetail(metaKey, "sources", refId);
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <MessageList
        sessionId={activeSessionId}
        messages={history}
        historyLoading={historyQuery.isLoading}
        historyError={null}
        onRetryHistory={() => void historyQuery.refetch()}
        stream={stream}
        localTurns={localTurns}
        metaMap={metaMap}
        onRegenerate={(message, options) => void regenerate(message, options)}
        onOpenDetail={openDetail}
        onCitationClick={handleCitationClick}
        regenerateDisabled={isStreaming}
      />
      <div className="shrink-0 px-4 pb-3 pt-1 sm:px-6">
        <div className="flex w-full justify-center">
          <Composer
            variant="docked"
            autoFocus
            onSend={sendMessage}
            onStop={stop}
            isStreaming={isStreaming}
          />
        </div>
      </div>
    </div>
  );
}
