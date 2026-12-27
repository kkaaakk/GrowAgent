# Phase 05.2 — GrowAgent 核心业务模块可观测性报告

> 范围：开发分支 `codex/phase-05.2-business-observability`，基于已合并 Phase 05.1 的 `main`；完成 RAG 检索、Worker 文档入库、上下文管理、Memory、Wiki、引用校验的内部执行追踪，并完成本地自动化测试、真实服务/真实 Langfuse Cloud 验收、三组性能对照与容器内存限额冒烟。**未合并本阶段 PR、未部署生产环境、未修改生产 `.env` 或生产数据库。**

## 0. 完成情况汇总

| 项目 | 状态 | 摘要 |
| --- | --- | --- |
| Phase 05.1 合并收尾 | 已完成 | PR #19 转 Ready 后以 Merge commit（`f0609e5`）合并至 `main`，同步本地/远端 `main`；CI 仅在 `pull_request` 触发，合并树与已通过 CI 的 `cd00a75` 完全一致 |
| P0 RAG 检索埋点 | 已实现 / 本地与真实云端验证 | `rag.search` 位于 `tool.search_knowledge` 下；复用 `search_documents()` 的 embedding/search/validation/rerank/total 耗时，不伪造单 RPC 的 Dense/BM25/RRF 子耗时；`rag.read` 覆盖回查 |
| P0 Worker 文档入库埋点 | 已实现 / 本地与真实云端验证 | 每个实际任务尝试独立 Trace `rag.task`，按匿名 `taskHash` 聚合重试；Worker 独立进程初始化/有界 flush/shutdown；覆盖 parse/chunk/collection/embed/index/save/delete 及失败阶段/重试 |
| P1 上下文压缩与工具结果外部化 | 已实现 / 本地与真实云端验证 | `context.compress` 记录消息/轮次/字符/摘要长度/触发与降级；`inputFilterCalls` 等根计数；工具结果外部化统计合并到已有 Tool Observation |
| P1 Memory | 已实现 / 本地与真实云端验证 | `memory.read`、`memory.update`、`memory.compress`（嵌套于 update）；复用既有 `stats["update"]` 与预算计量，Memory 更新耗时独立记录，不污染首响应指标 |
| P2 Wiki 与引用校验 | 已实现 / 本地与真实云端验证 | Wiki 操作元数据合并至工具 Span + 根操作计数、补写计数；`citation.validate` 记录证据/候选/有效/无效/移除数量，不改变回答 |
| 隐私与并发安全 | 已通过本地与真实云端回读 | 三层保护（数据产生侧白名单、SDK mask、导出前 `mask_otel_spans`）；113 个云端 Observation、21 个敏感标记零命中，`input/output` 全部为空；并发/取消/重试/跨线程均有测试 |
| 自动化测试与静态检查 | 已通过本地测试 | `128 passed, 4 skipped`（跳过项为既有条件）；新增 9 个业务观测单测 + 1 个 Wiki 补写/引用集成测试；Ruff、`uv lock --check` 通过 |
| 真实 Langfuse Cloud 验证 | 已通过真实云端验证 | US 区 `phase05-2-verify`：10 条对话 Trace + 3 个 Worker Trace（其中 J 含 2 次尝试）全部通过；A 为真实 `qwen-flash` 模型，H/I 为真实百炼 Embedding + ParseX + Zilliz + 独立 PostgreSQL |
| 性能对照（OFF / Phase 05.1 / Phase 05.2） | 已通过本地可控基准 | 受控业务负载 Run P50：`294.702 / 299.952 (+1.781%) / 303.064 (+2.837%) ms`（<5% 目标）；模型/工具调用次数与 Token 完全一致 |
| 容器资源限额 | 已通过容器资源限制验证 | API 512 MiB（OFF 128.8 / ON 148.2 MiB）、Worker 320 MiB（136.4 MiB）、PostgreSQL 256 MiB，无 OOM；真实 2C2G 整机未在 Windows Docker 中完整模拟 |
| 生产部署 | 尚未进行 | 按要求不部署；Phase 05.3 建议见第 10 节 |

## 1. 基线与提交信息

- 仓库：`kkaaakk/GrowAgent`；基线 `origin/main` = `f0609e5d0780549170148acb0e6e7a3753d8d09f`（Phase 05.1 PR #19 合并提交；其被合并 head 为已验证的 `cd00a75`，`git diff cd00a75 f0609e5` 为空）。
- 开发分支：`codex/phase-05.2-business-observability`（基于合并后的最新 `origin/main`）。
- 实现提交：`fb9938b2f795d633a15d49ea018cf0bf65714e4e`（源码、测试、脚本与脱敏实验数据）；本报告为其后的文档提交，最终 HEAD SHA 记录于 Draft PR #20 与交付说明。未合并本 PR。
- 实验隔离：真实服务验收使用独立本机 PostgreSQL 容器（`127.0.0.1:55433`）、临时数据库 `grow_verify52_*`、临时工作区与**专用 Zilliz 集合** `ga_v4_verify52_*`（结束后删除）；拒绝非本机数据库与生产集合名。未读取/写入生产库、生产 `.env` 或生产服务器。所有脱敏实验数据位于 `experiments/phase05_2_observability/`。

## 2. 源码审计结果与设计调整

审计以实际源码为准，关键事实与落点：

| 模块 | 实际调用路径与已有统计 | 实施决策 |
| --- | --- | --- |
| RAG 检索 | `search_knowledge` → `asyncio.to_thread(search_documents)`；`search_documents` 已计算 `embedding_ms/search_ms/validation_ms/rerank_ms/latency_ms`；筛选发生在 `ready_documents/chunk_rows` 后、top_k 截断前；Zilliz `hybrid_search` 为单次 RPC；cloud 路径在检索前有 `ensure_collection` | 在 Tool Span 下建 `rag.search` 一个 Retriever 级 Span；通过仅开启监控时传入的可选 `metrics` 字典复用原有耗时；新增 `collectionCheckMs` 单独计时；`candidateCount` 取真实返回数（非 `candidate_k`），`filteredCount = candidateCount - validatedCount`；不新增 Dense/BM25/RRF 假子节点。`read_document` 增加 `rag.read` |
| Worker 入库 | `serve` 对每个到期任务启动子进程 `python -m por.rag.worker once`；`once` 先握 advisory lock、`claim`（`attempts+=1`，生成新 `generation`），再 `process`；`fail` 决定重试计划或最终失败并可能转 `delete` 墓碑；`encode` 按批 Embedding 并逐批 checkpoint；`save_processed` 校验 generation 后发布 | 每个实际任务尝试一条独立 Trace `rag.task`；Trace 关联 `taskHash=sha256("growagent-rag-task-v1:"+document_id)[:24]`，同一文档重试共享 `taskHash` 但 Trace ID 不同（seed 含 `generation`）；子 Span 为 `rag.parse/rag.chunk/rag.collection/rag.embed/rag.index/rag.save`（或 `rag.delete`）；排队时间由 `rag_jobs.due` 与领取时刻计算，不伪造成 Worker 内部耗时；`uploadToReadyMs` 用 `created_at → indexed_at` |
| 上下文管理 | `agents.compress` 先判断轮次与 JSON 字符阈值，再调用 summary（已有 `budget.call("summary")` Generation）；`business_config.inject` 在每个模型输入前注入摘要/Memory/附件参考；`RunMemory.trace`/滑动窗口不改 | 仅触发压缩时创建 `context.compress` Span，复用既有 `llm.summary` Generation；未触发时只在根记录 `contextCompressOutcome`；不引入 Tokenizer；`charsBefore/charsAfter` 明确为 JSON/字符长度，不称 Token 压缩率；`inputFilterCalls` 记录模型输入构造次数 |
| 工具结果外部化 | `Invocation.collect` 将证据写入 PostgreSQL，按 `evidence_preview_chars`（L1）返回预览；`read_evidence` 按 offset 分页回查 | 统计合并进触发它的 Tool Observation（`externalized/originalChars/firstReturnedChars/externalizedChars/saveMs/saveFailed`）；根记录 `externalizedCalls`、`evidencePageReads`（offset>0 的后续分页次数）；不改写证据存储 |
| Memory | `FileMemory.load` 读快照；`update` 在 `turn.save` 后进行，按需 `_compress`，已有 `stats["update"]` 与 `budget.auxiliary("memory")` | 在真实文件式路径内部创建 `memory.read/update/compress`，复用 `stats["update"]` 与已有 `llm.memory` Generation；`memoryUpdateMs` 独立于首响应/保存耗时；不增加额外读写 |
| Wiki | `write_file/edit_file` 写文件后 `record_wiki_change` 即时持久化变更；失败时保留 pending，由 `Turn.save` 同事务补写并 mark persisted；`read_file` 为通用工具 | 将 `wikiOperation/wikiChanged/wikiVersionUpdated/wikiIndexUpdated/wikiPersistOk/wikiDeferred/wikiErrorCode` 合并至工具 Span；根记录创建/更新/读取/失败/持久化失败/结束补写计数与 `wikiAutoSave`；不改写事务、自动保存策略与用户偏好 |
| 引用校验 | `citations.sanitize` 将有效 token 重写为完整 ID，移除无效/工具标记/标签并返回 `{cited, invalid}`；无答案时在 `answer` 抛出 `ValueError` | `citation.validate` Span 记录证据数/候选/有效/无效/移除数、`noAnswer` 与耗时；不新增模型调用、不改变最终回答 |
| 敏感字段 | Phase 05.1 已建立 `_ALLOWED_METADATA_KEYS` + 枚举/数值/布尔清洗 + `mask/data` 与 `mask_otel_spans`；`sessionHash` 匿名化 | 新字段全部逐项加入白名单：枚举（检索模式/后端/范围/失败阶段/解析方法/路由/ParseX 原因/文件类型/动作/Wiki 操作与错误码/上下文结果/触发原因）、安全数值与布尔；`taskHash` 为匿名哈希；不传问题、文档名/路径、Chunk、向量、证据 ID、Memory/Wiki 正文、工具原文或异常消息 |

设计调整：源码中 Worker 已通过子进程隔离每个任务，因此未在父进程 `serve` 常驻 Langfuse 客户端，而是在实际处理子进程内按需初始化并用有界同步关闭；`search_documents` 的返回契约不变，只增加可选 `metrics` 旁路字典；外部化/ Wiki 统计复用已有 Tool Observation，未为每个内部步骤新增 Span。

## 3. 新增埋点与复用统计清单

| 名称 | 类型/父节点 | 新增或复用字段 |
| --- | --- | --- |
| `rag.search` | Span，父 `tool.search_knowledge` | `ragBackend`、`scopeKind`、`scopeDocumentCount`、`topK`、`candidateK`、`rrfK`、`retrievalMode`、`embeddingMs`、`searchMs`、`validationMs`、`rerankMs`、`collectionCheckMs`、`candidateCount`、`validatedCount`、`filteredCount`、`returnedCount`、`emptyRecall`、`emptyResult`、`rerankDegraded`、`failureStage`、`status/errorType`、`latencyMs`（Span 实测） |
| `rag.read` | Span，父 `tool.read_document` | `readMode`(chunk/page)、`offset`、`limit`、`returnedChars`、`status/errorType/latencyMs` |
| `rag.task` | Worker 根 Span（独立 Trace） | `taskHash`、`action`、`attemptNumber`、`retryCount`、`fileType`、`fileSizeBytes`、`pageCount`、`segmentCount`、`parseMethod`、`parseRoute`、`parsexReason`、`parsexPolls`、`parsexPollMs`、`chunkCount`、`embeddingBatches`、`cachedChunks`、`queueWaitMs`、`claimMs`、`parseMs`、`chunkMs`、`embedMs`、`checkpointMs`、`ensureCollectionMs`、`indexMs`、`upsertMs`、`pgSaveMs`、`uploadToReadyMs`、`processMs`、`durationMs`、`failureStage`、`status/errorType` |
| `rag.parse/chunk/collection/embed/index/save/delete` | Worker 子 Span | 对应阶段耗时/数量/解析方法/路由原因/批次数/失败状态；Embedding 批量内部仅聚合 `embeddingBatches/embeddingMs/checkpointMs` |
| `context.compress` | Span，父 `growagent.run` | `historyMessages`、`keptMessages`、`historyTurns`、`keptTurns`、`compressed`、`triggerReason`、`charsBefore`、`charsAfter`、`summaryChars`、`contextBoundary`、`status/errorType/degraded` |
| `memory.read/update/compress` | Span，父根/`memory.update` | read：`hasExisting/memoryChars`；update：`charsBefore/charsAfter/changed/changedFiles/profileChars/progressChars/calls/deletedLines/conflict`；compress：`charsBefore/charsAfter`；根增加 `memoryUpdateMs` |
| Wiki 工具统计 | 复用 Tool Span | `wikiOperation/wikiChanged/wikiVersionUpdated/wikiIndexUpdated/wikiPersistOk/wikiDeferred/wikiErrorCode`；根计数 `wikiCreates/wikiUpdates/wikiReads/wikiFailures/wikiPersistFailures/wikiDeferredBackfills/wikiAutoSave` |
| `citation.validate` | Span，父根 | `citationEvidenceCount/citationCandidateCount/citationValidCount/citationInvalidCount/citationRemovedCount/noAnswer/status/latencyMs` |
| 外部化与上下文输入 | 复用 Tool Span / 根计数 | `externalized/originalChars/firstReturnedChars/externalizedChars/saveMs/saveFailed`、`externalizedCalls`、`evidencePageReads`；根 `inputFilterCalls/summaryInjected/memoryInjected/attachmentsInjected/contextCompressOutcome/contextBoundary` |
| 复用 | 未新建 | `llm.summary`、`llm.memory` Generation、`budget.finish()` 的调用/Token/Receipts、`RAG search_documents` 的 5 项耗时、`Memory stats["update"]`、`RunHooks` Agent/Tool Span、现有根 `runId/sessionHash/modelCalls/toolCalls/searchCalls/tokens` |

控制粒度：每个 Run 新增 1~4 个业务 Span（压缩、Memory、引用各 1，RAG 每次检索 1）；Worker 每次尝试 1 根 + 最多 6 子 Span；Memory/ParseX/Embedding 批处理和轮询只聚合计数/总时长。

## 4. RAG 检索实际执行树（真实云端，Trace `99a22f48…` 场景 E）

```text
growagent.run [AGENT] completed  (modelCalls=3, toolCalls=1, searchCalls=1, totalTokens=42)
├─ router [SPAN] ok
│  └─ llm.router [GENERATION] ok
├─ agent.learning [AGENT] completed
│  ├─ llm.learning [GENERATION] ok
│  ├─ tool.search_knowledge [TOOL] ok
│  │  └─ rag.search [SPAN] ok
│  │     latencyMs=2584, ragBackend=cloud_zilliz, scopeKind=all,
│  │     retrievalMode=hybrid_rrf, topK=5, candidateK=20, rrfK=60,
│  │     embeddingMs=1091, collectionCheckMs=1362, searchMs=120,
│  │     validationMs=9, rerankMs=0,
│  │     candidateCount=2, validatedCount=2, filteredCount=0, returnedCount=2,
│  │     emptyRecall=false, emptyResult=false, rerankDegraded=false
│  └─ llm.learning [GENERATION] ok
└─ citation.validate [SPAN] ok  (citationEvidenceCount=2, candidate=0, valid=0, invalid=0)
```

- 指定附件检索（场景 F）：`scopeKind=attachments, scopeDocumentCount=1, topK=3, candidateCount=1, validatedCount=1, returnedCount=1, embeddingMs=328, searchMs=67, validationMs=7, latencyMs=403`；`scopeKind/count` 与真实 `document_ids` 范围一致。
- 空召回 + 引用校验（场景 G）：`emptyRecall=true, emptyResult=true, candidateCount=0, returnedCount=0`；`citation.validate` 记录 `candidate=1, invalid=1, removed=1, valid=0`，回答中伪造引用被移除。
- 失败/降级由自动化测试覆盖：embedding 异常记录 `failureStage=embedding` 且 `errorType` 为安全类名；validation 异常记录 `validation`；rerank 失败记录 `rerankDegraded=true` 并降低为 `hybrid_rrf`；空召回不记为失败。
- 工具结果外部化在真实云端场景中测试数据较短（100/65 字符 < 360 预览阈值），因此 `externalized=false`、`originalChars=firstReturnedChars`；长文本触发场景由自动化测试与受控 API 基准覆盖（单测验证 `externalized=true`、`firstReturnedChars=64`、`externalizedChars=originalChars-firstReturnedChars` 且 `saveMs/saveFailed` 存在）。

## 5. Worker 文档入库实际执行树（真实服务）

真实文本 PDF 本地解析（H）：`rag.task [SPAN] completed` → `rag.parse`（`parseMethod=local_pdf, parseRoute=local, parsexReason=none, parsexPolls=0, pageCount=1, parseMs=82`）→ `rag.chunk`（`chunkCount=1, chunkMs=1398`）→ `rag.collection`（`ensureCollectionMs=4575`）→ `rag.embed`（`embeddingBatches=1, cachedChunks=0, embedMs=1078`）→ `rag.index`（`upsertMs=730`）→ `rag.save`（`pgSaveMs=18`）。根：`status=completed, durationMs=7902, queueWaitMs=3090, claimMs=8, uploadToReadyMs=10977, fileType=pdf, fileSizeBytes=640`。

真实图片 ParseX 入库（I）：同样七节点树；`fileType=png, fileSizeBytes=20186, parseRoute=parsex, parseMethod=parsex, parsexReason=image_ocr_required, parsexPolls=2, parsexPollMs=2678, parseMs=7319, chunkMs=1281, embedMs=1185, indexMs=716, pgSaveMs=16, durationMs=11948, queueWaitMs=3054, uploadToReadyMs=14989`。真实百炼 `text-embedding-v4` 写入专用 Zilliz 集合，并由后续真实检索命中（E 返回 2 条、F 返回 1 条）。

失败重试与恢复（J，controlled_mock；真实 Langfuse/PG，外部向量写入模拟一次失败）：

```text
rag.task [SPAN] retry_scheduled  (attemptNumber=1, retryCount=0, failureStage=index_write, errorType=RuntimeError)
├─ rag.parse [SPAN] ok (local_txt)
├─ rag.chunk [SPAN] ok (chunkCount=1)
├─ rag.collection [SPAN] ok
├─ rag.embed [SPAN] ok (embeddingBatches=1)
└─ rag.index [SPAN] failed (errorType=RuntimeError)

rag.task [SPAN] completed  (attemptNumber=2, retryCount=1, 同一 taskHash，不同 Trace ID)
├─ rag.parse / rag.chunk / rag.collection / rag.embed / rag.index / rag.save ok
```

删除任务走 `rag.delete` 子 Span。原有可靠性机制未改动：advisory lock 防并发、`generation` 校验阻止失效任务发布、`fail()` 仍按永久/瞬时错误区分重试与最终失败、ParseX 临时文件清理与 `rag_temp_files` 补偿表保留；Langfuse SDK 异常仅被观测层捕获，Worker 处理结果与状态不受影响（单测覆盖监控 SDK 抛异常仍完成入库）。

## 6. 多模块综合对话实际执行树（真实云端，Trace `718c3d86…` 场景 K）

```text
growagent.run [AGENT] completed  (modelCalls=4, toolCalls=2, searchCalls=1, totalTokens=70,
                                   wikiCreates=1, memoryUpdateMs=68, inputFilterCalls=3,
                                   contextCompressOutcome=skipped_turns)
├─ router [SPAN] ok
│  └─ llm.router [GENERATION] ok
├─ memory.read [SPAN] ok (memChars=0, hasExisting=false)
├─ agent.learning [AGENT] completed
│  ├─ llm.learning [GENERATION] ok
│  ├─ tool.search_knowledge [TOOL] ok (externalized=false, originalChars=100, saveFailed=false)
│  │  └─ rag.search [SPAN] ok (candidateCount=2, returnedCount=2, embeddingMs=1033, searchMs=83)
│  ├─ llm.learning [GENERATION] ok
│  ├─ tool.write_file [TOOL] ok (wikiOperation=create, wikiChanged=true, wikiVersionUpdated=true, wikiPersistOk=true)
│  └─ llm.learning [GENERATION] ok
├─ citation.validate [SPAN] ok (evidenceCount=2, candidate=1, valid=1, invalid=0, removed=0)
├─ memory.update [SPAN] updated (changed=true, changedFiles=2, charsAfter=26)
└─ llm.memory [GENERATION] ok
```

上下文压缩场景 B（第 3 轮触发）：`context.compress [SPAN] ok, historyMessages=4, historyTurns=2, keptMessages=2, keptTurns=1, charsBefore=379, charsAfter=21, summaryChars=21, compressed=true, triggerReason=history_window_exceeded, latencyMs=46`；同一根下复用既有 `llm.summary [GENERATION]`，根记录 `contextCompressOutcome=triggered_ok, contextBoundary=2, summaryInjected=true`。未触发轮次无压缩 Span，仅根记录 `skipped_turns/skipped_chars`。

Memory 场景 C：`memory.read`（latency 3ms, hasExisting=false）→ `memory.update`（updated, changed=true, changedFiles=2, charsBefore=0, charsAfter=26, calls=1, latency 82ms）→ `llm.memory [GENERATION]`；根 `firstResponseMs=145, answerReadyMs=145, savedMs=155, durationMs=243, memoryUpdateMs=82`，Memory 后处理不污染首响应/保存时间指标。

## 7. 自动化测试结果

- 命令：`POR_TEST_DATABASE_URL=postgresql+psycopg://postgres:***@127.0.0.1:55433/postgres .venv/Scripts/python.exe -m pytest -q`
- 结果：**128 passed, 4 skipped**（既有跳过项为环境依赖条件）；Phase 05.1 既有 `tests/test_observability.py` 全部通过并新增 Wiki 延迟补写/引用校验集成用例；新增 `tests/test_business_observability.py` 9 项：
  - 监控关闭时全部业务 helper 为安全空操作；
  - RAG `rag.search/rag.read` 层级、字段、失败阶段、隐私标记、工具外部化元数据；
  - `search_documents` 模式/计数/空召回/rerank 降级/失败阶段；
  - 上下文压缩成功/跳过/降级与无 Tokenizer/字符口径；
  - Memory 读取/更新/压缩、`memoryUpdateMs`、无内容泄漏；
  - 输入构造计数与引用校验；
  - Worker 真实 PostgreSQL 入库 Trace、失败重试、同 `taskHash` 不同 Trace、字段/内存/隐私、监控 SDK 抛异常不阻断入库；
  - Wiki 工具 Span 元数据与根计数（创建/读取/失败）、无路径/标题/正文泄漏。
- `ruff check src scripts tests experiments`：通过；`uv lock --check`：通过（未新增依赖）。
- Docker 镜像 `growagent:phase05.2-test` 构建成功（613,165,701 bytes）。

## 8. 真实云端验证结果

- 环境：US 区 `https://us.cloud.langfuse.com`，环境标签 `phase05-2-verify`，SDK `5.3.0`；真实百炼 Embedding `text-embedding-v4`、ParseX、Zilliz Cloud 专用集合、独立本机 PostgreSQL 测试库。命令：
  `set -a; source .env.cloud-rag; source .env.langfuse-verify; set +a; python scripts/verify_phase05_2_cloud.py --output experiments/phase05_2_observability/cloud_verify.json --readback-deadline-s 90`
- 结果：`outcome=completed`，**10/10 对话 Trace、3/3 Worker Trace（J 含 2 次尝试共 2 条 Trace）全部通过**，共回读 **113 个 Observation**；`all_passed=true`；临时数据库/专用 Zilliz 集合/工作区/补丁目录全部清理成功。
- 场景与执行方式（真实 vs 模拟明确区分）：

| 场景 | 执行方式 | 验证要点 |
| --- | --- | --- |
| A 普通学习对话 | **real_model**（真实 `qwen-flash`） | 6 obs；根指标与 Token 对账；无敏感泄漏 |
| B 多轮长会话触发压缩 | controlled_mock（真实 PG/文件系统/Langfuse） | 3 轮均通过；第 3 轮 `context.compress` 字段齐全，复用 `llm.summary` |
| C Memory 读取和更新 | controlled_mock 模型响应（真实文件 Memory + Langfuse） | `memory.read/update/llm.memory`；`changed=true`；`memoryUpdateMs=82` |
| D Wiki 写入及读取 | controlled_mock（真实文件 Workspace/PG/Langfuse） | `tool.write_file/read_file` 元数据与根计数（creates=1, reads=1, failures=0） |
| E 个人资料全库检索 | controlled_mock 工具调用（**真实** Embedding/Zilliz/PDF 入库） | `rag.search` 实际指标、2 条命中、真实检索成功 |
| F 指定附件检索 | controlled_mock（**真实** Embedding/Zilliz） | `scopeKind=attachments, scopeDocumentCount=1`，仅附件命中 1 条 |
| G 空召回与引用校验 | controlled_mock（真实 Zilliz 空用户） | `emptyRecall/emptyResult=true`，伪造引用 `invalid=1, removed=1` |
| H 普通文本 PDF 本地解析入库 | **real_service**（实际 Worker 子进程） | 真实本地 PDF 解析、百炼 Embedding、Zilliz 写入、PG ready；`parseRoute=local, parseMethod=local_pdf` |
| I 扫描件/图片 ParseX 入库 | **real_service**（实际 Worker 子进程） | 真实 ParseX 上传/提交/轮询（2 次轮询）、Embedding、Zilliz；`parseRoute=parsex, parsexReason=image_ocr_required` |
| J Worker 失败重试与恢复 | controlled_mock 外部向量写入（真实 PG/Langfuse；两次尝试） | 第一次 `retry_scheduled, failureStage=index_write`；第二次 `completed`；同 `taskHash`/不同 Trace ID/attempt 1→2 |
| K 多模块综合对话 | controlled_mock（真实 RAG/Zilliz/Memory/Wiki/引用） | 14 obs 综合树；模型/工具/搜索计数与 Token 一致；Wiki/Memory/引用均出现 |
| L 监控服务不可达 | controlled_mock（Langfuse 不可达 `127.0.0.1:9`，timeout=1） | HTTP 200 / `business_ok=true` / 答案正常 / 总耗时 173.137 ms |

- **验证环境说明（重要且如实披露）**：本次验证窗口内 US 区 OTLP 网关对 SDK 默认附加请求头组合出现长挂起（同一序列化载荷仅保留 Basic Auth + `x-langfuse-ingestion-version: 4` 时稳定 1.5–2.8 秒接收并可回读）。验证脚本仅在**验证进程及 Worker 验证子进程**内移除冗余 `x-langfuse-public-key/x-langfuse-sdk-name/x-langfuse-sdk-version` 请求头，并加大验证专用重试预算；SDK 序列化、三层 privacy/mask、重试包装、Trace/Span 结构与回读全部真实使用。**生产代码与默认 SDK 行为未做任何修改**；Phase 05.1 曾以默认头完整通过，当前挂起疑似云端网关时段性异常，列为第 10 节部署前核查风险。

## 9. 隐私检查结果

- 三层保护均生效：数据产生侧 `_clean_metadata` 白名单（新增字段全部枚举/整型/布尔/匿名哈希）、SDK `mask`、导出前 `mask_otel_spans`（仅保留白名单 observation/trace 属性与 metadata）。
- 唯一敏感标记覆盖：文档内容/文件名/标题、RAG 问题与检索结果、Memory 消息与答案、Wiki 路径/标题/正文、上下文/历史消息、答案、API token、Langfuse secret、DashScope key 等 21 项。
- 云端 10 条对话 Trace + 3 个 Worker Trace、113 个 Observation 回读：`leaked_markers_count=0`、`io_present_count=0`（全部 `input/output` 为空）、`unexpected_metadata_keys=[]`；额外检查所有 Span 的 metadata 均落在扩展白名单内。
- 本地单测额外验证：异常消息（不记录 `str(exc)`，仅安全类名）、SQL/代码/SDK 异常、并发同名工具、Agent-as-Tool、取消/预算超限、Worker SDK 异常等无泄漏与无未结束节点。

## 10. 三组性能与内存对照

### API（固定 Mock 响应，排除模型与 RAG 网络波动；各组预热 5 次、正式 30 次，交替轮转；本地 OTLP 接收器统计上报）

| 指标 | A 关闭监控 | B Phase 05.1 基线（`f0609e5` 独立 worktree） | C Phase 05.2 完整业务追踪 |
| --- | --- | --- | --- |
| Run P50 / P95 (ms) | 294.702 / 324.402 | 299.952 / 353.746（P50 +1.781%） | 303.064 / 338.173（**P50 +2.837%**） |
| 首响应 P50 / P95 (ms) | 226.885 / 251.744 | 231.092 / 274.758（+1.854%） | 235.177 / 267.751（+3.655%） |
| RAG 检索 P50 / P95 (ms) | 10.743 / 11.074 | 10.677 / 11.292 | 10.804 / 11.127 |
| 模型/工具/搜索调用 | 4 / 2 / 1 | 4 / 2 / 1 | 4 / 2 / 1 |
| HTTP 快照 Token | 48 | 48 | 48（根含 Memory 后处理 60） |
| 单次 Run Observation 数 | 0 | 10.0 | 14.0 |
| 单次 Run 上报字节 | 0 | 786.37 | 1152.10 |
| 启动耗时 (ms) | 3933.5 | 5777.0 | 7183.2 |
| 空闲 / 峰值 / 结束 RSS (MiB) | 173.28 / 177.13 / 177.13 | 189.11 / 193.91 / 193.77 | 190.12 / 194.60 / 194.60 |
| OTLP 实测 | 0 | 7 批 / 300 span / 23,591 B | 7 批 / 420 span / 34,563 B |

结论：受控负载下 Phase 05.2 相对关闭监控 Run P50 增幅 **2.837% < 5% 目标**；相对 Phase 05.1 基线仅增加约 +1.0%（+3.1ms，新增 4 个业务 Span）。模型/工具调用次数与 Token 计量完全一致；RSS 峰值较 OFF +17.47 MiB、较基线 +0.69 MiB；启动时间一次性增加约 +1.4s（相对基线）。上报量 +46%（+365.7 B/run）。

### Worker（真实 PG/解析/分块 + 固定延迟模拟 Embedding/向量写入；每文档独立子进程；预热 2 + 正式 8）

| 指标 | A 关闭监控 | B Phase 05.1 基线 | C Phase 05.2 |
| --- | --- | --- | --- |
| 文档处理 wall P50 / P95 (ms) | 2993.2 / 3461.1 | 2869.5 / 2934.8 | 5275.1 / 5457.8 |
| 峰值 RSS P50 / max (MiB) | 129.95 / 130.62 | 129.46 / 130.42 | 152.93 / 154.39 |
| 单文档 Observation 数 | 0 | 0 | 7.0 |
| 单文档上报字节 | 0 | 0 | 1252.25 |
| 入库成功率 | 100%（8/8） | 100%（8/8） | 100%（8/8） |

结论：Worker 内存增加约 +23.8 MiB（+18.2%），仍远低于 320 MiB 限额；所有任务在 OFF/基线/观测三组均保持 ready，无重复执行/租约异常。**需如实说明**：`serve` 当前对每个任务启动新子进程，开启监控后每个子进程需导入 Langfuse SDK 并初始化客户端（+约 2.3 秒/文档；真实服务验证 H/I 内部处理 7.9/11.9 秒，整体可接受但已记录）。未为基准给生产代码增加多套开关；A/C 用当前代码 + 环境开关，B 用独立基线 worktree。

## 11. 容器资源限制验证与部署评估

- 配置沿用任务给定生产限额：API 512 MiB（2 CPU）、Worker 320 MiB（1 CPU）、PostgreSQL 256 MiB（2 CPU），镜像 `growagent:phase05.2-test`（Docker 构建成功）。注：仓库 `deploy/compose.yaml` 中 Worker 历史 `mem_limit` 为 448m；本次按任务给定 **320 MiB** 做了更严格验证，未改动该部署文件限额。
- 实测（`experiments/phase05_2_observability/container_smoke.json`）：API OFF 3 次真实 `qwen-flash` 对话均 200/completed，峰值 128.8 MiB；API ON 同样 3 次全部成功，峰值 148.2 MiB（+19.4 MiB）；Worker ON 完成 1 份文档并 ready（含 Langfuse 初始化），峰值 136.4 MiB；PG 256 MiB 限额运行正常；**全部 `OOMKilled=false`**；本地 OTLP 接收 19 个 Span。
- 与真实 ECS 环境区别：Windows Docker 只验证了单容器 memory/cpu 上限与轻量业务负载，未完整模拟 2C2G 整机多容器并发、持续负载、断网恢复与宿主机内存竞争；Phase 05.1 曾验证 512 MiB 容器无 OOM，本阶段延续该边界。**尚未验证**：真实生产 2C2G 主机长期运行、Langfuse 断网恢复后的批量队列行为（本地单元测试已覆盖有限重试预算/关闭超时）。

## 12. 单次运行 Observation 数量与上报量

| 场景 | Observation 数 | 说明 |
| --- | --- | --- |
| 普通对话（A 真实 / 基准里每次） | 6（真实 A）；基准 C 综合负载 14/run | 基准含 router/agent/3×llm/2×tool/rag/memory/citation 等 |
| 多轮压缩触发轮（B3） | 8 | 新增 `context.compress` + 既有 `llm.summary` |
| Memory 读取与更新（C） | 9 | 新增 `memory.read/update` 与 `llm.memory` |
| Wiki 写+读（D） | 10 | 复用 `tool.write_file/read_file`，未新增 Span |
| RAG 全库/附件/空召回（E/F/G） | 9 / 9 / 9 | 新增 `rag.search` |
| 多模块综合（K） | 14 | 见第 6 节树 |
| Worker 单次尝试（H/I/J 每次） | 7 | 1 根 + 6 阶段子 Span；J 两次尝试共 13 |
| 上报量（受控 API 基准 C，本地 OTLP） | 1152.10 B/Run；14 obs/Run | B 基线 786.37 B / 10 obs；Worker C 1252.25 B/文档 / 7 obs |

## 13. 剩余风险与 Phase 05.3 部署建议

1. **Langfuse Cloud OTLP 网关时段性挂起**：验证窗口内 US 区网关对 SDK 默认附加头组合出现长挂起，验证脚本仅在验证进程移除冗余头后稳定；生产默认 SDK 头已由 Phase 05.1 验证通过。**部署前请在目标网络以默认 SDK 配置做一次小流量 smoke 与回读确认**；若仍复现，建议在 Phase 05.3 排查网关/网络出口（或评估正式地将冗余头配置化），不建议在业务代码中绕过 SDK。
2. **Worker 每任务子进程初始化成本**：开启可观测性后每个任务子进程约 +2.3s 启动/初始化，Worker 真实服务处理本身 8–12s；生产 `serve` 单并发下可接受，但需要评估批量入库吞吐影响；Phase 05.3 可考虑在保持进程隔离前提下优化 SDK 导入/初始化，或在容量规划中计入该成本。
3. **真实 2C2G 整机与持续负载未验证**：本阶段仅做容器限额冒烟与可控基准；Phase 05.3 部署前应在目标主机上做 512/320/256 MiB 限额下的持续负载、断网恢复、批量导出队列与峰值内存观察。
4. **验证覆盖说明**：A 为真实模型；B/C/D/E/F/G/K/L 的模型响应或外部向量写入为 `controlled_mock`，但 Langfuse Cloud、PostgreSQL、文件系统、RAG 检索（真实 Embedding/Zilliz）与 H/I Worker 服务均为真实；Memory 压缩（`memory.compress`）与 Wiki 结束补写成功/失败路径由自动化测试覆盖，未在真实云端单独触发，建议 Phase 05.3 在预发环境补一条真实 Memory 超限压缩用例。
5. **离线质量指标边界**：线上仅记录检索耗时、候选/过滤/返回数量、空召回与降级状态；空召回率、引用率不能替代 Recall@5/MRR，离线评测仍使用既有评测流程。
6. **生产默认行为**：`OBSERVABILITY_ENABLED=false` 默认关闭；Worker 已通过 compose/env 透传相同开关与 Langfuse 配置（默认关闭）；`OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS`、`LANGFUSE_TIMEOUT` 保持 Phase 05.1 默认语义。Phase 05.3 部署时请确认 Worker 环境显式传入/不传入对应变量，并按最小权限配置 Langfuse 凭据。

## 附：复现命令（凭据从本地忽略的 env 文件读取，禁止提交）

```bash
# 1) 测试与静态检查（本机一次性 PG 容器，仅监听 127.0.0.1:55433）
POR_TEST_DATABASE_URL="postgresql+psycopg://postgres:***@127.0.0.1:55433/postgres" \
  .venv/Scripts/python.exe -m pytest -q
.venv/Scripts/ruff.exe check src scripts tests experiments
uv lock --check

# 2) API 三组性能对照（A/C 当前代码，B 自动创建 f0609e5 独立 worktree）
.venv/Scripts/python.exe scripts/benchmark_phase05_2.py \
  --database-url "$POR_DATABASE_URL_LOCAL" --iterations 30 --warmup 5 \
  --output experiments/phase05_2_observability/api_benchmark.json

# 3) Worker 三组对照
.venv/Scripts/python.exe scripts/benchmark_phase05_2_worker.py \
  --database-url "$POR_DATABASE_URL_LOCAL" --iterations 8 --warmup 2 \
  --output experiments/phase05_2_observability/worker_benchmark.json

# 4) 真实服务/真实 Langfuse Cloud 验证（读本地忽略 env，不打印凭据）
set -a; source .env.cloud-rag; source .env.langfuse-verify; set +a
.venv/Scripts/python.exe scripts/verify_phase05_2_cloud.py \
  --output experiments/phase05_2_observability/cloud_verify.json --readback-deadline-s 90

# 5) 容器限额冒烟（需先 docker build -f deploy/Dockerfile -t growagent:phase05.2-test .）
.venv/Scripts/python.exe scripts/container_smoke_phase05_2.py \
  --image growagent:phase05.2-test \
  --output experiments/phase05_2_observability/container_smoke.json
```

脱敏实验数据：`experiments/phase05_2_observability/{cloud_verify,api_benchmark,worker_benchmark,container_smoke}.json`。
