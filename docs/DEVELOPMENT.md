# GrowAgent 开发指南

先按 [README](../README.md#运行完整对话) 启动本地服务。以下命令均从仓库根目录运行，示例使用相同的本地 Bearer Token。打开 [FastAPI 接口文档](http://127.0.0.1:8000/docs) 可查看请求和响应模型。

[资料检索](#启用个人资料检索) · [对话示例](#对话示例) · [执行与存储](#执行与存储) · [环境变量](#环境变量) · [文档入库](#文档入库) · [成长 Wiki](#个人成长-wiki) · [测试](#测试)

## 启用个人资料检索

先停止后端。在同一个终端中保留数据库、模型密钥和用户令牌配置。以下示例通过 Docker Compose 启动 Milvus，在本机运行 Docling、RapidOCR 和 BGE-M3。已有兼容的 Milvus 服务或 BGE-M3 模型时，可以跳过对应的启动或下载命令，并调整 URI 或路径。

```powershell
uv sync --locked --group rag
uv run --locked --group rag python -m experiments.rag.download_models --models bge-m3
docker compose -f experiments/rag/milvus.compose.yaml up -d
$env:POR_ENABLE_RAG = 'true'
$env:POR_RAG_MILVUS_URI = 'http://127.0.0.1:19530'
$env:POR_RAG_EMBEDDING_PATH = '.tmp/rag_models/bge-m3'
uv run --locked --group rag uvicorn por.api:app --host 127.0.0.1 --port 8000
```

- 等 Milvus 可用后，在「个人资料」上传一份测试文档。确认状态为 `ready`，再在对话中打开个人资料检索，提问并核对引用。之前在关闭检索时上传的文件可通过[重新处理接口](#文档入库)建立索引。
- 后续启动也要带 `--group rag`，避免 uv 同步环境时移除可选依赖。默认集合为 `grow_knowledge_v1`。Compose 将数据挂载到仓库的 `.tmp/milvus/`。重排序默认关闭，无需下载重排序模型。
- 首次解析 PDF 等格式可能需要下载 Docling 模型。已有完整缓存但访问模型仓库遇到代理错误时，可在启动前将 `HF_HUB_OFFLINE` 和 `TRANSFORMERS_OFFLINE` 设为 `1`，也可通过 `POR_RAG_DOCLING_ARTIFACTS` 指向本地模型目录。
- 联网检索独立于个人资料检索。在后端配置 `TAVILY_API_KEY` 和 `POR_ENABLE_TAVILY=true` 后重启。前端可按轮次关闭已启用的检索工具。

## 对话示例

在另一个 PowerShell 窗口发起请求。每次发送新消息生成一个 UUID，网络重试沿用原来的 `request_id`。

```powershell
$api = 'http://127.0.0.1:8000'
$headers = @{ Authorization = 'Bearer local-development-token' }
$session = Invoke-RestMethod -Method Post -Uri "$api/sessions" -Headers $headers
$body = @{
    session_id = $session.session_id
    request_id = [guid]::NewGuid().ToString()
    message = '我是统计学专业大三学生，喜欢用篮球举例。请教我条件概率。'
    stream = $false
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$api/chat" -Headers $headers -ContentType 'application/json;charset=utf-8' -Body $body
```

| 方法与路径 | 行为 |
| --- | --- |
| GET /health | 服务存活检查 |
| POST /sessions · GET /sessions | 创建或列出自己的会话 |
| GET /sessions/{session_id}/history | 返回每轮用户消息与最终答复 |
| DELETE /sessions/{session_id} | 清理会话、SDK 原文、Run 与原文引用，保留跨会话记忆 |
| POST /chat | 必填 session_id、request_id、message。可选 stream，默认 false。支持 options 和 attachments，拒绝未定义字段 |
| GET /runs/{run_id} | 查询执行状态、路由、最终 Agent、耗时与用量 |

普通响应含 `run_id`、`session_id`、`status`、`route`、`agent`、`answer`、`usage`、`elapsed_ms`。同一会话忙或重复提交返回 409，已记录的重复请求附原 Run ID，失败后主动发起新请求需新 ID。其他用户的资源返回 404。

`stream=true` 时响应为 SSE。按顺序消费 `start`、`agent`、`tool`、`delta` 及最终的 `done` 或 `error`。将 `delta.text` 追加到当前预览，若模型在工具调用前发了过渡语，收到 `reset` 时清空预览。用 `done.answer` 替换预览，避免重复追加。子任务仅报告工具状态。断开时取消执行并结算已准入调用。已提交的对话可查历史，无事件重放。

### 会话、引用与记忆接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /runs/{run_id}/references` | 按 Run 查询真实证据：返回 `items`（`id/kind/title/snippet/locator/url/document_id/chunk_id/cited/status`）、`cited_count`、`retrieved_count`、`invalid_citations`；严格校验 Run 归属，区分「回答实际引用」与「本轮检索未引用」 |
| `PATCH /sessions/{session_id}` | 服务端重命名会话，请求 `{ "title": "1-80 字符" }`；`GET /sessions` 返回 `title`；首轮成功回答后按首条用户消息生成默认标题，旧会话访问时回填 |
| `GET /capabilities` | 返回 `retrieval.personal / retrieval.web` 等服务端真实能力，前端据此展示检索开关可用状态 |
| `GET /memory/files` | 返回 `profile.md` 与 `progress.md` 的 `content/version/updated_at` |
| `PUT /memory/files/{profile\|progress}` | 请求 `{ content, expected_version }`；校验版本与字符上限，复用用户级写锁与原子替换 |
| `DELETE /memory/files/{profile\|progress}?version=...` | 仅清空指定记忆文件，不影响另一份文件与历史对话正文 |

- `POST /chat` 支持可选字段 `options.retrieval.{personal,web}` 与 `attachments`（已上传文档 ID 列表），仍为 `extra=forbid`；未传 `options` 的旧客户端保持默认行为。开关作用于实际工具注册（主 Agent、Handoff、委派子 Agent 共用同一工具列表）并在工具函数内二次校验，同时按开关动态调整提示词；Memory 与 Wiki 不受该开关影响。
- `GET /sessions/{id}/history` 返回每条消息的稳定 `id` 与已提交轮次的 `run_id`；`GET /runs/{run_id}` 返回 `trace`（真实 Agent/工具步骤）、`citations`、`attachments`、`wiki_updates`、`usage`。失败/取消的 Run 不会写入历史消息绑定。
- Wiki 写入成功后立即记录到 `por_app.growth_wiki_changes`（路径、标题、类型、版本、时间）；即使 Run 后续失败或取消，已写出的文件变更记录仍保留。Wiki 读取接口返回完整文件内容（受 `POR_FILE_MAX_BYTES` 限制），编辑时标题/摘要/标签与正文一并保存并校验版本；Agent 文件工具仍保留原有 6000 字符分页上限。

## 执行与存储

1. [API](../src/por/api.py) 解析身份。[会话存储](../src/por/sessions.py) 用独占 PostgreSQL 连接和非阻塞 advisory lock 拒绝同一会话的并发写入。连接使用 NullPool，关闭时释放会话锁。请求唯一键先提交。SDK 的增量写入、摘要边界与 Run 成功状态共用外层事务，异常或取消时回滚对话，另存失败状态和回执。
2. [Router](../src/por/agents.py) 用独立、无工具、无 Session 的结构化调用分类，只发送当前消息、上轮用户与最终答复各最多 800 字及上次路由。单一意图直接从 Learning 或 Career 启动，其他情况及分类失败从 Manager 启动。一次 Run 至多一次原生 Handoff。复合任务由 Manager 调用两个原生 `Agent.as_tool()`，可同轮并行。每个专业最多委派一次，子任务无 Handoff 和独立会话。父会话保存正常的工具调用与返回配对。
3. [长期记忆](../src/por/memory.py) 为每个用户维护 `memory/profile.md` 与 `memory/progress.md`。分类完成后读取一次快照，作为低优先级参考消息注入业务 Agent 的模型输入；Router 不加载长期记忆。回答成功提交后，由系统调用一次 qwen-flash 合并、纠正或删除记忆，业务 Agent 不能写 Memory。更新失败只记录原因，不丢弃已提交回复。Handoff 与 `Agent.as_tool()` 共享同一份 Run 快照，避免重复注入。
4. [上下文压缩](../src/por/agents.py) 参考 [OpenAI Session Cookbook](https://developers.openai.com/cookbook/examples/agents_sdk/session_memory)。在 Run 边界对未压缩原文的 JSON 字符数判阈值，从用户消息处分割完整轮次，只把旧摘要与新增的早期轮次交给摘要模型。空结果、截断或异常均保留原边界。同步 `session_input_callback(history, new)` 只裁剪，`call_model_input_filter(data)` 将摘要和记忆作为独立、低优先级的参考消息插入模型输入。数据库保留完整 SDK 原文。
5. [运行入口](../src/por/chat.py) 使用 [OpenAI Agents SDK](https://developers.openai.com/api/docs/guides/agents/sdk) 的 Runner.run 与 Runner.run_streamed。[Hooks](../src/por/harness.py) 记录交接与工具事件。Tavily、[MCP](../src/por/plugins.py) 的完整输出写入 PostgreSQL。L1 默认返回预览，read_evidence 按字符分页，仅允许读取同一身份、会话和当前 Run 取得的引用。交接时重置已展示页，委派时独立跟踪。跨轮引用不可用，需要重新检索。文件工具自身限制单次输出大小，直接返回分页结果，不进入 L1 原文表。
6. [预算](../src/por/budget.py) 在同一执行进程内由全 Run 共享。asyncio.Lock 保护准入和结算。Router、业务、子任务、摘要均计模型次数。委派和实际原文读取计工具次数，Tavily、MCP 与文件工具同时计工具次数，搜索另计搜索次数。Handoff 是控制权转移。[模型](../src/por/models.py) 分别从普通响应原始用量和流式终止事件读取 Token。阈值只约束结算后的新准入，在途调用可能越过阈值。回执在 Run 结束时整体持久化。无返回的用量标为未知，部分已知时汇总仅代表已知部分。提交后的 Memory 更新使用 `Budget.auxiliary` 单列模型回执，计入 Token 与耗时，但不增加业务模型调用计数。

### 数据库初始化

`por_app.growth_messages`（可见消息与 Run 绑定）与 `por_app.growth_wiki_changes`（Run 级 Wiki 真实变更），由 `metadata.create_all` 自动创建；已有表新增列由 `src/por/db.py: ensure_columns()` 幂等执行 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`（`growth_sessions.title`、`growth_runs.citations/trace/attachments`），在首次会话请求时自动执行，无需手工迁移，也不修改 SDK 内部表结构。

| 位置 | 内容 |
| --- | --- |
| por_app.growth_sessions | 归属、最后路由、滚动摘要和 SDK 消息边界 |
| por_app.growth_runs | 唯一请求键、执行状态、路由、耗时与 JSONB 调用回执 |
| por_app.growth_evidence | 本轮工具原文，随 Run 级联删除 |
| public.grow_sdk_sessions · public.grow_sdk_messages | SDK SQLAlchemySession 管理的原始会话 |
| por_app.knowledge_documents | 原有知识文档，独立管理 |

服务复用同一个 PostgreSQL。SDK 用 asyncpg，知识资产、工具原文用 psycopg。长期记忆保存在服务进程可访问的用户工作空间目录。pgvector 扩展仍供历史 Mem0 实验使用，生产启动不依赖它。

### 用户工作空间与文件工具

工作空间根目录由 `POR_WORKSPACE_DIR` 指定，默认 `.workspace`，已加入 Git 忽略。每个用户一个独立目录：

```text
.workspace/
  users/<user_id>/
    settings.json  # Wiki 自动沉淀开关
    memory/
      profile.md    # 稳定背景、长期目标、稳定偏好、知识基础
      progress.md   # 学习与项目进度、近期计划、待解决问题
    wiki/           # 业务 Agent 可读写的 Markdown 页面与程序维护的 index.md
    documents/      # 由知识资产服务管理的原始资料
```

`user_id` 来自 Bearer 认证，不接受工具参数。简单标识直接作为目录名，其他标识使用确定性哈希名，避免 `..` 或 Windows 保留名。Memory 只由系统更新逻辑维护；业务 Agent 可以读 `memory/` 和 `wiki/`，只能写 `wiki/`。`documents/` 不开放给通用文件工具，原始资料只能通过 RAG 工具访问，上传、删除、替换由知识资产服务完成。

| 工具 | 行为 |
| --- | --- |
| list_files | 列出 `memory/`、`wiki/`，不跟随符号链接 |
| search_files | 按关键词匹配文件名与文本行，限制返回数量与单文件大小 |
| read_file | 按字符偏移分页读取 UTF-8 文本，返回 `version` |
| write_file | 仅在 `wiki/` 创建页面；程序校验/补充 YAML 元数据并刷新索引 |
| edit_file | 仅在 `wiki/` 修改页面，必须携带最近一次 `read_file` 的 `version` |
| search_knowledge | 在当前用户范围内执行 Dense + BM25 + RRF 混合检索，返回真实文档、Chunk 与来源位置 |
| read_document | 按文档与 Chunk 或字符偏移回查原文，写入当前 Run 的证据范围 |

写入使用用户级 asyncio 锁与工作空间锁文件串行化，Windows 与 Linux 共用同一实现；锁文件带超时清理，只保证单机或共享本地文件系统上的尽力互斥，不是分布式锁。文件先写同目录临时文件并 `fsync`，再 `os.replace` 原子替换。版本不匹配时返回错误，不覆盖新内容。路径必须是相对路径，拒绝绝对路径、`..`、反斜杠、越权目录和符号链接。单文件默认上限 256 KiB，单次读取默认 6000 字符，搜索结果默认 20 条。

### 环境变量

浏览器只使用应用 Bearer Token。模型和搜索服务密钥仅保存在后端环境中。每个用户应分配不同的令牌，长度为 16 到 256 个非空白 ASCII 字符。

| 变量 | 默认值或要求 |
| --- | --- |
| POR_DATABASE_URL · POR_API_TOKENS | 必填，见 [启动示例](../README.md#运行完整对话) |
| POR_PROVIDER · POR_MODEL | dashscope · qwen-plus。也保留 deepseek、volcengine 连接，分别读取 DEEPSEEK_API_KEY、ARK_API_KEY |
| POR_ROUTER_MODEL · POR_SUMMARY_MODEL | DashScope 默认均为 qwen-flash，其他服务默认各自基础模型 |
| POR_REQUEST_TIMEOUT_SECONDS | 90 |
| POR_ENABLE_MEMORY · POR_MEMORY_MODEL | true · qwen-flash。Memory 更新单独使用 DashScope 兼容接口 |
| POR_MEMORY_PROFILE_CHARS · POR_MEMORY_PROGRESS_CHARS | 6000 · 8000。超限时先压缩，仍超限则保留旧文件并记录失败 |
| POR_WORKSPACE_DIR | .workspace。所有 API 进程需共享同一目录 |
| POR_FILE_MAX_BYTES · POR_FILE_READ_CHARS | 262144 · 6000 |
| POR_FILE_SEARCH_RESULTS · POR_FILE_LIST_LIMIT | 20 · 200 |
| POR_ENABLE_RAG | true。关闭后不注册个人资料工具，文档仍可上传但不会解析索引 |
| POR_RAG_EMBEDDING_PATH · POR_RAG_EMBEDDING_MODEL | .tmp/rag_models/bge-m3 · BAAI/bge-m3 |
| POR_RAG_MILVUS_URI · POR_RAG_COLLECTION | http://127.0.0.1:19530 · grow_knowledge_v1 |
| POR_RAG_TOP_K · POR_RAG_CANDIDATE_K · POR_RAG_RRF_K | 5 · 20 · 60。返回数量与召回候选独立配置 |
| POR_RAG_RERANKER_ENABLED · POR_RAG_RERANKER_PATH | false · .tmp/rag_models/bge-reranker-v2-m3 |
| POR_RAG_CHUNK_MAX_TOKENS · POR_RAG_EMBEDDING_MAX_LENGTH | 480 · 512 |
| POR_RAG_DEVICE · POR_RAG_EMBEDDING_BATCH_SIZE | cpu · 8 |
| POR_WIKI_AUTO_SAVE | true。用户级 `settings.json` 可覆盖，API 为 `/wiki/settings` |
| POR_RECENT_TURNS · POR_SUMMARY_THRESHOLD_CHARS | 4 · 12000 |
| POR_MAX_MODEL_CALLS · POR_MAX_TOOL_CALLS · POR_MAX_SEARCH_CALLS | 32 · 16 · 8 |
| POR_TOKEN_LIMIT | 默认不设已结算 Token 阈值 |
| POR_ENABLE_TAVILY · POR_L1_ENABLED · POR_EVIDENCE_PREVIEW_CHARS | false · true · 360 |
| OBSERVABILITY_ENABLED | false。关闭时不导入 Langfuse SDK、不创建客户端，业务无观测开销 |
| LANGFUSE_PUBLIC_KEY · LANGFUSE_SECRET_KEY · LANGFUSE_BASE_URL | Langfuse Cloud 凭据与区域地址；仅在显式开启监控时使用，禁止提交真实密钥 |
| LANGFUSE_TRACING_ENVIRONMENT | development。Langfuse 环境标签 |
| LANGFUSE_TIMEOUT | 5（秒，1–60）。SDK 官方 OTLP HTTP 导出单批总预算（连接/读取及内置有限重试都受其约束）；导出在 SDK 后台线程执行，失败批次有限丢失，业务请求与 Worker 任务不等待网络 |
| OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS | 5。应用/Worker 关闭时在守护线程中有限等待最终 flush/shutdown，超时返回并丢弃未发送批次，不阻塞进程退出 |

Phase 05.1 采用 Langfuse Python SDK `5.3.0` 与现有 Harness/Budget/RunHooks 的手动旁路埋点，保留 OpenAI Agents SDK `tracing_disabled=True`。Phase 05.2 在同一统一模块中补充 RAG 检索（`rag.search`/`rag.read`）、Worker 文档入库独立 Trace（`rag.task` 及 parse/chunk/collection/embed/index/save 子步骤，按实际任务尝试生成 Trace 并以匿名 `taskHash` 聚合同一文档重试）、上下文压缩（`context.compress`）、Memory 读取/更新/压缩（`memory.read`/`memory.update`/`memory.compress`）、Wiki 工具与 Run 结束补写计数、引用校验（`citation.validate`）以及工具结果外部化统计；工具结果外部化等简单统计合并到已有工具 Observation，不新增数据库或监控服务。

Phase 05.3 将生产导出改为 SDK 官方公开配置：使用默认 OTLP 导出器与有界 BatchSpanProcessor 队列（默认 2048，满时丢弃并在限频日志中提示），以 `LANGFUSE_TIMEOUT` 限制单批连接/读取与内置重试总预算，移除对 SDK 私有导出器的包装与连接池清理；导出失败日志按 30 秒窗口限频。`flush()`/`shutdown()` 均在守护线程中执行且只等待有限时间，避免端点挂死阻塞 API/Worker 退出。Worker 监督进程（`serve`）持有一个常驻 Langfuse 客户端，每个任务子进程不再导入 SDK，而是通过标准输出以 `@@POR_TELEMETRY@@` 前缀发送经白名单清洗的阶段元数据（阶段起止、耗时、状态、安全错误类名）；监督进程据此生成 `rag.task` 与子 Span，保持每任务独立子进程隔离和内存释放。子进程不发送原始异常消息、文档正文、路径或标识。关闭监控、凭据缺失或 SDK 初始化失败时所有埋点降级为无操作，健康检查 `python -m por.rag.heartbeat` 仍只依赖标准库与本地心跳文件。

上报仅包含白名单指标与匿名化会话/任务哈希，不发送用户输入、模型回答、提示词、Memory/Wiki/RAG 原文、检索结果、工具参数/结果或原始身份；关闭监控或凭据缺失降级时业务不受影响。详情、隐私边界、测试结果与性能对照见 [Phase 05.1 可观测性实验报告](PHASE_05_1_OBSERVABILITY.md)、[Phase 05.2 业务模块可观测性报告](PHASE_05_2_OBSERVABILITY.md) 与 [Phase 05.3 生产适配与优化报告](PHASE_05_3_OBSERVABILITY.md)。

应用侧可在启动前把经信任的 `por.plugins.McpServer(name, url, token_env)` 元组赋给 `app.state.mcp_servers`。服务只按该列表发现并向业务 Agent 授权工具。凭据从指定环境变量读取。

Memory 更新调用失败会写入 Run 的 `usage.memory.update.error` 和服务日志，正常回答不受影响。清空记忆文件不会删除会话历史，删除会话也不会清空长期记忆。进程硬退出可能留下 running 记录或旧锁文件，锁文件超过两分钟后可被新写入清理。没有自动恢复。

## 个人知识资产与 RAG

个人资料按认证用户隔离。原始字节保存在 `users/<user_id>/documents/`，数据库记录归属、处理状态和派生 Chunk；Milvus 只是可重建的检索索引。

| `por_app.knowledge_documents` | 字段 |
| --- | --- |
| 归属与标识 | `document_id` 主键、`user_id`（旧冻结资料为 `NULL`） |
| 展示字段 | `title`、`category`、`organization`、`data_origin`（个人上传默认 `personal`/`synthetic`） |
| 原文 | `file_name`、`file_type`、`file_size`、`storage_path`（用户 documents/ 下的相对路径） |
| 内容指纹 | `sha256`。同一用户内唯一；不同用户可上传相同内容但互相不可见 |
| 处理状态 | `processing_status`（pending/processing/ready/failed）、`processing_error`、`chunk_count`、`indexed_at` |
| 解析与来源 | `parsed_text`、`metadata`（JSONB）、`source_url`、`is_seed` |
| 时间 | `created_at`、`updated_at`（带时区） |

`por_app.knowledge_chunks` 保存 Chunk 文本、文档内顺序、真实 locator（页码/区域/章节/字符区间）和 token 数。PostgreSQL 是文档状态与 Chunk 的权威来源；删除或处理失败的文档即使 Milvus 有残留向量，也不会被检索或回查返回。清理脚本见 `scripts/cleanup_rag_index.py`。

### 文档入库

上传后同步执行：

```text
上传 → 知识资产（SHA-256 去重、原文落盘）
     → Docling / RapidOCR → HybridChunker → BGE-M3
     → Milvus Dense + BM25 索引
     → PostgreSQL 状态 ready（任一步失败标记 failed 并记录原因）
```

支持 PDF、DOCX、PPTX、Markdown、TXT、JSON、PNG/JPEG。纯文本使用确定性解析；PDF/图片/Office/Markdown 使用 Docling，PDF 与图片启用 RapidOCR 和表格结构。文件格式若在当前环境无法解析，会以 `failed` 状态和真实错误返回，不会伪装成已索引。

| 方法与路径 | 响应 |
| --- | --- |
| `POST /knowledge/documents` | 新资料返回 `201`，响应包含处理后的 `document`。同一用户相同内容返回 `200`、已有 `document_id` 和 `duplicate: true`。可选项 `title`、`source_url`、`metadata`。 |
| `GET /knowledge/documents` | 只返回当前用户的资料，支持 `title`/`organization` 子串与 `category`/`data_origin` 筛选、分页。 |
| `GET /knowledge/documents/{id}` | 当前用户的文档元数据与处理状态。 |
| `GET /knowledge/documents/{id}/status` | 状态、失败原因、Chunk 数与索引时间。 |
| `GET /knowledge/documents/{id}/file` | 以附件返回原始字节。 |
| `POST /knowledge/documents/{id}/reprocess` | 重新解析、分块、向量化与索引；处理中返回 `409`。 |
| `DELETE /knowledge/documents/{id}` | 删除数据库记录、原文和可见向量后返回 `204`。 |

所有路径都验证文档归属；其他用户的资料统一返回 `404`。上传、删除和重处理只能由资产服务执行，业务 Agent 不能通过文件工具访问 `documents/`。

```powershell
$api = 'http://127.0.0.1:8000'
$headers = @{ Authorization = 'Bearer local-development-token' }
$example = Join-Path $env:TEMP 'grow-resume.txt'
Set-Content -LiteralPath $example -Encoding utf8 -Value '合成简历：数据分析实习，熟悉 SQL。'
$uploaded = curl.exe -fsS -H "Authorization: Bearer local-development-token" `
  -F "file=@$example" -F 'title=合成简历' "$api/knowledge/documents" | ConvertFrom-Json
$documentUrl = "$api/knowledge/documents/$($uploaded.document_id)"
Invoke-RestMethod -Headers $headers -Uri "$documentUrl/status"
Invoke-RestMethod -Headers $headers -Uri "$documentUrl"
Invoke-RestMethod -Method Post -Headers $headers -Uri "$documentUrl/reprocess"
# 验证完引用后，如需删除刚上传的示例资料，可执行下一行
# Invoke-RestMethod -Method Delete -Headers $headers -Uri $documentUrl
```

历史实验的 162 份舆情资料仍可通过 `scripts/import_knowledge.py` 导入为 `is_seed=true` 的冻结资产，用于历史实验复现；它们不出现在个人 API 中，也不能被删除。个人资料测试集含 2 个合成用户、18 份资料与 17 道问题，见 [data/growagent/README.md](../data/growagent/README.md)。

## 个人成长 Wiki

Wiki 页面位于 `users/<user_id>/wiki/`，使用 YAML Front Matter 与 Markdown 正文。业务 Agent 在正常任务中自主判断是否形成可长期复用的成果：

| 用户行为 | Wiki 操作 |
| --- | --- |
| 普通概念问答、临时闲聊 | 不沉淀 |
| 系统性学习总结、模拟面试复盘、职业能力分析 | 创建或更新 |
| 确定项目技术方案 | 自动沉淀 |
| 更正已有技术决策 | 搜索并更新原页面 |
| 用户明确要求保存 / 不要保存 | 按用户要求执行 |

未确认方案必须标记为“候选方案”或“待验证事项”，不能把助手建议写成用户已确认的决策。页面中的百分比、延迟、QPS、P99 等指标必须来自本轮用户消息或已授权证据；工具会拒绝没有依据的指标，避免把模型编造的项目数字写入 Wiki。页面 Front Matter 至少包含 `title`、`summary`、`tags`；`created_at`、`updated_at` 与 `sources` 由程序根据真实运行数据补充，模型提供的来源不会被直接信任。`wiki/index.md` 由程序统一维护，页面创建、修改、删除后自动刷新；索引缺失或损坏时可扫描页面重新生成，Agent 只能读不能写。

`wiki_auto_save` 默认开启，用户可通过 API 关闭；关闭后业务 Agent 的写工具会拒绝自动写入，但用户明确要求保存时仍可写入。

| 方法与路径 | 响应 |
| --- | --- |
| `GET /wiki/pages` | 页面列表、标题、摘要、标签、更新时间与元数据是否有效 |
| `GET /wiki/pages/{path}` | 页面内容、SHA-256 `version` 与解析后的元数据 |
| `PUT /wiki/pages/{path}` | 创建或更新；更新必须带 `expected_version`，冲突返回 `409` |
| `DELETE /wiki/pages/{path}?version=...` | 带版本删除页面并刷新索引 |
| `GET /wiki/index` | 读取程序生成的索引 |
| `GET/PUT /wiki/settings` | 读取或修改 `auto_save` |

```powershell
$headers = @{ Authorization = 'Bearer local-development-token' }
Invoke-RestMethod -Headers $headers -Method Put -Uri "$api/wiki/settings" `
  -ContentType 'application/json' -Body '{"auto_save": false}'
Invoke-RestMethod -Headers $headers -Uri "$api/wiki/pages"
```

Wiki 写权限按 Agent 类型隔离：Router 无读写；直接路由的 Learning/Career、Manager 与 Handoff 最终回答 Agent 可读写；Manager 委派的专业子 Agent 只读，工具层会移除并拒绝 `write_file`/`edit_file`，由最终回答 Agent 统一沉淀。

## 评测与复现

`experiments/evaluation/` 是轻量评测中台：统一 Python 模块、CLI 与冻结结果文件，不建设独立 Web、前端或数据库平台。它复用生产执行链路与历史冻结结果，提供 7 类冻结数据集（路由、上下文/ L1、RAG v2、Wiki、可信度、Memory 汇总、Phase 03 成本快照），每个结果目录保存 `records.jsonl`（原始回答、工具事件、真实 Usage 拆分 business/router/summary/memory/cached_tokens、业务响应与含 Memory 全耗时、指标、失败原因）、`manifest.json` 和 `summary.json`。实验隔离使用独立数据库、独立用户/工作空间与每模块独立 Milvus Collection；RAG 四策略共享同一份解析/分块/BGE-M3 索引。

对照结果、指标口径及失败案例见[评测报告](PHASE_04_EVALUATION.md)和[结果汇总](../experiments/evaluation/results/REPORT.md)。以下部分命令调用付费服务，请先阅读[运行说明](../experiments/evaluation/README.md)，使用独立的测试库、工作空间和集合。

### Memory 实验与评测

`experiments/memory` 保存冻结的 5 位合成用户、每人 20 轮双 Session 对话，以及 Mem0 六组对照和文件式方案。历史编号中 `A0/A1` 是 Mem0 智能提取（生产/成长提示词），`B/C/D` 是不同模型与批量策略，`E` 是 `infer=False` 原文存储；文件式方案记为 `F`，避免与历史 `C` 混淆。结果与标注规则见 [RESULTS.md](../experiments/memory/RESULTS.md) 和 [RESULTS_FILE.md](../experiments/memory/RESULTS_FILE.md)。

生产依赖不再包含 Mem0。需要复跑历史 Mem0 组时安装实验依赖：

```powershell
uv sync --group memory
```

`experiments/memory/results/` 保存 F 组的原始事件、最终 Memory 文件和人工标注；`.tmp/memory_experiments/` 只作为历史 A-E 的本地原始目录，不提交。所有实验只使用合成数据。Phase 04 不重新运行六组 Memory 实验，只复用冻结结果做 A1/E/F 汇总，详见 [experiments/evaluation/results/memory](../experiments/evaluation/results/memory) 与 [docs/PHASE_04_EVALUATION.md](PHASE_04_EVALUATION.md)。

### RAG 实验与评测

`experiments/rag` 保存两轮实验资产，随 Git 冻结，不参与生产服务启动：

- 基线：解析、切分、索引、检索与评测脚本，结果见 [RESULTS.md](../experiments/rag/RESULTS.md)。
- 成熟组件集成：解析、切分、嵌入、Milvus 与报告组件，结果见 [RESULTS_COMPONENTS.md](../experiments/rag/RESULTS_COMPONENTS.md)，说明见 [COMPONENTS.md](../experiments/rag/COMPONENTS.md)。

历史实验仍使用独立依赖（`experiments/rag/requirements*.txt`）与原冻结结果；生产 RAG 通过 `rag` 依赖组复用同一批组件版本，避免复制算法。`experiments/rag` 的脚本与结果不随生产服务启动。

`experiments/growagent_rag` 保存 Phase 03 个人资料评测的逐题结果、manifest、检索延迟与失败案例，供 Phase 04 直接复用；数据集与生成方式见 [data/growagent/README.md](../data/growagent/README.md)。

## 测试

前端检查在 `frontend/` 目录运行 `npm run lint`、`npm run typecheck`、`npm test` 和 `npm run build`。真实浏览器联调脚本及前置条件见[联调记录](PHASE_03_4_JOINT_ACCEPTANCE.md)。以下为后端测试。

```powershell
# 使用独立的本地开发实例，勿指向生产库
$env:POR_TEST_DATABASE_URL = 'postgresql+psycopg://growagent:local-dev-only@127.0.0.1:55493/growagent'
uv run --locked ruff check src scripts tests experiments
uv run --locked pytest -q
```

测试账号需要创建临时数据库的权限。未配置 `POR_TEST_DATABASE_URL` 时，依赖 PostgreSQL 的测试会跳过。历史 RAG 实验测试需要独立依赖。要运行真实的资料检索测试，先准备独立的 Milvus 测试集合和本地 BGE-M3 模型，并确保当前终端已设置 `POR_ENABLE_RAG=true`。

```powershell
uv sync --locked --group rag
$env:POR_RAG_COLLECTION = 'growagent_test_' + [guid]::NewGuid().ToString('N')
$env:POR_TEST_RAG = '1'
uv run --group rag pytest -q tests/test_rag_pipeline.py
```

### 实验复现命令

以下命令中的测试库需提前准备。请在独立终端中配置专用数据库连接、工作空间及 Milvus 集合，避免写入日常使用的数据。部分脚本会调用付费模型。

```powershell
uv run --group rag python -m experiments.evaluation.cli list
uv run --group rag python -m experiments.evaluation.cli run --module memory --strategy reuse_phase02
uv run --group rag python -m experiments.evaluation.cli run --module cost --strategy phase03_reuse
# 其余模块需 PostgreSQL、Milvus、.tmp/rag_models/bge-m3（D 策略还需要 bge-reranker-v2-m3）与 DASHSCOPE_API_KEY
uv run --group rag python -m experiments.evaluation.cli report
```

[结果目录](../experiments/evaluation/results/)保存评测记录和总报告。数据集指纹与字段说明见[评测说明](../experiments/evaluation/README.md)，已知限制见[评测报告](PHASE_04_EVALUATION.md)和[优化清单](V1_1_OPTIMIZATION_LIST.md)。

个人资料检索评测会真实入库 `data/growagent`、调用 BGE-M3 与 Milvus，并输出 Hit@K、Recall@K、MRR、证据召回、页码命中、隔离与延迟：

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://growagent:local-dev-only@127.0.0.1:55493/grow_phase03_eval'
uv run --group rag python scripts/evaluate_personal_rag.py --output .tmp/phase03/eval
```

Phase 03 真实模型验收覆盖学习资料问答、职业资料分析、Manager 双专业委派、跨会话 Wiki 复用与更正、关闭自动沉淀、显式保存、隔离和页面删除：

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://growagent:local-dev-only@127.0.0.1:55493/grow_phase03_accept'
uv run --group rag python scripts/smoke_phase03.py
```

结果写入 `.tmp/phase03/smoke/`，包含 Run ID、工具事件、Token、耗时和 Wiki 变更；验收摘要见 [docs/PHASE_03_DATA_PLATFORM.md](PHASE_03_DATA_PLATFORM.md)。

旧 Phase 02 冒烟脚本仍可用，用于 Memory 与文件工具回归：

```powershell
uv run --locked python scripts/smoke_growth.py
```

## 云端生产模式与可靠性约束（2026-12 生产适配）

线上默认以 `POR_RAG_MODE=cloud` 运行轻量云端 RAG：本地使用 PDFium、轻量 OOXML/Markdown 与字节预算分块，扫描件/图片/复杂版面走百炼 ParseX（DashScope Files API 私有上传，解析后清理），向量使用百炼 `text-embedding-v4`（1024 维），检索使用 Zilliz Cloud 的 Dense + BM25 + RRF，入库由 PostgreSQL 任务表驱动的独立 Worker 完成。完整本地 RAG（Docling、本地 BGE-M3、本地 Milvus、可选 Reranker）继续保留在 `rag` 依赖组与历史评测文档中，用于实验对照，不再作为生产默认。

- **空白图片本地拦截**：PNG/JPEG 在远程解析前用 Pillow 统计灰度对比度，仅对近乎纯色/无可见内容的图片直接返回失败并保留原件；稀疏文字、手写笔记、浅色扫描件与普通截图继续走远程解析。检测不依赖虚构文本关键词，也不调用视觉模型。
- **回答与 Wiki 分离**：Agent 在已输出回答后调用 `write_file` / `edit_file` 时，后续简短的 Wiki 确认不再覆盖最终回答；服务端按工具调用轮次选择主回答，重写 SDK 会话的最后一条可见 assistant 消息，使 SSE、`done.answer`、引用结果与会话历史一致。Wiki 写入失败会在回答末尾保留失败说明，写入记录和补写机制不变。
- **引用规范**：业务提示词不包含具体示例 evidence ID。模型必须把本轮工具返回的完整 evidence ID 放在英文方括号中；`por.citations.sanitize` 把唯一前缀改写为完整 ID、剔除无效/伪造/抄自模板的引用并记录审计列表，前端对被服务端放行的未知引用也不再渲染成来源标签。裸文本 ID 不算引用。
- **检索纪律**：`needs_personal_evidence` 在三种情况下要求先获取资料证据：本轮带已就绪附件、消息明确指向个人资料/附件/简历等材料、或上一轮助手回答引用过个人资料证据且当前是极短追问（如“预算多少？”“负责人是谁？”“第二页呢？”）。纯闲聊、通用知识以及首轮无上下文的短问句不强制检索。若一次生成未调用任何资料工具，服务端会回滚该轮会话并带系统约束重跑一次；关闭个人检索时工具不暴露且不触发该约束，附件范围始终限定在本轮附件内。
- **Worker 健康检查与内存**：`python -m por.rag.worker serve` 的监督进程由独立心跳线程每 5 秒原子刷新 `/tmp/growagent-worker.heartbeat`；Compose 探针直接运行标准库模块 `python -m por.rag.heartbeat`，只读取并校验本地心跳（默认 90 秒有效期，timeout 15s / interval 15s / retries 3 / start_period 30s），不导入数据库、SDK 或 HTTP 客户端，不访问外部付费服务。并发解析导致 CPU 接近 0.8 限制时探针仍保持毫秒级启动，心跳过期、缺失或非 Cloud RAG 模式时返回失败。Worker 内存上限 448 MiB、CPU 0.8，API 512 MiB、PostgreSQL 256 MiB。Worker 读取原件校验和与预签名映射哈希均按块流式计算，避免整文件加载；解析在子进程中执行，进程退出释放全部解析器与向量内存。Phase 05.3 起监督进程在心跳线程之后持有唯一常驻 Langfuse 客户端，任务子进程仅通过 stdout 发送白名单阶段事件、不导入 SDK；监控开启不改变健康检查入口与资源上限（Worker 448 MiB / 0.8 CPU）。
- **部署包校验**：`deploy/package.ps1` 兼容 Windows 打包宿主 5.1 与 7+，先规范化 `VERSION`、`SHA256SUMS`、`deploy/*` 为 LF + UTF-8 无 BOM，再计算并自检 SHA256；`deploy/ops.sh verify` 会显式拒绝 CRLF 的 `VERSION`/`SHA256SUMS`/`ops.sh` 并执行 `sha256sum -c`。更新前先运行 `bash deploy/ops.sh verify`。
- **回滚与凭据**：应用版本回滚只回退代码镜像与前端，保留当前 `/srv/growagent/.env`（尤其有效的 `DASHSCOPE_API_KEY`）与数据卷；凭据轮换单独进行。仅当旧版本必须回退数据库结构且已有完整备份时，才按隔离恢复流程处理，不以恢复旧环境文件的方式回退 Key。

云端模式本地校验命令（不访问线上服务）：

```bash
uv sync --locked --group cloud
uv run --locked --group cloud ruff check src scripts tests experiments
uv run --locked --group cloud pytest -q
```

真实云服务验收仅使用冻结合成资料与独立测试资源，执行 `uv run --locked --group cloud python -m scripts.evaluate_cloud_rag --allow-synthetic-cloud` 后清理临时集合与数据库；不要对生产库或存量资料自动补索引。
