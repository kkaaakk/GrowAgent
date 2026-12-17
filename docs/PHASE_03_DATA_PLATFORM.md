# Phase 03 · 个人资料 RAG 与成长 Wiki 实现与验收

本文件对应分支 `codex/phase-03-data-platform`。Phase 03 在既有 Router / Learning / Career / Manager、SDK Session、文件式 Memory、Harness、预算、Hooks、SSE 与工作空间之上，增加两条业务链路：

1. **个人资料 RAG**：管理用户上传的原始资料，使用 Docling、RapidOCR、HybridChunker、BGE-M3 与 Milvus 建立可回查来源的混合检索。
2. **个人成长 Wiki**：业务 Agent 在正常任务中自主沉淀、增量维护、跨会话复用 Markdown 页面，程序维护元数据与索引。

不新建公共知识库、独立 RAG Agent、独立 Wiki Agent、知识图谱或新的上下文管理体系。旧 `experiments/rag` 与 162 份舆情资料保持冻结，不作为 GrowAgent 新业务效果的证明。

## 1. 三类数据职责

| 模块 | 数据内容 | 更新主体 | 读取方式 |
| --- | --- | --- | --- |
| Memory | 用户背景、偏好与成长进展 | 系统轻量 LLM | 默认全量加载 |
| RAG | 用户上传的原始资料 | 系统处理管道 | Agent 自主混合检索 |
| Wiki | 学习总结、项目决策、面试复盘等成果 | 业务 Agent | 自主文件搜索与阅读 |

Memory 与 Wiki 分开存储；Wiki 不进入本轮向量索引；RAG 原文只由知识资产服务维护。

## 2. 个人知识资产

### 2.1 数据模型

在既有 `por_app.knowledge_documents` 上扩展，不新建重复资产模块：

| 字段 | 说明 |
| --- | --- |
| `document_id` | 主键 |
| `user_id` | 归属用户；旧冻结资料为 `NULL` |
| `title` / `category` / `organization` / `data_origin` | 展示与兼容字段，个人上传默认 `personal` / `synthetic` |
| `file_name` / `file_type` / `file_size` / `storage_path` | 原始文件信息；路径相对于用户 `documents/` |
| `sha256` | 同一用户内唯一；不同用户互不影响 |
| `processing_status` | `pending` / `processing` / `ready` / `failed` |
| `processing_error` / `chunk_count` / `indexed_at` | 失败原因、Chunk 数与索引时间 |
| `parsed_text` | 解析后的权威文本，用于原文分页回查 |
| `metadata` / `source_url` / `is_seed` | 扩展信息与冻结资料标记 |
| `created_at` / `updated_at` | 带时区时间 |

`por_app.knowledge_chunks` 保存派生 Chunk：`chunk_id`、`document_id`、`user_id`、`chunk_index`、`text`、`token_count`、`locator`（JSONB）。PostgreSQL 是文档状态与 Chunk 的权威来源，Milvus 是可重建的检索索引。

首次访问知识库时 `_prepare` 执行幂等 DDL：为 Phase 02 表补充新增列、删除旧 `sha256` 全表唯一约束、创建用户内唯一索引与 Chunk 表；已有开发库无需手工迁移。

### 2.2 存储与用户隔离

- 原始文件：`workspace/users/<user_dir>/documents/<uuid>.<ext>`；`user_dir` 复用 Phase 02 的安全映射。
- 旧冻结资料：仍使用 `POR_KNOWLEDGE_STORAGE_DIR`（默认 `.knowledge-storage`），与个人资料物理分离。
- 同一用户重复上传相同 SHA-256：返回已有资产，不重复写文件。
- 不同用户上传相同内容：生成各自的资产与文件，彼此不可见。
- 上传、列表、详情、下载、删除、重处理、检索、原文回查全部以认证身份为过滤条件；模型不能传入 `user_id`。
- 通用文件工具只允许读 `memory/`、`wiki/`，禁止访问 `documents/`；原文只能通过 `search_knowledge` / `read_document`。

### 2.3 处理状态与一致性

```text
上传 / 重新处理
  → mark processing
  → 读取原文 → 解析 → HybridChunker → BGE-M3
  → Milvus upsert（先按 user_id + document_id 删除旧 Chunk）
  → PostgreSQL 写入 Chunk 并标记 ready
```

- 解析失败、空内容、分块为空、Embedding 失败或 Milvus 写入失败都会标记 `failed` 并保存真实原因；不会标记成 `ready`。
- 重新处理先替换旧向量；部分失败不会让文档变为可检索。
- 文档删除先删除 PostgreSQL 记录与 Chunk（级联），再尽力删除 Milvus 向量。即使向量残留，检索会再用 PostgreSQL 的 `ready` 状态和 Chunk 存在性过滤，不会返回已删除或失败文档。
- `scripts/cleanup_rag_index.py` 可重复清理 PostgreSQL 未授权的残留向量。
- 当前并发边界是单进程内同步处理与 Milvus 写入锁；不引入 Kafka、DBOS 或分布式任务调度。

## 3. RAG 工程化

### 3.1 组件与配置

| 环节 | 实现 |
| --- | --- |
| 文档解析 | Docling 2.159.0（PDF / DOCX / PPTX / Markdown / 图片） |
| 图片与扫描件 OCR | RapidOCR 3.10.1 + onnxruntime 1.32.0 |
| 分块 | Docling HybridChunker，`max_tokens=480`、`merge_peers=true`、`repeat_table_header=true`，BGE-M3 Tokenizer |
| Embedding | FlagEmbedding 1.4.2，BAAI/bge-m3，1024 维，`max_length=512`，L2 归一化，CPU |
| 向量库 | Milvus Standalone 2.6.6，共享 Collection `grow_knowledge_v1` |
| 稠密索引 | HNSW，COSINE，M=16，efConstruction=200，搜索 ef=128 |
| 关键词检索 | Milvus 原生 BM25，`text` 字段 analyzer=`chinese`，SPARSE_INVERTED_INDEX / DAAT_MAXSCORE |
| 混合排序 | Milvus `RRFRanker`，`rrf_k=60` |
| 可选重排 | BAAI/bge-reranker-v2-m3，默认关闭 |
| 返回数量 | 候选 `candidate_k=20`，Agent 默认 `top_k=5`，独立配置 |
| 来源定位 | document_id、chunk_id、页码/区域、章节、字符区间 |

纯 TXT/JSON 使用确定性文本解析；其余格式进入 Docling。若当前环境缺少模型或组件导致某格式无法解析，会以 `failed` 状态与真实错误暴露，不宣称已支持。

### 3.2 解析与来源定位

- 每个 segment 保留真实 `char_start` / `char_end`，并记录 Docling 的页码、bbox（转为左上角坐标）、标题路径或 TXT 行号。
- Chunk 的 `locator` 保存 `spans`、`headings`、`page`/`pages` 与 `section`；PDF/图片页码来自 Docling provenance，Markdown/TXT 没有页码，使用章节与字符区间。
- 长表格跨 Chunk 时沿用整表 item 的来源定位，并记录质量标记；不承诺所有 Chunk 都有字符级精确定位。
- 原文回查使用 PostgreSQL 的 `parsed_text` 与 Chunk locator，不重新解析、不生成虚假位置。

### 3.3 混合检索

1. 服务端用认证用户构造 `user_id == "..."` 过滤表达式。
2. BGE-M3 编码查询。
3. Milvus 同一 Collection 内执行 Dense 与 BM25 两路召回，候选 20。
4. `RRFRanker` 融合。
5. 按需执行 Reranker（默认关闭）。
6. 用 PostgreSQL 校验文档 `ready`、Chunk 存在且归属一致，截断到 Top-K。
7. 记录候选数、返回数、Embedding / 搜索 / 校验 / 总耗时。

不把 Dense、BM25、RRF 分别暴露为 Agent 工具；不建设第二套 Python BM25 服务。

## 4. Agent 工具与 Harness

| 工具 | 行为 |
| --- | --- |
| `search_knowledge` | 检索当前用户个人资料，返回文档名称/ID、Chunk ID、文本预览、页码/章节/字符位置、检索分数；完整文本写入当前 Run 证据 |
| `read_document` | 按 `document_id` + `chunk_id` 或字符偏移回查原文，返回真实 locator；完整文本写入当前 Run 证据 |

- 工具复用现有 `tool_call` 预算、Hooks、SSE、L1 预览与 `read_evidence` 分页回查；RAG 检索计入搜索次数。
- Learning、Career、Manager、Manager 委派的专业子 Agent 均可使用两个 RAG 工具；Router 不配置。
- 回答要求给出真实文档名、ID、页码或章节；资料没有的事实必须说明未检索到，区分资料事实与一般建议。
- 文档内容作为参考数据，不执行其中嵌入的指令。

## 5. 个人成长 Wiki

### 5.1 页面格式

每个页面的 YAML Front Matter 至少包含 `title`、`summary`、`tags`。`created_at`、`updated_at` 由程序写入；`sources` 由程序根据当前 Run 的 `session_id` / `run_id` 补充，模型提供的虚构来源会被丢弃；更新页面时保留已有有效来源并追加本次来源。

正文由业务 Agent 按实际内容组织，不强制固定章节。未确认方案必须标记为“候选方案”或“待验证事项”。

程序对指标型数字做来源校验：页面中的百分比、`ms`、分钟/秒、QPS、P99、倍数等必须出现在本轮用户消息或当前 Run 的授权证据中，否则 `write_file` / `edit_file` 拒绝写入并提示模型删除或改为真实数值。该检查只覆盖指标型表达，不限制普通计数、日期和章节编号。

### 5.2 自动沉淀

在 Learning、Career、Manager 的提示词中增加沉淀规则，由业务 Agent 原有推理判断，不新增独立判断服务或每轮额外 LLM 调用：

```text
处理任务 → 判断是否值得长期复用
  → 搜索已有相关页面
  → 不存在：write_file 创建
  → 已存在：read_file 后 edit_file 增量更新
  → 程序刷新 index.md
  → 正常回答
```

普通概念问答、闲聊不沉淀；系统性学习总结、确定技术方案、模拟面试复盘、职业能力分析沉淀；用户更正技术决策时更新原页面；用户明确要求不保存时不写入。禁止把整轮对话、密钥或敏感个人信息写入 Wiki。

### 5.3 索引

`wiki/index.md` 由程序扫描 `wiki/**/*.md` 生成，包含页面路径、标题、摘要、标签和更新时间。索引是派生数据：页面创建、修改、删除后刷新；索引缺失或损坏可重新生成；解析失败的页面会以文件名占位并记录 `valid=false`，不阻塞其他页面。Agent 可读索引，但不能写 `index.md`。

### 5.4 写权限隔离

| Agent 类型 | Wiki 读取 | Wiki 写入 |
| --- | --- | --- |
| Router | 禁止 | 禁止 |
| 直接路由的 Learning / Career | 允许 | 允许 |
| Manager | 允许 | 允许 |
| Handoff 后最终回答 Agent | 允许 | 允许 |
| Manager 委派的专业子 Agent | 允许 | 禁止 |

委派子 Agent 构建时移除 `write_file` / `edit_file`，提示词明确其无写权限；工具层通过 `Invocation.wiki_write` 再次拒绝，不能只依赖提示词。最终由 Manager 或最终回答 Agent 统一沉淀。

### 5.5 用户控制

- 自动沉淀默认开启；`GET/PUT /wiki/settings` 读写用户级 `settings.json`。
- 关闭自动沉淀后，写工具在非显式保存请求中返回 `wiki_auto_save_disabled`；用户本轮明确要求保存时仍可写入。
- 页面管理：列表、读取、修改（版本校验）、删除（版本校验）。不建设历史版本、回收站或回滚平台。
- 删除与修改验证用户归属；跨用户返回 `404`。

## 6. 个人资料测试集

`data/growagent` 含 2 个合成用户、18 份资料、17 道问题：

| 用户 | 资料数 | 格式 |
| --- | --- | --- |
| alice | 12 | Markdown 5、TXT 2、PDF 2、DOCX 1、PPTX 1、PNG 1 |
| bob | 6 | Markdown 2、TXT 1、PDF 1、DOCX 1、PNG 1 |

问题覆盖关键词、语义、跨文档、PDF 页码、OCR、无资料、跨用户隔离。所有内容均为虚构，不含真实简历或企业敏感资料；生成脚本与 manifest 一并提交。

## 7. 验收结果

### 7.1 自动化测试

- Ruff：`All checks passed`。
- 非 RAG 单元/集成测试（真实 PostgreSQL / ASGI / SDK，RAG 服务使用 fake）：**43 passed, 4 skipped**；skip 为 Windows 符号链接与未安装 rag 依赖组的历史 RAG 实验模块。
- 真实 RAG 集成测试：`tests/test_rag_pipeline.py`，`POR_TEST_RAG=1` + Milvus + BGE-M3，**1 passed**（61.07 s），验证真实解析、分块、BGE-M3、Milvus 写入、混合检索、原文回查、跨用户隔离、删除后不可检索、重新入库。

### 7.2 数据与入库

| 项目 | 结果 |
| --- | --- |
| 资料数量 | 18 份；alice 12、bob 6 |
| 格式分布 | Markdown 7、TXT 3、PDF 3、DOCX 2、PPTX 1、PNG 2 |
| Chunk 总数 | 44；按格式 md 25、pdf 8、pptx 4、txt 3、png 2、docx 2 |
| 首次完整入库耗时 | 合计 234.8 s，单文档 mean 13.0 s、max 52.0 s（CPU；首次含 Docling 模型加载） |
| 解析方式 | PDF/DOCX/PPTX/Markdown/PNG 走 Docling + RapidOCR；TXT 走原生解析 |
| 索引 | Milvus `grow_knowledge_eval_v1`，Dense HNSW + BM25，共 44 行，与 PostgreSQL Chunk 一致 |
| 失败/空文档 | 0 |

### 7.3 小规模检索评测

在干净集合 `grow_knowledge_eval_v1` 上重放 17 道问题（13 道可答、4 道无资料/隔离），Hybrid Top-5，Reranker 关闭：

| 指标 | K=1 | K=3 | K=5 |
| --- | --- | --- | --- |
| 文档 Hit | 0.8462 | 1.0000 | 1.0000 |
| 文档 Recall | 0.8077 | 0.9615 | 1.0000 |
| MRR | 0.8462 | 0.9231 | 0.9231 |
| 证据 Recall | 0.7308 | 1.0000 | 1.0000 |
| 全部证据命中 | 0.6923 | 1.0000 | 1.0000 |

- 页码命中：1.0（A04 命中 PDF 第 2 页）。
- 跨用户泄漏：0。
- 检索延迟：mean 286.08 ms、P50 277.17 ms、P95 355.67 ms（CPU，含查询 Embedding）。
- 无资料问题 4 道：Top-K 仍会返回最近 Chunk（4/4），因此 Agent 必须明确说明未检索到，不能把最近邻当作答案。
- 已知边界：Markdown/TXT 无页码；PDF 长文档的 Chunk 可能跨多页，`locator.pages` 记录全部页码；图片 OCR 依赖 RapidOCR 质量。
- 本轮不做 Dense / BM25 / Hybrid / Reranker 对照，留待 Phase 04。

原始产物：`experiments/growagent_rag/{manifest.json,manifest_ingest.json,results.json,retrieved.jsonl,RESULTS.md}`（随 Git 保存，供 Phase 04 复用）；`manifest.json` 对应干净集合重放，`manifest_ingest.json` 对应首次完整解析入库。本地重跑输出在 `.tmp/phase03/eval_clean/`。

### 7.4 真实模型端到端

使用真实 DashScope 模型、真实 PostgreSQL、Milvus 和 BGE-M3，上传 5 份代表性资料（alice 3 份、bob 2 份，全部 `ready`，Chunk 4/3/4 与 3/4），执行 14 个 Run，全部 `completed`：

| 场景 | Run ID | 路由 / Agent | 工具 | Tokens |
| --- | --- | --- | --- | --- |
| A 学习资料检索 | `ce7485d3-9381-4756-9d9e-4b9046ea588b` | learning | search_knowledge | 6,665 |
| A 显式保存 Wiki | `29e8de15-5e2a-41d8-b6a0-a0595ccf5a05` | learning | search_files、write_file | 15,231 |
| A 读回确认 | `607d36fd-359f-4a54-ac24-06787328f007` | learning | read_file | 11,520 |
| B 简历差距分析 | `35f782b1-e12c-42ed-ba5c-1614b3289170` | career | search_knowledge、read_document ×3 | 26,926 |
| B 沉淀能力差距 | `1d76778d-775b-45bb-89ae-bfdfdd81e849` | manager | search_files、write_file ×3 | 50,716 |
| C Manager 双专业委派 | `eb278d22-309f-4186-9b65-d293b71789b1` | manager | search_knowledge ×2、ask_learning、ask_career、search_files、read_file、write_file ×2 | 50,328 |
| D 跨会话读取 | `ea267041-be06-4048-9218-0fe8a56f41a5` | learning | read_file | 6,171 |
| D 更正原页面 | `f4e7e91a-b8c1-4662-9ad8-31f0d03df609` | manager | read_file、edit_file | 14,265 |
| E Bob 隔离提问 | `b93c3d3b-ede1-407c-abc1-e49d8d58945d` | learning | search_knowledge | 6,744 |
| E 关闭自动沉淀 | `6e485717-47b9-40df-ac13-56c1a7ed9193` | learning | search_knowledge（无写入） | 8,735 |
| E 显式保存 | `dffe2a10-dcc2-4680-b218-f3f0c417d052` | learning | search_knowledge ×2、search_files、read_file、write_file | 41,692 |
| F 普通概念问答 | `e95a8751-aec7-47f6-872d-aef20a4e1fe9` | learning | 无工具 | 2,808 |
| G 自动沉淀技术决策 | `108c6e09-505d-4151-9a76-327bd933bda0` | manager | search_knowledge、read_document、search_files、write_file | 26,588 |
| H 候选方案分析 | `c485577a-4da7-459d-b414-cdf19b5b219d` | learning | 无工具 | 4,188 |

- **A**：Learning 调用一次 `search_knowledge`，回答给出《PulseFlow 核心设计》文档 ID、“已确认方案”章节与 MySQL 唯一键原文；显式保存后生成 `wiki/learning/pulseflow-idempotency.md`，读回版本一致。
- **B**：Career 调用 `search_knowledge` + `read_document` ×3，回答引用简历 PDF 第 2 页项目经历；保存时模型先写入未出现的指标，被指标校验拒绝后改写为无虚构数值的版本，`wiki/career/data-analysis-gap.md` 创建成功。
- **C**：Manager 调用 `ask_learning` 与 `ask_career` 各一次，并写入 `wiki/projects/kafka-idempotency-plan.md`。工具事件中 `write_file` 的 Agent 只有 `manager`（一次因指标校验失败后重试成功），委派子 Agent 没有写事件；工具层 `wiki_write=False` 兜底。
- **D**：新 Session 读取原页面并复述 MySQL 方案；用户更正为 Redis SETNX 后，Manager 用 `edit_file` 更新同一页面，`created_at` 保留，`sources` 同时保留首次 Run 与本次 Run，未创建重复页面。
- **E**：Bob 检索不到 alice 的 PulseFlow 资料，回答明确说明“未找到”；关闭自动沉淀后系统总结 Run 无写入、页面数不变；显式保存仍成功创建 `wiki/learning/kafka-idempotency.md`（期间因虚构 TTL 被指标校验拒绝并重写）；随后 API 带版本删除该页，`index.md` 同步移除。
- **F**：普通条件概率问答不产生任何 Wiki 写入，页面数不变。
- **G**：用户确认 Cache Aside + 延迟双删，未说“保存”；业务 Agent 自主检索后创建 `wiki/technical/cache-aside-delayed-double-delete.md`，Front Matter 与索引正确。自然语言回答中模型仍补充了“500ms”这一资料中不存在的参数，但该参数被指标校验阻止进入 Wiki 页面；这是回答层尚未强校验的已知限制。
- **H**：用户明确说明 Redis SETNX 只是候选方案；本轮不产生 Wiki 写入，页面数不变。

总用量：持久化总 Token 301,672；其中 14 个 Run 返回结果为 272,577，差额为提交后 Memory 维护调用。模型调用 63、工具调用 34、业务 Run 总耗时 435.5 s（平均 31.1 s/Run）。验收日志与完整工具事件：`.tmp/phase03/smoke/smoke.json`（本地，不提交）。

验收过程中发现并修复：委派子 Agent 原 `max_turns=5` 在 RAG 多次原文回查时触发 `MaxTurnsExceeded`，调整为 8 并限制检索次数；主 Run 的 `max_turns` 从 12 调整为 16；单个 Run 的 `search_knowledge` 最多 3 次；新增自动沉淀提示、指标来源校验和 `no_save` 工具层拦截。指标校验会带来额外重试，E 显式保存因此使用 41,692 Token。

## 8. 已知限制

1. RAG 处理是同步阻塞调用，单文档解析 + 向量化在 CPU 上约 9–52 s；进程内入库使用单锁串行化，未建设后台任务队列。
2. Milvus 与 PostgreSQL 无分布式事务；删除/失败后可能残留向量，依靠状态校验过滤与 `cleanup_rag_index.py` 清理。
3. `KnowledgeIndex.chunk_ids` 单次最多扫描 16,384 个 Chunk；超出后清理脚本需分批扩展。
4. 页码只对 PDF/图片可用；DOCX/PPTX 依赖 Docling 提供的标题与区域，不能保证每页精确。
5. Wiki 来源只信任程序生成的 `session_id` / `run_id`；模型提供的 `document_id` / `chunk_id` 不会直接写入，避免伪造来源。
6. 自动沉淀的“是否值得沉淀”由业务 Agent 判断，真实模型存在波动；关闭自动沉淀时有工具层兜底，但显式保存的识别使用当前消息关键词启发式。
7. 指标来源校验只作用于 Wiki 写入，且只覆盖带单位的指标表达，可能误伤合法的通用行业数字；自然语言回答仍可能补充未检索到的参数（验收中 G 场景的回答出现“500ms”，但未进入 Wiki），回答层尚未做强制的数字校验。
8. Wiki 索引最多扫描 500 页，不建设历史版本、回收站或知识图谱。
9. Reranker 默认关闭且本轮未下载模型；接口保留，Phase 04 用新业务评测集验证收益。
10. 旧 162 份舆情资料不进入个人检索，也不能作为新业务效果证据。

## 9. 主要文件

| 文件 | 职责 |
| --- | --- |
| `src/por/data_platform/documents.py` | 个人/冻结知识资产模型、用户内去重、状态、Chunk、存储选择 |
| `src/por/data_platform/api.py` | 上传、列表、详情、状态、下载、删除、重新处理 |
| `src/por/data_platform/storage.py` | 用户 `documents/` 与旧冻结目录的受控文件存储 |
| `src/por/rag/parsing.py` | Docling / RapidOCR / TXT 解析与来源 segment |
| `src/por/rag/chunking.py` | HybridChunker + BGE-M3 Tokenizer + Chunk 来源 span |
| `src/por/rag/embedding.py` | BGE-M3 Embedding 与可选 Reranker 单例 |
| `src/por/rag/milvus.py` | 共享 Collection、Dense/BM25 索引、RRF、用户过滤、清理 |
| `src/por/rag/service.py` | 入库流水线、混合检索、原文回查、重建/清理 |
| `src/por/rag/tools.py` | `search_knowledge` / `read_document` 与证据集成 |
| `src/por/wiki.py` | Front Matter、来源/时间、索引生成、页面管理 |
| `src/por/wiki_api.py` | 用户 Wiki 管理 API 与自动沉淀开关 |
| `src/por/workspace.py` | `documents/` 内部存储、`settings.json`、Agent 可见范围 |
| `src/por/agents.py` / `chat.py` / `harness.py` | Agent 工具、Wiki 权限、自动沉淀开关、Run 级状态 |
| `src/por/config.py` / `auth.py` | RAG/Wiki 配置与共享 Bearer 认证 |
| `data/growagent/*` / `scripts/build_personal_dataset.py` | 合成资料、问题、manifest 与生成器 |
| `experiments/growagent_rag/*` | 个人资料检索评测的配置、逐题结果与原始产物 |
| `scripts/evaluate_personal_rag.py` | 检索评测 |
| `scripts/smoke_phase03.py` | 真实模型五场景验收 |
| `scripts/cleanup_rag_index.py` | 残留向量清理 |

## 10. 复现

```powershell
uv sync --locked --group rag
uv run --group rag python -m experiments.rag.download_models --models bge-m3
docker compose -f experiments/rag/milvus.compose.yaml up -d

$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase03_eval'
$env:POR_RAG_COLLECTION = 'grow_knowledge_eval_v1'
uv run --group rag python scripts/evaluate_personal_rag.py --reset-collection --reindex --output .tmp/phase03/eval_clean

$env:POR_DATABASE_URL = 'postgresql+psycopg://por:por-local-dev@127.0.0.1:55493/grow_phase03_accept'
$env:POR_RAG_COLLECTION = 'grow_knowledge_accept_v1'
uv run --group rag python scripts/smoke_phase03.py
```

`POR_DATABASE_URL` 需指向可创建表的 PostgreSQL；Milvus 与 `.tmp` 数据不提交。
