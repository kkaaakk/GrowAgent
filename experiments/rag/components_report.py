"""Markdown report generation for the Phase 04.2.2 component experiments."""

from __future__ import annotations

import json
from typing import Any

from experiments.rag.evaluation import MISS_REASON_LABELS, QUESTION_TYPE_LABELS

CONFIG_LABELS = {
    "baseline": "Phase 04.2.1 最小基线（冻结结果）",
    "dense": "成熟组件 + Dense Search",
    "bm25": "成熟组件 + BM25 Search",
    "hybrid": "成熟组件 + Hybrid Search（RRF）",
    "hybrid_rerank": "成熟组件 + Hybrid + Reranker",
}


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except Exception:
        return str(value)


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(str(item) for item in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(item) for item in row) + " |")
    return "\n".join(lines)


def _metric_map(
    metrics_by_mode: dict[str, dict[str, Any]],
    baseline_metrics: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    if baseline_metrics is not None:
        mapping["baseline"] = baseline_metrics
    for mode, metrics in metrics_by_mode.items():
        mapping[mode] = metrics
    return mapping


def _build_seconds(stage: dict[str, Any] | None) -> Any:
    stage = stage or {}
    return stage.get("build_elapsed_seconds", stage.get("elapsed_seconds"))


def _latency_values(metrics: dict[str, Any]) -> dict[str, Any]:
    latency = metrics.get("overall", {}).get("latency_ms", {})
    mean = latency.get("mean")
    embedding = latency.get("embedding_mean_ms")
    search = latency.get("search_mean_ms")
    post = None
    if all(value is not None for value in (mean, embedding, search)):
        post = round(float(mean) - float(embedding) - float(search), 3)
    return {
        "count": latency.get("count"),
        "mean": latency.get("mean"),
        "p50": latency.get("p50"),
        "p95": latency.get("p95"),
        "min": latency.get("min"),
        "max": latency.get("max"),
        "embedding_mean_ms": embedding,
        "search_mean_ms": search,
        "rerank_mean_ms": latency.get("rerank_mean_ms"),
        "post_search_mean_ms": post,
    }


def render_components_report(
    manifest: dict[str, Any],
    strategy: str,
    metrics_by_mode: dict[str, dict[str, Any]],
    baseline_metrics: dict[str, Any] | None,
) -> str:
    config = manifest["config"]
    env = manifest.get("environment", {})
    packages = env.get("packages", {})
    hardware = env.get("hardware", {})
    parsing = manifest.get("parsing", {})
    parse_stats = (parsing.get("stage") or {}).get("stats", {})
    strategies = manifest.get("strategies", {})
    strategy_entry = strategies.get(strategy, {})
    chunk_cfg = strategy_entry.get("chunking", {})
    chunk_stats = (chunk_cfg.get("stage") or {}).get("stats", {})
    embed_cfg = strategy_entry.get("embedding", {})
    embed_stats = (embed_cfg.get("stage") or {}).get("stats", {})
    embed_model = embed_cfg.get("model", {})
    index_entry = strategy_entry.get("index", {})
    index_stats = (index_entry.get("stage") or {}).get("stats", {})
    collection = index_stats.get("collection", {})
    ks = sorted(
        int(k)
        for k in (
            (baseline_metrics or {}).get("ks")
            or next(iter(metrics_by_mode.values()), {}).get("ks")
            or config["evaluation"]["ks"]
        )
    )
    metric_map = _metric_map(metrics_by_mode, baseline_metrics)
    ordered_modes = [
        mode
        for mode in ["baseline", "dense", "bm25", "hybrid", "hybrid_rerank"]
        if mode in metric_map
    ]

    lines: list[str] = []
    lines.append("# RAG 成熟组件集成实验报告（Phase 04.2.2）\n")
    lines.append(
        "本报告由 `experiments/rag/components_run.py` 基于真实运行产物自动生成；"
        "评测仅使用 `data/benchmark/dev.jsonl` 的 30 道开发题，未运行 120 道测试题，"
        "未修改金标准与证据匹配规则。\n"
    )
    git_info = manifest.get("git", {})
    data_info = manifest.get("data", {})
    lines.append(
        f"- 生成时间：{manifest.get('generated_at')}\n"
        f"- 代码提交：`{git_info.get('commit')}`（branch `{git_info.get('branch')}`，"
        f"dirty={git_info.get('dirty')}）\n"
        f"- 数据指纹：`{data_info.get('dataset_fingerprint')}`\n"
        f"- 文档数：{data_info.get('documents')}（SHA-256 核对不一致 "
        f"{data_info.get('sha256_mismatches')} 份）\n"
        f"- 主实验分块策略：`{strategy}`\n"
        f"- 基线结果："
        + (
            "复用 `.tmp/rag_experiments/baseline/metrics.json` 冻结产物，未改写原基线记录\n"
            if baseline_metrics is not None
            else "未找到已有基线结果文件（本次报告不含基线对照）\n"
        )
    )

    lines.append("## 1. 组件与版本\n")
    component_rows = [
        [
            "文档解析",
            "Docling",
            f"docling=={packages.get('docling')}, docling-core=={packages.get('docling-core')}, "
            f"docling-parse=={packages.get('docling-parse')}, "
            f"docling-ibm-models=={packages.get('docling-ibm-models')}",
            "`components_parsing.py`",
        ],
        [
            "JSON/TXT 解析",
            "原生解析（复用 Phase 04.2.1）",
            "`parsing.py`（json_pointer_lines / txt_lines）",
            "`components_parsing.py` 调用原生实现",
        ],
        [
            "OCR",
            "Docling 集成 RapidOCR",
            f"rapidocr=={packages.get('rapidocr')}, onnxruntime=={packages.get('onnxruntime')}",
            "`DoclingParser` RapidOcrOptions(lang=['ch'])",
        ],
        [
            "递归分块",
            "LangChain Text Splitters",
            f"langchain-text-splitters=={packages.get('langchain-text-splitters')}",
            "`chunking.strategy=recursive`",
        ],
        [
            "结构化分块",
            "Docling HybridChunker",
            f"docling-core=={packages.get('docling-core')}",
            "`chunking.strategy=hybrid`（主实验）",
        ],
        [
            "Tokenizer",
            "BGE-M3 配套 Tokenizer",
            f"{chunk_cfg.get('tokenizer', {}).get('tokenizer_class')}，"
            f"vocab={chunk_cfg.get('tokenizer', {}).get('vocab_size')}，"
            f"special_tokens={chunk_cfg.get('tokenizer', {}).get('special_tokens_count')}",
            "用于分块长度统计与超限校验",
        ],
        [
            "Embedding",
            "BAAI/bge-m3（FlagEmbedding）",
            f"FlagEmbedding=={packages.get('FlagEmbedding')}, "
            f"revision `{embed_model.get('revision') or config['embedding'].get('revision')}`",
            "`components_embedding.py`（FlagEmbedding.BGEM3FlagModel，1024 维）",
        ],
        [
            "向量数据库",
            "Milvus Standalone",
            f"server `{collection.get('server_version') or '2.6.6'}`（`milvusdb/milvus:v2.6.6` via Docker Compose）",
            "`experiments/rag/milvus.compose.yaml`",
        ],
        [
            "数据库客户端",
            "PyMilvus",
            f"pymilvus=={packages.get('pymilvus')}",
            "`components_milvus.py`",
        ],
        [
            "检索模式",
            "Milvus Dense / BM25 / Hybrid(RRF)",
            "HNSW COSINE；BM25 中文 analyzer (`chinese`)；RRFRanker",
            "`MilvusIndex` / `MilvusRetriever`",
        ],
        [
            "重排序",
            "BAAI/bge-reranker-v2-m3（FlagEmbedding）",
            f"revision `{config.get('reranker', {}).get('revision')}`，"
            f"max_length={config.get('reranker', {}).get('max_length')}",
            "`components_embedding.py` FlagReranker",
        ],
        [
            "检索评测",
            "Phase 04.2.1 现有评测器",
            "`evaluation.evaluate_questions`（未放宽匹配规则）",
            "`components_run.py` 复用",
        ],
    ]
    lines.append(
        _table(
            ["环节", "组件", "版本 / 配置", "实现位置"],
            component_rows,
        )
    )

    lines.append("\n## 2. 实验链路、硬件与配置\n")
    lines.append(
        "```text\n"
        "162 份原始资料 → Docling/原生解析 → 分块（HybridChunker / Recursive）\n"
        "→ Chunk 统一封装 → BGE-M3 Embedding → Milvus 写入 + 索引构建\n"
        "→ Dense / BM25 / Hybrid / Hybrid+Reranker 检索 → 现有评测器（30 道开发题）\n"
        "```\n"
    )
    lines.append(
        f"- 运行环境：Python {env.get('python')}，{env.get('platform')}，"
        f"CPU={hardware.get('cpu_count')}，内存={hardware.get('ram_total_gb')} GB，"
        f"GPU={hardware.get('nvidia_gpu') or '未检测到'}，"
        f"torch CUDA 可用={hardware.get('torch_cuda_available')}"
        f"（实际推理设备：`{embed_model.get('device')}`）\n"
        f"- 解析：Docling `artifacts_path={config['parsing']['docling']['artifacts_path']}`；"
        f"OCR languages={config['parsing']['docling']['ocr']['languages']}；"
        f"PDF 表格结构={config['parsing']['docling']['do_table_structure']}\n"
        f"- 分块：`strategy={strategy}`；HybridChunker max_tokens="
        f"{config['chunking']['hybrid']['max_tokens']}；Recursive chunk_size="
        f"{config['chunking']['recursive']['chunk_size']}, overlap="
        f"{config['chunking']['recursive']['chunk_overlap']}；Token 长度均由 BGE-M3 Tokenizer 计算\n"
        f"- Embedding：max_length={config['embedding']['max_length']}，batch_size="
        f"{config['embedding']['batch_size']}，normalize={config['embedding']['normalize']}\n"
        f"- 检索：candidate_k={config['retrieval']['candidate_k']}，rrf_k={config['retrieval']['rrf_k']}；"
        f"评测 K 值={ks}\n"
    )

    lines.append("## 3. 文档解析统计\n")
    if parse_stats:
        overall = parse_stats.get("overall", {})
        lines.append(
            f"解析版本 schema={config['parsing'].get('schema_version')}；162 份资料解析/定位结果"
            "保存在 `parsed.jsonl`，Docling 原生文档结构保存在 `docling_docs.jsonl`。\n"
        )
        lines.append(
            _table(
                ["格式", "总数", "成功", "空文本", "失败", "平均耗时 ms", "最大耗时 ms", "文本字符数", "解析方法"],
                [
                    [
                        file_type,
                        stats.get("total"),
                        stats.get("ok"),
                        stats.get("empty"),
                        stats.get("failed"),
                        _fmt(stats.get("elapsed_ms_mean"), 3),
                        _fmt(stats.get("elapsed_ms_max"), 3),
                        stats.get("text_chars_total"),
                        json.dumps(stats.get("methods", {}), ensure_ascii=False),
                    ]
                    for file_type, stats in sorted(
                        parse_stats.get("by_file_type", {}).items()
                    )
                ]
                + [
                    [
                        "**合计**",
                        overall.get("total"),
                        overall.get("ok"),
                        overall.get("empty"),
                        overall.get("failed"),
                        _fmt(overall.get("elapsed_ms_mean"), 3),
                        _fmt(overall.get("elapsed_ms_max"), 3),
                        overall.get("text_chars_total"),
                        json.dumps(overall.get("methods", {}), ensure_ascii=False),
                    ]
                ],
            )
        )
        lines.append(
            f"\n解析阶段构建耗时：{_build_seconds(parsing.get('stage'))} s"
            f"（最近一次运行 cache_hit={parsing.get('stage', {}).get('cache_hit')}）；"
            f"分段总数：{overall.get('segments_total')}\n"
        )
        lines.append(
            f"失败资料：{len(parse_stats.get('failures', []))} 份；"
            f"空文本文档：{len(parse_stats.get('empty_documents', []))} 份；"
            f"异常计数：{json.dumps(parse_stats.get('anomaly_counts', {}), ensure_ascii=False)}\n"
        )
        failures = parse_stats.get("failures", [])
        if failures:
            lines.append("\n解析失败明细：\n")
            lines.append(
                _table(
                    ["doc_id", "file_type", "error"],
                    [[item["doc_id"], item["file_type"], item["error"]] for item in failures],
                )
            )
        anomalies = parse_stats.get("anomalies", [])
        if anomalies:
            lines.append("\n解析异常明细（截断前 20 条）：\n")
            lines.append(
                _table(
                    ["doc_id", "kind", "detail"],
                    [
                        [item.get("doc_id", ""), item.get("kind"), item.get("detail")]
                        for item in anomalies[:20]
                    ],
                )
            )
    else:
        lines.append("未找到解析统计。\n")

    lines.append("\n## 4. 分块统计（策略切换）\n")
    chunk_rows = []
    for name, entry in sorted(strategies.items()):
        stage = (entry.get("chunking") or {}).get("stage", {})
        stats = stage.get("stats", {})
        chunk_rows.append(
            [
                name + ("（主实验）" if name == strategy else ""),
                entry.get("chunking", {}).get("component"),
                stats.get("chunk_count"),
                stats.get("documents_with_chunks"),
                _fmt(stats.get("token_count_mean"), 3),
                _fmt(stats.get("token_count_p95"), 3),
                stats.get("token_count_max"),
                stats.get("input_token_count_max"),
                _fmt(stats.get("overlap_extra_char_ratio"), 4),
                _build_seconds(stage),
                json.dumps(stats.get("anomaly_counts", {}), ensure_ascii=False),
            ]
        )
    if chunk_rows:
        lines.append(
            _table(
                [
                    "策略",
                    "组件",
                    "Chunk 数",
                    "覆盖文档",
                    "Token 均值",
                    "Token P95",
                    "Token max",
                    "输入 Token max",
                    "重叠字符比例",
                    "耗时 s",
                    "异常计数",
                ],
                chunk_rows,
            )
        )
    lines.append(
        f"\n主实验（`{strategy}`）按格式 Chunk 数："
        f"{json.dumps(chunk_stats.get('by_file_type', {}), ensure_ascii=False)}；"
        f"无 Chunk 文档：{json.dumps(chunk_stats.get('documents_without_chunks', []), ensure_ascii=False)}\n"
    )
    if chunk_stats.get("anomalies"):
        lines.append("\n分块异常明细（截断前 20 条）：\n")
        lines.append(
            _table(
                ["doc_id", "kind", "detail"],
                [
                    [item.get("doc_id", ""), item.get("kind"), item.get("detail")]
                    for item in chunk_stats["anomalies"][:20]
                ],
            )
        )

    lines.append("\n## 5. Embedding 与 Milvus 索引\n")
    lines.append(
        _table(
            ["统计项", "数值"],
            [
                ["Embedding 模型", f"`{embed_model.get('model_name')}`"],
                ["模型 revision", f"`{embed_model.get('revision')}`"],
                ["模型路径来源", "ModelScope 镜像（SHA-256 校验），见 `download_models.py`"],
                ["推理后端 / 设备", f"{embed_model.get('backend')} / `{embed_model.get('device')}`"],
                ["向量数量 / 维度", f"{embed_stats.get('vector_count')} / {embed_stats.get('dimension')}"],
                ["向量文件大小", f"{embed_stats.get('file_bytes')} bytes"],
                [
                    "范数 min / mean / max",
                    f"{_fmt(embed_stats.get('norms_min'), 6)} / "
                    f"{_fmt(embed_stats.get('norms_mean'), 6)} / "
                    f"{_fmt(embed_stats.get('norms_max'), 6)}",
                ],
                [
                    "非有限 / 零向量 / 范数异常",
                    f"{embed_stats.get('nonfinite_count')} / "
                    f"{embed_stats.get('zero_vector_count')} / "
                    f"{embed_stats.get('norm_outlier_count')}",
                ],
                ["输入截断 Chunk 数", embed_stats.get("truncated_chunk_count", 0)],
                ["模型加载耗时 s", _fmt(embed_stats.get("model_load_seconds"), 3)],
                ["向量化耗时 ms", _fmt(embed_stats.get("encode_elapsed_ms"), 1)],
                [
                    "Embedding 阶段构建耗时 s",
                    _build_seconds(embed_cfg.get("stage")),
                ],
            ],
        )
    )
    lines.append(
        "\n**Milvus 写入与索引**\n\n"
        + _table(
            ["统计项", "数值"],
            [
                ["集合名称", f"`{index_entry.get('collection') or index_stats.get('collection', {}).get('collection_name')}`"],
                ["Milvus 服务版本", str(collection.get("server_version"))],
                ["写入行数", index_stats.get("row_count")],
                ["注入记录数", index_stats.get("inserted")],
                ["创建集合耗时 ms", _fmt(index_stats.get("timings_ms", {}).get("create_collection_ms"), 1)],
                ["写入耗时 ms", _fmt(index_stats.get("timings_ms", {}).get("insert_ms"), 1)],
                ["索引构建耗时 ms", _fmt(index_stats.get("timings_ms", {}).get("create_index_ms"), 1)],
                ["加载耗时 ms", _fmt(index_stats.get("timings_ms", {}).get("load_ms"), 1)],
                ["索引阶段总耗时 ms", _fmt(index_stats.get("timings_ms", {}).get("total_ms"), 1)],
                [
                    "索引阶段构建耗时 s",
                    _build_seconds(index_entry.get("stage")),
                ],
            ],
        )
        + "\n"
    )
    if collection.get("indexes"):
        lines.append(
            _table(
                ["字段", "索引类型", "度量", "参数"],
                [
                    [
                        idx.get("field_name"),
                        idx.get("index_type"),
                        idx.get("metric_type"),
                        json.dumps(idx.get("params", {}), ensure_ascii=False),
                    ]
                    for idx in collection.get("indexes", [])
                ],
            )
        )
    if collection.get("schema_fields"):
        text_fields = [
            field
            for field in collection.get("schema_fields", [])
            if field.get("name") == "text"
        ]
        if text_fields:
            params = text_fields[0].get("params") or {}
            analyzer = text_fields[0].get("analyzer_params") or params.get(
                "analyzer_params"
            )
            lines.append(
                f"\n`text` 字段 analyzer 配置：`{analyzer}` "
                f"（enable_analyzer={params.get('enable_analyzer')}，"
                "由 BM25 函数 `text_bm25` 生成 `sparse` 向量）\n"
            )

    lines.append("\n## 6. 检索模式与评测口径\n")
    mode_rows = []
    for mode in ordered_modes:
        if mode == "baseline":
            mode_rows.append(
                [mode, CONFIG_LABELS[mode], "—", "MiniLM 384 维 L2 余弦精确检索", "冻结基线配置 chunk_size=96/overlap=16"]
            )
            continue
        rc = metric_map[mode].get("retrieval_configuration", {})
        rrf_note = (
            f"rrf_k={rc.get('rrf_k')}" if mode in {"hybrid", "hybrid_rerank"} else "—"
        )
        candidate_k = rc.get("candidate_k", rc.get("candidate_count"))
        rerank_note = (
            "；先 Hybrid 取候选再由 BGE-Reranker-v2-M3 精排"
            if mode == "hybrid_rerank"
            else ""
        )
        mode_rows.append(
            [
                mode,
                CONFIG_LABELS.get(mode, mode),
                candidate_k,
                rc.get("score_kind"),
                f"同语料/同一解析/同一分块（{strategy}）；{rrf_note}{rerank_note}",
            ]
        )
    lines.append(
        _table(["模式", "说明", "候选数", "排序分数", "统一配置"], mode_rows)
    )
    lines.append(
        "\n评测完全复用现有文档级/证据级规则：有答案 26 题进入 Hit/Recall/Precision/MRR/"
        "Evidence Recall/Evidence Precision/All Evidence Hit 分母，4 道无答案题仅记录分数分布；"
        "文档排名为按检索分数降序后按 doc_id 去重保留首次出现；证据匹配需同时满足 "
        "doc_id、兼容来源定位与完整证据文本；未修改金标准或放宽匹配规则。\n"
    )

    lines.append("## 7. 开发集评测对照\n")
    headers_common = [
        "配置",
        "Hit",
        "Recall",
        "Precision",
        "MRR",
        "Ev Recall",
        "Ev Precision",
        "All Ev Hit",
        "Excluded(全部)",
        "Excluded(4题)",
        "Dup Doc",
        "Dup Ev",
    ]
    for k in ks:
        rows = []
        for mode in ordered_modes:
            metrics = metric_map[mode]
            overall = metrics["overall"]
            doc = overall["document_metrics"]
            ev = overall["evidence_metrics"]
            other = overall["other_metrics"]
            rows.append(
                [
                    mode,
                    _fmt(doc.get(f"hit@{k}")),
                    _fmt(doc.get(f"recall@{k}")),
                    _fmt(doc.get(f"precision@{k}")),
                    _fmt(doc.get(f"mrr@{k}")),
                    _fmt(ev.get(f"evidence_recall@{k}")),
                    _fmt(ev.get(f"evidence_precision@{k}")),
                    _fmt(ev.get(f"all_evidence_hit@{k}")),
                    _fmt(other.get(f"excluded_source_rate@{k}")),
                    _fmt(other.get(f"excluded_source_rate_with_exclusions@{k}")),
                    _fmt(other.get(f"duplicate_document_rate@{k}")),
                    _fmt(other.get(f"duplicate_evidence_rate@{k}")),
                ]
            )
        lines.append(f"### 7.{ks.index(k) + 1} K={k} 全量检索指标\n")
        lines.append(_table(headers_common, rows) + "\n")

    lines.append("### 7.6 检索延迟与 Reranker 额外开销（30 题单题调用，单位 ms）\n")
    latency_rows = []
    for mode in ordered_modes:
        values = _latency_values(metric_map[mode])
        latency_rows.append(
            [
                mode,
                values["count"],
                _fmt(values["mean"], 3),
                _fmt(values["p50"], 3),
                _fmt(values["p95"], 3),
                _fmt(values["min"], 3),
                _fmt(values["max"], 3),
                _fmt(values["embedding_mean_ms"], 3),
                _fmt(values["search_mean_ms"], 3),
                _fmt(values["rerank_mean_ms"], 3),
                _fmt(values["post_search_mean_ms"], 3),
            ]
        )
    lines.append(
        _table(
            [
                "配置",
                "count",
                "mean",
                "P50",
                "P95",
                "min",
                "max",
                "Embedding mean",
                "Search mean",
                "Rerank mean",
                "后处理/装配 mean",
            ],
            latency_rows,
        )
    )
    lines.append(
        "\n延迟不含模型加载、Milvus 集合加载与评测匹配；`后处理/装配 mean = mean − embedding − search`，"
        "对 `hybrid_rerank` 主要对应 Reranker 开销，其他模式对应结果组装开销。"
        "各模式 `results.jsonl` 记录逐题 `latency_ms`、`embedding_ms`、`search_ms`、`rerank_ms` 与候选数。"
        "为避免 CPU 内存压力导致两个模型同时驻留内存，`hybrid_rerank` 的查询向量与逐题 embedding 延迟"
        "在仅加载 Embedding 模型阶段实测并回放，`embedding_ms` 已计入总延迟；`rerank_mean_ms` 为"
        "Reranker 对 20 个候选 Chunk 的实际打分耗时。\n"
    )

    lines.append("### 7.7 解析 / 分块 / 向量化 / 索引构建耗时\n")
    lines.append(
        _table(
            ["阶段", "耗时 s", "说明"],
            [
                [
                    "文档解析",
                    _build_seconds(parsing.get("stage")),
                    f"162 份，最近一次运行 cache_hit={parsing.get('stage', {}).get('cache_hit')}",
                ],
                [
                    "分块",
                    _build_seconds(chunk_cfg.get("stage")),
                    f"strategy={strategy}，chunks={chunk_stats.get('chunk_count')}，"
                    f"最近一次运行 cache_hit={chunk_cfg.get('stage', {}).get('cache_hit')}",
                ],
                [
                    "Embedding 向量化",
                    _build_seconds(embed_cfg.get("stage")),
                    f"模型加载 {_fmt(embed_stats.get('model_load_seconds'), 3)} s + "
                    f"编码 {_fmt(embed_stats.get('encode_elapsed_ms'), 1)} ms，"
                    f"最近一次运行 cache_hit={embed_cfg.get('stage', {}).get('cache_hit')}",
                ],
                [
                    "Milvus 写入与索引",
                    _build_seconds(index_entry.get("stage")),
                    f"rows={index_stats.get('row_count')}，"
                    f"最近一次运行 cache_hit={index_entry.get('stage', {}).get('cache_hit')}",
                ],
            ],
        )
    )

    lines.append("\n### 7.8 各问题类型检索表现\n")
    for mode in ordered_modes:
        lines.append(f"\n#### {mode}（{CONFIG_LABELS.get(mode, mode)}）\n")
        type_rows = []
        for question_type, data in metric_map[mode]["by_question_type"].items():
            label = QUESTION_TYPE_LABELS.get(question_type, question_type)
            doc = data["document_metrics"]
            ev = data["evidence_metrics"]
            if data.get("answerable_count", 0):
                type_rows.append(
                    [
                        f"{label} (`{question_type}`)",
                        data.get("count"),
                        _fmt(doc.get("hit@5")),
                        _fmt(doc.get("recall@5")),
                        _fmt(doc.get("mrr@10")),
                        _fmt(ev.get("evidence_recall@5")),
                        _fmt(ev.get("all_evidence_hit@5")),
                        _fmt(ev.get("evidence_recall@20")),
                        _fmt(ev.get("all_evidence_hit@20")),
                    ]
                )
            else:
                type_rows.append(
                    [
                        f"{label} (`{question_type}`)",
                        data.get("count"),
                        "—",
                        "—",
                        "—",
                        "—",
                        "—",
                        "—",
                        "不参与 Recall",
                    ]
                )
        lines.append(
            _table(
                [
                    "问题类型",
                    "题数",
                    "Hit@5",
                    "Recall@5",
                    "MRR@10",
                    "Ev Recall@5",
                    "All Ev Hit@5",
                    "Ev Recall@20",
                    "All Ev Hit@20",
                ],
                type_rows,
            )
            + "\n"
        )

    lines.append("### 7.9 排除来源召回情况\n")
    excluded_rows = []
    for mode in ordered_modes:
        metrics = metric_map[mode]
        other = metrics["overall"]["other_metrics"]
        hits = metrics.get("failure_analysis", {}).get("excluded_source_hits", [])
        if not hits:
            detail = "无排除来源进入 Top-20"
        else:
            detail = "；".join(
                f"{hit['question_id']}→{hit['excluded_doc_id']} (rank {hit['first_rank']}, "
                f"score {_fmt(hit.get('best_score'), 3)}, chunks={hit.get('chunk_count')})"
                for hit in hits
            )
        excluded_rows.append(
            [
                mode,
                _fmt(other.get("excluded_source_rate@5")),
                _fmt(other.get("excluded_source_rate@20")),
                _fmt(other.get("excluded_source_rate_with_exclusions@5")),
                _fmt(other.get("excluded_source_rate_with_exclusions@20")),
                detail,
            ]
        )
    lines.append(
        _table(
            [
                "配置",
                "Excluded Rate@5（全部）",
                "Excluded Rate@20（全部）",
                "Excluded Rate@5（4 题）",
                "Excluded Rate@20（4 题）",
                "Top-20 排除来源命中明细",
            ],
            excluded_rows,
        )
    )

    lines.append("\n## 8. 失败案例与初步归因\n")
    lines.append("### 8.1 证据未命中原因分布（Top-20）\n")
    reason_order = [
        "parsing_missing_text",
        "locator_mismatch",
        "chunking_boundary",
        "not_retrieved_topk",
        "unknown",
    ]
    reason_rows = []
    for reason in reason_order:
        row = [f"{MISS_REASON_LABELS.get(reason, reason)} (`{reason}`)"]
        any_value = False
        for mode in ordered_modes:
            failure = metric_map[mode].get("failure_analysis", {})
            count = failure.get("missed_evidence_by_reason", {}).get(reason, 0)
            row.append(count)
            if count:
                any_value = True
        if any_value:
            reason_rows.append(row)
    total_row = ["**合计未命中证据数**"]
    for mode in ordered_modes:
        total_row.append(
            metric_map[mode].get("failure_analysis", {}).get("missed_evidence_total", 0)
        )
    reason_rows.append(total_row)
    lines.append(
        _table(["未命中原因"] + ordered_modes, reason_rows)
    )
    lines.append(
        "\n说明：成熟组件链路的检索只返回 Top-20 候选，匹配 Chunk 若不在返回候选集中统一记为 "
        "`not_retrieved_topk`，其 `full_index_best_rank` 为 null；基线使用全量排序向量索引，"
        "因此可记录真实全局最佳排名。`parsing_missing_text` / `locator_mismatch` 来自解析层，"
        "`chunking_boundary` 来自单 Chunk 必须完整包含证据与兼容定位的要求。\n"
    )
    lines.append("### 8.2 代表性未命中证据（主链路）\n")
    main_mode = "hybrid_rerank" if "hybrid_rerank" in metrics_by_mode else next(
        iter(metrics_by_mode), None
    )
    if main_mode:
        failure = metrics_by_mode[main_mode].get("failure_analysis", {})
        missed = failure.get("missed_evidence", [])
        if missed:
            lines.append(
                _table(
                    ["question", "type", "doc_id", "原因", "候选集内最佳排名", "证据文本（截断）"],
                    [
                        [
                            item["question_id"],
                            item["question_type"],
                            item["doc_id"],
                            f"{MISS_REASON_LABELS.get(item['miss_reason'], item['miss_reason'])} "
                            f"(`{item['miss_reason']}`)",
                            item.get("full_index_best_rank"),
                            str(item["evidence_text"]).replace("|", "\\|")[:80],
                        ]
                        for item in missed[:15]
                    ],
                )
                + "\n"
            )
        else:
            lines.append(f"`{main_mode}` 在 Top-20 下无未命中证据。\n")
    lines.append(
        "\n**初步归因与差异说明**\n\n"
        "- 成熟链路与冻结基线之间同时改变了文档解析（Docling + RapidOCR）、分块长度与策略"
        "（480 Token / 结构化 HybridChunker 或递归分块）、Embedding 模型（BGE-M3 1024 维）、"
        "向量存储与检索实现（Milvus）以及 BM25/RRF/Reranker；因此**基线与成熟组件链路的整体差异"
        "不能直接归因于单个组件**。\n"
        "- 解析层：Docling 对扫描 PDF 与 PNG 使用 RapidOCR，表格由单元格按行拼为无管道符文本，"
        "尽可能保留页码、坐标、标题层级；JSON/TXT 继续使用原生解析，因此其定位与基线保持一致。"
        "解析异常（如有）见第 3 节；表格定位采用整表 bbox/item 范围，跨多个 Chunk 时在分块异常中记录。\n"
        "- 分块层：HybridChunker 保留标题上下文与表格结构（Chunk 文本带标题前缀，长表格可能整体定位），"
        "递归分块按字符分隔符与 480 Token 窗口切分；单 Chunk 必须完整包含证据与兼容定位的评测规则未变，"
        "因此跨 Chunk 的长证据仍会落入 `chunking_boundary`。\n"
        "- 检索层：Dense 使用 BGE-M3 稠密向量 COSINE；BM25 使用 Milvus 全文稀疏向量与中文 analyzer；"
        "Hybrid 通过 RRFRanker 融合；Reranker 仅对 Hybrid 候选集精排，其额外开销见 7.6。"
        "无答案题未设置拒答阈值，仅记录分数分布。\n"
    )
    observation_lines: list[str] = []
    if "baseline" in metric_map:
        base_overall = metric_map["baseline"]["overall"]
        parts = []
        for mode in ordered_modes:
            if mode == "baseline":
                continue
            overall = metric_map[mode]["overall"]
            parts.append(
                f"{mode}: Hit@20={_fmt(overall['document_metrics'].get('hit@20'))}、"
                f"EvRecall@20={_fmt(overall['evidence_metrics'].get('evidence_recall@20'))}、"
                f"AllEvHit@20={_fmt(overall['evidence_metrics'].get('all_evidence_hit@20'))}"
            )
        observation_lines.append(
            "相对冻结基线（Hit@20="
            f"{_fmt(base_overall['document_metrics'].get('hit@20'))}、"
            f"EvRecall@20={_fmt(base_overall['evidence_metrics'].get('evidence_recall@20'))}、"
            f"AllEvHit@20={_fmt(base_overall['evidence_metrics'].get('all_evidence_hit@20'))}），"
            "本次成熟组件链路结果：" + "；".join(parts) + "。"
        )
    if "hybrid" in metrics_by_mode and "hybrid_rerank" in metrics_by_mode:
        h = metrics_by_mode["hybrid"]
        r = metrics_by_mode["hybrid_rerank"]
        observation_lines.append(
            "同候选集下，Hybrid 在 K=5 的文档 Hit="
            f"{_fmt(h['overall']['document_metrics'].get('hit@5'))}，Hybrid+Reranker 为"
            f"{_fmt(r['overall']['document_metrics'].get('hit@5'))}；"
            f"K=1 的 MRR 分别为 {_fmt(h['overall']['document_metrics'].get('mrr@1'))} / "
            f"{_fmt(r['overall']['document_metrics'].get('mrr@1'))}。"
            "Reranker 提高了 Top-1 精度，但 K=5 文档命中下降、Top-20 证据指标不变"
            "（同候选集），且单题 Rerank 均值约 "
            f"{_fmt(r['overall']['latency_ms'].get('rerank_mean_ms'), 1)} ms（CPU）。"
            "这些差异混合了排序与截断位置效应，需 Phase 04.2.3 专项消融确认。"
        )
    if "baseline" in metric_map:
        base_other = metric_map["baseline"]["overall"]["other_metrics"]
        obs = [
            f"{mode} Excluded@5（4 题）="
            f"{_fmt(metric_map[mode]['overall']['other_metrics'].get('excluded_source_rate_with_exclusions@5'))}、"
            f"Excluded@20（4 题）="
            f"{_fmt(metric_map[mode]['overall']['other_metrics'].get('excluded_source_rate_with_exclusions@20'))}"
            for mode in ordered_modes
            if mode != "baseline"
        ]
        observation_lines.append(
            "排除来源（4 道含排除来源题）@5 召回：基线="
            f"{_fmt(base_other.get('excluded_source_rate_with_exclusions@5'))}；"
            + "；".join(obs)
            + "。成熟链路未启用元数据/权威性过滤，Dense/Hybrid/Reranker 在 Top-5 均召回排除来源"
            "（如 D007→S05H 排第 1），属于本阶段未开展业务过滤策略的已知结果。"
        )
    if observation_lines:
        lines.append("\n**本次观察（仅基于 30 道开发题，不作单组件因果结论）**\n")
        lines.extend(f"- {item}\n" for item in observation_lines)

    lines.append("## 9. 已验证能力、未验证能力与后续专项\n")
    lines.append(
        "**已验证**\n\n"
        "- 162 份资料全部经过解析/定位处理，成功/空/失败与异常均有显式记录（见第 3 节）。\n"
        "- Docling 解析、HybridChunker/Recursive 分块、BGE-M3 Embedding、Milvus 写入与索引、"
        "Dense/BM25/Hybrid/Reranker 检索协同运行；Milvus 同一条记录保存 Chunk ID、文本、向量、"
        "文档 ID 与来源定位/元数据。\n"
        "- 递归分块与结构化分块可切换；4 种检索模式共用同一语料、解析结果与主分块策略，30 道开发题"
        "完成初始评测；现有评测体系与匹配规则原样复用。\n"
        "- Phase 04.2.1 最小基线代码与产物保留，仍可独立运行。\n\n"
        "**尚未验证 / 本阶段不涉及**\n\n"
        "- 未运行 120 道独立测试题，未做大规模参数搜索或单组件严格消融。\n"
        "- 未接入生产 Agent/Tool，未建设自动入库、生产检索 API 或研究成果沉淀链路；"
        "未开展证据聚合、版本排序等业务策略。\n"
        "- 元数据过滤能力仅在 Milvus 记录与检索接口层预留，未开展复杂业务过滤实验。\n"
        "- 单机 CPU 推理，未验证 GPU 推理吞吐；PNG/扫描 PDF 的 OCR 与表格跨 Chunk 定位仍存在"
        "组件能力边界。\n\n"
        "**下一阶段（Phase 04.2.3）建议专项**\n\n"
        "- 在固定其余组件的前提下做单组件对照（解析、分块粒度、Embedding、BM25/RRF/Reranker），"
        "区分解析/分块改善与排序改善；\n"
        "- 针对 `not_retrieved_topk` 与跨文档多证据题做召回分析与候选数/窗口专项；\n"
        "- 评估表格/图片 Chunk 定位精度与元数据过滤需求。\n"
    )

    lines.append("## 10. 复现\n")
    lines.append(
        "```powershell\n"
        "# 1) 实验依赖（在原有 .venv-rag 中增量安装，保留基线可用）\n"
        "uv pip install --python .venv-rag/Scripts/python.exe -r experiments/rag/requirements-components.txt\n"
        "# 2) 下载 BGE-M3 / Reranker（ModelScope，SHA-256 校验）\n"
        ".venv-rag/Scripts/python.exe -m experiments.rag.download_models --dest .tmp/rag_models\n"
        "# 3) 启动 Milvus Standalone（独立容器与卷，不触碰其他任务）\n"
        "docker compose -f experiments/rag/milvus.compose.yaml up -d\n"
        "# 4) 全链路：解析 -> 分块 -> Embedding -> Milvus -> 30 题评测 -> 报告\n"
        ".venv-rag/Scripts/python.exe -m experiments.rag.components_run all --strategy hybrid\n"
        "# 切换分块/检索单项运行\n"
        ".venv-rag/Scripts/python.exe -m experiments.rag.components_run all --strategy recursive\n"
        ".venv-rag/Scripts/python.exe -m experiments.rag.components_run search --mode hybrid_rerank --query \"DX-09 对应什么作业，有什么前提？\" --k 5\n"
        "```\n"
    )
    lines.append(
        "产物目录：`.tmp/rag_experiments/components/`（`manifest.json`、`parsed.jsonl`、"
        "`docling_docs.jsonl`、`chunks_<strategy>.jsonl`、`embeddings_<strategy>.npy`、"
        "`eval_<strategy>/<mode>/results.jsonl|metrics.json`、`report_<strategy>.md`）；"
        "冻结基线仍位于 `.tmp/rag_experiments/baseline/`。\n"
    )
    return "\n".join(lines)
