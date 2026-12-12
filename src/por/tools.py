"""Source-specific SDK tools for the frozen phase 01 case."""

from agents import RunContextWrapper, function_tool

from por.data_platform.evidence import EvidenceStore, EvidenceTopic, SourceKind


def needs_public_evidence(
    context: RunContextWrapper[EvidenceStore], _agent: object
) -> bool:
    return "public_web" not in context.context.consulted_sources


def needs_knowledge_evidence(
    context: RunContextWrapper[EvidenceStore], _agent: object
) -> bool:
    return "synthetic_internal" not in context.context.consulted_sources


def _retrieve(store: EvidenceStore, kind: SourceKind, topic: EvidenceTopic) -> str:
    matches = [
        record
        for record in store.case.evidence
        if record.kind == kind and (topic == "all" or topic in record.topics)
    ]
    for record in matches:
        store.remember(record)
    if not matches:
        return f"来源 {kind} 的快照没有此主题的记录。"
    return "\n".join(record.model_dump_json(exclude_none=True) for record in matches)


@function_tool(
    strict_mode=False, failure_error_function=None, is_enabled=needs_public_evidence
)
async def search_public_evidence(
    context: RunContextWrapper[EvidenceStore], topic: EvidenceTopic = "all"
) -> str:
    """检索固定样本的公开报道和监管发布。topic 可按时间线、明示、回应或风险筛选。"""
    return _retrieve(context.context, "public_web", topic)


@function_tool(
    strict_mode=False, failure_error_function=None, is_enabled=needs_knowledge_evidence
)
async def search_knowledge_evidence(
    context: RunContextWrapper[EvidenceStore], topic: EvidenceTopic = "all"
) -> str:
    """检索固定样本的合成企业内部资料，用于流程推演与建议。"""
    return _retrieve(context.context, "synthetic_internal", topic)
