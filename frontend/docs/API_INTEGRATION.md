# Phase 03.4 · API 与 SSE 对接清单

本文件对应 `codex/phase-03f-frontend` 分支（已合并 Phase 03 后端），全部能力已在真实后端（FastAPI + PostgreSQL + Milvus + 真实模型 / BGE-M3）联调验证。状态：**全部已实现**；仅保留明确标注的协议边界与后续事项。

## 1. 认证、健康检查与能力

| 方法与路径 | 字段 / 行为 |
| --- | --- |
| `GET /health` | `{status:"ok"}`，无需 Token；设置弹窗「测试连接」使用 |
| `GET /capabilities` | 需 Bearer。`{retrieval:{personal,web}, memory_files:true, references:true, sessions:{rename:true,title:true}}`；前端据此决定检索按钮是否可用 |
| Bearer Token | 所有业务路由校验 `Authorization: Bearer <token>`（`POR_API_TOKENS` 映射 user_id）；其他用户资源统一返回 404 |
| 错误格式 | `detail` 为字符串、校验数组或对象（`{run_id,error,usage}` / `{duplicate_run_id}` / `{error:"attachment_unavailable",detail}`）；`src/lib/errors.ts` 统一转中文 |
| 状态码 | 401 未认证 / 404 不存在或无权 / 409 会话忙、重复请求、版本冲突、同名页面 / 413 过大 / 422 参数与附件校验 / 429 预算 / 502 执行失败 / 503 配置或数据库不可用 |

## 2. Session / Run / Chat / SSE

| 能力 | 方法与路径 | 契约 |
| --- | --- | --- |
| 创建会话 | `POST /sessions` → 201 | `{session_id, title:""}`；新对话在首条消息时才创建 |
| 会话列表 | `GET /sessions` | `[{session_id, title, created_at}]` 按创建时间倒序；旧会话无标题时服务端按首条用户消息回填标题（24 字符截断 + `…`） |
| 重命名会话 | `PATCH /sessions/{id}` | 请求 `{title}`（1-80 字符，去空校验）；返回 `{session_id,title,created_at}`；持久化在服务端，刷新/跨浏览器一致 |
| 历史消息 | `GET /sessions/{id}/history` | `[{id, role, content, run_id?}]`；`id` 为稳定消息 ID（旧版本无绑定消息为确定性 `legacy-…`）；已提交轮次带 `run_id`；失败/取消 Run 不会产生绑定 |
| 删除会话 | `DELETE /sessions/{id}` → 204 | 级联清理 SDK 原文、Run、消息绑定、证据与 Wiki 变更记录；保留跨会话 Memory |
| 发起对话 | `POST /chat` | 严格 `extra=forbid`：`{session_id, request_id, message, stream}` + 可选 `options:{retrieval:{personal,web}}`、`attachments:[document_id]`（最多 10 个）；`request_id` 为 UUID；未传 `options` 时默认 personal=true、web=true，再与服务端全局配置取交集 |
| 检索开关语义 | `options.retrieval` | 开启=本轮允许按需使用（不强制调用）；关闭=对应工具不注册（主 Agent/Handoff/子 Agent 共用同一工具列表）且工具函数内再次校验，提示词同步说明不可用；全局 `POR_ENABLE_RAG` / `POR_ENABLE_TAVILY` 关闭时前端单次开关无法强制开启；Memory/Wiki 不受开关控制 |
| 附件关联 | `/chat` `attachments` | 仅允许当前用户已上传的 `document_id`，否则 422 且不执行 Agent；Run 记录附件 `{document_id,title,file_type,processing_status}` 并注入 Agent 参考数据；附件本质仍保存于个人资料库（`POST /knowledge/documents`），Agent 通过 `search_knowledge` / `read_document` 检索回查；前端移除输入框芯片只取消本轮关联，不删除资料 |
| 查询 Run | `GET /runs/{run_id}` | `{run_id,session_id,request_id,status,route,agent,usage,elapsed_ms,created_at,trace,citations,attachments,wiki_updates}`；`trace` 为真实 Agent 移交/工具调用步骤（`kind,agent,previous?,name?,call_id?,status,at_ms,ms?`） |
| 引用来源 | `GET /runs/{run_id}/references` | `{run_id,supported:true,items:[{id,kind:"personal"\|"web"\|"tool",title,snippet,locator,url?,document_id?,chunk_id?,cited,status:"cited"\|"retrieved"}],retrieved_count,cited_count,invalid_citations}`；验证 Run 归属，仅返回本轮 `growth_evidence` 真实记录；`cited` 由后端在回答提交时按引用协议校验写入 `runs.citations` |
| 停止生成 | 中断 `POST /chat` fetch | 后端取消未提交 Run 并回滚 SDK 消息；前端保留部分文本为本地「已停止生成」轮次，提供「重试」；若后端已提交则先查询 Run 状态并刷新历史 |

### 2.1 SSE 事件

`POST /chat` 且 `stream=true` 返回 `text/event-stream`：`event: <name>\ndata: <json>\n\n`（无事件 ID / 重放）。

| 事件 | payload | 前端处理 |
| --- | --- | --- |
| `start` | `{run_id, session_id}` | 记录 Run ID（用于断连时查询 Run 状态） |
| `agent` | `{agent, previous?}` | 追加 Agent 步骤（移交展示为 `previous → agent`） |
| `tool` | `{agent, name, status:"started"\|"returned"\|"failed", call_id}` | 按 `call_id` 配对步骤；只展示工具名/Agent/状态/客户端计时 |
| `delta` | `{text}` | 追加预览文本 |
| `reset` | `{}` | 工具调用前清空过渡语预览 |
| `done` | `{run_id, session_id, title, status, route, agent, usage, elapsed_ms, answer, wiki_updates, trace, citations?, attachments?}` | 用 `answer` 作最终正文；`wiki_updates` 为后端记录的真实 Wiki 变更；随后调用 `GET /runs/{id}/references` 获取引用并写入按 `run_id` 索引的元数据；刷新历史/会话列表/相关 Memory、Wiki 缓存 |
| `error` | `{run_id, error, usage}` | 转入失败本地轮次（保留「重试」）；若 `run_id` 存在会先查询 Run 最终状态，已提交则恢复历史而非误报失败 |

### 2.2 引用协议

- 后端系统提示要求业务 Agent 在引用个人资料或网页证据时在结论后标注工具返回的 `evidence_id`，如 `[KB-3f9a1c2b]` 或完整 24 位 ID。
- 回答提交时 `por.citations.resolve` 只接受本轮已授权/已保存证据：完整 ID 或唯一前缀（`KB-/WEB-/MCP-` + 至少 6 位 hex）匹配；未知或歧义 token 记入 `invalid_citations`，不会被当作来源。
- 前端 `linkCitations` 只转换代码段之外的引用 token；`resolveReferenceId` 使用同样的唯一前缀规则映射到当前 Run 的 references 列表，点击角标打开来源面板并高亮匹配卡片；未匹配时提示并忽略。来源数量只统计 `cited:true` 的证据。

## 3. 个人资料（Knowledge Documents）

| 能力 | 方法与路径 | 说明 |
| --- | --- | --- |
| 上传并同步解析索引 | `POST /knowledge/documents`（multipart `file`、`title?`、`source_url?`、`metadata?`） | 201 新建 / 200 同用户同内容去重（`duplicate:true`）；同步执行 Docling → HybridChunker → BGE-M3 → Milvus；任一步失败标记 `failed` 并记录真实原因，不会标记为 `ready` |
| 列表与筛选 | `GET /knowledge/documents?page&page_size&title&category&organization&data_origin` | 只返回当前用户；`pending/processing` 时前端 3 秒轮询 |
| 详情 / 状态 | `GET /knowledge/documents/{id}`、`/status` | 状态 `pending/processing/ready/failed`、`processing_error`、`chunk_count`、`indexed_at` |
| 原文 | `GET /knowledge/documents/{id}/file` | 带 Bearer 的 Blob 预览：Markdown 渲染、文本预格式、PDF iframe、图片 |
| 重试 / 删除 | `POST /knowledge/documents/{id}/reprocess`、`DELETE /knowledge/documents/{id}` | 删除数据库记录与可见向量；残留向量由 PostgreSQL 状态校验过滤 |

## 4. 成长 Wiki

| 能力 | 方法与路径 | 说明 |
| --- | --- | --- |
| 列表 | `GET /wiki/pages` | `{items:[{path,title,summary,tags,updated_at,created_at,size,valid}],total}` |
| 读取 | `GET /wiki/pages/{path}` | 返回**完整**文件内容（受 `POR_FILE_MAX_BYTES` 限制）、`version`、`size`、`metadata{title,summary,tags,created_at,updated_at,sources}`；`next_offset` 恒为 null（Agent 文件工具仍保留 6000 字符分页上限，两者分开） |
| 创建 / 更新 | `PUT /wiki/pages/{path}` | 请求 `{content, expected_version?}`；`content` 为完整 Markdown（含 Front Matter 时可同时更新标题/摘要/标签；后端保留 `created_at` 与已有 `sources`，来源只信任当前 Run）；无 `expected_version` 创建、携带时乐观锁更新（409 冲突）；写入后刷新 `wiki/index.md` |
| 删除 | `DELETE /wiki/pages/{path}?version=...` | 必须携带当前版本，刷新索引 |
| 自动沉淀开关 | `GET/PUT /wiki/settings` | `{wiki_auto_save:boolean}`；前端开关位于「设置」弹窗 |
| 关联来源 | 页面 `metadata.sources` | 后端写入的 `session_id/run_id/document_id/chunk_id/locator` |
| 后端记录变更 | `done.wiki_updates` / `GET /runs/{id}` 的 `wiki_updates` | `write_file` / `edit_file` 工具成功后立即尽力写入 `growth_wiki_changes`（Run ID、Session、路径、标题、类型 created/updated、版本、时间）；若即时落库失败，在 Run 结束（completed / failed / cancelled）提交事务中幂等补写未落库记录；同一 Run 多次更新同一页面合并为最终状态且保留首次 created 语义；Run 后续失败或取消时已写出的文件记录仍保留；手动页面编辑/删除不归属任何 Run |

## 5. Memory

| 能力 | 方法与路径 | 说明 |
| --- | --- | --- |
| 读取 | `GET /memory/files` | `{items:[{name:"profile"\|"progress", label, fileName, content, version, updated_at}]}`；只访问当前用户 `memory/profile.md` 与 `memory/progress.md` |
| 保存 | `PUT /memory/files/{name}` | 请求 `{content, expected_version}`；校验版本（文件不存在时 `expected_version:null`）与字符上限（profile 6000 / progress 8000）；复用用户级写锁与原子替换；409 冲突 |
| 清除 | `DELETE /memory/files/{name}?version=...` | 仅将指定文件清空为空文件，另一份文件不受影响；版本不匹配 409 |
| 自动维护统计 | `done.usage.memory.update` / Run 详情 | `{status:"updated"\|"deleted"\|"unchanged", changed_files:["profile"|"progress"], profile_chars, progress_chars, calls, deleted_lines, ms}\|{error}`；字符数作为次要技术信息展示，优先展示哪份记忆发生变化 |

系统在回答提交后使用轻量模型更新 Memory；业务 Agent 不可写 `memory/`。手动清除记忆不会删除历史对话正文，后续对话仍可能重新沉淀。

## 6. 开发环境 Mock 端点

`VITE_USE_MOCKS=true` 时由 `src/api/mock/mockServer.ts` 在浏览器内响应与真实后端相同的路径与 SSE 格式（包括 `/capabilities`、会话 `title`/重命名、`/chat` 的 `options.retrieval` 与 `attachments`、`/runs/{id}/references`、`/memory/files*`、`/wiki/*`、`/knowledge/documents*`）。Mock 代码通过动态 `import()` 加载且不进入默认构建产物；界面顶栏/页面徽标显示「演示数据 · Mock」。

## 7. 安全边界与已知限制

- 浏览器 Token 保存在 `localStorage` 并随 `Authorization` 发送；`VITE_API_TOKEN` 仅在 `import.meta.env.DEV` 下读取，生产构建不会打包；服务端密钥与模型 API Key 从不下发前端。切换 Token 会中止流、清空 TanStack Query 缓存与 Run 元数据并回首页。
- Markdown 不渲染原始 HTML；自定义 `a` 渲染仅允许 `http://`、`https://`、站内相对路径与内部 `grow-ref:` 引用，其他协议降级为纯文本；外链加 `rel="noreferrer noopener"`。
- SSE 无事件 ID/重放，断线后不能续传；前端在断线/取消时查询 `GET /runs/{id}` 并刷新历史，已提交回答可恢复，未提交则保留失败/停止轮次与重试按钮。没有后台继续执行与 `POST /runs/{id}/cancel` 接口。
- `POST /knowledge/documents` 同步执行解析索引，大文件可能耗时较长（前端已兼容 `pending/processing` 轮询）。
- 上传 PDF 时若运行环境带有不可达的 HTTP(S) 代理，Docling 会因在线校验模型 revision 失败；启动后端设置 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1` 复用本地缓存即可（详见根 README 与 `docs/PHASE_03_4_JOINT_ACCEPTANCE.md`）。
- Wiki 不建设版本历史/回收站；Memory 不引入独立数据库；「再次提问」是追加新轮次而非替换/分支，当前不提供回答版本树。
- 前端单 Chunk 提示：入口 `index` 约 470 kB，Markdown（KaTeX/highlight）约为按需加载的独立 chunk（约 624 kB），已做路由级懒加载；未引入更复杂构建优化。
