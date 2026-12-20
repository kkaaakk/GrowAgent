# GrowAgent

[GrowAgent](https://github.com/kkaaakk/GrowAgent) 是面向大学生和职场新人的个性化学习与职业成长助手。你可以在同一个会话中学习知识、做练习、研究岗位、准备求职和模拟面试。每个用户都有独立的个人资料库、成长 Wiki 和长期记忆。

Phase 02 的实现与验收记录见 [docs/PHASE_02_MEMORY.md](docs/PHASE_02_MEMORY.md)，Phase 03 数据中台见 [docs/PHASE_03_DATA_PLATFORM.md](docs/PHASE_03_DATA_PLATFORM.md)，Phase 04 统一评测报告见 [docs/PHASE_04_EVALUATION.md](docs/PHASE_04_EVALUATION.md)，简历技术亮点与量化指标见 [docs/RESUME_HIGHLIGHTS.md](docs/RESUME_HIGHLIGHTS.md)。文件式 Memory 对照实验见 [experiments/memory/RESULTS_FILE.md](experiments/memory/RESULTS_FILE.md)，评测中台说明见 [experiments/evaluation/README.md](experiments/evaluation/README.md)。

## Phase 03.4 · 完整真实体验与新接口

Phase 03.4 在 Phase 03 个人知识中台与 Phase 03F 前端之上补齐了真实引用溯源、历史元数据恢复、后端 Wiki 变更记录、Memory 管理、按次检索开关、完整 Wiki 读写、会话标题与重命名、附件关联与重新生成语义。所有结果均来自真实后端、PostgreSQL、Milvus 与本地 BGE-M3。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /runs/{run_id}/references` | 按 Run 查询真实证据：返回 `items`（`id/kind/title/snippet/locator/url/document_id/chunk_id/cited/status`）、`cited_count`、`retrieved_count`、`invalid_citations`；严格校验 Run 归属，区分「回答实际引用」与「本轮检索未引用」 |
| `PATCH /sessions/{session_id}` | 服务端重命名会话，请求 `{ "title": "1-80 字符" }`；`GET /sessions` 返回 `title`；首轮成功回答后按首条用户消息生成默认标题，旧会话访问时回填 |
| `GET /capabilities` | 返回 `retrieval.personal / retrieval.web` 等服务端真实能力，前端据此展示检索开关可用状态 |
| `GET /memory/files` | 返回 `profile.md` 与 `progress.md` 的 `content/version/updated_at` |
| `PUT /memory/files/{profile\|progress}` | 请求 `{ content, expected_version }`；校验版本与字符上限，复用用户级写锁与原子替换 |
| `DELETE /memory/files/{profile\|progress}?version=...` | 仅清空指定记忆文件，不影响另一份文件与历史对话正文 |

- `POST /chat` 新增可选字段 `options.retrieval.{personal,web}` 与 `attachments`（已上传文档 ID 列表），仍为 `extra=forbid`；未传 `options` 的旧客户端保持默认行为。开关作用于实际工具注册（主 Agent、Handoff、委派子 Agent 共用同一工具列表）并在工具函数内二次校验，同时按开关动态调整提示词；Memory 与 Wiki 不受该开关影响。
- `GET /sessions/{id}/history` 返回每条消息的稳定 `id` 与已提交轮次的 `run_id`；`GET /runs/{run_id}` 返回 `trace`（真实 Agent/工具步骤）、`citations`、`attachments`、`wiki_updates`、`usage`。失败/取消的 Run 不会写入历史消息绑定。
- Wiki 写入成功后立即记录到 `por_app.growth_wiki_changes`（路径、标题、类型、版本、时间）；即使 Run 后续失败或取消，已写出的文件变更记录仍保留。Wiki 读取接口返回完整文件内容（受 `POR_FILE_MAX_BYTES` 限制），编辑时标题/摘要/标签与正文一并保存并校验版本；Agent 文件工具仍保留原有 6000 字符分页上限。
- 会话重命名、标题、Memory 手动管理、引用详情、按次检索、附件关联均已接入真实接口；分支 `codex/phase-03f-frontend` 对应的 Draft PR #11 保持开放，不自动合并。

### 数据库结构调整与迁移

新增表 `por_app.growth_messages`（可见消息与 Run 绑定）与 `por_app.growth_wiki_changes`（Run 级 Wiki 真实变更），由 `metadata.create_all` 自动创建；已有表新增列由 `src/por/db.py: ensure_columns()` 幂等执行 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`（`growth_sessions.title`、`growth_runs.citations/trace/attachments`），在首次会话请求时自动执行，无需手工迁移，也不修改 SDK 内部表结构。

### PDF 解析环境说明（ProxyError 502 修复）

Phase 03F 独立克隆环境上传 PDF 出现 `Docling → httpx ProxyError: 502 Bad Gateway` 的根因是：Docling 即使本地 HuggingFace 缓存已有 `docling-layout-heron` 等模型，仍会请求 HuggingFace API 解析 revision，而当前环境继承的 `HTTP_PROXY/HTTPS_PROXY`（本地代理）对该请求返回 502。两套环境的 Docling 2.159.0、RapidOCR 3.10.1、onnxruntime 1.32.0、FlagEmbedding 1.4.2、BGE-M3 权重与 Docling 模型缓存完全一致；启动后端时设置 `HF_HUB_OFFLINE=1` 与 `TRANSFORMERS_OFFLINE=1` 即可直接复用本地缓存（并复用 Phase 03 的 bge-m3 路径），无需重复下载，PDF 与 Markdown/TXT 均真实解析索引并返回页码/章节/字符定位。RapidOCR 模型随 `rapidocr` 包离线可用。

### Windows PowerShell 启动命令

```powershell
# 1) 依赖（含 RAG 依赖组与开发测试依赖）
uv sync --locked --group rag --group dev

# 2) PostgreSQL 与 Milvus（可复用已有开发实例；下面使用独立库与独立工作空间）
docker exec grow-phase03-db psql -U por -d postgres -c "CREATE DATABASE grow_phase034"
docker compose -f experiments/rag/milvus.compose.yaml up -d
docker exec grow-phase03-db psql -U por -d postgres -c "SELECT 1"   # 确认数据库可用

# 3) 后端环境变量（模型文件复用本机已有路径，不重复下载）
$env:POR_DATABASE_URL   = 'postgresql+psycopg://por:<password>@127.0.0.1:55493/grow_phase034'
$env:POR_API_TOKENS     = '{"alice":"<local-token-1>","bob":"<local-token-2>"}'
$env:POR_WORKSPACE_DIR  = '.tmp/phase034/workspace'
$env:POR_RAG_COLLECTION = 'grow_phase034_v1'
$env:POR_RAG_MILVUS_URI = 'http://127.0.0.1:19530'
$env:POR_RAG_EMBEDDING_PATH = 'C:/path/to/rag_models/bge-m3'   # 复用已有 BGE-M3 目录
$env:HF_HUB_OFFLINE      = '1'
$env:TRANSFORMERS_OFFLINE = '1'
$env:DASHSCOPE_API_KEY  = '<your-dashscope-key>'
# 可选网络检索：$env:POR_ENABLE_TAVILY = 'true'; $env:TAVILY_API_KEY = '<tavily-key>'
# 可选 Docling 本地 artifacts 目录：$env:POR_RAG_DOCLING_ARTIFACTS = 'C:/path/to/docling-artifacts'

# 4) 启动真实后端（http://127.0.0.1:8000）
uv run --group rag --group dev uvicorn por.api:app --host 127.0.0.1 --port 8000

# 5) 另一个 PowerShell 窗口启动前端（http://127.0.0.1:5173）
Set-Location frontend
npm install
$env:VITE_PROXY_TARGET = 'http://127.0.0.1:8000'
$env:VITE_API_TOKEN     = '<local-token-1>'   # 仅本地开发便利；生产构建不会打包该变量
$env:VITE_USE_MOCKS     = 'false'
npm run dev -- --port 5173

# Mock 界面演示模式（页面明确标注「演示数据 · Mock」，不作为真实验收结果）
# $env:VITE_USE_MOCKS = 'true'; npm run dev -- --port 5174
```

前端验证：`npm run lint`、`npm run typecheck`、`npm test`、`npm run build`；真实浏览器验收脚本为 `frontend/scripts/verify-phase034.mjs`（依赖真实后端、真实模型与已上传资料，结果见 `docs/PHASE_03_4_JOINT_ACCEPTANCE.md`）。生产部署中浏览器 Token 保存在当前浏览器 `localStorage` 并由 Authorization Bearer 发送；后端密钥与模型 API Key 仅配置在服务端，不下发到浏览器。

## 启动

Python 发行包名为 `growagent`。为兼容已有部署，导入路径仍为 `por`，环境变量仍以 `POR_` 开头，数据库 schema 仍为 `por_app`。已有环境可沿用原配置和数据目录。

准备 Python 3.11+、uv 与 PostgreSQL。以下命令用 Docker 启动独立开发库，仅绑定本机。容器配置用于临时开发，停止容器后数据随容器清理。需要保留数据时请另配持久卷。

```powershell
uv sync --locked
docker run --rm --detach --name grow-dev -e POSTGRES_USER=por -e POSTGRES_PASSWORD=por-local-dev -e POSTGRES_DB=grow_dev -p 127.0.0.1:55493:5432 pgvector/pgvector:pg17
docker exec grow-dev pg_isready -U por -d grow_dev
docker exec grow-dev psql -U por -d grow_dev -c "CREATE EXTENSION IF NOT EXISTS vector"
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_dev'
$env:POR_API_TOKENS = '{"local":"local-development-token"}'
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

个人资料 RAG 需要额外的 Docling、BGE-M3 与 Milvus。它们放在独立的 `rag` 依赖组，不安装或关闭 `POR_ENABLE_RAG` 时业务 Agent 只保留文件与 Wiki 能力：

```powershell
uv sync --locked --group rag
uv run --group rag python -m experiments.rag.download_models --models bge-m3
docker compose -f experiments/rag/milvus.compose.yaml up -d
$env:POR_RAG_MILVUS_URI = 'http://127.0.0.1:19530'
$env:POR_RAG_EMBEDDING_PATH = '.tmp/rag_models/bge-m3'
```

首次启动会自动创建 `por_app.knowledge_chunks`、知识文档新增列和 Milvus 集合 `grow_knowledge_v1`；已有 Phase 02 开发库也能通过幂等 DDL 升级。Reranker 默认关闭，不需要下载 `bge-reranker-v2-m3`；Phase 04 已用新业务评测集验证：Reranker 的 MRR/Hit@1 排序指标最高，但证据 Recall 与全部证据命中不及 BM25，且 CPU 延迟显著增加，生产默认仍保持关闭，需人工验收后按延迟预算决定。Milvus 容器与 `.tmp` 一样不提交，停止容器后向量数据可重新入库生成。启用 RAG 后请用 `uv run --group rag uvicorn ...` 启动，否则 `uv run --locked` 会按锁定文件移除实验性 RAG 包。

先在运行服务的进程环境中安全设置 `DASHSCOPE_API_KEY`。需要联网时同时设置 `POR_ENABLE_TAVILY=true` 与 `TAVILY_API_KEY`。`POR_API_TOKENS` 把用户标识映射到互不相同的 Bearer token。示例 token 仅供本地使用。除了健康检查，业务接口均校验 Bearer。会话、Run、Memory、个人资料与 Wiki 按服务端认证身份隔离；旧冻结资料不通过个人 API 暴露。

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
| POST /chat | 必填 session_id、request_id、message。可选 stream，默认 false。拒绝额外字段 |
| GET /runs/{run_id} | 查询执行状态、路由、最终 Agent、耗时与用量 |

普通响应含 `run_id`、`session_id`、`status`、`route`、`agent`、`answer`、`usage`、`elapsed_ms`。同一会话忙或重复提交返回 409，已记录的重复请求附原 Run ID，失败后主动发起新请求需新 ID。其他用户的资源返回 404。

`stream=true` 时响应为 SSE。按顺序消费 `start`、`agent`、`tool`、`delta` 及最终的 `done` 或 `error`。将 `delta.text` 追加到当前预览，若模型在工具调用前发了过渡语，收到 `reset` 时清空预览。用 `done.answer` 替换预览，避免重复追加。子任务仅报告工具状态。断开时取消执行并结算已准入调用。已提交的对话可查历史，无事件重放。

## 执行与存储

1. [API](src/por/api.py) 解析身份。[会话存储](src/por/sessions.py) 用独占 PostgreSQL 连接和非阻塞 advisory lock 拒绝同一会话的并发写入。连接使用 NullPool，关闭时释放会话锁。请求唯一键先提交。SDK 的增量写入、摘要边界与 Run 成功状态共用外层事务，异常或取消时回滚对话，另存失败状态和回执。
2. [Router](src/por/agents.py) 用独立、无工具、无 Session 的结构化调用分类，只发送当前消息、上轮用户与最终答复各最多 800 字及上次路由。单一意图直接从 Learning 或 Career 启动，其他情况及分类失败从 Manager 启动。一次 Run 至多一次原生 Handoff。复合任务由 Manager 调用两个原生 `Agent.as_tool()`，可同轮并行。每个专业最多委派一次，子任务无 Handoff 和独立会话。父会话保存正常的工具调用与返回配对。
3. [长期记忆](src/por/memory.py) 为每个用户维护 `memory/profile.md` 与 `memory/progress.md`。分类完成后读取一次快照，作为低优先级参考消息注入业务 Agent 的模型输入；Router 不加载长期记忆。回答成功提交后，由系统调用一次 qwen-flash 合并、纠正或删除记忆，业务 Agent 不能写 Memory。更新失败只记录原因，不丢弃已提交回复。Handoff 与 `Agent.as_tool()` 共享同一份 Run 快照，避免重复注入。
4. [上下文压缩](src/por/agents.py) 参考 [OpenAI Session Cookbook](https://developers.openai.com/cookbook/examples/agents_sdk/session_memory)。在 Run 边界对未压缩原文的 JSON 字符数判阈值，从用户消息处分割完整轮次，只把旧摘要与新增的早期轮次交给摘要模型。空结果、截断或异常均保留原边界。同步 `session_input_callback(history, new)` 只裁剪，`call_model_input_filter(data)` 将摘要和记忆作为独立、低优先级的参考消息插入模型输入。数据库保留完整 SDK 原文。
5. [运行入口](src/por/chat.py) 使用 [OpenAI Agents SDK](https://developers.openai.com/api/docs/guides/agents/sdk) 的 Runner.run 与 Runner.run_streamed。[Hooks](src/por/harness.py) 记录交接与工具事件。Tavily、[MCP](src/por/plugins.py) 的完整输出写入 PostgreSQL。L1 默认返回预览，read_evidence 按字符分页，仅允许读取同一身份、会话和当前 Run 取得的引用。交接时重置已展示页，委派时独立跟踪。跨轮引用不可用，需要重新检索。文件工具自身限制单次输出大小，直接返回分页结果，不进入 L1 原文表。
6. [预算](src/por/budget.py) 在同一执行进程内由全 Run 共享。asyncio.Lock 保护准入和结算。Router、业务、子任务、摘要均计模型次数。委派和实际原文读取计工具次数，Tavily、MCP 与文件工具同时计工具次数，搜索另计搜索次数。Handoff 是控制权转移。[模型](src/por/models.py) 分别从普通响应原始用量和流式终止事件读取 Token。阈值只约束结算后的新准入，在途调用可能越过阈值。回执在 Run 结束时整体持久化。无返回的用量标为未知，部分已知时汇总仅代表已知部分。提交后的 Memory 更新使用 `Budget.auxiliary` 单列模型回执，计入 Token 与耗时，但不增加业务模型调用计数。

### 数据库初始化

首次会话请求自动创建缺失的新表。SQLAlchemy `create_all` 不修改同名已有表。请使用空开发库验证，存量库先核对结构并自行安排迁移。应用没有清空旧表或转换旧研究记录的逻辑。

| 位置 | 内容 |
| --- | --- |
| por_app.growth_sessions | 归属、最后路由、滚动摘要和 SDK 消息边界 |
| por_app.growth_runs | 唯一请求键、执行状态、路由、耗时与 JSONB 调用回执 |
| por_app.growth_evidence | 本轮工具原文，随 Run 级联删除 |
| public.grow_sdk_sessions · public.grow_sdk_messages | SDK SQLAlchemySession 管理的原始会话 |
| por_app.knowledge_documents | 原有知识文档，独立管理 |

服务复用同一个 PostgreSQL。SDK 用 asyncpg，知识资产、工具原文用 psycopg。长期记忆不再写入数据库，而是保存在服务进程可访问的用户工作空间目录。pgvector 扩展仍供历史 Mem0 实验使用，生产启动不依赖它。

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

| 变量 | 默认值或要求 |
| --- | --- |
| POR_DATABASE_URL · POR_API_TOKENS | 必填，见启动示例 |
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

应用侧可在启动前把经信任的 `por.plugins.McpServer(name, url, token_env)` 元组赋给 `app.state.mcp_servers`。服务只按该列表发现并向业务 Agent 授权工具。凭据从指定环境变量读取。

Memory 更新调用失败会写入 Run 的 `usage.memory.update.error` 和服务日志，正常回答不受影响。删除对话或删除记忆文件不会删除历史 Session 中已经保存的旧消息；当前只保证后续长期记忆不再提供被删除的信息。进程硬退出可能留下 running 记录或旧锁文件，锁文件超过两分钟后可被新写入清理。没有自动恢复。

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
Invoke-RestMethod -Method Delete -Headers $headers -Uri $documentUrl
```

历史实验的 162 份舆情资料仍可通过 `scripts/import_knowledge.py` 导入为 `is_seed=true` 的冻结资产，用于历史实验复现；它们不出现在个人 API 中，也不能被删除。个人资料测试集含 2 个合成用户、18 份资料与 17 道问题，见 [data/growagent/README.md](data/growagent/README.md)。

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

## 系统化评测（Phase 04）

`experiments/evaluation/` 是轻量评测中台：统一 Python 模块、CLI 与冻结结果文件，不建设独立 Web、前端或数据库平台。它复用生产执行链路与历史冻结结果，提供 7 类冻结数据集（路由、上下文/ L1、RAG v2、Wiki、可信度、Memory 汇总、Phase 03 成本快照），每个结果目录保存 `records.jsonl`（原始回答、工具事件、真实 Usage 拆分 business/router/summary/memory/cached_tokens、业务响应与含 Memory 全耗时、指标、失败原因）、`manifest.json` 和 `summary.json`。实验隔离使用独立数据库、独立用户/工作空间与每模块独立 Milvus Collection；RAG 四策略共享同一份解析/分块/BGE-M3 索引。

核心结论（详见 [docs/PHASE_04_EVALUATION.md](docs/PHASE_04_EVALUATION.md) 与 [experiments/evaluation/results/REPORT.md](experiments/evaluation/results/REPORT.md)）：

- **Memory**：复用 Phase 02 冻结 5×20 轮数据，文件式 F 写入精确率 98.5%、下游 25/25；20 个变更题仅旧值 1 例、新旧并存 2 例（完全正确 17/20=85%），原始覆盖 Recall 77.8%、有效覆盖 86.25%（69/80，有效 F1 91.97%）；相对 A1 累计 Token -82.9%、成本 -69.8%，但相对 E Token/成本为 31×/12.7×（E 质量不足），不宣称 F 全面最省。
- **多 Agent 路由**：20 道任务（12 单专业、4 综合、4 上下文/模糊）。Router 在 16 道单专业/上下文任务上意图分类准确率 100%，综合题 Router 进入 manager 4/4；C 单专业**业务模型调用**均值 2.00 vs A 3.42（-41.5%）、B 2.42（-17.4%），该降幅不含 Router/Memory 辅助调用（含全部模型调用 C 4.00 vs A 4.42，-9.5%）；累计 Token C 131,401 较 A -1.8% 但高于 B +15.2%；综合任务 Manager 实际双专业委派遵循率 1/4（与 Router 意图分类分开统计），模型方差明显（M1 重复 3 次路径与 Token 4.9k–43.6k 波动）。
- **上下文工程**：4×16 轮冻结历史 ×5 题。滚动摘要单次输入 -31.7%，但摘要额外 21,417 Token 使总 Token 只 -4.2%（成本因 flash 摘要 -20.4%），保留率 92.9%→89.3%、QA 80%→70%；仅滑窗 Token -35.5% 但保留率 64.3%、QA 45%。L1 外部化 4 道长文档任务因 4/4 回查原文，总 Token 55,519→105,470（+90%）、准确率 100%→75%，不能仅看预览长度宣称降本。
- **RAG**：40 份资料/89 Chunk/60 题（17 历史 +43 新增；其中 49 道可答题为 Hit/Recall/MRR/证据指标分母，11 道无答案/错误前提/跨用户隔离题单独统计；页码命中分母 6 题）。49 可答题上 Hit@5=1.0、页码命中 1.0、跨用户泄漏 0；MRR@5 Dense 0.9286 / BM25 0.9592 / Hybrid 0.9490 / +Rerank 0.9898；证据 Recall@5 0.9592 / 1.0 / 0.9796 / 0.9898，全部证据命中@5 0.9184 / 1.0 / 0.9592 / 0.9796。该语料上 BM25 证据覆盖最强，Hybrid 未超 BM25；Reranker 的 MRR/Hit@1 排序指标最高，但证据 Recall@5 与全部证据命中@5 不及 BM25（0.9898/0.9796 vs 1.0/1.0），且 CPU 单次约 4.86s + 首次加载 69.7s，默认保持关闭。无答案 11/11 仍返回近邻，需要回答层拒答。
- **Wiki 与可信度**：12 组多阶段任务。B 自动沉淀 7/8、误写入 0/4、更正同页 2/2、旧值残留 0、重复页面 0、虚构入 Wiki 0%，跨会话复用完整链路 6/6 vs A 5/6；冻结 Memory 子集 B 3/3 vs A 1/3（Wiki 独立贡献）。B 全链路 Token 320,928 vs A 138,583（+131.6%）、成本 +151%，不是整体降本项。可信度 8 题原始确定性忠实评分 before/after 均 7/8（87.5%，仅检查引用/关键点/禁用短语）；人工核查事实忠实 before 6/8（75%，T04、T05 失败）、after 5/8（62.5%，T04、T05、T08 失败）：T05 引用文档名/章节正确，但回答层虚构资料外 “100–500ms”，不能称为事实忠实；T06 的 2 分钟/100% 属建议性表述，不计事实断言；T08 before 指标校验重试成功/页面干净、after 回答虚构 500ms 且未写页，提示词修复已回滚；结论是需要回答层确定性指标校验，而不是扩大提示词。
- **成本诊断与口径**：复用 Phase 03 14 个真实 Run（历史成本 ¥0.2447，不计入 Phase 04 新增支出），持久化 301,672 Token（返回口径 272,577 + 提交后 Memory 29,095）：业务 89.05%、Memory 9.64%、Router 1.31%；高消耗来自多轮推理/子 Agent 委派/工具结果重复进入上下文/指标校验重试；Memory 更新占活跃耗时 15.1%；14 Run 单 Run 最多 2 次检索未触发 3 次上限，路由 M4 触发上限但任务仍完成，本轮不修改生产默认限制。Phase 04 新增实验估算约 ¥1.46（未计少量重复与调试）。

统一入口：

```powershell
uv run --group rag python -m experiments.evaluation.cli list
uv run --group rag python -m experiments.evaluation.cli run --module rag --strategy C --dataset rag_v2
uv run --group rag python -m experiments.evaluation.cli report
```

## Memory 实验与评测

`experiments/memory` 保存冻结的 5 位合成用户、每人 20 轮双 Session 对话，以及 Mem0 六组对照和文件式方案。历史编号中 `A0/A1` 是 Mem0 智能提取（生产/成长提示词），`B/C/D` 是不同模型与批量策略，`E` 是 `infer=False` 原文存储；本轮文件式方案记为 `F`，避免与历史 `C` 混淆。结果与标注规则见 [RESULTS.md](experiments/memory/RESULTS.md) 和 [RESULTS_FILE.md](experiments/memory/RESULTS_FILE.md)。

生产依赖不再包含 Mem0。需要复跑历史 Mem0 组时安装实验依赖：

```powershell
uv sync --group memory
```

`experiments/memory/results/` 保存本轮 F 组的原始事件、最终 Memory 文件和人工标注；`.tmp/memory_experiments/` 只作为历史 A-E 的本地原始目录，不提交。所有实验只使用合成数据。Phase 04 不重新运行六组 Memory 实验，只复用冻结结果做 A1/E/F 汇总，详见 [experiments/evaluation/results/memory](experiments/evaluation/results/memory) 与 [docs/PHASE_04_EVALUATION.md](docs/PHASE_04_EVALUATION.md)。

## RAG 实验与评测

`experiments/rag` 保存两轮实验资产，随 Git 冻结，不参与生产服务启动：

- 基线：解析、切分、索引、检索与评测脚本，结果见 [RESULTS.md](experiments/rag/RESULTS.md)。
- 成熟组件集成：解析、切分、嵌入、Milvus 与报告组件，结果见 [RESULTS_COMPONENTS.md](experiments/rag/RESULTS_COMPONENTS.md)，说明见 [COMPONENTS.md](experiments/rag/COMPONENTS.md)。

历史实验仍使用独立依赖（`experiments/rag/requirements*.txt`）与原冻结结果；生产 RAG 通过 `rag` 依赖组复用同一批组件版本，避免复制算法。`experiments/rag` 的脚本与结果不随生产服务启动。

`experiments/growagent_rag` 保存 Phase 03 个人资料评测的逐题结果、manifest、检索延迟与失败案例，供 Phase 04 直接复用；数据集与生成方式见 [data/growagent/README.md](data/growagent/README.md)。

## 测试

```powershell
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked ruff check src scripts tests experiments
uv run --locked pytest -q
```

测试账号需要创建临时数据库的权限。核心测试使用真实 PostgreSQL、SDK 和 ASGI，替身仅用于外部服务。基础环境（未安装实验 RAG 依赖）下 `tests/test_rag_baseline.py`、`tests/test_rag_components.py`、`tests/test_rag_pipeline.py` 会跳过；本机 `.venv` 安装 `rag` 依赖组后，本次验收运行核心套件（排除两个历史 RAG 实验模块）得到 `44 passed, 2 skipped`，真实 RAG 回归 `POR_TEST_RAG=1 uv run --group rag python -m pytest -q tests/test_rag_pipeline.py` 得到 `1 passed`（26.03s）。RAG 单元测试使用 fake 服务；真实解析/向量/检索测试设置 `POR_TEST_RAG=1` 并安装 `rag` 依赖组后运行。

```powershell
uv sync --locked --group rag
$env:POR_TEST_RAG = '1'
uv run --group rag pytest -q tests/test_rag_pipeline.py
```

评测中台复现：

```powershell
uv run --group rag python -m experiments.evaluation.cli list
uv run --group rag python -m experiments.evaluation.cli run --module memory --strategy reuse_phase02
uv run --group rag python -m experiments.evaluation.cli run --module cost --strategy phase03_reuse
# 其余模块需 PostgreSQL、Milvus、.tmp/rag_models/bge-m3（D 策略还需要 bge-reranker-v2-m3）与 DASHSCOPE_API_KEY
uv run --group rag python -m experiments.evaluation.cli report
```

所有评测原始结果与总报告在 `experiments/evaluation/results/`；数据集指纹与统一记录字段见 [experiments/evaluation/README.md](experiments/evaluation/README.md)。Phase 04 未修改生产默认架构、Reranker 默认关闭、3 次知识检索上限与业务提示词（T05/T08 提示词修复无效已回滚），已知限制与后续优化依据见 [docs/PHASE_04_EVALUATION.md](docs/PHASE_04_EVALUATION.md) 与 [docs/V1_1_OPTIMIZATION_LIST.md](docs/V1_1_OPTIMIZATION_LIST.md)。原始记录中的 `git_commit` 是运行时基线 `88a8ccd`（评测代码当时尚未提交，未改写原始记录）；评测代码归档于 PR #13 提交 `d0b4ef7`（最终合并提交见 PR #13），本轮验收仅修正报告口径与统计展示，不重跑大规模实验。

个人资料检索评测会真实入库 `data/growagent`、调用 BGE-M3 与 Milvus，并输出 Hit@K、Recall@K、MRR、证据召回、页码命中、隔离与延迟：

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase03_eval'
uv run --group rag python scripts/evaluate_personal_rag.py --output .tmp/phase03/eval
```

Phase 03 真实模型验收覆盖学习资料问答、职业资料分析、Manager 双专业委派、跨会话 Wiki 复用与更正、关闭自动沉淀、显式保存、隔离和页面删除：

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase03_accept'
uv run --group rag python scripts/smoke_phase03.py
```

结果写入 `.tmp/phase03/smoke/`，包含 Run ID、工具事件、Token、耗时和 Wiki 变更；验收摘要见 [docs/PHASE_03_DATA_PLATFORM.md](docs/PHASE_03_DATA_PLATFORM.md)。

旧 Phase 02 冒烟脚本仍可用，用于 Memory 与文件工具回归：

```powershell
uv run --locked python scripts/smoke_growth.py
```
