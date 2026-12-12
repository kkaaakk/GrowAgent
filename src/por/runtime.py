"""Planning, native Manager execution and the plain report model call."""

import asyncio
import json

from dbos_openai_agents import DBOSRunner

from por import runs
from por.agents import build_manager
from por.brief import PlanDecision
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import CaseId, load_case
from por.harness import HOOKS, RUN_CONFIG, Invocation, RunMemory, bind_invocation
from por.models import THINKING_DISABLED, ModelMeter, model_client
from por.report import generate_report

PLAN_INSTRUCTIONS = """你负责规划企业舆情研究。以事件、时间窗、指定样本和用户关注点为边界。
返回一个 JSON 对象，字段为 action、questions、brief_md。
能开展研究时用 action=ready、questions=[]，brief_md 写明目标、冻结样本范围、两类取证任务和交付要求。
取证范围以提供的样本为准。交付要求包含公开事实引用以及有引用的合成企业资料推演。
仅在关键歧义会改变研究范围或所需证据时使用 action=ask_user，questions 为包含 id、text 的对象数组，brief_md 为空字符串。
整合已有澄清信息。澄清关闭或跳过时，使用现有材料生成 Brief 并标出待核实处。
"""


async def plan(
    run_id: str, question: str, settings: Settings, replies: list[dict], may_ask: bool
) -> dict:
    meter = ModelMeter(run_id, settings.settled_token_limit)
    async with model_client(settings) as client:
        try:
            response = await meter.call(
                "plan",
                lambda: client.chat.completions.create(
                    model=settings.model,
                    messages=[
                        {"role": "system", "content": PLAN_INSTRUCTIONS},
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "question": question,
                                    "may_ask": may_ask,
                                    "replies": replies,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    response_format={"type": "json_object"},
                    max_tokens=settings.plan_output_tokens,
                    temperature=settings.temperature,
                    extra_body=THINKING_DISABLED,
                ),
            )
        finally:
            await meter.drain()
    if not response.choices or response.choices[0].finish_reason != "stop":
        raise ValueError("The planner did not finish a decision.")
    decision = PlanDecision.model_validate_json(
        response.choices[0].message.content or ""
    )
    if decision.action == "ask_user" and not may_ask:
        raise ValueError("The planner asked after clarification closed.")
    return decision.model_dump(mode="json")


async def research(
    run_id: str,
    case_id: CaseId,
    case_version: str,
    question: str,
    brief: dict,
    settings: Settings,
) -> dict:
    case = load_case(case_id)
    if case.version != case_version:
        raise ValueError("The frozen case version is unavailable in this worker.")
    memory = RunMemory(run_id, settings, case)
    invocation = Invocation(memory, "manager", "manager")
    meter = ModelMeter(run_id, settings.settled_token_limit)
    async with model_client(settings) as client:
        try:
            async with bind_invocation(invocation):
                result = await DBOSRunner.run(
                    build_manager(client, settings, meter),
                    f"{question}\n\n已批准的 Research Brief\n{brief['markdown']}",
                    context=invocation,
                    hooks=HOOKS,
                    run_config=RUN_CONFIG,
                    max_turns=settings.manager_max_turns,
                )
        finally:
            await meter.drain()
    if (
        result.interruptions
        or not isinstance(result.final_output, str)
        or not result.final_output.strip()
    ):
        raise ValueError("The Manager did not complete a research conclusion.")
    refs = sorted(invocation.evidence_ids)
    records = await asyncio.to_thread(memory.records, refs)
    if not {"public_web", "synthetic_internal"} <= {record.kind for record in records}:
        raise ValueError("Research requires evidence from both source-specific Agents.")
    return {
        "conclusion": result.final_output.strip(),
        "evidence_ids": refs,
        "specialist_ids": sorted(
            memory.specialists, key=lambda ref: memory.specialists[ref]
        ),
    }


async def report(
    run_id: str, question: str, brief: dict, research_result: dict, settings: Settings
) -> dict:
    def load_evidence():
        with runs.engine().connect() as db:
            return evidence.read_records(db, run_id, research_result["evidence_ids"])

    records = await asyncio.to_thread(load_evidence)
    specialists = []
    for ref in research_result["specialist_ids"]:
        result = await asyncio.to_thread(runs.agent_result, run_id, ref)
        specialists.append({"role": result["role"], "result": result["result"]})
    meter = ModelMeter(run_id, settings.settled_token_limit)
    async with model_client(settings) as client:
        try:
            artifact = await generate_report(
                client,
                settings,
                f"{question}\n\n已批准的 Research Brief\n{brief['markdown']}",
                research_result["conclusion"],
                records,
                specialists,
                meter,
            )
        finally:
            await meter.drain()
    return artifact.model_dump(mode="json")
