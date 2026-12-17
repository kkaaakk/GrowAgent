# 学习助手 Agent 项目设计

## 协作方式

采用 OpenAI Agents SDK 的 Handoff 与 Agent-as-Tool 协作。Manager 负责综合任务分解，Learning 与
Career 分别处理专业子任务。

## 工具与证据

工具完整结果写入 PostgreSQL，模型只看到预览，需要时通过 read_evidence 分页回查。

## 成本控制

Run 级共享预算限制模型调用、工具调用和搜索调用次数。

## 待验证事项

长上下文压缩阈值仍需要在真实对话中校准。
