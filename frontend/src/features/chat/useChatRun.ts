import { useCallback } from "react";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import type { ChatRequestOptions, ChatResult, RunInfo } from "@/types/api";
import { errorMessage } from "@/lib/errors";
import { truncate, uuid } from "@/lib/utils";
import { createSession, fetchRunReferences, getRun, getSessionHistory, streamChat } from "./api";
import { metaFromRun } from "./runMeta";
import { cloneRequestOptions, translateStreamError, useChatStore } from "./chatStore";

const controllers = new Map<string, AbortController>();

/** Abort every in-flight stream (used when the authenticated user/token changes). */
export function cancelActiveStreams() {
  for (const controller of controllers.values()) {
    controller.abort();
  }
  controllers.clear();
}

export type SendOptions = ChatRequestOptions;

const sleep = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms));

export function useChatRun(sessionId: string | null) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  /**
   * After a network break or abort, ask the backend whether the Run actually
   * committed. Never assume the answer was not saved just because SSE dropped.
   */
  const reconcileRun = useCallback(
    async (sid: string, runId: string) => {
      let run: RunInfo | null = null;
      for (let attempt = 0; attempt < 4; attempt += 1) {
        try {
          run = await getRun(runId);
        } catch {
          run = null;
        }
        if (run && run.status !== "running") break;
        if (attempt < 3) await sleep(600);
      }
      if (!run) return "unknown" as const;
      if (run.status === "completed") {
        const references = await fetchRunReferences(runId);
        const meta = metaFromRun(run, references);
        const store = useChatStore.getState();
        store.clearSessionTransient(sid);
        store.hydrateRun(sid, runId, meta);
        queryClient.setQueryData(["history", sid], await getSessionHistory(sid));
        void queryClient.invalidateQueries({ queryKey: ["sessions"] });
        if (
          meta.memoryUpdate?.status === "updated" ||
          meta.memoryUpdate?.status === "deleted"
        ) {
          void queryClient.invalidateQueries({ queryKey: ["memory-files"] });
        }
        if (meta.wikiUpdates?.length) {
          void queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
        }
        return "completed" as const;
      }
      return run.status;
    },
    [queryClient],
  );

  const runTurn = useCallback(
    async (sid: string, message: string, options: SendOptions = {}) => {
      const store = useChatStore.getState();
      if (store.streams[sid]) {
        toast.info("当前会话正在生成回答，请等待完成或先停止生成");
        return;
      }
      const requestId = uuid();
      const requestOptions = cloneRequestOptions(options);
      store.startStream(sid, message, requestId, requestOptions);
      const controller = new AbortController();
      controllers.set(sid, controller);

      let runId: string | null = null;
      let pendingDone: ChatResult | null = null;
      let pendingError: { error: string; run_id?: string } | null = null;

      try {
        const outcome = await streamChat({
          sessionId: sid,
          message,
          requestId,
          signal: controller.signal,
          retrieval: requestOptions?.retrieval,
          attachments: requestOptions?.attachments,
          handlers: {
            onStart: (payload) => {
              runId = payload.run_id;
              useChatStore.getState().setRunId(sid, payload);
            },
            onAgent: (payload) => useChatStore.getState().pushAgent(sid, payload),
            onTool: (payload) => useChatStore.getState().applyToolEvent(sid, payload),
            onDelta: (payload) => useChatStore.getState().appendDelta(sid, payload.text),
            onReset: () => useChatStore.getState().resetDelta(sid),
            onDone: (payload) => {
              pendingDone = payload;
              runId = payload.run_id;
            },
            onError: (payload) => {
              pendingError = payload;
              if (payload.run_id) runId = payload.run_id;
            },
          },
        });

        if (outcome === "aborted") {
          if (runId) {
            const status = await reconcileRun(sid, runId);
            if (status === "completed") return;
          }
          useChatStore.getState().abortStream(sid);
          return;
        }

        if (outcome === "error") {
          const payload = pendingError as { error: string; run_id?: string } | null;
          if (runId) {
            const status = await reconcileRun(sid, runId);
            if (status === "completed") return;
          }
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

        const refs = await fetchRunReferences(result.run_id);
        useChatStore.getState().completeRun(
          sid,
          result,
          { references: refs.supported ? refs.items : undefined, referencesSupported: refs.supported },
          queryClient,
        );
      } catch (error) {
        if ((error as Error)?.name === "AbortError" || controller.signal.aborted) {
          if (runId) {
            const status = await reconcileRun(sid, runId as string);
            if (status === "completed") return;
          }
          useChatStore.getState().abortStream(sid);
          return;
        }
        if (runId) {
          const status = await reconcileRun(sid, runId as string);
          if (status === "completed") return;
        }
        useChatStore.getState().failStream(sid, message, errorMessage(error));
      } finally {
        const current = controllers.get(sid);
        if (current === controller) controllers.delete(sid);
      }
    },
    [queryClient, reconcileRun],
  );

  const sendMessage = useCallback(
    async (message: string, options: SendOptions = {}): Promise<boolean> => {
      const text = message.trim();
      if (!text) return false;
      let sid = sessionId;
      try {
        if (!sid) {
          const created = await createSession();
          sid = created.session_id;
          queryClient.setQueryData<{ session_id: string; title?: string; created_at?: string }[]>(
            ["sessions"],
            (old) => [
              { session_id: sid as string, title: "", created_at: new Date().toISOString() },
              ...(old ?? []),
            ],
          );
          queryClient.setQueryData(["history", sid], []);
          navigate(`/chat/${sid}`);
          void queryClient.invalidateQueries({ queryKey: ["sessions"] });
        }
      } catch (error) {
        toast.error(errorMessage(error));
        return false;
      }
      await runTurn(sid, text, options);
      return true;
    },
    [navigate, queryClient, runTurn, sessionId],
  );

  const regenerate = useCallback(
    async (userMessage: string, options?: SendOptions) => {
      if (!sessionId) return;
      // Failed/aborted turns pass back their original retrieval options and
      // attachment IDs so retrying reproduces the same request semantics.
      await runTurn(sessionId, userMessage, options);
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
