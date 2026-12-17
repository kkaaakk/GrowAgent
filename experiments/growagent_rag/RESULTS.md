# GrowAgent 个人资料 RAG 评测结果

- 数据集：`growagent-personal-qa-v1`
- 运行时间：2026-12-17T09:21:58+08:00
- 文档：18 份，用户：alice, bob
- 集合：`grow_knowledge_eval_v1`；候选 20，返回 Top-5，RRF k=60
- 模型：`BAAI/bge-m3`（cpu），Reranker：disabled

## 汇总

| 指标 | K=1 | K=3 | K=5 |
| --- | --- | --- | --- |
| 文档 Hit | 0.8462 | 1.0000 | 1.0000 |
| 文档 Recall | 0.8077 | 0.9615 | 1.0000 |
| MRR | 0.8462 | 0.9231 | 0.9231 |
| 证据 Recall | 0.7308 | 1.0000 | 1.0000 |
| 全部证据命中 | 0.6923 | 1.0000 | 1.0000 |

- 页码命中：1.0
- 跨用户泄漏次数：0
- 无资料问题：4，Top-K 仍返回资料次数：4（Agent 需明确说明未检索到）
- 检索延迟 mean / P50 / P95：286.08 / 277.17 / 355.67 ms

## 逐题结果

| ID | 用户 | 可答 | Hit@K | MRR@K | 证据命中 | 页码 | 失败原因 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A01 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A02 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A03 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A04 | alice | 是 | True | 1.0 | 1/1 | True | — |
| A05 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A06 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A07 | alice | 是 | True | 1.0 | 1/1 | None | — |
| A08 | alice | 是 | True | 1.0 | 2/2 | None | — |
| A09 | alice | 否 | None | 0.0 | 0/0 | None | — |
| A10 | alice | 否 | None | 0.0 | 0/0 | None | — |
| B01 | bob | 是 | True | 0.5 | 1/1 | None | — |
| B02 | bob | 是 | True | 0.5 | 1/1 | None | — |
| B03 | bob | 是 | True | 1.0 | 1/1 | None | — |
| B04 | bob | 是 | True | 1.0 | 1/1 | None | — |
| B05 | bob | 是 | True | 1.0 | 1/1 | None | — |
| B06 | bob | 否 | None | 0.0 | 0/0 | None | — |
| B07 | bob | 否 | None | 0.0 | 0/0 | None | — |

## 失败案例与限制

- 文档级指标按去重后的文档排序；证据级指标按 Chunk 文本包含金标准原文计算。
- 无资料问题不适用 Hit/Recall；检索仍会返回最近的 Chunk，必须由 Agent 明确说明未检索到。
- PDF/图片的页码来自 Docling provenance；Markdown/TXT 没有页码，以章节和字符区间定位。
- 本轮只验证工程链路与新业务可用性，未做 Dense/BM25/Hybrid/Reranker 对照。
