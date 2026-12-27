# Phase 05.1 — Langfuse 可观测性基础建设与核心链路验证报告

> 范围：仅开发分支 `codex/phase-05.1-observability`、本地自动化测试、独立一次性 PostgreSQL、**美国区 Langfuse Cloud 真实接入验收**（`https://us.cloud.langfuse.com`，Cloud `4.105.0` / SDK `5.3.0`）以及三模式性能对照；**未部署生产服务器、未修改生产 `.env`、未新建分支、未合并 Draft PR #19**。真实云端验收全部使用模拟资料与合成提示词，未发送真实简历或个人资料；本报告与提交不含任何真实凭据值。

## 0. 结论与状态总览

| 维度 | 状态 | 结论摘要 |
| --- | --- | --- |
| 手动旁路埋点与 `observability.py` | 已实现 / 本地与真实云端均验证 | 默认关闭；复用 Budget、MeteredChatModel、RunHooks；一次业务 Run 一条根 Trace；真实模型与可控模拟共 19 条 Run 全部 19 条根 Trace |
| 隐私白名单与导出前过滤 | 已实现 / 本地与真实云端回读均验证 | 不发送 input/output 原文；多层白名单 + 唯一敏感标记；19 条云端 Trace、137 个 observation 回读零泄露，`input/output` 全部为空 |
| 原生 Agents SDK tracing | 未改变 | Router 与业务 Runner 均保持 `tracing_disabled=True`，Dockerfile 保留 `OPENAI_AGENTS_DISABLE_TRACING=1` |
| 自动化测试与静态检查 | 已通过本地验证 | `118 passed, 4 skipped`（跳过项均为既有环境依赖条件）；`tests/test_observability.py` 单独 **20 passed**；Ruff、`uv lock --check` 通过 |
| Docker 构建与 512 MiB 容器限额 | 已通过本地验证 | 镜像构建成功；OFF/ON 在 `--cpus=2 --memory=512m` 下运行无 OOM |
| 可控 Mock 三模式性能对照（OFF / 本地 OTLP / 真实 Langfuse Cloud，各预热 5 次后 32 次） | 已通过本地与真实云端验证 | Run P50：OFF `179.823 ms` / 本地 OTLP `180.910 ms`（+0.604%）/ Cloud `184.779 ms`（**+2.756%**，<5% 目标）；模型 3 / 工具 1 / Token 36 每次完全一致；Cloud 接收 32/32 Trace、96/96 Generation、32/32 Token 对账通过；0 批丢弃 |
| 真实百炼模型 + Langfuse Cloud 联合验证 | 已通过真实云端小样本验证 | 真实 `qwen-flash`（关闭 Memory、流式）OFF 3 次 vs Cloud 3 次：Run P50 `882.954 → 883.610 ms`（+0.074%）；Cloud 3/3 Trace 完整、6/6 Generation、Token 完全一致；小样本仅作联合冒烟，不作大 N 结论 |
| Langfuse 服务不可达 | 已通过本地验证 | 业务成功率 **100%**，计数/Token 一致；关闭时有限时间内返回 |
| Langfuse Cloud 真实接收与对账 | **已验证（2026-12-27，US 区）** | 场景 A–F 真实模型 8 次全部通过，`controlled_mock` 补充 11 次全部通过；19/19 唯一根 Trace、层级/Handoff/并行委派/多轮会话/Token/取消与异常/隐私全部通过；使用独立一次性数据库，未接触生产库 |
| 批量上报可靠性修复 | 已修复并验证 | 首轮压测发现 OTLP 批次导出超时后可能整批丢弃；增加 `LANGFUSE_TIMEOUT`（默认 5s）与失败新连接重试包装（最多 8 次/45s 预算）；修复后最终压测 2 次失败尝试均重试成功，0 span 丢弃 |

## 1. 基线与提交信息

- 仓库：`kkaaakk/GrowAgent`，工作目录 `Public Opinion Research V2`（远端同名 GrowAgent）。
- 基线：`origin/main` = `18e2788c747fe3ceb23cdd9a5013e217040daf90`（开始开发前 `git fetch origin` 后确认无新增提交）。
- 开发分支：`codex/phase-05.1-observability`（未重置或覆盖其他分支，Draft PR #19，未合并）。
- 既有提交：核心实现 `d4564a1762d5d99ab4dab78806b3f2aba18753e5`、首版报告 `bbe67b7`、环境文件名与 CI 记录 `bf38c67`。
- 本轮真实云端验收提交：在 `codex/phase-05.1-observability` 上追加（包含 `observability.py` 批量重试与状态层级修复、`verify_langfuse_cloud.py` 真实回读升级、`benchmark_langfuse_cloud.py`、测试与实验数据、本报告更新）；包含本报告的提交之后最终 HEAD 记录于 Draft PR #19 与交付说明。
- 真实云端验收隔离：独立一次性 PostgreSQL 容器 `growagent-langfuse-verify-pg`（仅监听 `127.0.0.1:55433`）；脚本内创建并删除临时数据库 `grow_verify_e33036bede36`，使用临时工作目录 `verify_ws_ca6e7bae`；脚本拒绝非本机数据库（`non_local_db_rejected=true`）。**未读取或写入任何生产数据库、生产 `.env` 或生产服务器。**
- 云端环境：US 区 `https://us.cloud.langfuse.com`；验收环境标签 `phase05-1-verify`，性能实验标签 `phase05-1-bench` 与 `phase05-1-bench-real`；SDK `langfuse==5.3.0`；Cloud 健康接口版本 `4.105.0`。

## 2. 源码审计结果

### 2.1 十个审计问题的源码结论

| # | 审计点 | 源码事实（以基线 `18e2788` 为准） | 对埋点设计的影响 |
| --- | --- | --- | --- |
| 1 | 一次 Run 的创建、执行、结束、异常、取消边界 | `Store.claim` 用 `uuid4` 生成内部 `run_id`，插入 `por_app.growth_runs(status='running')` 提交幂等键后，在同一物理连接开启事务并持有 session advisory lock；`active_chat` 用 `asyncio.create_task(execute(...))` 执行；`execute` 成功后先 `turn.save('completed')` 再跑 Memory 更新并回写 `usage/elapsed_ms`；异常时若未提交则 rollback 后保存 `failed`/`cancelled`，再映射为 429（BudgetExceeded）或 502；依赖清理 shield 后取消并等待 task；`claim` 退出兜底保存未提交 Run | 根 Trace 在 `execute` 开头创建、在 `execute` 外层 `finally` 统一结束，覆盖保存后 Memory 维护，且只收尾一次 |
| 2 | `Runner.run` 与 `Runner.run_streamed` | `classify` 始终 `Runner.run(..., max_turns=1, run_config=BASE_CONFIG)`；`answer` 按 `run.events is None` 选择 `Runner.run` 或 `Runner.run_streamed`；流式消费 `raw_response_event`，业务循环 `max_turns=16`，传入 `hooks=HOOKS`、`context=Invocation(run)` | 模型调用不按外层流式标志一刀切：Router 非流式；流式 Run 中业务模型走流式接口，Agent-as-Tool 子运行走嵌套非流式 `Runner.run` |
| 3 | Router、业务、摘要、Memory 模型入口 | Router：MeteredChatModel(component=`router`)；业务：MeteredChatModel(component=agent name)；摘要：`compress` 直接 `client.chat.completions.create` 外包 `budget.call('summary')`；Memory：`memory._complete` 直接 `chat.completions.create` 外包 `budget.auxiliary('memory')`，使用独立 `model_client` | 不能只改 MeteredChatModel，否则漏掉摘要和 Memory；统一从 `Budget.call` / `Budget.auxiliary` 接收 `model` 参数挂接 Generation，恰好复用实际计量边界 |
| 4 | Handoff 与 Agent-as-Tool 执行/并发 | Handoff 调 `on_handoff`，转移会话控制权，目标成为最后 Agent；SDK 的 `on_agent_end` 只在最终输出触发，旧 Agent 不会在 handoff 时收到 `on_agent_end`。Manager 的 `ask_learning`/`ask_career` 由 `delegate()` 包装：先走 `tool_call`（计工具预算），再调 `child.as_tool(..., hooks=HOOKS)` 的嵌套 `Runner.run`；同一轮多工具由 SDK `_FunctionToolBatchExecutor` 建独立 task 并行执行，`run.delegated` 防重复同专业委派；子 Agent 仅只读工具、禁写 Wiki | Handoff 画成“源 Agent 结束后转交，目标 Agent 是根下后续执行”而非把目标永远嵌套在源 Agent 内；Agent-as-Tool 则是真实的 `tool.ask_* → agent.*` 子树。不能依赖 `on_agent_end` 关闭被 Handoff 的旧 Agent |
| 5 | RunHooks、MeteredChatModel、Budget 职责 | Budget：原子准入、计数、`receipts`、Token 结算、`closed`；MeteredChatModel：包装物理模型请求并把 `raw_usage`/流末 usage 写进 Budget；RunHooks：维护本地 `RunMemory.trace` 与 SSE `agent/tool` 事件 | 不另算预算，不另算调用次数；通过 Budget 的只读旁路 observer 采集 Generation，从 RunHooks 采集 Agent/工具/handoff，从 MeteredChatModel 补充流式 TTFT |
| 6 | Trace、Usage、Receipts 持久化 | 本地 `RunMemory.trace` 是简易 `[{kind, agent/name, status, call_id, at_ms, ms}]` 列表；`Turn.save` 将 `usage`（含 `receipts`、counts、Token totals、`unknown_model_usage`）与 `trace` 写入 `growth_runs` 并在同一事务提交会话/历史/消息。SDK 原生 trace 关闭 | 根 Trace 指标直接取自最终 `turn.usage`/`budget.finish()` 结果；Langfuse Trace 与本地 `run_id` 用 `metadata.runId` + SDK `create_trace_id(seed='growagent-run:'+run_id)` 双关联，不把 UUID 以外的业务字符串硬塞为非法 Trace ID |
| 7 | SDK 原生 `tracing_disabled` 范围 | `BASE_CONFIG` 与 `business_config` 均设 `tracing_disabled=True`；`Agent.as_tool` 的嵌套运行默认继承 `context.run_config`；Dockerfile 另设 `OPENAI_AGENTS_DISABLE_TRACING=1` | 全程保持关闭，不上报 OpenAI 官方 Trace，不引入 OpenInference 自动埋点；手工 Langfuse span 与原生 trace 互不影响 |
| 8 | SSE、断开、取消 | `active_chat` 流式创建无界业务事件队列（既有实现，本阶段未改），`frames` 先 `start` 再转发队列事件，最后 `done` 或 `error`；非流式每 0.25s 检查 `request.is_disconnected()` 并抛 499；断开/异常触发依赖清理取消 task。`answer` 内 `CancelledError`/异常先 `result.cancel()` 并 shield drain；工具前导语/重试/最终清理会发 `reset` | 首响应只统计真正向客户端发出的非空白 `delta`，排除 `start`、`agent`、`tool`、`reset`、空增量和被 `withhold` 的 Wiki 后处理文本；记录 `resets` 与 `answerReadyMs` 区分临时输出和最终答案。未扩大既有队列改造范围 |
| 9 | Memory 更新相对保存位置 | `turn.save('completed')` **先于** `memory.update`；Memory 更新异常被捕获并记入 `usage.memory.update.error`，随后 shield 更新 DB 中的 `usage/elapsed_ms` 后返回 | 根 Trace 不能挂在 `turn.save` 后就结束；否则 Memory 模型 Generation 会落在已结束根节点之后或重复建根。根节点结束放在整个 `execute` 的 `finally`，并记录 `answerReadyMs`（答案就绪）与 `savedMs`（首次事务提交） |
| 10 | 可复用数据与需新增采集 | 可直接复用：run_id、session_id（只哈希后发送）、route、最终 agent、预算 counts、Token totals、`unknown_model_usage`、Receipts、工具 `call_id`、Budget 的 `ms/status`、RunHooks 上下文；需新增：匿名 session 哈希、按实际关系的父子 ID 注册、Agent 段结束（handoff/异常兜底）、Generation 的 model/component/TTFT/异常类型、工具预算拒绝与未正常结束收尾、路由降级标记、Root/Generation/Tool 白名单 | 按此边界实现，未改数据库表结构，未新增监控 DB/容器 |

### 2.2 审计驱动的两个关键设计修正

1. **不在 Hook 内依赖 ContextVar 回传父子上下文**：阅读 SDK 0.24.0 源码发现 `on_agent_start`、`on_handoff`、`on_tool_start` 通过 `gather_with_cancel` 在子 task 中执行，在 Hook 内修改 ContextVar 不会传播回外层 Run loop 或之后创建的 `invoke_task`。初版集成测试正是因此发现子节点挂错。最终改为 **RunTelemetry 内部的显式 Agent/工具注册表**（`component`/agent 名查当前打开的 Agent span），并在 `delegate()` 创建的 `Invocation` 上写入 `delegation_tool_call_id`，让嵌套 `on_agent_start` 精确找到它的 `tool.ask_*` 父节点。跨 task、并行工具与多 Run 并发均靠显式归属隔离。
2. **不把每次 Hook/模型调用简单拼成 context manager 嵌套**：Handoff 的源 Agent 收不到 `on_agent_end`，工具抛异常或预算拒绝时也可能收不到 `on_tool_end`。因此每个 span 独立持有句柄，正常 Hook 关闭一次，Run 结束时对仍未关闭的节点做幂等兜底（标记 `incomplete=True` 与 cancelled/failed/rejected），保证“工具开始但未正常结束”可见且不重复结束。

## 3. 最终技术选型与手动埋点原因

- **平台与 SDK**：Langfuse Cloud + `langfuse==5.3.0`（PyPI 最新发布版本）。
  - 兼容核对：SDK 要求 Python `>=3.11,<4.0`（项目 3.11.9 满足），`pydantic>=2,<3`（项目 `2.14.1`），`httpx>=0.15.4,<1.0`（项目 `0.28.1`）；依赖 OTel SDK/OTLP HTTP exporter 1.46.1、`backoff`、`wrapt` 等。实测与 `openai==3.31.0`、`openai-agents==0.24.0` 共存无冲突，锁定解析通过。
  - 版本接口差异：v5 基于 OpenTelemetry，弃用 v2/v3 的 `client.trace()` / `span()` / `generation()`，也没有旧版 `update_current_trace`；Trace 级 input/output 在 Langfuse v4 中弃用，根 input/output 来自根 observation。文档说明 Python SDK v5 仅走 v4 Public API（旧版 ingestion 接口已弃用，SDK 默认走 `/api/public/otel/v1/traces`）。真实 US 区 Cloud 版本 `4.105.0` 实测兼容。
  - 本模块实际使用的接口：`Langfuse(..., environment=..., tracing_enabled=True, timeout=..., flush_at=64, flush_interval=5.0, sample_rate=1.0, mask=..., mask_otel_spans=..., should_export_span=..., tracer_provider=TracerProvider())`、`create_trace_id(seed=...)`、`start_observation(trace_context={"trace_id": ..., "parent_span_id": ...}, as_type=...)`、`observation.update(...)`、`end()`、`propagate_attributes(session_id=..., trace_name=..., metadata=...)`、`flush()`、`shutdown()`。显式 `trace_id` 为 W3C 32 位十六进制，业务 `run_id` 放白名单 metadata；父 ID 用真实父 observation ID。
  - 独立 `TracerProvider`：避免多个测试客户端或重复初始化往全局 provider 叠加 span processor 导致重复导出/串导出；生产配置仍只初始化一次（控制器锁 + key 复用判断）。
- **为什么手动埋点、不用 OpenInference 或原生 trace 转发**：
  1. 隐私：手动路径只构造固定枚举与数值，从一开始就不把 prompt/input/output/tool args 交给任何 SDK；原生 trace / OpenInference 默认会序列化 prompt、消息与工具参数。
  2. 避免重复计量：模型调用已有 `Budget` Receipts，自动模型 tracing 与手工埋点叠加会产生重复 Generation 或重复 Token 统计。
  3. 语义保真：本项目的 Router 降级、检索守卫重跑、Wiki 文本 withhold/reset、Handoff 控制权转移、受限 Agent-as-Tool 并发都不是通用 OpenAI trace 能精确表达的父子语义。
  4. 运维成本：不加监控容器、不加 Prometheus/Grafana/ELK、不加监控数据库，不改 Agent 编排和模型调用顺序；关闭时不 import Langfuse，接近纯无操作。
- **关闭/降级路径**：`OBSERVABILITY_ENABLED=false`（默认）不构造客户端；开启但缺 key 时只打一条不含密钥值的 warning 并降级；SDK 初始化、span 创建/更新/结束、flush/shutdown 均独立 try/except（只捕获 `Exception`，不吞 `CancelledError`），业务原异常原样传播。
- **批量上报可靠性（本轮新增）**：`LANGFUSE_TIMEOUT` 默认 5s（1–60 可配），并在 SDK 默认 OTLP exporter 外层安装 `_RetryingSpanExporter`：单批最多 8 次尝试、45s 重试预算；失败后关闭并清理 httpx 连接池/Session，用新连接重试；`export()` 仅在成功时返回 `SUCCESS`，让 `BatchSpanProcessor` 不提前丢弃批次。仅在未注入自定义 `span_exporter` 时启用（测试用自定义 exporter 保持确定性）。Cloud v4 按 span ID 去重，重试不会造成重复 observation（已由真实云端压测回读验证）。

## 4. 复用的现有 Harness 机制

1. **Budget Receipts 与结算**：模型调用次数/Token/未知 Usage 完全以 `budget.finish()` 与 `receipts` 为准；Generation 的 Token 直接取 Budget 已收集的 usage（来源仍是 provider 的真实 usage），不额外调模型查询 usage，不伪造缺失 Token 为 0（缺 `total_tokens` 时省略 `usage_details` 并设 `unknownUsage=true`）。
2. **MeteredChatModel**：传 `model` 名给 Budget；流式只检查 `response.output_text.delta` 是否含非空白文本并标记 TTFT（转换为 SDK `completion_start_time`），不改事件流、不消费额外 chunk。
3. **RunHooks**：复用同一 `HOOKS` 单例处理 Agent 开始/结束、Handoff、工具开始/结束；原有本地 `RunMemory.trace` 与 SSE 事件逻辑保持原样，仅旁路追加观测调用。
4. **既有工具计量入口 `tool_call`**：Budget 在准入拒绝时通知 observer，将对应已开始的工具 span 收尾为 `rejected` / `BudgetExceeded`，不需要改每个工具函数。
5. **Turn/RunMemory 生命周期**：复用 RunMemory `_started`、`turn.usage`、`turn.save` 与 Memory 后处理顺序，不新增存储字段或后台 worker。

## 5. 新增及修改文件与职责

| 文件 | 变更 | 职责 |
| --- | --- | --- |
| `pyproject.toml`、`uv.lock` | 修改 | 主依赖加入 `langfuse==5.3.0` 并锁定；Docker 的 `uv sync --locked --group cloud` 自动安装主依赖，无需改 Dockerfile 安装命令 |
| `src/por/observability.py` | 新增 / 本轮修改 | 客户端单实例生命周期、白名单清洗、`mask` / `mask_otel_spans` / `should_export_span`、RunTelemetry 根/路由/Agent/工具/Generation 管理、TTFT/首响应/保存时间记录、有界异步关闭；本轮新增 `_RetryingSpanExporter` 与 `_wrap_batch_exporters`、`LANGFUSE_TIMEOUT` 默认 5s、取消/预算超限状态层级修正 |
| `src/por/config.py` | 修改 | `Settings.observability_enabled`（`OBSERVABILITY_ENABLED`，默认 false）、`observability_shutdown_timeout_seconds`（默认 5） |
| `src/por/api.py` | 修改 | lifespan 在线程中执行配置/客户端构建（冷导入约数秒，避免阻塞事件循环），关闭时调用有界异步 shutdown |
| `src/por/budget.py` | 修改 | 可选 observer 与 `model` 参数；准入拒绝/异常类型旁路通知；Receipt 原字段、`status`、计数与 `finish()` 语义保持不变 |
| `src/por/models.py` | 修改 | MeteredChatModel 传模型名；流式遇首个非空白文本增量记录 Model TTFT |
| `src/por/harness.py` | 修改 | RunMemory 增 `telemetry`/`route_error` 字段；Invocation 增 `delegation_tool_call_id`；RunHooks 增加 Agent start/end 与既有 hook 的旁路通知 |
| `src/por/agents.py` | 修改 | Router 降级记录异常类名；摘要 budget.call 传模型名；delegate 传外层 `tool_call_id` 供真实父子映射；`tracing_disabled=True` 未改 |
| `src/por/memory.py` | 修改 | Memory auxiliary 调用传 `memory_model` 名称 |
| `src/por/chat.py` | 修改 | Run 根生命周期收尾（含 budget_exceeded/cancelled/failed 分类）、Router span 与降级结果、SSE 非空白 delta 首响应与 reset 计数、答案就绪/首次保存时间 |
| `deploy/env.example`、`deploy/compose.yaml` | 修改 | 增加默认关闭的 `OBSERVABILITY_*` / `LANGFUSE_*` 配置透传与示例；`LANGFUSE_BASE_URL` 留空时使用 SDK 默认 Cloud 地址；未触碰生产 `.env` |
| `docs/DEVELOPMENT.md`、`README.md` | 修改 | 环境变量（含 `LANGFUSE_TIMEOUT`）、隐私约束与报告入口说明 |
| `tests/test_observability.py` | 修改 | 单元 + PostgreSQL/ASGI 集成测试（离线内存 SpanExporter 捕获经 SDK 处理后的真实导出 span）；本轮新增批量重试包装与取消/预算层级语义 2 个用例（共 20 个） |
| `scripts/benchmark_observability.py` | 新增 | 固定响应 OFF/ON 交替对照、不可达对照、真实进程 RSS 采样与 OTLP 本地接收器；支持容器内 client 模式 |
| `scripts/verify_langfuse_cloud.py` | 新增 / 本轮升级 | 真实 Langfuse Cloud A–F 真实模型 + 明确标注 `controlled_mock` 补充路径；本机一次性 PostgreSQL 拒绝非 loopback；US 区地址与鉴权核验；通过 Langfuse v2 Observations API 回读 11 项检查（唯一根、Session 关联、层级、Handoff/Agent-as-Tool、并行串线、Generation 数、Token 对账、TTFT/时序、终态、Memory 不重复建 Trace、隐私） |
| `scripts/benchmark_langfuse_cloud.py` | 新增 | 三模式（OFF / 本地 OTLP / 真实 Cloud）拉丁方轮转交替压测、后台批次上报埋点、云端可见延迟轮询、真实模型小样本联合验证；仅允许本机数据库 |
| `experiments/phase05_1_observability/` | 新增 | 脱敏实验数据：`benchmark.json`、`container_smoke.json`、`cloud_verify.json`（云端验证结果脱敏摘要）、`cloud_benchmark.json`（最终三模式压测）、`cloud_benchmark_timeout5.json`（修复前复现证据） |

## 6. 埋点字段与首响应/Token 口径说明

- **根 Trace**（name=`growagent.run`，`as_type="agent"`，Trace 名 `GrowAgent Run`）metadata：`runId`、`sessionHash`（SHA-256 带域前缀截断 24 位十六进制，同时作为 `session.id`）、`route`、`agent`、`status`（completed/failed/cancelled/budget_exceeded）、`durationMs`、`answerReadyMs`、`savedMs`、`firstResponseMs`、`firstResponseKind`、`stream`、`resets`、`modelCalls`、`toolCalls`、`searchCalls`、`inputTokens`、`outputTokens`、`totalTokens`、`unknownModelUsage`、安全 `errorType`。不设置根 `input/output`，故 Trace 详情中的输入输出为空。
- **Router**（name=`router`，span）：`component="router"`、`model`、`route`（降级时记录最终 fallback `manager`）、`degraded`、`latencyMs`、`status`（ok/degraded/failed）与 `errorType`；子 Generation 记录实际 router 模型和 Token。
- **Agent / Handoff**：
  - `agent.<name>`（`as_type="agent"`）：`agent`、`status`（completed/handoff/cancelled/budget_exceeded/failed）、`latencyMs`、`incomplete`（异常未正常收 Hook 时）。
  - `handoff.<from>-><to>`：`fromAgent`、`toAgent`、`status`、`latencyMs`。
- **Generation**（name=`llm.<component>`，`as_type="generation"`）：`model` 字段与 metadata `model`、`component`、`latencyMs`、`status`（ok/error/cancelled/unknown）、`errorType`（仅异常类名）、`ttftMs`（仅流式收到首个非空白文本增量时设置）、`unknownUsage`，以及存在的 `usage_details.input_tokens/output_tokens/total_tokens`。不发送 `cost_details`，不使用 Langfuse 默认价格做百炼成本判断或报告。每个 Budget model receipt 最多对应一条 Generation（以 receipt 对象标识去重并弹出句柄，正常 1:1）。
- **工具**（name=`tool.<toolName>`，`as_type="tool"`）：`toolName`、`agent`、`callId`（符合安全字符集的 ID 原样发送，异常格式仅哈希化）、`status`（ok/failed/rejected/cancelled）、`latencyMs`、`errorType`（固定 `ToolError` 或 `BudgetExceeded`）、`incomplete`；绝不传参数或结果。
- **取消与预算超限状态语义（本轮修正）**：
  - 用户取消：根、Agent、Generation 统一 `status=cancelled`、level `WARNING`（用户主动取消不是应用错误）；取消中的模型调用 `unknownUsage=true`。
  - 预算超限：根与触发超限的 Agent 为 `budget_exceeded`；已准入但被 Run 终止打断的工具 span 收尾为 `status=cancelled`、`errorType=BudgetExceeded`、`incomplete=true`；真正被准入拒绝的工具保持 `status=rejected` + `BudgetExceeded`。同一工具不会重复关闭。
- **首响应与总耗时口径**：
  - Model TTFT：从该 Budget 模型调用准入后 `model_started` 到流式模型适配器收到首个非空白 `response.output_text.delta`，写入 metadata `ttftMs`，并经 SDK/Cloud 转换为 `completionStartTime` / `timeToFirstToken`。非流式模型不设置（不伪造）。
  - Run 首响应：从 `RunMemory` 建立（业务 Run 创建处）到服务端向 SSE 队列发出的首个非空白回答 `delta`（排除 `start`、`agent`、`tool`、`reset`、心跳、空增量和 withhold 内容），记 `firstResponseKind=stream_delta`；若仅兜底重发最终文本才首次出现，记 `final_delta_fallback`。
  - 临时输出与最终答案区分：模型前导文本若已先行发给客户端、随后触发 `reset`，首次发送时间已客观发生，因此 `firstResponseMs` 不抹掉，同时增加 `resets` 计数与 `answerReadyMs`（经 sanitize/reconcile 后的最终答案就绪时间）和 `savedMs`（首次 `completed` 事务提交时间）。非流式响应只有在完整答案就绪后才能发给客户端，故记录 `firstResponseKind=non_stream_answer`，其值等于 `answerReadyMs`。
- **Token 对账注意（既有行为，未改变）**：Memory 开启时，立即返回给客户端的 `result["usage"]` 引用首次保存前 usage 快照，而 Memory auxiliary 调用完成后 DB `growth_runs.usage` 与 `turn.usage` 更新为完整执行总量。因此**根 Trace 根指标对账以最终 DB usage 和全部 `kind=="model"` 的 receipts 为准**，Memory 自身额外 1 条 auxiliary Generation 对应其 `component="memory"` receipt；`modelCalls` 仍为业务预算 `model_calls`（Memory auxiliary 沿用原语义不计入该计数）。云端回读验证了全部 19 条 Trace 的云端 Token 总和 = 本地 receipts 总和 = 根 metadata Token = DB usage Token。

## 7. 实际 Trace 层级示例（真实 Langfuse Cloud API 回读）

以下树均由 `scripts/verify_langfuse_cloud.py` 使用 Langfuse Cloud US 区 `GET /api/public/v2/observations` 回读结果构造，按云端返回的实际 `parentObservationId` 关系与 observation 类型/名称/status/model/tokens 展示，**不是本地回调或手工拼接**。所有 19 条 Trace 均验证：每 Trace 唯一根、全部非根 observation 的父 ID 存在于同一 Trace、无跨 Trace 串线。缩进表示父子归属。

### 7.1 典型 Run：真实模型单专业学习任务（`A_learning`，`real_model`，trace `244d1d6029bea23538f518a7ae329f32`）

```text
growagent.run [AGENT] (status=completed)
├─ router [SPAN] (status=ok, model=qwen-flash, latencyMs=716)
│  └─ llm.router [GENERATION] (status=ok, model=qwen-flash, latencyMs=709, unknownUsage=False, tokens=211/9/220)
├─ agent.learning [AGENT] (status=completed, latencyMs=1639)
│  └─ llm.learning [GENERATION] (status=ok, model=qwen-plus, latencyMs=1622, ttftMs=353, unknownUsage=False, tokens=2162/58/2220)
└─ llm.memory [GENERATION] (status=ok, model=qwen-flash, latencyMs=402, unknownUsage=False, tokens=946/9/955)
```

要点：真实百炼流式模型 `qwen-plus` 的 Cloud `timeToFirstToken=0.353s` 与根 metadata `ttftMs=353` 一致；业务答案保存后由 Memory 后处理产生的 `llm.memory` Generation 仍挂在同一根节点下，根直到 `execute` 结束才收尾，未出现第二条根 Trace。该 Run 服务端 `firstResponseMs=1253`、`answerReadyMs=2538`、`savedMs=2551`、`durationMs=2979`。

### 7.2 真实模型综合任务与并行专业委派（`C_comprehensive_real`，`real_model`，trace `91a40c74fa0269b6087de5709eaafb57`）

真实 `qwen-plus` Manager 在同轮自主调用 `ask_learning` 与 `ask_career` 两个委派工具（无 Mock）：

```text
growagent.run [AGENT] (status=completed)
├─ router [SPAN] (status=ok, model=qwen-flash, latencyMs=474)
│  └─ llm.router [GENERATION] (status=ok, model=qwen-flash, latencyMs=472, unknownUsage=False, tokens=205/9/214)
├─ agent.manager [AGENT] (status=completed, latencyMs=16955)
│  ├─ llm.manager [GENERATION] (status=ok, model=qwen-plus, latencyMs=3722, unknownUsage=False, tokens=2519/151/2670)
│  ├─ tool.ask_career [TOOL] (status=ok, latencyMs=2807)
│  │  └─ agent.career [AGENT] (status=completed, latencyMs=2806)
│  │     └─ llm.career [GENERATION] (status=ok, model=qwen-plus, latencyMs=2803, unknownUsage=False, tokens=1805/101/1906)
│  ├─ tool.ask_learning [TOOL] (status=ok, latencyMs=10095)
│  │  └─ agent.learning [AGENT] (status=completed, latencyMs=10093)
│  │     └─ llm.learning [GENERATION] (status=ok, model=qwen-plus, latencyMs=10092, unknownUsage=False, tokens=1790/444/2234)
│  └─ llm.manager [GENERATION] (status=ok, model=qwen-plus, latencyMs=3124, unknownUsage=False, tokens=2862/112/2974)
└─ llm.memory [GENERATION] (status=ok, model=qwen-flash, latencyMs=788, unknownUsage=False, tokens=996/41/1037)
```

要点：`tool.ask_learning` 与 `tool.ask_career` 是真实 Budget 工具调用（callId 分别为 `call_8a53591ad54a45ad8102b6`、`call_db588c16c5424cb489dc19`），各自仅挂自己的子 Agent 与子 Generation，无交叉父子；Manager 先完成工具规划调用、等待两个子任务结果、再做最终整合 Generation。整条 Run 6 条 Generation = 6 个本地 `kind=model` Receipt（router 1 + manager 2 + learning 1 + career 1 + memory 1），Token 总和 `10177/858/11035` 与本地/DB 完全一致。

### 7.3 可控补充：真正并行 Agent-as-Tool + 子 Agent 内并发同名工具（`CM2_parallel_delegation_tools`，`controlled_mock`，trace `d9affadb1dd6210c8bebb3eb09650d53`）

该场景由确定性 Mock 模型响应触发“同一轮并行发起两个委派，且每个子 Agent 内再调用同名 `list_files` 工具”，明确标注 `execution_mode="controlled_mock"`，观测数据真实发往 Langfuse Cloud：

```text
growagent.run [AGENT] (status=completed)
├─ router [SPAN] (status=ok, model=qwen-flash, latencyMs=49)
│  └─ llm.router [GENERATION] (status=ok, model=qwen-flash, latencyMs=46, unknownUsage=False, tokens=11/3/14)
└─ agent.manager [AGENT] (status=completed, latencyMs=195)
   ├─ llm.manager [GENERATION] (status=ok, model=qwen-plus, latencyMs=41, unknownUsage=False, tokens=11/3/14)
   ├─ tool.ask_learning [TOOL] (status=ok, latencyMs=109)
   │  └─ agent.learning [AGENT] (status=completed, latencyMs=107)
   │     ├─ llm.learning [GENERATION] (status=ok, model=qwen-plus, latencyMs=42, unknownUsage=False, tokens=11/3/14)
   │     ├─ tool.list_files [TOOL] (status=ok, latencyMs=5)
   │     └─ llm.learning [GENERATION] (status=ok, model=qwen-plus, latencyMs=54, unknownUsage=False, tokens=11/3/14)
   ├─ tool.ask_career [TOOL] (status=ok, latencyMs=109)
   │  └─ agent.career [AGENT] (status=completed, latencyMs=107)
   │     ├─ llm.career [GENERATION] (status=ok, model=qwen-plus, latencyMs=42, unknownUsage=False, tokens=11/3/14)
   │     ├─ tool.list_files [TOOL] (status=ok, latencyMs=2)
   │     └─ llm.career [GENERATION] (status=ok, model=qwen-plus, latencyMs=55, unknownUsage=False, tokens=11/3/14)
   └─ llm.manager [GENERATION] (status=ok, model=qwen-plus, latencyMs=31, unknownUsage=False, tokens=11/3/14)
```

要点：两个并行委派的子 Agent 各自在正确 `tool.ask_*` 下，两个同名 `list_files` 工具各自归属自己的子 Agent（`CM2` 额外断言 `cm2_parallel_topology_exact=true`）；`CM3_concurrent_same_tools` 进一步验证同一 Agent 内两个并发 `tool.list_files` 拥有不同 `callId`（`cm3_two_distinct_tool_ids_same_agent=true`）。

### 7.4 可控补充：Handoff 层级（`CM1_handoff`，`controlled_mock`，trace `acdc0addcb99c8767168aa76a881eafb`）

```text
growagent.run [AGENT] (status=completed)
├─ router [SPAN] (status=ok, model=qwen-flash, latencyMs=41)
│  └─ llm.router [GENERATION] (status=ok, model=qwen-flash, latencyMs=39, unknownUsage=False, tokens=11/3/14)
├─ agent.learning [AGENT] (status=handoff, latencyMs=333)
│  ├─ llm.learning [GENERATION] (status=ok, model=qwen-plus, latencyMs=318, unknownUsage=False, tokens=11/3/14)
│  └─ handoff.learning->manager [SPAN] (status=completed, latencyMs=0)
└─ agent.manager [AGENT] (status=completed, latencyMs=302)
   └─ llm.manager [GENERATION] (status=ok, model=qwen-plus, latencyMs=301, unknownUsage=False, tokens=11/3/14)
```

要点：源 Agent 在 Handoff 时以 `status=handoff` 显式关闭（不伪造 `on_agent_end`），目标 `agent.manager` 是根下后续兄弟节点而非 learning 的嵌套子节点；`handoff.learning->manager` 记录真实转交关系，`CM1` 额外断言 `cm1_exact_handoff_tree=true`。

真实云端其余路径：预算超限 `F1` 只有 `router`/`llm.router` 与 `agent.learning (budget_exceeded)`，无被拒模型的虚构 Generation；取消 `F2`/`CM8` 的 Generation 缺 usage，`unknownUsage=true`，Cloud `timeToFirstToken` 与本地 `ttftMs` 一致（313ms / 2ms）；`CM4` Provider 失败 Generation 为 `error` + `unknownUsage=true`；`CM5` Router 降级为 `router(degraded)` + `llm.router(error)`，Manager 仍完成；`CM6` 历史压缩 `llm.summary` 与 `llm.memory` 均挂在唯一根下（trace `93d540854264f0055ea6bf5b94969f68`）。

## 8. 自动化测试结果

执行环境：Python 3.11.9、项目 `.venv` 安装 `langfuse==5.3.0`、独立测试 PostgreSQL（`127.0.0.1:55433`，一次性数据库）。

```bash
ruff check src tests scripts
uv lock --check
POR_TEST_DATABASE_URL="postgresql+psycopg://...@127.0.0.1:55433/postgres" \
  python -m pytest -q
```

结果：

- Ruff：**All checks passed!**
- `uv lock --check`：通过（`Resolved 214 packages`）。
- `pytest`：**118 passed, 4 skipped**（约 132 s）。
  - 4 个跳过均为既有环境依赖条件：`.venv-rag` 本地实验依赖未安装（`test_rag_baseline.py`、`test_rag_components.py`）、需要 `POR_TEST_RAG=1`/Milvus/BGE-M3（`test_rag_pipeline.py`）、Windows 符号链接不可用（`test_workspace.py`）。
- `tests/test_observability.py` 单独：**20 passed**（含真实 SDK/ASGI/PostgreSQL 集成用例）。测试全部使用虚拟 `pk-...`/`sk-...` 或虚构标记，不写真实密钥；内存 SpanExporter 捕获经 Langfuse SDK mask、processor 与 OTel exporter 管道之后的真实 span 载荷（仅替换最底层 HTTP 传输终点）。
- 本轮新增 2 个测试：
  1. `test_retrying_span_exporter_recovers_without_premature_drop`：失败/异常后清理连接池并重试成功、成功不重试、耗尽次数返回 FAILURE 且受预算限制、`shutdown/force_flush` 参数兼容。
  2. `test_budget_exceeded_interrupted_tool_not_rejected_and_cancel_level`：预算超限时已准入在途工具为 `cancelled`+`BudgetExceeded`+`incomplete=true`，真正被拒工具为 `rejected`；取消的 Generation/Agent 为 `cancelled` + `WARNING`（与根一致）。

测试覆盖对照（保留既有本地覆盖）：

| 要求项 | 覆盖测试 / 方式 |
| --- | --- |
| 监控关闭、凭据缺失 | `test_disabled_and_missing_credentials_are_safe`（默认 false 不启 client；开启缺 key 启动 API health 200 并安全告警降级）及全量既有测试默认 OFF |
| 正常对话、非流式、流式 | `test_integration_non_stream_and_stream_traces`（两者 local usage 与根 Token/Generation 对账，流式含 TTFT）；真实云端另见第 9 节 |
| Router 路由与降级 | 上两项 + `test_integration_router_fallback_and_multiturn_session`（Router 503 降级 manager，`degraded=True`，Route 子 Generation error，Run 仍 200）；真实云端 `CM5` |
| Handoff | `test_integration_handoff_and_parallel_agent_as_tool`；真实云端 `CM1` |
| Agent-as-Tool（含嵌套工具） | 并行委派测试 + `test_integration_agent_as_tool_nested_tool_and_same_tool_parallel`；真实云端 `C_comprehensive_real`、`CM2` |
| 并发工具（含同名工具） | 同名 `list_files` 两个并发调用 ID 区分；manager 并行 `ask_learning`/`ask_career`；单元 `test_parallel_agents_tools_and_concurrent_run_isolation`；真实云端 `CM3` |
| 多 Run 并发隔离 | `test_parallel_agents_tools_and_concurrent_run_isolation`（4 Run 并发 × 各 2 嵌套 Agent 并发，4 个不同 trace_id，跨 trace 无交叉父子） |
| 模型调用异常 | `test_integration_tool_failure_and_user_cancel_and_provider_failure`（provider 503 → Run failed、Generation error/unknownUsage）+ 单元 `RuntimeError`；真实云端 `CM4` |
| 工具调用异常 / 未正常结束 / 预算拒绝 | 工具返回 `{"error":...}` → `status=failed`、`ToolError`；单元测试预算拒绝 `rejected` + 未结束工具兜底；真实云端 `CM7` |
| Usage 缺失 | `test_streaming_ttft_usage_missing_errors_and_cancel`（usage 空时不带 `usage_details`，`unknownUsage=True`；根 `unknownModelUsage` 精确匹配）；真实云端 `F2`/`CM4`/`CM5`/`CM8` |
| 预算超限 | `test_integration_budget_exceeded_and_privacy_markers`（HTTP 429、根 `budget_exceeded`、无虚构被拒模型 Generation）；真实云端 `F1`/`CM7` |
| 用户取消 | ASGI 流式 `http.disconnect` → DB `cancelled`、根/Generation/Agent `cancelled`，取消中的模型 `unknownUsage=True`；真实云端 `F2`/`CM8` |
| Langfuse 不可达 | 单元真实 OTLP client 指向本地关闭端口（`127.0.0.1:9`）；`test_integration_langfuse_unreachable_business_continues` 完整 `/chat` 200 且 Token 正常 |
| 上报过程异常 / 批量重试 | 单元 `start_observation` 抛错业务/Budget 不变；`test_retrying_span_exporter_recovers_without_premature_drop`；集成 `test_integration_reporting_failure_keeps_business_result` |
| 敏感数据泄露 | 单元白名单/mask/export patch 断言 + 集成 sentinel 标记测试；真实云端 19 条 Trace API 回读检查（见第 10 节） |
| 应用关闭 | `test_shutdown_is_bounded_and_flushes_remaining_spans`（shutdown 后未 flush 队列落 exporter；SlowClient timeout 后约 0.05s 返回）+ 全部 TestClient 生命周期退出 |

CI：此前代码提交 `bf38c67` 的 GitHub Actions `postgres-tests` 已通过（run `52053153402`）；本轮真实云端验收提交推送后在同一 Draft PR #19 上重新触发 CI 复验（不新建分支、不合并）。

## 9. Langfuse Cloud 真实云端验证结果（US 区）

**状态：已验证通过（19/19 场景，`all_verified=true`）。** 执行时间 `2026-12-27T05:40:41Z`（UTC），环境标签 `phase05-1-verify`，Base URL 与 SDK 实际解析 Base URL 均为 `https://us.cloud.langfuse.com`（`sdk_base_url_is_us=true`），鉴权检查 `auth_check=true`，Cloud 健康接口版本 `4.105.0`。

验证原则：

- 使用**真实百炼模型**（`qwen-flash`/`qwen-plus`）与**真实 Langfuse Cloud** 执行 A–F 场景；全部提示词与资料为合成模拟数据（虚构角色、虚构课程问题、测试工作区临时文件），未输入任何真实简历/个人资料。
- 真实模型无法稳定触发的确定性路径（Handoff、并行 Agent-as-Tool、同名并发工具、Provider 失败、Router 降级、摘要+Memory、工具预算拒绝、可重复取消）使用已有 `controlled_mock` 模型响应补充，全部明确标注 `execution_mode="controlled_mock"`，其观测数据同样真实发往 Langfuse Cloud 并通过 API 回读核验；`real_model` 与 `controlled_mock` 在结果与报告中分开统计。
- **不依据本地 SDK 调用成功判断**：每条场景都通过 Langfuse Public API `GET /api/public/v2/observations`（字段 `core,basic,time,io,metadata,model,usage,metrics,trace_context`）按 `traceId` 回读真实云端数据，经过 4 轮轮询（`readback_polls=4`）直至云端数据稳定；`flush_duration_ms=244.548` 仅为本地 SDK flush 耗时，不等同于云端可见。
- 隔离与安全：临时 PostgreSQL 库 `grow_verify_e33036bede36` 创建并在结束后删除；临时工作目录 `verify_ws_ca6e7bae`；非 loopback 数据库拒绝（`non_local_db_rejected=true`）；脚本与输出不打印密钥，脱敏结果保存于 `experiments/phase05_1_observability/cloud_verify.json`。

### 9.1 真实模型场景 A–F（8 次 Run，全部 `verified=true`）

多轮会话由 `A_learning`（第 1 轮）、`E_multi_turn_2`（第 2 轮）、`E_multi_turn_3`（第 3 轮）组成；`F1`/`F2` 复用同一会话以验证异常/取消不破坏会话关联。

| 场景 | 模式 | 路由 / 最终 Agent | 流式 | 终态（DB / 根 Trace） | 首响应 ms | 总耗时 ms | 云端 obs / gen（本地 receipts） | 未知 Usage | verified |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `A_learning` 单专业学习 | real_model | learning / learning | 是 | completed / completed | 1253（`stream_delta`） | 2979（HTTP 3012） | 6 / 3（3） | 0 | 是 |
| `B_career` 单专业职业 | real_model | career / career | 否 | completed / completed | 5521（`non_stream_answer`） | 6120（HTTP 6149） | 6 / 3（3） | 0 | 是 |
| `C_comprehensive_real` 综合任务（真实模型自主并行委派） | real_model | manager / manager | 否 | completed / completed | 17468 | 18308（HTTP 18338） | 13 / 6（6） | 0 | 是 |
| `D_profile_qa` 个人资料工作区问答 | real_model | manager / manager | 否 | completed / completed | 3777 | 4762（HTTP 4796） | 12 / 6（6） | 0 | 是 |
| `E_multi_turn_2` 多轮第 2 轮 | real_model | learning / learning | 否 | completed / completed | 2346 | 3263（HTTP 3294） | 6 / 3（3） | 0 | 是 |
| `E_multi_turn_3` 多轮第 3 轮 | real_model | learning / learning | 是 | completed / completed | 754（`stream_delta`） | 2572（HTTP 2628） | 6 / 3（3） | 0 | 是 |
| `F1_budget_exceeded_real` 预算超限 | real_model | learning / learning | 否 | failed（HTTP 429）/ budget_exceeded | — | 700（HTTP 734） | 4 / 1（1） | 0 | 是 |
| `F2_user_cancel_real_stream` 真实流式取消 | real_model | learning / learning | 是 | cancelled / cancelled | 818（`stream_delta`） | 919（HTTP 947） | 5 / 2（2） | 1 | 是 |

场景说明：

- `A_learning`：真实 `qwen-flash` Router + `qwen-plus` 流式回答 + `qwen-flash` Memory 更新；Cloud `timeToFirstToken=0.353s` 与 metadata `ttftMs=353` 一致；答案 `answerReadyMs=2538`、首次保存 `savedMs=2551`、总耗时 `2979ms`，Memory 后处理发生在保存之后且仍纳入同一根 Trace。
- `B_career`：非流式职业问题，耗时 6120ms（真实模型非流式首响应=完整答案就绪，`firstResponseKind=non_stream_answer`）。
- `C_comprehensive_real`：真实模型自主决定同时调用 `ask_learning` 与 `ask_career`（2 个真实工具 span、2 个子 Agent、6 条 Generation），云端树与 Token 对账完整（见 7.2）。
- `D_profile_qa`：真实 Manager 调用 `list_files`（2 次）与 `read_file` 读取合成工作区 `memory/profile.md`，3 个工具 span 均正确归属 `agent.manager`，无参数/内容泄露；6 条 Generation（Manager 4 + Router 1 + Memory 1）。
- `E_multi_turn_2/3`：同一 session 连续对话；全部 3 轮（A 为第 1 轮）共用匿名 `sessionHash`，历史/记忆上下文连续。
- `F1_budget_exceeded_real`：`POR_MAX_MODEL_CALLS=1`，Router 用掉 1 次模型预算后业务模型准入被拒；HTTP 429，DB Run 状态 `failed`（既有业务语义），Trace 根 `status=budget_exceeded`；云端只有 1 条真实发生的 Router Generation，无虚构被拒模型 Generation。
- `F2_user_cancel_real_stream`：真实流式回答进行中客户端断开，记录首个流式 delta `818ms`、模型 TTFT `313ms`；根/Agent/Generation 均 `cancelled`，取消中的 `llm.learning` 无 usage，`unknownUsage=true`，云端对应 `missing_usage_generations_cloud=1` 与本地一致。

### 9.2 可控 Mock 补充场景（11 次 Run，全部 `verified=true`，均发往真实 Cloud）

| 场景 | 触发路径 | 终态（根 Trace） | 云端 obs / gen（本地 receipts） | 未知 Usage | 专项断言 |
| --- | --- | --- | --- | --- | --- |
| `CM1_handoff` | Handoff learning → manager | completed | 8 / 3（3） | 0 | `cm1_exact_handoff_tree=true`：源 Agent `handoff` 关闭、目标 Agent 为根下后续节点、handoff span 存在 |
| `CM2_parallel_delegation_tools` | 同轮并行 `ask_learning` + `ask_career`，子 Agent 内各调用 `list_files` | completed | 16 / 7（7） | 0 | `cm2_parallel_topology_exact=true`：两子树各自归属、无串线 |
| `CM3_concurrent_same_tools` | 同一 Agent 内两个并发同名 `list_files` | completed | 8 / 3（3） | 0 | `cm3_two_distinct_tool_ids_same_agent=true` |
| `CM4_provider_failure` | 业务模型 Provider 503 | failed | 5 / 2（2） | 1 | `cm4_error_generation_marked=true`：失败 Generation `error` + `unknownUsage` |
| `CM5_router_degraded` | Router 503 降级 manager | completed | 5 / 2（2） | 1 | `cm5_router_fallback_degraded=true`：router `degraded`，llm.router `error`，Run 仍成功 |
| `CM6_seed_turn_1` | 摘要会话种子第 1 轮 | completed | 6 / 3（3） | 0 | 同 session 连续 3 轮种子 |
| `CM6_seed_turn_2` | 摘要会话种子第 2 轮 | completed | 6 / 3（3） | 0 | — |
| `CM6_seed_turn_3` | 摘要会话种子第 3 轮 | completed | 6 / 3（3） | 0 | — |
| `CM6_summary_and_memory` | 历史压缩 + Memory 后处理 | completed | 7 / 4（4） | 0 | `cm6_summary_and_memory_gens_under_root=true`：`llm.summary`、`llm.memory` 均在同一根下 |
| `CM7_tool_budget_rejected` | 工具预算拒绝（含已准入在途工具被终止） | budget_exceeded | 7 / 2（2） | 0 | `cm7_tool_rejected_or_budget_ended=true`：1 个 `rejected` + 1 个 `cancelled`+`incomplete=true`，不伪造 rejected |
| `CM8_user_cancel_mock` | 可控取消流式 Run | cancelled | 5 / 2（2） | 1 | `cm8_cancelled_gen_warning_level=true`：根/Agent/Generation 均 `cancelled`+`WARNING` |

### 9.3 多轮会话 Session 关联（云端 Session API 查询）

通过 Langfuse API 以服务端 `sessionId` 过滤查询共享会话（`query_session_hash=c7564ea40a1c49bfaa7bfc0f`）：

- 期望的 3 条多轮 Trace（`A_learning`、`E_multi_turn_2`、`E_multi_turn_3`）在查询结果中全部找到（`all_expected_traces_found=true`）。
- 查询返回 27 个 observation、5 条不同 Trace：除上述 3 条多轮 Trace 外，还有复用同一会话执行异常/取消验证的 `F1_budget_exceeded_real`（429）与 `F2_user_cancel_real_stream`（取消）；5 条 Trace 全部使用同一匿名 `sessionId`（`all_session_ids_equal_hash=true`），无一条包含原始会话 UUID（`raw_session_id_absent=true`）。`passed=true`。
- 该结果证明：Session 关联在多轮正常对话、预算超限失败与用户取消下均保持正确，且只暴露不可逆哈希。

### 9.4 重点检查逐项结果

| # | 检查项 | 结果与证据 |
| --- | --- | --- |
| 1 | 每次 Run 唯一根 Trace | 通过。`distinct_trace_per_run=true`，`trace_count=19`；19 条场景逐条断言 `len(roots)==1` 且根为 `growagent.run` |
| 2 | Session 正确关联多轮对话 | 通过。见 9.3；Session API 返回的 observation 全部 `sessionId` 等于匿名哈希，原始 UUID 不存在 |
| 3 | Router / Agent / Generation / Tool 层级正确 | 通过。全部场景 `hierarchy_ok=true`；每个非根 `parentObservationId` 存在于同一 Trace 的 observation ID 集合；真实模型执行树见 7.1/7.2 |
| 4 | Handoff 与 Agent-as-Tool 符合实际执行关系 | 通过。`CM1` Handoff 树精确匹配（源 Agent `handoff`、目标 Agent 根下兄弟）；真实 `C_comprehensive_real` 与 `CM2` 的 `tool.ask_*` 下挂对应子 Agent/Generation，`delegation_tool_ids` 与工具 `callId` 一致 |
| 5 | 并行专业 Agent 是否存在父子节点串线 | 通过。`no_parallel_crosswire=true`；`CM2` 两个并行委派子树各自完整、无交叉；`CM3` 同名并发工具 ID 区分；跨 Trace 查询无混入 |
| 6 | Generation 是否重复或遗漏 | 通过。`generation_count_ok=true`；19 条场景云端 Generation 总数 61 = 本地 `kind=model` receipts 总数 61（真实模型 27=27、controlled_mock 34=34）；每条含 Memory 后处理的 Trace 恰有 1 条 `llm.memory`，`CM6` 另含 1 条 `llm.summary`，均挂唯一根下；无重复、无缺失 |
| 7 | 云端 Token 与本地 Budget Receipts 是否一致 | 通过。`token_reconciliation_ok=true`；19/19 场景 cloud tokens = receipts = 根 metadata = DB usage；真实模型合计 `37050/1634/38684`，模拟合计 `341/93/434`；明细见 9.5 |
| 8 | TTFT、首响应时间、总耗时是否合理 | 通过。`timing_ok=true`；6 条流水场景云 `timeToFirstToken` 与本地 `ttftMs` 逐个一致（`0.353/0.243/0.313/0.066/0.063/0.002s`）；非流式两侧均无 TTFT；真实模型首响应 754–17468ms、总耗时 700–18308ms（与问题复杂度/是否流式/是否多模型调用一致）；`answerReadyMs`/`savedMs`/`durationMs` 顺序合理（保存发生在答案就绪后，Memory 后处理纳入根耗时） |
| 9 | 取消、异常、预算超限是否正确结束 Trace | 通过。`terminal_status_ok=true`；`F1` budget_exceeded 仅 1 条真实 Generation；`F2`/`CM8` cancelled 且取消中 Generation `unknownUsage=true`；`CM4` failed 且错误 Generation 为 `error`；`CM5` 降级仍 completed；`CM7` rejected 与 cancelled 工具区分明确；所有 Trace 均有明确终态与结束时间 |
| 10 | Memory 后处理是否造成重复 Trace | 通过。`memory_no_duplicate_trace_ok=true`；所有含 Memory 的场景 `len(roots)==1`，每条 `llm.memory` 的父节点为唯一根且 `endTime <= 根结束时间`；`CM6` 摘要+Memory 也同根；19 条 Trace 中无第二条根或根结束后新根 |
| 11 | 是否存在异常消息、用户输入、工具参数、模型回答等敏感内容泄露 | 通过。`privacy_ok=true`；19/19 场景 `leaked_markers_count=0`、`io_absent=true`、`unexpected_metadata_keys=[]`；详第 10 节 |

### 9.5 本地 Budget Receipts 与真实云端 Token 对账表

单位：Token（`input/output/total`）。数据来自本地 `Budget Receipts`、Langfuse Cloud v2 API 回读、Trace 根 metadata、活动数据库 `growth_runs.usage`；四列在所有场景完全一致。

| 场景 | 模式 | 本地 receipts (in/out/total) | 云端回读 (in/out/total) | 根 metadata total | DB usage total | Cloud Gen / 本地 receipts | 一致 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `A_learning` | real_model | 3319/76/3395 | 3319/76/3395 | 3395 | 3395 | 3/3 | 是 |
| `B_career` | real_model | 3360/228/3588 | 3360/228/3588 | 3588 | 3588 | 3/3 | 是 |
| `C_comprehensive_real` | real_model | 10177/858/11035 | 10177/858/11035 | 11035 | 11035 | 6/6 | 是 |
| `D_profile_qa` | real_model | 12177/161/12338 | 12177/161/12338 | 12338 | 12338 | 6/6 | 是 |
| `E_multi_turn_2` | real_model | 3714/142/3856 | 3714/142/3856 | 3856 | 3856 | 3/3 | 是 |
| `E_multi_turn_3` | real_model | 3857/151/4008 | 3857/151/4008 | 4008 | 4008 | 3/3 | 是 |
| `F1_budget_exceeded_real` | real_model | 218/9/227 | 218/9/227 | 227 | 227 | 1/1 | 是 |
| `F2_user_cancel_real_stream` | real_model | 228/9/237 | 228/9/237 | 237 | 237 | 2/2 | 是 |
| `CM1_handoff` | controlled_mock | 33/9/42 | 33/9/42 | 42 | 42 | 3/3 | 是 |
| `CM2_parallel_delegation_tools` | controlled_mock | 77/21/98 | 77/21/98 | 98 | 98 | 7/7 | 是 |
| `CM3_concurrent_same_tools` | controlled_mock | 33/9/42 | 33/9/42 | 42 | 42 | 3/3 | 是 |
| `CM4_provider_failure` | controlled_mock | 11/3/14 | 11/3/14 | 14 | 14 | 2/2 | 是 |
| `CM5_router_degraded` | controlled_mock | 11/3/14 | 11/3/14 | 14 | 14 | 2/2 | 是 |
| `CM6_seed_turn_1` | controlled_mock | 33/9/42 | 33/9/42 | 42 | 42 | 3/3 | 是 |
| `CM6_seed_turn_2` | controlled_mock | 33/9/42 | 33/9/42 | 42 | 42 | 3/3 | 是 |
| `CM6_seed_turn_3` | controlled_mock | 33/9/42 | 33/9/42 | 42 | 42 | 3/3 | 是 |
| `CM6_summary_and_memory` | controlled_mock | 44/12/56 | 44/12/56 | 56 | 56 | 4/4 | 是 |
| `CM7_tool_budget_rejected` | controlled_mock | 22/6/28 | 22/6/28 | 28 | 28 | 2/2 | 是 |
| `CM8_user_cancel_mock` | controlled_mock | 11/3/14 | 11/3/14 | 14 | 14 | 2/2 | 是 |
| **合计（19 场景）** | **61 Generation** | **37391/1727/39118** | **37391/1727/39118** | **39118** | **39118** | **61/61** | **是** |

补充：

- 未知 Usage 对账：`F2_user_cancel_real_stream`、`CM4_provider_failure`、`CM5_router_degraded`、`CM8_user_cancel_mock` 各 1 条缺 usage 的 Generation（本地 `unknown_model_usage=1`），云端回读对应 1 条无 usage_details 且 `unknownUsage=true`，`missing_usage_generations_cloud` 与本地一致；其余 15 场景均为 0。
- 存在 Memory 后处理的场景（A/B/C/D/E2/E3/CM6_seed×3/CM6_summary=10 条）其 `llm.memory` Generation 均计入本地 receipts、云端 Token、根 metadata 与 DB usage；HTTP 即时响应中的 usage 快照口径差异沿用既有行为，不影响上述四者对账。

## 10. 隐私泄露测试结果

**状态：本地导出载荷级测试 + 真实云端 API 回读双重验证通过。**

防护分层：

1. **产生侧白名单**：所有 metadata 经 `_clean_metadata` 字段白名单与值类型/格式校验（仅允许枚举、整数计数/耗时、UUID、十六进制 session hash、限定字符集模型/工具名、异常类名正则、固定布尔项）；所有 `update()` 从不传 `input` 或 `output`。
2. **SDK `mask` 回调**：metadata dict 再经白名单清洗；任何非 dict（包括意外传入的字符串 input/output）一律替换为 `"[redacted]"`；dict 内未知字段被清空。
3. **导出阶段 `should_export_span`**：只放行 instrumentation scope 为 `langfuse-sdk` 的 span，第三方 OTel 自动插桩（HTTP、GenAI 等）即使被其他库启用也不会从本客户端导出。
4. **导出阶段 `mask_otel_spans`**：删除白名单之外的任何 OTel 属性（包括 `input`、`output`、`gen_ai.*`、HTTP header/URL 等），并对 `langfuse.observation.metadata.*` / `langfuse.trace.metadata.*` 的值做 JSON 解码 + 二次白名单校验，不合格即删除；不依赖 `capture_input=False` 单一开关。
5. **异常与日志**：只传 `type(exc).__name__`（且经类名正则）和固定 `status_message`；不传异常文本/堆栈，不调用 `record_exception`；模块 warning 只记录固定操作名与异常类型。客户端 `debug=False`。
6. **OTLP 认证头隔离**：SDK 的 Basic Authorization 只用于发往 Langfuse 服务端的 exporter HTTP header，不在 span attributes/metadata 中，报告与测试日志不打印 key。

真实云端回读检查（`verify_langfuse_cloud.py`）：

- 每条场景注入唯一合成标记：全局提示词 sentinel、虚构个人资料 `profile.md` 标记、原始 session UUID、用户 ID、Bearer token，并在云端返回 JSON 中全局搜索 `LANGFUSE_SECRET_KEY`、`DASHSCOPE_API_KEY` 及各场景 marker；同时检查 19 条 Trace 共 137 个 observation 的 `input`/`output` 是否为空、metadata 键是否超出白名单。
- 结果：**19/19 场景 `leaked_markers_count=0`、`io_absent=true`、`unexpected_metadata_keys=[]`**；137 个云端 observation 的 `input`/`output` 均为空；`raw_session_id_absent=true`，`session.id` 仅出现匿名哈希。公开项目标识 `scope.attributes.public_key` 会由 Langfuse 云端在 scope metadata 中返回，属于项目公开标识而非密钥；校验器将其作为服务端固定字段白名单放行，不视为敏感泄露。除该固定字段外，无用户消息、模型回答、Memory/Wiki/RAG 原文、工具参数/结果、异常消息、原始 session UUID、用户 Bearer token、Langfuse secret key、百炼 API key 出现在云端回读数据中。
- 结论边界：本地测试额外验证了经 SDK mask/exporter 管道后的最终导出载荷无 marker；真实云端验证覆盖 API 回读字段与上述合成场景（未向真实云端发送真实个人资料），云端 UI 页面文本未做人工截图逐项核对（UI 层展示由同一 API 对象字段驱动，但未声称做过视觉审查）。

## 11. 性能对照实验

### 11.1 本地对照：可控固定模型工作负载（每组预热后 32 次，OFF vs 本地 OTLP ON）

实验数据：`experiments/phase05_1_observability/benchmark.json`（脚本 `scripts/benchmark_observability.py`）。

- 两个独立长驻 uvicorn 进程分别 OFF 与 ON（ON 指向本地真实 HTTP OTLP 接收器，返回合法 `ExportTraceServiceResponse` 200）；每组预热 5 次后交替 32 次。
- 工作负载（`stream=True`，每 Run 新建 session，历史/summary/Memory/Wiki 自动写/联网检索/RAG 关闭）：Router 非流式返回 `{"route":"learning"}`；Learning 流式调用 `list_files`；工具执行后 Learning 流式返回固定 `"fixed answer"`。每次模型调用固定 sleep 20ms；每 Run 期望 `model_calls=3`、`tool_calls=1`、`total_tokens=36`、`unknown_model_usage=0`。
- 平台：Windows 11 主机、Python 3.11.9、Langfuse 5.3.0（非 2C2G 生产机、不含公网模型延迟）。

| 指标 | OFF | ON（本地 OTLP 可达） | 变化 |
| --- | --- | --- | --- |
| 启动时间（spawn → `/health` 200） | 3988.852 ms | 6973.917 ms | +2985.065 ms（+74.84%） |
| 预热后空闲常驻 RSS | 156.24 MiB | 181.16 MiB | +24.92 MiB（+15.95%） |
| 测量期 RSS 峰值 | 159.75 MiB | 185.62 MiB | +25.87 MiB（+16.19%） |
| 结束时 RSS（较自身空闲） | 159.74 MiB（+3.50） | 185.62 MiB（+4.46） | 32 次窗口内未见持续单调增长 |
| Run 总耗时 P50 | 177.008 ms | 178.339 ms | **+0.752%**（<5% 目标） |
| Run 总耗时 P95 | 195.628 ms | 194.765 ms | -0.441% |
| Run 首响应 P50 | 159.413 ms | 157.794 ms | -1.016% |
| Run 首响应 P95 | 178.178 ms | 176.725 ms | -0.815% |
| 模型调用 / 工具调用 / Token | 每次 3 / 1 / 36 | 每次 3 / 1 / 36 | 完全一致 |
| 未确认 Usage | 每次 0 | 每次 0 | 完全一致 |

监控不可达组（ON 指向未监听端口，`LANGFUSE_TIMEOUT=1`，额外 16 次）：业务成功率 100%，Run P50 `179.478 ms`（较 OFF +1.395%），P95 `196.046 ms`（+0.214%），首响应 P50 `161.248 ms`（+1.151%）；模型/工具/Token/未知 Usage 与 OFF 完全一致。

### 11.2 本地与容器复现命令

```bash
# 一次性本地 PostgreSQL（不接触生产库）
docker run -d --name grow-obs-perf-pg -e POSTGRES_PASSWORD=localbenchpass \
  -p 127.0.0.1:55432:5432 postgres:17-alpine

python scripts/benchmark_observability.py \
  --database-url "postgresql+psycopg://postgres:localbenchpass@127.0.0.1:55432/postgres" \
  --iterations 32 --warmup 5 --unreachable-iterations 16 \
  --output experiments/phase05_1_observability/benchmark.json

docker rm -f grow-obs-perf-pg
```

### 11.3 Docker 构建、镜像体积与 2C / 512 MiB 限额实跑

- `docker build -f deploy/Dockerfile -t growagent:phase05.1-test .` 构建成功；`uv sync --locked --no-default-groups --group cloud` 正常安装锁定版本（含 langfuse 5.3.0）。
- Compose 校验：以全 dummy 环境变量执行 `docker compose -f deploy/compose.yaml config --quiet` 通过（API 默认 `OBSERVABILITY_ENABLED=false`）。
- 镜像大小：基线 `growagent:18e2788...` `600,142,207 bytes`（572.34 MiB）→ `growagent:phase05.1-test` `613,074,557 bytes`（584.67 MiB），增加 **12,932,350 bytes（+12.33 MiB，+2.15%）**。
- 容器限额实跑（`--cpus=2 --memory=512m --memory-swap=512m`，独立 client 容器，同工作负载预热 3 + 12 次；数据 `container_smoke.json`）：

| 指标 | OFF 容器 | ON 容器（本机 OTLP 接收器） |
| --- | --- | --- |
| `docker stats` 内存 / 512 MiB 占比 | 135.9 MiB / 26.55% | 155.9 MiB / 30.45% |
| `OOMKilled` / 运行状态 | false / true | false / true |
| 模型 / 工具 / Token | 每次 3 / 1 / 36 | 每次 3 / 1 / 36 |
| 12 次小样本 Run P50 / P95 | 182.290 / 190.029 ms | 186.580 / 258.808 ms |

> 容器组仅用于限额与功能冒烟结论（不 OOM、计数一致），主性能结论采用 11.1 与 11.4 的 32 次交替对照。`docker stats` cgroup 内存包含文件缓存，与 Python 进程匿名 RSS 不是同一口径。

### 11.4 真实 Langfuse Cloud 三模式对照（固定 Mock 模型，每组预热 5 次 + 32 次）

实验数据：`experiments/phase05_1_observability/cloud_benchmark.json`；脚本 `scripts/benchmark_langfuse_cloud.py`；修复前首轮证据 `cloud_benchmark_timeout5.json`。

- 三种模式：`off`（`OBSERVABILITY_ENABLED=false`）、`local_otlp`（ON + 本机 OTLP HTTP 接收器）、`cloud`（ON + 真实 US 区 Langfuse Cloud，环境 `phase05-1-bench`，`LANGFUSE_TIMEOUT=5s`、`flush_at=64`、`flush_interval=5s`）。
- 每组独立常驻 worker 进程；按拉丁方轮转顺序交替执行，使每模式在每个时间槽均等出现并与其他模式相邻交替；每组预热 5 次，之后测 32 次；同一固定 Mock 工作负载（3 次模型调用、每次固定 sleep 20ms、1 次工具调用、每 Run 30/6/36 Token）。
- 三类耗时明确分开测量：
  1. **业务请求耗时**：客户端 `POST /chat` 开始 → SSE 首个非空白 delta（首响应）与 SSE `done`（Run 总耗时）；与后台导出/云端可见性无关。
  2. **后台上报耗时**：worker 后台 `BatchSpanProcessor` 线程中每次 `OTLPSpanExporter.export()` 的实际耗时（由进程内 OTLP exporter 埋点记录，不阻塞业务线程，也不是云端可见时间）。
  3. **云端数据可见延迟**：从客户端收到 Run `done` 帧到 Trace 可通过 `GET /api/public/v2/observations` 查询到（首行可见 / 整树完整 / 两次确认稳定）；受本地 `flush_interval=5s` 批处理、公网传输、Cloud 入库与查询 API 延迟、突发查询限流共同影响。

| 指标 | OFF | 本地 OTLP | 真实 Langfuse Cloud | 相对 OFF（Cloud） |
| --- | --- | --- | --- | --- |
| 启动时间（spawn → `/health` 200） | 4709.273 ms | 6030.821 ms（+28.06%） | 6108.034 ms（+29.70%） | +1398.761 ms |
| 预热后空闲 RSS | 171.96 MiB | 181.54 MiB（+9.58） | 182.78 MiB（+10.82） | +6.29% |
| 测量期 RSS 峰值（约 20ms 采样） | 176.41 MiB | 186.10 MiB（+9.69） | 189.52 MiB（+13.11） | +7.43% |
| 结束后 RSS（较自身空闲，看增长） | 174.82 MiB（+2.86） | 184.59 MiB（+3.05） | 188.16 MiB（+5.38） | 小幅缓存增量 |
| **Run 总耗时 P50** | **179.823 ms** | **180.910 ms（+0.604%）** | **184.779 ms（+2.756%）** | **<5% 目标达成** |
| **Run 总耗时 P95** | 190.031 ms | 199.617 ms（+5.044%） | 205.829 ms（+8.313%） | 尾部受网络/调度波动 |
| **首响应 P50** | 160.040 ms | 160.752 ms（+0.445%） | 163.842 ms（+2.376%） | 业务侧无阻塞 |
| 首响应 P95 | 169.311 ms | 178.604 ms（+5.489%） | 181.301 ms（+7.082%） | — |
| 模型调用 / 工具调用 / Token（每 Run） | 3 / 1 / 36（30/6/36） | 3 / 1 / 36 | 3 / 1 / 36 | 完全一致 |
| 未知 Usage | 0 | 0 | 0 | 完全一致 |
| 云端根 Trace 实际接收率 | — | — | **32/32（100%）** | 逐条回读 |
| 云端整树完整接收率 | — | — | **32/32（100%，每 Trace 7 个 observation）** | 逐条回读 |
| 云端 Generation 接收 | — | — | **96/96（100%）** | 与本地 receipts 1:1 |
| 云端 Token 对账通过率 | — | — | **32/32（100%）** | 本地 960/192/1152 = 云端 |
| 后台批次上报（成功批次 / 失败尝试 / 丢弃 span） | 0 / 0 / 0 | 8 / 0 / 0（259 spans） | 5 / 2（重试后成功）/ **0**（259 spans） | 0 丢弃 |
| 单次尝试上传耗时 P50 / P95 | — | 6.800 / 33.730 ms | 286.041 / 1984.672 ms | 公网 US 区 |
| 含重试批耗时 P50 / P95（最大） | — | 11.576 / 36.343 ms | 291.984 / 16513.191 ms（最大 16513.191 ms） | 慢连接触发超时重试 |
| 最后 Run 结束后后台排空滞后 | — | 3.563 s | 2.213 s | 均短于 flush_interval |
| 云端可见延迟：突发队列（32 条回读）首行/整树 P50 | — | — | 63.912 s（P95 73.873，最小 53.196，最大 74.614） | 从客户端 done 计 |
| 云端可见延迟：两次确认稳定 P50 | — | — | 68.475 s | — |
| 云端可见延迟：整批全部可见（参考末尾 Run） | — | — | 首行/整树 52.937 s；稳定 57.501 s | 32 条队列共同参考点 |
| 云端可见延迟：单条顺序探针（5 次）P50 | — | — | **12.632 s**（最小 7.793，最大 51.515） | 单条自然 5s flush 批次 |

关键解读：

- **业务请求耗时与后台上报/云端可见延迟已严格解耦**：Cloud 模式 Run P50 仅 +2.756%（<5% 目标），首响应 P50 +2.376%；后台 OTLP 上传在独立线程/线程池进行，P95 批次耗时因一次公网慢连接触发重试达 16.5s，但业务请求不受阻塞（0 失败、0 丢弃、Token/调用完全一致）。
- **云端实际接收率 100%**：32 条测量 Run 全部通过 Cloud API 回读到唯一根与完整 7 个 observation 树，96 条 Generation、Token 对账 32/32 通过；`readback_api_stats` 共 35 次 API 请求出现 1 次 HTTP 429（查询侧限流，轮询自动等待后成功，不影响接收结果）。
- **云端数据可见延迟**：单条顺序探针 P50 约 `12.6s`（含最长 5s 的 `flush_interval` 批等待 + Cloud 接收/索引/查询延迟）；32 条突发压测后集中轮询受队列与 1 次 429 限流影响 P50 约 `63.9s`。该延迟属于**监控数据可见延迟**，不是业务请求耗时，亦非上报失败；如需更快告警可见性，可在后续阶段评估降低 `flush_interval`/轮询频率的 CPU/网络权衡，本阶段不扩大改动。
- **RSS 与启动**：相对 OFF，Cloud 组空闲 RSS +10.82 MiB、峰值 +13.11 MiB、启动 +1.40 s（相对于本地 OTLP 组仅 +0.68 MiB RSS / +77 ms 启动，差异为公网客户端/配置波动）；32 次窗口内无持续线性增长。
- 首轮修复前压测（`cloud_benchmark_timeout5.json`，保留作问题证据）：5 次批次导出中 1 次客户端判定失败（涉及 35 spans），但该次云端回读仍为 32/32 完整、96/96 Generation、Token 一致，说明请求实际已到达服务端、失败源于客户端等待超时（重试/去重后未丢），但暴露 `BatchSpanProcessor` 收到 FAILURE 后整批永久丢弃的真实风险，见 12.1。

### 11.5 真实百炼模型 + Langfuse Cloud 联合验证（小样本）

脚本 `scripts/benchmark_langfuse_cloud.py` 的 `real_model_joint`（`cloud_benchmark.json`）；模型 `qwen-flash`（Router + 业务同一轻量模型），关闭 Memory，`stream=True`，OFF 与 Cloud 交替，预热 1 对 + 每组 3 次测量（小样本仅用于联合链路冒烟，不作大 N 性能结论）：

| 指标 | OFF（3 次） | Cloud（3 次） | 变化 |
| --- | --- | --- | --- |
| Run 总耗时 P50 / P95 | 882.954 / 1016.651 ms | 883.610 / 1034.148 ms | P50 +0.074% |
| 首响应 P50 / P95 | 694.631 / 831.356 ms | 665.597 / 821.645 ms | P50 -4.18% |
| 单次样本总耗时范围 | 849.970–1016.651 ms | 730.705–1034.148 ms | 无异常长尾 |
| 模型调用 / 工具调用 | 每次 2 / 0 | 每次 2 / 0 | 完全一致 |
| Receipts 总 Token（每次） | 2317–2322 | 2317–2319 | 同量级，受短回答长度影响 |
| 云端根 Trace / 完整树接收率 | — | **3/3（100%）** | 逐条 API 回读 |
| 云端 Generation 接收 | — | **6/6（100%）** | 与本地 receipts 一致 |
| 云端 Token 对账 | — | **3/3 通过**：本地 `6885/68/6953` = 云端 | — |
| 后台上报（成功批次 / 失败 / 丢弃） | — | 2 / 0 / 0（20 spans） | 单次上传 P50 327.598 ms，P95 1124.472 ms；排空滞后 0.958 s |
| 云端可见延迟（客户 done → 首行/整树） | — | P50 20.764 s（P95 21.699），整批全部可见 17.979 s（参考末尾 Run），两次确认稳定 P50 26.406 s | 单条/小样规模 |

结果：真实百炼模型流式回答在 Cloud 模式业务耗时与 OFF 几乎一致，真实 `usage`（含流式 usage chunk）正确进入预算、DB、根 metadata 与 Cloud Generation，Token 完全对账，未发现真实模型特有的 Usage 遗漏或重复。

## 12. 实际发现的问题、根因与修复方案

| # | 问题 | 根因定位 | 修复 | 验证结果 |
| --- | --- | --- | --- | --- |
| 1 | 公网慢连接下 OTLP 批次导出可能超时并整批丢弃（首轮云端压测 1 次批次客户端 FAILURE，涉及 35 spans） | OTel 1.46 OTLP HTTP exporter 的 `timeout` 是单次 `export()` 内部多次重试的总预算；慢隧道会耗尽预算导致返回 `FAILURE`，而 `BatchSpanProcessor` 收到 FAILURE 后直接永久丢弃该批，不会换新连接重试。超时批次即使服务端已接收，客户端仍无法确认 | `LANGFUSE_TIMEOUT` 默认 5s（1–60 可配）；在默认 exporter 外层加 `_RetryingSpanExporter`：最多 8 次尝试、总预算 45s；失败/异常后清空连接 Session/Pool，以下一次尝试使用新连接；仅成功返回 SUCCESS。仅包装默认 OTLP exporter（自定义 `span_exporter` 不包装）；Cloud v4 按 span ID 去重 | 修复后 32 次压测：7 次尝试（5 成功 + 2 失败后重试成功）、5 批次送达、0 批/0 span 丢弃，32/32 根 Trace + 96/96 Generation + 32/32 Token 对账；新增单元测试覆盖重试/耗尽/关闭接口；未影响业务 P50（+2.756%） |
| 2 | 用户取消的 Generation/Agent 被按 ERROR 级别上报；预算超限时已准入在途工具被错误标为 `rejected` | `_level_for` 未将 `cancelled` 归入 WARNING（与根 Trace 级别不一致）；`finish_run(status="budget_exceeded")` 对所有仍未关闭工具统一映射 `rejected`，但其中部分工具已通过预算准入、是被 Run 终止打断（真正被拒工具已由 `tool_rejected` 关闭并移除） | `_level_for` 将 `cancelled` 归为 WARNING；`budget_exceeded` 兜底只把真正属于拒绝路径的保持 `rejected`，其余在途未结束工具收尾为 `cancelled` + `errorType=BudgetExceeded` + `incomplete=true`；`cancelled` 状态不伪造 errorType | 真实云端 `F2`/`CM8`、`CM7`、`F1` 全部通过；新增单元测试 `test_budget_exceeded_interrupted_tool_not_rejected_and_cancel_level` 通过 |
| 3 | 兼容性与层级核对（SDK 版本、Cloud 展示层级、Usage 重复/缺失、Memory 重复 Trace） | 逐项排查未发现需改动问题：SDK 5.3.0 对 Cloud 4.105.0（US 区）完全兼容；v5 SDK 使用 v4 Public API；显式 trace_id/父子 observation ID 被云端准确保留；Memory/Summary 后处理在根结束前挂载；Cloud 服务端会附加 scope/resource metadata | 无需业务改动；仅在校验器中扩充服务端固定 metadata 键白名单（`scope.attributes.public_key`、`scope.version`、`scope.name`、`resourceAttributes.*`）用于隐私键集合断言 | 19/19 层级/Generation 数/Token/时序/终态/Memory 不重复建 Trace 全部通过；无重复或缺失 Generation |
| 4 | 隐私字段泄露核对 | 多层白名单 + 导出过滤 | 未发现泄露，无需改动 | 19/19 场景云端回读 0 泄露、137 obs I/O 全空、metadata 无未知键；见第 10 节 |
| 5 | 实测响应时间与可见延迟关系 | 云端可见延迟主要来自 5s `flush_interval` 批处理 + 公网入库/查询延迟；突发轮询触发 1 次 API 429；后台上报 2 次慢连接重试耗时可达 16.5s | 不改变默认批处理参数（避免扩大范围/增加请求侧成本）；在压测脚本中分离三类计时并写入报告 | 业务请求 P50 +2.756%，不等待后台上报；可见延迟指标已量化（单条 P50 12.6s，突发 63.9s） |

**残留风险与边界（本阶段未处理，需后续阶段/上线门槛关注）**：

1. `_RetryingSpanExporter` 依赖 OTel/Langfuse exporter 的私有结构（`BatchSpanProcessor._exporter`、`OTLPSpanExporter` 的 `_transport/_session`）；已做 try/except 防护（布局变化时跳过包装、回退默认行为并打安全 warning）与单测；后续升级 `langfuse`/`opentelemetry` 版本前需重跑单测与云端压测。
2. 监控服务长时间不可达时，后台重试最长可占用该批 45s 预算，期间 `BatchSpanProcessor` 队列有限并可能按 OTel 语义丢弃最旧批次（业务请求路径不受影响）；本阶段未做数小时断网持续压测。
3. 真实模型联合性能仅 3+3 小样本、仅 `qwen-flash` 关闭 Memory 流式路径；未做生产级大 N 真实模型性能基准。
4. 云端可见延迟在突发队列下较长（P50 63.9s），不满足秒级告警可见性需求；若生产需要更快可见，需后续单独评估 `flush_interval`/批量参数权衡及是否使用 Langfuse 异步评分/告警。
5. 未在生产 2C2G 服务器与真实生产网络隧道上做长时（2–4h+）soak；未修改生产配置、未部署生产、未合并 PR。
6. HTTP 即时响应 usage 快照与最终 DB usage 的既有差异未改动；对账以最终 DB/Receipts/根 Trace 为准。
7. 云端 UI 的视觉渲染未人工截图逐项核对；层级关系、名称、状态、模型、Token 均以云端 API 回读字段为准。

## 13. 结论与 Phase 05.2 建议

**建议：结束 Phase 05.1，进入下一阶段（Phase 05.2）。** 本阶段在 US 区真实 Langfuse Cloud 上完成了 A–F 真实模型与 11 个明确标注的 `controlled_mock` 补充场景验收（19/19 通过），核心验收项（唯一根 Trace、Session 关联、真实执行层级、Handoff/Agent-as-Tool、并行不串线、Generation 完整、Token 对账、TTFT/首响应/总耗时、取消/异常/预算终态、Memory 不重复建 Trace、隐私零泄露）均有云端 API 回读证据；三模式 32 次交替压测证明业务 Run P50 增幅 +2.756% <5% 目标、Token/调用完全一致、云端实际接收率 100%（32/32 Trace、96/96 Generation、0 批丢弃）。同时本轮定位并修复了批量导出超时丢批风险与取消/预算状态层级问题。生产启用仍保持默认关闭（`OBSERVABILITY_ENABLED=false`），不在本阶段开放生产开关。

进入 Phase 05.2 的建议顺序：

1. **RAG 链路内部埋点（下一阶段重点）**：基于本轮已建立的显式 `trace_id`/父 observation ID 体系扩展 `search_knowledge` / `read_document` 内部阶段（查询预处理、百炼 `text-embedding-v4` 延迟、Zilliz Dense/BM25/RRF 分段耗时、候选/返回条数、缓存命中与拒答分类）；严格沿用字段白名单，不传 query、召回文本、文档名/路径或 chunk 内容。文档 ID 如需关联应做单向哈希并评审是否允许。
2. **Worker 文档入库与 ParseX/Embedding 独立追踪**：Worker 跨进程不共享 ContextVar，建议把确定性 trace_id/父 span 关联通过 PostgreSQL 任务表已有的受控元数据传递（新增字段需评审 schema），不引入消息队列；仅记录文档格式枚举、文件大小分桶、页数、chunk 数、阶段状态、异常类型和耗时，不上传文件名、内容或私有 OSS URL。
3. **生产灰度前置门槛（单独评审，不在本阶段执行）**：若后续要在生产开启监控，先在测试环境用接近生产的 2C2G / 512 MiB cgroup、真实公网 Langfuse US 延迟与真实百炼流式响应跑至少 2–4 小时，观察 RSS/cgroup 内存、后台重试/丢弃计数、云端接收率与可见延迟，再决定是否灰度；保持默认 OFF，仅灰度环境显式开启。
4. **批处理与可见性调优**：若业务需要更快监控可见，评估 `flush_interval`（当前 5s）、`flush_at`（当前 64）对后台 CPU、上传次数、慢连接重试与可见延迟的影响；保留 `_RetryingSpanExporter` 并随依赖升级回归测试。
5. **真实模型性能大样本（可选）**：本阶段真实模型联合验证仅 3+3 小样本；如需性能报告级真实模型 P50/P95，可单独设计低成本模型 × 足够 N 的交替实验（注意控制费用）。
6. **辅助观测治理**：在生产开启前确认日志级别不会输出 SDK debug 载荷、告警只基于后台 exporter 健康与业务指标聚合而非用户内容；自动评测、在线评分与业务管理后台仍按规划留待后续阶段，不在本期扩张。

---

### 状态四分类汇总（防止混淆）

- **已实现**：默认关闭配置与 SDK 5.3.0 依赖、手动 Run/Router/Agent/Handoff/Agent-as-Tool/工具/Generation 埋点、TTFT/Run 首响应/时间分层、隐私多层白名单与导出过滤、异步容错与有界关闭、批量上报超时重试包装、取消/预算状态层级修正、本地 OTLP 与真实云端验证脚本、三模式压测脚本、测试与文档。
- **已通过本地验证**：`118 passed, 4 skipped`（观测测试 20 passed）；Ruff/lock/compose config 通过；真实 SDK/ASGI/PostgreSQL 集成树与 Token/Receipt 对账；敏感标记零泄露；不可达容错；OFF/本地 OTLP 32 次对照 P50 +0.752%；Docker 构建与 512 MiB 限额容器冒烟。
- **已通过真实云端验证（US 区）**：19/19 场景（真实模型 8 + controlled_mock 11）云端 API 回读全部通过；唯一根 Trace、Session 多轮关联、真实/模拟层级与并行不串线、Token 四者对账、取消/异常/预算终态、Memory 不重复建 Trace、隐私 0 泄露；固定 Mock 三模式 32 次压测 Cloud 接收 32/32 Trace、96/96 Generation、0 丢弃；真实百炼模型联合 3+3 样本接收 3/3 Trace、6/6 Generation、Token 一致。
- **尚未验证 / 边界**：生产 2C2G 服务器真实部署与长时 soak、生产环境灰度开启、长时间断网/高延迟下的 BSP 队列丢弃行为、大 N 真实模型性能基准、云端 UI 人工视觉核对、非 US 区域；此外本阶段未部署生产、未合并 PR #19。
