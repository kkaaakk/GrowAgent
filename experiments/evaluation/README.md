# GrowAgent Phase 04 轻量评测中台

本目录是 GrowAgent V1.0 的系统化评测入口，以 Python 模块、CLI 和冻结结果文件存在，不提供独立 Web 服务、前端、数据库管理平台或分布式调度。历史 `experiments/memory`、`experiments/rag`、`experiments/growagent_rag` 保持冻结，本目录通过轻量适配层复用其原始产物与生产执行链路。

## 目录结构

```text
experiments/evaluation/
  cli.py                  # 统一入口：list / run / report
  common.py               # 记录格式、数据集指纹、Usage 拆分、价格口径、结果写入
  report.py               # 汇总 results/ 下所有实验生成统一报告
  datasets/               # 冻结数据集及生成脚本（_build.py、build_*.py）
    routing_v1/           # 20 道路由任务 + 4 份合成资料
    context_v1/           # 4 组 16 轮冻结历史 + 20 道问题 + 4 道 L1 任务 + 3 份长文档
    rag_v2/               # 40 份合成资料 + 17 道 Phase 03 历史题 + 43 道新增题
    wiki_v1/              # 12 组多阶段 Wiki 任务 + 初始 Memory 快照 + 3 份资料
    trust_v1/             # 8 道回答可信度与 500ms 回归任务
    memory_v1/            # Phase 02 Memory 对照表（A1/E/F 核心 + A0/B/C/D 边界）
    cost_v1/              # Phase 03 14 个真实 Run 的用量快照
  runners/                # 各模块实验执行器，复用真实生产执行链路
  metrics/                # 文档/证据级检索指标、确定性事实点评分
  results/                # 原始记录、manifest、summary 与总报告
```

## 统一入口

```powershell
# 查看模块、策略与冻结数据集
uv run --group rag python -m experiments.evaluation.cli list

# 运行单项实验（示例）
uv run --group rag python -m experiments.evaluation.cli run `
  --module routing --strategy A --dataset routing_v1 --model qwen-plus `
  --output experiments/evaluation/results/routing/A

uv run --group rag python -m experiments.evaluation.cli run `
  --module rag --strategy C --dataset rag_v2 --model qwen-plus `
  --output experiments/evaluation/results/rag/C

# 汇总已有结果
uv run --group rag python -m experiments.evaluation.cli report
```

模块与策略：

| 模块 | 策略 | 说明 |
| --- | --- | --- |
| `memory` | `reuse_phase02` | 复用冻结结果汇总 A1/E/F，不重新调用模型 |
| `routing` | `A` / `B` / `C` | Manager + Agent-as-Tool / Manager + Handoff / Router 直接路由；综合任务只跑生产 C 链路 |
| `context` | `full_history` / `recent_turns` / `rolling_summary` | 全量历史 / 最近 4 个完整轮次 / 滚动摘要 + 最近 4 个完整轮次 |
| `context` | `l1_inline` / `l1_externalized` | L1 关闭（完整工具结果进入上下文）/ L1 开启（预览 + `read_evidence` 回查） |
| `rag` | `A` / `B` / `C` / `D` | Dense / BM25 / Dense+BM25+RRF / + BGE-reranker-v2-m3 |
| `wiki` | `A` / `B` | 关闭自动沉淀且无预置 Wiki / 开启自动沉淀并跨会话复用（完整链路） |
| `wiki` | `A_frozen` / `B_frozen` | 相同冻结 Memory 快照上的复用子集，用于隔离 Wiki 独立贡献 |
| `trust` | `before_fix` / `after_fix` | 回答可信度与失败归因；如做小范围提示词修复，保留修复前后两组 |
| `cost` | `phase03_reuse` | 复用 Phase 03 14 个真实 Run 做成本与性能诊断 |

## 统一实验记录

每个结果目录包含 `manifest.json`、`records.jsonl`、`summary.json`。`records.jsonl` 每条记录保存：

- `experiment_id`、`module`、`strategy`、`git_commit`；
- `dataset_version`、`dataset_fingerprint`、`sample_id`；
- `model_id` 与策略/运行配置；
- 原始模型输出 `answer`、实际工具调用 `tool_calls`（agent、name、status、call_id）与 SSE 事件派生计数；
- 真实提供方 Usage 拆分：`business` / `router` / `summary` / `memory` / `other` / 合计 / `cached_tokens`；
- 耗时：业务响应耗时（`response_ms`，不含提交后 Memory 更新）与完整耗时（`full_ms`，含 Memory 更新），以及模型/工具阶段耗时；
- 指标结果 `metrics` 与失败原因 `failure_reason`。

价格口径固定在 `common.PRICES`：qwen-plus 输入 0.8、输出 2.0 元/百万 Token；qwen-flash 输入 0.15、输出 1.5 元/百万 Token（2026-12-16 北京非思考档）。缓存命中 Token 按服务商返回单独记录，估算成本按全价输入计价（保守上界）。

## 实验隔离与冻结

- 每个模块使用独立数据库（`grow_phase04_*`）与独立 Milvus Collection；同一模块内不同策略使用独立用户身份、独立工作空间目录与独立结果目录。
- 每个样本运行前重置初始 Memory 与 Wiki，Session 每题新建；文档资产在组内只读复用，不同策略不共享可变的检索配置或索引。
- `rag_v2` 的四种检索策略共享同一份解析、分块、BGE-M3 向量与 Milvus Collection，仅改变检索阶段，不重复入库。
- 所有资料与对话均为合成数据；`data/growagent`、`experiments/memory`、`experiments/rag`、`experiments/growagent_rag` 不被改写。
- 数据集目录内 `manifest.json` 保存文件 SHA-256 指纹；加载时会重新计算并校验，防止测试集漂移。
