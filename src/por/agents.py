"""Native Manager and specialist Agents, with one durable specialist boundary."""

import asyncio
import json
from dataclasses import replace

from agents import Agent, FunctionTool, ModelSettings, RunConfig
from agents.exceptions import AgentsException
from agents.tool_context import ToolContext
from dbos import DBOS
from openai import AsyncOpenAI

from por import runs
from por.config import Settings
from por.context import ResearchCompactor
from por.data_platform.evidence import page
from por.harness import HOOKS, RUN_CONFIG, Invocation, bind_invocation
from por.models import THINKING_DISABLED, MeteredChatModel, ModelMeter
from por.plugins import public_mcp_tools
from por.tools import (
    read_evidence,
    read_research,
    search_knowledge_evidence,
    search_public_evidence,
    tavily_search,
)

MANAGER_INSTRUCTIONS = """你负责企业突发舆情研究。按用户给出的事件和时间窗确定派工范围。
分别委托 research_public_web 调查公开事件、research_knowledge_base 查找合成规程。
独立任务可以一并派发。遇到影响结论的证据缺口，可以再次委派同一专业 Agent，并说明需要补查的问题。
已有材料足够时直接综合。专业成果仅在预览不足以核对关键判断时按页回查。
输出中文综合结论，覆盖时间线、争议、立场、风险和行动建议。
关键事实使用准确的证据 ID，如 [WEB-01]。区分公开主张、媒体评价与研判。
KB 证据来自合成企业内部资料，只用于流程推演和建议。证据不足时明确记录缺口。
用户上传图片及其识别属于用户材料。引用可见字段时注明来源，并将需要独立核实的内容列为缺口。
"""


class SpecialistExecutionError(AgentsException):
    """A durable specialist failure with a serializable diagnostic."""


def build_manager(
    client: AsyncOpenAI, settings: Settings, meter: ModelMeter
) -> tuple[Agent[Invocation], RunConfig]:
    model_settings = ModelSettings(
        max_tokens=settings.agent_output_tokens,
        temperature=settings.temperature,
        preserve_raw_usage=True,
        extra_body=THINKING_DISABLED,
    )
    run_config = replace(
        RUN_CONFIG, call_model_input_filter=ResearchCompactor(client, settings, meter)
    )
    web_tools = [search_public_evidence, read_evidence]
    if settings.tavily_enabled:
        web_tools.append(tavily_search)
    web = Agent[Invocation](
        name="public_web",
        instructions=(
            "你负责网络检索。围绕当前派工选取相关公开材料，已启用的外部工具可用于补查。"
            "固定样本的相同查询会返回同一批材料。已有资料覆盖任务时直接归纳，标注证据 ID 和缺口。"
            "只有预览不足以核对关键事实时才按页回查，next_offset 为 null 表示已到该条原文末尾。"
            "区分当事方主张、媒体评价和监管进展。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "public_web"),
        model_settings=model_settings,
        tools=web_tools,
    )
    knowledge = Agent[Invocation](
        name="knowledge_base",
        instructions=(
            "你负责知识库检索。围绕当前派工查找相关合成企业规程。"
            "固定样本的相同查询会返回同一批材料。相关材料足以回答时直接归纳，按需回查缺失片段。"
            "把建议标为基于合成企业内部资料的推演，保留对应 [KB-xx] 引用并指出适用边界。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "knowledge_base"),
        model_settings=model_settings,
        tools=[search_knowledge_evidence, read_evidence],
    )
    manager = Agent[Invocation](
        name="manager",
        instructions=MANAGER_INSTRUCTIONS,
        model=MeteredChatModel(client, settings.model, meter, "manager"),
        model_settings=model_settings,
        tools=[
            _specialist(
                web,
                "research_public_web",
                "核对公开报道与监管发布。",
                settings,
                run_config,
            ),
            _specialist(
                knowledge,
                "research_knowledge_base",
                "查找合成规程与建议依据。",
                settings,
                run_config,
            ),
            read_evidence,
            read_research,
        ],
    )
    return manager, run_config


def _specialist(
    agent: Agent[Invocation],
    name: str,
    description: str,
    settings: Settings,
    run_config: RunConfig,
) -> FunctionTool:
    def native(candidate):
        return candidate.as_tool(
            tool_name=name,
            tool_description=description,
            max_turns=settings.specialist_max_turns,
            hooks=HOOKS,
            run_config=run_config,
            failure_error_function=None,
        )

    declaration = native(agent)

    async def invoke(context: ToolContext[Invocation], arguments: str) -> str:
        parent = context.context
        memory = parent.memory

        async def capture():
            await asyncio.to_thread(runs.check_active, memory.run_id)
            invocation = Invocation(memory, agent.name, context.tool_call_id)
            context.context = invocation
            try:
                async with bind_invocation(invocation):
                    if agent.name == "public_web" and settings.mcp_plugins:
                        async with public_mcp_tools(settings) as plugins:
                            configured = native(
                                agent.clone(tools=[*agent.tools, *plugins])
                            )
                            output = await configured.on_invoke_tool(context, arguments)
                    else:
                        output = await declaration.on_invoke_tool(context, arguments)
                    if not isinstance(output, str) or not output.strip():
                        raise ValueError(
                            "The specialist did not complete a research result."
                        )
                    return {
                        "call_id": context.tool_call_id,
                        "invocation": invocation.id,
                        "tool": name,
                    }
            except (runs.RunCancelled, runs.CallLimitReached, runs.TokenLimitReached):
                raise
            except AgentsException as exc:
                # An SDK error may carry the live Runner and its tool callbacks.
                raise SpecialistExecutionError(
                    f"{agent.name}: {type(exc).__name__}"
                ) from None
            finally:
                context.context = parent

        saved = await DBOS.run_step_async({"name": "por.specialist"}, capture)
        if saved["call_id"] != context.tool_call_id or saved["tool"] != name:
            raise ValueError(
                "The replayed specialist result differs from the SDK tool call."
            )
        row = await asyncio.to_thread(
            runs.agent_result, memory.run_id, saved["invocation"]
        )
        memory.specialists[row["id"]] = row["role"]
        parent.grant(row["evidence_ids"])
        limit = (
            settings.research_preview_chars
            if settings.l1_enabled
            else len(row["result"])
        )
        preview = page(row["result"], 0, limit)
        parent.show_page(row["id"], preview)
        return json.dumps(
            {
                "research_id": row["id"],
                "evidence_ids": row["evidence_ids"],
                **preview,
            },
            ensure_ascii=False,
        )

    return replace(declaration, on_invoke_tool=invoke, strict_json_schema=False)
