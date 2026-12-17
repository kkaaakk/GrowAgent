# Phase 02 · Memory 与文件能力实现与验收

本文件对应 PR #10 的收尾工作。实验对照与量化数据见 [RESULTS_FILE.md](../experiments/memory/RESULTS_FILE.md)；Mem0 历史实验见 [RESULTS.md](../experiments/memory/RESULTS.md)。

## 1. 最终 Memory 方案

V1.0 采用**文件式长期记忆**：每个用户一个工作空间，`memory/profile.md` 保存稳定背景、长期目标、稳定偏好和知识基础，`memory/progress.md` 保存学习与项目进度、近期计划和待解决问题。生产和运行入口不再依赖 Mem0。

选择理由：

- 在冻结的 5 用户 × 20 轮数据上，写入精确率 98.5%，下游问答 25/25，20 个变更题中仅 1 例旧值残留。
- 相比 Mem0 智能提取（A1），累计 Token 从 864,702 降至 147,887（-82.9%），成本从 ¥0.2100 降至 ¥0.0634。
- 相比 Mem0 原文存储（E），精确率 95.0% → 98.5%，下游 18/25 → 25/25；代价是累计 Token 4,769 → 147,887、成本 ¥0.0050 → ¥0.0634。
- Markdown 文件可读、可审查、可直接注入模型；没有向量库、记忆知识图谱或独立 Memory 服务。

## 2. 更新与读取流程

### 读取

1. 请求通过 Bearer 认证得到可信 `user_id`，会话级 advisory lock 保证同一 Session 串行。
2. Router 先分类，Router 不加载长期记忆。
3. 分类后 `FileMemory.load` 读取该用户两个文件，形成一次 Run 内复用的快照。
4. 快照通过 `business_config` 的 `call_model_input_filter` 作为低优先级参考消息插入模型输入；Handoff 和 `Agent.as_tool()` 复用同一 RunConfig，因此专业 Agent 能拿到同一份快照，且每次模型调用只注入一次。
5. 同用户跨 Session 复用；不同用户目录隔离；读取失败只记录 `usage.memory.read.error`，不阻断回答。

### 更新

1. 回答成功、Session 与 Run 已提交后，系统执行一次 Memory 更新；业务 Agent 不参与，也不能写 `memory/`。
2. 更新模型为 qwen-flash，输入包括当前两个文件全文、本轮用户消息、最近对话、助手回复（仅辅助理解）、用户/会话标识和时间。
3. 模型只输出 JSON 对象 `{"profile": ..., "progress": ...}`；系统校验结构、合并、纠正、删除、去重，并由代码完成长度检查和写入。
4. 没有有效变化时返回 `unchanged`，不写文件；超过配置长度先做一次压缩调用，仍超限则保留旧文件并记录失败，绝不静默截断。
5. 写入使用用户级锁、SHA-256 版本校验、临时文件 + `fsync` + `os.replace` 原子替换。
6. 更新失败只写日志和 `usage.memory.update.error`，已提交回答保持可用。

## 3. 工作空间

```text
.workspace/                      # POR_WORKSPACE_DIR
  users/<user_id>/
    memory/
      profile.md
      progress.md
    wiki/
    documents/
```

`user_id` 来自认证上下文。简单标识直接作为目录名，其他标识使用确定性哈希名，避免 `..`、路径分隔符和 Windows 保留名。

## 4. 文件工具与权限

| 工具 | 权限与行为 |
| --- | --- |
| list_files | 读 `memory/`、`wiki/`、`documents/`；不跟随符号链接 |
| search_files | 匹配文件名与文本行；单文件大小与结果数量受限 |
| read_file | 读取 UTF-8 文本，支持字符偏移分页，返回 SHA-256 `version` |
| write_file | 仅在 `wiki/` 创建新文件；目标存在时失败 |
| edit_file | 仅在 `wiki/` 修改；必须携带最近一次 `read_file` 的 `version` |

业务 Agent 不能写 `memory/` 或 `documents/`；`documents/` 的上传、删除和资产管理留给 Phase 03 数据中台。工具只接受相对路径，拒绝绝对路径、`..`、反斜杠、越权顶层目录和符号链接逃逸。

## 5. 并发与原子性

- 进程内：每个用户一个 `asyncio.Lock`，同一进程的 Memory 更新与 Wiki 写入串行。
- 跨进程：用户目录下 `.write.lock` 使用 `O_CREAT | O_EXCL` 抢占，超过 120 秒的锁文件可被清理。只保证单机或共享本地文件系统上的尽力互斥，不是分布式锁。
- 版本：`read_file`/`edit_file` 用内容 SHA-256；Memory 两个文件在写入前同时校验读到的版本。
- 原子：同目录临时文件写入并 `fsync` 后 `os.replace`；失败时清理临时文件，原文件不变。
- Memory 更新在用户锁内完成读取、模型调用和替换，避免旧快照覆盖新内容；模型调用失败不会留下半写文件。

## 6. Harness 集成

- 五个文件工具通过 `tool_call` 复用共享预算、工具调用回执、Hooks 和 SSE `tool` 事件。
- 文件工具输出本身有大小上限和分页，不进入 L1 原文表；Tavily/MCP 的 L1 行为不变。
- Memory 更新使用 `Budget.auxiliary("memory")`：在 Run 结算后追加一条模型回执，Token、耗时与费用进入 `usage`，但不增加业务 `model_calls` 准入计数。若 Run 在提交前已失败，则不执行更新；提交后的系统维护调用不受已结算 Token 阈值限制，这一点在报告中明确说明。
- 没有新增 Memory Workflow、独立预算系统或新的工具治理层。

## 7. 主要修改文件

| 文件 | 职责 |
| --- | --- |
| [src/por/workspace.py](../src/por/workspace.py) | 用户工作空间、路径防护、版本、锁和原子写入 |
| [src/por/memory.py](../src/por/memory.py) | 文件式 Memory 读取、qwen-flash 更新、长度与失败处理 |
| [src/por/tools.py](../src/por/tools.py) | 五个文件工具及权限错误返回 |
| [src/por/agents.py](../src/por/agents.py) | Memory 快照注入、文件工具注册、业务提示 |
| [src/por/chat.py](../src/por/chat.py) | 分类后读取、提交后更新、辅助 Token 回写 |
| [src/por/budget.py](../src/por/budget.py) | `auxiliary` 系统辅助调用计量 |
| [src/por/api.py](../src/por/api.py) | 移除 Mem0 生产状态与 `/memories` 路由 |
| [src/por/config.py](../src/por/config.py) | 工作空间、文件限制、Memory 模型配置 |
| [pyproject.toml](../pyproject.toml) | Mem0 移入 `memory` 实验依赖组 |
| [scripts/smoke_growth.py](../scripts/smoke_growth.py) | 真实模型 Memory、文件工具与 Wiki 闭环验收 |
| [tests/test_workspace.py](../tests/test_workspace.py) · [tests/test_memory.py](../tests/test_memory.py) · [tests/test_file_tools.py](../tests/test_file_tools.py) | 路径、版本、原子性、Memory 更新与工具测试 |

## 8. 验收结果

### 自动化测试

```powershell
$env:POR_TEST_DATABASE_URL = $env:POR_DATABASE_URL
uv run --locked ruff check src scripts tests experiments
uv run --locked pytest -q
```

结果：`37 passed, 3 skipped`。跳过项为两个独立 RAG 实验模块和本机 Windows 账户未启用的符号链接用例；路径穿越、绝对路径、越权目录、版本冲突、并发写入、原子失败、Memory 读取/更新/压缩/删除/失败、文件工具权限与跨用户隔离均有测试覆盖。CI 的 Ubuntu runner 会执行符号链接用例。

### Memory 验收

| 项 | 结果 | 证据 |
| --- | --- | --- |
| 新 Session 回忆背景 | 通过 | 实验 F 最终文件与下游背景题；smoke 跨 Session `memory.read.chars > 0` |
| 修改长期目标 | 通过（u1–u4 保留最新目标；u5 漏掉显式目标，但保留“已签约算法工程师”，下游仍使用最新事实） |
| 更新学习/项目进度 | 通过 | 每轮 `progress.md` 更新；最终文件包含完成/接受/拒绝状态 |
| 重复信息合并不追加 | 通过 | u2 重复偏好只保留一条；F 组 100 轮中有多轮 `unchanged` |
| 临时问答不污染 | 通过 | 天空、月亮、企鹅等未进入最终文件 |
| 删除指定记忆 | 通过 | smoke 删除猫/城市；最终文件不再包含；历史 Session 旧消息仍保留，已在报告中区分 |
| 不同用户隔离 | 通过 | 单元测试、smoke 跨用户 404、对方 `memory.read.chars == 0` |
| 并发更新不静默覆盖 | 通过 | 工作空间并发测试、版本冲突测试、用户锁 |
| 更新失败不影响回答 | 通过 | `test_chat` 注入 Memory 更新异常，回答仍 `completed`；`test_memory` 模型失败保留旧文件 |

### 文件工具验收

| 项 | 结果 |
| --- | --- |
| 五个工具正常执行 | 通过（单元测试与 smoke） |
| 业务 Agent 创建/搜索/读取/修改 Wiki | 通过（smoke Wiki 闭环） |
| 不能修改 Memory | 通过（`path_denied`） |
| 不能越权修改 documents | 通过（`path_denied`） |
| 不能访问其他用户工作空间 | 通过（`not_found` / 隔离目录） |
| 路径穿越与符号链接拒绝 | 通过（绝对路径、`..`、反斜杠、越权目录；符号链接用例在 CI 执行） |
| 版本冲突识别 | 通过（`version_conflict`，旧内容不被覆盖） |
| 写入异常不破坏原文件 | 通过（临时文件 + 原子替换测试） |

### Agent 集成与 Wiki 闭环

真实模型执行记录（`scripts/smoke_growth.py`，2026-12-17）：

| 场景 | Run 前缀 | 路由 / Agent | 模型调用 / 工具调用 | Token | Memory 读取字符 |
| --- | --- | --- | ---: | ---: | ---: |
| Learning 条件概率 | 4d59d002 | learning | 2 / 0 | 1,590 | 0 |
| Career 岗位研究 | c8241313 | career | 3 / 1（list_files） | 4,486 | 263 |
| Manager SQL + 简历 | 0c409ded | manager | 6 / 2（ask_learning、ask_career） | 11,265 | 305 |
| Wiki 写入 | b0e925da | learning | 4 / 1（write_file） | 8,506 | 378 |
| 新 Session 读取 Wiki | 449b6d1e | manager | 4 / 2（list_files、read_file） | 7,012 | 478 |
| 新 Session 跨会话回忆 | ba870e2e | learning | 2 / 0 | 1,946 | 514 |
| 删除猫/城市记忆 | 72a3dbf5 | manager | 2 / 0 | 2,394 | 540 |

- Learning Agent 用用户专业与篮球偏好完成条件概率教学；第二轮 Memory 读取 263 字符。
- Career Agent 读取长期记忆后给出岗位类型与准备建议；本轮仍出现未检索就推荐真实公司名的倾向，已记录为后续提示词优化项。
- Manager 同时调用 `ask_learning` 与 `ask_career`，专业 Agent 均获得同一份 Memory 快照，最后由 Manager 整合。
- Wiki 闭环：写入 `wiki/plan.md` 并返回项目代号 `WIKI4BBB9000`；新 Session 通过 `list_files` + `read_file` 找到同一代号。
- 删除请求由系统更新逻辑执行，`deleted_lines=3`，`profile.md` 与 `progress.md` 均不再包含“团子”或“青岛”；Manager 本身没有写 Memory 权限，回答中明确说明不能直接修改。
- 另一身份访问原会话返回 404，发起新对话时 `memory.read.chars == 0`。

## 9. 已知问题与后续

- Memory 更新在回答提交后同步等待，P50 约 2.26 秒；高并发时需要改为有界后台队列。
- 全量加载的读取 Token 随文件增长；当前文件平均 322 Token，上限 8,000 字符，后续再评估按需加载。
- 锁是单机/共享本地文件系统的尽力互斥，不是分布式锁；多实例部署需要数据库或对象存储级协调。
- 删除 Memory 不删除历史 Session 消息；当前只保证后续长期记忆不再提供该信息。
- qwen-flash 仍偶发漏记或误记：本轮 u2 漏掉南京新居（1 例仅旧值），u3 把助手建议写成关注点（1/67 行），u4 偏好重复（1/67 行）；回答模型本轮 25/25 通过。
- Career Agent 在未检索时仍会推荐真实公司名（如青岛啤酒、海信、虎扑），虽未声称岗位已开放，但属于提示词待优化项。
- 20 轮、5 位合成用户、单次运行、一位标注者；未做 100/300/1000 轮增长、多随机种子和真实用户流量实验。
- 未提前开展 Phase 03 的 RAG 工程化、数据中台上传/删除或评测中台完整框架。
