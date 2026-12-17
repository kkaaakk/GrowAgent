/**
 * Development-only mock backend.
 *
 * It implements the same HTTP paths and SSE wire format as the real FastAPI
 * backend so the UI, SSE parser and adapters can be exercised without a server.
 * It is only active when VITE_USE_MOCKS=true and every page renders a visible
 * "演示数据" notice. Mock responses must never be presented as real results.
 */

import type {
  ChatMessage,
  ChatResult,
  DocumentListResponse,
  HealthResponse,
  KnowledgeDocument,
  MemoryFile,
  MemoryFileName,
  ReferenceItem,
  RunInfo,
  SessionItem,
  UploadDocumentResponse,
  UsageInfo,
  WikiPageListResponse,
  WikiPageReadResponse,
  WikiSaveResponse,
  WikiSettings,
  WikiSource,
} from "@/types/api";
import {
  mockDocText,
  mockDocumentsSeed,
  mockMemorySeed,
  mockReferencesByScenario,
  mockSessionSeeds,
  mockWikiSeeds,
} from "./fixtures";

interface MockWikiEntry {
  title: string;
  summary: string;
  tags: string[];
  created_at: string;
  updated_at: string;
  sources: WikiSource[];
  body: string;
  version: string;
}

interface MockState {
  sessions: { session_id: string; title: string; created_at: string }[];
  histories: Record<string, ChatMessage[]>;
  wiki: Map<string, MockWikiEntry>;
  wikiSettings: WikiSettings;
  docs: KnowledgeDocument[];
  memory: Record<
    MemoryFileName,
    { label: string; fileName: string; content: string; version: string | null; updated_at: string }
  >;
  refsByRun: Record<string, ReferenceItem[]>;
  runs: Record<string, RunInfo>;
  busySessions: Set<string>;
}

let mockDelayMs = 18;
export function setMockDelay(ms: number) {
  mockDelayMs = ms;
}
export function resetMockDelay() {
  mockDelayMs = 18;
}

function hash64(text: string): string {
  let h1 = 0xdeadbeef ^ text.length;
  let h2 = 0x41c6ce57 ^ text.length;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  const part = (seed: number) =>
    (seed >>> 0).toString(16).padStart(8, "0").repeat(4);
  return (part(h1) + part(h2)).slice(0, 64);
}

function today(): string {
  return new Date().toISOString().slice(0, 10);
}

function nowIso(): string {
  return new Date().toISOString();
}

function serializeWiki(entry: MockWikiEntry): string {
  const lines = [
    "---",
    `title: ${JSON.stringify(entry.title)}`,
    `summary: ${JSON.stringify(entry.summary)}`,
    "tags:",
    ...(entry.tags.length ? entry.tags.map((tag) => `- ${JSON.stringify(tag)}`) : ["- []"]),
    `created_at: ${entry.created_at}`,
    `updated_at: ${entry.updated_at}`,
    "sources:",
  ];
  if (entry.sources.length === 0) {
    lines.push("  - none: true");
  } else {
    entry.sources.forEach((source, index) => {
      const pairs = Object.entries(source);
      pairs.forEach(([key, value], pairIndex) => {
        const prefix = index === 0 && pairIndex === 0 ? "  - " : pairIndex === 0 ? "  - " : "    ";
        lines.push(`${prefix}${key}: ${JSON.stringify(value)}`);
      });
    });
  }
  lines.push("---", "", entry.body.trim(), "");
  return lines.join("\n");
}

function wikiSeedToEntry(seed: (typeof mockWikiSeeds)[number]): MockWikiEntry {
  const content = [
    "---",
    `title: ${JSON.stringify(seed.title)}`,
    `summary: ${JSON.stringify(seed.summary)}`,
    "tags:",
    ...seed.tags.map((tag) => `- ${JSON.stringify(tag)}`),
    `created_at: ${seed.created_at}`,
    `updated_at: ${seed.updated_at}`,
    "sources:",
    ...seed.sources.map((s) => `- session_id: ${JSON.stringify(s.session_id ?? "")}\n  run_id: ${JSON.stringify(s.run_id ?? "")}`),
    "---",
    "",
    seed.body,
  ].join("\n");
  return {
    ...seed,
    tags: [...seed.tags],
    sources: seed.sources.map((s) => ({ ...s })),
    body: seed.body,
    version: hash64(content),
  };
}

function createInitialState(): MockState {
  const sessions = mockSessionSeeds.map((seed) => ({
    session_id: seed.session_id,
    title: seed.title,
    created_at: seed.created_at,
  }));
  const histories: Record<string, ChatMessage[]> = {};
  mockSessionSeeds.forEach((seed) => {
    histories[seed.session_id] = seed.history.map((m, index) => ({
      ...m,
      id: `seed-${seed.session_id}-${index}`,
    }));
  });
  const wiki = new Map<string, MockWikiEntry>();
  mockWikiSeeds.forEach((seed) => wiki.set(seed.path, wikiSeedToEntry(seed)));
  return {
    sessions,
    histories,
    wiki,
    wikiSettings: { wiki_auto_save: true },
    docs: mockDocumentsSeed.map((d) => ({ ...d })),
    memory: {
      profile: {
        ...mockMemorySeed.profile,
        version: hash64(mockMemorySeed.profile.content),
        updated_at: "2026-12-16T21:05:00+08:00",
      },
      progress: {
        ...mockMemorySeed.progress,
        version: hash64(mockMemorySeed.progress.content),
        updated_at: "2026-12-16T21:05:00+08:00",
      },
    },
    refsByRun: {},
    runs: {},
    busySessions: new Set(),
  };
}

let state = createInitialState();

export function resetMockState() {
  state = createInitialState();
}

/* ------------------------------ helpers ------------------------------ */

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

function errorResponse(status: number, detail: unknown): Response {
  return jsonResponse({ detail }, status);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function uid(prefix: string): string {
  return `${prefix}-${Math.random().toString(16).slice(2, 10)}${Date.now().toString(16).slice(-4)}`;
}

function sseFrame(event: string, payload: unknown): string {
  return `event: ${event}\ndata: ${JSON.stringify(payload)}\n\n`;
}

function decodePath(pathname: string): string {
  return pathname
    .split("/")
    .map((segment) => {
      try {
        return decodeURIComponent(segment);
      } catch {
        return segment;
      }
    })
    .join("/");
}

function wikiRead(path: string): WikiPageReadResponse {
  const entry = state.wiki.get(path)!;
  const content = serializeWiki(entry);
  return {
    path,
    content,
    version: entry.version,
    size: content.length,
    offset: 0,
    total_chars: content.length,
    next_offset: null,
    metadata: {
      title: entry.title,
      summary: entry.summary,
      tags: entry.tags,
      created_at: entry.created_at,
      updated_at: entry.updated_at,
      sources: entry.sources,
    },
  };
}

function parseMockFrontMatter(content: string): {
  hasFrontMatter: boolean;
  title?: string;
  summary?: string;
  tags?: string[];
  body: string;
} {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(content);
  if (!match) return { hasFrontMatter: false, body: content };
  const raw = match[1];
  const findLine = (key: string) => {
    const m = new RegExp(`^${key}:\\s*(.+)$`, "m").exec(raw);
    if (!m) return undefined;
    return m[1].trim().replace(/^["']|["']$/g, "");
  };
  const tagsMatch = /^tags:\s*\[(.*)\]\s*$/m.exec(raw);
  let tags: string[] | undefined;
  if (tagsMatch) {
    tags = tagsMatch[1]
      .split(",")
      .map((t) => t.trim().replace(/^["']|["']$/g, ""))
      .filter(Boolean);
  } else {
    const blockTags: string[] = [];
    const tagSection = /^tags:\s*\n((?:[ \t]*-[ \t]*.+\n?)*)/m.exec(raw);
    if (tagSection) {
      tagSection[1].split(/\r?\n/).forEach((line) => {
        const item = /^\s*-\s*(.+)$/.exec(line);
        if (item) blockTags.push(item[1].trim().replace(/^["']|["']$/g, ""));
      });
      tags = blockTags;
    }
  }
  return {
    hasFrontMatter: true,
    title: findLine("title"),
    summary: findLine("summary"),
    tags,
    body: content.slice(match[0].length),
  };
}

function deriveTitle(body: string, fallback: string): string {
  for (const line of body.split(/\r?\n/)) {
    const text = line.trim();
    if (!text) continue;
    if (text.startsWith("#")) {
      const title = text.replace(/^#+/, "").trim();
      if (title) return title.slice(0, 120);
    } else {
      return text.slice(0, 60);
    }
  }
  return fallback;
}

function deriveSummary(body: string): string {
  const lines: string[] = [];
  let total = 0;
  for (const line of body.split(/\r?\n/)) {
    const text = line.trim();
    if (!text || text.startsWith("#")) continue;
    lines.push(text.replace(/^[-*>]\s+/, ""));
    total += text.length;
    if (total >= 120) break;
  }
  return lines.join(" ").slice(0, 200);
}

/* ------------------------------ wiki actions ------------------------------ */

function writeWikiFromAgent(
  sessionId: string,
  runId: string,
  titleHint: string,
  body: string,
): { path: string; title: string; created: boolean; version: string; updated_at: string } {
  const existingPath = state.wiki.has("learning/conditional-probability.md")
    ? "learning/conditional-probability.md"
    : null;
  const path = existingPath ?? "notes/learning-summary.md";
  const markdown = `${body}\n\n<!-- mock-run-summary:${runId} -->\n`;
  if (existingPath) {
    const entry = state.wiki.get(path)!;
    const marker = "\n## 本次整理\n";
    const withoutPrevious = entry.body.includes(marker)
      ? entry.body.slice(0, entry.body.indexOf(marker))
      : entry.body;
    const nextBody = `${withoutPrevious.trimEnd()}${marker}\n${markdown.trim()}`;
    const next: MockWikiEntry = {
      ...entry,
      body: nextBody,
      updated_at: today(),
      sources: [
        ...entry.sources.filter((s) => s.run_id !== runId),
        { session_id: sessionId, run_id: runId },
      ].slice(-10),
    };
    next.version = hash64(serializeWiki(next));
    state.wiki.set(path, next);
    return { path, title: next.title, created: false, version: next.version, updated_at: next.updated_at };
  }
  const entry: MockWikiEntry = {
    title: titleHint,
    summary: deriveSummary(body),
    tags: ["学习笔记"],
    created_at: today(),
    updated_at: today(),
    sources: [{ session_id: sessionId, run_id: runId }],
    body: markdown,
    version: "",
  };
  entry.version = hash64(serializeWiki(entry));
  state.wiki.set(path, entry);
  return { path, title: entry.title, created: true, version: entry.version, updated_at: entry.updated_at };
}

/* ------------------------------ chat mock ------------------------------ */

const LEARNING_ANSWER = `条件概率的核心是**在已知条件下重新计算样本空间**。结合你喜欢的篮球例子，可以分三步理解。

## 1. 定义与乘法公式

在事件 $B$ 已发生的条件下，事件 $A$ 发生的概率为：

$$
P(A \\mid B) = \\frac{P(AB)}{P(B)}, \\quad P(B) > 0
$$

由此得到乘法公式：$P(AB) = P(A \\mid B)\\,P(B)$。

## 2. 全概率公式与贝叶斯公式

当结果 $B$ 可以由多个互斥原因产生时，先用全概率公式求 $P(B)$，再反推某个原因的后验概率：

$$
P(A_i \\mid B) = \\frac{P(B \\mid A_i)\\,P(A_i)}{\\sum_j P(B \\mid A_j)\\,P(A_j)}
$$

| 概念 | 含义 | 篮球例子 |
| --- | --- | --- |
| 先验概率 | 观察前对原因的估计 | 赛前估计某球员罚球命中率 0.8 |
| 似然 | 原因下出现该结果的概率 | 该球员两罚全中的概率 |
| 后验概率 | 观察后修正的估计 | 看到他两罚全中后再评估 |
| 条件概率 | 缩小样本空间后的概率 | 已知第一罚命中，第二罚命中率 0.9 |

## 3. 一个小例子

某球员第一次罚球命中率为 $0.8$，第一次命中后第二次命中率为 $0.9$，第一次未命中后第二次命中率为 $0.5$。已知两次罚球**至少命中一次**，求两次都命中的概率：

\`\`\`python
p11 = 0.8 * 0.9           # 两次都中
p10 = 0.8 * 0.1           # 只中第一次
p01 = 0.2 * 0.5           # 只中第二次
p_at_least_one = p11 + p10 + p01
print(p11 / p_at_least_one)  # 0.878...
\`\`\`

> 注意：条件"至少命中一次"会把样本空间缩小到三种互斥情形，分母应当是它们的概率之和。`;

const CAREER_ANSWER = `结合你的个人资料，我把准备方向分成三层：先补硬技能，再打磨项目表达，最后用岗位 JD 做针对性对齐。

## 优先准备的三块内容

| 方向 | 当前基础 | 建议动作 |
| --- | --- | --- |
| SQL 实战 | 已使用窗口函数与留存拆分 | 重点练习 \`ROW_NUMBER\` / \`RANK\` 并列场景与连续登录题 |
| 统计基础 | 正在学习条件概率与贝叶斯 | 串起假设检验、A/B 实验设计与置信区间 |
| 项目表达 | 有二手平台留存分析、PulseFlow 幂等设计 | 每个项目沉淀成「问题—决策—结果」的 STAR 叙述 |

## 结合简历的定位

1. **数据分析实习生**：统计学背景与 SQL 项目经历匹配度较高，优先投递。
2. **数据运营 / 增长分析**：留存与渠道拆分经验可以复用，需要补充业务指标拆解练习。
3. **数据开发（偏实时）**：PulseFlow 的事件幂等与 Kafka 链路是加分项，但需要补足数仓建模。

## 接下来两周的安排

- 每天 30 分钟 SQL 窗口函数专项，整理 5 道高频题的错误原因。
- 用一页文档重写 PulseFlow 的项目介绍，突出幂等与重试决策。
- 投递前对照目标岗位 JD，标出尚未覆盖的关键词。

> 参考来源：[1] 数据分析实习简历（林晓） · 项目经历；[2] 概率论课程笔记（第三章） · 条件概率。具体岗位是否开放与技能要求会随时间变化，投递前请核对最新 JD。`;

const MANAGER_ANSWER = `我把学习与求职两条线合在一起，给你一个可执行的本周安排。

## 本周重点

1. **概率论**：完成贝叶斯公式课后题 3.4–3.9，每道题先写清"先验 / 似然"再计算。
2. **SQL 专项**：集中练窗口函数，尤其是 Top-N per group 与连续登录。
3. **项目复盘**：把 PulseFlow 的幂等设计写成 200 字 STAR 摘要。

## 时间分配

| 时间段 | 任务 | 产出 |
| --- | --- | --- |
| 周一至周三 | 概率论第三章 + 5 道 SQL 题 | 错题清单 |
| 周四至周五 | PulseFlow 复盘 + 简历项目段落改写 | 一页项目说明 |
| 周末 | 模拟面试：指标拆解 + 项目追问 | 复盘笔记 |

## 验证方式

- 每天结束记录实际完成情况，周末对照清单检查缺口。
- 若某天进度落后，优先保留 SQL 与项目复盘，概率论习题可顺延到下周初。`;

const WIKI_ANSWER = `已将本次条件概率学习整理并沉淀到成长 Wiki 页面 **《条件概率与贝叶斯公式学习笔记》**，补充了篮球例子的推导与常见易错点。

后续你可以在「成长 Wiki」中继续查看或修改这条笔记；有新内容时告诉我，我会在原有条目的基础上更新。`;

function chunkText(text: string, size = 12): string[] {
  const chunks: string[] = [];
  for (let i = 0; i < text.length; i += size) {
    chunks.push(text.slice(i, i + size));
  }
  return chunks;
}

function makeUsage(partial: Partial<UsageInfo> & { receipts?: UsageInfo["receipts"] }): UsageInfo {
  const receipts = partial.receipts ?? [];
  return {
    model_calls: partial.model_calls ?? receipts.filter((r) => r.kind === "model").length,
    tool_calls: partial.tool_calls ?? receipts.filter((r) => r.kind === "tool").length,
    search_calls: partial.search_calls ?? receipts.filter((r) => r.kind === "tool" && r.search).length,
    input_tokens: partial.input_tokens ?? 0,
    output_tokens: partial.output_tokens ?? 0,
    total_tokens: partial.total_tokens ?? 0,
    unknown_model_usage: partial.unknown_model_usage ?? 0,
    receipts,
    memory: partial.memory,
  };
}

interface ScenarioPlan {
  route: "learning" | "career" | "manager";
  scenario: "wiki" | "career" | "manager" | "learning";
  answer: string;
  refs: ReferenceItem[];
  preamble?: string;
}

function planScenario(message: string, prefs: { web: boolean; personal: boolean }): ScenarioPlan {
  const text = message.trim();
  const isWiki = /(保存|沉淀|整理|记录|总结).{0,12}(wiki|Wiki|笔记|知识|学习)|写.{0,6}wiki/i.test(text);
  const isCareer = /(岗位|求职|简历|面试|职业|实习|工作)/.test(text);
  const isManager = /(计划|安排|同时|综合|两条线)/.test(text);

  if (isWiki) {
    return {
      route: "learning",
      scenario: "wiki",
      answer: WIKI_ANSWER,
      refs: [],
    };
  }
  if (isCareer || isManager) {
    const refs = [
      ...(prefs.personal ? mockReferencesByScenario.career.filter((r) => r.kind === "personal") : []),
      ...(prefs.web ? mockReferencesByScenario.web : []),
    ];
    refs.forEach((item) => {
      item.cited = true;
      item.status = "cited";
    });
    return {
      route: isManager ? "manager" : "career",
      scenario: isManager ? "manager" : "career",
      answer: isManager ? MANAGER_ANSWER : CAREER_ANSWER,
      refs,
      preamble: isManager ? "我先分别了解你的学习进度与求职方向。" : undefined,
    };
  }
  const refs = (
    prefs.personal && /(条件概率|概率|我的|资料)/.test(text)
      ? mockReferencesByScenario.learning
      : prefs.web
        ? mockReferencesByScenario.web
        : []
  ).map((item) => ({ ...item, cited: true, status: "cited" }));
  const answer =
    /(条件概率|概率|贝叶斯|投篮|罚球)/.test(text)
      ? LEARNING_ANSWER
      : `关于「${text.slice(0, 28)}${text.length > 28 ? "…" : ""}」，可以从下面几个角度来推进：

1. **明确目标**：把想达成的结果写成一句可验证的话，例如"两周内能独立完成 X"。
2. **拆成小步骤**：每一步都给出明确的完成标准与检查方式。
3. **记录与复盘**：完成后记录卡住的地方，下一次优先解决。

如果你补充时间安排或当前基础，我可以把步骤细化成可执行的周计划。`;
  return { route: "learning", scenario: "learning", answer, refs };
}

async function mockChatResponse(
  body: {
    session_id?: string;
    request_id?: string;
    message?: string;
    stream?: boolean;
    options?: { retrieval?: { web?: boolean; personal?: boolean } };
    attachments?: string[];
  },
  signal?: AbortSignal | null,
): Promise<Response> {
  const { session_id: sessionId, request_id: requestId, message, stream } = body ?? {};
  if (!sessionId || !requestId || !message || typeof message !== "string") {
    return errorResponse(422, "Request body must include session_id, request_id and message.");
  }
  const session = state.sessions.find((s) => s.session_id === sessionId);
  if (!session) return errorResponse(404, "Session not found");
  if (state.busySessions.has(sessionId)) {
    return errorResponse(409, "Session busy");
  }
  const prefs = {
    personal: body.options?.retrieval?.personal !== false,
    web: body.options?.retrieval?.web === true,
  };
  if (Array.isArray(body.attachments)) {
    for (const documentId of body.attachments) {
      if (!state.docs.some((doc) => doc.document_id === documentId)) {
        return errorResponse(422, {
          error: "attachment_unavailable",
          detail: `附件 ${documentId} 不存在或不属于当前用户。`,
        });
      }
    }
  }
  const history = state.histories[sessionId] ?? (state.histories[sessionId] = []);
  const plan = planScenario(message, prefs);
  if (plan.refs.length) {
    const markers = plan.refs
      .slice(0, 2)
      .map((ref) => `[${ref.id}]`)
      .join("");
    plan.answer = `${plan.answer}\n\n引用来源：${markers}`;
  }
  const runId = uid("mock-run");
  const started = Date.now();
  const useTools =
    plan.scenario === "career" ||
    plan.scenario === "manager" ||
    plan.scenario === "wiki" ||
    (plan.scenario === "learning" && plan.refs.length > 0);
  let wikiUpdate:
    | { path: string; title: string; created: boolean; version: string; updated_at: string }
    | null = null;

  if (!stream) {
    await sleep(mockDelayMs * 4);
    if (!session.title) session.title = message.slice(0, 24);
    history.push({ id: uid("msg-u"), role: "user", content: message, run_id: runId });
    history.push({ id: uid("msg-a"), role: "assistant", content: plan.answer, run_id: runId });
    const result: ChatResult = {
      run_id: runId,
      session_id: sessionId,
      title: session.title,
      status: "completed",
      route: plan.route,
      agent: plan.route,
      usage: makeUsage({
        receipts: [
          { kind: "model", component: "router", status: "returned", ms: 180, total_tokens: 96 },
          { kind: "model", component: plan.route, status: "returned", ms: 720, total_tokens: 640 },
        ],
        input_tokens: 1020,
        output_tokens: 312,
        total_tokens: 1332,
        memory: {
          read: { chars: 528 },
          wiki: { auto_save: true, explicit_save: plan.scenario === "wiki" },
          update: { status: "unchanged", profile_chars: 231, progress_chars: 302, calls: 1, deleted_lines: 0, ms: 42 },
        },
      }),
      elapsed_ms: Date.now() - started,
      answer: plan.answer,
    };
    return jsonResponse(result);
  }

  state.busySessions.add(sessionId);
  const encoder = new TextEncoder();

  const responseStream = new ReadableStream<Uint8Array>({
    async start(controller) {
      let closed = false;
      const send = (event: string, payload: unknown) => {
        if (closed) return;
        try {
          controller.enqueue(encoder.encode(sseFrame(event, payload)));
        } catch {
          closed = true;
        }
      };
      const aborted = () => Boolean(signal?.aborted);

      try {
        send("start", { run_id: runId, session_id: sessionId });
        await sleep(mockDelayMs);

        const receipts: UsageInfo["receipts"] = [
          { kind: "model", component: "router", status: "returned", ms: 210, input_tokens: 86, output_tokens: 9, total_tokens: 95 },
        ];
        let searchKnowledgeMs = 0;

        if (plan.scenario === "manager") {
          send("agent", { agent: "manager" });
          await sleep(mockDelayMs);
          if (plan.preamble) {
            for (const part of chunkText(plan.preamble, 8)) {
              if (aborted()) break;
              send("delta", { text: part });
              await sleep(mockDelayMs);
            }
            await sleep(mockDelayMs * 2);
            send("reset", {});
            await sleep(mockDelayMs);
          }
          for (const tool of ["ask_learning", "ask_career"]) {
            const callId = uid("call");
            send("tool", { agent: "manager", name: tool, status: "started", call_id: callId });
            await sleep(mockDelayMs * 5);
            receipts.push({
              kind: "tool",
              component: tool,
              status: "returned",
              call_id: callId,
              ms: 380 + Math.round(Math.random() * 240),
              search: false,
            });
            send("tool", { agent: "manager", name: tool, status: "returned", call_id: callId });
            receipts.push({
              kind: "model",
              component: tool.replace("ask_", ""),
              status: "returned",
              ms: 520,
              input_tokens: 420,
              output_tokens: 118,
              total_tokens: 538,
            });
          }
          receipts.push({
            kind: "model",
            component: "manager",
            status: "returned",
            ms: 860,
            input_tokens: 980,
            output_tokens: 286,
            total_tokens: 1266,
          });
        } else if (plan.scenario === "career") {
          send("agent", { agent: "career" });
          await sleep(mockDelayMs);
          if (prefs.personal) {
            const callId = uid("call");
            send("tool", { agent: "career", name: "search_knowledge", status: "started", call_id: callId });
            await sleep(mockDelayMs * 6);
            searchKnowledgeMs = 642 + Math.round(Math.random() * 120);
            receipts.push({
              kind: "tool",
              component: "search_knowledge",
              status: "returned",
              call_id: callId,
              ms: searchKnowledgeMs,
              search: true,
            });
            send("tool", { agent: "career", name: "search_knowledge", status: "returned", call_id: callId });
          }
          receipts.push({
            kind: "model",
            component: "career",
            status: "returned",
            ms: 1180,
            input_tokens: 1640,
            output_tokens: 342,
            total_tokens: 1982,
          });
        } else if (plan.scenario === "wiki") {
          send("agent", { agent: "learning" });
          await sleep(mockDelayMs);
          const callId = uid("call");
          send("tool", { agent: "learning", name: "read_file", status: "started", call_id: callId });
          await sleep(mockDelayMs * 3);
          receipts.push({
            kind: "tool",
            component: "read_file",
            status: "returned",
            call_id: callId,
            ms: 86,
            search: false,
          });
          send("tool", { agent: "learning", name: "read_file", status: "returned", call_id: callId });
          const writeCall = uid("call");
          send("tool", { agent: "learning", name: "edit_file", status: "started", call_id: writeCall });
          await sleep(mockDelayMs * 4);
          receipts.push({
            kind: "tool",
            component: "edit_file",
            status: "returned",
            call_id: writeCall,
            ms: 124,
            search: false,
          });
          wikiUpdate = writeWikiFromAgent(
            sessionId,
            runId,
            "条件概率学习总结",
            "## 本次整理\n\n- 条件概率定义与乘法公式\n- 全概率公式与贝叶斯公式\n- 篮球罚球例子中的先验、似然与后验\n- 易错点：分母要用全概率公式展开",
          );
          send("tool", { agent: "learning", name: "edit_file", status: "returned", call_id: writeCall });
          receipts.push({
            kind: "model",
            component: "learning",
            status: "returned",
            ms: 980,
            input_tokens: 1320,
            output_tokens: 268,
            total_tokens: 1588,
          });
        } else {
          send("agent", { agent: "learning" });
          await sleep(mockDelayMs);
          if (useTools && prefs.personal) {
            const callId = uid("call");
            send("tool", { agent: "learning", name: "search_knowledge", status: "started", call_id: callId });
            await sleep(mockDelayMs * 5);
            searchKnowledgeMs = 588;
            receipts.push({
              kind: "tool",
              component: "search_knowledge",
              status: "returned",
              call_id: callId,
              ms: searchKnowledgeMs,
              search: true,
            });
            send("tool", { agent: "learning", name: "search_knowledge", status: "returned", call_id: callId });
          }
          receipts.push({
            kind: "model",
            component: "learning",
            status: "returned",
            ms: 1120,
            input_tokens: 1180,
            output_tokens: 486,
            total_tokens: 1666,
          });
        }

        if (aborted()) {
          state.busySessions.delete(sessionId);
          return;
        }

        for (const part of chunkText(plan.answer, 12)) {
          if (aborted()) {
            state.busySessions.delete(sessionId);
            return;
          }
          send("delta", { text: part });
          await sleep(mockDelayMs);
        }

        const memoryChanged = plan.scenario === "learning" && /(记住|我的目标|偏好)/.test(message);
        const memoryUpdate = memoryChanged
          ? { status: "updated" as const, changed_files: ["profile"] as MemoryFileName[], profile_chars: 268, progress_chars: 302, calls: 1, deleted_lines: 0, ms: 1640 }
          : { status: "unchanged" as const, changed_files: [], profile_chars: 231, progress_chars: 302, calls: 1, deleted_lines: 0, ms: 1380 };

        const inputTokens = receipts
          .filter((r) => r.kind === "model" && typeof r.input_tokens === "number")
          .reduce((sum, r) => sum + (r.input_tokens ?? 0), 0);
        const outputTokens = receipts
          .filter((r) => r.kind === "model" && typeof r.output_tokens === "number")
          .reduce((sum, r) => sum + (r.output_tokens ?? 0), 0);
        const usage = makeUsage({
          receipts,
          input_tokens: inputTokens,
          output_tokens: outputTokens,
          total_tokens: inputTokens + outputTokens,
          memory: {
            read: { chars: 528 },
            wiki: { auto_save: state.wikiSettings.wiki_auto_save, explicit_save: plan.scenario === "wiki" },
            update: memoryUpdate,
          },
        });
        if (!session.title) session.title = message.slice(0, 24);
        const result: ChatResult = {
          run_id: runId,
          session_id: sessionId,
          title: session.title,
          status: "completed",
          route: plan.route,
          agent: plan.route,
          usage,
          elapsed_ms: Date.now() - started,
          answer: plan.answer,
          wiki_updates: wikiUpdate
            ? [
                {
                  path: wikiUpdate.path,
                  title: wikiUpdate.title,
                  action: wikiUpdate.created ? ("created" as const) : ("updated" as const),
                  version: wikiUpdate.version,
                  updated_at: wikiUpdate.updated_at,
                },
              ]
            : undefined,
        };

        history.push({ id: uid("msg-u"), role: "user", content: message, run_id: runId });
        history.push({ id: uid("msg-a"), role: "assistant", content: plan.answer, run_id: runId });
        state.refsByRun[runId] = plan.refs;
        state.runs[runId] = {
          run_id: runId,
          session_id: sessionId,
          request_id: requestId,
          status: "completed",
          route: plan.route,
          agent: plan.route,
          usage,
          elapsed_ms: result.elapsed_ms,
          created_at: nowIso(),
        };
        send("done", result);
      } finally {
        state.busySessions.delete(sessionId);
        if (!closed) {
          try {
            controller.close();
          } catch {
            // already closed
          }
        }
      }
    },
  });

  return new Response(responseStream, {
    status: 200,
    headers: {
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "no-cache",
    },
  });
}

/* ------------------------------ main router ------------------------------ */

export async function mockFetch(inputPath: string, init: RequestInit = {}): Promise<Response> {
  const url = new URL(inputPath, "http://mock.local");
  const pathname = decodePath(url.pathname);
  const method = (init.method || "GET").toUpperCase();
  const params = url.searchParams;

  if (!pathname.startsWith("/__mock")) {
    await sleep(Math.min(mockDelayMs, 25));
  }

  let jsonBody: Record<string, unknown> = {};
  if (init.body && typeof init.body === "string") {
    try {
      jsonBody = JSON.parse(init.body) as Record<string, unknown>;
    } catch {
      jsonBody = {};
    }
  }

  // Health
  if (method === "GET" && pathname === "/health") {
    const data: HealthResponse = { status: "ok" };
    return jsonResponse(data);
  }

  // Sessions
  if (method === "GET" && pathname === "/capabilities") {
    return jsonResponse({
      retrieval: { personal: true, web: true },
      memory_files: true,
      references: true,
      sessions: { rename: true, title: true },
      mock: true,
    });
  }
  if (method === "POST" && pathname === "/sessions") {
    const session = { session_id: uid("s-mock"), title: "", created_at: nowIso() };
    state.sessions.unshift(session);
    state.histories[session.session_id] = [];
    return jsonResponse({ session_id: session.session_id, title: "" }, 201);
  }
  if (method === "GET" && pathname === "/sessions") {
    const items: SessionItem[] = [...state.sessions].sort((a, b) =>
      b.created_at.localeCompare(a.created_at),
    );
    return jsonResponse(items);
  }
  let match = /^\/sessions\/([^/]+)\/history$/.exec(pathname);
  if (method === "GET" && match) {
    const id = match[1];
    if (!state.sessions.some((s) => s.session_id === id)) {
      return errorResponse(404, "Session not found");
    }
    return jsonResponse(state.histories[id] ?? []);
  }
  match = /^\/sessions\/([^/]+)$/.exec(pathname);
  if (method === "PATCH" && match) {
    const session = state.sessions.find((s) => s.session_id === match![1]);
    if (!session) return errorResponse(404, "Session not found");
    const title = typeof jsonBody.title === "string" ? jsonBody.title.trim() : "";
    if (!title || title.length > 80) {
      return errorResponse(422, "Session title must be 1-80 characters.");
    }
    session.title = title;
    return jsonResponse({ session_id: session.session_id, title: session.title, created_at: session.created_at });
  }
  if (method === "DELETE" && match) {
    const id = match[1];
    if (!state.sessions.some((s) => s.session_id === id)) {
      return errorResponse(404, "Session not found");
    }
    state.sessions = state.sessions.filter((s) => s.session_id !== id);
    delete state.histories[id];
    return new Response(null, { status: 204 });
  }

  // Chat
  if (method === "POST" && pathname === "/chat") {
    return mockChatResponse(
      jsonBody as {
        session_id?: string;
        request_id?: string;
        message?: string;
        stream?: boolean;
        options?: { retrieval?: { web?: boolean; personal?: boolean } };
        attachments?: string[];
      },
      init.signal,
    );
  }

  // Runs
  match = /^\/runs\/([^/]+)\/references$/.exec(pathname);
  if (method === "GET" && match) {
    const runId = match[1];
    const items = (state.refsByRun[runId] ?? []).map((item) => ({
      ...item,
      cited: true,
      status: "cited",
    }));
    return jsonResponse({
      run_id: runId,
      supported: true,
      items,
      retrieved_count: items.length,
      cited_count: items.length,
      invalid_citations: [],
      mock: true,
    });
  }
  match = /^\/runs\/([^/]+)$/.exec(pathname);
  if (method === "GET" && match) {
    const run = state.runs[match[1]];
    if (!run) return errorResponse(404, "Run not found");
    return jsonResponse(run);
  }

  // Documents
  if (method === "POST" && pathname === "/knowledge/documents") {
    const form = init.body as FormData | undefined;
    if (!(form instanceof FormData)) return errorResponse(422, "multipart/form-data required");
    const file = form.get("file");
    if (!(file instanceof File)) return errorResponse(422, "file is required");
    const titleField = form.get("title");
    const title = (typeof titleField === "string" && titleField.trim()) || file.name.replace(/\.[^.]+$/, "");
    const existing = state.docs.find((d) => d.file_name === file.name && d.file_size === file.size);
    if (existing) {
      const payload: UploadDocumentResponse = { document_id: existing.document_id, duplicate: true, document: existing };
      return jsonResponse(payload, 200);
    }
    const docId = uid("doc-mock");
    const failing = /fail|bad|error/i.test(file.name);
    const now = nowIso();
    const ext = (file.name.split(".").pop() || "txt").toLowerCase();
    const doc: KnowledgeDocument = {
      document_id: docId,
      title,
      category: null,
      organization: null,
      data_origin: "personal",
      file_name: file.name,
      file_type: ext,
      file_size: file.size,
      processing_status: failing ? "failed" : "ready",
      processing_error: failing ? "文档解析失败：文件内容无法识别（Mock 演示）。" : null,
      chunk_count: failing ? 0 : Math.max(1, Math.round(file.size / 680)),
      indexed_at: failing ? null : now,
      source_url: typeof form.get("source_url") === "string" ? (form.get("source_url") as string) || null : null,
      metadata: {},
      is_seed: false,
      created_at: now,
      updated_at: now,
    };
    state.docs.unshift(doc);
    if (!failing) mockDocText[docId] = `# ${title}\n\n（Mock 演示原文，共 ${file.size} 字节。）\n\n文件已成功完成解析与索引。`;
    const payload: UploadDocumentResponse = { document_id: docId, duplicate: false, document: doc };
    return jsonResponse(payload, 201);
  }
  if (method === "GET" && pathname === "/knowledge/documents") {
    const titleQuery = params.get("title")?.toLowerCase() ?? "";
    const page = Math.max(1, Number(params.get("page") || 1));
    const pageSize = Math.min(100, Math.max(1, Number(params.get("page_size") || 20)));
    const filtered = state.docs.filter((doc) =>
      titleQuery ? doc.title.toLowerCase().includes(titleQuery) || doc.file_name.toLowerCase().includes(titleQuery) : true,
    );
    const sorted = [...filtered].sort((a, b) => b.created_at.localeCompare(a.created_at));
    const data: DocumentListResponse = {
      items: sorted.slice((page - 1) * pageSize, page * pageSize),
      total: sorted.length,
      page,
      page_size: pageSize,
    };
    return jsonResponse(data);
  }
  match = /^\/knowledge\/documents\/([^/]+)\/status$/.exec(pathname);
  if (method === "GET" && match) {
    const doc = state.docs.find((d) => d.document_id === match![1]);
    if (!doc) return errorResponse(404, "Knowledge document not found.");
    return jsonResponse({
      document_id: doc.document_id,
      status: doc.processing_status,
      error: doc.processing_error,
      chunk_count: doc.chunk_count,
      indexed_at: doc.indexed_at,
      updated_at: doc.updated_at,
    });
  }
  match = /^\/knowledge\/documents\/([^/]+)\/file$/.exec(pathname);
  if (method === "GET" && match) {
    const doc = state.docs.find((d) => d.document_id === match![1]);
    if (!doc) return errorResponse(404, "Knowledge document not found.");
    const text = mockDocText[doc.document_id] ?? `# ${doc.title}\n\n（Mock 演示原文）`;
    return new Response(text, {
      status: 200,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(doc.file_name)}`,
      },
    });
  }
  match = /^\/knowledge\/documents\/([^/]+)\/reprocess$/.exec(pathname);
  if (method === "POST" && match) {
    const doc = state.docs.find((d) => d.document_id === match![1]);
    if (!doc) return errorResponse(404, "Knowledge document not found.");
    const failing = /fail|bad|error/i.test(doc.file_name);
    doc.processing_status = failing ? "failed" : "ready";
    doc.processing_error = failing ? "重新解析失败：文件内容仍无法识别（Mock 演示）。" : null;
    doc.chunk_count = failing ? 0 : 14;
    doc.indexed_at = failing ? null : nowIso();
    doc.updated_at = nowIso();
    return jsonResponse({ ...doc });
  }
  match = /^\/knowledge\/documents\/([^/]+)$/.exec(pathname);
  if (match) {
    const id = match[1];
    const index = state.docs.findIndex((d) => d.document_id === id);
    if (index === -1) return errorResponse(404, "Knowledge document not found.");
    if (method === "GET") return jsonResponse({ ...state.docs[index] });
    if (method === "DELETE") {
      state.docs.splice(index, 1);
      return new Response(null, { status: 204 });
    }
  }

  // Wiki
  if (method === "GET" && pathname === "/wiki/settings") return jsonResponse(state.wikiSettings);
  if (method === "PUT" && pathname === "/wiki/settings") {
    state.wikiSettings = { wiki_auto_save: jsonBody.auto_save !== false };
    return jsonResponse(state.wikiSettings);
  }
  if (method === "GET" && pathname === "/wiki/pages") {
    const items = [...state.wiki.entries()]
      .map(([path, entry]) => ({
        path,
        title: entry.title,
        summary: entry.summary,
        tags: entry.tags,
        updated_at: entry.updated_at,
        created_at: entry.created_at,
        size: serializeWiki(entry).length,
        valid: true,
      }))
      .sort((a, b) => a.path.localeCompare(b.path));
    const data: WikiPageListResponse = { items, total: items.length };
    return jsonResponse(data);
  }
  if (method === "GET" && pathname === "/wiki/index") {
    const rows = [...state.wiki.entries()]
      .map(([path, entry]) => `| [${path}](${path}) | ${entry.title} | ${entry.updated_at} |`)
      .join("\n");
    return jsonResponse({
      path: "wiki/index.md",
      content: `# Wiki 索引\n\n| 页面 | 标题 | 更新时间 |\n| --- | --- | --- |\n${rows}\n`,
      version: hash64(rows),
    });
  }
  match = /^\/wiki\/pages\/(.+)$/.exec(pathname);
  if (match) {
    const relPath = match[1];
    if (relPath === "index.md") return errorResponse(422, "wiki/index.md is maintained by the program.");
    const entry = state.wiki.get(relPath);
    if (method === "GET") {
      if (!entry) return errorResponse(404, "The file does not exist.");
      return jsonResponse(wikiRead(relPath));
    }
    if (method === "PUT") {
      const content = typeof jsonBody.content === "string" ? jsonBody.content : "";
      const expected = typeof jsonBody.expected_version === "string" ? jsonBody.expected_version : undefined;
      if (!content.trim()) return errorResponse(422, "Wiki page content is empty.");
      if (!expected && entry) {
        return errorResponse(409, "The file already exists.");
      }
      if (expected && !entry) return errorResponse(404, "The file does not exist.");
      if (expected && entry && expected !== entry.version) {
        return errorResponse(409, "The file was changed by another request.");
      }
      const parsed = parseMockFrontMatter(content);
      const body = parsed.body.trim();
      if (!body) return errorResponse(422, "Wiki page body is empty.");
      const previous = entry;
      const title =
        parsed.title ||
        previous?.title ||
        deriveTitle(body, relPath.split("/").pop()?.replace(/\.md$/, "") || "未命名页面");
      const next: MockWikiEntry = {
        title: title.slice(0, 200),
        summary: (parsed.summary || previous?.summary || deriveSummary(body)).slice(0, 600),
        tags: parsed.tags ?? previous?.tags ?? [],
        created_at: previous?.created_at ?? today(),
        updated_at: today(),
        sources: previous?.sources ?? [],
        body,
        version: "",
      };
      next.version = hash64(serializeWiki(next));
      state.wiki.set(relPath, next);
      const payload: WikiSaveResponse = {
        path: relPath,
        version: next.version,
        size: serializeWiki(next).length,
        index: { pages: state.wiki.size, version: hash64(String(state.wiki.size)), invalid: [] },
      };
      return jsonResponse(payload);
    }
    if (method === "DELETE") {
      if (!entry) return errorResponse(404, "The file does not exist.");
      const version = params.get("version") || "";
      if (!version) return errorResponse(422, "version query parameter is required.");
      if (version !== entry.version) return errorResponse(409, "The file was changed by another request.");
      state.wiki.delete(relPath);
      return jsonResponse({
        path: relPath,
        deleted: true,
        index: { pages: state.wiki.size, version: hash64(String(state.wiki.size)), invalid: [] },
      });
    }
  }

  // Memory (proposed Phase 03 integration contract; mock-only implementation)
  if (method === "GET" && pathname === "/memory/files") {
    const order: MemoryFileName[] = ["profile", "progress"];
    const items: MemoryFile[] = order.map((name) => {
      const file = state.memory[name];
      return {
        name,
        label: file.label,
        fileName: file.fileName,
        content: file.content,
        version: file.version,
        updated_at: file.updated_at,
      };
    });
    return jsonResponse({ items });
  }
  match = /^\/memory\/files\/(profile|progress)$/.exec(pathname);
  if (match) {
    const name = match[1] as MemoryFileName;
    const file = state.memory[name];
    if (method === "PUT") {
      const content = typeof jsonBody.content === "string" ? jsonBody.content : "";
      const expected = typeof jsonBody.expected_version === "string" ? jsonBody.expected_version : null;
      if (expected !== file.version) {
        return errorResponse(409, "记忆文件已被其他操作更新（版本冲突），请重新加载最新内容后再保存。");
      }
      file.content = content;
      file.version = hash64(content);
      file.updated_at = nowIso();
      return jsonResponse({
        name,
        label: file.label,
        fileName: file.fileName,
        content: file.content,
        version: file.version,
        updated_at: file.updated_at,
      });
    }
    if (method === "DELETE") {
      const version = params.get("version");
      if (version && version !== file.version) {
        return errorResponse(409, "记忆文件已被其他操作更新（版本冲突），请重新加载后再清除。");
      }
      file.content = "";
      file.version = hash64("");
      file.updated_at = nowIso();
      return jsonResponse({
        name,
        label: file.label,
        fileName: file.fileName,
        content: file.content,
        version: file.version,
        updated_at: file.updated_at,
      });
    }
  }

  return errorResponse(404, "Not Found");
}
