# Phase 03F · GrowAgent 前端建设报告

> **Phase 03.4 更新（2026-12-17）**：本报告第 4 节列出的待联调事项（Memory 管理接口、引用来源详情接口、历史 Run/来源/沉淀关联、会话重命名与标题、按次检索开关、附件关联、Wiki 长页面读取、PDF 解析 502）均已在 Phase 03.4 完成真实后端对接与浏览器验收，具体结果、接口与截图见仓库根目录 `docs/PHASE_03_4_JOINT_ACCEPTANCE.md` 与最新 `docs/screenshots/`。本文件以下内容保留为 Phase 03F 建设期的历史记录，其中「真实模式仅展示待联调 / Mock 专用」的描述已被 Phase 03.4 取代；`docs/API_INTEGRATION.md` 已更新为最终真实契约。

- 分支：`codex/phase-03f-frontend` · Draft PR：[#11](https://github.com/kkaaakk/public_opinion_research_v2/pull/11)（基于 `origin/main` `f66c774`，开发于独立克隆目录 `C:/codex_workspace/growagent-phase03f`，未触碰原工作区 Phase 03 未提交修改）
- 技术栈：React 18 + TypeScript 5.6 + Vite 6 + Tailwind CSS 3 + shadcn/ui 风格组件（Radix + cva）+ Lucide + React Router 6 + Zustand + TanStack Query + react-markdown（GFM / KaTeX / highlight.js）+ 原生 `fetch` SSE
- 真实联调运行环境：独立 PostgreSQL 数据库 `grow_phase03f`（55493 容器内新建）、独立 Milvus 集合 `grow_phase03f_v1`、独立工作空间 `.workspace`，后端进程直接使用 Phase 03 工作区代码与 `.venv`（真实 `DASHSCOPE_API_KEY`、BGE-M3、Milvus），未更改原工作区文件或数据

## 1. 实际完成的页面与功能

### Phase 03F.1 基础工程与对话

- 从零创建 `frontend/` 工程（无旧项目前端代码迁移），Vite 代理 `/api → 后端`，`.env.example` 提供 `VITE_API_BASE_URL / VITE_PROXY_TARGET / VITE_API_TOKEN / VITE_USE_MOCKS`。
- 全局布局：左侧可折叠导航（品牌、新建对话、个人资料、成长 Wiki、我的记忆、历史会话、设置）、顶部栏（标题 + 数据模式指示）、中央内容区、默认关闭的右侧详情栏；窄窗口自动折叠侧栏并保持可用。
- 对话首页（`/`）：简洁问候 + 输入框；输入区包含多行输入、附件上传、个人资料检索开关、网络检索开关、发送 / 停止按钮；Enter 发送、Shift+Enter 换行，输入法组合态保护。
- 对话页面（`/chat/:sessionId`）：
  - 多轮对话、历史消息加载、SSE 增量渲染（`delta` / `reset` / 终态处理）；
  - Markdown 正文：GFM 表格、任务列表、代码块高亮 + 语言标签 + 代码复制、KaTeX 行内 / 块级公式、引用块、链接；
  - 回答复制、重新生成、停止生成（断连取消后端 Run，保留部分输出为未提交本地轮次）、失败提示与重试；
  - 自动滚动：仅当用户位于底部附近时跟随流式输出；用户上滚后显示「回到底部」，不强制拉回；
  - 助手回答为文档式排版（无气泡、无大卡片）；用户消息为紧凑暖灰气泡；
  - 执行过程：进行中仅一行低强调动态状态（如「正在检索个人资料…」），完成后合并为一行灰色可折叠状态（如「已完成检索与分析 ›」）；无工具 / 无委派的普通问答完成后不显示执行行；展开进入右侧详情栏（真实 SSE `agent` / `tool` 步骤 + `usage.receipts` 调用回执 + 耗时 / Token），不展示思维链。
- 历史会话：创建（首条消息时创建）、列表、切换、删除（确认弹窗，级联影响提示）、刷新恢复；重命名因后端无接口改为本地显示名并在弹窗内明确说明；Session / Run / Message 标识清晰区分（Run ID 在执行详情展示）。
- SSE 客户端：独立解析器处理分片、CRLF、多行 data、注释行、终态后迟到事件；按 `sessionId` 隔离流状态，切换会话不串流；`AbortController` 停止；错误码映射（409 会话忙 / 重复请求 / 429 预算 / 502 执行失败等）。

### Phase 03F.2 个人资料与成长 Wiki

- 个人资料（`/documents`）：拖拽 / 选择上传（标题可选）、真实同步解析进度提示、按名称搜索（防抖）、类型 / 大小 / 上传时间 / 状态（待处理 / 索引中 / 可检索 / 索引失败）、状态统计、错误原因 Tooltip、原文查看弹窗（Markdown 渲染、文本预格式、PDF iframe、图片、其他格式下载）与下载、失败重试、删除确认；`pending/processing` 时 3 秒轮询；上传成功与索引完成分开提示，失败不会标为可检索。
- 成长 Wiki（`/wiki`）：左侧目录 + 搜索 + 新建 + 自动沉淀开关（`GET/PUT /wiki/settings`）；中央 Markdown 阅读（标题、路径、更新 / 创建时间、标签、摘要、Front Matter 异常徽标、截断保护提示）；新建 / 编辑左右分栏实时预览（标题、路径、摘要、标签、正文），乐观锁 `expected_version` 冲突提示与重新加载；删除确认；关联来源右侧详情栏（真实 `metadata.sources`，可跳转来源会话或个人资料）。
- Wiki / Memory 联动：真实写入后回答底部出现「Wiki 已更新 ›」/「已沉淀 N 项 ›」/「记忆已更新 ›」；点击展开沉淀记录并进入对应 Wiki 条目 / 我的记忆；没有真实变更不显示入口；不插入正文卡片、不大面积绿色、不弹确认窗。

### Phase 03F.3 Memory 与详情

- 我的记忆（`/memory`）：
  - 真实模式：后端尚无可用的 Memory 管理 HTTP 接口，页面如实展示「接口待联调」说明、两份文件职责、预留接口契约与不绕过后端边界的原因；不伪造读取 / 保存成功。
  - Mock 模式（仅开发演示，界面多处以「Mock 演示数据」标注）：用户画像 / 学习与项目进展两个标签页，Markdown 阅读、编辑（字符数 / 上限提示）、保存（版本冲突 409 提示）、清除（确认弹窗，说明历史消息不受影响）。
- 统一右侧详情栏（默认关闭）：回答详情包含「执行过程 / 引用来源 / 沉淀记录」三个标签；Wiki 关联来源复用同一侧栏；`Escape / X` 关闭，切换路由自动关闭。
- 回答底部操作栏：按实际具备的能力显示复制、重新生成、来源（数量）、Wiki / Memory 更新入口；无引用 / 无更新时不显示对应按钮。

## 2. 视觉与产品交互（已通过浏览器截图检查）

- 米白纸面（`#FAF8F4`）、暖白卡片、浅灰绿侧栏、低饱和鼠尾草绿品牌色；无渐变、无玻璃拟态、无装饰动画、无蓝色后台风。
- 中文字体系统栈自然；正文 15px / 行高 1.8；代码 JetBrains Mono 栈；暖色低饱和代码高亮；表格带圆角边框可横向滚动；公式可横向滚动。
- 内容列宽约 788px，长对话、长代码块、宽表格不会撑破布局；详情栏固定 384px 并在窄屏缩为 352px。
- 所有图标来自 Lucide；未用 Emoji 充当 UI 图标。
- 截图见 `docs/screenshots/`（15 张，1440×900，无头 Chrome 实拍，两种模式控制台均无错误）。

| 截图 | 内容 | 数据模式 |
| --- | --- | --- |
| `01-new-chat.png` | 新建对话首页（含真实历史会话侧栏） | 真实后端 |
| `02-chat-history.png` | 已有历史消息的对话页（含执行状态行、操作栏） | 真实后端 |
| `03-execution-details.png` | 执行详情展开（步骤、耗时、Token、调用回执） | 真实后端 |
| `04-references-live.png` | 引用来源标签（真实检索调用记录 + 待联调说明） | 真实后端 |
| `05-wiki-memory-settled.png` | 沉淀记录标签（Wiki 更新 + Memory 更新统计） | 真实后端 |
| `06-documents.png` | 个人资料列表（8 份中 7 份可检索、1 份索引失败） | 真实后端 |
| `07-document-preview.png` | 个人资料原文预览弹窗 | 真实后端 |
| `08-wiki-read.png` | 成长 Wiki 阅读页（公式 / 表格 / 代码块） | 真实后端 |
| `09-wiki-edit.png` | 成长 Wiki 编辑页（Markdown 与实时预览分栏） | 真实后端 |
| `10-wiki-sources.png` | Wiki 关联来源详情栏（真实 session/run） | 真实后端 |
| `11-memory-pending-live.png` | 我的记忆（真实模式待联调说明） | 真实后端 |
| `12-memory-mock.png` | 我的记忆（完整阅读 / 编辑 / 清除界面） | Mock 演示 |
| `13-references-panel-mock.png` | 引用来源详情栏（标题 / 摘录 / 定位 / 原文入口） | Mock 演示 |
| `14-wiki-update-mock.png` | Wiki 更新提示与沉淀记录 | Mock 演示 |
| `15-manager-execution-mock.png` | Manager 多 Agent 委派执行详情（含 reset 过渡语） | Mock 演示 |

## 3. 真实后端对接与验证结果

### 已在真实后端 + 浏览器中验证通过

- **会话与对话**：`POST/GET/DELETE /sessions`、`GET /sessions/{id}/history`、`POST /chat` SSE 全流程。真实模型（qwen-plus）完成：检索个人资料（`search_knowledge` 工具事件、耗时 295 ms、3 次模型调用 / 1 次工具调用 / 1 次检索、6,913 tokens、总耗时 14.7 s）→ 流式回答 → 历史写入 → 执行详情 / 回执展示。
- **Wiki 真实联动**：真实模型调用 `write_file` 创建 `career/data-analysis-prep.md` 与 `career/data-analysis-intern-guide.md`，前端通过工具事件 + Run 前后 `GET /wiki/pages` 比对，出现「已沉淀 2 项 ›」；沉淀记录展示新建条目并可打开；页面 `metadata.sources` 含真实 `session_id/run_id`；Wiki 列表 / 阅读 / 编辑页加载真实内容；后端运行时自动写入 `wiki/index.md`。
- **真实 Memory 统计**：`done.usage.memory.update.status=updated` 在真实对话后出现，回答底部显示「记忆已更新」，详情展示 profile 255 字符 / progress 538 字符 / 辅助调用 1 次 / 6.54 s；后端工作空间已生成 `memory/profile.md`（515 字节）与 `progress.md`（1144 字节）。
- **个人资料**：真实上传并索引 8 份合成资料（7 份 md/txt `ready`，含分块数；1 份 PDF 因环境 `ProxyError: 502 Bad Gateway` 为 `failed` 并带真实失败原因）；列表、状态、搜索、原文预览弹窗真实工作；失败条目触发重试按钮与失败标签在截图中可见。
- **健康检查 / 设置**：模式指示、API 前缀、Token 保存、`GET /health` 测试连接代码路径已实现；真实模式顶栏显示「真实后端」。
- **浏览器控制台**：真实模式全部 11 张截图流程零 console error / pageerror；Mock 模式 4 步流程零错误。

### 已实现并单测 / Mock 浏览器交互验证，但真实环境未执行破坏性写入

- 文档重新索引 / 删除：接口已封装，Mock 单测与 UI 路径覆盖；真实环境保留失败条目用于展示，未删除演示资料。
- Wiki 新建 / 保存 / 删除：真实后端通过 API 种子脚本验证过 `PUT` 创建与读取；浏览器中的编辑保存、新建、删除在 Mock 模式完整执行通过（含版本冲突与重定向）；真实页面仅阅读与进入编辑态，未保存修改以免破坏演示数据。
- Memory 编辑 / 保存 / 清除：真实后端无接口，只在 Mock 模式完成浏览器交互验证（编辑保存、清除确认）与单测（版本冲突 409）。
- 停止生成 / 失败重试：Mock 单测覆盖 abort 与 HTTP 404；真实后端取消语义按源码核对（请求作用域取消 Run），未在真实模型上人为中断。

## 4. 尚未真实对接 / 待 Phase 03 完成后联调

1. **Memory 管理接口**（`/memory/files` 系列）：真实模式页面为待联调态；需后端补充后切换 `MEMORY_API_AVAILABLE` 并做真实读写验收。
2. **引用来源详情接口**：真实后端仅返回 `tool` 事件（工具名 / Agent / 状态 / call_id），无标题、摘录、定位、页码；证据已在 `por_app.growth_evidence` 持久化但无 HTTP 接口。当前真实模式只能列检索调用记录；Mock 演示了目标交互。
3. **历史消息的 Run / 来源 / 沉淀关联**：`history` 只有 role/content，刷新后历史回答不再有来源、执行详情、Wiki / Memory 更新入口；实时轮次完整。
4. **会话重命名**：本地显示名；需后端 `PATCH /sessions/{id}` 或标题字段。
5. **按次检索开关**：`/chat` 不接受额外字段，由服务端 `POR_ENABLE_RAG` / `POR_ENABLE_TAVILY` 配置；真实模式开关禁用并解释。
6. **附件对话协议**：当前附件先入个人资料索引；若要直接随消息发送图片 / 文件，需后端扩展协议。
7. **Wiki 长页面读取分页**：`GET /wiki/pages/{path}` 默认 6000 字符上限，超长页面被截断且前端已禁用编辑；需后端支持分页或放宽 wiki 读取上限。
8. **PDF / 图片等格式解析**：真实环境上传 PDF 简历得到 `failed`（`ProxyError: 502 Bad Gateway`），md/txt 正常；需排查环境代理 / 模型下载，之后验证复杂格式索引与页码 / 定位展示。
9. **完整业务闭环最终验收**：上传资料 → 索引 → Agent 检索回答 → 展示真实来源 → 自动沉淀 Wiki → 查看知识成果 → 跨会话复用 Wiki 与 Memory。其中上传 / 索引 / 检索 / 沉淀 / 跨会话复用（Wiki 由真实模型新会话读取、Memory 快照）后端已具备，前端已展示；「展示真实来源详情」与「Memory 页面人工管理」仍缺接口，留待 Phase 03 完成后统一联合验收。

## 5. Mock 与真实接口的区分

- 默认构建 `VITE_USE_MOCKS=false`，全部走真实后端；Mock 代码通过动态 `import()` 加载，不进入主入口 chunk。
- Mock 模式启用时：顶栏黄色「演示数据 · Mock」标识、我的记忆页「Mock 演示数据」徽标与黄色说明横幅；Mock 聊天回答 / 来源卡片与真实后端 SSE 协议完全一致，但内容来自 `fixtures.ts` 合成数据，并在引用面板底部注明「Mock 演示数据」。
- 本报告与截图清单已标注每张截图的模式；**未将 Mock 结果作为端到端验收结论**。真实后端能力仅由 §3 的真实运行记录证明。

## 6. 工程验收结果

| 检查项 | 命令 | 结果 |
| --- | --- | --- |
| 依赖安装 | `npm install` | 通过（450 packages，`package-lock.json` 已提交） |
| Lint | `npm run lint` | 通过，0 error / 0 warning |
| 类型检查 | `npm run typecheck` | 通过 |
| 单元测试 | `npm test` | **5 个测试文件、25 个用例全部通过**（SSE 解析 5、Markdown/Front Matter 工具 4、chatStore 生命周期 4、Mock 服务 REST/SSE 5、streamChat 协议 7） |
| 生产构建 | `npm run build` | 通过（`dist/`；`index.js` 1,158 kB / gzip 356 kB，CSS 71 kB / gzip 17 kB；Vite 提示单 chunk 超过 500 kB，主要来自 KaTeX / highlight.js / react-markdown，MVP 可接受，后续可按页面动态拆包） |
| 浏览器验证 | `scripts/capture-screenshots.mjs` | 真实模式 11 张 + Mock 模式 4 张截图全部成功；两种模式 console error 均为 0 |

### 测试覆盖要点

- `src/lib/sse.test.ts`：任意分片边界、CRLF、多行 data、注释行、id 字段、尾部 flush、非法 JSON 容错。
- `src/lib/markdown.test.ts`：Front Matter 拆分 / 剥离、新建 Front Matter 组装、路径建议与规范化。
- `src/features/chat/chatStore.test.ts`：delta 累加、reset 清空预览、tool 事件按 call_id 配对、done 提交历史与元数据、失败本地轮次、abort 保留部分文本、无流会话事件忽略。
- `src/features/chat/streamChat.test.ts`：真实 `streamChat` 客户端 + `fetch` 流读取，对接同协议 Mock SSE：学习 / 职业 / Manager（含 reset）三类事件序列、历史写入、引用端点、abort 返回 `aborted` 且不落历史、HTTP 404 映射为 `ApiError`、Wiki 沉淀事件与 Memory 更新载荷。
- `src/api/mock/mockServer.test.ts`：会话 CRUD、Wiki 版本冲突 / 删除版本校验 / 保护 index.md、Memory 乐观锁与清除、文档上传 / 去重 / 失败 / 重处理 / 删除、会话忙 409。

## 7. 演示就绪判断

**已具备产品演示条件**（使用真实后端模式）：

- 可演示：新对话 → 流式回答（表格 / 代码 / 公式）→ 展开执行详情（真实步骤、耗时、Token、回执）→ 个人资料上传 / 列表 / 状态 / 原文预览 → 成长 Wiki 阅读 / 编辑预览 / 关联来源 → Agent 真实沉淀 Wiki 后「已沉淀 N 项」与沉淀详情 → 真实 Memory 更新提示。
- 演示「我的记忆」编辑 / 清除与带完整摘录的引用详情时，需临时切到 Mock 演示模式（`VITE_USE_MOCKS=true`）并明确说明是演示数据，或等后端补充接口后用真实模式演示。

## 8. 后续联合验收事项

1. Phase 03 合并到 `main` 后部署统一环境：运行后端迁移（空库或幂等 DDL）、配置 `POR_API_TOKENS`、RAG（Docling / BGE-M3 / Milvus）与 `DASHSCOPE_API_KEY`；确认前端 `/wiki`、`/documents` 的新接口可用。
2. 后端补充 Memory 管理接口后：真实模式验证两份文件读取、编辑保存（版本冲突）、清除确认，并取消「接口待联调」状态展示。
3. 后端补充证据 / 引用查询接口后：把真实模式「引用来源」由工具调用记录切换为带标题、摘录、定位、原文定位跳转的详情（前端适配 `features/chat/referencesApi.ts`），并验证对话 → 个人资料原文定位。
4. 历史消息补充 `run_id` 或消息级元数据后：支持刷新后回看每条回答的执行详情 / 来源 / 沉淀记录。
5. 修复 PDF 解析环境问题后，补测 PDF / DOCX / 图片的入库、页码 / 定位引用与失败重试。
6. 执行完整业务闭环验收脚本（上传 → 索引 → 检索回答 → 来源 → Wiki 沉淀 → 跨会话复用 Wiki / Memory），并视需要把截图替换为统一环境实拍。
