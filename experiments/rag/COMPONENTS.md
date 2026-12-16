# Phase 04.2.2 成熟 RAG 组件集成

在 `experiments/rag/` 下引入成熟 RAG 组件，建设与 Phase 04.2.1 最小基线并存的标准实验链路。
不修改 `src/por`、生产 Agent、DBOS Workflow、Harness 或知识资产管理链路；不运行 120 道测试题；
不改写 `.tmp/rag_experiments/baseline/` 中的基线产物。

## 组件与职责

| 环节 | 组件 | 版本 | 职责 / 实现 |
| --- | --- | --- | --- |
| 文档解析 | Docling | 2.159.0（docling-core 2.110.0 / docling-parse 7.29.1 / docling-ibm-models 4.0.5） | Markdown、PDF、PNG 的布局/标题/表格/页码坐标解析；输出统一分段与 `docling_docs.jsonl` |
| JSON/TXT 解析 | 原生解析 | 复用 Phase 04.2.1 `parsing.py` | JSON Pointer 行展开、TXT 行号定位 |
| OCR | Docling + RapidOCR | rapidocr 3.10.1 / onnxruntime 1.32.0 | 扫描 PDF 页面与 PNG 图片的 OCR，保留区域 bbox |
| 递归分块 | LangChain Text Splitters | langchain-text-splitters 1.2.0 | `RecursiveCharacterTextSplitter.from_huggingface_tokenizer`，字符分隔符递归切分 |
| 结构化分块 | Docling HybridChunker | docling-core 2.110.0 | 基于 DoclingDocument 标题层级/表格结构的 Token 感知分块；图片 OCR 子项通过序列化器 `traverse_pictures=True` 纳入 |
| Tokenizer | BGE-M3 配套 Tokenizer | BAAI/bge-m3（ModelScope revision `e44369c5623cc146f016da906583db4ee0e3488d`） | 分块长度统计与模型输入上限校验（max_length=512） |
| Embedding | BAAI/bge-m3（FlagEmbedding） | FlagEmbedding 1.4.2，1024 维 | `BGEM3FlagModel` dense 向量，L2 归一化 |
| 向量数据库 | Milvus Standalone | `milvusdb/milvus:v2.6.6`（etcd v3.5.18 + MinIO 2025.5.24） | 独立 Docker Compose 项目 `por-rag-components` |
| 数据库客户端 | PyMilvus | 3.0.5 | 集合 schema、写入、索引、Dense/BM25/Hybrid 检索 |
| 语义检索 | Milvus Dense Search | HNSW + COSINE | Query 由 BGE-M3 向量化，检索同一条 Milvus 记录 |
| 关键词检索 | Milvus BM25 | `SPARSE_FLOAT_VECTOR` + BM25 函数，`text` 字段 analyzer=`chinese` | 中文分词 BM25 检索 |
| 混合检索 | Milvus Hybrid Search | Dense + BM25 + `RRFRanker(k=60)` | 候选数统一 `candidate_k=20` |
| 重排序 | BAAI/bge-reranker-v2-m3（FlagEmbedding） | revision `e099d4b9cdbd291b1569d416f19aaa6523570bc3`，max_length=512，batch_size=4 | 对 Hybrid 候选 Chunk 精排（CPU 推理） |
| 检索评测 | 现有评测器 | `evaluation.evaluate_questions` | 文档级/证据级/其他指标与失败归因原样复用，匹配规则未放宽 |

## 目录

| 文件 | 说明 |
| --- | --- |
| `components_config.yaml` | 唯一组件链路配置（解析、分块、Embedding、Milvus、检索、Reranker、评测） |
| `requirements-components.txt` | 增量实验依赖（含基线依赖 `-r requirements.txt`，精确版本） |
| `download_models.py` | 从 ModelScope 下载 BGE-M3 / BGE-Reranker-v2-M3，按仓内固定 revision 与 SHA-256 校验 |
| `milvus.compose.yaml` | Milvus Standalone + etcd + MinIO 独立 Compose 配置；数据卷位于 `.tmp/milvus/` |
| `components_parsing.py` | Docling 解析器、统一分段/来源定位、原生 JSON/TXT 复用、解析统计与异常记录 |
| `components_chunking.py` | HybridChunker 与 Recursive 两种分块策略、BGE Tokenizer 计数、Chunk 统一封装与 span 映射 |
| `components_embedding.py` | FlagEmbedding BGE-M3 向量化与 BGE-Reranker 封装、向量校验、截断记录 |
| `components_milvus.py` | 集合 schema/索引/写入、Dense/BM25/Hybrid 检索、Hybrid+Reranker、元数据过滤参数预留 |
| `components_report.py` | 对照报告 Markdown 生成 |
| `components_run.py` | 统一入口、指纹缓存、阶段编排、30 题评测与产物清单 |

## 安装与运行

实验依赖继续使用原有 `.venv-rag`（增量安装，不写入生产 `pyproject.toml` / `uv.lock`）。
验证环境：Windows，Python 3.11.9，CPU（torch 2.15.0+cpu），15.3 GB 内存，NVIDIA RTX 4060（未安装 CUDA torch，实际推理使用 CPU）。直接访问 huggingface.co 不可用，因此 BGE 模型改从 ModelScope 镜像下载并做 SHA-256 校验；Docling 模型已预下载到 `.tmp/rag_models/docling`（通过 `HF_ENDPOINT=https://hf-mirror.com` 下载）。

```powershell
uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements-components.txt

# BGE-M3 / Reranker 模型（ModelScope，固定 revision + SHA-256）
.venv-rag/Scripts/python.exe -m experiments.rag.download_models --dest .tmp/rag_models

# 启动 Milvus Standalone（独立项目，不触碰其他任务容器/数据库）
docker compose -f experiments/rag/milvus.compose.yaml up -d

# 全链路（默认 strategy=hybrid；可改为 --strategy recursive）
.venv-rag/Scripts/python.exe -m experiments.rag.components_run all --strategy hybrid

# 分阶段
.venv-rag/Scripts/python.exe -m experiments.rag.components_run parse
.venv-rag/Scripts/python.exe -m experiments.rag.components_run chunk --strategy hybrid
.venv-rag/Scripts/python.exe -m experiments.rag.components_run chunk --strategy recursive
.venv-rag/Scripts/python.exe -m experiments.rag.components_run embed --strategy hybrid
.venv-rag/Scripts/python.exe -m experiments.rag.components_run index --strategy hybrid
.venv-rag/Scripts/python.exe -m experiments.rag.components_run evaluate --strategy hybrid
.venv-rag/Scripts/python.exe -m experiments.rag.components_run search --mode hybrid_rerank --query "DX-09 对应什么作业，有什么前提？" --k 5
```

`--force` 忽略本次命令所执行阶段及其上游的缓存；默认按指纹复用解析、分块、Embedding、集合行数一致时复用 Milvus 索引。

## 产物（Git 忽略，`.tmp/rag_experiments/components/`）

| 文件 | 内容 |
| --- | --- |
| `parsed.jsonl` | 162 份资料统一记录：状态、错误、解析方法、耗时、文本、分段、char 偏移、来源定位、异常 |
| `docling_docs.jsonl` | 112 份 Docling 文档的 `DoclingDocument` 序列化结构（供 HybridChunker/结构回溯） |
| `chunks_<strategy>.jsonl` | Chunk 统一封装：`chunk_id`、`doc_id`、文本、Token 数、来源 spans、标题、metadata |
| `embeddings_<strategy>.npy` | float32 归一化 BGE-M3 向量，与 chunks 行一一对应 |
| `eval_<strategy>/<mode>/results.jsonl` | 30 题逐题检索结果、来源定位、证据命中、延迟（含 `rerank_ms`）与失败归因 |
| `eval_<strategy>/<mode>/metrics.json` | 整体/按题型的文档级、证据级、排除来源、重复文档、延迟与失败分析指标 |
| `manifest.json` | 配置、Git、数据指纹、环境/组件版本、解析/分块/Embedding/索引阶段指纹与缓存状态、产物 SHA-256 |
| `report_<strategy>.md` | 自动生成的完整对照报告 |

冻结基线产物保留在 `.tmp/rag_experiments/baseline/`，不会覆盖。真实实验指标、组件耗时、失败归因与复现记录摘要见
[`RESULTS_COMPONENTS.md`](./RESULTS_COMPONENTS.md)；完整自动生成报告位于
`.tmp/rag_experiments/components/report_hybrid.md`。

## 关键实现约定

- 所有 162 份资料使用相同 `doc_id` 与原始元数据；解析失败、空文本、缺失 provenance、多 provenance、表格整项定位等异常逐条写入记录的 `anomalies` 并在 manifest/报告汇总。
- 统一解析文本由分段按阅读顺序拼接；Markdown 保留完整 `heading_path`（标题层级），PDF 将 Docling 左下方坐标转换为 `pdf_points_top_left`，PNG 转换为 `image_pixels_top_left`；JSON/TXT 沿用原生 locator。
- 表格解析文本按行拼接单元格（无 Markdown `|` 管道符），以保持冻结评测规则下原始文本连续匹配；表格结构仍由 Docling 解析并在 Chunk 中按整表来源定位（跨多个 Chunk 时记录 `table_item_split_across_chunks`）。
- HybridChunker 的 Chunk 文本为带标题上下文的 contextualized 文本，`body_text` 保存正文；图片 OCR 子项通过 `ChunkingDocSerializer(params=MarkdownParams(traverse_pictures=True))` 纳入分块。JSON/TXT 在 Hybrid 策略下包装为仅含文本项的 `DoclingDocument` 后由同一 HybridChunker 分块，其 span 映射回原生分段。
- Chunk ID 格式 `{doc_id}-{chunk_index:04d}-{sha256(text)[:12]}`，相同解析/分块配置下稳定；Chunk 长度使用 BGE-M3 Tokenizer 计算，`max_tokens=480`、`max_length=512`，对超限/截断风险显式记录。
- Milvus 一条记录同时包含 `chunk_id`、`doc_id`、`text`、`dense_vector`、`sparse`（BM25 函数生成）、`token_count`、`chunk_index`、`strategy`、`file_type`、`locator`、`metadata`；`text` 字段启用 `chinese` analyzer 并绑定 BM25 函数。
- 检索返回 `rank`、`chunk_id`、`doc_id`、`text`、`score`、`score_kind`、`token_count`、`locator`、`metadata` 等；`hybrid_rerank` 额外保留 `hybrid_score`/`hybrid_rank`，延迟拆分 `embedding_ms`/`search_ms`/`rerank_ms`。`retrieval.filter_expr` 预留 Milvus 表达式过滤入口，本阶段默认关闭。
- 评测仅复用 `data/benchmark/dev.jsonl` 30 题；基线结果直接从 `.tmp/rag_experiments/baseline/metrics.json` 复用，不重写基线目录。
