# GrowAgent Frontend（Phase 03F）

GrowAgent 个人成长 AI 工作空间的前端应用，使用 **React 18 + TypeScript + Vite + Tailwind CSS + shadcn/ui 风格组件 + Lucide + React Router + Zustand + TanStack Query + react-markdown + 原生 SSE 流解析** 从零建设。

> 本目录不迁移旧 Public Opinion Research 前端代码；所有页面、组件与交互均为 GrowAgent 重新设计。

## 快速开始

```bash
cd frontend
npm install
cp .env.example .env.local     # 填入本地开发 token 等
npm run dev                    # http://127.0.0.1:5173
```

默认开发代理把 `/api/*` 转发到 `http://127.0.0.1:8000`（`VITE_PROXY_TARGET` 可改），浏览器只请求同源 `/api`，不硬编码后端地址。

后端先按仓库根目录 `README.md` 启动（PostgreSQL + `POST /sessions`、`POST /chat` 等）。Phase 03 的 Wiki / 文档状态与重处理等接口目前位于 `codex/phase-03-data-platform` 的开发工作区；合并前真实模式可先使用对话功能，Wiki / 文档增强能力在接口就绪后自动可用（前端已按最终契约对接）。

### 环境变量

复制 `.env.example` 为 `.env.local`（已被 `.gitignore` 忽略）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `/api` | 浏览器请求前缀；生产可由网关把 `/api` 反代到后端根路径 |
| `VITE_PROXY_TARGET` | `http://127.0.0.1:8000` | 仅 `vite.config.ts` 使用的开发代理目标 |
| `VITE_API_TOKEN` | 空 | 本地开发便捷 Token（对应后端 `POR_API_TOKENS` 中某个用户的值）；也可在页面「设置」中填写并仅保存在浏览器 localStorage |
| `VITE_USE_MOCKS` | `false` | 是否启用开发环境 Mock 演示数据；**真实联调与验收必须为 `false`** |

### 启动 Mock 演示模式（仅开发 / 界面演示）

```bash
# macOS / Linux / Git Bash
VITE_USE_MOCKS=true npm run dev -- --port 5174

# PowerShell
$env:VITE_USE_MOCKS='true'; npm run dev -- --port 5174
```

Mock 模式有独立的 Vite 依赖缓存（`node_modules/.vite-mock`），不会影响真实模式的缓存；界面顶栏、页面徽标与横幅都会明确标注「演示数据 · Mock」。Mock 代码只在 `VITE_USE_MOCKS=true` 时通过动态 `import()` 加载，并只实现与真实后端相同的 HTTP/SSE 路径（另有少数契约演示端点，详见 [docs/API_INTEGRATION.md](docs/API_INTEGRATION.md)）。

### 常用脚本

| 命令 | 作用 |
| --- | --- |
| `npm run dev` | 启动 Vite 开发服务器 |
| `npm run build` | TypeScript 构建检查 + 生产构建（`dist/`） |
| `npm run preview` | 预览生产构建 |
| `npm run typecheck` | `tsc -b --noEmit` |
| `npm run lint` | ESLint 9（TS + React Hooks） |
| `npm test` | Vitest 单元测试（SSE 解析、store、Mock 协议、Markdown 工具） |
| `npm run screenshots` | 使用 Playwright Core 驱动本机 Chrome 生成 `docs/screenshots/` 截图（需先启动 5173 真实模式与 5174 Mock 模式） |

## 页面与功能

默认首页是 Agent 对话页（无独立宣传页 / 数据大屏）：

- `/`、`/chat/:sessionId` — 对话：多轮对话、SSE 增量渲染、Markdown（GFM 表格 / 代码高亮 / KaTeX 公式）、复制、停止生成、重新生成、自动滚动（用户上滚后不强制拉回）、失败重试；新建会话、历史会话列表、切换、本地显示名重命名、删除；执行过程默认折叠为一行低强调状态，展开为右侧详情栏。输入框含附件、个人资料检索、网络检索、发送；附件复用 `POST /knowledge/documents` 进入个人资料检索。
- `/documents` — 个人资料：文件上传（拖拽 / 选择，标题可选）、列表、按标题搜索、类型 / 大小 / 上传时间 / 索引状态、原文预览与下载、失败重试、删除确认；上传成功与索引完成分开提示；状态按后端 `pending / processing / ready / failed` 展示。
- `/wiki` — 成长 Wiki：左侧目录 + 搜索 + 新建条目 + 自动沉淀开关；中央 Markdown 阅读；`编辑` 模式左右分栏实时预览（标题 / 摘要 / 标签 / 路径 / 正文），乐观锁 `expected_version` 冲突提示；删除确认；关联来源在右侧详情栏展示。
- `/memory` — 我的记忆：真实模式如实展示「后端尚无 Memory 管理接口」的待联调说明与预留契约；Mock 模式完整演示两份文件（用户画像 / 学习与项目进展）的 Markdown 阅读、编辑保存（版本校验）、清除确认。**Mock 不作为真实数据或验收结果。**

### 右侧详情栏

默认关闭，按需从回答底部操作栏或 Wiki 页展开，统一承载：

- 执行过程：路由、最终 Agent、总耗时、模型 / 工具 / 检索次数、Token、Memory 读取、执行步骤时间线、后端调用回执（耗时与 Token）。
- 引用来源：真实模式下展示本次检索工具调用记录并说明来源详情接口待补充；Mock 模式演示带标题、摘录、定位、原文跳转的引用卡片。
- 沉淀记录：Wiki 更新（来自真实 `write_file` / `edit_file` 事件与 Run 前后列表比对）、Memory 更新统计（来自 `done.usage.memory.update`）。
- 关联来源：Wiki 页面 Front Matter 里的来源记录，可跳转来源会话或个人资料。

## 目录结构

```text
frontend/
├── src/
│   ├── app/App.tsx               # 路由
│   ├── main.tsx                  # QueryClient / Tooltip / Toaster
│   ├── layouts/                  # AppLayout、Sidebar、TopBar、DetailPanel、SettingsDialog
│   ├── features/
│   │   ├── chat/                 # 对话页、Composer、消息列表、执行状态、操作栏、详情面板、store、API
│   │   ├── documents/            # 个人资料页与上传/预览
│   │   ├── wiki/                 # 目录、阅读、编辑、关联来源面板
│   │   └── memory/               # 记忆页（真实待联调 / Mock 演示）
│   ├── api/                      # HTTP 客户端、配置、Mock 服务与 fixtures
│   ├── components/ui/            # shadcn/ui 风格基础组件（Radix + cva + tailwind-merge）
│   ├── components/shared/        # MarkdownContent、状态 / 空态 / 确认弹窗
│   ├── stores/uiStore.ts         # 侧栏折叠、详情栏、本地会话别名、Mock 检索偏好
│   ├── types/api.ts              # 与真实后端对齐的 TypeScript 接口
│   ├── lib/                      # SSE 解析、错误映射、Markdown/Front Matter 工具
│   └── styles/index.css          # 主题变量、排版、Markdown 与代码高亮样式
├── docs/
│   ├── API_INTEGRATION.md        # 接口清单、SSE 协议、适配层、待联调事项
│   ├── PHASE_03F_REPORT.md       # 开发与验收报告
│   └── screenshots/              # 浏览器实际截图
├── scripts/capture-screenshots.mjs
├── .env.example
├── package.json  vite.config.ts  tailwind.config.ts  ...
```

## 视觉规范

- 米白纸面背景 `#FAF8F4`、暖白卡片、浅灰绿侧栏、低饱和鼠尾草绿作为唯一品牌 / 选中 / 主操作色；正文深墨色保证对比度。
- 不使用渐变、玻璃拟态、装饰动画、大卡片堆叠或蓝色后台风格；中文使用系统字体栈 + 苹方 / 微软雅黑 / Noto Sans SC，代码使用 JetBrains Mono / Consolas 栈。
- 回答为文档式排版，不加气泡或大卡片；用户消息使用紧凑暖灰气泡；代码块带语言标签与复制按钮；表格可横向滚动；公式 KaTeX 可滚动。
- 所有图标来自 Lucide，不使用 Emoji 充当 UI 图标。

## 数据模式与真实性的约定

- 默认 `VITE_USE_MOCKS=false`：所有数据来自真实后端；顶栏显示「真实后端」。
- 任何未实现的真实能力都不伪造成功：Memory 真实模式显示待联调；引用来源真实模式只展示真实工具调用记录；检索开关真实模式禁用并解释后端当前仅支持服务端配置。
- Mock 仅用于开发 / 演示，所有 Mock 页面都有可见标识；不得将 Mock 截图或数据当作端到端验收结果（报告中有明确区分）。

## 测试与验证

```bash
npm run lint
npm run typecheck
npm test
npm run build
```

浏览器截图验证脚本见 `scripts/capture-screenshots.mjs`，详细结果与联调清单见 [docs/PHASE_03F_REPORT.md](docs/PHASE_03F_REPORT.md)。
