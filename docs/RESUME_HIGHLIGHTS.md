# GrowAgent V1.0 简历技术亮点（真实实验支撑）

> 所有数据来自 Phase 04 系统化评测与 Phase 02 冻结结果，均为合成数据、小样本单次运行，不能当作生产流量或普适准确率。完整报告见 [PHASE_04_EVALUATION.md](PHASE_04_EVALUATION.md)，原始结果见 [experiments/evaluation/results](../experiments/evaluation/results/REPORT.md)。原始记录的 `git_commit` 为运行时基线 `88a8ccd`（评测代码当时未提交）；评测代码归档于 PR #13 提交 `d0b4ef7`（最终合并提交见 PR #13），本轮验收仅修正报告口径与统计展示，不改写原始记录。后续优化清单见 [V1_1_OPTIMIZATION_LIST.md](V1_1_OPTIMIZATION_LIST.md)。

## 1. 多 Agent 路由与协作：轻量 Router + Manager 双专业委派

- **解决的问题**：简单学习/职业任务若全部经过 Manager，会引入不必要的调度与模型调用；复合任务又需要 Manager 并行调用两个专业 Agent。
- **实现机制**：`qwen-flash` Router 输出结构化 route（`learning`/`career`/`manager`，无工具、temperature=0、失败回退 manager）；Manager 通过 OpenAI Agents SDK 原生 `Agent.as_tool()` 并行委派 `ask_learning`/`ask_career`，每个专业每 Run 最多委派一次；保留 Handoff（专业间转交 Manager、Handoff 后禁止回传）。
- **对照基线**：A = Manager 入口 + Agent-as-Tool；B = Manager 入口 + Handoff；C = Router 直接进入专业 Agent（生产链路）；综合任务只验证生产 `Router → Manager → 双专业委派`，不与单专业混算。
- **样本规模**：20 道冻结任务（6 学习、6 职业、4 综合、4 历史上下文/闲聊/模糊）+ 4 次代表性重复运行。
- **量化结果**：Router 在 16 道单专业/上下文任务上**意图分类**准确率 16/16（100%），综合题 Router 进入 manager 4/4；C 单专业**业务模型调用**均值 2.00 vs A 3.42（**-41.5%**）、B 2.42（**-17.4%**）——**41.5% 仅指业务模型调用次数，不含 Router/Memory 辅助调用**；含全部模型调用（业务+Router+Memory）C 为 4.00 次/任务，A 4.42（仅 -9.5%），B 3.42（C 反高 +17.0%）。上下文任务集 Token 16,899 vs A 25,773（**-34.4%**）、成本 ¥0.0116 vs ¥0.0201（**-42.4%**）；Router 自身额外成本 20 Run 合计 3,722 Token（约 1.4%）。总 Token/成本 C 相对 A 仅 -1.8%/-3.8%（B 的 Token 更低，C 高于 B +15.2%/+14.0%），延迟无显著优势，需如实说明。综合任务 Router 意图分类 4/4 正确进入 manager，但 Manager 实际双专业委派遵循率仅 1/4——两者为不同指标，不能混同。
- **产物位置**：`experiments/evaluation/results/routing/{A,B,C}/`、`routing/repeat_C_run{1,2}/`、[PHASE_04_EVALUATION.md](PHASE_04_EVALUATION.md) §2.2。
- **面试限制说明**：A/B 使用实验适配层强制首轮委派，非生产默认；小样本且模型随机性明显（M1 重复三次 route_ok=True/False/True、Token 4.9k–43.6k）；不宣称统计显著或线上吞吐。

## 2. 个性化 Memory 与上下文工程

- **解决的问题**：长期用户背景既要跨 Session 可复用，又要控制 Token 成本、避免旧值残留；长对话历史与长工具结果会快速推高上下文开销。
- **实现机制**：文件式 Memory（`memory/profile.md` + `progress.md`）由 `qwen-flash` 每轮回答提交后维护，代码校验/去重/原子替换，业务 Agent 只读；上下文压缩采用生产 `compress()` 增量滚动摘要（旧摘要 + 新增早期轮次），会话只注入摘要与最近 4 个完整轮次；L1 将完整工具结果写入 PostgreSQL 证据表，模型默认看 360 字符预览，需要时通过 `read_evidence` 分页回查。
- **对照基线**：Memory 复用 Phase 02 冻结 5 用户×20 轮双 Session 对照（A1 Mem0 智能提取 / E Mem0 原文存储 / F 文件式）；上下文历史 A 全量 / B 仅最近 4 完整轮次 / C 滚动摘要 + 4 轮；L1 D 完整结果内联 / E 外部化 + 预览 + 回查。
- **样本规模**：Memory 5 用户×20 轮（不重跑）；历史压缩 4 组 16 轮冻结会话 ×5 题 = 20 题/策略（60 Run，滚动摘要 16 次真实触发）；L1 4 道长文档任务 ×2 策略 = 8 Run。
- **量化结果**：
  - Memory F：写入精确率 **98.5%**（A1 71.1%、E 95.0%），下游问答 **25/25**（A1 12/25、E 18/25）；20 个变更题中仅旧值 1 例、新旧值并存 2 例（共 3/20 涉及旧值，其余 17/20=85% 完全正确）；原始覆盖 Recall 77.8%（主动删除旧事实），有效覆盖 69/80=86.25%（有效 F1 91.97%），不能把“仅旧值 1 例”说成全部旧值残留仅 1 例；累计 Token **147,887** vs A1 864,702（**-82.9%**）、成本 ¥0.0634 vs ¥0.2100（-69.8%）；相对 E Token/成本为 31.0×/12.7×（E 更低但质量不足）。
  - 历史压缩：全量输入均值 4,238 Token/题、保留率 92.9%、QA 80%、总 Token 87,181；滚动摘要输入均值 2,895（**-31.7%**）、保留率 89.3%、QA 70%，但摘要额外 21,417 Token，**含摘要总 Token 仅 -4.2%（83,478）**，成本因摘要用 flash 下降 20.4%（¥0.0579 vs ¥0.0726）；仅滑窗总 Token -35.5%，但保留率 64.3%、QA 45%。
  - L1：E 组 4/4 触发回查（平均 2.25 次额外调用），但完整原文重新进入上下文，总 Token 55,519 → 105,470（**+90%**）、准确率 100% → 75%；说明 L1 需要更懒的回查策略，不能只看预览长度宣称降本。
- **产物位置**：`experiments/evaluation/results/{memory,context}/`、`experiments/memory/results/file-4654116489/`、[PHASE_04_EVALUATION.md](PHASE_04_EVALUATION.md) §2.1、§2.3。
- **面试限制说明**：单标注者/合成数据；滚动摘要在 16 轮短会话上净 Token 收益有限，生产 12,000 字符阈值避免短会话触发；L1 结果依赖模型回查行为；不能将小样本单次差异包装为统计显著。

## 3. 个人资料 RAG 与来源回查

- **解决的问题**：让用户上传的课程/简历/项目资料可被检索、回答能给出真实文档名/页码/章节，并隔离不同用户资料。
- **实现机制**：Docling + RapidOCR 解析、HybridChunker 分块、BGE-M3 稠密向量、Milvus 原生 BM25 + HNSW、RRF 融合、可选 BGE-reranker-v2-m3；PostgreSQL 保存权威状态与 Chunk，Milvus 为可重建索引；服务端按认证 `user_id` 构造过滤表达式，`search_knowledge` 与 `read_document` 返回真实 locator 并写入当前 Run 证据；支持 L1 预览与证据分页回查。
- **对照基线**：A Dense / B BM25 / C Dense+BM25+RRF / D Hybrid+Reranker；同一 40 篇资料/89 Chunk 索引，不重复解析入库；17 道 Phase 03 历史题与 43 道新增题分别统计。
- **样本规模**：40 份合成资料（3 用户，含相似干扰、版本更新、PDF 页码、OCR、DOCX/PPTX/PNG），60 道冻结题（49 可答、11 无答案/隔离/错误前提）。
- **量化结果**（60 题中 **49 道可答题**为 Hit/Recall/MRR/证据指标分母；11 道无答案/错误前提/跨用户隔离题单独统计；页码命中分母 6 题）：49 可答题 Hit@5=1.0、页码命中 1.0、跨用户泄漏 0；MRR@5 A 0.9286 / B 0.9592 / C 0.9490 / D **0.9898**；证据 Recall@5 0.9592 / **1.0000** / 0.9796 / 0.9898；全部证据命中@5 0.9184 / **1.0000** / 0.9592 / 0.9796。新增 43 题（36 可答）：A 0.9444 → C 0.9583 → D 0.9861，B 0.9722；多证据题是 Dense/Hybrid 主要短板（6 题全部证据命中 Dense 1/6、Hybrid 4/6、BM25 6/6、Rerank 5/6）。延迟 P50：BM25 15.8ms、Dense 297ms、Hybrid 519ms、Rerank 4,624ms（CPU，另需加载 69.7s）。无答案/隔离 11/11 仍返回近邻 Chunk，需要回答层拒答。
- **产物位置**：`experiments/evaluation/results/rag/{A,B,C,D}/`、`experiments/evaluation/datasets/rag_v2/`、[PHASE_04_EVALUATION.md](PHASE_04_EVALUATION.md) §2.4。
- **面试限制说明**：40 篇/60 题（49 可答）合成语料，BM25 在该精确术语/数字/版本号主导的数据集上强于 Dense，Hybrid 未超过 BM25；Reranker 在 MRR@5/Hit@1 排序指标上最高，但证据 Recall@5 与全部证据命中@5 不及 BM25（0.9898/0.9796 vs 1.0/1.0），且 CPU 延迟高，生产默认保持关闭；不通过筛题或放宽金标准美化结果。

## 4. 自动成长 Wiki 与系统化评测中台

- **解决的问题**：跨会话沉淀学习总结、技术决策、面试复盘，避免重复解释，同时保证用户可控、来源真实、指标不造假。
- **实现机制**：业务 Agent 在正常任务中自主 `search_files`/`write_file`/`edit_file` 维护 `wiki/**/*.md`；程序维护 Front Matter 时间、`sources`（只信任真实 `session_id`/`run_id`）、`index.md` 与指标来源校验；委派子 Agent 移除并拒绝写工具；用户可关闭自动沉淀/明确禁止保存；关闭时显式保存仍可执行。评测中台提供统一 CLI、7 个冻结数据集指纹、统一 `records.jsonl` 记录（真实 Usage 拆分 business/router/summary/memory/cached_tokens、业务响应与含 Memory 全耗时、工具事件、失败原因）与自动汇总报告。
- **对照基线**：A 关闭自动沉淀无预置 Wiki / B 开启自动沉淀跨会话复用；另用相同冻结 Memory 快照隔离 Wiki 独立贡献（A_frozen/B_frozen）；回答可信度 8 题×before/after 提示词修复回归。
- **样本规模**：12 组多阶段任务（8 应沉淀含 2 更正、4 不应沉淀）×2 组、冻结 Memory 子集 3 组×2 组×2 阶段；52 次 Wiki 真实 Run；可信度 16 Run；复用 Phase 03 14 Run 做成本诊断。
- **量化结果**：B 自动沉淀成功率 7/8=87.5%，误写入 0/4，关键事实准确率 96.9%、信息覆盖率 95.7%，更正同页更新 2/2、旧值残留 0、重复页面 0，虚构事实进入 Wiki 0%；跨会话复用 B 6/6 vs A 5/6（完整链路），冻结 Memory 子集 B 3/3 vs A 1/3（Wiki 独立贡献）。成本方面 B 全链路 Token 320,928 vs A 138,583（+131.6%）、成本 ¥0.2633 vs ¥0.1049（+151%），**Wiki 不是整体降本项**（Phase 04 新增实验估算约 ¥1.46，Phase 03 复用成本 ¥0.2447 不计入本轮新增）。可信度：原始确定性评分 before/after 均 7/8（87.5%，仅查引用/关键点/禁用短语），**人工核查事实忠实 before 6/8（75%，T04、T05 失败）、after 5/8（62.5%，T04、T05、T08 失败）**；T05 引用文档名/章节正确，但回答层虚构资料外“100–500ms”，不能称事实忠实；T06 的“2 分钟/100%”为通用建议不计事实断言；T04 错误前提未纠正（未检索/未拒绝）；Wiki 指标校验阻止虚构指标进入页面；T07 通过；T08 before 校验重试成功/页面干净，after 回答虚构 500ms 且未写页；提示词修复无效已回滚。
- **产物位置**：`experiments/evaluation/`、`experiments/evaluation/results/{wiki,trust,cost}/`、`docs/PHASE_04_EVALUATION.md`。
- **面试限制说明**：12 组任务、单次运行、合成数据；W01 沉淀丢失明确约束（1/8）；旧值残留按“当前方案断言”判定，更正上下文引用不计；提示词修复未解决回答层幻觉，需要后续确定性校验；不宣称线上吞吐或生产用户规模。

