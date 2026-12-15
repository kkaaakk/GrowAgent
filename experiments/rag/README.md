# Phase 04.2.1 最小 RAG 基线

本目录是一条独立于生产研究链路的最小 RAG 实验基线：对现有 162 份固定原始资料做基础解析、固定 Token 窗口分块、真实 Embedding 与纯向量余弦检索，并在 30 道开发题 `data/benchmark/dev.jsonl` 上完成可重复评测。

不修改 `src/por` 中的 Agent、Workflow 与知识资产管理逻辑；不运行 120 道测试题。实验产物写入 Git 忽略的 `.tmp/rag_experiments/baseline/`。

## 目录与职责

| 文件 | 职责 |
| --- | --- |
| `config.yaml` | 唯一实验配置：数据路径、解析/OCR、分块、Embedding、检索与评测 K 值 |
| `requirements.txt` | 实验专用依赖（独立于生产运行依赖，精确版本） |
| `parsing.py` | 五种格式基础解析、统一解析记录、来源定位、解析统计与异常记录 |
| `indexing.py` | 模型/Tokenizer 限制核实、固定 Token 窗口分块、Embedding 校验、JSONL/NPY 存储 |
| `retrieval.py` | L2 归一化 Query、NumPy 余弦相似度精确检索与 Top-K 结果封装 |
| `evaluation.py` | 证据匹配、文档级/证据级/其他指标、失败归因与 Markdown 报告生成 |
| `run.py` | 统一入口、数据/模型指纹、缓存复用与失效、Manifest 汇总 |

运行产物（`.tmp/rag_experiments/baseline/`，已忽略）：

| 文件 | 内容 |
| --- | --- |
| `parsed.jsonl` | 每份资料一行：状态、错误、耗时、解析文本、分段定位、原始元数据 |
| `chunks.jsonl` | 每行一个 Chunk：`chunk_id`、`doc_id`、原文切片、Token 数、多来源定位与来源元数据 |
| `embeddings.npy` | `float32` 矩阵，行顺序与 `chunks.jsonl` 行号一一对应，已 L2 归一化 |
| `results.jsonl` | 30 道开发题逐题检索结果、证据命中明细、失败归因、延迟与相似度统计 |
| `metrics.json` | 整体及按问题类型的全量指标、分母、指标定义、失败分析汇总 |
| `manifest.json` | 实验配置、Git 提交、数据指纹、模型版本、运行环境、阶段缓存状态与产物指纹 |
| `report.md` | 基于真实产物自动生成的完整基线实验报告 |

## 基线技术方案

| 环节 | 实现 |
| --- | --- |
| 数据来源 | `data/knowledge/public_opinion/` + `data/metadata/documents.jsonl`（不经 PostgreSQL/知识资产 API） |
| Markdown | UTF-8 原生读取，按 ATX 标题分段，保留 `heading_path`、字符区间与行号；围栏代码块中的 `#` 不当作标题 |
| TXT | UTF-8 原生读取，保留正文与 1-based 行号 |
| JSON | 原生 `json.loads` 后按叶子展开为 `<JSON Pointer> \| <字段名>: <值>` 行，保留字段名、值与 RFC 6901 JSON Pointer |
| 普通 PDF | PyMuPDF `page.get_text("text")` 按页提取，保留 1-based 页码 |
| 扫描 PDF / PNG | 无文本层页面渲染 2× 后使用 Tesseract OCR；PNG 整图 OCR。按 OCR 行保存文本和区域坐标（PDF 点坐标 / 图像像素坐标） |
| 分块 | 使用 Embedding 模型自身 Tokenizer 的固定 Token 滑动窗口：`chunk_size=96`、`chunk_overlap=16`、`stride=80` |
| Embedding | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`，`normalize_embeddings=True`，CPU batch=64 |
| 向量存储 | 本地 `NumPy` 文件 `embeddings.npy` + `chunks.jsonl` |
| 检索 | 归一化 Query 与全部 Chunk 向量的点积（余弦相似度），降序排序返回 Top-K；无过滤、无重排、无文档聚合 |
| 评测 | 仅 `data/benchmark/dev.jsonl` 30 题，K=1/3/5/10/20 |

### 已核实的模型输入限制

- 模型快照：`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`，缓存 revision `e8f8c211226b894fcb81acc59f3b34ba3efd5f42`，输出维度 **384**。
- `config.json` / `sentence_bert_config.json`：`max_position_embeddings=512`，`sentence-transformers` 的 `max_seq_length=128`（实际生效上限取 128）。
- Tokenizer：同一快照的 `TokenizersBackend`，`[CLS]`/`[SEP]` 共 2 个特殊 Token。基线窗口 96 Token 加入特殊 Token 后为 98 Token，不超过 128。
- 分块代码对每个 Chunk 重新分词并校验 `input_token_count <= effective_max_input_tokens`；超过模型限制直接抛出 `TokenLimitExceeded`，不静默截断。

## 安装与复现

实验依赖独立安装，不写入生产 `pyproject.toml` / `uv.lock`。Python 3.11：

```powershell
uv venv .venv-rag --python 3.11
uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements.txt
```

OCR 系统依赖：Tesseract 5.x 及 `eng`、`chi_sim` 语言数据。若语言数据不在默认 `tessdata/`，设置 `TESSDATA_PREFIX`（或在本机临时配置中设置 `parsing.ocr.tessdata_dir` / `tesseract_cmd`，不要提交机器路径）。模型优先读取本地 Hugging Face 缓存，缺失时回退 Hub 下载；实际来源与 revision 记录在 `manifest.json`。

统一入口（仓库根目录执行）：

```powershell
# 完整基线：解析 -> 分块与向量索引 -> 开发集评测 -> 报告
.venv-rag/Scripts/python.exe -m experiments.rag.run all

# 单阶段
.venv-rag/Scripts/python.exe -m experiments.rag.run parse
.venv-rag/Scripts/python.exe -m experiments.rag.run index
.venv-rag/Scripts/python.exe -m experiments.rag.run search --query "DX-09 对应什么作业，有什么前提？" --k 5
.venv-rag/Scripts/python.exe -m experiments.rag.run evaluate
```

`--force` 忽略全部缓存重建；默认按指纹复用上游产物。完整 `all` 每次会重新执行 30 题评测（检索延迟为真实测量）。

工程测试：

```powershell
.venv-rag/Scripts/python.exe -m pytest -q tests/test_rag_baseline.py
```

## 统一解析结构与定位

`parsed.jsonl` 每份资料一行，统一字段至少包含 `doc_id`、`text`、`locator`、`metadata`、`segments`、`status`、`error`、`elapsed_ms`、`text_chars`。`status` 为 `ok` / `empty` / `failed`，失败与空文本均显式记录并进入解析统计。

每个分段 `segments[i]` 带原文偏移和定位：

- Markdown：`{"file_type": "md", "heading_path": ["标题", "小节"]}`，顶层文本为原始 Markdown 全文，分段按原文字符区间切分。
- TXT：`{"file_type": "txt", "line_start": 1, "line_end": N}`。
- JSON：`{"file_type": "json", "json_pointer": "/controls/1/failed", "field_name": "failed"}`；JSON 值中的换行折叠为空格，字段名、指针与值保持同行对应。
- PDF：文本页 `{"file_type": "pdf", "page": 1, "extraction": "text"}`；OCR 行额外带 `region`（`pdf_points_top_left`）。
- PNG：OCR 行 `{"file_type": "png", "page": 1, "region": [x0, y0, x1, y1], "coordinate_system": "image_pixels_top_left"}`。

## 分块、Embedding 与缓存

- Chunk 不跨文档；Chunk 文本是原始解析文本的字符切片，不是 Token ID 序列。
- `chunk_id = "{doc_id}-{chunk_index:04d}-{sha256(chunk_text)[:12]}"`，在相同解析与分块配置下稳定且唯一。
- 每个 Chunk 保存 `token_count`（内容 Token）与 `input_token_count`（含特殊 Token），并保留跨越的所有分段定位（`locator.spans`，必要时多个来源定位，支持跨页/跨小节/多 JSON 指针）。
- 统计 Token 长度分布及相邻 Chunk 交叠字符/Token（重叠额外文本量）。
- `embeddings.npy` 保存前校验：数量等于 Chunk 数、维度等于 384、有限值、无零向量、归一化范数与 1 的偏差阈值 `1e-3`。任一异常直接失败。
- 缓存指纹：
  - `parse`：162 份原始文件 SHA-256（与元数据核对）+ 解析 schema/配置（OCR 语言、PDF 渲染倍率、扫描页阈值）。
  - `chunking`：`parse` 指纹 + 分块参数 + 模型/Tokenizer revision。
  - `embedding`：`chunking` 指纹 + Embedding 模型 revision + 归一化设置 + `sentence-transformers`/`transformers`/`torch` 版本。
  - 上游指纹变化会自动使下游指纹失效；`manifest.json` 记录阶段 `cache_hit` 与产物哈希。

## 检索与评测口径

### 纯向量检索

`DenseRetriever.search(query, k)` 只接收 Query 文本：Embedding 后 L2 归一化，计算与全部 Chunk 向量的点积，`argsort` 降序稳定排序，返回 `rank`、`chunk_id`、`doc_id`、`text`、`score`、`token_count`、`locator`、`metadata`。不使用任何额外排序、过滤或金标准信息。

### 评测单位与公式

指标均为**按题宏平均**（每个问题等权）。文档级/证据级指标只对有答案题（26 道）计算；Excluded Source Rate、重复文档比例、返回 Token 数与延迟在全部 30 题上统计；重复证据比例在有答案题上统计。无答案 4 题不进入 Recall 分母，仅记录结果与相似度分布，不设拒答阈值。

- **文档排名**：将全部 Chunk 按余弦相似度降序排序，按 `doc_id` 去重保留每份文档首次出现的 Chunk，形成完整去重文档排名；文档级指标使用该排名。
- **证据匹配**（单 Chunk 完整匹配）：金标准证据与 Chunk 匹配需同时满足：
  1. `chunk.doc_id == gold.doc_id`；
  2. Chunk 至少一个来源 `span` 与金标准定位兼容：Markdown `heading_path` 完全一致（NFKC/casefold 折叠）；PDF `page` 一致且金标准带 `region` 时与 OCR 行区域相交（坐标系一致）；JSON Pointer 一致；TXT 行区间重叠；PNG 区域相交且坐标系一致；
  3. 在这些兼容 `span` 与 Chunk 交集对应的解析文本切片中，能按 NFKC/casefold/去空白且数字边界安全的方式找到 `gold.evidence_text`。一个 Chunk 必须包含完整证据文本。
- 证据级指标保留**原始 Chunk 排名**（Top-K Chunk）。

| 指标 | 统计单位与公式 |
| --- | --- |
| 文档 Hit@K | 有答案题；`1[Top-K 去重文档中存在任一金标准文档]` 的均值 |
| 文档 Recall@K | 有答案题；`|金标准文档 ∩ Top-K 去重文档| / |金标准文档|` 的均值 |
| 文档 Precision@K | 有答案题；`|金标准文档 ∩ Top-K 去重文档| / K` 的均值（分母固定为 K） |
| 文档 MRR@K | 有答案题；`1 / 首个金标准文档在 Top-K 去重文档中的排名`，未命中为 0，取均值 |
| Evidence Recall@K | 有答案题；`|Top-K Chunk 匹配到的金标准证据数| / |金标准证据数|` 的均值 |
| Evidence Precision@K | 有答案题；`|Top-K 中匹配 ≥1 条金标准证据的 Chunk 数| / K` 的均值 |
| All Evidence Hit@K | 有答案题；`1[全部金标准证据均被 Top-K Chunk 匹配]` 的均值（跨文档题重点指标） |
| Excluded Source Rate@K | 全部 30 题；`1[Top-K Chunk 中出现 excluded_doc_ids 中任一文档]` 的均值（另给 4 道带排除来源题的子集比率） |
| 重复文档比例@K | 全部 30 题；`(Top-K Chunk 数 − Top-K 内唯一文档数) / Top-K 返回 Chunk 数` 的均值 |
| 重复证据比例@K | 有答案题；Top-K 中匹配证据的 Chunk 里，未带来任何新金标准证据（其匹配证据均已由更前排名 Chunk 命中）的比例；无匹配证据 Chunk 记为 0，取均值 |
| 返回文本 Token 数@K | 每题 Top-K Chunk 的 `token_count` 之和；报告均值/P50/P95（全部 30 题） |
| 检索延迟 | 单题检索调用耗时：Query Embedding（含 L2 归一化）+ 全量余弦点积 + 降序排序 + Top-K 结果组装；不含索引加载、评测匹配与磁盘 IO。报告 P50/P95（线性插值）、均值、min/max 及嵌入/检索分段均值 |
| 无答案相似度 | 4 道无答案题 Top-1、Top-5 均值、Top-10 均值、Top-20 均值/范围；不设拒答阈值 |

证据不足/失败归因（`metrics.json -> failure_analysis` 与报告第 6 节）：

- `parsing_missing_text`：定位兼容但解析文本不含证据文本（含 OCR 未识别）。
- `locator_mismatch`：解析结果没有与金标准定位兼容的分段（含 OCR 区域未覆盖）。
- `chunking_boundary`：解析文本含证据，但索引中没有任何单个 Chunk 同时包含完整证据文本与兼容定位。
- `not_retrieved_topk`：匹配 Chunk 存在于索引中，但最佳原始排名在 Top-K 之外。该项无法仅凭本基线区分 Embedding 表达不足与排序问题，明确标记为待后续消融，不作无证据断言。
- 错误/排除来源召回单独列表记录。

## 本阶段边界

仅实现上述最小基线；未引入 BM25、RRF、混合检索、Reranker、Query Rewrite、HyDE、元数据过滤、权威性/版本排序、文档聚合、高级解析框架、视觉大模型、向量数据库、RAG 检索 API、Agent 接入、DBOS 异步索引或 LLM 答案生成。解析/分块的已知限制（如扫描件与图表 OCR 能力、96 Token 窗口导致长证据跨 Chunk）在真实实验报告中如实统计。
