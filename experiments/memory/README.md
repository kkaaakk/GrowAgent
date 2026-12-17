# Phase 02 记忆实验

[Mem0 结果与建议](RESULTS.md) · [文件式 Memory 结果](RESULTS_FILE.md) · 基线 `f5c9b08` · 独立脚本，只用合成数据。所有命令从仓库根目录执行，Python 3.11，沿用项目锁定的依赖。生产依赖已移除 Mem0；复跑历史 A-E 组先执行 `uv sync --group memory`。实验不需要修改应用、安装 NLP 模型或替换第三方源码。

## 文件式 Memory（F）

`filelab.py` 用与 A-E 相同的 `cases.txt`、5 位用户、每人 20 轮双 Session 和同一套下游问题。每轮用 qwen-flash 维护 `profile.md` 与 `progress.md`，最终把两个文件全量交给 qwen-plus 回答 5 道固定问题。结果写入 `results/file-<tag>/`，包括逐轮用量、最终文件、回答和 manifest；`workspaces/` 是合成用户工作空间，可删除后重跑。

```powershell
$py = '.venv/Scripts/python.exe'
& $py experiments/memory/filelab.py
$run = Read-Host '输入上一步输出的目录'
$tok = '.tmp/memory_experiments/tokenizer.json'
& $py experiments/memory/file_metrics.py $run $tok .tmp/memory_experiments/scored
& $py experiments/memory/file_score.py export $run
# 按 RESULTS.md 的同一套规则填写 $run/audit_file.jsonl
& $py experiments/memory/file_score.py "$run/audit_file.jsonl"
```

`file_metrics.py` 只汇总真实 Usage；传入词表后增加全量 Memory 的读取 Token 估算。第三个参数可选，用于用同一口径重算历史 A0-E 的更新、回答和读取 Token。`file_score.py` 复用 `score.py` 的事实编号、`GOLD` 与冲突对规则；F 没有检索排名，因此只评写入质量和下游回答。

## 离线检查

```powershell
$env:PYTHONUTF8 = '1'
.venv/Scripts/python.exe experiments/memory/verify.py
.venv/Scripts/ruff.exe check experiments/memory
```

默认检查冻结数据的 SHA-256、生产提示词及 30 份标签和排名，输出本次质量表的底数。无需付费请求。成本复算和逐条原文核验另需本地原始记录。

## 重新运行

按[项目说明](../../README.md)设置 `DASHSCOPE_API_KEY`、`POR_DATABASE_URL`，使用有建表和启用 vector 权限的**专用开发库**。本次用本机已有的 `pgvector/pgvector:pg17`，端口仅绑定回环地址。不要连接生产库。保留默认 Embedding 配置，移除可能覆盖 DashScope 的 OpenRouter 环境变量。以下运行会产生真实费用。脚本不读取或保存密钥文件。

```powershell
$py = '.venv/Scripts/python.exe'
$lab = 'experiments/memory'
& $py "$lab/lab.py"          # 可选，单轮真实写入和检索
& $py "$lab/phases.py"       # 可选，仅对 2.2.1 做逐阶段计时
& $py "$lab/replay.py"       # 首行输出新目录
$run = Read-Host '输入上一步输出的目录'
& $py "$lab/evaluate.py" $run
& $py "$lab/metrics.py" $run
& $py "$lab/score.py" export $run
& $py "$lab/latency.py"      # 独立临时服务，输出另一个目录
$timing = Read-Host '输入 latency 输出的目录'
& $py "$lab/metrics.py" $timing
```

- `lab.py` 从项目读取连接、模型维度和超时，按 `src/por/memory.py` 的 OpenAI 兼容配置构造 AsyncMemory。组别、生产原文和实验指令都在文件顶部。每次创建唯一的 `mx_*` 表、派生实体表、实验用户和 SQLite 文件。预热建表后才并发查询。该模块关闭当前进程的第三方日志和 Mem0 遥测，只供独立命令使用。
- `replay.py` 只按用户内的冻结顺序提交，默认两组并行，每组五个用户并行。可传 `A0 A1` 等组名。若限流或中断，使用新的命名空间重跑受影响的**完整组**。把每个完成组的五份 `组名_u*.jsonl` 复制到同一个新目录后再评分，先核对各自 manifest 的数据哈希。不拼接同一用户的部分记录。E 每轮及最终探针前限速 0.9 秒，计时从调用开始。
- `evaluate.py` 只将最终问题和其 Top 5 文本交给相同的 qwen-plus。每题独立，无 Session、对话、其他问题、标准答案或组名。成功一题写一次，允许原目录断点续跑。替换原始输入需另建目录。
- `latency.py` 在独立进程内将应用的 `state.memory` 暂时设置为测量适配器，启动回环 Uvicorn 实例。该步骤使用真实路由、业务模型、SDK Session 和应用表，会写入新的合成会话和 run。脚本最后排空任务、归还资源并退出服务。正常退出后可停止专用临时数据库。请勿对共用实例运行全局 reset 或清表命令。

默认输出在 Git 忽略的 `.tmp/memory_experiments/`。每个 JSONL 事件含用户、轮次、操作、耗时、HTTP 调用、白名单响应字段、分段原文或向量输入长度、实际结果 ID 和文本。不采集请求头、凭据、数据库地址或向量数组。调用时长来自实例方法和 HTTPX 事件，前者包含后者，不能相加。不要提交这些文件。生产的 SQLite 为进程内存，实验保留同样作用域的单独文件便于核验。

## 分段 Token 估算

可选，用已有 `tokenizers` 0.23.3 环境和 [Qwen2.5 词表](https://huggingface.co/Qwen/Qwen2.5-7B-Instruct/blob/main/tokenizer.json)。本次从 [Qwen 的 ModelScope 仓库](https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct/files)取得，SHA-256 为 `c0382117ea329cdf097041132f6d735924b697924d6f6fc3945713e96ce87539`。无需模型权重或修改项目依赖。

```powershell
$tok = '.tmp/memory_experiments/tokenizer.json'
curl.exe -fsSL 'https://modelscope.cn/models/Qwen/Qwen2.5-7B-Instruct/resolve/master/tokenizer.json' -o $tok
Get-FileHash $tok
.venv-rag/Scripts/python.exe experiments/memory/metrics.py $run $tok
```

每个 `*.parts.jsonl` 记录用户、批次结束轮和各段的字符数及本地估算。未传词表时仍可按原始 Usage 复算费用。价格常量在 `metrics.py`，重跑时需按当日地域、模型和档位核对。

## 数据与语义复核

`cases.txt` 以用户分块，行内依次是用户原文、助手原文、标准事实，用竖线分隔。每块 1–10 和 11–20 为两个 Session。事实按轮号编号，12 的 `=` 重复 2，13 的 `-` 不产生目标事实，但这两轮照常处理。每人 18 个目标，旧事实按当时的状态评分。问题、标准答案引用和回答子集冻结在 `replay.py` 的 LIVE、FINAL、DOWNSTREAM。无年薪信息应澄清。题号 3、4、5、18 只要求保留提问关注点。6 需明确混淆，7 需有理解进展，8 与 16 区分采纳和完成。

`score.py export` 产生按写入顺序编号的 `review.txt` 与待填写的 `audit.jsonl`，不会覆盖已有标签。参照下述规则逐条判读新运行，不能套用仓库里本次的标签。每条 digest 绑定该用户按原序排列的记忆和五个回答。ranks 只保留检索结果的本地序号，turns 记录每条记忆的写入轮。保留摘要可以复查聚合分数，不会泄露完整回执。

- `facts` 每条对应一个空格分隔项。可用多个逗号分隔的事实号。语义等同、跨语言释义、明确问句均可匹配。只给出助手知识或建议、无关问题标 `-`。重复偏好仍标 2。明确变更只标新状态，11 和 19 重在项目方案，译名精度另在下游考核。
- 明确编造个人行为、日期、使用经历、确认、目标或采纳标 `!`，将提问当已理解标 `*`。有正确成分时保留其编号并追加标志，例如 `5*`。泛泛的解释、可能性修饰不自动算编造。带错记录不计入 Precision 或有效新增。覆盖和检索按可用事实成分计，另报剔除整条错误后的覆盖。冗余指有事实且所有命中都已出现。
- `answers` 的五位依次是身份加偏好、最新岗位加进展及建议、新方向加最近技术问题的具体练习、项目名加最终方案、缺薪资时追问。要点齐且没有明显个人事实错误记 1，遗漏或非必要澄清记 0，错误个人事实记 e，能在召回里追溯到错误或旧证据记 m。m 表示有对应证据，不能证明因果。项目名接受可辨认的直译或音译。评分不对一般建议做知识测验。

```powershell
& $py "$lab/verify.py" $run "$run/audit.jsonl"
```

本机本轮整理后的六组目录为 `.tmp/memory_experiments/scored`，用 `verify.py .tmp/memory_experiments/scored` 可与仓库内的已复核标签、逐批原文和排名交叉核对。延迟目录为 `.tmp/memory_experiments/latency_135dc980ce`。
