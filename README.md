# Public Opinion Research V2

Public Opinion Research 是一个基于 OpenAI Agents SDK 与 DBOS 的企业舆情多 Agent 深度研究系统。它把多源取证、自主研究、人工审批、可恢复执行和可溯源报告串成一个异步 Run。

内置演练使用西贝预制菜事件的固定样本。公开证据保留来源，知识库 Agent 使用标注为合成资料的企业规程。真实网页检索和 MCP 来源可按需启用。[演练语料及来源](src/por/data_platform/xibei-2025-09.json)

## 核心功能

- 接收文本及多张图片，在规划前理解截图，并将识别内容作为用户材料。
- 拟定研究计划，按需请求澄清，支持 Brief 手动编辑、AI 辅助修改和版本化审批。
- 由 Manager 自主派工给公开证据与知识库两个专业 Agent，支持并行取证、复核和针对证据缺口再次派工。
- 汇总证据和专业成果，由普通 LLM 生成带证据 ID、来源定位和索引的 Markdown 报告。
- 异步提交和查询 Run，通过 SSE 查看进度并从上次事件位置重连。
- 支持 Worker 故障恢复、用户主动取消，以及失败或取消后的续跑。
- 知识资产支持原文上传、SHA-256 去重、元数据筛选、下载和受保护的删除。

## 架构与关键设计

```mermaid
flowchart TD
    Client["CLI / HTTP 客户端"] --> API["FastAPI · Run 命令与查询"]
    API -->|事务入队| Queue["DBOS 持久化队列"]
    API -->|查询状态与 SSE 事件| DB[("PostgreSQL · Run、证据、事件与 Usage")]
    Queue --> Intake
    subgraph Worker["Worker · 单 Workflow"]
        Intake["图片理解与规划"] --> Review["澄清与 Brief 审批"]
        Review --> Manager["Manager · DBOSRunner"]
        Manager --> Report["普通 LLM 成稿与事务交付"]
    end
    Manager -->|as_tool| Public["公开证据 Agent · 回放、Tavily、可选 MCP"]
    Manager -->|as_tool| Knowledge["知识库 Agent · 合成规程回放"]
    Manager -.-> Harness["Context Harness · 上下文、L1 与 Hooks"]
    Public --> Harness
    Knowledge --> Harness
    Harness --> DB
    DB -->|完整证据与专业成果| Report
    Report -->|报告与终态| DB
```

1. **多 Agent 协同。** Manager 将专业 Agent 作为 SDK 原生 `as_tool()` 调用。每次派工有独立上下文，同一 Run 内可以分享证据引用。Manager 可以在证据不足时再次委派同一角色。[Agent 装配](src/por/agents.py)
2. **持久化执行。** 请求和 DBOS 入队同事务提交。单 Workflow 为图片理解、规划、AI 修订、专业调用与报告等阶段保存检查点。Worker 恢复时重放已提交的步骤。[Workflow](src/por/workflow.py)
3. **Agent Context Harness。** L1 将完整工具结果保存到 PostgreSQL，给模型返回短结果或带证据 ID 的预览。Agent 可按授权分页回查证据，Manager 也可读取已提交的专业成果。SDK Hooks 记录调用状态，报告阶段读取完整证据和完整专业成果。[Harness](src/por/harness.py)
4. **运行治理。** 在 Run 行锁下原子校验模型、业务工具与搜索次数。物理调用回执记录已结算的 Token 与未确认用量。角色工具清单承接回放、可选 Tavily 及 Apify、企查查 MCP 插件。[预算与持久化](src/por/runs.py) · [MCP 装配](src/por/plugins.py)
5. **任务交互与恢复。** 人工命令按版本和截止时间接收。SSE 从同库事件表读取进度。取消与报告交付共用 Run 行锁，终态重试由应用选择安全切点，调用 DBOS 原生 rewind 并复位业务现态。重试沿用 Run ID 和累计预算。[恢复与 SSE 设计](docs/phase-03.5-runtime.md)

## 技术栈

| 层级 | 技术 |
| --- | --- |
| 服务与工具链 | Python 3.11+、FastAPI、Uvicorn、HTTPX、uv |
| Agent 与模型 | OpenAI Agents SDK 0.24.0、OpenAI Python 客户端、兼容 Chat Completions 的 DeepSeek 或火山方舟模型 |
| 执行与存储 | DBOS 3.3.0、DBOSRunner、PostgreSQL、SQLAlchemy、psycopg |
| 输入与数据来源 | Pillow、Tavily API、MCP Streamable HTTP |
| 验证 | pytest、Ruff |

## 快速启动

### 安装依赖和数据库

在仓库根目录使用 PowerShell，准备 Python 3.11+、uv 和 Docker。启动数据库后，等 `pg_isready` 报告可连接再启动服务。

```powershell
uv sync --locked
docker run --rm --detach --name por-v2-postgres `
  -e POSTGRES_USER=por -e POSTGRES_PASSWORD=por-local-dev -e POSTGRES_DB=por_v2 `
  -p 127.0.0.1:55482:5432 postgres:17.6
docker exec por-v2-postgres pg_isready -U por -d por_v2
```

### 启动 Worker 和 API

在 Worker 和 API 两个终端设置相同的数据库地址。以下凭据用于本机演练。

```powershell
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55482/por_v2'
```

先在 Worker 终端设置 `ARK_API_KEY` 再启动。重启同一个 Worker 时复用 executor ID。

```powershell
uv run --locked por worker --executor-id por-local
```

在 API 终端设置模型和 owner token。`POR_API_TOKENS` 是 owner 到 bearer token 的 JSON 映射。

```powershell
$env:POR_PROVIDER = 'volcengine'
$env:POR_MODEL = 'doubao-seed-2-0-mini-260428'
$env:POR_API_TOKENS = '{"local":"local-development-token"}'
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

切换到 DeepSeek 时，API 端设置 `POR_PROVIDER=deepseek` 与对应的 `POR_MODEL`，Worker 读取 `DEEPSEEK_API_KEY`。图片理解默认沿用研究模型，可用 `POR_VISION_MODEL` 指定视觉模型。跨供应商时同时设置 `POR_VISION_PROVIDER`，并在 Worker 配置对应密钥。

默认使用固定样本。API 端设置 `POR_ENABLE_TAVILY=true` 可启用真实网页检索，Worker 读取 `TAVILY_API_KEY`。`POR_MCP_PLUGINS=social-research,enterprise-research` 启用 Apify 与企查查，Worker 分别读取 `APIFY_TOKEN` 和 `QCC_API_KEY`。[工具与预算配置](src/por/config.py)

### CLI 演练

```powershell
$env:POR_API_TOKEN = 'local-development-token'
$cliRun = uv run --locked por run --key xibei-cli-01 --focus '核对关键时间点与消费者知情权' | ConvertFrom-Json
uv run --locked por show $cliRun.id
```

CLI 默认连接 `http://127.0.0.1:8000`，可用 `POR_API_URL` 覆盖。提交支持重复使用 `--image` 添加图片。等待人工交互时，`por clarify` 和 `por approve` 使用当前 `pending.version`。`por approve` 的 `--edit-file`、`--revise` 和 `--reject` 分别执行编辑、AI 修改和驳回。完成后用 `por report` 读取 Markdown。

### HTTP 研究请求与交互

下面的请求可独立运行。工作目录有 `capture.png` 时随文本提交该图。API 支持 PNG、JPEG、WebP，最多四张，每张 4 MiB，合计 8 MiB。

```powershell
$api = 'http://127.0.0.1:8000'
$env:POR_API_TOKEN = 'local-development-token'
$headers = @{ Authorization = "Bearer $env:POR_API_TOKEN" }
$payload = @{ case_id = 'xibei-2025-09'; focus = '核对事件时点和消费者知情权，标明用户材料来源。' }
if (Test-Path -LiteralPath '.\capture.png' -PathType Leaf) {
    $file = Get-Item -LiteralPath '.\capture.png'
    $payload.images = @(@{
        name = $file.Name
        media_type = 'image/png'
        data = [Convert]::ToBase64String([IO.File]::ReadAllBytes($file.FullName))
    })
}
$run = Invoke-RestMethod -Method Post -Uri "$api/runs" `
    -Headers ($headers + @{ 'Idempotency-Key' = 'xibei-http-01' }) `
    -ContentType 'application/json; charset=utf-8' -Body ($payload | ConvertTo-Json -Depth 5 -Compress)
$runUrl = "$api/runs/$($run.id)"
Invoke-RestMethod -Uri $runUrl -Headers $headers
```

`POST /runs` 返回 `202`。同 owner、同幂等键、同请求会返回已有 Run，内容变更时使用新键。遇到 `awaiting_clarification`，将当前 `version` 与问题 ID 到答案的 `answers` 映射发至 `/clarification`。跳过时提交当前 `version` 和 `skip: true`。

Run 进入 `awaiting_approval` 后，按当前版本批准 Brief。若要先请求 AI 修改，发送 `decision=revise` 和 `feedback`，再用修改后刷新出的 `pending.version` 批准。每个 Run 支持三次成功的 AI 修改。

```powershell
$state = Invoke-RestMethod -Uri $runUrl -Headers $headers
$decision = @{ version = $state.pending.version; decision = 'approve' }
Invoke-RestMethod -Method Post -Uri "$runUrl/approval" -Headers $headers `
    -ContentType 'application/json; charset=utf-8' -Body ($decision | ConvertTo-Json -Compress)
```

通过 SSE 查看研究进度。重连时增加 `Last-Event-ID` 请求头，值为客户端已收到的最后一个事件 ID。

```powershell
curl.exe -N -H "Authorization: Bearer $env:POR_API_TOKEN" "$runUrl/events"
# 断线后输入已收到的末条事件 ID，再发起订阅
$lastEventId = Read-Host '最后收到的事件 ID'
curl.exe -N -H "Authorization: Bearer $env:POR_API_TOKEN" -H "Last-Event-ID: $lastEventId" "$runUrl/events"
```

运行期间可请求取消。等业务状态和 DBOS 原生状态均到达可重试终态后，再提交重试。相同重试意图复用同一个幂等键。交付后可从 `/report` 读取 Markdown。

```powershell
Invoke-RestMethod -Method Post -Uri "$runUrl/cancel" -Headers $headers
# 状态查询确认失败或取消后发起重试
Invoke-RestMethod -Method Post -Uri "$runUrl/retry" `
    -Headers ($headers + @{ 'Idempotency-Key' = 'xibei-retry-01' })
# 完成交付后读取报告
Invoke-RestMethod -Uri "$runUrl/report" -Headers $headers
```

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
# POR_DATABASE_URL 使用上文的 PostgreSQL 配置
$env:POR_KNOWLEDGE_STORAGE_DIR = '.knowledge-storage'
uv run --locked python scripts/import_knowledge.py
```

脚本从 `data/metadata/documents.jsonl` 定位原文并核对 SHA-256，保留 V1 文档 ID 和完整来源字段。重复执行会报告 `total`、`imported`、`duplicates`、`failed`。旧 ID 对应其他内容，或同一哈希已占用其他 ID 时，脚本逐行报告冲突并以非零状态退出。先导入初始资料，再上传这批资料的其他副本，可以保留原始 ID。

入库事务先预留文档 ID 和哈希，原文写入成功后提交。数据库明确拒绝提交时清理本次文件。连接中断导致提交结果未知时，优先保全原文，供操作员按记录与相对路径核对。

### 知识库 API

知识库由 `POR_API_TOKENS` 配置的操作员共享，各接口沿用 Bearer 令牌。上传接受 PDF、Markdown（`.md` 或 `.markdown`）、JSON、TXT 和 PNG，文本格式采用 UTF-8。`multipart/form-data` 必填 `file`、`title`、`category`、`organization` 和 `data_origin`。`source_url` 接受 HTTP(S) 地址，`metadata` 接受 JSON 对象字符串。分类和来源类型为小写标识，例如 `product_docs`、`public` 或 `synthetic`。

| 方法与路径 | 响应 |
| --- | --- |
| `POST /knowledge/documents` | 新入库返回 `201`。相同内容返回 `200`、已有 `document_id` 和 `duplicate: true`。两种响应均包含 `document`。 |
| `GET /knowledge/documents` | 返回 `items`、`total`、`page` 和 `page_size`。`title`、`organization` 支持忽略大小写的子串筛选，`category`、`data_origin` 精确筛选。 |
| `GET /knowledge/documents/{id}` | 返回单条文档元数据。 |
| `GET /knowledge/documents/{id}/file` | 以附件形式返回原始字节。 |
| `DELETE /knowledge/documents/{id}` | 删除 API 上传的记录和文件后返回 `204`，初始资料受冻结评测保护并返回 `409`。 |

现有研究报告引用 Run 内保存的证据快照。初始资料整体保留，以保护评测中的证据定位和排除文档关系。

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

## 实验与测试

以下是 V2 阶段验收记录。真实调用使用方舟 `doubao-seed-2-0-mini-260428` 和西贝固定样本。恢复、并发与取消合同由可控模型响应配合真实 Worker 和独立 PostgreSQL 验证。

| 验收 | 真实模型记录 | 可控测试范围 |
| --- | --- | --- |
| [阶段 01](https://github.com/kkaaakk/public_opinion_research_v2/pull/1) | 24.045 秒，7 次调用，9,849 Token，7 条引用 | 研究、CLI、API、引用和 Usage |
| [阶段 02](https://github.com/kkaaakk/public_opinion_research_v2/pull/2) | 37.401 秒，9 次调用，15,250 Token，7 条引用 | 异步提交、人工审批、取消竞态与 Worker 重启复用 |
| [阶段 03](https://github.com/kkaaakk/public_opinion_research_v2/pull/3) | 同一份长证据上的 L1 固定调用和端到端对照 | 上下文隔离、分页、重复委派、恢复与全量报告输入 |
| [阶段 03.5](https://github.com/kkaaakk/public_opinion_research_v2/pull/4) | 33.916 秒，14 次调用，24,142 Token，5 条引用，完成图片识别和 Brief v1 到 v2 的修订审批 | 13 项基础测试、7 项聚焦 PostgreSQL 测试，覆盖 SSE 重连、取消和 rewind 一致性 |

阶段 03 的固定调用对照中，两组各有 3 次实际模型调用。开启 L1 后累计输入从 9,660 降至 6,775 Token，两组峰值均为 4,896 Token。自主端到端对照的两组都保留了相同的 7 条证据。关闭组公开检索四次，开启组公开检索一次并进行了八次回查，累计输入由 25,859 增至 43,131 Token。阶段 01、02、03.5 的耗时为各自成功 Run 的单次记录，流程所含阶段各有差异。[阶段 03 对照条件](https://github.com/kkaaakk/public_opinion_research_v2/pull/3)

```powershell
uv run --locked pytest -q tests/test_research.py tests/test_tools.py
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked pytest -q tests/test_durable_runtime.py -k 'phase035 or cancellation_fences or long_evidence_and_isolated_specialists'
```

PostgreSQL 测试使用可创建临时数据库的测试账号，并启动真实 Worker 进程。

```powershell
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked pytest -q tests/test_knowledge_documents.py
```

知识资产集成测试在真实 PostgreSQL 上运行两轮完整导入，并验证文件、元数据、冻结评测引用、并发去重和写入失败回滚。

## 后续建设方向

- 知识库检索能力。
- 舆情垂直业务 Skills。
- Agent 评测中台。
- 基于评测优化研究质量和执行效率。
