import { useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import type { ChatResult } from "@/types/api";
import { USE_MOCKS } from "@/api/config";
import { errorMessage } from "@/lib/errors";
import { truncate, uuid } from "@/lib/utils";
import { createSession, streamChat } from "./api";
import { fetchRunReferences } from "./referencesApi";
import { listWikiPages } from "@/features/wiki/api";
import {
  translateStreamError,
  useChatStore,
  type WikiUpdateItem,
} from "./chatStore";

const controllers = new Map<string, AbortController>();

const WIKI_WRITE_TOOLS = new Set(["write_file", "edit_file"]);
const RETRIEVAL_TOOLS = new Set(["search_knowledge", "read_document", "web_search", "tavily_search"]);

export function useChatRun(sessionId: string | null) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const runTurn = useCallback(
    async (sid: string, message: string) => {
      const store = useChatStore.getState();
      if (store.streams[sid]) {
        toast.info("当前会话正在生成回答，请等待完成或先停止生成");
        return;
      }
      const requestId = uuid();
      store.startStream(sid, message, requestId);
      const controller = new AbortController();
      controllers.set(sid, controller);

      // Snapshot wiki metadata before the run so real tool calls can be diffed
      // afterwards without inventing a dedicated Wiki-update SSE event.
      const beforeWikiPromise = listWikiPages()
        .then((res) => new Map(res.items.map((item) => [item.path, `${item.updated_at}|${item.size}|${item.created_at}`])))
        .catch(() => null);

      let wikiWriteSeen = false;
      let retrievalSeen = false;
      let pendingDone: ChatResult | null = null;
      let pendingError: { error: string; run_id?: string } | null = null;

      try {
        const outcome = await streamChat({
          sessionId: sid,
          message,
          requestId,
          signal: controller.signal,
          handlers: {
            onStart: (payload) => useChatStore.getState().setRunId(sid, payload),
            onAgent: (payload) => useChatStore.getState().pushAgent(sid, payload),
            onTool: (payload) => {
              if (WIKI_WRITE_TOOLS.has(payload.name)) wikiWriteSeen = true;
              if (RETRIEVAL_TOOLS.has(payload.name)) retrievalSeen = true;
              useChatStore.getState().applyToolEvent(sid, payload);
            },
            onDelta: (payload) => useChatStore.getState().appendDelta(sid, payload.text),
            onReset: () => useChatStore.getState().resetDelta(sid),
            onDone: (payload) => {
              pendingDone = payload;
            },
            onError: (payload) => {
              pendingError = payload;
            },
          },
        });

        if (outcome === "aborted") {
          useChatStore.getState().abortStream(sid);
          return;
        }

        if (outcome === "error") {
          const payload = pendingError as { error: string; run_id?: string } | null;
          const raw = payload?.error ?? "Agent 执行失败";
          const suffix = payload?.run_id ? `（Run ${payload.run_id.slice(0, 8)}）` : "";
          useChatStore
            .getState()
            .failStream(sid, message, `${translateStreamError(raw)}${suffix}`);
          return;
        }

        const result = pendingDone as ChatResult | null;
        if (!result) {
          useChatStore.getState().failStream(sid, message, "流式响应结束但未收到完整结果");
          return;
        }

        let wikiUpdates: WikiUpdateItem[] | undefined;
        if (wikiWriteSeen) {
          const before = await beforeWikiPromise;
          if (before) {
            try {
              const after = await listWikiPages();
              wikiUpdates = after.items
                .filter((item) => before.get(item.path) !== `${item.updated_at}|${item.size}|${item.created_at}`)
                .map((item) => ({
                  path: item.path,
                  title: item.title,
                  action: before.has(item.path) ? ("updated" as const) : ("created" as const),
                }));
            } catch {
              wikiUpdates = undefined;
            }
          }
        }

        let references;
        let referencesSupported = false;
        if (USE_MOCKS && result.run_id) {
          const refs = await fetchRunReferences(result.run_id);
          references = refs.items;
          referencesSupported = refs.supported;
        } else if (retrievalSeen) {
          referencesSupported = false;
        }

        useChatStore
          .getState()
          .completeRun(
            sid,
            result,
            { wikiUpdates, references, referencesSupported, wikiWriteDetected: wikiWriteSeen },
            queryClient,
          );
        if (wikiUpdates && wikiUpdates.length > 0) {
          void queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
          wikiUpdates.forEach((update) => {
            void queryClient.invalidateQueries({ queryKey: ["wiki-page", update.path] });
          });
        }
      } catch (error) {
        if ((error as Error)?.name === "AbortError" || controller.signal.aborted) {
          useChatStore.getState().abortStream(sid);
          return;
        }
        useChatStore.getState().failStream(sid, message, errorMessage(error));
      } finally {
        const current = controllers.get(sid);
        if (current === controller) controllers.delete(sid);
      }
    },
    [queryClient],
  );

  const sendMessage = useCallback(
    async (message: string): Promise<boolean> => {
      const text = message.trim();
      if (!text) return false;
      let sid = sessionId;
      try {
        if (!sid) {
          const created = await createSession();
          sid = created.session_id;
          queryClient.setQueryData<{ session_id: string; created_at?: string }[]>(
            ["sessions"],
            (old) => [{ session_id: sid as string, created_at: new Date().toISOString() }, ...(old ?? [])],
          );
          queryClient.setQueryData(["history", sid], []);
          navigate(`/chat/${sid}`);
          void queryClient.invalidateQueries({ queryKey: ["sessions"] });
        }
      } catch (error) {
        toast.error(errorMessage(error));
        return false;
      }
      await runTurn(sid, text);
      return true;
    },
    [navigate, queryClient, runTurn, sessionId],
  );

  const regenerate = useCallback(
    async (userMessage: string) => {
      if (!sessionId) return;
      await runTurn(sessionId, userMessage);
    },
    [runTurn, sessionId],
  );

  const stop = useCallback(() => {
    if (!sessionId) return;
    const controller = controllers.get(sessionId);
    if (controller) controller.abort();
  }, [sessionId]);

  const isStreaming = useChatStore((state) =>
    sessionId ? Boolean(state.streams[sessionId]) : false,
  );

  return {
    sendMessage,
    regenerate,
    stop,
    isStreaming,
    describeMessage: truncate,
  };
}
