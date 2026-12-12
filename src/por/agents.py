"""Native Manager and specialist Agents, with one durable specialist boundary."""

import asyncio
import json
from dataclasses import replace

from agents import Agent, FunctionTool, ModelSettings
from agents.exceptions import AgentsException
from agents.tool_context import ToolContext
from dbos import DBOS
from openai import AsyncOpenAI

from por import runs
from por.config import Settings
from por.data_platform.evidence import page
from por.harness import HOOKS, Invocation, bind_invocation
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
独立取证任务可以一并派发。完成两类派工后综合，按需用 read_research 回查专业成果。
输出中文综合结论，覆盖时间线、争议、立场、风险和行动建议。
关键事实使用准确的证据 ID，如 [WEB-01]。区分公开主张、媒体评价与研判。
KB 证据来自合成企业内部资料，只用于流程推演和建议。证据不足时明确记录缺口。
"""


class SpecialistExecutionError(AgentsException):
    """A durable specialist failure with a serializable diagnostic."""


def build_manager(
    client: AsyncOpenAI, settings: Settings, meter: ModelMeter
) -> Agent[Invocation]:
    model_settings = ModelSettings(
        max_tokens=settings.agent_output_tokens,
        temperature=settings.temperature,
        preserve_raw_usage=True,
        extra_body=THINKING_DISABLED,
    )
    web_tools = [search_public_evidence, read_evidence]
    if settings.tavily_enabled:
        web_tools.append(tavily_search)
    web = Agent[Invocation](
        name="public_web",
        instructions=(
            "你负责网络检索。先以 topic=all 调用一次 search_public_evidence 获取固定公开来源。"
            "已启用的外部工具可用于相关缺口。按返回的 ID 核对事实，区分当事方主张、媒体评价和监管进展。"
            "按需回查原文，取证结束后归纳并标注证据 ID 和缺口。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "public_web"),
        model_settings=model_settings,
        tools=web_tools,
    )
    knowledge = Agent[Invocation](
        name="knowledge_base",
        instructions=(
            "你负责知识库检索。先以 topic=all 调用一次 search_knowledge_evidence 获取合成企业规程。"
            "把建议标为基于合成企业内部资料的推演，保留对应 [KB-xx] 引用并指出适用边界。"
        ),
        model=MeteredChatModel(client, settings.model, meter, "knowledge_base"),
        model_settings=model_settings,
        tools=[search_knowledge_evidence, read_evidence],
    )
    return Agent[Invocation](
        name="manager",
        instructions=MANAGER_INSTRUCTIONS,
        model=MeteredChatModel(client, settings.model, meter, "manager"),
        model_settings=model_settings,
        tools=[
            _specialist(
                web, "research_public_web", "核对公开报道与监管发布。", settings
            ),
            _specialist(
                knowledge,
                "research_knowledge_base",
                "查找合成规程与建议依据。",
                settings,
            ),
            read_evidence,
            read_research,
        ],
    )


def _specialist(
    agent: Agent[Invocation], name: str, description: str, settings: Settings
) -> FunctionTool:
    def native(candidate):
        return candidate.as_tool(
            tool_name=name,
            tool_description=description,
            max_turns=settings.specialist_max_turns,
            is_enabled=lambda context, _: (
                agent.name not in context.context.memory.specialists.values()
            ),
            hooks=HOOKS,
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
        if len(row["result"]) <= limit:
            parent.inline_research.add(row["id"])
        return json.dumps(
            {
                "research_id": row["id"],
                "evidence_ids": row["evidence_ids"],
                **page(row["result"], 0, limit),
            },
            ensure_ascii=False,
        )

    return replace(declaration, on_invoke_tool=invoke, strict_json_schema=False)
