# Phase 03.4 · GrowAgent 前后端联合开发与 V1.0 收尾验收报告

- 分支：`codex/phase-03f-frontend`（Draft PR #11，未合并 `main`）；起始同步 `origin/main` `88a8ccd` 的合并提交 `eede72d`；本阶段主提交 `5be247bebb6d3cea6067f5ab867ac1846401bf99`，本报告 SHA 更新随后的文档提交推送至同一分支。
- 隔离环境：PostgreSQL 数据库 `grow_phase034`、Milvus Collection `grow_phase034_v1`、工作空间 `.tmp/phase034/workspace`；复用本机 PostgreSQL（55493）、Milvus（19530）与已有 BGE-M3 / Docling 缓存，未使用 Phase 04 的评测库、数据或脚本，未修改原工作区（`Public Opinion Research V2`）。
- 真实模型：DashScope `qwen-plus`（Router/摘要/Memory 使用 `qwen-flash` 配置），真实 BGE-M3、Docling、Milvus 与 PostgreSQL。

## 1. 本阶段修改文件与模块

**后端（`src/por`）**

| 模块 | 变更 |
| --- | --- |
| `citations.py`（新增） | 最小引用协议：从回答提取 `[KB-/WEB-/MCP- + 6..24 hex]`，按完整 ID 或唯一前缀解析到本轮真实证据，记录有效引用与无效标记 |
| `db.py` | `growth_sessions.title`、`growth_runs.citations/trace/attachments` 新列；新增 `growth_messages`（可见消息稳定 ID 与 Run 绑定）与 `growth_wiki_changes`（Run 级 Wiki 写入记录）；`ensure_columns()` 幂等 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` |
| `data_platform/evidence.py` | `EvidenceRecord` 增加可选 `document_id/chunk_id`；`record_result` 支持并参与哈希；新增按 Run 读取证据的受控函数（归属由调用方校验） |
| `harness.py` | `RunMemory` 增加检索开关、附件、Wiki 变更、Run 轨迹；`record_wiki_change` 在文件写入成功后立即持久化；Hooks 记录真实 Agent/工具步骤与耗时 |
| `rag/tools.py` | 个人资料工具二次校验开关；证据写入 `document_id/chunk_id` 与人类可读来源定位（页码/章节/字符区间/chunk） |
| `tools.py` | `write_file` / `edit_file` 成功后记录 Wiki 变更；`tavily_search` 校验开关 |
| `wiki.py` / `wiki_api.py` | 用户侧读取改为完整读取（受 `POR_FILE_MAX_BYTES` 限制），Agent 文件工具仍保留原有 6000 字符分页 |
| `workspace.py` | 新增 `read_full`、`write_memory`、`clear_memory`（单文件版本校验与原子替换，复用写入锁）；`memory()` 返回更新时间 |
| `memory_api.py`（新增） | `GET/PUT/DELETE /memory/files`：仅允许访问当前用户 `profile.md` / `progress.md`，版本校验、字符上限、单文件清除 |
| `memory.py` | 自动维护统计新增 `changed_files`，标识哪份记忆文件发生变化 |
| `sessions.py` | 会话 `title` 生成/回填/重命名；`growth_messages` 在 Run 成功提交的同一事务写入稳定消息 ID 与 `run_id`；`run_detail` 合并 `trace/wiki_updates`；`run_references` 校验归属并区分 `cited`/`retrieved`；`list_sessions` 返回 `title` |
| `agents.py` | 按检索开关动态调整系统提示词（关闭时明确禁止调用且说明原因）；附件资料与检索能力注入参考数据；工具按真实开关注册（主 Agent/Handoff/委派子 Agent 共用） |
| `chat.py` | `/chat` 增加 `options.retrieval` 与 `attachments` 校验入口；提交前解析并持久化引用；`done` 返回 `wiki_updates` 与 `title`；失败日志记录错误摘要 |
| `api.py` | 注册 Memory 路由；新增 `GET /capabilities`、`PATCH /sessions/{id}`、`GET /runs/{id}/references`；`/chat` 校验附件归属并设置本轮检索开关；`/runs/{id}` 返回完整详情 |
| `tests/test_phase034.py`（新增） | 引用解析、历史绑定与失败隔离、会话标题/重命名、Memory 版本冲突/上限/隔离、引用接口 cited/retrieved 区分与越权、检索开关对主/子 Agent 生效、附件归属与注入、Wiki 变更记录（含写入后失败保留）、长 Wiki 完整读写与元数据编辑 |

**前端（`frontend/src`、`scripts`）**

| 模块 | 变更 |
| --- | --- |
| `types/api.ts` | 对齐新契约：`Capabilities`、`SessionItem.title`、`ChatMessage.id/run_id`、`ChatResult.wiki_updates/title`、`RunInfo.trace/wiki_updates/attachments`、`ReferenceItem.cited/status/chunk_id`、`MemoryUpdateStats.changed_files` 等 |
| `api/config.ts` / `api/system.ts` | `VITE_API_TOKEN` 仅在 `import.meta.env.DEV` 读取；新增 `getCapabilities` |
| `features/chat/api.ts` / `referencesApi.ts` | 新增 `renameSession`；`streamChat` 发送 `options.retrieval` 与 `attachments`；`fetchRunReferences` 真实调用 `/runs/{id}/references` 并保留失败降级 |
| `features/chat/chatStore.ts` | 元数据改为按 `run_id` / 本地轮次 ID 键控；乐观历史带 `run_id`；`hydrateRun` 从服务端恢复历史元数据；完成时刷新 Wiki/Memory 缓存；`resetAll` 用于切换身份 |
| `features/chat/runMeta.ts`（新增） | 将 Run 的 `trace/usage/wiki_updates/attachments` 与 references 转换为前端 `TurnMeta` |
| `features/chat/useChatRun.ts` | 删除 Wiki 列表前后快照比对与 Mock 分支；引用始终走后端接口；新增中断/取消/断连后的 `reconcileRun`（查询 Run 状态、已提交则刷新历史恢复回答）；支持附件与检索选项透传 |
| `features/chat/Composer.tsx` | 检索开关改为紧凑选中式按钮并结合 `/capabilities` 可用状态；附件上传后显示真实索引状态并随消息发送文档 ID，移除芯片仅取消本轮关联；精简底部提示；移除 Mock prefs 同步 |
| `features/chat/MessageList.tsx` / `ChatPage.tsx` | 历史消息按 `run_id` 关联元数据，不再使用 `h${index}`；刷新后异步恢复引用/执行/沉淀；正文引用角标可点击打开对应来源；旧消息无关联时仅展示正文；「再次提问」与「重试」语义区分 |
| `features/chat/AnswerActions.tsx` / `ExecutionTrace.tsx` | 来源数量仅统计 `cited:true`；移除检索工具次数冒充来源的降级；文案改为「再次提问」/「重试」；普通问答流式且已有正文时不显示无关执行行 |
| `features/chat/RunDetailPanel.tsx` | 来源页区分「回答实际引用的来源」与「本轮检索未引用的证据」，展示摘录/定位/原文与网页链接并高亮点击引用的来源；执行页优先展示用户可理解的步骤，技术指标与回执折叠；沉淀页优先显示后端记录的 Wiki 变更与变更的记忆文件，字符数降为次要信息 |
| `components/shared/MarkdownContent.tsx` / `lib/citations.ts`（新增） | 代码段之外引用 token 转为可点击角标；链接白名单（http/https/相对/grow-ref），其余协议降级为文本；自定义 `urlTransform` 配合安全渲染 |
| `features/memory/*` | 移除 `MEMORY_API_AVAILABLE` 与「待联调」页；真实读取/编辑/保存/版本冲突提示/重新加载/清除单份记忆；自动更新后缓存刷新 |
| `features/wiki/*` | 移除 6000 字符截断提示与编辑禁用；编辑支持标题/摘要/标签/正文一起保存；自动沉淀开关移至设置 |
| `layouts/SettingsDialog.tsx` / `TopBar.tsx` / `Sidebar.tsx` / `stores/uiStore.ts` | 设置中增加 Wiki 自动沉淀开关与 Token 安全边界说明；切换 Token 中止流、清空缓存/Run 元数据并回首页；TopBar 真实模式隐藏「真实后端」标识、Mock 保留「演示数据 · Mock」；侧栏标题来自服务端、重命名调用 PATCH；删除基于历史下标/逐个查询历史的 `useSessionTitle` 与本地别名 |
| `app/App.tsx` / `layouts/AppLayout.tsx` | 4 个页面路由级 `React.lazy` 拆包，Suspense 放在布局内容区 |
| `styles/index.css` | 新增引用角标样式（沿用鼠尾草绿与暖色纸面） |
| `features/chat/streamChat.test.ts`、`chatStore.test.ts`、`mockServer.test.ts`、`lib/citations.test.ts`（新增） | 覆盖引用链接/前缀解析、新历史绑定、检索开关、附件校验、会话重命名、Memory 清除单文件 |
| `scripts/verify-phase034.mjs`（新增）、`scripts/capture-screenshots.mjs`（重写） | 真实模式完整浏览器验收；Mock 模式界面/截图验证 |

**文档**：根 `README.md`、`frontend/README.md`、`frontend/docs/API_INTEGRATION.md`、`frontend/docs/PHASE_03F_REPORT.md`、本报告。

## 2. 删除 / 替换的前端临时适配逻辑

- `referencesApi.ts` 真实模式直接返回 `supported:false` 的占位逻辑（改为真实 GET 引用接口）。
- `useChatRun.ts` 中每次 Run 前后 `GET /wiki/pages` 快照与 `updated_at/size/created_at` 比对逻辑（改为消费后端 `done.wiki_updates`）。
- `chatStore.ts` / `MessageList.tsx` 中的 `h${assistantIndex}` 历史下标元数据关联。
- 临时设计：`useChatRun` 的 `USE_MOCKS` 专用 references 分支、`useSessionTitle` 逐个查询历史生成标题（文件已删除）、`uiStore.sessionAliases` 本地重命名、`MemoryPage` 的「接口待联调」页与 `MEMORY_API_AVAILABLE`、Wiki 页面截断状态下禁用编辑、`Composer` 的 `mockPrefs` 同步与禁用检索开关说明、TopBar 真实模式「真实后端」开发标识、`VITE_API_TOKEN` 生产可打包风险。
- 文案：普通回答的「重新生成」改为「再次提问」；失败/取消轮次保留「重试」。

## 3. 新增 / 调整的后端接口

| 方法与路径 | 说明 |
| --- | --- |
| `GET /runs/{run_id}/references` | 本轮真实证据列表，区分 `cited`/`retrieved`，返回 `cited_count`、`retrieved_count`、`invalid_citations`、`document_id/chunk_id/locator/url`；校验 Run 归属 |
| `GET /runs/{run_id}` | 新增 `trace`（真实步骤）、`citations`、`attachments`、`wiki_updates` |
| `GET /sessions` / `PATCH /sessions/{id}` / `GET /sessions/{id}/history` | 列表返回 `title`；服务端重命名；历史消息带稳定 `id` 与 `run_id` |
| `POST /chat` | 可选 `options.retrieval.{personal,web}`、`attachments`；保持 `extra=forbid` 与旧客户端默认行为 |
| `GET /capabilities` | 返回个人资料/网络检索的服务端真实可用性 |
| `GET/PUT/DELETE /memory/files[/{profile\|progress}]` | 读取两份记忆文件、版本校验编辑、单文件清除（用户级写锁、字符上限、归属隔离） |
| `GET /wiki/pages/{path}` | 返回完整页面内容（不再受 6000 字符截断限制），支持编辑标题/摘要/标签/正文 |
| `done` SSE 载荷 | 增加 `title`、`wiki_updates`；`usage.memory.update` 增加 `changed_files` |

## 4. 数据库结构与迁移方式

- 新表（`metadata.create_all` 自动创建）：
  - `por_app.growth_messages(message_id PK, session_id FK→growth_sessions ON DELETE CASCADE, run_id FK→growth_runs ON DELETE CASCADE, role, visible_index, created_at, UNIQUE(session_id, visible_index))`
  - `por_app.growth_wiki_changes(run_id FK→growth_runs ON DELETE CASCADE, path, title, action, version, updated_at, created_at, PRIMARY KEY(run_id, path))`
- 已有表新增列（`db.ensure_columns()` 幂等迁移，`Store.prepare()` 首次请求自动执行）：`growth_sessions.title`、`growth_runs.citations JSONB`、`growth_runs.trace JSONB`、`growth_runs.attachments JSONB`。
- 未修改 SDK 内部表（`grow_sdk_sessions/grow_sdk_messages`）；失败/取消 Run 不写入 `growth_messages`。

## 5. 真实前后端联合验收结果

命令：`node frontend/scripts/verify-phase034.mjs`（真实后端 + 真实模型 + 真实 PostgreSQL/Milvus + 本地 BGE-M3，隔离库 `grow_phase034`，真实上传 5 份 Alice 资料：2 份 Markdown、1 份 TXT、2 份 PDF（共 5 份）；全部 `ready`，分块 4/1/3/3/1）。

结果：**10 个场景全部通过（0 failures）**；浏览器控制台仅 1 条预期内网络日志（记忆并发冲突测试的 `409 Conflict`），无 JS 异常。

| 场景 | 验证内容 | 结果 |
| --- | --- | --- |
| 1 真实对话与引用 | 真实模型检索个人资料 → 回答正文出现可点击 `[KB-…]` 角标 → 点击打开来源面板（标题、摘录、页码/章节/字符定位、查看原文入口）；来源计数仅统计实际引用 | 通过（首次真实回答检索到 6 条证据、4 条被回答实际引用） |
| 2 Wiki 自动沉淀 | Agent 真实调用 `write_file` 创建页面；回答底部出现沉淀入口；面板列出后端记录的 Wiki 更新 | 通过 |
| 3 刷新恢复 | 页面刷新后引用角标可点击、来源数量/执行摘要/沉淀入口恢复；点击角标打开对应来源 | 通过 |
| 4 会话重命名 | 侧栏重命名后刷新仍保持；`GET /sessions` 返回服务端标题 | 通过 |
| 5 长 Wiki 完整读写 | >12000 字符页面完整渲染尾部标记；编辑加载完整正文与真实标题字段；保存后正文尾部与元数据同时保留，409 过期版本被拒绝（后端测试覆盖） | 通过 |
| 6 个人资料与 PDF 预览 | 5 份资料列表状态真实；PDF 原文 `iframe` 可预览 | 通过 |
| 7 Memory 真实管理 | 自动维护后页面可读；手动编辑保存；并发修改导致保存 409 冲突提示并可重新加载；清除 `progress.md` 后 `profile.md` 不受影响 | 通过 |
| 8 附件关联 | 上传 Markdown 附件 → 芯片显示保存/索引状态 → 随本轮提问发送文档 ID → Agent 检索回查回答附件内容（Orion-331 / 2026-12-20）并给出真实引用，来源面板显示附件原文与字符定位 | 通过 |
| 9 关闭检索开关 | 关闭「个人资料」按钮后发送要求检索资料的提问：无 `search_knowledge` 工具步骤、无引用来源；回答明确说明本轮检索已关闭（由于提示词同步说明，避免模型调用不存在的工具导致 502） | 通过 |
| 10 停止生成 | 生成中点击停止：保留部分内容/说明为本地未提交轮次，提供「重试」按钮；刷新后历史不包含未提交轮次 | 通过 |

补充验证：真实上传 PDF（`数据分析实习简历.pdf` 3 chunks、`数据仓库课件.pdf` 1 chunk）均 `ready`；检索引用中包含 PDF“第 2 页 · 项目经历 · 字符区间”真实页码定位；`GET /runs/{id}/references` 返回 `cited_count=4`、`retrieved_count=6`、`invalid_citations=[]`。

## 6. PDF 解析问题根因与修复

- **根因**：Docling 2.159.0 在本地 HuggingFace 缓存已存在模型时仍调用 HuggingFace API 校验模型 revision；当前 shell 环境继承 `HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:56782`，该代理对 huggingface 请求返回 502，Docling 将其包装为 `httpx2.ProxyError: 502 Bad Gateway`，上传接口将文档标记为 `failed`。
- **环境对比**：克隆 `.venv` 与 Phase 03 `.venv-rag` 依赖版本完全一致（Docling 2.159.0、docling-core 2.110.0、docling-ibm-models 4.0.5、docling-parse 7.29.1、RapidOCR 3.10.1、onnxruntime 1.32.0、FlagEmbedding 1.4.2）；两者共享 `~/.cache/huggingface/hub/models--docling-project--*`（layout-heron 164 MB、docling-models 342 MB）；BGE-M3 复用 Phase 03 已有本地权重（未重新下载）。
- **修复**：运行后端时设置 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1` 复用本地缓存（RapidOCR 模型随包离线可用），不修改解析算法、不关闭 PDF 解析、不使用 Mock；真实 PDF 与 Markdown/TXT 解析、索引、原文预览、Agent 检索与来源展示均通过。

## 7. 自动化测试与工程检查

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 后端 Lint | `uv run ruff check src tests` | `All checks passed!` |
| 后端测试 | `POR_TEST_DATABASE_URL=... uv run python -m pytest -q --ignore=tests/test_rag_components.py` | **52 passed, 3 skipped**（跳过项为环境相关：Windows 符号链接、历史 RAG 实验缺 `pymupdf`；含新增 `tests/test_phase034.py` 9 项） |
| 前端 Lint | `npm run lint` | 0 error / 0 warning |
| 前端类型检查 | `npm run typecheck` | 通过 |
| 前端单元测试 | `npm test` | **6 个测试文件、32 个用例全部通过** |
| 前端生产构建 | `npm run build` | 通过；入口 `index-*.js` 470.64 kB（gzip 150.57 kB），按路由拆分 `ChatPage/DocumentsPage/WikiPage/MemoryPage` 及按需 `MarkdownContent` 623.88 kB（gzip 188.68 kB，含 KaTeX/highlight.js；仅提示单 chunk >500 kB）；CSS 72.27 kB（gzip 17.15 kB） |
| Mock 模式浏览器检查 | `node scripts/capture-screenshots.mjs` | 全部通过，Mock 页面显示「演示数据 · Mock」，控制台 0 error |

## 8. 最新截图（`frontend/docs/screenshots/`，真实模式 1440×900）

| 截图 | 内容 | 模式 |
| --- | --- | --- |
| `01-new-chat.png` | 新对话首页（紧凑检索按钮、无「真实后端」标识） | 真实后端 |
| `02-chat-history.png` | 真实回答：正文引用角标、来源计数、再次提问、沉淀入口 | 真实后端 |
| `03-execution-details.png` | 执行详情：用户可理解步骤 + 展开的技术指标与回执 | 真实后端 |
| `04-references-live.png` | 引用来源面板：回答实际引用来源 + 未引用证据分组 | 真实后端 |
| `05-wiki-memory-settled.png` | 沉淀记录：后端记录 Wiki 更新与变化的记忆文件 | 真实后端 |
| `06-documents.png` / `07-document-preview.png` | 个人资料列表（含真实 PDF）与 PDF 原文预览 | 真实后端 |
| `08-wiki-read.png` / `09-wiki-edit.png` / `10-wiki-sources.png` | 长 Wiki 完整阅读、元数据+正文编辑、关联来源面板 | 真实后端 |
| `11-memory-live.png` / `12-memory-edit.png` / `13-memory-conflict.png` | 真实记忆阅读、编辑、版本冲突提示 | 真实后端 |
| `14-history-restored.png` / `15-session-renamed.png` | 刷新后引用/执行/沉淀恢复；服务端重命名持久化 | 真实后端 |
| `16-attachment-live.png` / `17-attachment-references.png` | 附件上传状态与附件引用来源 | 真实后端 |
| `18-retrieval-off.png` | 关闭个人资料检索后的真实回答（明确说明不可用、无引用） | 真实后端 |
| `19-aborted-retry.png` | 停止生成后的未提交轮次与「重试」按钮 | 真实后端 |
| `20-memory-mock.png` ~ `24-settings-mock.png` | Mock 演示页（记忆页、引用面板、Wiki 更新、多 Agent 执行详情、设置含自动沉淀开关），均带 Mock 标识 | Mock 演示 |

## 9. 仍存在的问题与限制

1. SSE 无事件 ID/重放，断线后只能通过查询 Run 状态与刷新历史恢复已提交回答，不能续传正在生成的内容；仍不提供后台继续执行与 `POST /runs/{id}/cancel` 接口。
2. `/knowledge/documents` 上传同步执行完整 RAG 管道，大文件耗时较长（前端已兼容 `pending/processing` 轮询）；不建设独立任务队列。
3. Wiki 检索/读取接口为完整文件读取，受 `POR_FILE_MAX_BYTES` 限制（超限返回 400/413）；无历史版本/回收站。
4. 引用 token 采用模型标注 `[KB-/WEB-/MCP- hex]` 协议；模型偶发使用逗号合并多个引用（如 `[KB-…, KB-…]`）时仅单 token 可被解析为引用，但其中每个真实证据仍可通过单 token 或单独标注计数；未标注引用的检索证据会列在「本轮检索未引用」中，不计入来源数。
5. 未启用 `POR_ENABLE_TAVILY` 时真实模式「网络检索」按钮为禁用状态并解释原因；按次网络开关的代码路径与工具注册/授权约束已由后端针对性测试覆盖，真实联网检索未纳入本次真实浏览器验收。
6. 前端生产构建仍有单 chunk 体积提示（KaTeX/highlight 所在按需 chunk 约 624 kB），已做路由级懒加载，未引入更细粒度手动拆包。
7. 历史旧消息（Phase 03.4 之前提交）没有 `run_id` 绑定，只展示正文，不伪造执行/引用/沉淀信息；访问时标题会按首条用户消息回填。
8. 跨用户测试均返回 404/独立数据；未建设复杂注册登录系统，浏览器 Token 仍保存在 localStorage，需由部署网关/受控设备保护。


## 10. 合并前最终收尾（2026-12-17）

- **失败/取消轮次重试保持请求一致**：`StreamState` 与本地失败/取消轮次 `LocalTurn` 保存原始 `ChatRequestOptions`（`retrieval` 开关与 `attachments` 文档 ID，深拷贝保存）；`MessageList` 的「重试」把该选项传回 `useChatRun.regenerate` → `runTurn` → `POST /chat`，重试时发送相同的检索开关与附件关联；「再次提问」保持为普通新消息语义。新增 `chatStore.test.ts` 深拷贝/保留断言与 `streamChat.test.ts` 重试请求体断言（校验 `options.retrieval` 与 `attachments` 均被重新发送）。
- **Wiki 变更记录持久化失败补写**：`RunMemory` 跟踪未确认落库的路径（`pending_wiki_changes`）；工具写入成功后先尽力独立落库，失败时仅记录日志并保留内存记录；`Turn.save` 在 Run 结束（completed / failed / cancelled）把未落库记录通过 `wiki_change_statement` 幂等 upsert 写入 `growth_wiki_changes`，与 Run 终态/消息绑定同一事务提交，使实时 `done.wiki_updates` 与历史 `GET /runs/{id}` 一致；同 Run 同路径保持 created 语义。新增 `test_phase034.py` 场景：内联落库连续失败时，成功 Run 与写后失败 Run 均在结束时补写成功，重复执行补写语句不产生重复行。
- 收尾后验证：后端 Ruff 通过，`pytest` **52 passed, 3 skipped**；前端 `npm run lint`、`npm run typecheck`、`npm test`（**32 passed**）、`npm run build` 全部通过。


### 合并前事务边界修正

- `Turn.save()` 仅在 `conn.commit()` 成功后调用 `run.mark_wiki_changes_persisted(pending_wiki)`；若补写所在事务提交失败并回滚，待写 Wiki 变更仍保持 pending，不会因内存标记提前确认而跳过后续重试补写。
- 新增 `test_wiki_changes_pending_after_commit_failure_are_backfilled_on_retry`：模拟 `record_wiki_change` 即时落库失败 + `Turn.save()` 首次 `commit()` 抛错并回滚，断言数据库无记录且 pending 仍保留；再次调用 `save("completed")` 后幂等补写成功、Run 状态 completed、pending 清空。后端全量测试更新为 **52 passed, 3 skipped**。
