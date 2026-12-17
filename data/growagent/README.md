# GrowAgent 个人资料测试集（v1）

本目录是 Phase 03 个人资料 RAG 的小规模合成测试集，用于工程链路验证与检索质量回归，**不包含任何真实个人简历、企业内部资料或用户隐私**。所有人名、学校、项目指标和经历均为虚构。

## 组成

| 用户 | 资料数 | 格式 |
| --- | --- | --- |
| alice | 12 | Markdown、TXT、PDF、DOCX、PPTX、PNG |
| bob | 6 | Markdown、TXT、PDF、DOCX、PNG |

- `documents/<user_id>/`：原始文件，目录名与 API 认证身份一致。
- `manifest.jsonl`：文件路径、标题、格式、大小和 SHA-256；由 `scripts/build_personal_dataset.py` 生成。
- `qa.jsonl`：17 道问题，覆盖关键词、语义、跨文档、原文页码、OCR、无资料、跨用户隔离。

## 问题字段

| 字段 | 含义 |
| --- | --- |
| `id` | 稳定问题 ID |
| `user_id` | 提问用户 |
| `question` | 自然语言问题 |
| `answerable` | 当前用户资料中是否存在答案 |
| `gold_doc_ids` | 文档级金标准，相对 `documents/` |
| `gold_evidence` | 证据级金标准，必须能在原文中找到的连续文本 |
| `expected_pages` | 期望命中的页码（PDF） |
| `isolation_doc_ids` | 其他用户的资料，检索结果不得出现 |
| `tags` | 题型标签 |

## 指标口径

- 文档级：`Hit@K`、`Recall@K`、`MRR@K`，按去重后的文档排序计算。
- 证据级：`EvidenceRecall@K`、`AllEvidenceHit@K`，按 `gold_evidence` 是否出现在 Top-K Chunk 文本中计算。
- 定位：`PageHit@K`，检查命中 Chunk 的真实 locator 是否包含期望页码。
- 隔离：`CrossUserLeak@K`，检查结果中是否出现 `isolation_doc_ids` 或其他用户文档。
- 无资料：`NoAnswerLeak@K`，对 `answerable=false` 且无隔离金标准的问题，记录 Top-K 是否返回了任意文档；不将其误计为命中。

正式 Dense / BM25 / Hybrid / Reranker 策略对照留给 Phase 04；本阶段只记录生产 Hybrid 链路的基础表现和失败案例。

## 复现

```powershell
# 重新生成原始文件与 manifest（需要 experiments/rag 的解析依赖环境）
.venv-rag/Scripts/python.exe scripts/build_personal_dataset.py

# 入库并执行检索评测（需要 PostgreSQL + Milvus + BGE-M3）
uv run --group rag python scripts/evaluate_personal_rag.py --database-url $env:POR_DATABASE_URL
```

数据版本：`growagent-personal-qa-v1`。修改资料或问题时请同时更新 `manifest.jsonl` 与 `qa.jsonl`，并在验收报告中记录新版本。
