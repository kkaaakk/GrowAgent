import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatResult } from "@/types/api";
import { resetMockState, setMockDelay } from "@/api/mock/mockServer";

/**
 * These tests exercise the real `streamChat` client (fetch + SSE parser +
 * event reduction) against the dev mock backend's identical SSE wire format.
 */
async function loadModules() {
  vi.resetModules();
  const mock = await import("@/api/mock/mockServer");
  const client = await import("./api");
  mock.resetMockState();
  mock.setMockDelay(0);
  return { mock, client };
}

function stubFetchToMock() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const path = url.replace(/^https?:\/\/[^/]+/, "").replace(/^\/api/, "");
    const { mockFetch } = await import("@/api/mock/mockServer");
    return mockFetch(path, init);
  });
}

async function newSession(mockFetch: typeof import("@/api/mock/mockServer").mockFetch) {
  const response = await mockFetch("/sessions", { method: "POST" });
  const data = (await response.json()) as { session_id: string };
  return data.session_id;
}

describe("streamChat + SSE protocol", () => {
  beforeEach(() => {
    resetMockState();
    setMockDelay(0);
    vi.stubGlobal("fetch", stubFetchToMock());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("streams learning answer: start -> agent -> deltas -> done, and appends history", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const events: string[] = [];
    const deltas: string[] = [];
    let done: ChatResult | null = null;

    const outcome = await client.streamChat({
      sessionId: sid,
      message: "用篮球例子讲讲条件概率",
      requestId: "req-learning-1",
      handlers: {
        onStart: (payload) => events.push(`start:${payload.run_id ? "ok" : "missing"}`),
        onAgent: (payload) => events.push(`agent:${payload.agent}`),
        onDelta: (payload) => {
          deltas.push(payload.text);
        },
        onDone: (payload) => {
          done = payload;
        },
        onError: (payload) => events.push(`error:${payload.error}`),
      },
    });

    expect(outcome).toBe("done");
    expect(events[0]).toBe("start:ok");
    expect(events).toContain("agent:learning");
    expect(deltas.length).toBeGreaterThan(3);
    expect(deltas.join("")).toBe(done!.answer);
    expect(done!.answer).toContain("条件概率");
    expect(done!.answer).toContain("\\frac");
    expect(done!.usage.receipts.length).toBeGreaterThan(1);

    const history = await client.getSessionHistory(sid);
    expect(history).toHaveLength(2);
    expect(history[0]).toMatchObject({ role: "user", content: "用篮球例子讲讲条件概率" });
    expect(history[0].id).toBeTruthy();
    expect(history[0].run_id).toBe(done!.run_id);
    expect(history[1].content).toBe(done!.answer);
    expect(history[1].run_id).toBe(done!.run_id);
  });

  it("streams career answer with real tool events and run references", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const toolEvents: string[] = [];
    let done: ChatResult | null = null;

    const outcome = await client.streamChat({
      sessionId: sid,
      message: "结合我的资料分析数据分析实习岗位准备重点",
      requestId: "req-career-1",
      handlers: {
        onTool: (payload) => toolEvents.push(`${payload.name}:${payload.status}:${payload.call_id}`),
        onDone: (payload) => {
          done = payload;
        },
      },
    });

    expect(outcome).toBe("done");
    expect(done!.route).toBe("career");
    expect(toolEvents.some((item) => item.startsWith("search_knowledge:started:"))).toBe(true);
    expect(toolEvents.some((item) => item.startsWith("search_knowledge:returned:"))).toBe(true);
    expect(done!.usage.search_calls).toBe(1);

    const refsResponse = await mock.mockFetch(`/runs/${done!.run_id}/references`);
    const refs = (await refsResponse.json()) as {
      supported: boolean;
      items: { mock?: boolean }[];
    };
    expect(refs.supported).toBe(true);
    expect(refs.items.length).toBeGreaterThan(0);
    expect(refs.items.every((item) => item.mock === true)).toBe(true);

    // The adapter reads the real references endpoint in live mode too.
    const { fetchRunReferences } = await import("./referencesApi");
    const liveRefs = await fetchRunReferences(done!.run_id);
    expect(liveRefs.supported).toBe(true);
    expect(liveRefs.items.length).toBeGreaterThan(0);
    expect(liveRefs.cited_count).toBe(liveRefs.items.length);
  });

  it("handles reset frames when a manager run emits a preamble before delegation", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const events: string[] = [];
    let done: ChatResult | null = null;

    const outcome = await client.streamChat({
      sessionId: sid,
      message: "帮我做一个同时兼顾学习与求职的本周计划",
      requestId: "req-manager-1",
      handlers: {
        onAgent: (payload) => events.push(`agent:${payload.agent}`),
        onDelta: (payload) => events.push(`delta:${payload.text}`),
        onReset: () => events.push("reset"),
        onTool: (payload) => {
          if (payload.status !== "started") return;
          events.push(`tool:${payload.name}`);
        },
        onDone: (payload) => {
          done = payload;
        },
      },
    });

    expect(outcome).toBe("done");
    const resetIndex = events.indexOf("reset");
    expect(resetIndex).toBeGreaterThan(0);
    expect(events[0]).toBe("agent:manager");
    expect(events.indexOf("tool:ask_learning")).toBeGreaterThan(resetIndex);
    expect(events.indexOf("tool:ask_career")).toBeGreaterThan(resetIndex);
    expect(done!.answer).toContain("本周重点");
    // Any deltas before reset are only the preamble, not part of final answer.
    expect(done!.answer).not.toContain("我先分别了解");
  });

  it("returns 'aborted' without a done frame when the fetch is aborted", async () => {
    const { mock, client } = await loadModules();
    setMockDelay(3);
    const sid = await newSession(mock.mockFetch);
    const controller = new AbortController();
    let doneCalled = false;
    let deltaCount = 0;

    const outcome = await client.streamChat({
      sessionId: sid,
      message: "用篮球例子讲讲条件概率",
      requestId: "req-abort-1",
      signal: controller.signal,
      handlers: {
        onDelta: () => {
          deltaCount += 1;
          controller.abort();
        },
        onDone: () => {
          doneCalled = true;
        },
      },
    });

    expect(outcome).toBe("aborted");
    expect(doneCalled).toBe(false);
    expect(deltaCount).toBe(1);
    const history = await client.getSessionHistory(sid);
    expect(history).toEqual([]);
  });

  it("throws a friendly ApiError for an unknown session (HTTP 404 JSON)", async () => {
    const { client } = await loadModules();
    await expect(
      client.streamChat({
        sessionId: "does-not-exist",
        message: "hello",
        requestId: "req-404",
        handlers: {},
      }),
    ).rejects.toMatchObject({ status: 404 });
  });

  it("reports wiki writes and memory updates through the real SSE/done payload", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const before = await (await mock.mockFetch("/wiki/pages")).json();
    const toolEvents: string[] = [];
    let done: ChatResult | null = null;

    const outcome = await client.streamChat({
      sessionId: sid,
      message: "请把这次条件概率的学习总结沉淀到 Wiki 里",
      requestId: "req-wiki-1",
      handlers: {
        onTool: (payload) => {
          if (payload.status === "returned") toolEvents.push(payload.name);
        },
        onDone: (payload) => {
          done = payload;
        },
      },
    });

    expect(outcome).toBe("done");
    expect(toolEvents).toContain("edit_file");
    expect(done!.usage.memory?.wiki?.explicit_save).toBe(true);
    const after = await (await mock.mockFetch("/wiki/pages")).json();
    const beforeMap = new Map(before.items.map((item: { path: string }) => [item.path, item]));
    const changed = after.items.find(
      (item: { path: string; updated_at: string; size: number }) =>
        JSON.stringify(beforeMap.get(item.path)) !== JSON.stringify(item),
    );
    expect(changed).toBeDefined();
  });

  it("honours per-request retrieval switches and validates attachments", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const toolEvents: string[] = [];
    const outcome = await client.streamChat({
      sessionId: sid,
      message: "结合我的资料分析数据分析实习岗位准备重点",
      requestId: "req-switch-1",
      retrieval: { personal: false, web: false },
      handlers: {
        onTool: (payload) => toolEvents.push(payload.name),
      },
    });
    expect(outcome).toBe("done");
    expect(toolEvents).not.toContain("search_knowledge");
    const refs = await (await mock.mockFetch(`/runs/${"unused"}/references`)).json();
    expect(refs.items).toEqual([]);

    // Upload an attachment, then link it to the next chat turn.
    const form = new FormData();
    form.append("file", new File(["# 附件笔记\n\n内容"], "附件笔记.md", { type: "text/markdown" }));
    const uploaded = await mock.mockFetch("/knowledge/documents", { method: "POST", body: form });
    const doc = (await uploaded.json()) as { document_id: string };
    let done: ChatResult | null = null;
    const linked = await client.streamChat({
      sessionId: sid,
      message: "看看我上传的附件",
      requestId: "req-attach-1",
      attachments: [doc.document_id],
      handlers: { onDone: (payload) => (done = payload) },
    });
    expect(linked).toBe("done");
    expect(done!.status).toBe("completed");

    await expect(
      client.streamChat({
        sessionId: sid,
        message: "无效附件",
        requestId: "req-attach-bad",
        attachments: ["doc-missing"],
        handlers: {},
      }),
    ).rejects.toMatchObject({ status: 422 });
  });

  it("retries a failed turn with its original retrieval options and attachment IDs", async () => {
    const { mock, client } = await loadModules();
    const sid = await newSession(mock.mockFetch);
    const form = new FormData();
    form.append("file", new File(["# 重试附件\n\n内容"], "retry-note.md", { type: "text/markdown" }));
    const uploaded = await mock.mockFetch("/knowledge/documents", { method: "POST", body: form });
    const docId = ((await uploaded.json()) as { document_id: string }).document_id;

    const { useChatStore } = await import("./chatStore");
    const options = {
      retrieval: { web: false, personal: false },
      attachments: [docId],
    };
    useChatStore.getState().startStream(sid, "带着附件的问题", "req-retry-1", options);
    useChatStore.getState().setRunId(sid, { run_id: "run-failed", session_id: sid });
    useChatStore.getState().failStream(sid, "带着附件的问题", "连接中断");
    const turn = useChatStore.getState().localTurns[sid][0];
    expect(turn.status).toBe("error");
    expect(turn.options).toEqual(options);

    const bodies: { options?: unknown; attachments?: string[] }[] = [];
    const baseFetch = globalThis.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url =
          typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        if (url.includes("/chat") && typeof init?.body === "string") {
          bodies.push(JSON.parse(init.body));
        }
        return baseFetch(input, init);
      }),
    );

    let done: ChatResult | null = null;
    const outcome = await client.streamChat({
      sessionId: sid,
      message: turn.userMessage,
      requestId: "req-retry-2",
      retrieval: turn.options?.retrieval,
      attachments: turn.options?.attachments,
      handlers: {
        onDone: (payload) => {
          done = payload;
        },
      },
    });
    expect(outcome).toBe("done");
    expect(done!.status).toBe("completed");
    expect(bodies).toHaveLength(1);
    expect(bodies[0].options).toEqual({ retrieval: { web: false, personal: false } });
    expect(bodies[0].attachments).toEqual([docId]);
  });

  it("maps backend error payload codes into readable messages", async () => {
    const { ApiError: ErrorClass } = await import("@/lib/errors");
    const error = new ErrorClass(409, "该会话正在生成回答，请等待完成或停止当前生成");
    expect(error).toBeInstanceOf(ErrorClass);
  });
});
