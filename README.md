# Public Opinion Research V2

阶段 01 提供一条可回放的企业舆情研究链路。Manager 通过 OpenAI Agents SDK 调用网络检索和知识库检索两个专业 Agent，汇总后由一次普通模型调用生成带证据索引的 Markdown 报告。

## 本地运行

使用 Python 3.11 和 `uv` 安装依赖。

```powershell
uv sync --locked
```

模型凭据从进程环境读取。默认使用 `DEEPSEEK_API_KEY` 和 `deepseek-flash`。火山方舟可用 `ARK_API_KEY`，将 `POR_PROVIDER` 设为 `volcengine` 后默认使用 `doubao-seed-2-0-mini-260428`。可通过 `POR_MODEL` 指定所选供应商的其它模型。

```powershell
$env:POR_PROVIDER = 'volcengine'
uv run --locked por run --case xibei-2025-09 --focus '核对关键时间点与消费者知情权'
```

CLI 输出 Markdown，Run ID 和保存路径写到标准错误。把输出的 Run ID 传给 `por show` 可读取完整 JSON。设置 `POR_TOKEN_LIMIT` 可启用按已结算 Token 的停止阈值。已在途调用可能使最终总量跨过阈值，后续模型调用会被拦截。

## FastAPI

```powershell
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

`POST /runs` 同步运行研究并返回 Run 记录，`GET /runs/{run_id}` 回查记录，`GET /health` 检查服务是否在线。

```powershell
$run = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/runs' `
  -ContentType 'application/json' -Body '{"case_id":"xibei-2025-09"}'
$run.report.markdown
```

每次完成或失败的研究运行保存到 `.runs/<run-id>.json`，也可通过 `POR_RUN_DIR` 指定目录。记录包含请求、样本版本、非密钥模型配置、用过的结构化证据、Manager 结论、报告、耗时与各次模型 Usage。供应商缺失的用量保留为未知。已开始且失败的运行可通过错误响应中的 Run ID 回查。

## 可回放样本

西贝预制菜事件的研究窗口为 2025 年 9 月 10 日至 30 日。样本复用了原项目西贝案例的公开报道要点与记录编号，并为监管表态附上市场监管总局发布页。`WEB-xx` 是可回查的公开记录，`KB-xx` 是标有合成属性的企业演练资料。样本只代表固定窗口和收录来源。报告索引由程序根据证据 ID 生成。[西贝样本及出处](src/por/data_platform/xibei-2025-09.json)

## 核心代码

| 文件 | 职责 |
| --- | --- |
| `api.py`、`cli.py` | HTTP 入口和 CLI 调试入口 |
| `runtime.py` | 研究执行、输出检查和本地 Run 记录 |
| `agents.py`、`tools.py` | 三个 Agent 的定义、SDK 原生委派及来源专属工具 |
| `data_platform/evidence.py` | 结构化证据契约、样本读取和 Run 证据快照 |
| `models.py`、`report.py` | 模型接入、Usage 结算、Markdown 生成和引用索引 |

```powershell
uv run --locked pytest -q
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
```

测试使用本地模拟模型响应，实际运行 SDK 原生的 Manager 委派和两个检索工具。真实模型验收使用同一个 FastAPI `/runs` 入口。
