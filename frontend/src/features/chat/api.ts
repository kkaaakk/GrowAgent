import type {
  ChatMessage,
  ChatResult,
  ChatStreamAgent,
  ChatStreamDelta,
  ChatStreamError,
  ChatStreamStart,
  ChatStreamTool,
  ReferenceItem,
  RunInfo,
  RunReferencesResponse,
  SessionItem,
} from "@/types/api";
import { apiFetch, apiJson, apiVoid } from "@/api/client";
import { USE_MOCKS } from "@/api/config";
import { ApiError, toApiError } from "@/lib/errors";
import { parseFrameJson, SseParser } from "@/lib/sse";

export async function listSessions(): Promise<SessionItem[]> {
  return apiJson<SessionItem[]>("/sessions");
}

export async function createSession(): Promise<{ session_id: string; title?: string }> {
  return apiJson<{ session_id: string; title?: string }>("/sessions", { method: "POST" });
}

export async function renameSession(sessionId: string, title: string): Promise<SessionItem> {
  return apiJson<SessionItem>(`/sessions/${encodeURIComponent(sessionId)}`, {
    method: "PATCH",
    body: { title },
  });
}

export async function getSessionHistory(sessionId: string): Promise<ChatMessage[]> {
  return apiJson<ChatMessage[]>(`/sessions/${encodeURIComponent(sessionId)}/history`);
}

export async function deleteSession(sessionId: string): Promise<void> {
  return apiVoid(`/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" });
}

export async function getRun(runId: string): Promise<RunInfo> {
  return apiJson<RunInfo>(`/runs/${encodeURIComponent(runId)}`);
}

export async function fetchRunReferences(runId: string): Promise<RunReferencesResponse> {
  try {
    const data = await apiJson<RunReferencesResponse>(
      `/runs/${encodeURIComponent(runId)}/references`,
    );
    return {
      run_id: data.run_id ?? runId,
      supported: data.supported !== false,
      items: Array.isArray(data.items) ? data.items : [],
      retrieved_count: data.retrieved_count,
      cited_count: data.cited_count,
      invalid_citations: data.invalid_citations,
      mock: data.mock,
    };
  } catch {
    return { run_id: runId, supported: false, items: [] };
  }
}

export function citedReferences(refs: ReferenceItem[] | undefined): ReferenceItem[] {
  return (refs ?? []).filter((item) => item.cited === true);
}

export interface ChatRequestOptions {
  retrieval?: { web: boolean; personal: boolean };
  attachments?: string[];
}

export interface ChatStreamHandlers {
  onStart?: (payload: ChatStreamStart) => void;
  onAgent?: (payload: ChatStreamAgent) => void;
  onTool?: (payload: ChatStreamTool) => void;
  onDelta?: (payload: ChatStreamDelta) => void;
  onReset?: () => void;
  onDone?: (payload: ChatResult) => void;
  onError?: (payload: ChatStreamError) => void;
}

export type StreamOutcome = "done" | "error" | "aborted";

/**
 * POST /chat with stream=true. Parses SSE frames from the fetch body.
 *
 * Contract notes (see docs/API_INTEGRATION.md):
 * - Text deltas append to the current preview; `reset` clears the preview when
 *   the model emitted a preamble before a tool call.
 * - `done.answer` replaces the preview; `error` is a terminal frame.
 * - `options.retrieval` asks the backend to allow or disallow personal/web
 *   retrieval for this Run; `attachments` links uploaded document IDs to it.
 * - Aborting the fetch disconnects the HTTP request. The real backend cancels
 *   the Run when the client disconnects.
 */
export async function streamChat(options: {
  sessionId: string;
  message: string;
  requestId: string;
  signal?: AbortSignal;
  retrieval?: { web: boolean; personal: boolean };
  attachments?: string[];
  handlers: ChatStreamHandlers;
}): Promise<StreamOutcome> {
  const { sessionId, message, requestId, signal, handlers } = options;
  const body: Record<string, unknown> = {
    session_id: sessionId,
    request_id: requestId,
    message,
    stream: true,
  };
  if (options.retrieval) body.options = { retrieval: options.retrieval };
  if (options.attachments?.length) body.attachments = options.attachments;
  const response = await apiFetch("/chat", {
    method: "POST",
    headers: { Accept: "text/event-stream" },
    body,
    signal,
  });

  if (!response.ok) {
    let payload: unknown = null;
    try {
      const text = await response.text();
      payload = text ? JSON.parse(text) : null;
    } catch {
      payload = null;
    }
    throw toApiError(response.status, payload);
  }
  if (!response.body) {
    // Mock or older browsers may not expose a stream; fall back to full body.
    const text = await response.text();
    const parser = new SseParser();
    const frames = [...parser.push(text), ...parser.flush()];
    return dispatchFrames(frames, handlers);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SseParser();
  let terminal: "done" | "error" | null = null;
  let startedRunId: string | null = null;

  const handleFrame = (frame: { event: string; data: string }): boolean => {
    const payload = parseFrameJson<Record<string, unknown>>(frame);
    if (!payload) return false;
    if (frame.event === "start") {
      if (terminal) return false;
      const data = payload as unknown as ChatStreamStart;
      if (startedRunId && startedRunId !== data.run_id) return false;
      startedRunId = data.run_id;
      handlers.onStart?.(data);
      return false;
    }
    if (terminal) return true;
    switch (frame.event) {
      case "agent":
        handlers.onAgent?.(payload as unknown as ChatStreamAgent);
        break;
      case "tool":
        handlers.onTool?.(payload as unknown as ChatStreamTool);
        break;
      case "delta":
        handlers.onDelta?.(payload as unknown as ChatStreamDelta);
        break;
      case "reset":
        handlers.onReset?.();
        break;
      case "done":
        terminal = "done";
        handlers.onDone?.(payload as unknown as ChatResult);
        break;
      case "error":
        terminal = "error";
        handlers.onError?.(payload as unknown as ChatStreamError);
        break;
      default:
        break;
    }
    return terminal !== null;
  };

  try {
    let finished = false;
    while (!finished) {
      const { done, value } = await reader.read();
      if (done) {
        for (const frame of parser.flush()) {
          if (handleFrame(frame)) break;
        }
        break;
      }
      const chunk = decoder.decode(value, { stream: true });
      for (const frame of parser.push(chunk)) {
        if (handleFrame(frame)) {
          finished = true;
          break;
        }
      }
    }
  } catch (error) {
    if ((error as Error)?.name === "AbortError" || signal?.aborted) {
      try {
        await reader.cancel();
      } catch {
        // ignore cancel failure
      }
      return "aborted";
    }
    if (error instanceof ApiError) throw error;
    handlers.onError?.({ error: "流式连接异常中断" });
    return "error";
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // ignore
    }
  }

  if (signal?.aborted) return "aborted";
  if (terminal === null) {
    handlers.onError?.({ error: "连接中断，未收到完成事件" });
    return "error";
  }
  return terminal;
}

function dispatchFrames(
  frames: { event: string; data: string }[],
  handlers: ChatStreamHandlers,
): StreamOutcome {
  let terminal: "done" | "error" | null = null;
  for (const frame of frames) {
    if (terminal) break;
    const payload = parseFrameJson<Record<string, unknown>>(frame);
    if (!payload) continue;
    switch (frame.event) {
      case "start":
        handlers.onStart?.(payload as unknown as ChatStreamStart);
        break;
      case "agent":
        handlers.onAgent?.(payload as unknown as ChatStreamAgent);
        break;
      case "tool":
        handlers.onTool?.(payload as unknown as ChatStreamTool);
        break;
      case "delta":
        handlers.onDelta?.(payload as unknown as ChatStreamDelta);
        break;
      case "reset":
        handlers.onReset?.();
        break;
      case "done":
        terminal = "done";
        handlers.onDone?.(payload as unknown as ChatResult);
        break;
      case "error":
        terminal = "error";
        handlers.onError?.(payload as unknown as ChatStreamError);
        break;
      default:
        break;
    }
  }
  if (!terminal) {
    handlers.onError?.({ error: "连接中断，未收到完成事件" });
    return "error";
  }
  return terminal;
}

export const sessionCapabilities = {
  renameOnServer: true,
  titleOnServer: true,
};

export const chatProtocol = {
  useMocks: USE_MOCKS,
};
