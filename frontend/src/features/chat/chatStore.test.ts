import { beforeEach, describe, expect, it } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import type { ChatResult, UsageInfo } from "@/types/api";
import { resolveMeta, useChatStore } from "./chatStore";

const usage: UsageInfo = {
  model_calls: 2,
  tool_calls: 1,
  search_calls: 1,
  input_tokens: 100,
  output_tokens: 40,
  total_tokens: 140,
  unknown_model_usage: 0,
  receipts: [
    { kind: "model", component: "router", status: "returned", ms: 120, total_tokens: 20 },
    { kind: "tool", component: "search_knowledge", status: "returned", call_id: "call_1", ms: 300 },
    { kind: "model", component: "career", status: "returned", ms: 800, total_tokens: 120 },
  ],
  memory: {
    read: { chars: 260 },
    wiki: { auto_save: true, explicit_save: false },
    update: { status: "updated", profile_chars: 200, progress_chars: 300, calls: 1, ms: 900 },
  },
};

function result(answer: string): ChatResult {
  return {
    run_id: "run-1234567890",
    session_id: "s1",
    status: "completed",
    route: "career",
    agent: "career",
    usage,
    elapsed_ms: 1234,
    answer,
    wiki_updates: [{ path: "career/plan.md", title: "求职计划", action: "created" }],
  };
}

describe("chatStore run lifecycle", () => {
  beforeEach(() => {
    useChatStore.setState({ streams: {}, runMeta: {}, localTurns: {} });
  });

  it("accumulates deltas, resets preamble text and commits history + run meta", () => {
    const store = useChatStore.getState();
    const queryClient = new QueryClient();
    queryClient.setQueryData(["history", "s1"], []);

    store.startStream("s1", "帮我分析岗位", "req-1");
    store.setRunId("s1", { run_id: "run-1234567890", session_id: "s1" });
    store.pushAgent("s1", { agent: "learning" });
    store.pushAgent("s1", { agent: "career", previous: "learning" });

    store.applyToolEvent("s1", {
      agent: "career",
      name: "search_knowledge",
      status: "started",
      call_id: "call_1",
    });
    // Duplicate started event with same call id should not break matching.
    store.applyToolEvent("s1", {
      agent: "career",
      name: "search_knowledge",
      status: "returned",
      call_id: "call_1",
    });

    let state = useChatStore.getState();
    expect(state.streams.s1.assistantText).toBe("");
    expect(state.streams.s1.meta.steps).toHaveLength(3);
    const toolStep = state.streams.s1.meta.steps.find((step) => step.kind === "tool");
    expect(toolStep?.status).toBe("done");
    expect(toolStep?.endedAt).toBeGreaterThanOrEqual(toolStep?.startedAt ?? 0);

    state.appendDelta("s1", "过渡语");
    state.resetDelta("s1");
    expect(useChatStore.getState().streams.s1.assistantText).toBe("");
    state.appendDelta("s1", "最终");
    state.appendDelta("s1", "回答");

    const final = result("最终回答");
    useChatStore.getState().completeRun(
      "s1",
      final,
      {
        references: [],
        referencesSupported: true,
      },
      queryClient,
    );

    state = useChatStore.getState();
    expect(state.streams.s1).toBeUndefined();
    const cachedHistory = queryClient.getQueryData<{ role: string; content: string; run_id?: string }[]>([
      "history",
      "s1",
    ]);
    expect(cachedHistory?.map((item) => [item.role, item.content, item.run_id])).toEqual([
      ["user", "帮我分析岗位", "run-1234567890"],
      ["assistant", "最终回答", "run-1234567890"],
    ]);

    const meta = resolveMeta(state, "s1", "run-1234567890");
    expect(meta).not.toBeNull();
    expect(meta?.status).toBe("done");
    expect(meta?.runId).toBe("run-1234567890");
    expect(meta?.elapsedMs).toBe(1234);
    expect(meta?.steps.filter((step) => step.kind === "agent")).toHaveLength(2);
    expect(meta?.memoryUpdate?.status).toBe("updated");
    expect(meta?.memoryReadChars).toBe(260);
    expect(meta?.wikiUpdates).toHaveLength(1);
    expect(meta?.referencesSupported).toBe(true);
  });

  it("moves failed runs into local turns with a retryable message", () => {
    const store = useChatStore.getState();
    store.startStream("s2", "会失败的问题", "req-2");
    store.appendDelta("s2", "部分输出");
    store.failStream("s2", "会失败的问题", "Agent 执行失败（Run run-abc）");

    const state = useChatStore.getState();
    expect(state.streams.s2).toBeUndefined();
    expect(state.localTurns.s2).toHaveLength(1);
    const turn = state.localTurns.s2[0];
    expect(turn.status).toBe("error");
    expect(turn.error).toContain("Agent 执行失败");
    expect(turn.content).toBe("");
    expect(state.runMeta.s2[turn.id]?.status).toBe("error");
  });

  it("keeps partial text when generation is aborted", () => {
    const store = useChatStore.getState();
    store.startStream("s3", "停止测试", "req-3");
    store.setRunId("s3", { run_id: "run-partial", session_id: "s3" });
    store.appendDelta("s3", "已经生成的一半");
    store.abortStream("s3");

    const state = useChatStore.getState();
    expect(state.streams.s3).toBeUndefined();
    const turn = state.localTurns.s3[0];
    expect(turn.status).toBe("aborted");
    expect(turn.content).toBe("已经生成的一半");
    expect(state.runMeta.s3[turn.id]?.status).toBe("aborted");
    // A new send clears uncommitted local turns for that session.
    store.startStream("s3", "重新提问", "req-4");
    expect(useChatStore.getState().localTurns.s3).toEqual([]);
  });

  it("keeps original retrieval options and attachments on failed and aborted turns", () => {
    const store = useChatStore.getState();
    const options = {
      retrieval: { web: false, personal: false },
      attachments: ["doc-1", "doc-2"],
    };
    store.startStream("s4", "需要检索附件的问题", "req-5", options);
    // The caller mutating its own object must not change the stored request.
    options.attachments.push("doc-3");
    options.retrieval.personal = true;
    store.failStream("s4", "需要检索附件的问题", "网络中断");

    const failed = useChatStore.getState().localTurns.s4[0];
    expect(failed.status).toBe("error");
    expect(failed.options).toEqual({
      retrieval: { web: false, personal: false },
      attachments: ["doc-1", "doc-2"],
    });

    store.startStream("s5", "被取消的问题", "req-6", {
      retrieval: { web: true, personal: true },
      attachments: ["doc-9"],
    });
    store.abortStream("s5");
    const aborted = useChatStore.getState().localTurns.s5[0];
    expect(aborted.status).toBe("aborted");
    expect(aborted.options).toEqual({
      retrieval: { web: true, personal: true },
      attachments: ["doc-9"],
    });
  });

  it("ignores events for a session without an active stream", () => {
    useChatStore.getState().appendDelta("missing", "x");
    useChatStore.getState().applyToolEvent("missing", {
      agent: "learning",
      name: "read_file",
      status: "started",
      call_id: "c",
    });
    expect(useChatStore.getState().streams).toEqual({});
  });
});
