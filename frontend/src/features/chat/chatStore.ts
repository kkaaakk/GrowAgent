import { create } from "zustand";
import type { QueryClient } from "@tanstack/react-query";
import type {
  ChatMessage,
  ChatRequestOptions,
  ChatResult,
  ChatStreamAgent,
  ChatStreamStart,
  ChatStreamTool,
  MemoryUpdateStats,
  ReferenceItem,
  UsageInfo,
  WikiUpdateItem,
} from "@/types/api";
import { translateBackendError } from "@/lib/errors";
import { uuid } from "@/lib/utils";

export interface ExecutionStep {
  id: string;
  kind: "agent" | "tool";
  agent?: string;
  previous?: string;
  name?: string;
  callId?: string;
  status: "running" | "done" | "failed";
  startedAt: number;
  endedAt?: number;
}

export interface TurnMeta {
  runId?: string;
  route?: string;
  agent?: string;
  elapsedMs?: number;
  usage?: UsageInfo;
  steps: ExecutionStep[];
  references?: ReferenceItem[];
  referencesSupported?: boolean;
  wikiUpdates?: WikiUpdateItem[];
  memoryUpdate?: MemoryUpdateStats | null;
  memoryReadChars?: number;
  wikiAutoSave?: boolean;
  wikiExplicitSave?: boolean;
  status: "streaming" | "done" | "error" | "aborted";
  error?: string;
}

export interface StreamState {
  sessionId: string;
  userMessage: string;
  requestId: string;
  /** Original request options; reused by retry for failed/aborted turns. */
  options?: ChatRequestOptions;
  assistantText: string;
  status: "streaming";
  meta: TurnMeta;
  startedAt: number;
}

export interface LocalTurn {
  id: string;
  userMessage: string;
  content: string;
  status: "error" | "aborted";
  error?: string;
  meta: TurnMeta;
  /** Original request options kept so retry behaves identically. */
  options?: ChatRequestOptions;
}

export interface CompleteRunExtras {
  references?: ReferenceItem[];
  referencesSupported?: boolean;
}

interface ChatStoreState {
  streams: Record<string, StreamState>;
  /** Stable metadata map: keyed by `run_id` for committed Runs, local turn id otherwise. */
  runMeta: Record<string, Record<string, TurnMeta>>;
  localTurns: Record<string, LocalTurn[]>;

  startStream: (
    sessionId: string,
    userMessage: string,
    requestId: string,
    options?: ChatRequestOptions,
  ) => void;
  setRunId: (sessionId: string, payload: ChatStreamStart) => void;
  pushAgent: (sessionId: string, payload: ChatStreamAgent) => void;
  applyToolEvent: (sessionId: string, payload: ChatStreamTool) => void;
  appendDelta: (sessionId: string, text: string) => void;
  resetDelta: (sessionId: string) => void;
  completeRun: (
    sessionId: string,
    result: ChatResult,
    extras: CompleteRunExtras,
    queryClient: QueryClient,
  ) => void;
  hydrateRun: (sessionId: string, runId: string, meta: TurnMeta) => void;
  failStream: (
    sessionId: string,
    userMessage: string,
    error: string,
    metaPatch?: Partial<TurnMeta>,
  ) => void;
  abortStream: (sessionId: string) => void;
  patchMeta: (sessionId: string, metaKey: string, patch: Partial<TurnMeta>) => void;
  clearSessionTransient: (sessionId: string) => void;
  resetAll: () => void;
}

function makeMeta(): TurnMeta {
  return { steps: [], status: "streaming" };
}

function getHistoryKey(sessionId: string) {
  return ["history", sessionId] as const;
}

export function cloneRequestOptions(
  options: ChatRequestOptions | undefined,
): ChatRequestOptions | undefined {
  if (!options) return undefined;
  const cloned: ChatRequestOptions = {};
  if (options.retrieval) cloned.retrieval = { ...options.retrieval };
  if (options.attachments?.length) cloned.attachments = [...options.attachments];
  return cloned;
}

export const useChatStore = create<ChatStoreState>((set, get) => ({
  streams: {},
  runMeta: {},
  localTurns: {},

  startStream: (sessionId, userMessage, requestId, options) => {
    const { streams, localTurns } = get();
    const current = streams[sessionId];
    if (current) return;
    set({
      streams: {
        ...streams,
        [sessionId]: {
          sessionId,
          userMessage,
          requestId,
          options: cloneRequestOptions(options),
          assistantText: "",
          status: "streaming",
          meta: makeMeta(),
          startedAt: Date.now(),
        },
      },
      // failed/aborted turns from earlier were never committed by the backend
      localTurns: { ...localTurns, [sessionId]: [] },
    });
  },

  setRunId: (sessionId, payload) => {
    const stream = get().streams[sessionId];
    if (!stream) return;
    set({
      streams: {
        ...get().streams,
        [sessionId]: { ...stream, meta: { ...stream.meta, runId: payload.run_id } },
      },
    });
  },

  pushAgent: (sessionId, payload) => {
    const stream = get().streams[sessionId];
    if (!stream) return;
    const steps = [
      ...stream.meta.steps,
      {
        id: uuid(),
        kind: "agent" as const,
        agent: payload.agent,
        previous: payload.previous,
        status: "done" as const,
        startedAt: Date.now(),
        endedAt: Date.now(),
      },
    ];
    set({
      streams: {
        ...get().streams,
        [sessionId]: { ...stream, meta: { ...stream.meta, steps } },
      },
    });
  },

  applyToolEvent: (sessionId, payload) => {
    const stream = get().streams[sessionId];
    if (!stream) return;
    const steps = [...stream.meta.steps];
    if (payload.status === "started") {
      steps.push({
        id: uuid(),
        kind: "tool",
        agent: payload.agent,
        name: payload.name,
        callId: payload.call_id,
        status: "running",
        startedAt: Date.now(),
      });
    } else {
      // Match by call_id, preferring the latest running step with the same tool.
      let index = -1;
      for (let i = steps.length - 1; i >= 0; i--) {
        const step = steps[i];
        if (
          step.kind === "tool" &&
          step.callId === payload.call_id &&
          step.name === payload.name &&
          step.status === "running"
        ) {
          index = i;
          break;
        }
      }
      if (index === -1) {
        for (let i = steps.length - 1; i >= 0; i--) {
          const step = steps[i];
          if (step.kind === "tool" && step.callId === payload.call_id) {
            index = i;
            break;
          }
        }
      }
      if (index !== -1) {
        steps[index] = {
          ...steps[index],
          status: payload.status === "returned" ? "done" : "failed",
          endedAt: Date.now(),
        };
      } else {
        // Terminal tool event without a start (e.g. stream joined late).
        steps.push({
          id: uuid(),
          kind: "tool",
          agent: payload.agent,
          name: payload.name,
          callId: payload.call_id,
          status: payload.status === "returned" ? "done" : "failed",
          startedAt: Date.now(),
          endedAt: Date.now(),
        });
      }
    }
    set({
      streams: {
        ...get().streams,
        [sessionId]: { ...stream, meta: { ...stream.meta, steps } },
      },
    });
  },

  appendDelta: (sessionId, text) => {
    const stream = get().streams[sessionId];
    if (!stream || !text) return;
    set({
      streams: {
        ...get().streams,
        [sessionId]: { ...stream, assistantText: stream.assistantText + text },
      },
    });
  },

  resetDelta: (sessionId) => {
    const stream = get().streams[sessionId];
    if (!stream) return;
    set({
      streams: {
        ...get().streams,
        [sessionId]: { ...stream, assistantText: "" },
      },
    });
  },

  completeRun: (sessionId, result, extras, queryClient) => {
    const stream = get().streams[sessionId];
    const usage = result.usage;
    const wikiUpdates = result.wiki_updates?.length ? result.wiki_updates : undefined;
    const memoryUpdate = usage?.memory?.update ?? null;
    const meta: TurnMeta = {
      ...(stream?.meta ?? makeMeta()),
      runId: result.run_id,
      route: result.route,
      agent: result.agent,
      elapsedMs: result.elapsed_ms,
      usage,
      references: extras.references,
      referencesSupported: extras.referencesSupported,
      wikiUpdates,
      memoryUpdate,
      memoryReadChars: usage?.memory?.read?.chars,
      wikiAutoSave: usage?.memory?.wiki?.auto_save,
      wikiExplicitSave: usage?.memory?.wiki?.explicit_save,
      status: "done",
    };

    // Update history cache optimistically; every message carries the stable
    // run_id, so refreshed server history resolves the same metadata entry.
    queryClient.setQueryData<ChatMessage[]>(getHistoryKey(sessionId), (old) => {
      const base = old ?? [];
      if (base.some((message) => message.run_id === result.run_id)) return base;
      return [
        ...base,
        {
          id: `u-${result.run_id}`,
          role: "user",
          content: stream?.userMessage ?? "",
          run_id: result.run_id,
        },
        {
          id: `a-${result.run_id}`,
          role: "assistant",
          content: result.answer,
          run_id: result.run_id,
        },
      ];
    });
    void queryClient.invalidateQueries({ queryKey: getHistoryKey(sessionId) });
    void queryClient.invalidateQueries({ queryKey: ["sessions"] });

    const memoryChanged =
      memoryUpdate?.status === "updated" || memoryUpdate?.status === "deleted";
    if (memoryChanged) {
      void queryClient.invalidateQueries({ queryKey: ["memory-files"] });
    }
    if (wikiUpdates?.length) {
      void queryClient.invalidateQueries({ queryKey: ["wiki-pages"] });
      wikiUpdates.forEach((update) => {
        void queryClient.invalidateQueries({ queryKey: ["wiki-page", update.path] });
      });
    }

    const { [sessionId]: _removed, ...restStreams } = get().streams;
    set({
      streams: restStreams,
      runMeta: {
        ...get().runMeta,
        [sessionId]: { ...(get().runMeta[sessionId] ?? {}), [result.run_id]: meta },
      },
    });
  },

  hydrateRun: (sessionId, runId, meta) => {
    const current = get().runMeta[sessionId]?.[runId];
    if (current && current.status !== "error") return;
    set({
      runMeta: {
        ...get().runMeta,
        [sessionId]: { ...(get().runMeta[sessionId] ?? {}), [runId]: meta },
      },
    });
  },

  failStream: (sessionId, userMessage, error, metaPatch) => {
    const stream = get().streams[sessionId];
    const turnId = uuid();
    const meta: TurnMeta = {
      ...(stream?.meta ?? makeMeta()),
      ...metaPatch,
      status: "error",
      error,
    };
    const turn: LocalTurn = {
      id: turnId,
      userMessage: stream?.userMessage ?? userMessage,
      content: "",
      status: "error",
      error,
      meta,
      options: cloneRequestOptions(stream?.options),
    };
    const { [sessionId]: _removed, ...restStreams } = get().streams;
    const existing = (get().localTurns[sessionId] ?? []).filter(
      (t) => t.userMessage !== turn.userMessage,
    );
    set({
      streams: restStreams,
      localTurns: { ...get().localTurns, [sessionId]: [...existing, turn] },
      runMeta: {
        ...get().runMeta,
        [sessionId]: { ...(get().runMeta[sessionId] ?? {}), [turnId]: meta },
      },
    });
  },

  abortStream: (sessionId) => {
    const stream = get().streams[sessionId];
    if (!stream) return;
    const turnId = uuid();
    const meta: TurnMeta = {
      ...stream.meta,
      status: "aborted",
      elapsedMs: Date.now() - stream.startedAt,
    };
    const turn: LocalTurn = {
      id: turnId,
      userMessage: stream.userMessage,
      content: stream.assistantText,
      status: "aborted",
      meta,
      options: cloneRequestOptions(stream.options),
    };
    const { [sessionId]: _removed, ...restStreams } = get().streams;
    set({
      streams: restStreams,
      localTurns: {
        ...get().localTurns,
        [sessionId]: [...(get().localTurns[sessionId] ?? []), turn],
      },
      runMeta: {
        ...get().runMeta,
        [sessionId]: { ...(get().runMeta[sessionId] ?? {}), [turnId]: meta },
      },
    });
  },

  patchMeta: (sessionId, metaKey, patch) => {
    const sessionMeta = get().runMeta[sessionId];
    if (!sessionMeta || !sessionMeta[metaKey]) return;
    set({
      runMeta: {
        ...get().runMeta,
        [sessionId]: {
          ...sessionMeta,
          [metaKey]: { ...sessionMeta[metaKey], ...patch },
        },
      },
    });
  },

  clearSessionTransient: (sessionId) => {
    const { [sessionId]: _removed, ...restStreams } = get().streams;
    set({ streams: restStreams });
  },

  resetAll: () => {
    set({ streams: {}, runMeta: {}, localTurns: {} });
  },
}));

export function translateStreamError(raw: string): string {
  if (!raw) return "Agent 执行失败";
  return translateBackendError(raw);
}

export function resolveMeta(
  state: Pick<ChatStoreState, "streams" | "runMeta">,
  sessionId: string,
  metaKey: string,
): TurnMeta | null {
  if (metaKey === "stream") return state.streams[sessionId]?.meta ?? null;
  return state.runMeta[sessionId]?.[metaKey] ?? null;
}

export function citedReferenceCount(meta: TurnMeta | null | undefined): number {
  if (!meta?.referencesSupported || !meta.references) return 0;
  return meta.references.filter((item) => item.cited === true).length;
}
