# GrowAgent Frontend（Phase 03F / 03.4）

GrowAgent 个人成长 AI 工作空间的前端应用，技术栈：**React 18 + TypeScript + Vite + Tailwind CSS + shadcn/ui 风格组件（Radix + cva）+ Lucide + React Router + Zustand + TanStack Query + react-markdown（GFM / KaTeX / highlight.js）+ 原生 fetch SSE**。

Phase 03.4 已完成与真实后端的完整联调：真实引用来源与正文可点击引用、历史消息 Run 元数据恢复、Wiki/Memory 真实更新记录、Memory 管理、按次检索开关、附件关联、会话标题与重命名、完整 Wiki 读写与元数据编辑。详细验收见仓库根目录 `docs/PHASE_03_4_JOINT_ACCEPTANCE.md`。

## 快速开始（Windows PowerShell）

```powershell
cd frontend
npm install

# 真实后端模式（默认；后端按根目录 README 启动在 http://127.0.0.1:8000）
$env:VITE_PROXY_TARGET = 'http://127.0.0.1:8000'
$env:VITE_API_TOKEN    = '<local-token-1>'   # 仅本地开发便利，生产构建不会打包
$env:VITE_USE_MOCKS    = 'false'
npm run dev -- --port 5173

# Mock 界面演示模式（数据为合成演示，全部页面明确标注「演示数据 · Mock」）
$env:VITE_USE_MOCKS    = 'true'
npm run dev -- --port 5174
```

开发代理把 `/api/*` 转发到 `VITE_PROXY_TARGET`，浏览器只请求同源 `/api`。也可在页面「设置」中填写 Token（仅保存在当前浏览器 `localStorage`），切换 Token 会中止生成、清空前端查询缓存与 Run 元数据并回到首页，避免跨用户缓存污染。

### 环境变量

复制 `.env.example` 为 `.env.local`（已被忽略）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `/api` | 浏览器请求前缀；生产可由网关把 `/api` 反代到后端根路径 |
| `VITE_PROXY_TARGET` | `http://127.0.0.1:8000` | 仅 `vite.config.ts` 使用的开发代理目标 |
| `VITE_API_TOKEN` | 空 | **仅开发模式**读取的便捷 Token（`import.meta.env.DEV` 保护，生产构建不会打包）；后端密钥与模型 API Key 只配置在服务端 |
| `VITE_USE_MOCKS` | `false` | 是否启用开发环境 Mock 演示数据；**真实联调与验收必须为 `false`** |

浏览器 Token 安全边界：保存在 `localStorage` 的 Bearer Token 可被同源脚本读取，仅适用于个人设备或本地开发；公共设备请勿保存生产凭据，生产部署应通过受控网关/会话机制保护，不将共享密钥写进前端环境变量。

### 常用脚本

| 命令 | 作用 |
| --- | --- |
| `npm run dev` | 启动 Vite 开发服务器 |
| `npm run lint` | ESLint 9（TS + React Hooks） |
| `npm run typecheck` | `tsc -b --pretty false` |
| `npm test` | Vitest 单元测试（SSE、Markdown / 引用、chatStore、Mock 协议） |
| `npm run build` | 类型检查 + 生产构建（`dist/`，按路由懒加载拆包） |
| `npm run screenshots` | Mock 模式截图脚本（需先在 5174 启动 `VITE_USE_MOCKS=true`） |
| `node scripts/verify-phase034.mjs` | 真实后端浏览器验收脚本（需 5173 真实模式 + 后端 + 已上传资料，结果输出到 `docs/screenshots/` 与 `.tmp/phase034/e2e-report.json`） |

## 页面与功能

- `/`、`/chat/:sessionId` — 对话：
  - 多轮历史以服务端 `title` 展示会话标题，支持服务端重命名；历史消息携带稳定 `id` 与 `run_id`，刷新后自动按 `run_id` 拉取 Run 详情与引用来源，恢复引用按钮、正文引用点击、执行详情与沉淀记录；无关联的旧消息只展示正文。
  - 流式 SSE 渲染（`start/agent/tool/delta/reset/done/error`），Markdown（表格、代码高亮+复制、KaTeX 公式、任务列表）；正文中 `[KB-…]` / `[WEB-…]` 引用渲染为可点击角标，点击打开右侧来源面板并高亮对应引用。
  - 回答底部操作栏：复制、**再次提问**（将同一问题作为新消息再次发送，不替换原回答）、来源 N（仅统计真实被回答引用的证据）、Wiki/Memory 沉淀入口；失败/停止的本地轮次保留**重试**。
  - 会话中断/断连时先查询 Run 状态并刷新历史，不直接断言后端未提交；停止生成保留部分输出为未提交本地轮次，历史仍可恢复已提交结果。
  - 输入框：紧凑选中式「个人资料」「网络检索」按钮（依据 `GET /capabilities` 展示可用状态，按次随 `/chat` 发送 `options.retrieval`）；附件先上传到个人资料并建立索引，成功后随本轮发送文档 ID，移除芯片仅取消本轮关联（不删除个人资料文件）；精简底部提示。
  - 执行过程默认折叠为单行低强调状态；展开进入右侧详情栏，技术指标与调用回执收在可折叠区域。
- `/documents` — 个人资料：上传（拖拽/选择）、列表与搜索、状态（pending / processing / ready / failed）、原文预览（Markdown/文本/PDF iframe/图片）、失败重试、删除确认；上传成功与索引完成/失败分开反馈。
- `/wiki` — 成长 Wiki：目录搜索、阅读（完整长页面，不再被 6000 字符截断）、新建/编辑（标题、摘要、标签、正文实时预览；保存使用完整正文与真实版本号，409 冲突可放弃并重新加载）、删除、关联来源详情栏；自动沉淀开关移至「设置」。
- `/memory` — 我的记忆：真实读取 `profile.md` 与 `progress.md`，Markdown 阅读、手动编辑保存（版本冲突提示与重新加载）、清除单份记忆（确认说明历史对话正文不会被删除，另一份文件不受影响）；系统自动更新后缓存自动刷新。
- 右侧详情栏（默认关闭）：执行过程（用户可理解的步骤优先，技术数据折叠）、引用来源（区分「回答实际引用的来源」与「本轮检索未引用的证据」，展示标题、摘录、真实页码/章节/字符定位、原文入口/网页链接）、沉淀记录（后端记录的 Wiki 变更与 Memory 变更文件，字符数仅作次要信息）。
- 设置：Token/连接测试、Wiki 自动沉淀开关、数据模式说明；真实模式顶栏不显示「真实后端」开发标识，Mock 模式显示「演示数据 · Mock」。

## 目录结构

```text
frontend/
├── src/
│   ├── app/App.tsx               # 路由（页面级 React.lazy 懒加载）
│   ├── main.tsx                  # QueryClient / Tooltip / Toaster
│   ├── layouts/                  # AppLayout、Sidebar、TopBar、DetailPanel、SettingsDialog
│   ├── features/
│   │   ├── chat/                 # 对话页、Composer、MessageList、ExecutionTrace、RunDetailPanel、chatStore、runMeta、API
│   │   ├── documents/            # 资料页与上传/预览
│   │   ├── wiki/                 # 目录、阅读、编辑、来源面板
│   │   └── memory/               # 记忆管理
│   ├── api/                      # HTTP 客户端、配置、Mock 服务与 fixtures
│   ├── components/shared/        # MarkdownContent（含引用渲染与安全链接过滤）、状态组件
│   ├── stores/uiStore.ts         # 侧栏折叠、详情栏、检索开关偏好
│   ├── types/api.ts              # 与后端对齐的 TypeScript 契约
│   ├── lib/                      # SSE、错误映射、citations、Markdown/Front Matter 工具
│   └── styles/index.css
├── docs/
│   ├── API_INTEGRATION.md        # 接口契约、SSE 协议、安全边界与已知限制
│   ├── PHASE_03F_REPORT.md       # Phase 03F 报告（含 Phase 03.4 更新说明）
│   └── screenshots/              # 真实与 Mock 模式截图
├── scripts/capture-screenshots.mjs  # Mock 模式截图
├── scripts/verify-phase034.mjs      # Phase 03.4 真实模式浏览器验收
├── .env.example
└── package.json  vite.config.ts  tailwind.config.ts ...
```

## 视觉与工程约束

- 米白纸面（`#FAF8F4`）、暖白卡片、浅灰绿侧栏、低饱和鼠尾草绿强调；无渐变、无大屏、无装饰动画。
- 正文 15px/1.8，文档式回答排版；长代码块/表格/公式可横向滚动；引用角标使用 `[1]` 形式小型边框标签。
- 安全：Markdown 默认不渲染原始 HTML；链接仅允许 `http/https`、站内相对路径与内部 `grow-ref:` 引用协议；`javascript:`/`data:` 等被降级为纯文本；路由级懒加载拆分入口 chunk（KaTeX/highlight 位于按需加载的 Markdown chunk）。
- Mock 仅用于界面演示，所有 Mock 页面有可见「演示数据 · Mock」标识，不作为真实验收结论。
