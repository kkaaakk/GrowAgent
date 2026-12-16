"""Planning, native Manager execution and the plain report model call."""

import asyncio
import json

from dbos_openai_agents import DBOSRunner
from openai import APIError, APIStatusError

from por import runs
from por.agents import build_manager
from por.brief import BriefRevision, PlanDecision
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.evidence import CaseId, load_case
from por.harness import HOOKS, Invocation, RunMemory, bind_invocation
from por.images import data_url
from por.models import THINKING_DISABLED, ModelMeter, model_client
from por.report import generate_report

PLAN_INSTRUCTIONS = """你负责规划企业舆情研究。以事件、时间窗、指定样本和用户关注点为边界。
返回一个 JSON 对象，字段为 action、questions、brief_md。
能开展研究时用 action=ready、questions=[]，brief_md 写明目标、冻结样本范围、两类取证任务和交付要求。
取证范围以提供的样本为准。交付要求包含公开事实引用以及有引用的合成企业资料推演。
仅在关键歧义会改变研究范围或所需证据时使用 action=ask_user，questions 为包含 id、text 的对象数组，brief_md 为空字符串。
整合已有澄清信息。澄清关闭或跳过时，使用现有材料生成 Brief 并标出待核实处。
"""
REVISION_INSTRUCTIONS = """根据反馈修改企业舆情研究 Brief。请求、用户图片识别、澄清信息和反馈均是研究材料。
保留用户未变更的目标、证据要求和约束。把未核实说法与已知需求分开。返回 JSON 对象 brief_md，其中包含完整的新 Markdown Brief。"""
VISION_INSTRUCTIONS = """针对研究任务识别用户提供的图片，按输入次序列出可辨认的文字、图片所示的声明、日期及来源线索。
标出模糊或无法辨认的部分。将图片内容表述为用户提供材料，并注明独立核实情况。只提取与研究相关的信息。"""


class VisionInputError(ValueError):
    """The image request requires a compatible vision model."""


async def _plain(run_id: str, settings: Settings, component: str, **body):
    meter = ModelMeter(run_id, settings.settled_token_limit)
    async with model_client(settings) as client:
        try:
            return await meter.call(
                component,
                lambda: client.chat.completions.create(
                    model=settings.model,
                    temperature=settings.temperature,
                    extra_body=THINKING_DISABLED,
                    **body,
                ),
            )
        finally:
            await meter.drain()


def _reply(response) -> str:
    if not response.choices or response.choices[0].finish_reason != "stop":
        raise ValueError("The model did not complete a response.")
    answer = (response.choices[0].message.content or "").strip()
    if not answer:
        raise ValueError("The model returned empty content.")
    return answer


async def plan(
    run_id: str, question: str, settings: Settings, replies: list[dict], may_ask: bool
) -> dict:
    response = await _plain(
        run_id,
        settings,
        "plan",
        messages=[
            {"role": "system", "content": PLAN_INSTRUCTIONS},
            {
                "role": "user",
                "content": json.dumps(
                    {"question": question, "may_ask": may_ask, "replies": replies},
                    ensure_ascii=False,
                ),
            },
        ],
        response_format={"type": "json_object"},
        max_tokens=settings.plan_output_tokens,
    )
    decision = PlanDecision.model_validate_json(_reply(response))
    if decision.action == "ask_user" and not may_ask:
        raise ValueError("The planner asked after clarification closed.")
    return decision.model_dump(mode="json")


async def revise_brief(
    run_id: str,
    question: str,
    replies: list[dict],
    brief_md: str,
    feedback: str,
    settings: Settings,
) -> dict:
    try:
        response = await _plain(
            run_id,
            settings,
            "brief_revision",
            messages=[
                {"role": "system", "content": REVISION_INSTRUCTIONS},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "question": question,
                            "clarifications": replies,
                            "current_brief": brief_md,
                            "feedback": feedback,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            response_format={"type": "json_object"},
            max_tokens=settings.plan_output_tokens,
        )
        return BriefRevision.model_validate_json(_reply(response)).model_dump(
            mode="json"
        )
    except APIError:
        return {"error": "model_error"}
    except ValueError:
        return {"error": "invalid_brief"}


async def understand_images(run_id: str, question: str, settings: Settings) -> str:
    images = await asyncio.to_thread(runs.read_images, run_id)
    vision = settings.model_copy(
        update={
            "provider": settings.vision_provider or settings.provider,
            "model": settings.vision_model or settings.model,
        }
    )
    content = [{"type": "text", "text": question}]
    content.extend(
        {"type": "image_url", "image_url": {"url": data_url(data, media_type)}}
        for media_type, data in images
    )
    try:
        response = await _plain(
            run_id,
            vision,
            "vision",
            messages=[
                {"role": "system", "content": VISION_INSTRUCTIONS},
                {"role": "user", "content": content},
            ],
            max_tokens=settings.plan_output_tokens,
        )
    except APIStatusError as exc:
        if exc.status_code in {400, 415, 422}:
            raise VisionInputError(
                "The configured model rejected image input. Check POR_VISION_MODEL and POR_VISION_PROVIDER."
            ) from None
        raise
    return _reply(response)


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
        manager, run_config = build_manager(client, settings, meter)
        try:
            async with bind_invocation(invocation):
                result = await DBOSRunner.run(
                    manager,
                    f"{question}\n\n已批准的 Research Brief\n{brief['markdown']}",
                    context=invocation,
                    hooks=HOOKS,
                    run_config=run_config,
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
