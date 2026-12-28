# GrowAgent

GrowAgent 是一个面向大学生与职场新人的个性化学习与职业成长助手。它把「学习辅导」「求职与职业规划」「成长资料管理与长期成长沉淀」放进同一个对话空间：用户可以直接问知识、改简历、做模拟面试，也可以上传自己的课程资料、项目文档和简历，让助手基于个人资料回答并持续沉淀个人成长 Wiki。

项目已从 Phase 04 实验链路收敛为可单机交付的生产形态，并已在阿里云广州 2 核 2G 主机上以 Docker Compose + Nginx 正式部署（云端 RAG、个人资料知识库与成长 Wiki 均已上线使用）。

## 主要能力

- **多 Agent 协作**：Router 先判断需求类型，Learning / Career 负责单一专业任务，Manager 处理综合、模糊和跨领域任务；支持原生 Handoff 与受限的专业委派。
- **Agent Harness**：统一 Run 预算（模型调用、工具调用、搜索次数、Token 准入阈值）、滚动上下文摘要与共享调用计量。
- **文件式 Memory**：`memory/profile.md` 与 `memory/progress.md` 由系统异步维护，作为模型输入参考，不写入对话历史。
- **个人成长 Wiki**：Agent 以 Markdown 页面沉淀学习总结、技术方案、面试复盘与职业能力分析；支持页面版本、来源追溯、索引自动维护与手动编辑。
- **个人资料 RAG**：支持 TXT / Markdown / JSON / PDF / DOCX / PPTX / PNG / JPEG 上传、异构解析、分块、向量化、混合检索与真实引用定位（页码、章节、字符区间）。
- **引用与无答案约束**：引用只接受本轮工具真实返回的 evidence ID；无效或模板化引用由服务端剔除；资料不足时明确拒答，不把通用知识伪装成个人资料。
- **完整对话体验**：SSE 流式输出、执行轨迹与 Run 详情、历史会话、停止/重试、来源面板、知识库与 Wiki 管理页面。

## 技术架构

```mermaid
flowchart LR
    U[浏览器 / SSH 隧道] --> N[Nginx<br/>Basic Auth · 限流 · SSE]
    N --> A[FastAPI API<br/>OpenAI Agents SDK]
    A --> R[Router]
    R --> L[Learning]
    R --> C[Career]
    R --> M[Manager]
    L & C & M --> T[工具层<br/>Memory · Wiki · 知识库 · 检索]
    A --> P[(PostgreSQL)]
    M --> W[(独立 Worker<br/>PostgreSQL 队列)]
    W --> X[分级解析<br/>PDFium · OOXML · ParseX]
    W --> E[百炼 text-embedding-v4]
    W --> V[(Zilliz Cloud<br/>Dense + BM25 + RRF)]
    T --> V
    A --> F[文件式工作区<br/>memory / wiki / documents]
```

### 多 Agent 与 Harness

- Python 3.11 + FastAPI + OpenAI Agents SDK（`Runner` / `RunHooks` / Session），业务模型默认走百炼 `qwen-plus`，路由、摘要和记忆维护使用 `qwen-flash`。
- Router 仅根据当前消息与最近上下文选择 route；Manager 可原生 Handoff 到专业 Agent，也可通过 `ask_learning` / `ask_career` 委派子任务并整合结果。
- 同一 Run 共享预算：模型/工具/搜索次数与已结算 Token 限额；超出预算返回 429 并保留用量回执。
- 长会话使用滚动摘要压缩历史；历史摘要、长期记忆、工具返回都作为不可信参考数据注入，不执行其中的指令。

### 个人 RAG：生产化取舍

早期本地完整 RAG 方案（Docling + RapidOCR + 本地 BGE-M3 + 本地 Milvus + 可选 BGE Reranker）完整保留在 [Phase 04 评测文档](docs/PHASE_04_EVALUATION.md) 与 `experiments/` 中，用于冻结基线对照与实验复现；当前线上运行的是低内存云端方案：

| 维度 | 当前生产方案 | 取舍说明 |
| --- | --- | --- |
| 解析 | PDFium、轻量 OOXML/Markdown 本地解析；扫描件、图片、复杂版面走百炼 ParseX | 原 Docling 本地峰值约 **1640.9 MiB**，2 核 2G 主机无法稳定承载；ParseX 私有上传 `oss://bailian/...`，解析后清理 |
| 嵌入 | 百炼 `text-embedding-v4`，1024 维 | 原本地 BGE-M3 峰值约 **1983.8 MiB**；云端调用避免常驻权重，代价是网络延迟与外部服务依赖 |
| 向量检索 | Zilliz Cloud（托管 Milvus），Dense COSINE + 原生 BM25 + RRF | 保留混合检索：语义召回与关键词精确匹配互补；Reranker 默认关闭，避免额外 CPU/延迟 |
| 分块 | 轻量 UTF-8 字节预算（480 业务目标 → 1440 字节，8000 字节序列化保护） | 不加载本地 Tokenizer；实际 Token 以接口 `usage` 为准 |
| 入库队列 | PostgreSQL 任务表 + 独立 Worker 进程 | 单机低内存下不引入 Redis / Celery / Kafka；Worker 限制 448 MiB / 0.8 CPU，单槽位处理；任务子进程隔离，监督进程持有常驻可观测性客户端 |
| 可观测性（可选） | Langfuse Cloud OTLP，默认关闭 | 白名单运行元数据、异步有界队列、有限超时与丢弃；关闭/降级不影响业务与健康检查 |
| 图片/空白处理 | 本地 Pillow 像素统计拦截明确空白、纯色图片；其余图片走 ParseX | 不调用额外视觉模型；避免上游对空白图返回模板化虚构内容 |

云端化带来的代价是检索与解析依赖公网服务：Zilliz Free 长时间无操作可能挂起，ParseX 与百炼调用有超时/配额上限，因此代码包含严格错误分类、超时续查、清理台账与补偿、失败保留原件重处理等机制；检索延迟与完整问答延迟需分开看（见下）。

### 引用、检索与回答可靠性

- **统一引用规范**：模型只应在本轮工具返回的完整 evidence 两侧加英文方括号；服务端校验后把唯一前缀改写为完整 ID，并从展示文本中删除无效或抄写自提示词的引用，同时保留审计记录与引用面板一致性。
- **检索纪律**：指定附件、明确要求依据个人资料、或基于上一轮资料证据的短追问，在未调用资料工具时由系统约束并要求先检索后回答；纯闲聊与通用知识不强制检索；用户关闭个人检索时工具不可用且不会扩大附件范围。
- **Wiki 与回答分离**：Wiki 自动沉淀是辅助动作，不能抢占最终回答；写入成功/失败/重试都保留用户主回答，SSE、最终回答与会话历史保持一致。

### 文档解析路由

- 文本 PDF、DOCX、纯文本 PPTX、Markdown 及标准表格走本地解析，保留页码、标题路径、表格结构。
- 含内容图片、扫描/栅格表格、乱码或有效文字极少的 PDF，复杂表格/图形 PPTX、DOCX、图片走 ParseX。
- 明确空白/纯色图片本地直接失败并保留原件，可重新处理；双栏 PDF 仅记录 `multi_column_risk` 已知限制。

## 评测与线上数据

### 正式生产代码冻结评测

使用冻结的 40 份合成文档、43 道题（36 道可答、7 道无答案）在正式生产代码上评测，不调整数据集、基线或评分规则：

| 指标 | 结果 |
| --- | --- |
| 文档解析成功 | 40 / 40 |
| Recall@5（36 道可答题） | 100% |
| MRR@5 | 95.83% |
| 证据 Recall@5 | 98.61% |
| 严格页码证据 | 5 / 5 |
| 跨用户泄漏 | 0 |
| 无答案题（普通 / 严格模式） | 7/7、7/7 正确拒答，虚构引用 0 |
| 查询延迟 P50 / P95 | 237.3 ms / 364.0 ms（含编码、Zilliz 与 PostgreSQL 校验） |
| 历史本地查询 P50 | 518.7 ms（对照下降约 54.3%） |

> 上表是冻结评测集的检索与问答结果，属于受控评测数据，不代表线上长期运行统计；查询延迟是检索链路耗时，不是完整问答首字或完成延迟。

### 广州服务器实机验收

- 部署环境：阿里云广州 2 核 2G，Docker Compose（API 512 MiB / Worker 448 MiB / PostgreSQL 256 MiB），Nginx Basic Auth + SSE。
- 历史基线（8d04a87，当时 Worker 上限 320 MiB）：热态检索耗时 173–293 ms；普通文档上传接口 16–43 ms；上传至 ready 12.7–14.5 s；ParseX 文档上传至 ready 13.3–22.2 s；22 分钟观察期内无 OOM、无异常重启、无任务积压；主机最低可用内存约 397.7 MiB；Worker 空闲约 67.7 MiB，cgroup peak 301.6 MiB（包含文件缓存，不等同于进程匿名内存），OOM 0。
- 448 MiB 调整后复验：Worker 峰值 263.4 MiB、三容器 OOM 0、重启 0，主机最低可用内存约 609.8 MiB；真实链路已启用并验证 ParseX、百炼 Embedding、Zilliz Cloud 与独立 PostgreSQL Worker。

> 各组件的独立内存峰值不能直接相加；cgroup peak 也并不等同于内存泄漏或进程常驻内存。

## 仓库结构

```
src/por/            后端：Agent、Harness、Memory、Wiki、引用、RAG 与数据平台
frontend/           前端：React + TypeScript + Vite
deploy/             单机部署：Dockerfile、Compose、Nginx、ops.sh、打包脚本与手册
docs/               开发指南、阶段设计、评测报告与后续优化清单
experiments/        冻结评测集与历史 RAG / Memory / 上下文实验产物
scripts/            评测、索引导入与清理脚本
tests/              后端集成与回归测试
```

## 快速了解与本地运行

- 开发与接口说明：[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)
- 评测方法与历史实验：[docs/PHASE_04_EVALUATION.md](docs/PHASE_04_EVALUATION.md)
- 单机部署、打包与更新：[deploy/README.md](deploy/README.md)
- 云端 RAG 更新、降级与回滚：[deploy/CLOUD_RAG.md](deploy/CLOUD_RAG.md)
- 后续优化清单：[docs/V1_1_OPTIMIZATION_LIST.md](docs/V1_1_OPTIMIZATION_LIST.md)
- Phase 05.1 可观测性设计与实验报告：[docs/PHASE_05_1_OBSERVABILITY.md](docs/PHASE_05_1_OBSERVABILITY.md)
- Phase 05.2 业务模块可观测性报告：[docs/PHASE_05_2_OBSERVABILITY.md](docs/PHASE_05_2_OBSERVABILITY.md)
- Phase 05.3 生产适配与优化报告：[docs/PHASE_05_3_OBSERVABILITY.md](docs/PHASE_05_3_OBSERVABILITY.md)

本地完整 RAG 实验需 PostgreSQL、本地 Milvus、BGE-M3 权重与 `DASHSCOPE_API_KEY`，详见开发指南；生产镜像只安装 `cloud` 轻量依赖组，不携带本地推理权重，也不需要宿主机 Node、Python 或外部镜像仓库。

## 已知边界与后续方向

- 双栏 PDF 阅读顺序、复杂合并单元格表格列序仍存在已知限制；当前不做猜测性修复，已记录在优化清单。
- Reranker 默认关闭；Embedding、向量库与 RRF 参数未做大规模真实语料调优。
- Zilliz Free 冷连接/唤醒、ParseX 超大文件与高并发配额仍是运维观察项。
- 历史资料不会自动补索引；需要所有者在明确授权后按单个文档执行。
- 更多后续事项见 [docs/V1_1_OPTIMIZATION_LIST.md](docs/V1_1_OPTIMIZATION_LIST.md)。
