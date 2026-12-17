# GrowAgent

GrowAgent 为大学生和职场新人提供学习辅导与职业建议。一个会话可以从知识讲解和练习切换到岗位研究、求职指导和模拟面试。服务保留 Python 包名 `por`。原有知识资产 API 与冻结 RAG 实验独立保留，业务 Agent 没有接入这些语料。

Phase 02 的实现与验收记录见 [docs/PHASE_02_MEMORY.md](docs/PHASE_02_MEMORY.md)，文件式 Memory 对照实验见 [experiments/memory/RESULTS_FILE.md](experiments/memory/RESULTS_FILE.md)。

## 启动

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

先在运行服务的进程环境中安全设置 `DASHSCOPE_API_KEY`。需要联网时同时设置 `POR_ENABLE_TAVILY=true` 与 `TAVILY_API_KEY`。`POR_API_TOKENS` 把用户标识映射到互不相同的 Bearer token。示例 token 仅供本地使用。除了健康检查，业务与知识资产接口均校验 Bearer。会话、Run 和记忆按服务端认证身份隔离，原有知识资产仍由已认证操作员共享。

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
    memory/
      profile.md    # 稳定背景、长期目标、稳定偏好、知识基础
      progress.md   # 学习与项目进度、近期计划、待解决问题
    wiki/           # 业务 Agent 可读写的 Markdown 笔记
    documents/      # 用户资料，业务 Agent 只读
```

`user_id` 来自 Bearer 认证，不接受工具参数。简单标识直接作为目录名，其他标识使用确定性哈希名，避免 `..` 或 Windows 保留名。Memory 只由系统更新逻辑维护；业务 Agent 可以读 `memory/` 和 `documents/`，只能写 `wiki/`。

| 工具 | 行为 |
| --- | --- |
| list_files | 列出目录或单个文件，不跟随符号链接 |
| search_files | 按关键词匹配文件名与文本行，限制返回数量与单文件大小 |
| read_file | 按字符偏移分页读取 UTF-8 文本，返回 `version` |
| write_file | 仅在 `wiki/` 创建新文件，已存在时失败 |
| edit_file | 仅在 `wiki/` 修改已有文件，必须携带最近一次 `read_file` 的 `version` |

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
| POR_RECENT_TURNS · POR_SUMMARY_THRESHOLD_CHARS | 4 · 12000 |
| POR_MAX_MODEL_CALLS · POR_MAX_TOOL_CALLS · POR_MAX_SEARCH_CALLS | 32 · 16 · 8 |
| POR_TOKEN_LIMIT | 默认不设已结算 Token 阈值 |
| POR_ENABLE_TAVILY · POR_L1_ENABLED · POR_EVIDENCE_PREVIEW_CHARS | false · true · 360 |

应用侧可在启动前把经信任的 `por.plugins.McpServer(name, url, token_env)` 元组赋给 `app.state.mcp_servers`。服务只按该列表发现并向业务 Agent 授权工具。凭据从指定环境变量读取。

Memory 更新调用失败会写入 Run 的 `usage.memory.update.error` 和服务日志，正常回答不受影响。删除对话或删除记忆文件不会删除历史 Session 中已经保存的旧消息；当前只保证后续长期记忆不再提供被删除的信息。进程硬退出可能留下 running 记录或旧锁文件，锁文件超过两分钟后可被新写入清理。没有自动恢复。

## 知识资产管理

初始资料来自 V1 的固定提交，包含 162 份业务原文、逐文档元数据，以及冻结的 30 道开发题和 120 道测试题。评测集和数据集说明随 Git 保存。原始说明中的项目内链接以 V1 为准，许可文本随资料保存在 `data/LICENSE`。[V1 数据快照](https://github.com/kkaaakk/public_opinion_research/tree/ad398c9ad67064de1f6b4a6f33b640f5acf1313a/data) · [数据集说明](data/README.md) · [原项目许可](data/LICENSE)

| `por_app.knowledge_documents` | 字段 |
| --- | --- |
| 文档标识 | `document_id` 主键，`sha256` 内容唯一约束 |
| 可筛选字段 | `title`、`category`、`organization`、`data_origin` |
| 原文 | `file_name`、`file_type`、`file_size`（字节）、`storage_path`（相对路径） |
| 来源与扩展信息 | `source_url`、`metadata`（JSONB，初始资料保存原始清单整行）、`is_seed` |
| 时间 | `created_at`、`updated_at`（带时区） |

### 导入初始资料

导入脚本和 API 共用 `POR_DATABASE_URL` 以及本地原文目录。`POR_KNOWLEDGE_STORAGE_DIR` 默认是当前工作目录下的 `.knowledge-storage`，已加入 Git 忽略规则。请为同一个知识库的所有 API 进程和导入命令配置相同的持久目录。单个文件的大小上限由 `POR_KNOWLEDGE_MAX_BYTES` 设置，默认 20 MiB。首次访问知识库时创建表，初始资料通过以下命令导入。

```powershell
$env:POR_KNOWLEDGE_STORAGE_DIR = '.knowledge-storage'
uv run --locked python scripts/import_knowledge.py
```

脚本从 `data/metadata/documents.jsonl` 定位原文并核对 SHA-256，保留 V1 文档 ID 和完整来源字段。重复执行会报告 `total`、`imported`、`duplicates`、`failed`。旧 ID 对应其他内容，或同一哈希已占用其他 ID 时，脚本逐行报告冲突并以非零状态退出。先导入初始资料，再上传这批资料的其他副本，可以保留原始 ID。

入库事务先预留文档 ID 和哈希，原文写入成功后提交。数据库明确拒绝提交时清理本次文件。连接中断导致提交结果未知时，优先保全原文，供操作员按记录与相对路径核对。

### 知识库 API

上传接受 PDF、Markdown（`.md` 或 `.markdown`）、JSON、TXT 和 PNG，文本格式采用 UTF-8。`multipart/form-data` 必填 `file`、`title`、`category`、`organization` 和 `data_origin`。`source_url` 接受 HTTP(S) 地址，`metadata` 接受 JSON 对象字符串。分类和来源类型为小写标识，例如 `product_docs`、`public` 或 `synthetic`。

| 方法与路径 | 响应 |
| --- | --- |
| `POST /knowledge/documents` | 新入库返回 `201`。相同内容返回 `200`、已有 `document_id` 和 `duplicate: true`。两种响应均包含 `document`。 |
| `GET /knowledge/documents` | 返回 `items`、`total`、`page` 和 `page_size`。`title`、`organization` 支持忽略大小写的子串筛选，`category`、`data_origin` 精确筛选。 |
| `GET /knowledge/documents/{id}` | 返回单条文档元数据。 |
| `GET /knowledge/documents/{id}/file` | 以附件形式返回原始字节。 |
| `DELETE /knowledge/documents/{id}` | 删除 API 上传的记录和文件后返回 `204`，初始资料受冻结评测保护并返回 `409`。 |

初始资料整体保留，以保护评测中的证据定位和排除文档关系。

```powershell
$api = 'http://127.0.0.1:8000'
$headers = @{ Authorization = "Bearer $env:POR_API_TOKEN" }
$example = Join-Path $env:TEMP 'por-knowledge-example.txt'
Set-Content -LiteralPath $example -Encoding utf8 -Value '知识资产上传示例'
$uploaded = curl.exe -fsS -H "Authorization: Bearer $env:POR_API_TOKEN" `
  -F "file=@$example" -F 'title=上传示例' -F 'category=faq' `
  -F 'organization=演练企业' -F 'data_origin=synthetic' "$api/knowledge/documents" | ConvertFrom-Json
$documentUrl = "$api/knowledge/documents/$($uploaded.document_id)"
Invoke-RestMethod -Headers $headers -Uri "$api/knowledge/documents?category=faq&page=1&page_size=10"
Invoke-RestMethod -Headers $headers -Uri $documentUrl
Invoke-WebRequest -Headers $headers -Uri "$documentUrl/file" -OutFile "$example.download"
Invoke-RestMethod -Method Delete -Headers $headers -Uri $documentUrl
```

## Memory 实验与评测

`experiments/memory` 保存冻结的 5 位合成用户、每人 20 轮双 Session 对话，以及 Mem0 六组对照和文件式方案。历史编号中 `A0/A1` 是 Mem0 智能提取（生产/成长提示词），`B/C/D` 是不同模型与批量策略，`E` 是 `infer=False` 原文存储；本轮文件式方案记为 `F`，避免与历史 `C` 混淆。结果与标注规则见 [RESULTS.md](experiments/memory/RESULTS.md) 和 [RESULTS_FILE.md](experiments/memory/RESULTS_FILE.md)。

生产依赖不再包含 Mem0。需要复跑历史 Mem0 组时安装实验依赖：

```powershell
uv sync --group memory
```

`experiments/memory/results/` 保存本轮 F 组的原始事件、最终 Memory 文件和人工标注；`.tmp/memory_experiments/` 只作为历史 A-E 的本地原始目录，不提交。所有实验只使用合成数据。

## RAG 实验与评测

`experiments/rag` 保存两轮实验资产，随 Git 冻结，不参与生产服务启动：

- 基线：解析、切分、索引、检索与评测脚本，结果见 [RESULTS.md](experiments/rag/RESULTS.md)。
- 成熟组件集成：解析、切分、嵌入、Milvus 与报告组件，结果见 [RESULTS_COMPONENTS.md](experiments/rag/RESULTS_COMPONENTS.md)，说明见 [COMPONENTS.md](experiments/rag/COMPONENTS.md)。

实验使用独立依赖（`experiments/rag/requirements*.txt`）与独立虚拟环境，不影响 `por` 服务的运行依赖。

## 测试

```powershell
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked ruff check src scripts tests experiments
uv run --locked pytest -q
```

测试账号需要创建临时数据库的权限。核心测试使用真实 PostgreSQL、SDK 和 ASGI，替身仅用于外部服务。两个 RAG 实验模块按原约定使用独立环境。

真实冒烟使用独立开发库，生成随机测试身份，保留合成会话与记忆供核查，会产生服务费用。以下命令会验证两类直接路由、同一会话换意图、滚动摘要、双专业委派、跨会话 Memory、权限、五个文件工具和 Wiki 闭环。启用 Tavily 时还会调用真实网页搜索与原文回查。模型工具选择和服务响应存在波动。请把 `POR_WORKSPACE_DIR` 指向独立临时目录，避免复用开发记忆。

```powershell
uv run --locked python scripts/smoke_growth.py
```
