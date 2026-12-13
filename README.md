# Public Opinion Research V2

FastAPI 异步受理舆情研究，由 PostgreSQL 与 DBOS 单 Workflow 持久执行图片理解、规划、澄清、Brief 审批、Manager 派工和 Markdown 交付。支持 AI 修改 Brief、SSE 进度、主动取消和终态重试。[阶段 03.5 运行设计](docs/phase-03.5-runtime.md)

## 本地运行

使用 Python 3.11 和 `uv` 安装依赖。以下命令启动一个独立的本机 PostgreSQL 实例。

```powershell
uv sync --locked
docker run --rm --detach --name por-v2-postgres `
  -e POSTGRES_USER=por -e POSTGRES_PASSWORD=por-local-dev -e POSTGRES_DB=por_v2 `
  -p 127.0.0.1:55482:5432 postgres:17.6
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55482/por_v2'
```

Worker 从进程环境读取模型凭据。默认 `POR_PROVIDER=deepseek` 读取 `DEEPSEEK_API_KEY`，模型为 `deepseek-flash`。`POR_PROVIDER=volcengine` 读取 `ARK_API_KEY`，模型默认 `doubao-seed-2-0-mini-260428`。`POR_MODEL` 可覆盖供应商的默认模型名。图片理解默认使用研究模型，可通过 `POR_VISION_MODEL` 选择视觉模型。跨供应商时同时设置 `POR_VISION_PROVIDER`，并给 Worker 提供该供应商的凭据。提交时保存本次 Run 的配置和案例版本。

在 Worker 终端配置数据库与模型凭据后启动。Worker 启动时创建 V2 应用及 DBOS 所需的数据库对象。重启本机这一个 Worker 时使用相同的 executor ID。

```powershell
uv run --locked por worker --executor-id por-local
```

在 API 终端使用相同的数据库地址，并设置提交采用的模型配置。`POR_API_TOKENS` 是 owner 到独立 bearer token 的 JSON 映射。以下 token 仅用于本机示例。

```powershell
$env:POR_API_TOKENS = '{"local":"local-development-token"}'
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

CLI 使用 `POR_API_TOKEN` 访问同一 API，地址可由 `POR_API_URL` 配置。提交后可轮询 `por show`。处于人工等待时，从 `pending.version` 读取当前版本。

```powershell
$env:POR_API_TOKEN = 'local-development-token'
$run = uv run --locked por run --key xibei-review-01 --focus '核对关键时间点与消费者知情权' | ConvertFrom-Json
uv run --locked por show $run.id
```

- `por clarify RUN_ID VERSION --answer 'QUESTION_ID=ANSWER'` 提交文本澄清。`--skip` 使用现有信息继续规划。
- `por approve RUN_ID VERSION` 批准当前 Brief。`--reject` 驳回，`--edit-file PATH` 提交新版本并继续等待审批。
- `por approve RUN_ID VERSION --revise '增加消费者知情权核对'` 请求 AI 修改。成功后刷新 `pending.version` 再审批，每次 Run 最多成功修改三次。
- `por run --key screenshot-01 --focus '核对上传声明' --image capture.png --image news.jpg` 提交文字和图片。
- `por cancel RUN_ID` 请求取消。`por retry RUN_ID --key retry-01` 对失败或取消的 Run 请求恢复，响应丢失时复用同一个键。完成后 `por report RUN_ID` 读取已提交的 Markdown。

SSE 可以在提交后订阅。重连时用最近收到的 `id` 作为 `Last-Event-ID`。

```powershell
curl.exe -N -H "Authorization: Bearer $env:POR_API_TOKEN" "http://127.0.0.1:8000/runs/$($run.id)/events"
```

| API | 合同 |
| --- | --- |
| `POST /runs` | 带 `Idempotency-Key` 提交，返回 `202` 与 Run 位置。同 owner 同键同请求复用 Run。可选 `images` 中每项含 `name`、`media_type`、`data`，数据为纯 base64。 |
| `GET /runs/{id}` | 查询状态、待决版本、批准后的 Brief、研究结果、报告、耗时和 Usage。 |
| `GET /runs/{id}/images/{position}` | 按从 0 开始的位置读取原始上传，Run 详情只返回图片元数据和识别结果。 |
| `GET /runs/{id}/events` | SSE。事件携带递增 `id` 和尝试 `generation`，支持 `Last-Event-ID`。 |
| `POST /runs/{id}/clarification`、`/approval` | 提交当前版本的人工决定。AI 修改发送 `{"version":1,"decision":"revise","feedback":"…"}`。旧版本、过期或已接收版本返回 `409`。 |
| `POST /runs/{id}/cancel` | 持久记录取消意图。 |
| `POST /runs/{id}/retry` | 带 `Idempotency-Key` 提交，返回 `202`。应用选择安全恢复切点，并继续使用同一个 Run ID。 |
| `GET /runs/{id}/report` | 返回已提交 Markdown。报告尚未交付时返回 `409`。 |

Run 查询、人工决定、报告、图片、事件、取消和重试均按已认证 owner 授权。图片支持 PNG、JPEG、WebP，最多四张，每张 4 MiB，合计 8 MiB，并校验解码和像素上限。图片内容保留为用户材料，外部研究证据保持独立。

## Context Harness 和工具

Manager 和每次 `as_tool()` 专业调用各有自己的 SDK 上下文、会话和调用记录。两类专业 Agent 共用本 Run 授权的证据索引。Manager 可以针对证据缺口再次委派同一角色，根据已有材料决定何时结束。SDK 负责会话历史和工具选择。

证据存储按 Run 和证据 ID 保存完整证据。短结果直接完整返回，长结果提供带 `next_offset` 的预览。`read_evidence` 和 `read_research` 可以按需回查，每页最多 2,400 字符。Harness 合并本次调用已显示的字符范围，原文显示完整后收起对应的回查入口。回查由 Hooks 记录，独立于业务工具与搜索额度，受模型预算和 SDK 轮次约束。普通 LLM 报告直接读取完整专业成果和完整结构化证据。

| 设置 | 默认值与用途 |
| --- | --- |
| `POR_L1_ENABLED` | `true`。设为 `false` 时内联同一批原文，便于与 L1 对照。 |
| `POR_EVIDENCE_PREVIEW_CHARS`、`POR_RESEARCH_PREVIEW_CHARS` | 360 和 900 字符，分别用于证据预览、Manager 收到的专业成果预览。 |
| `POR_MAX_MODEL_CALLS`、`POR_MAX_TOOL_CALLS`、`POR_MAX_SEARCH_CALLS` | 32、16、8。每次实际调用前在同一 Run 行锁下检查。 |
| `POR_ENABLE_TAVILY` | `false`。启用后由网络 Agent 使用 Tavily，Worker 读取 `TAVILY_API_KEY`。 |
| `POR_MCP_PLUGINS` | 默认空。可显式启用 `social-research`、`enterprise-research`，用逗号分隔。分别读取 `APIFY_TOKEN` 与 `QCC_API_KEY`。 |

搜索是业务工具的子集，同时使用两项额度。公开与知识库回放、Tavily、企业信息查询和 Apify Actor 搜索计入搜索。Apify 轮询及数据集读取只使用业务工具次数。Manager 通过 `as_tool()` 委派专业 Agent 和内部证据、成果回查均独立于这两项额度。

已启用的 MCP 插件仅对网络 Agent 装配。使用 SDK 的 Streamable HTTP 传输和 `FunctionTool` 转换，保留 Apify 原有的 Actor、运行查询和数据集白名单，限制单页数据集条数。企查查使用公司与风险查询入口，排除明确标注为写入的工具。

## 恢复与取消边界

- 接收请求的业务写入与 DBOS 入队同事务提交。人工决定与 `send_in_transaction` 同事务提交，Workflow 在 `recv_async` 持久等待。`POR_INTERACTION_SECONDS` 控制等待期限，默认为 86400 秒，同一次执行的手工编辑与 AI 修改沿用当前审批截止时间。
- DBOSRunner 对 Manager 的模型调用做 Step 日志。每个专业 Agent 是一个原生 `as_tool()` 调用，应用对整个专业调用设一个 Step，保存已完成调用的标识。Worker 重启时，从调用记录与原文存储重放已提交成果及其引用。未提交的专业调用可重新执行。成稿与最终交付各有独立提交边界。
- 取消与报告交付争用同一个 Run 行锁。取消先提交时拒绝新增调用，已准入调用在有限的模型请求超时内结算，Run 交付取消结果。报告先提交时，其已完成结果可继续读取。Worker 已停时，取消指令在恢复后处理。
- `POR_TOKEN_LIMIT` 以实际已结算 Token 为阈值，达到阈值后拦截新增模型调用。Usage 分别显示在途和未确认回执。恢复开始时会把上一执行留下的在途回执归类为未确认，已知 Usage 仍可查询。Step 重放复用业务结果，未提交 Step 的真实重试另行入账。
- 每个 Worker 的队列席位默认 4 个，可配置 `POR_WORKER_CONCURRENCY`。当前 DBOS 版本的人工等待占用席位。单实例故障恢复使用相同 executor ID 和相同应用版本。
- SSE 在读完当前终态事件后结束。断开连接只结束订阅。Worker 中断且 DBOS 仍可恢复时，客户端继续收到心跳。重试的事件使用新 `generation`，旧终态保留在历史中。
- 手动重试使用 DBOS 3.3.0 原生 rewind，复用安全日志前缀及其业务成果。`retry_pending` 表示重试意图已提交。若遇到临时错误，复用同一 `Idempotency-Key` 完成协调。每次实际外部调用继续计入同一 Run 的累计账本。

## 核心文件

| 文件 | 职责 |
| --- | --- |
| `api.py`、`cli.py` | owner 认证、HTTP 命令与查询、CLI 调试和 Worker 启动 |
| `runs.py` | PostgreSQL 持久化、幂等受理、原生收发与查询、取消和物理调用回执 |
| `workflow.py`、`brief.py` | 单 Workflow、文档化研究范围、澄清和版本化批准 |
| `runtime.py`、`agents.py` | 图片理解、规划、Brief 修改、DBOSRunner 和原生专业 Agent 委派 |
| `images.py`、`events.py`、`retry.py` | 上传校验、持久事件、业务切点和原生 rewind 协调 |
| `harness.py`、`models.py` | 调用上下文、SDK Hooks、业务工具及模型物理计量 |
| `tools.py`、`plugins.py` | 回放、分页、Tavily 和按角色装配的 SDK MCP 工具 |
| `data_platform/evidence.py`、`report.py` | 统一证据原文、预览与定位，以及普通模型成稿 |

西贝样本的研究窗口为 2025 年 9 月 10 日至 30 日。`WEB-xx` 记录收录的公开来源，`KB-xx` 记录标明合成属性的演练资料。[西贝样本及出处](src/por/data_platform/xibei-2025-09.json)

## 验证

`uv run --locked pytest -q tests/test_research.py tests/test_tools.py` 运行基础与工具测试。设置 `POR_TEST_DATABASE_URL` 后，用 `uv run --locked pytest -q tests/test_durable_runtime.py -k 'phase035 or cancellation_fences or long_evidence_and_isolated_specialists'` 验证本轮 PostgreSQL 边界及长证据恢复回归。实测创建独立测试数据库，启动真实 Worker。SSE 测试通过本机 HTTP 连接验证断线和重连。
