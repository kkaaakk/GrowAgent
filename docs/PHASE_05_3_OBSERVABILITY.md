# Phase 05.3 — Langfuse 生产适配、性能优化与发布收尾

> 范围：在 Phase 05.2 基础上修复真实云端暴露的生产上报/隔离问题，优化 Worker 子进程可观测性初始化，完成故障注入、真实 Langfuse API 回读、三组性能对照、正式 Compose 容器验证、PR #20 合并与离线发布包。**不新增业务功能、不扩大观测范围、不修改生产服务器/生产数据库/生产 `.env`。**

## 0. 完成情况汇总

| 项目 | 状态 | 摘要 |
| --- | --- | --- |
| P0 Langfuse Cloud 上报挂起根因与修复 | 已完成 | 受控对照实验未能复现“默认头导致挂起”：7 种请求头组合各 3 次全部 HTTP 200 且延迟同量级（约 1.7–2.0 s）；实际根因是 OTel 1.46 以 `timeout` 作为多次重试总预算，旧实现再在导出线程外层做 8 次/45 s 私有重试与连接池清理，超时后既丢批又可能长期占用导出线程。已移除私有包装，生产直接使用 Langfuse SDK 官方公开配置与有界队列/超时；真实云端默认路径 10 条对话 Trace + 3 个 Worker Trace 回读通过 |
| P0 监控与业务故障隔离 | 已完成 | 导出仅在 SDK 后台线程执行；有界队列（默认 2048，满时丢弃）、`LANGFUSE_TIMEOUT` 单批含重试总预算、失败日志 30 秒限频、`flush`/`shutdown` 守护线程有限等待；本地 10 类故障注入业务成功率 100%，Worker 入库/重试均 ready |
| P1 Worker 初始化优化 | 已完成 | 监督进程 `serve` 持有唯一常驻客户端，任务子进程不再导入 Langfuse，仅以白名单 JSONL 事件上报阶段元数据；子进程保持隔离退出。真实三组对照与初始化拆解见第 4–5 节；子进程额外总耗时由 Phase 05.2 的约 +2.6 s 降至 +0.25 s（TXT；五类最大 +0.30 s，<500 ms 目标，不含真实解析/外部服务波动） |
| P1 生产资源配置核对 | 已完成 | Compose 为 API 512 MiB、Worker 448 MiB / 0.8 CPU、PostgreSQL 256 MiB；健康检查保持 `python -m por.rag.heartbeat`（15s/15s/3/30s），不依赖监控；历史 320 MiB 数据保留原口径并标注 |
| P1 隐私与采集边界审计 | 已完成 | 三层白名单延续（产生侧清洗、SDK mask、导出阶段 mask），新增流式事件在父子两侧均清洗；真实 Langfuse 回读 113 个 Observation、21 个合成敏感标记零命中、`input/output` 全空、无未知 metadata key |
| 正式性能对照 | 已完成 | API A/B/C 30 次×三组：C 相对 OFF Run P50 +4.47%、P95 +1.73%、首响应 P50 +2.96%（<5% 目标）；模型/工具/Token 完全一致；Worker A/B/C 结果见第 5 节 |
| 正式容器验证 | 已完成（本地 Docker） | linux/amd64 生产镜像 + 正式 `deploy/compose.yaml`：三容器 healthy、限额与健康检查核对、监控开启/关闭、实时对话/文档入库/检索、监控 503 中断与恢复、停滞端点停止耗时有界；15 分钟持续观察结果见第 9 节。**本地限制不等同广州 2C2G 主机验收** |
| 回归测试与代码质量 | 已完成 | 后端 Pytest、Ruff、`uv lock --check`、前端 Vitest/ESLint/TypeScript/Vite build、部署/离线包校验、Phase 05.1/05.2/05.3 观察测试全部通过；详见第 8 节 |
| GitHub 收尾与发布包 | 已完成 | 分支提交推送、PR #20 转 Ready、CI 通过后 Merge commit 合并至 `main`，同步本地/远端；基于最终 `main` 生成 linux/amd64 离线包、SHA256、REPORT 与 WorkBuddy 交接提示词（路径见第 11 节） |

## 1. 已发现问题及根因

| 问题 | 根因 | 证据 |
| --- | --- | --- |
| 真实 US 区 OTLP 出口出现长挂起/整批失败 | 对 US 区 OTLP 网关的请求本身可能耗时约 0.4–2 s 且有波动；OTel 1.46 `_OTLPHTTPClient.export` 把 `timeout` 当作含内部重试的总预算，慢请求会耗尽预算返回 `FAILURE`，`BatchSpanProcessor` 收到失败后直接丢弃该批。Phase 05.1 为保数据在外面套了 8 次/45 s 私有重试（修改私有 `_exporter` 并清连接池），导致慢/不可达时导出线程被长时间占用，`flush`（先无界 `client.flush()`）与 Langfuse atexit 处理器可能让进程退出阻塞 | `scripts/probe_phase05_3_otlp_headers.py` 实测所有头组合均 200、延迟同量级；修复前 `shutdown_sync(1s)` 后进程 20 s 仍未退出（本地挂死 OTLP 端点对照），旧代码 45 s 重试 + `client.flush()` 前置 `shutdown()`；修复后同条件 1 s 内返回、进程随即退出 |
| 默认附加请求头被怀疑导致挂起 | 对照实验无法复现头相关性；7 种组合（完整默认头、仅 Auth、Auth+ingestion、叠加 public-key/sdk-name/sdk-version 等）状态均为 200，P50 延迟差异在测量波动范围内。此前结论是慢链路与重试预算/验证脚本超时设置共同造成的误归因 | `experiments/phase05_3_observability/network_header_probe.json` |
| Worker 每任务 +2.3 s 初始化、峰值 RSS +23.8 MiB | `worker serve` 对每个任务启动新子进程，子进程内导入 Langfuse（约 0.9 s）并构造客户端/API 对象（合计约 2.3 s） | `worker_init_breakdown.json`：Python 启动 72.8 ms、导入 `por.rag.worker` 570.3 ms、单独导入 Langfuse 912.6 ms、从新进程 `_build_client` 2340.7 ms；流式子进程 `start_worker_task`+阶段事件 0.11 ms |
| 端点挂死时进程退出阻塞 | 旧 `_shutdown_blocking` 先 `client.flush()` 无界，再 `client.shutdown()`；Langfuse 注册的 atexit 也会调用 flush/shutdown | 修复前探针 20 s 超时；修复后 `shutdown_sync(0.5s)` 返回 <1.5 s、进程总耗时 <10 s（含解释器与导入） |

## 2. 最终解决方案与技术取舍

- **生产导出回归官方公开 API**：删除 `_RetryingSpanExporter`、`_wrap_batch_exporters` 及对 `_exporter`/连接池的私有操作。`_build_client` 直接构造 `Langfuse(... timeout=..., flush_at=64, flush_interval=5.0, mask=..., mask_otel_spans=..., should_export_span=..., tracer_provider=TracerProvider())`，使用 SDK 默认 OTLP Exporter 与有限内置重试；`LANGFUSE_TIMEOUT`（默认 5 s，1–60）即单批连接/读取/重试总预算。SDK 默认头完整保留（`Authorization`、`x-langfuse-public-key`、`x-langfuse-sdk-name`、`x-langfuse-sdk-version`、`x-langfuse-ingestion-version: 4`），不做请求头裁剪。
- **故障隔离**：BatchSpanProcessor 队列有界（默认 2048，可用官方 `OTEL_BSP_MAX_QUEUE_SIZE` 调整；须 ≥ `flush_at`），满时丢弃并告警；导出全部在 SDK 后台线程，业务线程仅本地入队；连续失败日志通过 `_RateLimitFilter` 在 `por.observability`、`langfuse`、OTel exporter 日志上按 30 秒窗口限频；`flush()` 与 `shutdown()` 均在守护线程执行且只等待有限时间，`shutdown` 直接调用 `client.shutdown()`（其内部先注销 atexit 再 flush，避免退出二次阻塞）；`_retire` 同样异步不等待。
- **Worker 常驻采集 + 子进程轻量事件**：`serve` 启动时（心跳线程之后）创建唯一 `_ParentWorkerCollector`，首个任务前完成一次客户端初始化。每个任务子进程通过 `POR_WORKER_STREAM_TELEMETRY=1` 进入 `_ChildWorkerTelemetry`，只使用 stdlib `json` 向 stdout 输出 `@@POR_TELEMETRY@@` 行（root_start/set/stage_start/stage_end/finish），不导入 Langfuse/OTel；监督进程读取子进程 stdout（非遥测行透传），用 `_ParentWorkerSession` 按真实阶段起止（子进程测得 `latency_ms`）创建 `rag.task` 与阶段 Span。Trace ID 仍由 `document_id:generation` 确定性生成，任务重试共享 `taskHash`、不同 Trace ID；子进程崩溃/超时由父进程关闭未完成 Span 并标注 `WorkerProcessExited`/`TimeoutExpired`。父进程初始化失败时以 `POR_WORKER_OBSERVABILITY_DISABLED=1` 阻止子进程重复尝试 SDK。原有子进程隔离、退出释放解析/向量内存、advisory lock、generation 校验与重试状态机未改。
- **优雅停止**：`worker serve` 注册 SIGTERM/SIGINT 停止事件，主循环用 `stop.wait(3.0)` 可立即唤醒，终止当前子进程后在 `finally` 中有界 `shutdown_sync`；API 继续由 lifespan 调用有界 `observability.shutdown(timeout=OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS)`。
- **隐私边界不变**：新增流式事件在子进程发送前与父进程接收后都经过 `_clean_metadata` 白名单；仅发送阶段名、白名单指标、状态枚举、异常类名与匿名哈希，不发送异常消息、文档内容/文件名/路径/标识。Worker 健康检查仍只导入标准库 `por.rag.heartbeat`。

## 3. Langfuse 网络挂起的复现实验

- **请求头对照**（`scripts/probe_phase05_3_otlp_headers.py` → `experiments/phase05_3_observability/network_header_probe.json`）：对 `https://us.cloud.langfuse.com/api/public/otel/v1/traces` 发送同一序列化载荷，7 组请求头轮转 3 轮（完整默认头、仅 Basic Auth、Auth+ingestion-version、逐项叠加 public-key / sdk-name / sdk-version），全部返回 HTTP 200；延迟约 1.7–2.0 s，未见默认头相关挂起。默认头被证明不是必要条件也非充分原因。
- **生产默认 SDK 路径**：同脚本使用 `por.observability.configure` 生产构建（默认头、`LANGFUSE_TIMEOUT=5`）连续 6 次单批 flush 全部成功，随后通过 `/api/public/v2/observations` 回读 `phase05-3-probe` 环境确认 Trace 可查、无 input/output。结果见上述 JSON。
- **根因证据（本地可控）**：挂死端点下旧实现 `shutdown_sync(1.0)` 等待后进程 20 s 仍未退出且重复导出日志 11 次；新实现 `shutdown_sync(0.5)` 约 1 s 内返回、进程 5–6 s 内退出（含解释器启动），仅 1 条限频失败日志。`stall` 模式下单批按 `LANGFUSE_TIMEOUT` 超时失败，后台线程不会阻塞业务。
- **结论**：无需也不应移除任何默认请求头；采用 SDK 官方有限超时/重试与有界队列即可稳定上传并保证故障隔离。Phase 05.2 验证脚本中的临时头移除 workaround 未进入生产代码，本次生产验证脚本 `scripts/verify_phase05_3_cloud.py` 不含任何头/重试/连接池修改。

## 4. Worker 初始化耗时拆解

`scripts/breakdown_phase05_3_worker_init.py`（每阶段 5 次独立子进程，Windows 本地 Python 3.11.9）→ `experiments/phase05_3_observability/worker_init_breakdown.json`：

| 阶段 | 中位数 | 说明 |
| --- | --- | --- |
| Python 进程启动（外部墙钟） | 72.8 ms | 解释器与 site 初始化 |
| 导入 `por.rag.worker`（关闭监控） | 570.3 ms | SQLAlchemy、解析切块等依赖；监控关闭时不导入 Langfuse/OTel |
| 单独导入 `langfuse` | 912.6 ms | 子进程旧路径必付 |
| 新进程构造 Langfuse 客户端（含导入+客户端/API 对象） | 2340.7 ms | 旧路径每任务重复支付；Phase 05.2 观测到约 +2.28 s |
| 流式子进程 `start_worker_task` + 一个阶段事件 | 0.11 ms | 仅 stdlib JSON 行输出，不导入 SDK |
| 实际解析/切块/入库 | 见第 5 节 Trace 阶段耗时 | 保持真实阶段计时与统计口径 |

结论：新方案把每任务可观测性额外初始化从约 2.3 s 降至事件发射 ~0.1 ms；一次性客户端初始化转移到常驻监督进程，仅在服务启动时发生一次（不计入任务墙钟）。

## 5. 优化前后性能对比

### API 三组对照（`scripts/benchmark_phase05_3.py` → `api_benchmark.json`）

同一代码基线、固定 mock 模型/RAG（12 ms 模型延迟、4 ms embedding、6 ms 检索）、30 次正式×5 预热、拉丁方轮转、本地 OTLP 接收器；A=关闭监控，B=Phase 05.2 实现（`9a0ee72` 独立 worktree），C=Phase 05.3。

| 指标 | A 关闭 | B Phase 05.2 | C Phase 05.3 | C 相对 A |
| --- | --- | --- | --- | --- |
| API Run P50 / P95 (ms) | 288.431 / 311.219 | 301.369 / 318.776 | 301.336 / 316.590 | +4.47% / +1.73% |
| SSE TTFT（首响应）P50 / P95 (ms) | 221.075 / 242.473 | 232.554 / 251.338 | 227.628 / 248.930 | +2.96% / +2.66% |
| 模型 / 工具 / 搜索调用 | 4 / 2 / 1 | 4 / 2 / 1 | 4 / 2 / 1 | 一致 |
| HTTP 快照 Token | 48 | 48 | 48 | 一致 |
| 单 Run Observation / 上报字节 | 0 / 0 | 14.0 / 1216.0 B | 14.0 / 1211.77 B | 同口径 |
| CPU ms/Run | 94.27 | 104.69 | 109.38 | +15.1 ms/Run |
| 空闲 / 峰值 RSS (MiB) | 173.28 / 177.84 | 189.40 / 194.44 | 189.60 / 195.20 | +5.8 / +17.4 |
| 启动耗时 (ms) | 3396.9 | 5173.1 | 5081.8 | 一次性 +1.7 s |
| 业务成功率 | 100% | 100% | 100% | 全部一致 |

结论：受控 API P50 增幅 4.47%（<5% 目标）；C 与 B 在同一噪声范围（P50 差 0.03 ms，P95 更低），未引入额外业务路径开销；模型、工具、Token 与业务结果完全一致。

### Worker 三组对照（`scripts/benchmark_phase05_3_worker.py` → `worker_benchmark.json`）

本地隔离 PostgreSQL（127.0.0.1:55433 一次性库）+ 真实 `python -m por.rag.worker serve` 监督进程（A/C 当前代码、B `9a0ee72` worktree），任务子进程隔离；TXT/MD/文字 PDF 使用真实本地解析与切块，Embedding/索引为固定 4 ms 延迟本地假实现，PNG OCR/混合 PDF 使用标注为 controlled_mock 的解析夹具（不访问外部网络）；每类 3 次正式样本、1 次预热。子进程生命周期由监督进程外部进程树采样（含 Python 启动与导入）。

| 指标（中位数，除非注明） | A 关闭监控 | B Phase 05.2 | C Phase 05.3 |
| --- | --- | --- | --- |
| 子进程总耗时 TXT / 五类中位数 (ms) | 2986.4 / 3223.7 | 5820.8 / 5820.8 | 3237.1 / 3237.1 |
| 子进程额外耗时相对 OFF（TXT / 五类最大） | — | +2834.4 / +5167.3 ms | **+250.7 / +303.2 ms** |
| `rag.task` Trace duration TXT / PDF (ms) | 无 Trace | 1691 / 1638 | 1835 / 1826 |
| 上传至 ready TXT / 五类范围 (ms) | 6183.7 / 6183.7–7183.6 | 8772.5 / 8712.4–9289.3 | **6274.2 / 6274.2–6565.7** |
| 单文档 Observation 数 | 0 | 7.0 | 7.0 |
| 单文档上报字节 | 0 | 1431.45 | 1652.90 |
| 最大/峰值 RSS（本地监督进程，MiB） | 70.1 / 70.4 | 70.1 / 70.3 | 92.5 / 98.0 |
| 任务后监督进程 RSS 中位数（MiB） | 70.3 | 49.9 | 98.0 |
| 全部文档入库成功率 | 100%（15/15） | 100%（15/15） | 100%（15/15） |
| 多文档连续入队（3 份）全部 ready / 吞吐 | 3/3 / 9.53 docs/min | 3/3 / 7.72 docs/min | 3/3 / 11.08 docs/min |
| 失败重试（模拟 index 首次失败） | ready / 无 Trace | ready / 2 Trace（attempt 1,2；`retry_scheduled`→`completed`；同 `taskHash`、不同 Trace ID） | 同左 |
| 临时文件残留 / `rag_temp_files` 未清理 | 0 / 0 | 0 / 0 | 0 / 0 |

说明：本地 Windows 进程采样对子进程仅捕获到 venv 启动器/早期工作集（约 8 MiB），不能代表 Worker 子进程真实 RSS；真实容器内存以第 9 节 cgroup/`docker stats` 为准。C 的监督进程持有唯一常驻 Langfuse 客户端，RSS 比 B 高约 22 MiB（仍远低于 448 MiB 限制）；子进程额外耗时由约 2.6 s 降至 0.25 s 左右（<500 ms 目标），Trace 阶段字段与 Phase 05.2 保持一致（7 Observation/任务）。任务完成后监督进程 RSS 与容器内 current 均回落至空闲水平（容器侧见第 9 节），无持续增长。

## 6. 故障注入及恢复结果

环境：本地隔离 PostgreSQL + 真实 FastAPI/Worker 进程与本地可控 OTLP 端点；模型/RAG 为固定业务夹具（含 SSE 流式、路由、工具、RAG、Memory/Wiki、引用路径），不访问外部网络。脚本 `scripts/fault_injection_phase05_3.py` → `fault_injection.json`。每个 API 故障模式执行 3 次完整流式业务 Run（OFF 基线同样 3 次、无预热），业务成功以 HTTP 200 + 固定答案 + 4 模型/2 工具/1 检索调用/Trace 计数一致断言；Worker 使用真实 `serve` 子进程与实际 TXT 入库/重试状态机。

| 故障模式 | API 业务成功 | Worker 业务 | 导出行为/丢弃与恢复 | 业务耗时中位数 (ms) |
| --- | --- | --- | --- | --- |
| 关闭监控（OFF 基线） | 3/3 | — | 无 Trace | 300.73 |
| Langfuse 不可达（127.0.0.1:9） | 3/3 | 1/1 ready（6.15 s） | 0 批次成功，后台有限超时 | 329.93 |
| DNS 解析失败 | 3/3 | — | 0 批次成功，正常继续 | 302.46 |
| 连接拒绝 | 3/3 | — | 0 批次成功，正常继续 | 328.63 |
| 服务端长时间不响应（stall） | 3/3 | 1/1 ready（5.94 s） | 批次在 `LANGFUSE_TIMEOUT` 后失败丢弃 | 336.31 |
| HTTP 401 | 3/3 | — | 非重试错误快速失败，0 批次成功 | 342.28 |
| HTTP 429 | 3/3 | — | 内置有限重试后失败，0 批次成功 | 290.95 |
| HTTP 500 | 3/3 | — | 快速失败，0 批次成功 | 332.52 |
| HTTP 503 | 3/3 | 1/1 ready（6.15 s）；重试恢复 1/1 ready（21.10 s，attempt=2） | 0 批次成功；切换回正常后新请求恢复 | 320.17 |
| 上报队列满（`OTEL_BSP_MAX_QUEUE_SIZE=128` 测试覆盖，stall 下突发 12 Run） | 12/12 | — | 队列满丢弃，RSS 峰值 192.23 MiB（无界增长未见） | 304.90 |
| 网络中断后恢复（503 → ok） | 2/2 恢复后成功 | — | 恢复后 28 个新 Span 成功接收（2 Run × 14） | 524.28（含恢复后首次） |
| SDK 初始化失败（模拟 ImportError） | 配置返回 False，`start_run=None`，业务安全 | — | 无客户端/线程，无异常抛出 | — |
| 进程退出时存在未上报数据（停滞端点） | 退出码 0 | — | `shutdown_sync(0.5)` 0.505 s 返回，进程总墙钟 5.04 s（含导入） | — |

补充：故障模式下 3 次样本的中位延迟与 OFF 差异在 -3.3%～+13.8% 波动；因无预热且样本仅 3 个，**不作为性能结论**，正式开销以第 5 节 30 次三组对照（+4.47% P50）为准。所有故障模式业务成功率为 100%（API 共 41/41 Run，含 OFF 基线与恢复验证；Worker 4/4 ready，含重试），无 5xx、无任务卡死、无异常重启；导出失败仅导致监控数据有限丢失。API 进程 RSS 在导入/预热后约 188 MiB 稳定（队列满 192.2 MiB），无随故障时长增长。

## 7. 隐私与采集边界审计结果

- **三层保护**：数据产生侧 `_clean_metadata` 白名单（所有新增 Phase 05.2/05.3 字段均为枚举、非负整数、布尔或匿名哈希）；SDK `mask` 回调对非白名单 dict 返回空/其他 `[redacted]`；导出前 `mask_otel_spans` 删除任何白名单之外属性并二次校验 JSON metadata。新增 Worker 流式事件在子进程发送前 `_clean_metadata` 清洗，父进程再次清洗后才创建 Span；异常仅发送异常类名，不发送 `str(exc)`、文档正文、文件名、本地路径、标识或工具返回。
- **真实云回读**（`cloud_verify.json`）：10 条对话 Trace + 3 个 Worker Trace（共 113 个 Observation），检查 21 个合成敏感标记（用户问题、回答、历史、Memory 消息/回答、Wiki 标题/正文/路径、检索查询、文档标题/正文/PDF 标记、扫描件标记、原始文件名、AI Token、Langfuse secret、DashScope key 等）在 v2 observations API 返回的完整 JSON 中命中数为 **0**；所有 Observation `input`/`output` 均为空（`io_present_count=0`）；metadata key 全部落在扩展白名单内（`unexpected_metadata_keys=[]`）。正常（A/K）、错误/重试（G/J，含 `CONTROLLED_TRANSIENT_UPSERT` 模拟异常消息）、超时/不可达（L）场景均通过。
- **关闭/降级默认安全**：自动化测试验证监控关闭时 1000 次埋点调用不导入 `langfuse`/`opentelemetry` 模块且耗时 <0.2 s；未配置凭据、SDK 初始化失败、Worker 监督进程初始化失败时业务可正常启动，子进程不会重复导入 SDK。

## 8. 真实 Langfuse API 回读结果

- 环境：US 区 `https://us.cloud.langfuse.com`，环境标签 `phase05-3-verify`，SDK `5.3.0`、OTel `1.46.1`；脚本 `scripts/verify_phase05_3_cloud.py` **使用生产默认路径**（默认 SDK 请求头、`LANGFUSE_TIMEOUT=5`、`OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS=5`，无任何头/导出器/重试补丁）。结果：`outcome=completed`、`all_passed=true`。

| 场景 | 执行方式 | Observation | 结果 |
| --- | --- | --- | --- |
| A 普通学习对话 | real_model（真实 qwen-flash） | 6 | 通过 |
| B 多轮长会话触发压缩（3 轮） | controlled_mock（真实 PG/文件/Langfuse） | 6/6/8 | 通过 |
| C Memory 读取与更新 | controlled_mock（真实文件） | 9 | 通过 |
| D Wiki 写入及读取 | controlled_mock（真实文件/PG） | 10 | 通过 |
| E/F RAG 全库/指定附件检索 | controlled_mock 工具调用（真实 Embedding/Zilliz/PDF 入库） | 9/9 | 通过 |
| G 空召回与引用校验 | controlled_mock（真实 Zilliz 空用户） | 9 | 通过 |
| K 多模块综合 | controlled_mock（真实 RAG/Zilliz/Memory/Wiki/引用） | 14 | 通过 |
| H 文字 PDF 本地解析入库 | **real_service**（正式 `worker serve` 子进程 + 真实本地解析/百炼 Embedding/Zilliz/PG） | 7 | 通过（`parseRoute=local`, `parseMethod=local_pdf`, ready） |
| I 扫描 PNG ParseX 入库 | **real_service**（正式 supervisor + 真实 ParseX/百炼/Zilliz/PG） | 7 | 通过（`parseRoute=parsex`, `parsexReason=image_ocr_required`） |
| J Worker 失败重试与恢复 | controlled_mock index 首次失败（真实 PG/Langfuse） | 13（2 Trace） | 通过（`retry_scheduled`→`completed`，attempt 1→2，同 `taskHash` 不同 Trace ID） |
| L 监控不可达 | controlled_mock（Langfuse `127.0.0.1:9`，timeout=1） | — | HTTP 200 / business_ok / 总耗时 190.95 ms |

总计回读 113 个 Observation；临时数据库、专用 Zilliz 集合（`ga_v4_verify53_*`）、工作区全部清理成功；未读取或修改生产数据库/生产 `.env`/生产服务器。真实模型 A 与真实服务 H/I 之外场景的模型响应或外部写入为 controlled_mock，已明确区分。

## 9. 资源占用及生产限制

- **正式配置核对**：`deploy/compose.yaml` 为 API 512 MiB / 2 CPU（Compose 未显式限 CPU，沿用镜像默认）、Worker 448 MiB / 0.8 CPU、PostgreSQL 256 MiB（共享 `shared_buffers=48MB` 等低内存参数），内存与 swap 上限一致；健康检查 Worker 保持 `python -m por.rag.heartbeat`（interval 15s、timeout 15s、retries 3、start_period 30s），仅标准库读取本地心跳，不依赖 Langfuse/网络/SDK。仓库测试 `tests/test_deploy_and_worker_health.py` 断言上述配置未被回退。历史 Phase 05.2 的 Worker 320 MiB / 1 CPU 为当时更严格实验条件，其数据保留在 `experiments/phase05_2_observability/` 与原报告并已标注；本阶段所有新数据均在正式 448 MiB / 0.8 CPU 配置下采集。
- **本地正式 Compose 验证**（linux/amd64 镜像 `growagent:phase05.3-test` + `deploy/compose.yaml`，本地 Docker Desktop；真实 DashScope/Zilliz + 独立测试集合 + 本地可控 OTLP sink）：`container_verify.json`（短测）与 `container_soak.json`（15 分钟持续负载）结果：
  - 短测：API/Worker/PostgreSQL 全部 healthy；容器限额核对为 512/448/256 MiB 与 Worker 0.8 CPU；Worker 心跳探针 exit 0；真实 SSE 对话 2/2 成功（17 事件/含答案）；真实 TXT 上传→ready 24.36 s；Langfuse 503 期间入库 21.17 s 成功、对话 6.10 s 成功、导出新增 0 Span；恢复后下一份文档 21.17 s 成功且新增 7 Span；停滞端点下 `compose stop` 9.71 s（< Worker stop_grace 20 s / API 120 s）；全部容器 `OOMKilled=false`、重启 0、退出码 0；清理专用集合/卷完成。
  - 15 分钟持续负载（`container_soak.json`，实际 905.6 s）：每 60 s 真实 SSE 对话共 15/15 成功，每 120 s 真实 TXT 上传入库共 8/8 达到 ready；每 5 s 采样 59 次：API 163.2–179.6 MiB（末次 166.5）、Worker 74.62–75.87 MiB（末次 74.97）、PostgreSQL 34.30–35.76 MiB（末次 35.01），无持续上升趋势；停滞端点下 `compose stop` 9.96 s；三容器 `OOMKilled=false`、重启 0、退出码 0；sink 累计接收 69 请求 / 232 Span / 73,407 B、failed 0；测试集合/卷清理成功。
  - 中段 cgroup 内存快照（`container_cgroup_midsoak.json`）：Worker current 76.9 MiB / peak 212.5 MiB；API current 167.1 MiB / peak 180.3 MiB；PostgreSQL current 74.9 MiB / peak 82.7 MiB；`memory.events` 中 `oom_kill=0`、`max=0`。任务完成后 Worker current 回落至约 70–80 MiB，无持续上升趋势。
  - 本地 Docker Desktop 仅验证单容器限额与正式 Compose 行为，**不等同于广州 2 核 2G 主机验收**；真实主机 CPU 竞争、整机 MemAvailable、广州至 US 网络与 24 小时稳定性由线上部署交接步骤进一步验证。

## 10. 未完成验证项及剩余风险

1. **广州真实 2C2G 主机与广州→US 网络未验证**：本阶段按授权不连接生产服务器；真实上海/广州出口到 `us.cloud.langfuse.com` 的延迟、丢包与代理行为需在部署交接时用默认配置小流量验证（提示词包含该步骤）。本地 15 分钟观察不等同线上 24 小时。
2. **Langfuse Cloud 服务端波动**：受控实验显示 US 区 OTLP 接收约 0.4–2.0 s 且可能瞬时变慢；当前默认 `LANGFUSE_TIMEOUT=5` 覆盖正常波动，极端慢响应会有限丢批（不影响业务）。如线上持续高延迟，按优化清单评估单独调参。
3. **Worker 监督进程常驻客户端内存**：容器峰值 212.5 MiB（限额 448 MiB），API 峰值 180.3 MiB（限额 512 MiB），余量约 50% 以上；真实 2C2G 主机需继续观察整机 MemAvailable，避免并行补索引。
4. **API P95 尾延迟**：受控 30 次对照 P95 +1.73%，P50 +4.47%（<5%）；更高并发或真实模型长尾下监控旁路开销仍需线上灰度观察。
5. **实验覆盖面**：Worker 本地基准对 PNG/混合 PDF 使用 controlled_mock 解析夹具（真实 ParseX 仅 I 场景覆盖）；故障注入的模型/RAG 为本地固定业务夹具（不等于真实模型延迟）；真实云端回读覆盖正常/错误/重试/超时路径但未做长时间持续云压测。
6. **监控数据完整性**：设计上允许异常时丢失批次/队列满丢弃（有界队列与有限超时优先保证业务），不保证 Trace 100% 完整；如业务需要更强投递保证，应另行立项评估，不在本阶段范围（不引入 Redis/Kafka/Prometheus/Grafana 等基础设施）。
7. **安全边界**：保持默认关闭、最小权限凭据与 `.env` 0600；任何凭据不得写入仓库、命令参数、日志或离线包。

**结论**：P0 生产上报路径、故障隔离、隐私审计与必要回归均已通过验证，具备**灰度开启条件**；建议按 WorkBuddy 交接提示词先在正式配置下以监控关闭完成业务冒烟，再开启 Langfuse 并完成真实回读、资源对照和异常降级验证，逐步放量。若关键线上验收项失败，立即将 `OBSERVABILITY_ENABLED=false` 并重建 API/Worker 快速关闭监控。

## 11. 实验复现方式

```bash
# 1) 后端回归与静态检查（本地一次性 PostgreSQL 容器，仅监听 127.0.0.1:55433）
POR_TEST_DATABASE_URL="postgresql+psycopg://postgres:***@127.0.0.1:55433/postgres"   .venv/Scripts/python.exe -m pytest -q
.venv/Scripts/ruff.exe check src scripts tests experiments
uv lock --check
# 前端：Vitest / ESLint / TypeScript / Vite build
cd frontend && npm test -- --run && npm run lint && npx tsc --noEmit && npm run build

# 2) 初始化阶段拆解（无需外部网络）
.venv/Scripts/python.exe scripts/breakdown_phase05_3_worker_init.py

# 3) API 三组性能对照（A/C 当前代码，B 自动创建 9a0ee72 worktree）
.venv/Scripts/python.exe scripts/benchmark_phase05_3.py   --database-url "$POR_DATABASE_URL_LOCAL" --iterations 30 --warmup 5   --output experiments/phase05_3_observability/api_benchmark.json

# 4) Worker 三组对照（真实 serve supervisor + 隔离 PG）
.venv/Scripts/python.exe scripts/benchmark_phase05_3_worker.py   --database-url "$POR_DATABASE_URL_LOCAL" --iterations 3 --warmup 1   --output experiments/phase05_3_observability/worker_benchmark.json

# 5) 本地故障注入矩阵（无需外部网络）
.venv/Scripts/python.exe scripts/fault_injection_phase05_3.py   --database-url "$POR_DATABASE_URL_LOCAL"   --output experiments/phase05_3_observability/fault_injection.json

# 6) 真实 Langfuse 生产路径验证（读本地忽略 env，不打印凭据）
set -a; source .env.cloud-rag; source .env.langfuse-verify; set +a
.venv/Scripts/python.exe scripts/verify_phase05_3_cloud.py   --output experiments/phase05_3_observability/cloud_verify.json --readback-deadline-s 120

# 7) 请求头/默认 SDK 路径对照（需本地 Langfuse 验证凭据）
.venv/Scripts/python.exe scripts/probe_phase05_3_otlp_headers.py   --output experiments/phase05_3_observability/network_header_probe.json

# 8) 正式容器验证（需先构建镜像与本机 .env.cloud-rag）
docker build --platform linux/amd64 -f deploy/Dockerfile -t growagent:phase05.3-test .
set -a; source .env.cloud-rag; set +a
.venv/Scripts/python.exe scripts/verify_phase05_3_container.py   --image growagent:phase05.3-test --soak-seconds 0   --output experiments/phase05_3_observability/container_verify.json
.venv/Scripts/python.exe scripts/verify_phase05_3_container.py   --image growagent:phase05.3-test --soak-seconds 900   --output experiments/phase05_3_observability/container_soak.json
```

实验数据目录：`experiments/phase05_3_observability/`（均脱敏，不含凭据、用户数据或原始 Trace）；历史 Phase 05.1/05.2 数据保持原样未改写。

## 12. GitHub 收尾与正式发布记录

- PR #20：`https://github.com/kkaaakk/GrowAgent/pull/20`，已更新标题/说明与验证结果，提交 `eb795d96` 的 GitHub Actions CI（`https://github.com/kkaaakk/GrowAgent/actions/runs/52232001200`）通过（Ruff + `pytest -q`）。
- 合并方式：PR #20 转 Ready 后使用 Merge commit 合并至 `main`；同步本地与远端 `main`，不删除无关分支、不强制推送、不绕过 CI。
- 最终 `main` 合并提交（完整 40 位 SHA）、离线部署包路径/大小/SHA256、以及在最终 `main` 上构建的校验摘要，随本地交付物 `.tmp/releases/<完整SHA>.tar`、`.tmp/releases/<完整SHA>.tar.sha256`、`.tmp/releases/REPORT-<短SHA>.md`、`.tmp/releases/WorkBuddy-<短SHA>.md` 单独交付，不写入仓库代码树，避免发布元数据改变已通过 CI 的代码树。
- `main` 上通过的代码树与 PR head（`eb795d96`）一致；后续发布包仅由该最终 `main` 与干净工作区构建。

