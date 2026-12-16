# Public Opinion Research V2

企业舆情知识平台：保留知识资产、证据存储与工具执行基础设施，并在同一仓库内维护 RAG 实验与评测资产。研究级 Run 编排、多 Agent 深度研究、报告生成与恢复重试已在第一阶段旧架构清理中下线。

## 保留能力

- **知识资产平台。** 原文上传、SHA-256 去重、元数据筛选、下载、受保护的删除，以及冻结资料的幂等导入。初始资料包含 162 份业务原文、逐文档元数据，以及冻结的 30 道开发题和 120 道测试题。
- **数据中台存储。** PostgreSQL `por_app` 模式下的知识文档表、证据表与调用回执表；本地原文目录可配置。
- **工具执行与 Harness。** SDK 原生 `function_tool` 工具注册与执行、调用上下文、Hooks、工具结果外部化（L1）：完整结果写入 PostgreSQL，模型侧只返回预览或分页。
- **检索与 MCP。** 通用网页检索（Tavily）与通用 MCP 连接：按调用方传入的服务器定义建立连接、发现工具、包装为 SDK 工具并外部化结果；不内置任何业务 MCP 服务器，也不在框架内按角色判定工具权限。
- **预算管理。** 模型与工具调用的计数准入、幂等结算与用量汇总，按 Run 记录 Token 与调用次数。
- **服务与事件基础设施。** FastAPI 应用、Bearer 鉴权、数据库异常映射，以及通用的 SSE 帧格式化。
- **RAG 实验与评测资产。** `experiments/rag` 保存基线、成熟组件集成、评测脚本与结果，相关数据与指标完整保留。

## 架构

```mermaid
flowchart LR
    Client["HTTP 客户端"] --> API["FastAPI · 鉴权与知识库接口"]
    API --> DB[("PostgreSQL · por_app")]
    API --> FS["本地原文目录"]
    Tools["工具执行 · Harness · L1 外部化"] --> DB
    Tools --> MCP["Tavily / MCP"]
    Budget["预算管理 · 调用回执"] --> DB
    RAG["experiments/rag · 解析、切分、嵌入、检索、评测"] --> DB
```

`por.data_platform` 负责知识资产与证据存储，`por.tools`、`por.plugins`、`por.harness`、`por.models` 提供可复用的工具执行能力，`por.budget` 与 `por.db` 提供预算与数据库基础设施。

## 技术栈

| 层级 | 技术 |
| --- | --- |
| 服务与工具链 | Python 3.11+、FastAPI、Uvicorn、HTTPX、uv |
| 工具与模型 | OpenAI Agents SDK 0.24.0、OpenAI Python 客户端、兼容 Chat Completions 的 DeepSeek 或火山方舟模型 |
| 存储 | PostgreSQL、SQLAlchemy、psycopg |
| 输入与数据来源 | Pillow、Tavily API、MCP Streamable HTTP |
| 验证 | pytest、Ruff |

## 快速启动

准备 Python 3.11+、uv 与 Docker。启动数据库后，等 `pg_isready` 报告可连接再启动服务。

```powershell
uv sync --locked
docker run --rm --detach --name por-v2-postgres `
  -e POSTGRES_USER=por -e POSTGRES_PASSWORD=por-local-dev -e POSTGRES_DB=por_v2 `
  -p 127.0.0.1:55482:5432 postgres:17.6
docker exec por-v2-postgres pg_isready -U por -d por_v2
```

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55482/por_v2'
$env:POR_API_TOKENS = '{"local":"local-development-token"}'
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

`POR_API_TOKENS` 是 owner 到 bearer token 的 JSON 映射，知识库由这些操作员共享。`GET /health` 不需要鉴权，其余接口使用 `Authorization: Bearer <token>`。

工具与预算配置从环境读取，包括 `POR_PROVIDER`、`POR_MODEL`、`POR_TOKEN_LIMIT`、`POR_MAX_MODEL_CALLS`、`POR_MAX_TOOL_CALLS`、`POR_MAX_SEARCH_CALLS`、`POR_L1_ENABLED`、`POR_EVIDENCE_PREVIEW_CHARS` 与 `POR_ENABLE_TAVILY`。[配置定义](src/por/config.py) · [预算回执](src/por/budget.py)

MCP 服务器不再来自环境变量配置：调用方用 `por.plugins.McpServer(name, url, token_env)` 声明连接，凭据仍从对应环境变量读取。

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

## RAG 实验与评测

`experiments/rag` 保存两轮实验资产，随 Git 冻结，不参与生产服务启动：

- 基线：解析、切分、索引、检索与评测脚本，结果见 [RESULTS.md](experiments/rag/RESULTS.md)。
- 成熟组件集成：解析、切分、嵌入、Milvus 与报告组件，结果见 [RESULTS_COMPONENTS.md](experiments/rag/RESULTS_COMPONENTS.md)，说明见 [COMPONENTS.md](experiments/rag/COMPONENTS.md)。

实验使用独立依赖（`experiments/rag/requirements*.txt`）与独立虚拟环境，不影响 `por` 服务的运行依赖。

## 测试

```powershell
uv run --locked ruff check src scripts tests experiments
uv run --locked pytest -q
```

PostgreSQL 集成测试使用可创建临时数据库的测试账号。

```powershell
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked pytest -q tests/test_knowledge_documents.py tests/test_budget.py
```

知识资产集成测试在真实 PostgreSQL 上运行两轮完整导入，并验证文件、元数据、冻结评测引用、并发去重和写入失败回滚；预算测试验证模型与工具的准入计数、Token 阈值、幂等结算与用量汇总；工具测试覆盖 L1 预览、分页合并与 Tavily 外部化；MCP 测试覆盖服务器连接、工具发现、SDK 包装与结果外部化。

## 迁移与第二轮事项

- **冻结案例资产。** `src/por/data_platform/xibei-2025-09.json` 作为离线样例保留，生产代码不再加载固定案例，也不依赖案例时间窗与固定检索主题；Harness、工具与 MCP 均不依赖具体业务角色。
- **预算表结构差异。** `por_app.model_calls` 与 `por_app.tool_calls` 不再由旧 Run 表外键约束，也不再包含执行代际列；新库由 `budget.prepare` 创建精简结构。存量数据库不会被自动修改或删除，旧表与旧列继续存在。
- **准入并发边界。** 当前准入是同一事务内的 count + insert，并发请求可能同时通过计数检查，不宣称并发原子性。第二轮在单进程内使用 Run 级共享 Budget 对象与 `asyncio.Lock` 完成准入，数据库只负责调用记录持久化。
- **SSE 接入。** 本轮只保留帧格式化；第二轮通过 SDK 原生流式执行接入事件流，不预建事件存储与重放机制。

## 后续建设方向

- 知识库检索能力与数据中台服务化。
- Agent 评测中台。
- 基于评测优化检索质量与执行效率。
