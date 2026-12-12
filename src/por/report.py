"""Generate a Markdown report through one ordinary, metered completion."""

import json
import re

from openai import AsyncOpenAI
from pydantic import BaseModel

from por.config import Settings
from por.data_platform.evidence import EvidenceRecord, preview
from por.models import THINKING_DISABLED, ModelMeter

_CITATION = re.compile(
    r"[\[［【]((?:WEB|KB|MCP)-[^\]］】\r\n]+)[\]］】]", re.IGNORECASE
)
_CITATION_DELIMITER = re.compile(r"[、,，;；/\s]+")
_EVIDENCE_INDEX = re.compile(
    r"^ {0,3}#{1,6}[ \t]+证据索引[ \t]*#*[ \t]*$", re.MULTILINE
)
_REPORT_INSTRUCTIONS = """撰写一份中文企业舆情研究报告，输出完整 Markdown。
包括简要结论、事件时间线、各方立场与争议、舆情风险、行动建议和证据缺口。
以提供的证据为事实依据。把当事方主张、媒体评价、公开承诺与分析判断分别归属。
在简要结论、时间线及风险判断等正文的关键陈述后使用证据 ID，例如 [WEB-01]。
多个来源分别使用方括号，例如 [WEB-01]、[WEB-04]。
在正文引用至少一条 WEB 记录。行动建议中加入“合成企业内部资料推演”小节，使用至少一条 KB 记录并在建议末尾写明对应 ID（例如 [KB-01]）。KB 资料仅用于推演。
以历史样本的时间窗为基准表述，缺口写为“本样本未覆盖”，用证据缺口一节结束正文。
应用会根据正文引用生成证据索引。
"""


class ReportArtifact(BaseModel):
    markdown: str
    citations: list[str]


class InvalidReport(ValueError):
    """The report response failed an application output check."""


def cite_report(markdown: str, evidence: list[EvidenceRecord]) -> ReportArtifact:
    body = _EVIDENCE_INDEX.split(markdown, maxsplit=1)[0].strip()
    records = {record.id: record for record in evidence}
    used: dict[str, None] = {}

    def cite_group(match: re.Match[str]) -> str:
        refs = _CITATION_DELIMITER.split(match[1].strip())
        if set(refs) - records.keys():
            raise InvalidReport("Report cites evidence outside the consulted snapshot.")
        used.update(dict.fromkeys(refs))
        return "、".join(f"[{ref}]" for ref in refs)

    body = _CITATION.sub(cite_group, body)
    citations = list(used)
    if not {"public_web", "synthetic_internal"} <= {
        records[ref].kind for ref in citations
    }:
        raise InvalidReport(
            "Report must cite public evidence and labeled synthetic material."
        )

    index = []
    for ref in citations:
        record = records[ref]
        entry = f"- **{ref}** {record.title}，{record.locator}。"
        if record.url is not None:
            entry += f" [原文]({record.url})"
        index.append(entry)
    return ReportArtifact(
        markdown=body + "\n\n## 证据索引\n\n" + "\n".join(index) + "\n",
        citations=citations,
    )


async def generate_report(
    client: AsyncOpenAI,
    settings: Settings,
    question: str,
    conclusion: str,
    evidence: list[EvidenceRecord],
    specialists: list[dict],
    meter: ModelMeter,
) -> ReportArtifact:
    limit = settings.evidence_preview_chars if settings.l1_enabled else None
    evidence_text = json.dumps(
        [preview(record, limit) for record in evidence], ensure_ascii=False
    )
    results = json.dumps(specialists, ensure_ascii=False)
    response = await meter.call(
        "report",
        lambda: client.chat.completions.create(
            model=settings.model,
            messages=[
                {"role": "system", "content": _REPORT_INSTRUCTIONS},
                {
                    "role": "user",
                    "content": f"研究任务\n{question}\n\nManager 结论\n{conclusion}\n\n专业成果\n{results}\n\n证据记录\n{evidence_text}",
                },
            ],
            temperature=settings.temperature,
            max_tokens=settings.report_output_tokens,
            extra_body=THINKING_DISABLED,
        ),
    )
    if not response.choices:
        raise InvalidReport("The report model returned no choice.")
    choice = response.choices[0]
    if choice.finish_reason != "stop" or not (
        markdown := (choice.message.content or "").strip()
    ):
        raise InvalidReport("The report model did not complete a Markdown report.")
    return cite_report(markdown, evidence)
