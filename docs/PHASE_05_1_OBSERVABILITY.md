# Phase 05.1 — Langfuse 可观测性基础建设与核心链路验证报告

> 范围：仅开发、自动化测试、本地真实 SDK/OTLP 验证、容器兼容与资源限额验证及性能对照；**未部署生产服务器，未修改生产 `.env`，未修改其他分支**。Langfuse Cloud 真实凭据未在本机提供，因此**云端真实接入明确标为尚未验证**，不以本地或模拟结果替代。

## 0. 结论与状态总览

| 维度 | 状态 | 结论摘要 |
| --- | --- | --- |
| 手动旁路埋点与 `observability.py` | 已实现 / 已本地验证 | 默认关闭；复用 Budget、MeteredChatModel、RunHooks；一次业务 Run 一条根 Trace |
| 隐私白名单与导出前过滤 | 已实现 / 已本地验证 | 不发送 input/output 原文；多层白名单 + 唯一敏感标记实测零泄露 |
| 原生 Agents SDK tracing | 未改变 | Router 与业务 Runner 均保持 `tracing_disabled=True`，Dockerfile 保留 `OPENAI_AGENTS_DISABLE_TRACING=1` |
| 自动化测试与静态检查 | 已通过本地验证 | `116 passed, 4 skipped`（跳过项均为既有环境依赖条件）；Ruff、`uv lock --check` 通过 |
| Docker 构建与 512 MiB 容器限额 | 已通过本地验证 | 镜像构建成功；OFF/ON 在 `--cpus=2 --memory=512m` 下运行无 OOM |
| 可控 Mock 性能对照（预热后每组 32 次） | 已通过本地验证 | Run P50 增幅 **+0.752%**（目标 <5%）；模型/工具/Token 完全一致 |
| Langfuse 服务不可达 | 已通过本地验证 | 业务成功率 **100%**，计数/Token 一致；关闭时有限时间内返回 |
| Langfuse Cloud 真实接收与对账 | **尚未验证（缺凭据）** | 缺少 `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`；已提供可复现脚本 |
| 真实模型 + Langfuse Cloud 联合性能 | **尚未验证（缺凭据）** | 本阶段性能主实验按要求使用固定响应排除模型网络波动 |

## 1. 基线与提交信息

- 仓库：`kkaaakk/GrowAgent`，工作目录 `Public Opinion Research V2`（远端同名 GrowAgent）。
- 基线：`origin/main` = `18e2788c747fe3ceb23cdd9a5013e217040daf90`（开始开发前 `git fetch origin` 后确认无新增提交）。
- 开发分支：`codex/phase-05.1-observability`（开始时本地已存在同名空分支，指向同一基线 `18e2788`；未重置或覆盖其他分支，未跟踪的 `.screenshots/` 保持未动）。
- 核心实现提交 SHA：`d4564a1762d5d99ab4dab78806b3f2aba18753e5`。
- PR 最终 HEAD SHA：由于 Git commit SHA 不能自引用，包含本报告的提交后最终 HEAD 会记录在 Draft PR 描述与最终交付说明中。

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

- **平台与 SDK**：Langfuse Cloud + `langfuse==5.3.0`（查阅 PyPI 时最新发布版本）。
  - 兼容核对：SDK 要求 Python `>=3.11,<4.0`（项目 3.11 满足），`pydantic>=2,<3`（项目 `2.14.1`），`httpx>=0.15.4,<1.0`（项目 `0.28.1`）；依赖 OTel SDK/OTLP HTTP exporter 1.46.1、`backoff`、`wrapt` 等。实测与 `openai==3.31.0`、`openai-agents==0.24.0` 共存无冲突，锁定解析通过。
  - 版本接口差异：v5 基于 OpenTelemetry，弃用 v2/v3 的 `client.trace()` / `span()` / `generation()`，也没有旧版 `update_current_trace`；Trace 级 input/output 在 Langfuse v4 中弃用，根 input/output 来自根 observation。文档说明 Python SDK v5 仅走 v4 Public API（服务端最低 v4.59，Langfuse Cloud v4 满足；旧版 ingestion 接口已弃用，SDK 默认走 `/api/public/otel/v1/traces`）。
  - 本模块实际使用的接口：`Langfuse(..., environment=..., tracing_enabled=True, timeout=..., flush_at=64, flush_interval=5.0, sample_rate=1.0, mask=..., mask_otel_spans=..., should_export_span=..., tracer_provider=TracerProvider())`、`create_trace_id(seed=...)`、`start_observation(trace_context={"trace_id": ..., "parent_span_id": ...}, as_type=...)`、`observation.update(...)`、`end()`、`propagate_attributes(session_id=..., trace_name=..., metadata=...)`、`flush()`、`shutdown()`。显式 `trace_id` 为 W3C 32 位十六进制，业务 `run_id` 放白名单 metadata；父 ID 用真实父 observation ID。
  - 独立 `TracerProvider`：避免多个测试客户端或重复初始化往全局 provider 叠加 span processor 导致重复导出/串导出；生产配置仍只初始化一次（控制器锁 + key 复用判断）。
- **为什么手动埋点、不用 OpenInference 或原生 trace 转发**：
  1. 隐私：手动路径只构造固定枚举与数值，从一开始就不把 prompt/input/output/tool args 交给任何 SDK；原生 trace / OpenInference 默认会序列化 prompt、消息与工具参数。
  2. 避免重复计量：模型调用已有 `Budget` Receipts，自动模型 tracing 与手工埋点叠加会产生重复 Generation 或重复 Token 统计。
  3. 语义保真：本项目的 Router 降级、检索守卫重跑、Wiki 文本 withhold/reset、Handoff 控制权转移、受限 Agent-as-Tool 并发都不是通用 OpenAI trace 能精确表达的父子语义。
  4. 运维成本：不加监控容器、不加 Prometheus/Grafana/ELK、不加监控数据库，不改 Agent 编排和模型调用顺序；关闭时不 import Langfuse，接近纯无操作。
- **关闭/降级路径**：`OBSERVABILITY_ENABLED=false`（默认）不构造客户端；开启但缺 key 时只打一条不含密钥值的 warning 并降级；SDK 初始化、span 创建/更新/结束、flush/shutdown 均独立 try/except（只捕获 `Exception`，不吞 `CancelledError`），业务原异常原样传播。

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
| `src/por/observability.py` | 新增 | 客户端单实例生命周期、白名单清洗、`mask` / `mask_otel_spans` / `should_export_span`、RunTelemetry 根/路由/Agent/工具/Generation 管理、TTFT/首响应/保存时间记录、有界异步关闭 |
| `src/por/config.py` | 修改 | `Settings.observability_enabled`（`OBSERVABILITY_ENABLED`，默认 false）、`observability_shutdown_timeout_seconds`（默认 5） |
| `src/por/api.py` | 修改 | lifespan 在线程中执行配置/客户端构建（冷导入约数秒，避免阻塞事件循环），关闭时调用有界异步 shutdown |
| `src/por/budget.py` | 修改 | 可选 observer 与 `model` 参数；准入拒绝/异常类型旁路通知；Receipt 原字段、`status`、计数与 `finish()` 语义保持不变 |
| `src/por/models.py` | 修改 | MeteredChatModel 传模型名；流式遇首个非空白文本增量记录 Model TTFT |
| `src/por/harness.py` | 修改 | RunMemory 增 `telemetry`/`route_error` 字段；Invocation 增 `delegation_tool_call_id`；RunHooks 增加 Agent start/end 与既有 hook 的旁路通知 |
| `src/por/agents.py` | 修改 | Router 降级记录异常类名；摘要 budget.call 传模型名；delegate 传外层 `tool_call_id` 供真实父子映射；`tracing_disabled=True` 未改 |
| `src/por/memory.py` | 修改 | Memory auxiliary 调用传 `memory_model` 名称 |
| `src/por/chat.py` | 修改 | Run 根生命周期收尾（含 budget_exceeded/cancelled/failed 分类）、Router span 与降级结果、SSE 非空白 delta 首响应与 reset 计数、答案就绪/首次保存时间 |
| `deploy/env.example`、`deploy/compose.yaml` | 修改 | 增加默认关闭的 `OBSERVABILITY_*` / `LANGFUSE_*` 配置透传与示例；`LANGFUSE_BASE_URL` 留空时使用 SDK 默认 Cloud 地址；未触碰生产 `.env` |
| `docs/DEVELOPMENT.md`、`README.md` | 修改 | 环境变量、隐私约束与报告入口说明 |
| `tests/test_observability.py` | 新增 | 单元 + PostgreSQL/ASGI 集成测试（离线内存 SpanExporter 捕获经 SDK 处理后的真实导出 span） |
| `scripts/benchmark_observability.py` | 新增 | 固定响应 OFF/ON 交替对照、不可达对照、真实进程 RSS 采样与 OTLP 本地接收器；支持容器内 client 模式 |
| `scripts/verify_langfuse_cloud.py` | 新增 | 凭据齐全后的 Langfuse Cloud 实接验证（A–F 真实模型 + 明确标注的 controlled_mock 补充路径 + API 回读对账）；缺凭据退出码 2，不伪造结果 |
| `experiments/phase05_1_observability/` | 新增 | 脱敏性能与容器实验 JSON 数据 |

## 6. 埋点字段与首响应/Token 口径说明

- **根 Trace**（name=`growagent.run`，`as_type="agent"`，Trace 名 `GrowAgent Run`）metadata：`runId`、`sessionHash`（SHA-256 带域前缀截断 24 位十六进制，同时作为 `session.id`）、`route`、`agent`、`status`（completed/failed/cancelled/budget_exceeded）、`durationMs`、`answerReadyMs`、`savedMs`、`firstResponseMs`、`firstResponseKind`、`stream`、`resets`、`modelCalls`、`toolCalls`、`searchCalls`、`inputTokens`、`outputTokens`、`totalTokens`、`unknownModelUsage`、安全 `errorType`。不设置根 `input/output`，故 Trace 详情中的输入输出为空。
- **Router**（name=`router`，span）：`component="router"`、`model`、`route`（降级时记录最终 fallback `manager`）、`degraded`、`latencyMs`、`status`（ok/degraded/failed）与 `errorType`；子 Generation 记录实际 router 模型和 Token。
- **Agent / Handoff**：
  - `agent.<name>`（`as_type="agent"`）：`agent`、`status`（completed/handoff/cancelled/budget_exceeded/failed）、`latencyMs`、`incomplete`（异常未正常收 Hook 时）。
  - `handoff.<from>-><to>`：`fromAgent`、`toAgent`、`status`、`latencyMs`。
- **Generation**（name=`llm.<component>`，`as_type="generation"`）：`model` 字段与 metadata `model`、`component`、`latencyMs`、`status`（ok/error/cancelled/unknown）、`errorType`（仅异常类名）、`ttftMs`（仅流式收到首个非空白文本增量时设置）、`unknownUsage`，以及存在的 `usage_details.input_tokens/output_tokens/total_tokens`。不发送 `cost_details`，不使用 Langfuse 默认价格做百炼成本判断或报告。每个 Budget model receipt 最多对应一条 Generation（以 receipt 对象标识去重并弹出句柄，正常 1:1）。
- **工具**（name=`tool.<toolName>`，`as_type="tool"`）：`toolName`、`agent`、`callId`（符合安全字符集的 ID 原样发送，异常格式仅哈希化）、`status`（ok/failed/rejected/cancelled）、`latencyMs`、`errorType`（固定 `ToolError` 或 `BudgetExceeded`）、`incomplete`；绝不传参数或结果。
- **首响应与总耗时口径**：
  - Model TTFT：从该 Budget 模型调用准入后 `model_started` 到流式模型适配器收到首个非空白 `response.output_text.delta`。非流式模型没有 TTFT，保持未设置（不伪造）。
  - Run 首响应：从 `RunMemory` 建立（业务 Run 创建处）到服务端向 SSE 队列发出的首个非空白回答 `delta`（排除 `start`、`agent`、`tool`、`reset`、心跳、空增量和 withhold 内容），记 `firstResponseKind=stream_delta`；若仅兜底重发最终文本才首次出现，记 `final_delta_fallback`。
  - 临时输出与最终答案区分：模型前导文本若已先行发给客户端、随后触发 `reset`，首次发送时间已客观发生，因此 `firstResponseMs` 不抹掉，同时增加 `resets` 计数与 `answerReadyMs`（经 sanitize/reconcile 后的最终答案就绪时间）和 `savedMs`（首次 `completed` 事务提交时间）。非流式响应只有在完整答案就绪后才能发给客户端，故记录 `firstResponseKind=non_stream_answer`，其值等于 `answerReadyMs`。
- **Token 对账注意（既有行为，未改变）**：Memory 开启时，立即返回给客户端的 `result["usage"]` 引用首次保存前 usage 快照（如 router+业务共 24 tokens），而 Memory auxiliary 调用完成后 DB `growth_runs.usage` 与 `turn.usage` 更新为完整执行总量（示例测试为 36 tokens）。因此**根 Trace 根指标对账应以最终 DB usage 和全部 `kind=="model"` 的 receipts 为准**，Memory 自身额外 1 条 auxiliary Generation 对应其 `component="memory"` receipt；`modelCalls` 仍为业务预算 `model_calls`（Memory auxiliary 沿用原语义不计入该计数）。

## 7. 实际 Trace 层级示例

以下层级来自本地真实 `openai-agents==0.24.0` + ASGI 集成测试导出的 Observation 树（已断言每个非根 `parent.span_id` 都在同一 trace 的 observation ID 集合内，且 root 数量为 1）。展示结构缩进，非伪造业务执行关系。

### 7.1 Handoff（learning 转交 manager）

```text
growagent.run [agent, root]                    # route=learning, agent=manager, status=completed
├─ router [span]
│  └─ llm.router [generation, model=qwen-flash, status=ok]
├─ agent.learning [agent, status=handoff]      # on_handoff 显式关闭，不虚构 on_agent_end
│  ├─ llm.learning [generation, model=qwen-plus, status=ok]
│  └─ handoff.learning->manager [span, fromAgent=learning, toAgent=manager]
└─ agent.manager [agent, status=completed]     # 接管后根下后续 Agent，非 learning 的子调用
   └─ llm.manager [generation, model=qwen-plus, status=ok]
```

说明：该用例共 3 条 Generation（`llm.router`、`llm.learning`、`llm.manager` 各 1 条）与 `modelCalls=3`，工具预算调用为 0（Handoff 走 SDK handoff 分支，不走业务工具预算）。`agent.manager` 与 `agent.learning` 同为根的直接子节点；Handoff 转交关系由 `handoff.learning->manager` 的 `fromAgent`/`toAgent` 字段与源/目标时间顺序表达。

### 7.2 Agent-as-Tool 并行委派 + 子 Agent 内工具调用（真实执行关系）

并行委派用例（Manager 同轮发起 `ask_learning` 与 `ask_career`）：

```text
growagent.run [agent, root]                    # route=manager, agent=manager, modelCalls=5, toolCalls=2
├─ router [span]
│  └─ llm.router [generation]
└─ agent.manager [agent]
   ├─ llm.manager [generation, turn=初始委派]
   ├─ tool.ask_learning [tool, agent=manager, callId=call_ask_learning_*]
   │  └─ agent.learning [agent]
   │     └─ llm.learning [generation]
   ├─ tool.ask_career [tool, agent=manager, callId=call_ask_career_*]
   │  └─ agent.career [agent]
   │     └─ llm.career [generation]
   └─ llm.manager [generation, turn=整合结果]
```

子 Agent 内再调用工具用例（单委派确定性序列，5 次模型调用、2 次工具预算调用、5 条 Generation）：

```text
agent.manager
└─ tool.ask_learning
   └─ agent.learning
      ├─ llm.learning [第一次：请求工具]
      ├─ tool.list_files [tool, parent = agent.learning]
      └─ llm.learning [第二次：子任务结论]
```

预算拒绝模型调用时不创建未发生调用的 Generation（如 `POR_MAX_MODEL_CALLS=1` 时 Router 已用掉 1 次预算，业务模型准入即拒绝：`llm.router` 存在、`llm.learning` 为 0 条，根状态 `budget_exceeded`）；工具准入拒绝则把已开始的工具 span 收尾为 `rejected`。

## 8. 自动化测试结果

执行环境：Python 3.11.9、临时 PostgreSQL 17 容器（Docker 本机测试，测试结束删除临时库）、项目 `.venv` 安装 `langfuse==5.3.0`。

```bash
ruff check src tests scripts
uv lock --check
POR_TEST_DATABASE_URL="postgresql+psycopg://postgres:<password>@127.0.0.1:55432/postgres" \
  python -m pytest -q
```

结果：

- Ruff：**All checks passed!**
- `uv lock --check`：通过（`Resolved 214 packages`）。
- `pytest`：**116 passed, 4 skipped**（总耗时约 85 s）。
  - 4 个跳过均为既有环境依赖条件，非本阶段跳过：
    1. `tests/test_rag_baseline.py:21`：`.venv-rag` 本地实验依赖未安装；
    2. `tests/test_rag_components.py:31`：`.venv-rag` 组件实验依赖未安装；
    3. `tests/test_rag_pipeline.py:58`：需要 `POR_TEST_RAG=1`、Milvus 与 BGE-M3；
    4. `tests/test_workspace.py:87`：Windows 当前环境符号链接不可用。
- `tests/test_observability.py` 单独：**18 passed**（其中含真实 SDK/ASGI/PostgreSQL 集成用例）。测试全部使用虚拟 `pk-...`/`sk-...` 或虚构标记，不写真实密钥；内存 SpanExporter 捕获的是经过 Langfuse SDK mask、processor 和 OTel span exporter 管道之后的真实 span 载荷（仅替换了最底层 HTTP 传输终点）。

测试覆盖对照：

| 要求项 | 覆盖测试 / 方式 |
| --- | --- |
| 监控关闭、凭据缺失 | `test_disabled_and_missing_credentials_are_safe`（默认 false 不启 client；开启缺 key 启动 API health 200 并安全告警降级）及全量既有测试默认 OFF |
| 正常对话、非流式、流式 | `test_integration_non_stream_and_stream_traces`（两者 local usage 与根 Token/Generation 对账，流式含 TTFT） |
| Router 路由与降级 | 上两项 + `test_integration_router_fallback_and_multiturn_session`（Router 503 降级 manager，`degraded=True`，Route 子 Generation error，Run 仍 200） |
| Handoff | `test_integration_handoff_and_parallel_agent_as_tool` |
| Agent-as-Tool（含嵌套工具） | 并行委派测试 + `test_integration_agent_as_tool_nested_tool_and_same_tool_parallel` |
| 并发工具（含同名工具） | 同名 `list_files` 两个并发调用 ID 区分；manager 并行 `ask_learning`/`ask_career`；单元 `test_parallel_agents_tools_and_concurrent_run_isolation` |
| 多 Run 并发隔离 | `test_parallel_agents_tools_and_concurrent_run_isolation`（4 Run 并发 × 各 2 嵌套 Agent 并发，4 个不同 trace_id，跨 trace 无交叉父子） |
| 模型调用异常 | `test_integration_tool_failure_and_user_cancel_and_provider_failure`（provider 503 → Run failed、Generation error/unknownUsage）+ 单元 `RuntimeError` |
| 工具调用异常 / 未正常结束 / 预算拒绝 | 工具返回 `{"error":...}` → `status=failed`、`ToolError`；单元测试预算拒绝 `rejected` + 未结束工具在 Run 失败时兜底 `failed, incomplete=True` |
| Usage 缺失 | `test_streaming_ttft_usage_missing_errors_and_cancel`（usage 空时不带 `usage_details`，`unknownUsage=True`；根 `unknownModelUsage` 精确匹配） |
| 预算超限 | `test_integration_budget_exceeded_and_privacy_markers`（HTTP 429、根 `budget_exceeded`、无虚构被拒模型 Generation） |
| 用户取消 | ASGI 流式 `http.disconnect` → DB `cancelled`、根/Generation/Agent `cancelled`、取消中的模型 `unknownUsage=True`，`CancelledError` 不被吞 |
| Langfuse 不可达 | 单元真实 OTLP client 指向本地关闭端口（`127.0.0.1:9`）；`test_integration_langfuse_unreachable_business_continues` 完整 `/chat` 200 且 Token 正常 |
| 上报过程异常 | 单元将 `start_observation` 抛错时业务/Budget 不变；集成 `test_integration_reporting_failure_keeps_business_result` 根成功、后续节点抛错业务仍 200 |
| 敏感数据泄露 | 单元白名单/mask/export patch 断言 + 集成 sentinel 标记测试（用户消息、模型回答、Memory profile/progress、Memory 异常消息、原始 session、Bearer token）全部未进入导出属性 |
| 应用关闭 | `test_shutdown_is_bounded_and_flushes_remaining_spans`（正常 shutdown 后未 flush 队列落 exporter；SlowClient 在 timeout 后约 0.05s 返回）+ 全部 TestClient 生命周期退出 |

## 9. Langfuse Cloud 真实验证结果

**状态：尚未验证（本机没有 Langfuse 凭据）。** 环境检查仅发现 `DASHSCOPE_API_KEY`（变量名检查，未打印值），没有 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`。未在源码、测试、报告、`.env` 或 Git 提交中写入任何真实 Langfuse 凭据，也未伪造 Langfuse 后台接收结果。

运行检查脚本结果：

```bash
python scripts/verify_langfuse_cloud.py --check-env-only
# 退出码 2：
# {
#   "status": "not_run_missing_credentials_or_env",
#   "missing_env": ["LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "POR_DATABASE_URL"],
#   "note": "Set these variables locally; do not commit them."
# }
```

需要用户在本地（非生产）补充的环境变量：

- `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`：专用测试项目密钥。
- `LANGFUSE_BASE_URL`：与项目区域一致（EU `https://cloud.langfuse.com`、US `https://us.cloud.langfuse.com` 等；留空走 SDK 默认 EU 地址）。
- `LANGFUSE_TRACING_ENVIRONMENT`：建议 `phase05-1-verify` 或 `development`（Langfuse 环境名要求小写字母数字及 `-`/`_`）。
- 测试运行另需：`POR_DATABASE_URL`（指向一次性本地/测试 PostgreSQL，脚本不清理业务数据但只写自身 session/run）、`DASHSCOPE_API_KEY`。

补齐后，在仓库根目录新建 `.env.langfuse-verify`（文件名匹配 `.gitignore` 中的 `.env.*`，不会被 Git 跟踪），写入上面 5 个键值（`DASHSCOPE_API_KEY` 若已在当前 shell 环境中也可不写进文件），然后在 Git Bash 中手动加载后运行（应用与 SDK 都不会自动读取 `.env` 文件）：

```bash
set -a
source ./.env.langfuse-verify
set +a
python scripts/verify_langfuse_cloud.py --output .tmp/phase05_1_cloud_verify.json
```

脚本设计的核验逻辑（运行后才算真实验证）：

- 场景 A（学习）、B（职业）、C（综合，由真实模型自主决策路由/委派）、D（调用 `list_files` 的工作区问答）、E（同 session 多轮，共 4 轮真实对话中验证 session 关联）、F（预算超限 429）使用真实模型与真实 Langfuse Cloud；不输入真实简历或个人资料，并在首条测试消息放唯一合成 sentinel 用于泄露检查。
- 模型自主决策若没走 Handoff 或 Agent-as-Tool，脚本额外运行 3 组 **明确标记 `execution_mode="controlled_mock"`** 的确定性模型响应（Handoff、并行 Agent-as-Tool、同名工具并发），但观测数据**真实发往 Langfuse Cloud**，在结果中与 `execution_mode="real_model"` 分开统计。
- 通过 SDK 的 `api.observations.get_many(trace_id=..., fields="core,basic,io,metadata,model,usage,metrics,trace_context", limit=1000)` 回读真实云端数据，验证：根节点唯一、所有非根父 ID 在同一 Trace 内、Generation 数等于本地 `kind=model` Receipt 数、input/output/total Token 与 receipts 总和一致、无 usage 的 Generation 数等于 `unknown_model_usage`、`input`/`output` 字段均为空、sentinel/原始 session/key 不出现在云端返回 JSON 中。
- 本地本地 Harness 父子结构对照已经验证；云端回读受凭据缺失阻塞，以上 A–F 的真实云端状态全部记为**未验证**，本地 `116 passed` 只代表本地验证通过。

## 10. 隐私泄露测试结果

**状态：已通过本地验证（导出载荷级）；真实云端回读隐私尚未验证。**

防护分层：

1. **产生侧白名单**：所有 metadata 经 `_clean_metadata` 字段白名单与值类型/格式校验（仅允许枚举、整数计数/耗时、UUID、十六进制 session hash、限定字符集模型/工具名、异常类名正则、固定布尔项）；所有 `update()` 从不传 `input` 或 `output`。
2. **SDK `mask` 回调**：metadata dict 再经白名单清洗；任何非 dict（包括意外传入的字符串 input/output）一律替换为 `"[redacted]"`；dict 内未知字段（如测试注入的 `messages`）被清空。
3. **导出阶段 `should_export_span`**：只放行 instrumentation scope 为 `langfuse-sdk` 的 span，第三方 OTel 自动插桩（HTTP、GenAI 等）即使被其他库启用也不会从本客户端导出。
4. **导出阶段 `mask_otel_spans`**：删除白名单之外的任何 OTel 属性（包括 `input`、`output`、`gen_ai.*`、HTTP header/URL 等），并对 `langfuse.observation.metadata.*` / `langfuse.trace.metadata.*` 的值做 JSON 解码 + 二次白名单校验，不合格即删除；不依赖 `capture_input=False` 这种单一开关。
5. **异常与日志**：只传 `type(exc).__name__`（且经类名正则）和固定 `status_message`；从不传异常文本或堆栈，也不调用 `record_exception`，不会产生包含异常消息的 OTel exception events；本模块 warning 只记录固定操作名与异常类型。客户端 `debug=False`，不打开全 span 调试打印。
6. **OTLP 认证头隔离**：SDK 的 Basic Authorization 只用于发往 Langfuse 服务端的 exporter HTTP header，不在 span attributes/metadata 中，报告与测试日志不打印 key。

测试方法：

- 在真实 Langfuse client（`mask`、`mask_otel_spans`、`should_export_span` 全部启用）上使用 `InMemorySpanExporter` 作为最终传输终点，读取**经过导出转换管道之后**的 span attribute 字典。
- 注入含唯一 marker 的模拟业务数据：用户原文、模型最终答案、Memory profile/progress、Memory 抛出的异常 message、工具参数与工具返回内容、原始 session UUID、Bearer token；另在单元测试直接给 `_mask_data` 与 `_mask_otel_spans` 塞入 `input/output/gen_ai.prompt/authorization header/未知 metadata`。
- 结果：**所有 marker 均未出现在任何导出 span 的 key 或 value 中**；所有导出 span 均不存在 `langfuse.observation.input` / `output` 属性；`session.id` 等于 `opaque_session` 哈希且不等于原始 UUID；用户身份（如 `alice`）与 Authorization Token 均未出现；元数据键集合为白名单子集。
- 结论边界：本地证明了“进入 SDK 导出器的最终 span 载荷无业务原文”；Langfuse Cloud 接收后的实际存储内容需第 9 节脚本在凭据齐全后回读确认（脚本已实现 `input/output is None` 与 marker 搜索）。

## 11. 性能对照实验

### 11.1 主对照：可控固定模型工作负载（每组预热后 32 次，交替执行）

实验设计（脚本 `scripts/benchmark_observability.py`，完整样本与配置保存在 `experiments/phase05_1_observability/benchmark.json`）：

- 两个独立长驻 uvicorn 服务进程：OFF 与 ON（独立进程隔离 Langfuse 常驻内存，测真实解释器 PID 的 Working Set，Windows 上避开 `.venv` 启动器外壳 PID）。请求按 OFF→ON、ON→OFF 交替（两类起始顺序均衡），每组先各自预热 5 次。
- 工作负载（`stream=True`，每 Run 新建 session，历史/summary/Memory/Wiki 自动写/联网检索/RAG 关闭）：
  1. Router 非流式返回固定 `{"route":"learning"}`；
  2. Learning 流式返回固定 `list_files` 工具调用；
  3. 工具执行后 Learning 流式返回固定 `"fixed answer"`。
  每次模型调用固定 sleep **20 ms**（共 3 次模型调用）以模拟稳定的非零服务响应，避免纯内存零延迟把微秒差异放大为失真的百分比；所有响应 Token 固定为每轮 input 10 / output 2 / total 12，因此每 Run 期望 `model_calls=3`、`tool_calls=1`、`total_tokens=36`、`unknown_model_usage=0`。
- ON 组 Langfuse 指向本地真实 HTTP OTLP 接收器（返回合法 `ExportTraceServiceResponse` protobuf 200），测量真实 OTLP 序列化、gzip、后台批量导出与 HTTP 传输开销，而非只写内存 exporter；实验期间接收器收到多次批次请求（本机回环，不含公网 RTT）。
- 延迟定义：客户端从发起 `POST /chat` 到收到首个非空白 `event: delta`（首响应）和流结束（Run 总耗时）。启动时间为 `Popen` 到 `GET /health` 200。内存为解释器 Working Set（MiB）；运行峰值在测量循环中以约 20 ms 间隔采样 RSS 最大值（另记录进程生命周期 `PeakWorkingSetSize` 供交叉检查）。
- 运行平台：Windows 11 主机、Python 3.11.9、Langfuse 5.3.0（**不是 2C2G 生产机，也不含公网模型延迟**）；容器限额另见 11.3。

| 指标 | A：Observability OFF | B：Observability ON（本地 OTLP 可达） | 变化 |
| --- | --- | --- | --- |
| 启动时间（spawn → `/health` 200） | 3988.852 ms | 6973.917 ms | **+2985.065 ms（+74.84%）** |
| 预热后空闲常驻 RSS | 156.24 MiB | 181.16 MiB | **+24.92 MiB（+15.95%）** |
| 测量期 RSS 峰值 | 159.75 MiB | 185.62 MiB | **+25.87 MiB（+16.19%）** |
| 结束时 RSS（对照空闲，看是否持续上涨） | 159.74 MiB（较自身空闲 +3.50 MiB） | 185.62 MiB（较自身空闲 +4.46 MiB） | 仅小幅缓存增量，未见持续单调增长（32 次窗口内） |
| **Run 总耗时 P50** | **177.008 ms** | **178.339 ms** | **+0.752%（达到 <5% 目标）** |
| **Run 总耗时 P95** | 195.628 ms | 194.765 ms | -0.441% |
| Run 首响应 P50 | 159.413 ms | 157.794 ms | -1.016% |
| Run 首响应 P95 | 178.178 ms | 176.725 ms | -0.815% |
| 模型调用次数 | 每次均为 3 | 每次均为 3 | 完全一致 |
| 工具调用 / 搜索次数 | 每次 1 / 0 | 每次 1 / 0 | 完全一致 |
| Token（input/output/total） | 每次 30 / 6 / 36 | 每次 30 / 6 / 36 | 完全一致 |
| 未确认 Usage 调用数 | 每次均为 0 | 每次均为 0 | 完全一致 |

**监控不可达组**（同一工作负载，Langfuse 指向未监听端口，`LANGFUSE_TIMEOUT=1`，额外 16 次请求）：

| 指标 | C：ON 但 Langfuse 不可达 | 相对 OFF |
| --- | --- | --- |
| 业务 HTTP 成功率 / 断言一致性 | **100%**（16/16 通过完整流式与计数断言） | 无业务失败，后台 exporter 打超时日志并丢弃失败批次 |
| Run 总耗时 P50 / P95 | 179.478 ms / 196.046 ms | P50 **+1.395%**，P95 **+0.214%** |
| 首响应 P50 / P95 | 161.248 ms / 175.839 ms | P50 +1.151%，P95 -1.313% |
| 模型/工具/Token/未知 Usage | 3 / 1 / 36 / 0（每次一致） | 与 OFF 完全一致 |

**性能目标判定与原因分析**：

- 达标项：可控负载 Run P50 增幅 **+0.752% < 5%**；不增加业务模型调用次数；模型/工具/Token 计量 100% 一致；不可达时业务正常且延迟增幅很小；未出现无界内存增长；容器内存远低于 512 MiB 上限（见 11.3）。
- 未达到“零额外开销”的项：**启动时间增加约 2.99 s、空闲 RSS 增加约 24.9 MiB**。实测单独 `Langfuse(...)` 首次冷初始化（含惰性 import OTel/Langfuse 与客户端/后台资源构建）耗时约 **2.33 s**。原因明确：开启监控后启动期一次性导入 OpenTelemetry SDK、OTLP protobuf HTTP exporter、Langfuse SDK 与 Fernet/序列化依赖并初始化 TracerProvider、BatchSpanProcessor、后台线程与 HTTP client。该工作放在 `asyncio.to_thread` 执行，不阻塞 FastAPI 事件循环，但 uvicorn 仍等 lifespan 完成后才就绪；容器 healthcheck `start_period=30s` 足以覆盖。监控关闭时不发生这段导入和初始化。未伪造口径，也未用修改统计方式掩盖该差异。

### 11.2 性能复现命令

```bash
# 使用一次性本地 PostgreSQL，不影响任何生产库
docker run -d --name grow-obs-perf-pg -e POSTGRES_PASSWORD=localbenchpass \
  -p 127.0.0.1:55432:5432 postgres:17-alpine

python scripts/benchmark_observability.py \
  --database-url "postgresql+psycopg://postgres:localbenchpass@127.0.0.1:55432/postgres" \
  --iterations 32 --warmup 5 --unreachable-iterations 16 \
  --output experiments/phase05_1_observability/benchmark.json

docker rm -f grow-obs-perf-pg
```

### 11.3 Docker 构建、镜像体积与 2C / 512 MiB 限额实跑

- `docker build -f deploy/Dockerfile -t growagent:phase05.1-test .`：**构建成功**，`uv sync --locked --no-default-groups --group cloud` 正常安装锁定版本（含 langfuse 5.3.0）。
- Compose 校验：以全 dummy 环境变量执行 `docker compose -f deploy/compose.yaml config --quiet` **通过**（API 默认 `OBSERVABILITY_ENABLED=false`，Worker 不配置 Langfuse 环境也不产生观测逻辑）。
- 镜像大小对比（本机已有 `18e2788` 基线镜像标签对照，Docker image inspect 未压缩层总字节）：

| 镜像 | 大小（bytes） | 大小（MiB） | 变化 |
| --- | --- | --- | --- |
| 基线 `growagent:18e2788...` | 600,142,207 | 572.34 MiB | — |
| 本阶段 `growagent:phase05.1-test` | 613,074,557 | 584.67 MiB | **+12,932,350 bytes（+12.33 MiB，+2.15%）** |

- 容器限额实跑（`--cpus=2 --memory=512m --memory-swap=512m`，Linux 容器，独立 client 容器在同一 Docker 网络发压，使用与主实验相同工作负载，各预热 3 次 + 12 次测量；数据存于 `container_smoke.json`）：

| 指标 | OFF 容器 | ON 容器（上报本机 OTLP 接收器） |
| --- | --- | --- |
| `docker stats` 内存占用 / 占 512 MiB 比例 | 135.9 MiB / 26.55% | 155.9 MiB / 30.45% |
| `OOMKilled` / 运行状态 | false / true | false / true |
| 模型 / 工具 / Token | 每次 3 / 1 / 36 | 每次 3 / 1 / 36 |
| 12 次小样本 Run P50 / P95 | 182.290 ms / 190.029 ms | 186.580 ms / 258.808 ms |

> 容器 12 次小样本 P95 出现较大波动（OFF/ON 均非长压测，且宿主同时运行 Docker Desktop 与多个后台服务），因此容器组仅用于**限额与功能冒烟结论**（不 OOM、计数一致），主 P50/P95 结论采用 11.1 的 32 次交替对照。`docker stats` 的 cgroup 内存包含文件缓存，与 Python 进程匿名 RSS 不是同一口径，表中分开列示，不做简单相加。未在生产 2C2G 服务器上测试，因此**生产整机可用内存余量尚未验证**。

## 12. 当前存在的问题及尚未验证的内容

1. **Langfuse Cloud 实收、鉴权/区域、后台 Trace 展示与云端 API 回读未验证**：缺 `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`。代码使用官方 v5 文档接口并做了本地真实导出管道测试，但不能据此宣称云端已收到数据。
2. **真实百炼模型 + Langfuse Cloud 的联合链路未验证**：本地集成/性能测试均使用可控 Mock 模型响应，验证了真实 SDK Agent 编排、真实工具、真实 HTTP/DB 与真实 OTel 导出；没有验证真实百炼流式 usage chunk 到达节奏与真实公网 Langfuse 批处理延迟的组合表现（百炼兼容 OpenAI Chat Completions 接口与当前 `usage` 提取路径未改，但联合运行仍待实测）。
3. **冷启动成本与常驻内存增加**：开启监控冷启动约 +3 s，空闲 RSS 约 +25 MiB；启动在 worker 线程完成但阻塞 lifespan 完成（即延迟 HTTP 就绪约 3 s）。尚未做后台异步初始化（需处理首批 Run 在 client 未就绪时的缓冲/丢弃策略）。
4. **内存稳定性窗口较短**：仅观察预热后 32 次对照与容器 12 次冒烟，未见持续线性增长，但未做数小时高并发 soak，也未在 2C2G 宿主机 cgroup 环境跑满 24 小时。
5. **首响应指标边界**：`firstResponseMs` 是服务端首次发出非空白回答文本增量的时间；若业务出现先输出后 `reset` 的临时前导文本，该时间反映真实先行发送，需结合 `resets` 和 `answerReadyMs` 解读最终有效答案延迟。Run 计时起点为 `RunMemory` 创建（在 `Store.claim` 内插入 Run 行之后），不含最前面的会话鉴权与 advisory lock 等待；`durationMs` 是从该起点到完整 `execute` 结束的完整执行耗时。
6. **Token 口径差异（继承现有代码）**：开启 Memory 时，HTTP 即时响应的 `usage.total_tokens` 是首次保存前快照，DB 最终 `usage` 与根 Trace `totalTokens` 包含 Memory auxiliary Token。对账脚本和报告已按 receipts/DB 处理；后续若产品希望 API 返回完整总 Token，应单独评审业务契约，不在可观测性阶段偷改。
7. **费用字段**：模块不发送 `cost_details`，不采用 Langfuse 默认模型单价做百炼费用结论。Langfuse Cloud 后台若自动匹配同名模型价格，其展示费用未经本项目价格表核验，本阶段不作费用依据。
8. **既有业务队列不在本阶段改造**：`RunMemory.events` 是既有无界 `asyncio.Queue`，因工具/流式状态产生速率通常受限且客户端消费阻塞由现有机制处理；本阶段未新增自有队列，OTel BatchSpanProcessor 使用 SDK/OTel 有界批处理与后台线程，并设置 `flush_at=64`、`flush_interval=5s`。未在生产网络高延迟/高限流下压测 exporter 队列丢弃行为（不可达本地测试表现为后台丢弃且业务正常）。
9. **生产与 CI 边界**：未部署生产，未改生产 `.env`，生产 PostgreSQL/Worker/Nginx 下无影响未做实机复验（生产默认 `OBSERVABILITY_ENABLED=false`，且 Worker 不初始化观测）。本地全量测试通过；远端 GitHub Actions `postgres-tests` 已在 PR #19 的代码提交 `bbe67b7` 上通过（run `52052737474`）。

## 13. Phase 05.2 建议

1. **优先补齐云端实接验收**：使用非生产 Langfuse 项目、独立 IP/区域确认后的 `LANGFUSE_BASE_URL` 与短期 key，在本地或隔离测试容器运行 `scripts/verify_langfuse_cloud.py`；核对 A–F 真实模型与 controlled_mock 补充路径的标签、后台 Trace 树展示、Generation `time_to_first_token` 与本地 Token 对账；确认云端项目模型价格设置与“不按默认价格算百炼费用”的约定一致。
2. **生产启用前的小规模灰度与限额验证**：先在测试环境用接近生产 API 的 512 MiB / 0.5–2 CPU cgroup、真实公网 Langfuse 延迟与真实百炼流式响应跑至少 2–4 小时，比较根 Run Token、Receipts 与 DB usage 差异为 0（排除 Memory auxiliary 快照口径差异后），观察 RSS/cgroup memory.current 平稳性，再决定是否在生产灰度开启（生产默认仍保持 OFF）。
3. **RAG 链路内部埋点（下一阶段重点）**：基于本轮已建立的显式 `trace_id`/父 observation ID 体系扩展 `search_knowledge` / `read_document` 内部阶段（查询预处理、百炼 `text-embedding-v4` 延迟、Zilliz Dense/BM25/RRF 分段耗时、候选/返回条数、缓存命中与拒答分类）；严格沿用字段白名单，不传 query、召回文本、文档名/路径或 chunk 内容。文档 ID 如需关联应做单向哈希并评审是否允许。
4. **Worker 文档入库与 ParseX/Embedding 独立追踪**：Worker 跨进程不共享 ContextVar，建议把确定性 trace_id/父 span 关联通过 PostgreSQL 任务表已有的受控元数据传递（新增字段需评审 schema），不引入消息队列；仅记录文档格式枚举、文件大小分桶、页数、chunk 数、阶段状态、异常类型和耗时，不上传文件名、内容或私有 OSS URL。
5. **冷启动与批处理调优**：若冷启动 +3 s 影响发布节奏，可评估进程启动后异步预热但暂存启用状态（确保 client 就绪前的 Run 要么在有限 buffer 内补挂、要么明确标记不采集，绝不无限缓存），或保持同步就绪但提前并行 import；结合公网 OTLP 批大小测试 `flush_at`/`flush_interval` 对后台 CPU 峰值和丢失窗口的影响。
6. **辅助观测治理**：在生产开启前确认日志级别不会输出 SDK debug 载荷、告警只基于后台 exporter 健康与业务指标聚合而非用户内容；自动评测、在线评分与业务管理后台仍按规划留待后续阶段，不在本期扩张。

---

### 状态四分类汇总（防止混淆）

- **已实现**：默认关闭配置与 SDK 5.3.0 依赖、手动 Run/Router/Agent/Handoff/Agent-as-Tool/工具/Generation 埋点、TTFT/Run 首响应/时间分层、隐私多层白名单与导出过滤、异步容错与有界关闭、本地 OTLP 回读对账、性能与云端验证脚本、测试与文档。
- **已通过本地验证**：`116 passed, 4 skipped`；Ruff/lock/compose config 通过；真实 SDK/ASGI/PostgreSQL 集成树与 Token/Receipt 对账；敏感标记零泄露；不可达容错；OFF/ON 32 次对照 P50 +0.752%；Docker 构建与 512 MiB 限额容器冒烟。
- **已通过真实云端验证**：**无（本阶段 0 项）**。本阶段真实网络验证仅覆盖本地真实 SDK 到本机 HTTP OTLP 接收器的导出协议与“关闭端口”不可达路径，**不等于 Langfuse Cloud 接收验证**。
- **尚未验证**：Langfuse Cloud 真实接收与后台展示、云端 API 回读对账与云端隐私复核、真实模型 + 真实云端联合场景、生产 2C2G 服务器上的长期内存/性能与生产部署。远端 GitHub Actions CI 已在代码提交 `bbe67b7` 通过。
