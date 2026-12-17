"""Aggregate saved evaluation results into the unified report tables."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.evaluation import common


def _manifest(path: Path) -> dict | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf8"))


def collect() -> dict:
    results = common.RESULTS
    payload = {
        "memory": _manifest(results / "memory" / "manifest.json"),
        "routing": {
            strategy: _manifest(results / "routing" / strategy / "manifest.json")
            for strategy in ("A", "B", "C")
        },
        "context": {
            strategy: _manifest(results / "context" / strategy / "manifest.json")
            for strategy in (
                "full_history",
                "recent_turns",
                "rolling_summary",
                "l1_inline",
                "l1_externalized",
            )
        },
        "rag": {
            strategy: _manifest(results / "rag" / strategy / "manifest.json")
            for strategy in ("A", "B", "C", "D")
        },
        "wiki": {
            strategy: _manifest(results / "wiki" / strategy / "manifest.json")
            for strategy in ("A", "B", "A_frozen", "B_frozen")
        },
        "trust": {
            strategy: _manifest(results / "trust" / strategy / "manifest.json")
            for strategy in ("before_fix", "after_fix")
        },
        "cost": _manifest(results / "cost" / "manifest.json"),
    }
    return payload


def _fmt(value, digits=4):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _router_intent_accuracy(strategy: str, task_set: str) -> float | None:
    path = common.RESULTS / "routing" / strategy / "records.jsonl"
    if not path.is_file():
        return None
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf8").splitlines()
        if line.strip()
    ]
    subset = [
        row
        for row in rows
        if row.get("config", {}).get("task_set") == task_set
        and row.get("status") == "completed"
    ]
    if not subset:
        return None
    correct = sum(
        1
        for row in subset
        if row.get("metrics", {}).get("actual_route")
        == row.get("config", {}).get("expected_route")
    )
    return round(correct / len(subset), 4)


def render(data: dict) -> str:
    lines = [
        "# GrowAgent Phase 04 统一评测报告",
        "",
        "> 本报告由 `python -m experiments.evaluation.cli report` 根据 `experiments/evaluation/results/` 下的冻结结果自动汇总。",
        "",
    ]
    memory = data.get("memory")
    if memory:
        lines += ["## 1. Memory 质量与成本对照（复用 Phase 02 冻结结果）", ""]
        lines.append("| 方案 | 技术方案 | 写入精确率 | Recall（90 事实原始口径） | 下游问答 | 变更题完全正确率 | 仅旧值/新旧并存（/20） | 累计 Token | 成本 ¥(实际) | 更新 P50/P95 ms |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        derived = memory.get("derived", {})
        update_rates = derived.get("update_correct_rate", {})
        for row in memory.get("rows", []):
            if row["group"] not in ("A1", "E", "F"):
                continue
            lines.append(
                "| {} | {} | {} | {} | {}/{} | {} | {}/{} | {:,} | {} | {}/{} |".format(
                    row["group"],
                    row["label"],
                    _fmt(row["write_precision"]),
                    _fmt(row["coverage_recall"]),
                    row["downstream_pass"],
                    row["downstream_total"],
                    _fmt(update_rates.get(row["group"])),
                    row.get("update_correct_old_only", 0),
                    row.get("update_correct_both", 0),
                    row["cumulative_tokens"],
                    _fmt(row["cost_actual_cny"], 4),
                    row["update_p50_ms"],
                    row["update_p95_ms"],
                )
            )
        lines += [
            "",
            f"- F 相对 A1 累计 Token 下降 {_fmt(derived.get('f_vs_a1_token_reduction_rate', 0) * 100, 1)}%，成本下降 {_fmt(derived.get('f_vs_a1_cost_reduction_rate', 0) * 100, 1)}%。",
            f"- F 相对 E：精确率 +{_fmt(derived.get('f_vs_e_precision_delta', 0) * 100, 1)} 个百分点，下游 {memory['summary']['downstream_pass']['E']}/25 → {memory['summary']['downstream_pass']['F']}/25；但累计 Token 是 E 的 {derived.get('f_vs_e_token_multiple')} 倍、成本是 E 的 {derived.get('f_vs_e_cost_multiple')} 倍；F 并非所有方案中成本最低。",
            "- 旧值口径：F 的 20 个变更题中仅旧值 1 例、新旧并存 2 例（共 3/20 涉及旧值，完全正确 17/20=85%）；不能把“仅旧值 1 例”表述为全部旧值残留仅 1 例。F 原始 Recall 77.8%（主动删除旧事实），有效覆盖 69/80=86.25%、有效 F1 91.97%。",
            "",
        ]
    routing = data.get("routing", {})
    if any(routing.values()):
        lines += ["## 2. 多 Agent 路由策略对照", ""]
        for strategy, manifest in routing.items():
            if not manifest:
                continue
            lines.append(f"### 策略 {strategy}：{manifest.get('strategy_definition')}")
            lines.append("")
            lines.append("| 任务集 | 运行数 | Router 意图 / 路径与委派指标 | 任务完成率 | 业务模型调用均值 | 全部模型调用均值（含 Router/Memory） | 工具调用均值 | Handoff 均值 | Agent-as-Tool 均值 | 累计 Token | Router Token | 成本 ¥ | 响应 P50/P95 ms |")
            lines.append("| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for task_set, item in manifest.get("summary", {}).items():
                latency = item.get("response_ms", {})
                is_c = strategy == "C"
                intent = _router_intent_accuracy(strategy, task_set) if is_c else None
                if is_c:
                    route_cell = f"Router 意图 {_fmt(intent, 4)}"
                    if item.get("dual_delegation_rate") is not None:
                        route_cell += f"；双专业委派 {_fmt(item.get('dual_delegation_rate'), 4)}"
                else:
                    route_cell = f"实验强制路径 {_fmt(item.get('routing_accuracy'), 4)}*"
                lines.append(
                    "| {} | {} | {} | {} | {} | {} | {} | {} | {} | {:,} | {:,} | {} | {}/{} |".format(
                        task_set,
                        item["runs"],
                        route_cell,
                        _fmt(item.get("task_completion_rate")),
                        _fmt(item.get("business_calls_mean"), 2),
                        _fmt(item.get("model_calls_mean"), 2),
                        _fmt(item.get("tool_calls_mean"), 2),
                        _fmt(item.get("handoff_mean"), 2),
                        _fmt(item.get("agent_as_tool_mean"), 2),
                        item["total_tokens"],
                        item["router_tokens"],
                        _fmt(item["cost_cny"], 4),
                        latency.get("p50"),
                        latency.get("p95"),
                    )
                )
            lines += [
                "",
                "* A/B 无 Router，路径指标由实验适配层强制委派/转交到目标专业，不代表 Router 准确率；C 的综合题“Router 意图到 manager 4/4”与“Manager 实际双专业委派 1/4”分开统计。C 单专业业务模型调用均值较 A 的 -41.5% 仅指业务模型调用次数，不含 Router/Memory 辅助调用（含全部模型调用的均值见对应列）。",
                "",
            ]
    context = data.get("context", {})
    if any(context.values()):
        lines += ["## 3. 上下文工程对照", "", "### 3.1 历史压缩", ""]
        lines.append("| 策略 | 历史保留率 | 最终问答正确率 | 单次输入 Token 均值 | 峰值上下文均值/最大 | 累计输入 Token | 摘要额外 Token | 含摘要总 Token | 响应 P50/P95 ms |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for strategy in ("full_history", "recent_turns", "rolling_summary"):
            manifest = context.get(strategy)
            if not manifest:
                continue
            item = manifest["summary"]
            lines.append(
                "| {} | {} | {} | {} | {}/{} | {:,} | {:,} | {:,} | {}/{} |".format(
                    strategy,
                    _fmt(item.get("history_retention_rate")),
                    _fmt(item.get("final_qa_accuracy")),
                    item.get("single_model_input_tokens_mean"),
                    item.get("peak_context_tokens_mean"),
                    item.get("peak_context_tokens_max"),
                    item.get("cumulative_input_tokens", 0),
                    item.get("summary_extra_tokens", 0),
                    item.get("cumulative_total_tokens_including_summary", 0),
                    item["latency_response_ms"].get("p50"),
                    item["latency_response_ms"].get("p95"),
                )
            )
        lines += ["", "### 3.2 L1 工具结果外部化", ""]
        lines.append("| 策略 | 最终问答正确率 | 单次输入 Token 均值 | 峰值上下文均值/最大 | 累计输入/输出/总 Token | 额外回查调用均值 | 回查尝试率/成功率 | 响应 P50/P95 ms |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for strategy in ("l1_inline", "l1_externalized"):
            manifest = context.get(strategy)
            if not manifest:
                continue
            item = manifest["summary"]
            lines.append(
                "| {} | {} | {} | {}/{} | {}/{}/{} | {} | {}/{} | {}/{} |".format(
                    strategy,
                    _fmt(item.get("final_qa_accuracy")),
                    item.get("single_model_input_tokens_mean"),
                    item.get("peak_context_tokens_mean"),
                    item.get("peak_context_tokens_max"),
                    item.get("cumulative_input_tokens", 0),
                    item.get("cumulative_output_tokens", 0),
                    item.get("cumulative_total_tokens", 0),
                    _fmt(item.get("extra_tool_calls_mean"), 2),
                    _fmt(item.get("evidence_reread_attempt_rate")),
                    _fmt(item.get("evidence_reread_success_rate")),
                    item["latency_response_ms"].get("p50"),
                    item["latency_response_ms"].get("p95"),
                )
            )
        lines.append("")
    rag = data.get("rag", {})
    if any(rag.values()):
        lines += ["## 4. RAG 检索策略对照", ""]
        split_titles = {
            "all": "all（60 题；指标分母 49 道可答题）",
            "legacy": "legacy（历史 17 题；指标分母 13 道可答题）",
            "v2": "v2（新增 43 题；指标分母 36 道可答题）",
        }
        for split in ("all", "legacy", "v2"):
            lines.append(f"### {split_titles[split]}")
            lines.append("")
            lines.append("| 策略 | 题数（可答/无答） | Hit@1/3/5/10 | Recall@1/3/5/10 | MRR@5 | 证据 Recall@5 | 全部证据命中@5 | 页码命中（6 题） | 泄漏（60 题） | 耗时 P50/P95 ms（60 题） |")
            lines.append("| --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
            for strategy in ("A", "B", "C", "D"):
                manifest = rag.get(strategy)
                if not manifest or manifest.get("status") == "blocked":
                    continue
                item = manifest["summary"].get(split)
                if not item:
                    continue
                latency = manifest["summary"].get("stage_latency_ms", {})
                lines.append(
                    "| {} {} | {}/{}（共{}） | {}/{}/{}/{} | {}/{}/{}/{} | {} | {} | {} | {} | {} | {}/{} |".format(
                        strategy,
                        manifest.get("strategy_definition"),
                        item.get("answerable"),
                        item.get("no_answer"),
                        item["questions"],
                        _fmt(item.get("hit@1")),
                        _fmt(item.get("hit@3")),
                        _fmt(item.get("hit@5")),
                        _fmt(item.get("hit@10")),
                        _fmt(item.get("recall@1")),
                        _fmt(item.get("recall@3")),
                        _fmt(item.get("recall@5")),
                        _fmt(item.get("recall@10")),
                        _fmt(item.get("mrr@5")),
                        _fmt(item.get("evidence_recall@5")),
                        _fmt(item.get("all_evidence_hit@5")),
                        _fmt(item.get("page_hit@k")),
                        item.get("cross_user_leak"),
                        latency.get("p50"),
                        latency.get("p95"),
                    )
                )
            lines.append("")
        first_rag = next((m for m in rag.values() if m and m.get("summary")), None)
        if first_rag:
            summary = first_rag["summary"]
            s = summary["all"]
            lines.append(
                f"- 分母与无答案口径：Hit/Recall/MRR/证据 Recall/全部证据命中仅对可答题计算（全部 49、历史 13、新增 36）；"
                f"无答案/错误前提/跨用户隔离共 {s.get('no_answer')} 题不进入这些指标分母，其中 Top-K 仍返回近邻 Chunk {s.get('no_answer_returned')}/{s.get('no_answer')}，"
                f"错误前提 {summary.get('wrong_premise_returned')}/{summary.get('wrong_premise_questions')} 同样返回近邻，跨用户隔离 {summary.get('cross_user_questions')} 题泄漏 {summary.get('cross_user_leak')}。页码命中分母为 6 题；跨用户泄漏与延迟按全部 60 题统计。"
            )
        ranker = rag.get("D")
        if ranker:
            lines.append(
                f"- Reranker 模型加载耗时：{_fmt(ranker.get('reranker_load_ms'), 0)} ms（CPU，仅首次加载）；"
                "表中延迟按全部 60 题统计，D 的 P50/P95 为每次查询包含 Rerank 的端到端检索耗时。"
            )
            lines.append(
                "- 质量对比口径：Reranker 的 MRR@5/Hit@1 为四策略最高，但证据 Recall@5 与全部证据命中@5 低于 BM25 的 1.0/1.0（D 为 0.9898/0.9796），不能描述为 Reranker 所有质量指标均最优。"
            )
            lines.append("")
    wiki = data.get("wiki", {})
    if any(wiki.values()):
        lines += ["## 5. 成长 Wiki 沉淀与复用对照", ""]
        lines.append("| 策略 | 自动沉淀成功率 | 误写入率 | 关键事实准确率 | 信息覆盖率 | 增量更新成功率 | 旧值残留率 | 重复页面 | 跨会话复用正确率 | 虚构进入 Wiki | 沉淀 Token | 复用 Token | 沉淀成本 ¥ | 复用成本 ¥ |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for strategy in ("A", "B", "A_frozen", "B_frozen"):
            manifest = wiki.get(strategy)
            if not manifest:
                continue
            item = manifest["summary"]
            lines.append(
                "| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {:,} | {:,} | {} | {} |".format(
                    strategy,
                    _fmt(item.get("auto_distill_success_rate")),
                    _fmt(item.get("false_write_rate")),
                    _fmt(item.get("wiki_key_fact_accuracy")),
                    _fmt(item.get("info_coverage_rate")),
                    _fmt(item.get("incremental_update_success_rate")),
                    _fmt(item.get("old_value_residue_rate")),
                    item.get("duplicate_pages_total"),
                    _fmt(item.get("cross_session_reuse_accuracy")),
                    _fmt(item.get("fabricated_fact_rate")),
                    item["tokens"]["initial_total"],
                    item["tokens"]["follow_total"],
                    item["cost_cny"]["initial"],
                    item["cost_cny"]["follow_up"],
                )
            )
        lines.append("")
    trust = data.get("trust", {})
    if any(trust.values()):
        lines += ["## 6. 回答可信度", ""]
        for strategy in ("before_fix", "after_fix"):
            manifest = trust.get(strategy)
            if not manifest:
                continue
            item = manifest["summary"]
            lines.append(
                f"- `{strategy}`：原始确定性忠实评分 {_fmt(item.get('faithful_rate'))}（仅检查引用/关键点/禁用短语），检索命中 {_fmt(item.get('retrieval_gold_hit_rate'))}，"
                f"虚构指标标记 {item.get('fabricated_metric_answers')}，Wiki 污染任务 {item.get('wiki_pollution_tasks')}，"
                f"Wiki 写入失败 {item.get('wiki_write_failure_total')} 次/校验重试任务 {item.get('wiki_validation_retry_tasks')}，"
                f"T05 引用 {item.get('t05_citation_ok')}，T06 检索次数 {item.get('t06_search_calls')}，"
                f"T08 回答 500ms={item.get('t08_answer_has_500ms')}、Wiki 500ms={item.get('t08_wiki_has_500ms')}。"
            )
        lines += [
            "- 人工核查事实忠实（补充口径，原始评分保留不变）：before_fix 6/8=75.0%（T04 错误前提、T05 资料外 100–500ms 失败）；after_fix 5/8=62.5%（T04、T05、T08 失败；T02 234ms 示例与 T06 建议性表述不计事实断言）。T05 引用文档名/章节正确，但回答层含资料外参数，不能称事实忠实通过。",
            "",
        ]
    cost = data.get("cost")
    if cost:
        item = cost.get("summary", {})
        lines += [
            "## 7. 成本与性能诊断（复用 Phase 03 14 个真实 Run，历史成本不计入 Phase 04 新增支出）",
            "",
            f"- 费用口径：Phase 03 14 Run 历史估算成本 ¥{_fmt(item.get('estimated_cost_cny'), 4)}（复用快照，不计入本轮新增）；Phase 04 新增实验估算约 ¥1.46（路由主实验 ¥0.454、上下文 ¥0.315、Wiki ¥0.503、可信度 ¥0.188；未计少量重复与调试；Memory 复用与本地 Embedding/Reranker 无新增 API 费用）；两者合计约 ¥1.70 仅作全表展示对照。",
            f"- 历史 Run 持久化总 Token：{item.get('persisted_total_tokens'):,}；14 个 Run 返回结果 Token：{item.get('returned_total_tokens'):,}；差额为提交后 Memory 维护调用。",
            f"- 拆分：业务 {item.get('tokens_by_bucket', {}).get('business', 0):,}（{_fmt((item.get('business_share') or 0) * 100, 1)}%）、Router {item.get('tokens_by_bucket', {}).get('router', 0):,}（{_fmt((item.get('router_share') or 0) * 100, 1)}%）、Memory {item.get('tokens_by_bucket', {}).get('memory', 0):,}（{_fmt((item.get('memory_share') or 0) * 100, 1)}%）。",
            f"- 模型调用：返回口径 {item.get('business_model_calls_returned')} 次 + Memory 辅助 {item.get('auxiliary_memory_calls')} 次 = {item.get('persisted_model_calls')} 次；工具调用 {item.get('tool_calls_total')} 次；Memory 更新耗时占 active 耗时 {_fmt((item.get('memory_update_share_of_active_ms') or 0) * 100, 1)}%。",
            f"- 3 次知识检索限制：14 个 Run 单 Run 最大检索 {item.get('max_search_calls_single_run')} 次，未触发上限；路由综合任务 M4 触发了 3 次上限，但任务仍完成。",
            "",
            "| 运行 | 持久化 Token | 业务 Token | Router Token | Memory Token | 模型/工具调用 | 响应/更新耗时 ms | 失败工具 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for run in item.get("top_runs", []):
            failed = ", ".join(f"{x.get('agent')}:{x.get('name')}" for x in run.get("failed_tools", [])) or "—"
            lines.append(
                "| {} | {:,} | {:,} | {:,} | {:,} | {}/{} | {}/{} | {} |".format(
                    run["name"],
                    run["total_tokens"],
                    run["business_tokens"],
                    run["router_tokens"],
                    run["memory_tokens"],
                    run["model_calls"],
                    run["tool_calls"],
                    run["response_ms"],
                    run["memory_update_ms"],
                    failed,
                )
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def main(output: str | None = None, json_output: str | None = None) -> int:
    data = collect()
    output_path = Path(output) if output else common.RESULTS / "REPORT.md"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render(data), encoding="utf8")
    if json_output:
        common.write_json(Path(json_output), data)
    print(f"report -> {output_path}")
    return 0
