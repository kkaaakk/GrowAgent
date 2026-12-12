"""The Manager and the two source-specific research Agents."""

import asyncio
from dataclasses import replace

from agents import Agent, FunctionTool, ModelSettings, RunConfig
from agents.tool_context import ToolContext
from dbos import DBOS
from openai import AsyncOpenAI

from por import runs
from por.config import Settings
from por.data_platform.evidence import EvidenceStore, SourceKind
from por.models import THINKING_DISABLED, MeteredChatModel, ModelMeter
from por.tools import (
    needs_knowledge_evidence,
    needs_public_evidence,
    search_knowledge_evidence,
    search_public_evidence,
)

RUN_CONFIG = RunConfig(tracing_disabled=True, trace_include_sensitive_data=False)

MANAGER_INSTRUCTIONS = """你负责企业突发舆情研究。按用户给出的事件和时间窗确定派工范围。
分别委托 research_public_web 调查公开事件、research_knowledge_base 查找合成规程。
给各专业 Agent 清晰的任务，独立的取证任务可以一并派发。固定快照各取证一次，双方返回后直接综合。
输出供报告撰写用的中文综合结论，覆盖时间线、争议、立场、风险和行动建议。
关键事实使用工具返回的证据 ID，例如 [WEB-01]。区分公开主张、媒体评价与研判。
KB 证据来自合成企业内部资料，只用于流程推演和建议。证据不足时明确记录缺口。
"""


def build_manager(
    client: AsyncOpenAI, settings: Settings, meter: ModelMeter
) -> Agent[EvidenceStore]:
    model_settings = ModelSettings(
        max_tokens=settings.agent_output_tokens,
        temperature=settings.temperature,
        preserve_raw_usage=True,
        extra_body=THINKING_DISABLED,
    )
    web = Agent[EvidenceStore](
        name="public_web",
        instructions=(
            "你负责网络检索。以 topic=all 调用一次 search_public_evidence 获取固定公开来源材料。"
            "收到工具结果后直接归纳。区分争议双方说法、媒体评价与监管表态，"
            "只使用取回的事件事实和原始陈述，逐项标注证据 ID 与证据缺口。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "public_web"),
        model_settings=model_settings,
        tools=[search_public_evidence],
    )
    knowledge = Agent[EvidenceStore](
        name="knowledge_base",
        instructions=(
            "你负责知识库检索。以 topic=all 调用一次 search_knowledge_evidence 查找合成企业规程。"
            "收到工具结果后归纳。把建议标为基于合成企业内部资料的推演，"
            "保留对应 [KB-xx] 引用并指出适用边界。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "knowledge_base"),
        model_settings=model_settings,
        tools=[search_knowledge_evidence],
    )

    public_tool = web.as_tool(
        tool_name="research_public_web",
        tool_description="从回放的公开报道与监管发布核对事实、时间线和公开立场。",
        is_enabled=needs_public_evidence,
        max_turns=settings.specialist_max_turns,
        hooks=meter,
        failure_error_function=None,
    )
    knowledge_tool = knowledge.as_tool(
        tool_name="research_knowledge_base",
        tool_description="检索合成企业内部规程，提供沟通与风险处置的推演依据。",
        is_enabled=needs_knowledge_evidence,
        max_turns=settings.specialist_max_turns,
        hooks=meter,
        failure_error_function=None,
    )
    # Use function declarations shared by the two standard Chat endpoints.
    return Agent[EvidenceStore](
        name="manager",
        instructions=MANAGER_INSTRUCTIONS,
        model=MeteredChatModel(client, settings.model, meter, "manager"),
        model_settings=model_settings,
        tools=[
            _durable_specialist(public_tool, "public_web", meter.run_id),
            _durable_specialist(knowledge_tool, "synthetic_internal", meter.run_id),
        ],
    )


def _durable_specialist(
    tool: FunctionTool, kind: SourceKind, run_id: str
) -> FunctionTool:
    """Checkpoint one native Agent Tool call and restore its evidence on replay."""

    async def invoke(context: ToolContext[EvidenceStore], arguments: str):
        store = context.context

        async def capture():
            await asyncio.to_thread(runs.check_active, run_id)
            output = await tool.on_invoke_tool(context, arguments)
            return {
                "call_id": context.tool_call_id,
                "name": tool.name,
                "output": output,
                "evidence_ids": [
                    record.id for record in store.snapshot() if record.kind == kind
                ],
            }

        saved = await DBOS.run_step_async({"name": "por.specialist"}, capture)
        if saved["call_id"] != context.tool_call_id or saved["name"] != tool.name:
            raise ValueError(
                "The replayed specialist result differs from the SDK tool call."
            )
        source = {item.id: item for item in store.case.evidence if item.kind == kind}
        for ref in saved["evidence_ids"]:
            if ref not in source:
                raise ValueError(
                    "The replayed reference is absent from the frozen source."
                )
            store.remember(source[ref])
        return saved["output"]

    return replace(tool, on_invoke_tool=invoke, strict_json_schema=False)
