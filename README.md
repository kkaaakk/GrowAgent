# <img src="frontend/public/favicon.svg" width="32" alt=""> GrowAgent

**个性化学习与职业成长助手 · V1.0**

GrowAgent 帮大学生和职场新人把学过的知识用到项目和求职中。你可以带着一份简历和一篇项目笔记，先弄懂一个技术难点，再练习怎么向面试官讲清楚。下次打开新对话时，还能接着上次的复盘继续练。

[快速体验](#快速体验) · [运行完整对话](#运行完整对话) · [工作原理](#工作原理) · [评测与局限](#评测与局限) · [开发指南](docs/DEVELOPMENT.md)

![GrowAgent 对照项目设计和简历解释消息去重，右侧列出回答引用的资料片段](frontend/docs/screenshots/04-references-live.png)

*使用示例资料进行项目复盘的实机截图。点击回答中的引用编号，可以对照原文，核实哪些方案已经实现，哪些还需要验证。*

## 从一道问题到一次模拟面试

假设你是统计学专业的学生，正在准备数据分析实习。简历里写了一个用户行为分析项目，面试官问「同一条消息被消费两次，报表会多算吗？」你可以这样练习。

| 步骤 | 试着这样问 |
| --- | --- |
| 先弄懂原理 | 用一张只有五行的点击记录表，演示重复消息怎样影响点击量和独立访客数。最后出一道题，等我作答。 |
| 核对项目经历 | 对照我的简历和项目设计，找出我们实际用过的去重方案。标出出处，把文档里没写的内容单独列出来。 |
| 模拟面试 | 你来当面试官。每次只问一个问题，根据我的回答追问，最后指出哪些说法缺少依据。 |
| 下次继续 | 把今天答错的两点和待验证的方案写进成长 Wiki。下次请从其中一个问题开始考我。 |

**个人资料、成长 Wiki 和长期记忆各自保存什么？**

- [个人资料](frontend/docs/screenshots/07-document-preview.png) 保存你上传的原文。启用资料检索后，可以从回答回到简历、课件和项目笔记中的对应位置。
- [成长 Wiki](frontend/docs/screenshots/08-wiki-read.png) 保存可编辑的学习总结、技术决策和面试复盘。你可以关闭自动保存，按需指定要留下的内容。
- [我的记忆](frontend/docs/screenshots/11-memory-live.png) 记录个人背景、偏好和近期进度。你可以查看、更正或清空这些信息。

## 快速体验

只想看看界面和交互，可以用 Node.js 和 npm 启动演示模式。演示使用模拟数据，无需数据库或模型密钥。以下命令使用 PowerShell。

```powershell
git clone https://github.com/kkaaakk/GrowAgent.git
Set-Location GrowAgent
npm --prefix frontend ci
$env:VITE_USE_MOCKS = 'true'
npm --prefix frontend run dev
```

打开 [本地界面](http://127.0.0.1:5173)，确认显示「演示数据 · Mock」。试着发送一条消息，再打开执行详情、引用来源和成长 Wiki。要切换到真实对话，先按 Ctrl+C 停止演示。

## 运行完整对话

需要 Python 3.11+、uv、PostgreSQL、Node.js 和 npm。下面用 Docker 在本机启动开发数据库，默认模型服务为 DashScope。**真实对话会产生模型调用费用**。模型密钥只配置在后端，请勿填入浏览器。

### 1. 启动后端

在仓库根目录打开 PowerShell，先为当前进程配置 `DASHSCOPE_API_KEY`。例如，在 PowerShell 7 中运行 `$env:DASHSCOPE_API_KEY = Read-Host -MaskInput "DashScope API Key"`。首次运行时创建开发容器，已有 PostgreSQL 实例可跳过此步并修改下方连接串。

```powershell
docker run -d --name growagent-dev -p 127.0.0.1:55493:5432 -e POSTGRES_USER=growagent -e POSTGRES_PASSWORD=local-dev-only -e POSTGRES_DB=growagent postgres:17
docker exec growagent-dev pg_isready -U growagent -d growagent
```

等检查返回 `accepting connections` 后继续。若容器已停止，用 `docker start growagent-dev` 重新启动。

```powershell
uv sync --locked
$env:POR_DATABASE_URL = 'postgresql+psycopg://growagent:local-dev-only@127.0.0.1:55493/growagent'
$env:POR_API_TOKENS = '{"local":"local-development-token"}'
$env:POR_ENABLE_RAG = 'false'
uv run --locked uvicorn por.api:app --host 127.0.0.1 --port 8000
```

打开 [健康检查](http://127.0.0.1:8000/health) 确认服务已启动。示例密码和令牌仅供本机开发。Python 发行名为 `growagent`，导入路径 `por` 和 `POR_*` 配置沿用已有部署约定。

### 2. 启动前端

另开一个 PowerShell 窗口，进入仓库根目录。若已按上面的演示步骤安装依赖，可跳过第一行。

```powershell
npm --prefix frontend ci
$env:VITE_USE_MOCKS = 'false'
npm --prefix frontend run dev
```

打开 [GrowAgent](http://127.0.0.1:5173)，在「设置」中填入 `local-development-token`，新建对话，试试上表中的第一道题。

### 3. 按需开启检索

基础配置可用来对话、模拟面试、管理记忆和 Wiki。要复现截图中的资料引用，先[启用个人资料检索](docs/DEVELOPMENT.md#启用个人资料检索)，再上传资料，等处理状态变为 `ready`。联网检索可单独开启，详见[环境变量](docs/DEVELOPMENT.md#环境变量)。

## 工作原理

React 前端通过 FastAPI 发送消息，使用 SSE 展示回答和工具执行过程。后端基于 OpenAI Agents SDK，按问题类型选择处理路径。

| 问题 | 处理路径 |
| --- | --- |
| 学习辅导或求职指导 | [Router](src/por/agents.py) 将单一意图直接交给 Learning 或 Career。 |
| 同时涉及学习与职业规划 | Manager 可以分别委派两位专业 Agent，再综合结果。 |
| 需要查证个人资料 | [检索服务](src/por/rag/) 用 BGE-M3 和 BM25 从 Milvus 召回片段，合并排序后按需回查原文。 |
| 需要延续上次的进度 | PostgreSQL 保存会话和执行记录，用户工作空间保存 [Markdown 记忆](src/por/memory.py) 和 Wiki。 |

在[执行详情](frontend/docs/screenshots/03-execution-details.png)里可以查看本轮使用的 Agent、工具和用量。引用面板会区分回答实际引用的来源与仅检索到的片段。

## 评测与局限

以下结果来自仓库中保存的 V1.0 对照实验。各项使用不同的合成样本和评价标准，不能据此推断真实用户的整体成功率。

| 评测问题 | 观察结果 |
| --- | --- |
| 记忆能跟上信息变化吗？ | 5 位合成用户各对话 20 轮。20 道信息变更题中，17 道只保留新值，2 道新旧并存，1 道只保留旧值。 |
| 检索能找到依据吗？ | 40 份资料、60 道题。混合检索在 49 道可答题上均能在前 5 项命中，证据召回率为 97.96%。其余 11 道无答案、错误前提或用户隔离测试题也都返回了相似片段，仍需判断材料是否足以作答。 |
| Wiki 能跨会话复用吗？ | 6 个跨会话案例中，开启 Wiki 自动保存时答对 6 个，关闭时答对 5 个。在全部 12 组任务中，开启自动保存后总 Token 用量增加了 131.6%。 |

**引用也需要核对。** 人工复核发现，回答可能引用了正确的文档，却补充了原文没有的延迟数字。把项目指标写进简历前，请回到原文验证。

[评测方法与失败案例](docs/PHASE_04_EVALUATION.md) · [实验结果汇总](experiments/evaluation/results/REPORT.md) · [复现实验](experiments/evaluation/README.md)

## 开发文档

- [开发指南](docs/DEVELOPMENT.md) · 本地配置、API 示例、数据存储、测试与可选依赖
- [前端开发](frontend/README.md) · [接口与流式事件](frontend/docs/API_INTEGRATION.md) · [界面截图](frontend/docs/screenshots/)
- [长期记忆](docs/PHASE_02_MEMORY.md) · [个人知识库与 Wiki](docs/PHASE_03_DATA_PLATFORM.md) · [前后端联调记录](docs/PHASE_03_4_JOINT_ACCEPTANCE.md)
