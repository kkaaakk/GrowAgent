# Public Opinion Research V2

阶段 02 使用 PostgreSQL 和 DBOS 单 Workflow 执行西贝舆情研究。FastAPI 异步受理请求。研究经过规划、按需澄清、Brief 审批、Manager 派工、研判综合和 Markdown 交付。

## 本地运行

使用 Python 3.11 和 `uv` 安装依赖。以下命令启动一个独立的本机 PostgreSQL 实例。

```powershell
uv sync --locked
docker run --rm --detach --name por-v2-postgres `
  -e POSTGRES_USER=por -e POSTGRES_PASSWORD=por-local-dev -e POSTGRES_DB=por_v2 `
  -p 127.0.0.1:55482:5432 postgres:17.6
$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55482/por_v2'
```

Worker 从进程环境读取模型凭据。默认 `POR_PROVIDER=deepseek` 读取 `DEEPSEEK_API_KEY`，模型为 `deepseek-flash`。`POR_PROVIDER=volcengine` 读取 `ARK_API_KEY`，模型默认 `doubao-seed-2-0-mini-260428`。`POR_MODEL` 可覆盖供应商的默认模型名。提交时保存本次 Run 的配置和案例版本。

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
- `por cancel RUN_ID` 请求取消。完成后 `por report RUN_ID` 读取已提交的 Markdown。

| API | 合同 |
| --- | --- |
| `POST /runs` | 带 `Idempotency-Key` 提交，返回 `202` 与 Run 位置。同 owner 同键同请求复用 Run，同键异请求返回 `409`。 |
| `GET /runs/{id}` | 查询状态、待决版本、批准后的 Brief、研究结果、报告、耗时和 Usage。 |
| `POST /runs/{id}/clarification`、`/approval` | 提交当前版本的人工决定。旧版本、过期或已接收版本返回 `409`。 |
| `POST /runs/{id}/cancel` | 持久记录取消意图。 |
| `GET /runs/{id}/report` | 返回已提交 Markdown。报告尚未交付时返回 `409`。 |

Run 查询、人工决定、报告和取消均按已认证 owner 授权。

## 恢复与取消边界

- 接收请求的业务写入与 DBOS 入队同事务提交。人工决定与 `send_in_transaction` 同事务提交，Workflow 在 `recv_async` 持久等待。`POR_INTERACTION_SECONDS` 控制等待期限，默认为 86400 秒，手工编辑沿用当前审批截止时间。
- DBOSRunner 对 Manager 的模型调用做 Step 日志。每个专业 Agent 是一个原生 `as_tool()` 调用，应用对整个专业调用额外设一个 Step，保存其结果和证据 ID。Worker 重启时，已提交的专业结果直接重放，并从冻结样本恢复引用，未提交专业调用可重新执行。成稿与最终交付各有独立提交边界。
- 取消与报告交付争用同一个 Run 行锁。取消先提交时拒绝新增调用，已准入调用在有限的模型请求超时内结算，Run 交付取消结果。报告先提交时，其已完成结果可继续读取。Worker 已停时，取消指令在恢复后处理。
- `POR_TOKEN_LIMIT` 以实际已结算 Token 为阈值，达到阈值后拦截新增模型调用。进程中断时尚未收到回执的调用保留为未确认，已知 Usage 仍可查询。恢复未提交 Step 可能再次访问供应商。
- 每个 Worker 的队列席位默认 4 个，可配置 `POR_WORKER_CONCURRENCY`。当前 DBOS 版本的人工等待占用席位。单实例故障恢复使用相同 executor ID 和相同应用版本。

## 核心文件

| 文件 | 职责 |
| --- | --- |
| `api.py`、`cli.py` | owner 认证、HTTP 命令与查询、CLI 调试和 Worker 启动 |
| `runs.py` | PostgreSQL 持久化、幂等受理、原生收发与查询、取消和物理调用回执 |
| `workflow.py`、`brief.py` | 单 Workflow、文档化研究范围、澄清和版本化批准 |
| `runtime.py`、`agents.py` | 规划、DBOSRunner 和原生专业 Agent 委派 |
| `models.py`、`report.py` | 调用准入与实际 Usage、普通模型成稿和证据索引 |
| `data_platform/evidence.py` | 阶段 01 证据契约及冻结案例回放 |

西贝样本的研究窗口为 2025 年 9 月 10 日至 30 日。`WEB-xx` 记录收录的公开来源，`KB-xx` 记录标明合成属性的演练资料。[西贝样本及出处](src/por/data_platform/xibei-2025-09.json)

## 验证

`uv run --locked pytest -q` 运行基础测试。设置 `POR_TEST_DATABASE_URL` 可执行聚焦的 PostgreSQL 实测。实测在指定服务器创建临时数据库，启动真实 DBOS Worker 进程，模型响应由固定夹具提供。覆盖事务入队、审批版本、审批中断、专业成果复用、报告阶段中断及取消与报告提交竞态。
