import type { ChatMessage, KnowledgeDocument, ReferenceItem } from "@/types/api";

export interface MockWikiSeed {
  path: string;
  title: string;
  summary: string;
  tags: string[];
  created_at: string;
  updated_at: string;
  sources: { session_id?: string; run_id?: string; document_id?: string; locator?: string }[];
  body: string;
}

export const mockWikiSeeds: MockWikiSeed[] = [
  {
    path: "learning/conditional-probability.md",
    title: "条件概率与贝叶斯公式学习笔记",
    summary: "从篮球投篮例子理解条件概率、乘法公式与贝叶斯公式，并整理常见易错点。",
    tags: ["概率论", "学习笔记"],
    created_at: "2026-12-14",
    updated_at: "2026-12-16",
    sources: [{ session_id: "s-demo-001", run_id: "mock-run-a1b2c3d4" }],
    body: `# 条件概率与贝叶斯公式

## 核心定义

在事件 $B$ 已经发生的条件下，事件 $A$ 发生的条件概率为：

$$
P(A \\mid B) = \\frac{P(AB)}{P(B)}, \\quad P(B) > 0
$$

由条件概率可以直接得到**乘法公式**：

$$
P(AB) = P(A \\mid B)\\,P(B) = P(B \\mid A)\\,P(A)
$$

## 贝叶斯公式

当把 $P(A)$ 看作先验概率、$P(B \\mid A)$ 看作似然时，观察到 $B$ 之后的后验概率为：

$$
P(A \\mid B) = \\frac{P(B \\mid A)\\,P(A)}{P(B)}
$$

> 易错点：分母 $P(B)$ 要用全概率公式展开，不能直接把 $P(B \\mid A)$ 当成 $P(B)$。

## 全概率公式

设 $A_1, A_2, \\dots, A_n$ 是样本空间的一个划分，则：

$$
P(B) = \\sum_{i=1}^{n} P(B \\mid A_i)\\,P(A_i)
$$

## 篮球例子对照

| 情境 | 已知信息 | 要求 |
| --- | --- | --- |
| 两罚全中 | 第一次命中率 0.8，第二次在第一次命中后为 0.9 | $P(\\text{两罚全中}) = 0.8 \\times 0.9$ |
| 已知罚中一球 | 两罚全中 / 至少罚中一球 | 条件概率缩小样本空间 |
| 来源判断 | 80% 来自 A 设施，命中率不同 | 用贝叶斯公式反推后验 |

\`\`\`python
def bayes(prior: float, likelihood: float, evidence: float) -> float:
    """根据先验、似然与证据概率计算后验概率。"""
    return prior * likelihood / evidence

# 例：某设施命中率 0.9，占全部投篮的 0.6
p_a = 0.6
p_b_given_a = 0.9
p_b = p_b_given_a * p_a + 0.5 * (1 - p_a)
print(bayes(p_a, p_b_given_a, p_b))  # 0.7714...
\`\`\`

## 下一步

- 完成第三章课后题 3.4–3.9，重点练习"先验 / 似然"的区分。
- 尝试用条件概率解释"已知至少命中一球"类问题的样本空间变化。
`,
  },
  {
    path: "projects/pulseflow-design.md",
    title: "PulseFlow 实时触达系统设计决策",
    summary: "记录 PulseFlow 的模块划分、事件幂等策略与待验证事项，作为后续开发的基线。",
    tags: ["项目", "系统设计"],
    created_at: "2026-12-15",
    updated_at: "2026-12-16",
    sources: [{ session_id: "s-demo-002", run_id: "mock-run-9f8e7d6c" }],
    body: `# PulseFlow 设计决策

## 背景

PulseFlow 是一个面向用户行为事件的实时分析与智能触达系统，目标是在事件到达后的秒级窗口内完成规则匹配与触达编排。

## 已确认的技术决策

1. **事件幂等**：以 \`event_id + user_id\` 建立唯一索引，消费端使用 Redis 去重并设置 24 小时过期。
2. **状态机**：触达任务状态流转为 \`pending → running → succeeded / failed → retrying\`，任何状态变更都写入审计表。
3. **分布式锁**：同一用户的连续事件按 \`user_id\` 加 Redisson 锁，锁续期交给看门狗。
4. **消息队列**：事件接入使用 Kafka，延迟重试使用 RabbitMQ 死信队列。

## 模块划分

| 模块 | 职责 | 关键接口 |
| --- | --- | --- |
| 事件接入 | 校验、去重、落库 | \`POST /events\` |
| 规则引擎 | 条件匹配与频控 | \`RuleMatcher\` |
| 触达编排 | 渠道选择、模板渲染 | \`JourneyExecutor\` |
| 任务调度 | 延迟任务与重试 | XXL-JOB |

## 候选方案（待验证）

- 是否引入 ClickHouse 存明细事件：数据量达到 500 万/日后评估，当前仍用 MySQL 归档表。
- 归因窗口：7 天点击归因 vs 24 小时归因尚未定论，需和产品确认口径。

## 待办

- [ ] 补充失败重试的退避策略与最大重试次数
- [ ] 压测 Kafka 消费端在 2000 TPS 下的延迟
`,
  },
  {
    path: "career/interview-review.md",
    title: "数据分析实习面试复盘",
    summary: "整理一面中的 SQL 窗口函数、指标拆解问题与下次准备重点。",
    tags: ["面试", "求职"],
    created_at: "2026-12-13",
    updated_at: "2026-12-13",
    sources: [{ session_id: "s-demo-002", run_id: "mock-run-4a4b4c4d" }],
    body: `# 数据分析实习面试复盘

## 本轮表现

- **SQL**：窗口函数取每组最新一条记录的回答基本完整，但 \`ROW_NUMBER\` 与 \`RANK\` 的区别解释得不够清楚。
- **指标拆解**：日活下降 10% 的归因，回答了渠道、版本、活动三个维度，遗漏了数据口径变化。
- **业务题**：留存曲线分层的思路清晰，但缺少量化验证方案。

## 需要补强

1. 复盘 \`ROW_NUMBER / RANK / DENSE_RANK\` 在并列场景的差异。
2. 准备一套"指标异常波动"的排查清单：数据质量 → 口径 → 渠道 → 用户分层 → 实验。
3. 用 SQL 手写一遍次日留存与 7 日留存，并能口述执行计划。

## 下次面试前

- 重做两道窗口函数高频题（Top-N per group、连续登录）。
- 把 PulseFlow 的项目指标量化为 STAR 描述。
`,
  },
];

export const mockDocumentsSeed: KnowledgeDocument[] = [
  {
    document_id: "doc-mock-001",
    title: "数据分析实习简历（林晓）",
    category: "resume",
    organization: null,
    data_origin: "personal",
    file_name: "数据分析实习简历-林晓.md",
    file_type: "md",
    file_size: 8420,
    processing_status: "ready",
    processing_error: null,
    chunk_count: 12,
    indexed_at: "2026-12-15T09:24:10+08:00",
    source_url: null,
    metadata: {},
    is_seed: false,
    created_at: "2026-12-15T09:24:08+08:00",
    updated_at: "2026-12-15T09:24:10+08:00",
  },
  {
    document_id: "doc-mock-002",
    title: "概率论课程笔记（第三章）",
    category: "course",
    organization: "统计学院",
    data_origin: "personal",
    file_name: "概率论-第三章-条件概率.pdf",
    file_type: "pdf",
    file_size: 2_148_320,
    processing_status: "ready",
    processing_error: null,
    chunk_count: 48,
    indexed_at: "2026-12-14T20:02:44+08:00",
    source_url: null,
    metadata: {},
    is_seed: false,
    created_at: "2026-12-14T20:01:02+08:00",
    updated_at: "2026-12-14T20:02:44+08:00",
  },
  {
    document_id: "doc-mock-003",
    title: "PulseFlow 演示截图",
    category: "project",
    organization: null,
    data_origin: "personal",
    file_name: "pulseflow-demo.png",
    file_type: "png",
    file_size: 1_204_882,
    processing_status: "failed",
    processing_error: "图片 OCR 解析失败：未检测到可用文本区域。",
    chunk_count: 0,
    indexed_at: null,
    source_url: null,
    metadata: {},
    is_seed: false,
    created_at: "2026-12-16T14:10:00+08:00",
    updated_at: "2026-12-16T14:10:21+08:00",
  },
  {
    document_id: "doc-mock-004",
    title: "数据结构课程设计报告",
    category: "course",
    organization: "计算机学院",
    data_origin: "personal",
    file_name: "数据结构课设报告.docx",
    file_type: "docx",
    file_size: 486_912,
    processing_status: "ready",
    processing_error: null,
    chunk_count: 26,
    indexed_at: "2026-12-12T16:40:18+08:00",
    source_url: null,
    metadata: {},
    is_seed: false,
    created_at: "2026-12-12T16:39:50+08:00",
    updated_at: "2026-12-12T16:40:18+08:00",
  },
];

export const mockDocText: Record<string, string> = {
  "doc-mock-001": `# 林晓 · 数据分析实习简历

## 教育背景
统计学专业大三，GPA 3.7/4.0，主修概率论、数理统计、回归分析、数据库原理。

## 项目经历
- **校园二手交易平台数据分析**：使用 SQL 与 Python 完成留存分析，按渠道拆分次日留存并输出改进建议。
- **PulseFlow 实时用户行为分析**：负责事件模型与幂等设计，使用 Kafka + Redis 完成去重链路原型。

## 技能
SQL（窗口函数、CTE）、Python（pandas、matplotlib）、Tableau、基础统计学实验设计。`,
  "doc-mock-002": `概率论 第三章 条件概率与独立性

3.1 条件概率的定义：P(A|B) = P(AB) / P(B)，P(B) > 0
3.2 乘法公式：P(AB) = P(A|B)P(B)
3.3 全概率公式与贝叶斯公式
例 3.4 某工厂三条生产线次品率分别为 2%、3%、4%，产量占比为 50%、30%、20%……
3.5 事件的独立性

（Mock 演示文本，仅用于界面展示。）`,
  "doc-mock-004": `数据结构课程设计报告

题目：基于哈希表的校园导航系统
一、需求分析
二、总体设计（图、邻接表、哈希索引）
三、详细实现与复杂度分析
四、测试用例与总结`,
};

export const mockMemorySeed = {
  profile: {
    label: "用户画像",
    fileName: "profile.md",
    content: `# 用户画像

## 背景
- 统计学专业大三学生（2026-12-10）
- 正在系统学习概率论与数理统计，准备数据分析方向实习（2026-12-12）

## 长期目标
- 希望进入互联网公司从事数据分析 / 数据科学岗位（2026-12-12）

## 稳定偏好
- 喜欢用篮球比赛、投篮命中率等具体例子理解抽象概念（2026-12-10）
- 学习时偏好先看直观例子，再看公式推导（2026-12-14）

## 知识基础
- 掌握 SQL 常用查询与窗口函数（2026-12-13）
- 了解 Python 数据分析基础，正在补充统计推断（2026-12-13）`,
  },
  progress: {
    label: "学习与项目进展",
    fileName: "progress.md",
    content: `# 学习与项目进展

## 当前进度
- 条件概率：已学习定义与乘法公式，正在练习贝叶斯公式应用题（2026-12-16）
- PulseFlow：完成需求梳理与表结构初稿，待补充幂等与重试设计（2026-12-15）
- 数据分析实习面试：已完成一面，正在复盘 SQL 窗口函数（2026-12-13）

## 近期计划
- 12 月下旬完成概率论第三章课后题 3.4–3.9（2026-12-16）
- 寒假前完成两份数据分析项目复盘（2026-12-15）

## 待解决问题
- 贝叶斯公式中先验概率与似然的选择容易混淆（2026-12-16）
- PulseFlow 失败重试的退避策略尚未确定（2026-12-15）`,
  },
};

export const mockSessionSeeds: { session_id: string; title: string; created_at: string; history: ChatMessage[] }[] = [
  {
    session_id: "s-demo-001",
    title: "用篮球例子理解条件概率",
    created_at: "2026-12-16T10:12:00+08:00",
    history: [
      {
        role: "user",
        content: "我是统计学专业大三学生，喜欢用篮球举例。请教我条件概率。",
      },
      {
        role: "assistant",
        content: `条件概率描述的是**在已知某个事件发生的条件下，另一个事件发生的可能性**。用篮球来理解会很直观。

## 从投篮说起

假设一名球员第一次罚球命中率是 $0.8$；如果第一次命中，第二次命中率是 $0.9$。

- $P(\\text{第一次命中}) = 0.8$
- $P(\\text{第二次命中} \\mid \\text{第一次命中}) = 0.9$

那么两次都命中的概率就是：

$$
P(AB) = P(A \\mid B)\\,P(B) = 0.9 \\times 0.8 = 0.72
$$

## 和普通概率的区别

| 问题 | 样本空间 | 结果 |
| --- | --- | --- |
| 两次都命中 | 全部投篮情形 | $0.72$ |
| 已知第一次命中，第二次也命中 | 只剩第一次命中的情形 | $0.9$ |

关键点是：**条件概率会缩小样本空间**，分母从"所有情形"变成"已知条件包含的情形"。

## 小练习

如果已知这名球员两次罚球至少命中一次，那么两次都命中的概率是多少？可以先写一下你的思路，我们再一起核对。`,
      },
    ],
  },
  {
    session_id: "s-demo-002",
    title: "结合简历分析实习准备重点",
    created_at: "2026-12-15T19:40:00+08:00",
    history: [
      {
        role: "user",
        content: "结合我的简历，帮我看看数据分析实习岗位需要重点准备什么？",
      },
      {
        role: "assistant",
        content: `结合你的简历和当前进度，我建议把准备重点放在三块：

1. **SQL 实战**：窗口函数（\`ROW_NUMBER\` / \`RANK\` / \`DENSE_RANK\`）、留存与漏斗分析，你的项目里已经用到留存拆分，可以进一步沉淀成可讲述的案例。
2. **统计基础**：假设检验与实验设计是面试高频，和你的概率论复习可以衔接起来。
3. **项目表达**：把 PulseFlow 的幂等设计量化成"解决了什么问题、你的决策是什么、结果如何"的 STAR 结构。

> 具体岗位要求会随公司变化，建议投递前再对照 JD 核对技能关键词。`,
      },
    ],
  },
];

export const mockReferencesByScenario: {
  career: ReferenceItem[];
  learning: ReferenceItem[];
  web: ReferenceItem[];
} = {
  career: [
    {
      id: "KB-a10000000000000000000001",
      kind: "personal",
      title: "数据分析实习简历（林晓） · 项目经历",
      snippet:
        "校园二手交易平台数据分析：使用 SQL 与 Python 完成留存分析，按渠道拆分次日留存并输出改进建议。",
      locator: "个人资料 数据分析实习简历（林晓） · chunk doc-mock-001-0004",
      document_id: "doc-mock-001",
      score: 0.87,
      mock: true,
    },
    {
      id: "KB-a10000000000000000000002",
      kind: "personal",
      title: "概率论课程笔记（第三章） · 条件概率",
      snippet:
        "3.3 全概率公式与贝叶斯公式；例 3.4 某工厂三条生产线次品率分别为 2%、3%、4%……",
      locator: "个人资料 概率论课程笔记（第三章） · 第 12 页 · chunk doc-mock-002-0011",
      document_id: "doc-mock-002",
      score: 0.74,
      mock: true,
    },
    {
      id: "WEB-a10000000000000000000003",
      kind: "web",
      title: "数据分析实习岗位常见技能要求（示例来源）",
      snippet: "多数岗位要求 SQL、Python、统计基础与业务分析能力，并看重项目复盘表达。",
      url: "https://example.com/data-analyst-intern",
      locator: "网络检索示例结果（Mock）",
      score: 0.63,
      mock: true,
    },
  ],
  learning: [
    {
      id: "KB-a10000000000000000000010",
      kind: "personal",
      title: "概率论课程笔记（第三章） · 乘法公式",
      snippet:
        "3.2 乘法公式：P(AB) = P(A|B)P(B)；适用于已知条件逐层相乘的场景。",
      locator: "个人资料 概率论课程笔记（第三章） · 第 10 页 · chunk doc-mock-002-0009",
      document_id: "doc-mock-002",
      score: 0.91,
      mock: true,
    },
  ],
  web: [
    {
      id: "WEB-a10000000000000000000011",
      kind: "web",
      title: "条件概率与贝叶斯公式：直观理解（示例来源）",
      snippet: "通过具体情境说明先验概率、似然与后验概率之间的关系。",
      url: "https://example.com/bayes-intuition",
      locator: "网络检索示例结果（Mock）",
      score: 0.7,
      mock: true,
    },
  ],
};
