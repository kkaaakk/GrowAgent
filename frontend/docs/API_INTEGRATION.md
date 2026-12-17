# Phase 03F · API 与 SSE 对接清单

本文件基于对当前仓库后端源码、测试与真实运行服务的核对（Phase 02 已合并到 `main`；Phase 03 的数据中台 / Wiki / RAG 路由位于 `codex/phase-03-data-platform` 工作区的未提交改动中）。前端默认按**最终真实契约**编写，不修改任何后端接口协议。

状态图例：

- **已实现（main）**：`main` 分支已有，可直接对接。
- **Phase 03 开发中**：当前 Phase 03 工作区已实现且本阶段已在本地真实后端联调验证；待 Phase 03 合并到 `main` 后随前端一起生效。
- **缺失 / 待联调**：后端尚未提供，前端做显式降级或本地适配，记录为后续事项。

## 1. 实际接口清单

### 1.1 健康检查与认证

| 方法与路径 | 状态 | 说明 / 前端处理 |
| --- | --- | --- |
| `GET /health` | 已实现（main） | 设置弹窗「测试连接」调用；无需 Token |
| Bearer Token（`POR_API_TOKENS` 映射 `user_id`） | 已实现（main） | 所有业务接口校验；前端在 `Authorization: Bearer` 中携带，Token 来源：设置弹窗（localStorage）> `VITE_API_TOKEN` |
| 401 / 403 / 404 / 409 / 413 / 422 / 429 / 502 / 503 错误 | 已实现 | `src/lib/errors.ts` 统一把 `detail`（字符串、校验数组、`{run_id,error,usage}`、`{duplicate_run_id}`）映射为中文提示 |

### 1.2 Session / Run / Chat / SSE

| 能力 | 方法与路径 | 状态 | 后端真实字段与前端适配 |
| --- | --- | --- | --- |
| 创建会话 | `POST /sessions` → `201` | 已实现（main） | `{session_id}`；新对话首次发送时才创建，避免空会话 |
| 会话列表 | `GET /sessions` | 已实现（main） | `[{session_id, created_at}]`；**无标题字段**，前端用首条用户消息截断推导标题 |
| 历史消息 | `GET /sessions/{id}/history` | 已实现（main） | `visible_history` → `[{role:"user"\|"assistant", content}]`；**无消息 ID、时间戳、run_id、引用、执行元数据**；刷新后仅恢复正文，执行详情 / 来源 / 沉淀提示只在当次页面会话内保留 |
| 删除会话 | `DELETE /sessions/{id}` → `204` | 已实现（main） | 级联清理 SDK 原文、Run 与证据，保留跨会话 Memory；删除当前会话后回到 `/` |
| 重命名会话 | `PATCH /sessions/{id}` | **缺失** | 前端把显示名保存在 localStorage（`useUiStore.sessionAliases`），弹窗中明确说明为本地显示名；待后端补充接口后切换为服务端字段 |
| 发起对话 | `POST /chat` | 已实现（main） | body 严格 `extra=forbid`：`{session_id, request_id, message, stream}`；`request_id` 为 UUID；`409` 会话忙或重复请求（`{duplicate_run_id}`）；`429` 预算超限、`502` 执行失败时 `detail={run_id,error,usage}` |
| 流式回答（SSE） | `POST /chat` `stream=true` | 已实现（main） | 见 §2；`src/api/client.ts` 使用 `fetch` + `ReadableStream` 解析（`EventSource` 不支持 POST）；`src/lib/sse.ts` 处理分片、CRLF、多行 data、注释行 |
| 停止生成 | 中断 `POST /chat` 的 fetch | 已实现（后端断连即取消） | 前端 `AbortController.abort()` 断开 SSE；当前后端请求作用域随之取消未完成 Run（历史回滚不保存），前端把已接收的部分文本保留为「已停止生成 · 本次回答未写入会话历史」的本地轮次；下一次发送时清理。已与后端实现核对，Mock 单测覆盖 abort |
| 重新生成 | 无独立接口 | **缺失** | 前端复用 `POST /chat`，为同一条用户消息生成新的 `request_id` 重新发送（会成为新的追加轮次，不替换旧回答）；待后端提供 regenerate / 截断能力 |
| 查询 Run | `GET /runs/{run_id}` | 已实现（main） | 返回 `run_id, session_id, request_id, status, route, agent, usage, elapsed_ms, created_at`；已封装 `getRun`，当前 UI 以 `done` 帧实时数据为主（历史无 run_id 可关联） |
| 执行过程 SSE 事件 | `event: start / agent / tool / delta / reset / done / error` | 已实现（main） | 见 §2 |
| 执行耗时 / Token 回执 | `done.usage.receipts` | 已实现（main） | 每个模型 / 工具调用的 `kind, component, status, ms, total_tokens, call_id, search`；右侧「执行过程」真实展示（`done.usage.memory` 为 Memory 读取 / 更新统计） |
| 引用来源详情 | `GET /runs/{id}/evidence` 或等价接口 | **缺失** | 证据已持久化在 `por_app.growth_evidence`，但无 HTTP 查询接口；SSE `tool` 事件不含参数 / 结果。真实模式「来源」入口只在发生检索类工具调用时出现，面板列出真实工具调用记录并明确提示待联调；内容（标题、摘录、定位、原文跳转）仅 Mock 模式演示 |
| 检索开关（个人资料 / 网络） | `/chat` 按次参数 | **缺失（协议不支持）** | 当前由服务端 `POR_ENABLE_RAG` / `POR_ENABLE_TAVILY`+`TAVILY_API_KEY` 配置，`/chat` 拒绝额外字段。真实模式两个开关可见但禁用，Tooltip 说明原因；Mock 模式可交互并影响 Mock 回答。语义未在前端自行实现 Agent 路由 |
| 附件 | `/chat` 附件字段 | **缺失（协议不支持）** | 附件入口复用真实 `POST /knowledge/documents`：上传成功并索引后由 Agent 通过个人资料检索使用；上传中 / 成功 / 失败均用附件芯片与 toast 提示「上传成功」与「索引完成 / 失败」的区别 |

### 1.3 个人资料（Knowledge Documents）

Phase 03 工作区已实现（`main` 仅有旧版列表 / 上传 / 原文 / 删除，无状态查询、重处理与按用户隔离）：

| 能力 | 方法与路径 | 状态 | 前端适配 |
| --- | --- | --- | --- |
| 上传并同步解析索引 | `POST /knowledge/documents`（multipart：`file`、`title?`、`source_url?`、`metadata?`） | Phase 03 开发中 | `201` 新建返回 `{document_id, duplicate:false, document}`；`200` 同用户同内容去重 `duplicate:true`。**请求内同步执行 Docling → Chunker → BGE-M3 → Milvus**，上传弹窗显示处理中说明；按 `document.processing_status` 区分「上传成功但索引失败 / 索引完成 / 处理中」 |
| 列表与搜索 | `GET /knowledge/documents?page&page_size&title&category&organization&data_origin` | Phase 03 开发中 | 前端以 `title` 做服务端子串搜索、`page_size=100`；有 `pending/processing` 时每 3 秒轮询 |
| 详情 | `GET /knowledge/documents/{id}` | 已实现 | 详情弹窗加载元数据与处理状态 |
| 状态轮询 | `GET /knowledge/documents/{id}/status` | Phase 03 开发中 | 已封装 `getDocumentStatus`；列表轮询已覆盖当前同步上传模式 |
| 原文 | `GET /knowledge/documents/{id}/file` | 已实现 | 带 Bearer `fetch` 取 `Blob`：Markdown 渲染、txt/json 预格式文本、PDF `iframe`、图片 `img`、其余格式提供下载；**未提供按 Chunk / 页码的原文定位接口**，对话引用跳转目前只能到「个人资料」文件列表 / 详情（Mock 中带 `?doc=` 打开详情） |
| 失败重试 | `POST /knowledge/documents/{id}/reprocess` | Phase 03 开发中 | 失败行与详情弹窗提供重试按钮，展示 loading 与 toast；真实环境 `ProxyError: 502 Bad Gateway` 失败条目已用于展示失败态，未对演示数据重复触发（Mock 单测覆盖成功 / 失败） |
| 删除 | `DELETE /knowledge/documents/{id}` → `204` | 已实现 | 二次确认，提示删除数据库记录、原文与可见向量；成功后清理列表与详情缓存 |

### 1.4 成长 Wiki

Phase 03 工作区已实现（`src/por/wiki_api.py`，`main` 尚无）：

| 能力 | 方法与路径 | 状态 | 前端适配 |
| --- | --- | --- | --- |
| 条目列表 | `GET /wiki/pages` | Phase 03 开发中 | `{items:[{path,title,summary,tags,updated_at,created_at,size,valid}], total}`；客户端搜索标题 / 摘要 / 标签 / 路径；`valid=false` 展示「元数据异常」徽标 |
| 读取页面 | `GET /wiki/pages/{path}` | Phase 03 开发中 | 返回 `{path, content, version, size, offset, total_chars, next_offset, metadata:{title,summary,tags,created_at,updated_at,sources}}`；`content` 含 Front Matter，前端用 `stripFrontMatter` 后渲染；**后端 `wiki.read_page` 未传分页参数，沿用 `workspace.read` 默认 6000 字符上限**，`next_offset != null` 时前端显示截断提示并禁用编辑，防止保存截断内容 |
| 创建页面 | `PUT /wiki/pages/{path}`（无 `expected_version`） | Phase 03 开发中 | 前端新建表单收集标题 / 可选路径（默认由标题生成 `notes/*.md`）/ 摘要 / 标签 / 正文，组装 Front Matter；`409` 提示同名路径已存在 |
| 更新页面 | `PUT /wiki/pages/{path}`（带 `expected_version`） | Phase 03 开发中 | 编辑正文时只发送 Markdown 正文（后端 `prepare_page` 保留原 title/summary/tags/created_at/sources，更新 `updated_at`）；`409` 显示版本冲突与「放弃本地修改并重新加载」 |
| 删除页面 | `DELETE /wiki/pages/{path}?version=...` | Phase 03 开发中 | 必须携带读取时的 `version`；确认弹窗说明会刷新 `wiki/index.md` |
| 索引 | `GET /wiki/index` | Phase 03 开发中 | 已封装 `getWikiIndex`（当前 UI 未单独展示索引页） |
| 自动沉淀开关 | `GET/PUT /wiki/settings` `{auto_save:boolean}` / `{wiki_auto_save:boolean}` | Phase 03 开发中 | Wiki 左栏「自动沉淀」Switch，失败 toast 并回滚依赖缓存 |
| 关联来源 | 页面 `metadata.sources` | Phase 03 开发中 | 来源由后端程序写入 Front Matter（`session_id/run_id/document_id/chunk_id/locator`）；右侧详情栏展示并支持跳转来源会话 / 个人资料 |
| Wiki 更新提示 | 无专用 SSE 事件 | **缺失（前端以真实数据推导）** | Run 开始前抓取 `GET /wiki/pages` 快照；当 SSE 出现真实 `write_file` / `edit_file` 工具事件后，在 `done` 后重取列表比对 `updated_at/size/created_at`，得出新建 / 更新条目；没有真实写入不展示入口。已用真实后端验证生成「Wiki 已更新 / 已沉淀 2 项」并打开条目 |
| 更新历史 / 修订记录 | 无 | **缺失** | 仅展示本次 Run 的实时沉淀与页面 `sources`；不建设额外 Wiki 数据模型，待 Phase 03 若增加修订接口再接入 |

### 1.5 Memory

| 能力 | 方法与路径 | 状态 | 前端适配 |
| --- | --- | --- | --- |
| 读取两份记忆文件 | 建议 `GET /memory/files` | **缺失** | 后端仅在工作空间 `memory/profile.md`、`memory/progress.md` 维护文件，`src/por/api.py` 未暴露任何 Memory 路由。真实模式页面展示「接口待联调」与预留契约，不读取、不伪造成功 |
| 保存 / 清除 | 建议 `PUT /memory/files/{profile\|progress}`（`content` + `expected_version`）、`DELETE /memory/files/{profile\|progress}?version=...` | **缺失** | 适配层位于 `src/features/memory/api.ts`；Mock 服务按上述契约实现（版本冲突 409、清除为空文件），页面完整演示阅读 / 编辑 / 清除确认。真实模式不会调用不存在的路由 |
| 记忆 update 统计（真实） | `done.usage.memory` | 已实现（main） | `read:{chars,error}`、`update:{status:"updated"\|"deleted"\|"unchanged", profile_chars, progress_chars, calls, deleted_lines, ms}\|{error}`；真实运行中已展示「记忆已更新」入口与沉淀详情 |
| 记忆读取失败 / 更新失败 | 同上 | 已实现（main） | 只记录原因、不影响已提交回答；详情面板在概览与沉淀记录中提示 |

### 1.6 开发环境 Mock 端点（非生产协议）

以下仅在 `VITE_USE_MOCKS=true` 时由 `src/api/mock/mockServer.ts` 在浏览器内响应，用于界面开发与交互演示：

- 全部真实路径的 Mock 实现：`/health`、`/sessions*`、`/chat`（同格式 SSE，含 tool / reset / done / error）、`/runs/{id}`、`/knowledge/documents*`、`/wiki/*`。
- 契约演示端点：`GET/PUT/DELETE /memory/files*`、`GET /runs/{id}/references`、`GET/POST /__mock/prefs`（Mock 检索开关同步）。
- Mock 数据全部来自 `src/api/mock/fixtures.ts` 的合成示例；每次整页刷新重置。界面中顶栏、页面徽标、横幅均标注 Mock。

## 2. SSE 事件协议与客户端处理

后端 `src/por/events.py` 输出标准 SSE 帧：`event: <name>\ndata: <json>\n\n`（无 `id`，无事件重放）。

| 事件 | payload | 前端处理 |
| --- | --- | --- |
| `start` | `{run_id, session_id}` | 记录 Run ID；若已进入终态则忽略后续事件；收到其它 `run_id` 的帧不覆盖当前流 |
| `agent` | `{agent, previous?}` | 记录 Agent 启动 / Handoff 步骤（执行时间线） |
| `tool` | `{agent, name, status:"started"\|"returned"\|"failed", call_id}` | 按 `call_id` 配对 running 步骤并记录客户端收到事件的时间差；配对失败时降级记录单步；不展示工具参数 / 结果（协议不含） |
| `delta` | `{text}` | 追加到当前助手预览；Markdown 增量渲染 + 流式光标 |
| `reset` | `{}` | 模型在工具调用前发送过渡语时清空当前预览（保留已提交历史消息） |
| `done` | `{run_id, session_id, status:"completed", route, agent, usage, elapsed_ms, answer}` | 用 `answer` 作为最终正文；提交历史缓存与本地 Run 元数据（按历史下标 `h{index}` 关联），清理流状态；后台刷新历史 |
| `error` | `{run_id, error, usage}` | 终止流式状态，转入失败本地轮次（保留原用户消息）并展示错误与「重新生成」；不把失败轮写入历史缓存 |

客户端约束（`src/features/chat/api.ts` + `chatStore.ts`）：

- 分片 / 换行边界：`SseParser` 增量缓冲，兼容 `\r\n` 与多行 `data:`；终态后忽略重复或迟到事件。
- 流状态按 `sessionId` 隔离存储：切换会话时旧会话事件只更新旧 session 的 store 切片，不污染当前页面；新会话发送会清空该会话旧的未提交本地轮次。
- 组件卸载或页面关闭：`AbortController` 随停止生成触发；流式请求带 `signal`；组件卸载不主动取消后台会话流（按 session 存储，返回时仍可见状态；刷新则依赖后端取消与历史查询）。
- 断线重连 / 恢复：后端无事件重放，已提交轮次可从历史恢复；SSE 中断时前端提示「连接中断，未收到完成事件」，不伪造成功；未收到终态的流不会写入历史。
- 停止生成 vs 取消 Run：当前后端在客户端断开连接时取消未提交 Run，两者等价；若未来后端改为后台继续执行，需要新增 `POST /runs/{id}/cancel` 与事件重放 / 订阅能力（已列为待联调）。

## 3. 后端问题与待联调事项

| 序号 | 事项 | 影响 | 建议 |
| --- | --- | --- | --- |
| 1 | 缺少 Memory HTTP 管理接口（读取 / 保存 / 清除） | 真实模式「我的记忆」只能展示待联调 | 按 §1.5 契约补充路由，复用 workspace 版本校验与用户级写锁；返回 `version`（SHA-256） |
| 2 | 缺少会话重命名 / 标题能力 | 侧栏标题依赖首条消息，重命名仅本地生效 | `PATCH /sessions/{id}` 或列表返回 `title` |
| 3 | 缺少证据 / 引用来源查询接口 | 真实模式来源入口只有工具调用记录，无标题、摘录、定位 | 暴露 `GET /runs/{run_id}/evidence` 或 `GET /runs/{run_id}/references`（返回 `id/kind/title/text/locator/url/document_id/chunk_id`） |
| 4 | `/chat` 不支持按次检索开关 | 两个检索开关真实模式只能禁用并解释服务端配置 | 若产品需要按次控制，在 `/chat` 增加可选字段（如 `options:{retrieval:{personal,web}}`）并定义与路由 / 工具权限的语义 |
| 5 | `/chat` 不支持附件 | 附件入口改为先上传到个人资料 | 若需直接挂附件，需明确多模态消息协议与存储归属 |
| 6 | 历史消息不含 Run / 来源 / 沉淀元数据 | 刷新后每条回答无法再打开执行详情、来源或 Wiki 更新记录；`GET /runs/{run_id}` 也无法从历史关联 | 历史接口返回消息对应 `run_id` 或消息 ID，并提供按 Run 查询工具事件 / 证据的能力 |
| 7 | SSE 无事件 ID、无重放；断连即取消 Run | 断线后无法恢复进行中的输出；停止接收与取消 Run 绑定 | 如需后台继续执行，增加 Run 取消接口与事件订阅 / 游标 |
| 8 | `GET /wiki/pages/{path}` 最长返回 6000 字符 | 超长 Wiki 页面被截断且前端禁用编辑 | `read_page` 传入分页 `offset/limit` 或对 wiki 读取放开 `max_bytes`；当前不会在截断状态下保存 |
| 9 | `tool` SSE 事件不含参数、结果与后端精确耗时 | 执行详情只能展示工具名 / Agent / 状态与客户端计时 | 视需要增加 `args_preview` / `duration_ms`，注意避免暴露敏感原文 |
| 10 | 无 Wiki / Memory 变更专用事件 | 「已沉淀」依靠工具事件 + 前后列表比对；Memory 依赖 `usage.memory.update` | 可在 `done` 中加入 `changes:{wiki:[...], memory:{...}}` 或独立事件简化前端并覆盖非工具触发变更 |
| 11 | `wiki/pages/{path}` 编辑只提交正文 | 后端保留原有 title/summary/tags；若要修改标题 / 标签需直接编辑 Front Matter | 当前新建时可设置元数据，已有页面编辑正文；如需元数据编辑可增加结构化字段 |
| 12 | 上传接口同步执行完整 RAG 管道 | 大文件上传请求耗时可达数十秒，超时风险 | 改为异步任务 + 状态轮询 / 进度（前端已兼容 `pending/processing` 轮询） |
| 13 | 本机实测 PDF 解析失败：`ProxyError: 502 Bad Gateway` | 真实环境上传 PDF 简历索引失败（状态 `failed`），md/txt 正常 | 检查 Docling / RapidOCR 模型下载或运行环境代理配置；属于环境问题，前端已正确显示失败原因与重试 |

## 4. 已对接状态总览

- 真实后端已联调通过（浏览器 + 真实模型 / PostgreSQL / RAG）：会话创建与列表、真实 SSE 流式回答（含工具调用 `search_knowledge`）、真实个人资料上传与索引（md/txt）、个人资料列表与原文预览、Wiki 列表读取 / 来源展示、Agent 真实写入 Wiki 并产生「已沉淀 2 项」提示与沉淀详情、真实 Memory 更新统计展示、健康检查与 Bearer 鉴权。
- 真实后端仅通过 API 脚本 / 单测验证、浏览器未执行破坏性写入的：文档重试 / 删除、Wiki 创建 / 更新 / 删除（真实环境通过 API 种子脚本验证过 PUT 创建与读取；浏览器端编辑 / 新建 / 删除在 Mock 模式验证）。
- 等待 Phase 03 完成后联调验收：文件进入索引后的完整「上传 → 检索引用 → 展示真实来源 → 自动沉淀 → 跨会话复用」闭环中的**来源详情展示**（依赖 §3-3）、PDF / 图片等复杂格式解析（依赖环境修复）、Memory 页面读写（依赖 §3-1）。
