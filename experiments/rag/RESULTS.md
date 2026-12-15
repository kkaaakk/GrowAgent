# 最小 RAG 基线实验结果摘要（Phase 04.2.1）

本结论来自在提交 `d9d6b51a677e644fc95b813340e5c61c9c7fa175` 上真实执行 `python -m experiments.rag.run all --force` 的产物；完整报告、逐题结果和可回查数据位于 Git 忽略目录 `.tmp/rag_experiments/baseline/`（`report.md`、`results.jsonl`、`metrics.json`、`manifest.json` 等）。评测仅使用 `data/benchmark/dev.jsonl` 的 30 道开发题，未运行 120 道测试题，未根据测试集调参。

## 1. 运行配置与数据指纹

- 数据：162 份原始资料 + 162 条元数据；SHA-256 核对不一致 0 份；数据指纹 `3cc191e17288f3dfc1b458610a234af3c9d8f9666b61af7752766118df84d774`。
- 解析：Markdown/TXT/JSON 原生解析；PDF 用 PyMuPDF，2 份无文本层扫描 PDF 与 9 张 PNG 使用 Tesseract `eng+chi_sim` OCR（Tesseract v5.4.0.20240606）。
- 分块：与 Embedding 相同模型的 Tokenizer，`chunk_size=96`、`chunk_overlap=16`、`stride=80`。
- Embedding：`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`，revision `e8f8c211226b894fcb81acc59f3b34ba3efd5f42`（本地缓存），384 维，CPU。
- 模型限制核实：`max_seq_length=128`、`max_position_embeddings=512`、特殊 Token 2 个；Chunk 最大输入 Token 为 98，未超过 128，超限会抛出 `TokenLimitExceeded`，无静默截断。
- 向量索引：3197 × 384 `float32`，`embeddings.npy` 4,910,720 bytes；范数 min/mean/max 均约 1.0，最大偏差 `1.8e-07`，非有限值/零向量/范数异常均为 0。向量化耗时约 45.4 s。
- 检索：L2 归一化 Query 与全部 Chunk 向量点积，余弦相似度降序精确检索；无过滤/重排/聚合。

## 2. 文档解析、分块与向量化统计

| 阶段 | 结果 |
| --- | --- |
| 解析合计 | 162 份全部成功（ok=162，empty=0，failed=0），总文本 835,694 字符，平均 47.774 ms/份，最大 771.054 ms |
| 按格式 | md 74 份 0.234 ms/份；txt 6 份 0.252 ms/份；json 44 份 0.291 ms/份；pdf 29 份 73.607 ms/份（27 份文本层 + 2 份 OCR）；png 9 份 619.244 ms/份（OCR） |
| 分块 | 3197 个 Chunk，覆盖 162 份文档，无未产出 Chunk 的文档 |
| 按格式 Chunk | pdf 2367、json 580、md 220、png 18、txt 12 |
| Token 长度 | min 18 / mean 93.918 / P50 96 / P95 96 / max 96；加入特殊 Token 后最大 98 |
| 重叠额外文本 | 额外字符 160,297（占 Chunk 文本 16.10%）；额外 Token 48,491（16.15%） |
| 向量化 | 3197 行与 `chunks.jsonl` 行号一一对应；384 维；异常值 0 |

## 3. 开发集整体评测指标

有答案题 26 道、无答案题 4 道，金标准证据共 43 条。文档级/证据级指标为 26 道有答案题的按题宏平均；无答案题不进入 Recall 分母。

**文档级指标（去重文档排名）**

| 指标 | K=1 | K=3 | K=5 | K=10 | K=20 |
| --- | --- | --- | --- | --- | --- |
| Hit@K | 0.3077 | 0.3846 | 0.5385 | 0.6538 | 0.8077 |
| Recall@K | 0.2885 | 0.3654 | 0.5192 | 0.6346 | 0.7692 |
| Precision@K | 0.3077 | 0.1410 | 0.1154 | 0.0731 | 0.0462 |
| MRR@K | 0.3077 | 0.3397 | 0.3744 | 0.3875 | 0.3966 |

**证据级指标（原始 Chunk 排名，单 Chunk 完整匹配文档 ID + 文本 + 原文定位）**

| 指标 | K=1 | K=3 | K=5 | K=10 | K=20 |
| --- | --- | --- | --- | --- | --- |
| Evidence Recall@K | 0.0962 | 0.1635 | 0.2404 | 0.2404 | 0.2692 |
| Evidence Precision@K | 0.1154 | 0.0769 | 0.0615 | 0.0308 | 0.0192 |
| All Evidence Hit@K | 0.0769 | 0.1538 | 0.2308 | 0.2308 | 0.2308 |

**其他指标**

| 指标 | K=1 | K=3 | K=5 | K=10 | K=20 |
| --- | --- | --- | --- | --- | --- |
| Excluded Source Rate@K（全部 30 题） | 0.0333 | 0.0333 | 0.0333 | 0.0667 | 0.1000 |
| Excluded Source Rate@K（4 道含排除来源题） | 0.2500 | 0.2500 | 0.2500 | 0.5000 | 0.7500 |
| 重复文档比例@K（全部 30 题） | 0.0000 | 0.1444 | 0.2000 | 0.2967 | 0.4133 |
| 重复证据比例@K（26 道有答案题） | 0.0000 | 0.0000 | 0.0000 | 0.0000 | 0.0000 |
| 返回文本 Token 数@K（均值） | 92.23 | 280.97 | 467.13 | 931.23 | 1865.10 |

检索延迟（30 题单题调用，含 Query Embedding/L2 归一化 + 全量余弦点积 + 排序 + Top-K 组装，不含索引加载/评测/磁盘 IO）：均值 18.879 ms，P50 18.805 ms，P95 22.585 ms，min 14.327 ms，max 23.697 ms（Embedding 均值 18.277 ms，相似度检索均值 0.602 ms）。

无答案 4 题（不参与 Recall，无拒答阈值）：Top-1 相似度均值 0.6212、最大 0.6468；Top-5 均值 0.5785；Top-20 均值 0.5269（各题 0.4457–0.5841）。

## 4. 各问题类型检索表现（K=5 / K=20 摘要）

| 问题类型 | 题数 | Hit@5 | Hit@20 | Recall@20 | MRR@10 | Ev Recall@5 | Ev Recall@20 | All Ev Hit@5 | All Ev Hit@20 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 基础事实 `single_hop` | 5 | 0.4000 | 0.6000 | 0.6000 | 0.2500 | 0.4000 | 0.4000 | 0.4000 | 0.4000 |
| 精确检索 `exact_match` | 4 | 1.0000 | 1.0000 | 1.0000 | 0.8750 | 0.0000 | 0.0000 | 0.0000 | 0.0000 |
| 语义检索 `semantic_match` | 3 | 0.3333 | 1.0000 | 1.0000 | 0.4000 | 0.3333 | 0.5000 | 0.3333 | 0.3333 |
| 跨文档 `multi_hop` | 7 | 0.2857 | 0.7143 | 0.5714 | 0.2109 | 0.0357 | 0.0714 | 0.0000 | 0.0000 |
| 版本与冲突 `version_conflict` | 3 | 0.6667 | 1.0000 | 1.0000 | 0.4000 | 0.3333 | 0.3333 | 0.3333 | 0.3333 |
| 表格及图片 `table_image` | 3 | 0.6667 | 0.6667 | 0.6667 | 0.4167 | 0.3333 | 0.3333 | 0.3333 | 0.3333 |
| 误导来源 `misleading` | 1 | 1.0000 | 1.0000 | 1.0000 | 0.2000 | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| 无答案 `unanswerable` | 4 | — | — | — | — | — | — | — | 仅记录相似度分布 |

完整 K=1/3/5/10/20 分类指标及 Evidence Precision 见 `metrics.json` 与 `report.md`。

## 5. 典型失败案例与初步归因

Top-20 下 43 条金标准证据有 33 条未被单个 Chunk 完整匹配（涉及 20 道有答案题）：`not_retrieved_topk` 27 条、`chunking_boundary` 4 条、`parsing_missing_text` 1 条、`locator_mismatch` 1 条。

- **解析/OCR 问题（1+1 条）**：`D017` 的 PNG 看板（`S07F`）。OCR 未识别“质检待复核”标签（`parsing_missing_text`），且“等待转运 23”对应 OCR 行区域与金标准区域不相交（`locator_mismatch`）。属 PNG 图表 OCR 能力限制，不是检索排序结果。
- **分块边界问题（4 条）**：`D003`（`S05E`，37 Token 证据）、`D012`（`S07A`，34 Token）、`D021`（`P006` PDF 第 1 页，36 Token）、`D022`（`R012` JSON `/campaign/Remedy` 长值）。解析文本包含证据，但 96 Token 窗口 + 16 Token 重叠使完整证据与兼容定位落在两个 Chunk，索引中不存在单个 Chunk 完整匹配；属固定窗口分块限制。
- **检索未召回（27 条，未区分 Embedding 表达与排序）**：匹配 Chunk 存在于索引但原始排名 >20，例如 `D002`（`S05A`，最佳排名 78）、`D005`（`S05C` 第 53/346 名）、`D009`（`S05D` 的 JSON 控制项，最佳排名 2984）、`D024`（`R012`，第 158 名）、`D025`/`D028`（`E005`/`E006`/`E008`/`E009` 数值字段，第 944–1621 名）。本基线不做消融时无法可靠区分是短窗口/JSON 展开的 Embedding 表达不足还是排序问题，已在指标与报告中明确标记 `not_retrieved_topk`，不作无证据归因。
- **错误/排除来源召回（3 次）**：`D007` 的误导转传 `S05H` 排第 1（相似度 0.6797；该题金标准证据 `S05C` 仍在 Top-5 命中）；`D016` 的旧版 `S07G` 排第 10；`D022` 的旧版 `R011` 排第 14。基线按要求不做元数据过滤、权威性或版本排序，属纯向量检索的已知基线现象。
- **跨文档**：`multi_hop` 7 题的 All Evidence Hit@20 为 0，Evidence Recall@20 为 0.0714；多证据题目受上述分块边界与排名靠后叠加影响。

## 6. 复现

```powershell
uv venv .venv-rag --python 3.11
uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements.txt
$env:TESSDATA_PREFIX = 'C:/Users/zpbcool/tessdata'  # 本机 chi_sim 数据目录；或配置 parsing.ocr.tessdata_dir
.venv-rag/Scripts/python.exe -m experiments.rag.run all --force
```

工程测试：`.venv-rag/Scripts/python.exe -m pytest -q tests/test_rag_baseline.py`（19 passed）。
