"""L2 model-input compaction: incremental structured summaries of early turns."""

import asyncio
import json
import logging
import re
from typing import Any

from agents.run_config import CallModelData, ModelInputData
from agents.run_context import RunContextWrapper
from dbos import DBOS
from openai import AsyncOpenAI
from pydantic import ValidationError

from por import runs
from por.config import Settings
from por.data_platform import evidence
from por.harness import Invocation
from por.models import THINKING_DISABLED, ModelMeter
from por.summary import CompactionBoundary, ResearchSummary, fingerprint

logger = logging.getLogger(__name__)

SUMMARY_COMPONENT = "research_summary"
SUMMARY_STEP = "por.research_summary"
SUMMARY_MARKER = "【已压缩历史的研究摘要】"
_HISTORY_ITEM_CHARS = 1200
_ITEM_OVERHEAD = 4
_MESSAGE_TYPES = {"message", None}
_CITATION = re.compile(r"(?:WEB|KB|MCP)-(?:[0-9]{2}|[0-9a-f]{24})")

SUMMARY_INSTRUCTIONS = """你负责把一段企业舆情研究交互压缩成结构化研究摘要，供后续轮次继续研究。
返回一个 JSON 对象，字段为 findings、completed_tasks、evidence_gaps、conflicts、pending_tasks。
findings 每项包含 statement、evidence_ids、research_ids、conditions；statement 是已确认的研究发现，
evidence_ids 只填该发现对应的证据 ID，research_ids 只填支撑它的专业成果 ID，conditions 写适用条件或口径。
completed_tasks 记录已完成的研究事项及其结果；evidence_gaps 记录缺口及仍需取得的材料；
conflicts 记录证据冲突，positions 写各方说法并绑定 evidence_ids；pending_tasks 记录待研究事项。
必须合并上一版摘要：保留仍然有效的研究判断、适用条件和引用，补充新增事实，删除已被推翻的内容。
只允许引用输入中 available_evidence_ids 与 available_research_ids 列出的 ID，禁止编造 ID。
cited_evidence_ids 是新增历史中已被引用的证据 ID，每一个都必须至少出现在一处 findings、completed_tasks 或 conflicts 中。
禁止复制证据原文或完整证据索引；只保留事实、引用关系、研究进度和未解决问题，删除冗长执行过程。
输出控制在 target_tokens 个 token 以内，且不要输出 JSON 以外的内容。"""


class SummaryRejected(ValueError):
    """A generated summary failed structural or reference validation."""


def _answer(response) -> str:
    if not response.choices or response.choices[0].finish_reason != "stop":
        raise SummaryRejected("the summary model did not complete a response")
    answer = (response.choices[0].message.content or "").strip()
    if not answer:
        raise SummaryRejected("the summary model returned empty content")
    return answer


def validate_summary(summary: ResearchSummary, scope: dict) -> None:
    """Check the summary is usable and every reference stays inside this Run."""
    if summary.is_empty():
        raise SummaryRejected("the summary kept no research information")
    evidence_ids, research_ids = summary.references()
    allowed_evidence = set(scope["evidence_ids"])
    allowed_research = set(scope["research_ids"])
    unknown_evidence = sorted(evidence_ids - allowed_evidence)
    unknown_research = sorted(research_ids - allowed_research)
    if unknown_evidence or unknown_research:
        raise SummaryRejected(
            f"the summary invented references {sorted(unknown_evidence + unknown_research)}"
        )
    dropped = sorted(set(scope["cited_evidence_ids"]) - evidence_ids)
    if dropped:
        raise SummaryRejected(f"the summary dropped cited evidence {dropped}")
    if evidence_ids:
        _require_stored_records(scope["run_id"], sorted(evidence_ids))


def _require_stored_records(run_id: str, refs: list[str]) -> None:
    """Reference existence is not a correctness check; it only proves the record exists."""
    with runs.engine().connect() as db:
        try:
            evidence.read_records(db, run_id, refs)
        except LookupError as exc:
            raise SummaryRejected("a summary reference is missing its stored record") from exc


async def summarize_step(
    client: AsyncOpenAI,
    meter: ModelMeter,
    settings: Settings,
    scope: dict,
    body: dict,
) -> dict:
    """Generate, validate and return one summary as durable JSON data."""
    request_tokens = estimate_input_tokens(SUMMARY_INSTRUCTIONS, [body], ())
    try:
        response = await meter.call(
            SUMMARY_COMPONENT,
            lambda: client.chat.completions.create(
                model=settings.model,
                temperature=settings.temperature,
                extra_body=THINKING_DISABLED,
                messages=[
                    {"role": "system", "content": SUMMARY_INSTRUCTIONS},
                    {"role": "user", "content": json.dumps(body, ensure_ascii=False)},
                ],
                response_format={"type": "json_object"},
                max_tokens=settings.l2_summary_target_tokens,
            ),
            estimated_input_tokens=request_tokens,
        )
        summary = ResearchSummary.model_validate_json(_answer(response))
        validate_summary(summary, scope)
        usage = response.usage
        return {
            "summary": summary.model_dump(mode="json"),
            "error": None,
            "estimated_input_tokens": request_tokens,
            "actual_input_tokens": usage.prompt_tokens if usage is not None else None,
        }
    except (asyncio.CancelledError, runs.RunCancelled, runs.CallLimitReached, runs.TokenLimitReached):
        raise
    except (SummaryRejected, ValidationError, json.JSONDecodeError) as exc:
        logger.warning("L2 summary rejected: %s", exc)
        return {"summary": None, "error": f"{type(exc).__name__}: {exc}"[:400]}
    except Exception as exc:  # a failed summary must not discard research progress
        logger.warning("L2 summary generation failed: %s: %s", type(exc).__name__, exc)
        return {"summary": None, "error": f"{type(exc).__name__}: {exc}"[:400]}


def estimate_text_tokens(text: str) -> int:
    """A mixed Chinese/Latin estimate: one token per CJK character, four per other."""
    if not text:
        return 0
    cjk = sum(1 for char in text if ord(char) > 0x2E7F)
    return cjk + (len(text) - cjk + 3) // 4


def estimate_input_tokens(
    instructions: str | None, items: list[Any], tools: Any, ratio: float = 1.0
) -> int:
    total = estimate_text_tokens(instructions or "")
    for item in items:
        total += _ITEM_OVERHEAD
        total += estimate_text_tokens(
            item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        )
    total += estimate_text_tokens(json.dumps(_schema(tools), ensure_ascii=False))
    return max(1, int(total * ratio))


def _schema(tools: Any) -> list[dict]:
    return [
        {
            "name": getattr(tool, "name", ""),
            "description": getattr(tool, "description", "") or "",
            "parameters": getattr(tool, "params_json_schema", None) or {},
        }
        for tool in tools
    ]


def _item_type(item: Any) -> str | None:
    if isinstance(item, dict):
        return item.get("type")
    return getattr(item, "type", None)


def _is_assistant_message(item: Any) -> bool:
    return (
        _item_type(item) in _MESSAGE_TYPES
        and isinstance(item, dict)
        and item.get("role") == "assistant"
    )


def turn_boundaries(items: list[Any]) -> list[int]:
    """Positions where a whole assistant turn and all its tool outputs are complete."""
    boundaries: list[int] = []
    pending: set[str] = set()
    for index, item in enumerate(items):
        kind = _item_type(item)
        if kind == "function_call":
            pending.add(item.get("call_id"))
        elif kind == "function_call_output":
            pending.discard(item.get("call_id"))
        if pending:
            continue
        following = _item_type(items[index + 1]) if index + 1 < len(items) else None
        if following == "function_call_output":
            continue
        # A tool call belongs to the assistant message that emitted it.
        if following == "function_call" and _is_assistant_message(item):
            continue
        boundaries.append(index + 1)
    return boundaries


def compactable_boundary(items: list[Any], keep_turns: int) -> int:
    """The item count that stays outside the summary, keeping the latest turns whole."""
    boundaries = [edge for edge in turn_boundaries(items) if edge < len(items)]
    if len(boundaries) <= keep_turns:
        return 1
    return max(1, boundaries[-keep_turns])


def summary_message(summary: ResearchSummary) -> dict:
    body = json.dumps(summary.model_dump(mode="json"), ensure_ascii=False)
    return {
        "role": "user",
        "content": f"{SUMMARY_MARKER}系统压缩结果，替代已移除的早期历史消息；事实依据仍以证据 ID 为准。\n{body}",
    }


def compacted_input(
    items: list[Any], boundary: CompactionBoundary, summary: ResearchSummary | None
) -> list[Any]:
    """The effective model input: original task, latest summary, retained turns."""
    head = list(items[:1])
    if summary is not None:
        head.append(summary_message(summary))
    return head + list(items[boundary.items :])


def rebuild_visibility(invocation: Any, items: list[Any]) -> None:
    """Rebuild evidence visibility from the messages still in the model input."""
    invocation.reset_visibility()
    for item in items:
        if _item_type(item) != "function_call_output":
            continue
        output = item.get("output")
        if not isinstance(output, str):
            continue
        try:
            payload = json.loads(output)
        except ValueError:
            continue
        for ref, page in _pages(payload):
            invocation.show_page(ref, page)


def _pages(payload: Any):
    if isinstance(payload, list):
        for item in payload:
            yield from _pages(item)
    elif isinstance(payload, dict):
        if {"text", "offset", "total_chars"} <= payload.keys():
            ref = payload.get("id") or payload.get("research_id")
            if isinstance(ref, str):
                yield ref, payload
        elif isinstance(payload.get("evidence"), list):
            yield from _pages(payload["evidence"])


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def _clip(text: str, limit: int = _HISTORY_ITEM_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "…（截断）"


def render_history(items: list[Any]) -> str:
    lines = []
    for item in items:
        kind = _item_type(item)
        if kind == "function_call":
            lines.append(f"[工具调用] {item.get('name')} {item.get('arguments')}")
        elif kind == "function_call_output":
            lines.append(f"[工具结果] {_clip(str(item.get('output', '')))}")
        elif kind in _MESSAGE_TYPES and isinstance(item, dict):
            lines.append(f"[{item.get('role')}] {_clip(_content_text(item.get('content')))}")
        else:
            lines.append(f"[{kind}] {_clip(json.dumps(item, ensure_ascii=False))}")
    return "\n".join(lines)


def cited_evidence_ids(items: list[Any]) -> list[str]:
    """Evidence IDs the compressed history cites in assistant-authored text."""
    cited: set[str] = set()
    for item in items:
        if not _is_assistant_message(item):
            continue
        cited.update(_CITATION.findall(_content_text(item.get("content"))))
    return sorted(cited)


class ResearchCompactor:
    """The native ``RunConfig.call_model_input_filter`` that applies L2 per invocation."""

    def __init__(
        self, client: AsyncOpenAI, settings: Settings, meter: ModelMeter
    ) -> None:
        self.client = client
        self.settings = settings
        self.meter = meter

    async def __call__(self, data: CallModelData[Any]) -> ModelInputData:
        context = data.context
        if isinstance(context, RunContextWrapper):
            context = context.context
        if not isinstance(context, Invocation) or not self.settings.l2_enabled:
            return data.model_data

        items = list(data.model_data.input)
        boundary_state = context.compressed_until
        if boundary_state is not None and not boundary_state.covers(items):
            # Never apply a summary to history it was not built from.
            logger.warning("L2 boundary no longer matches this history; skipping compaction")
            return ModelInputData(input=items, instructions=data.model_data.instructions)

        view = self._view(context, items)
        estimate = estimate_input_tokens(
            data.model_data.instructions, view, data.agent.tools, context.estimate_ratio
        )
        context.estimated_input_tokens = estimate
        if estimate < self.settings.l2_trigger_tokens:
            return ModelInputData(input=view, instructions=data.model_data.instructions)

        floor = boundary_state.items if boundary_state else 1
        boundary = compactable_boundary(items, self.settings.l2_keep_recent_turns)
        if boundary <= floor:
            return ModelInputData(input=view, instructions=data.model_data.instructions)

        result = await self._summarize(context, items, floor, boundary)
        if result["summary"] is None:
            return ModelInputData(input=view, instructions=data.model_data.instructions)

        context.research_summary = ResearchSummary.model_validate(result["summary"])
        context.compressed_until = CompactionBoundary(
            items=boundary, anchor=fingerprint(items[boundary - 1])
        )
        compacted = compacted_input(items, context.compressed_until, context.research_summary)
        rebuild_visibility(context, compacted[1:])
        context.estimated_input_tokens = estimate_input_tokens(
            data.model_data.instructions, compacted, data.agent.tools, context.estimate_ratio
        )
        return ModelInputData(input=compacted, instructions=data.model_data.instructions)

    def _view(self, invocation: Invocation, items: list[Any]) -> list[Any]:
        if invocation.compressed_until is None:
            return items
        return compacted_input(items, invocation.compressed_until, invocation.research_summary)

    async def _summarize(
        self, invocation: Invocation, items: list[Any], floor: int, boundary: int
    ) -> dict:
        new_items = items[floor:boundary]
        allowed_evidence = sorted(invocation.memory.evidence_ids)
        scope = {
            "run_id": invocation.memory.run_id,
            "evidence_ids": allowed_evidence,
            "research_ids": sorted(invocation.memory.specialists),
            "cited_evidence_ids": sorted(
                set(cited_evidence_ids(new_items)) & set(allowed_evidence)
            ),
        }
        body = {
            "role": invocation.role,
            "previous_summary": (
                invocation.research_summary.model_dump(mode="json")
                if invocation.research_summary is not None
                else None
            ),
            "new_history": render_history(new_items),
            "available_evidence_ids": scope["evidence_ids"],
            "available_research_ids": scope["research_ids"],
            "cited_evidence_ids": scope["cited_evidence_ids"],
            "target_tokens": self.settings.l2_summary_target_tokens,
        }
        args = (self.client, self.meter, self.settings, scope, body)
        if invocation.role == "manager":
            # Manager summaries are durable steps; specialists stay inside their own Agent step.
            return await DBOS.run_step_async({"name": SUMMARY_STEP}, summarize_step, *args)
        return await summarize_step(*args)
