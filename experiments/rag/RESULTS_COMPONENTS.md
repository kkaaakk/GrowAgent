# Phase 04.2.2 成熟组件实验结果摘要

本摘要来自真实执行 `experiments.rag.components_run` 的产物，完整报告见 Git 忽略目录
`.tmp/rag_experiments/components/report_hybrid.md`，逐题结果与指标位于
`.tmp/rag_experiments/components/eval_hybrid/<mode>/` 与 `manifest.json`。
仅使用 `data/benchmark/dev.jsonl` 的 30 道开发题，未运行 120 道测试题，未修改金标准或放宽证据匹配规则；
冻结基线直接从 `.tmp/rag_experiments/baseline/` 复用，未改写原基线产物。

## 1. 运行环境与配置

- 数据：162 份资料 + 162 条元数据，SHA-256 核对 162/162 通过，数据指纹
  `3cc191e17288f3dfc1b458610a234af3c9d8f9666b61af7752766118df84d774`。
- 环境：Python 3.11.9 / Windows；16 逻辑 CPU、15.29 GB 内存、NVIDIA RTX 4060 Laptop GPU，
  但本机 torch 为 `2.15.0+cpu`（CUDA 不可用），Embedding 与 Reranker 均使用 CPU。
- 组件：Docling 2.159.0（docling-core 2.110.0 / docling-parse 7.29.1 / docling-ibm-models 4.0.5）、
  RapidOCR 3.10.1 + onnxruntime 1.32.0、LangChain Text Splitters 1.2.0、FlagEmbedding 1.4.2、
  PyMilvus 3.0.5、Milvus Standalone 2.6.6、BAAI/bge-m3（revision
  `e44369c5623cc146f016da906583db4ee0e3488d`）、BAAI/bge-reranker-v2-m3（revision
  `e099d4b9cdbd291b1569d416f19aaa6523570bc3`）。BGE 模型从 ModelScope 下载并按固定 SHA-256 校验。
- 主实验分块策略 `hybrid`（Docling HybridChunker，max_tokens=480）；递归分块
  `recursive`（RecursiveCharacterTextSplitter，chunk_size=480 / overlap=64）已构建验证。
- Token 长度使用 BGE-M3 配套 XLMRobertaTokenizer；Embedding max_length=512、batch_size=8。
- 检索统一 candidate_k=20、rrf_k=60；评测 K=1/3/5/10/20。

## 2. 解析 / 分块 / 向量化 / 索引耗时与覆盖

| 阶段 | 结果 |
| --- | --- |
| 解析 | 162/162 成功（ok=162，empty=0，failed=0），分段总数 8629，文本 825,542 字符，耗时 **347.776 s**（约 5.8 min，CPU + RapidOCR）；解析异常 82 条均为 PDF 文本项 `multiple_provenance`（保留首个来源并显式记录） |
| 分块（hybrid） | 1137 Chunk 覆盖 162 份文档；Token min/mean/P50/P95/max = 7 / 228.114 / 181 / 476 / 480；加入特殊 Token 最大 482；耗时 **11.946 s**；异常 13 条 `table_item_split_across_chunks`（长表格跨 Chunk，表格定位按整表 item 记录） |
| 分块（recursive） | 700 Chunk 覆盖 162 份文档；Token mean 377.926、max 480；字符重叠比例 5.07%；耗时 6.072 s；无异常 |
| Embedding | 1137 × 1024 float32，L2 范数 min/mean/max=1.000000，非有限/零向量/异常 0，截断 Chunk 0；模型加载 3.577 s，编码 **525.392 s**（约 8.8 min，CPU），阶段总耗时 558.106 s；向量文件 4,657,280 bytes |
| Milvus 写入/索引 | 集合 `por_phase0422_hybrid_v1`，1137 行；创建集合 0.669 s、写入 0.607 s、索引构建 1.035 s、加载 0.635 s，合计 **2.953 s**；索引 HNSW(COSINE) + SPARSE_INVERTED_INDEX(BM25)；`text` 字段 analyzer=`{"type":"chinese"}`，BM25 函数 `text_bm25` 生成 `sparse` |

数据质量校验：43/43 条金标准证据在解析文本中满足现有匹配规则（`parsed_ok=True`），且 43/43 均能在
`hybrid` Chunk 集合中找到至少一个完整匹配 Chunk；`hybrid` 分块 span 质量统计为 exact 7280、table_item 61、partial 21。

## 3. 30 道开发题评测对照（K=5 / K=20）

| 配置 | K=5 Hit | K=5 Recall | K=5 EvRecall | K=5 AllEvHit | K=20 Hit | K=20 Recall | K=20 MRR | K=20 EvRecall | K=20 EvPrecision | K=20 AllEvHit | Excluded@20（全部） | DupDoc@20 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Phase 04.2.1 基线（冻结） | 0.5385 | 0.5192 | 0.2404 | 0.2308 | 0.8077 | 0.7692 | 0.3966 | 0.2692 | 0.0192 | 0.2308 | 0.1000 | 0.4133 |
| 成熟组件 + Dense | 0.8462 | 0.7885 | 0.6827 | 0.6154 | 1.0000 | 0.9808 | 0.7101 | 0.8558 | 0.0596 | 0.8077 | 0.1333 | 0.2367 |
| 成熟组件 + BM25 | 0.7692 | 0.6923 | 0.5897 | 0.5385 | 0.9615 | 0.9231 | 0.6522 | 0.8205 | 0.0558 | 0.7692 | 0.1000 | 0.2750 |
| 成熟组件 + Hybrid | 0.9615 | 0.9231 | 0.7917 | 0.6923 | 1.0000 | 0.9808 | 0.7833 | 0.9487 | 0.0654 | 0.9231 | 0.1333 | 0.2483 |
| 成熟组件 + Hybrid + Reranker | 0.8846 | 0.8269 | 0.7083 | 0.6538 | 1.0000 | 0.9808 | 0.7846 | 0.9487 | 0.0654 | 0.9231 | 0.1333 | 0.2483 |

完整 K=1/3/5/10/20 的文档级 Precision、证据级 Precision、重复证据比例、各题型表现与排除来源明细见
`report_hybrid.md` 与各模式 `metrics.json`。

## 4. 检索延迟与 Reranker 额外开销（30 题单题调用，ms）

| 配置 | mean | P50 | P95 | Embedding mean | Search mean | Rerank mean |
| --- | --- | --- | --- | --- | --- | --- |
| 基线 | 18.879 | 18.805 | 22.585 | 18.277 | 0.602 | — |
| Dense | 340.391 | 284.212 | 342.157 | 326.935 | 13.449 | 0.000 |
| BM25 | 8.242 | 7.619 | 11.210 | 0.000 | 8.235 | 0.000 |
| Hybrid | 286.315 | 283.726 | 335.048 | 277.141 | 9.166 | 0.000 |
| Hybrid + Reranker | 11159.614 | 10035.736 | 15695.182 | 276.924 | 12.881 | **10869.798** |

说明：延迟不含模型/集合加载与评测匹配；Reranker 对 20 个候选 Chunk 逐题打分，CPU 下端到端单题约 11 s
（P95 约 15.7 s）。为避免两个大模型同时驻留导致 CPU 内存抖动，Reranker 模式的 30 题查询向量与逐题
embedding 延迟在仅加载 Embedding 模型阶段实测并回放，`embedding_ms` 已计入总延迟。

## 5. 排除来源、失败案例与初步归因

- 证据未命中（Top-20）：基线 33 条（`not_retrieved_topk` 27、`chunking_boundary` 4、`parsing_missing_text` 1、
  `locator_mismatch` 1）；成熟链路 Dense 6 条、BM25 9 条、Hybrid 3 条、Hybrid+Reranker 3 条，均为
  `not_retrieved_topk`。剩余 3 条为 D014（S07A，`饰条供应代码为 QTR-17。`）与 D028 的 E008/E009（`6.0`/`8.0`），
  未进入 Top-20 候选集；因候选集外未获取全局排名，按规则统一记为 `not_retrieved_topk`。
- 排除来源召回（4 道含排除来源题）：基线 Excluded@5=0.25；Dense 1.00、BM25 0.75、Hybrid 0.75、
  Hybrid+Reranker 0.75（@20：基线 0.75，Dense 1.00，BM25 0.75，Hybrid/Reranker 1.00）。典型为
  D007 的误导转传 S05H 在 Dense/Hybrid/Reranker 排第 1，D005 的 S05G 在 BM25/Dense/Hybrid/Reranker 均靠前。
  本阶段未启用元数据/权威性/版本过滤（`retrieval.filter_expr` 预留且默认关闭），属已知基线现象。
- Reranker 观察：同候选集下 K=1 MRR 由 Hybrid 0.6538 升至 0.6923，但 K=5 文档 Hit 由 0.9615 降至
  0.8846，Top-20 证据指标不变（候选集相同）；CPU 额外开销均值约 10.9 s/题。该现象混合排序与截断位置效应，
  需下一阶段专项消融确认，不在此推断单组件因果。
- 解析/分块边界：Docling 表格序列化文本按单元格/行重建（去掉 Markdown 管道符以保持冻结评测规则可匹配），
  长表格跨 Chunk 时使用整表 item 来源定位并记录 `table_item_split_across_chunks`；PDF 多项 provenance 保留首个并记录
  `multiple_provenance`。Phase 04.2.1 基线没有这些组件字段，因此基线与成熟组件链路的整体差异不能直接归因于单个组件。

## 6. 复现与验证

```powershell
uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements-components.txt
.venv-rag/Scripts/python.exe -m experiments.rag.download_models --dest .tmp/rag_models
docker compose -f experiments/rag/milvus.compose.yaml up -d
.venv-rag/Scripts/python.exe -m experiments.rag.components_run all --strategy hybrid
.venv-rag/Scripts/python.exe -m experiments.rag.components_run chunk --strategy recursive
```

验证记录：`tests/test_rag_baseline.py` 19 passed；`tests/test_rag_components.py` 8 passed；
生产测试套件（`.venv`，未设置 `POR_TEST_DATABASE_URL`）13 passed、19 skipped（数据库与实验依赖未安装时的条件跳过）；
`ruff check src scripts tests experiments` 全部通过。

## 7. 已知限制与下一阶段

- 本阶段未运行 120 道测试题、未做大规模参数搜索、未做严格单组件消融；4 组成熟链路对照均使用 `hybrid` 分块，
  `recursive` 分块已验证构建与单元测试，但未做完整 4 模式评测。
- CPU 推理资源受限：Embedding 编码 1137 Chunk 约 8.8 min，Reranker 单题约 10.9 s；GPU 推理未启用。
- 元数据过滤仅预留接口（`retrieval.filter_expr`），未开展业务策略；Reranker 对 K=5 的负向影响、表格/图片来源精度
  与跨文档多证据检索作为 Phase 04.2.3 专项。
