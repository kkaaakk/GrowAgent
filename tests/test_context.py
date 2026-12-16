"""L2 compaction contracts: trigger, increment, references, visibility, durability."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from agents import Agent
from agents.run_config import CallModelData, ModelInputData
from agents.tool_context import ToolContext

from por import context, tools
from por.config import Settings
from por.context import ResearchCompactor, compactable_boundary, estimate_input_tokens
from por.data_platform.evidence import load_case
from por.harness import Invocation, RunMemory
from por.summary import ResearchSummary, fingerprint

TASK = "原始任务：核对西贝事件的公开时间线与合成响应措施。"
SUMMARY_PAYLOAD = {
    "findings": [
        {
            "statement": "公开报道记录了争议起点。",
            "evidence_ids": ["WEB-01"],
            "research_ids": [],
            "conditions": "仅适用于冻结样本时间窗。",
        }
    ],
    "completed_tasks": [{"task": "公开检索", "outcome": "已取得预览", "evidence_ids": ["WEB-01"]}],
    "evidence_gaps": [{"gap": "缺少监管回应原文", "needed": "回查 WEB-04"}],
    "conflicts": [],
    "pending_tasks": [{"task": "核对日期缺口"}],
}


class FakeCompletions:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.requests = []

    async def create(self, **body):
        self.requests.append(body)
        payload = self.payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(
                        content=json.dumps(payload, ensure_ascii=False)
                    ),
                )
            ],
            usage=SimpleNamespace(
                prompt_tokens=120, completion_tokens=60, total_tokens=180
            ),
        )


class FakeClient:
    def __init__(self, payloads):
        self.chat = SimpleNamespace(completions=FakeCompletions(payloads))


class FakeMeter:
    def __init__(self):
        self.calls = []

    async def call(self, component, invoke, *, estimated_input_tokens=None):
        self.calls.append(
            {"component": component, "estimate": estimated_input_tokens}
        )
        return await invoke()


def settings(**overrides):
    base = {
        "provider": "deepseek",
        "model": "fixture",
        "l2_trigger_tokens": 1,
        "l2_keep_recent_turns": 1,
        "l2_summary_target_tokens": 400,
    }
    return Settings(**{**base, **overrides})


def invocation(config, role="manager", refs=("WEB-01", "WEB-04")):
    memory = RunMemory(str(uuid4()), config, load_case("xibei-2025-09"))
    memory.evidence_ids.update(refs)
    return Invocation(memory, role, "fixture-call")


def page(ref, text="预览", total=5000):
    end = len(text)
    return {
        "id": ref,
        "text": text,
        "offset": 0,
        "total_chars": total,
        "next_offset": end if end < total else None,
    }


def output(*records):
    return json.dumps(list(records), ensure_ascii=False)


def append_turn(items, text, outputs):
    """Append one assistant turn with parallel tool calls and their results."""
    index = sum(1 for item in items if item.get("type") == "message")
    items.append(
        {
            "id": f"msg-{index}",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    )
    call_ids = [f"call-{index}-{position}" for position, _ in enumerate(outputs)]
    for position, call_id in enumerate(call_ids):
        items.append(
            {
                "type": "function_call",
                "name": "search_public_evidence",
                "arguments": "{}",
                "call_id": call_id,
                "id": f"fc-{index}-{position}",
            }
        )
    for call_id, payload in zip(call_ids, outputs):
        items.append(
            {"type": "function_call_output", "call_id": call_id, "output": payload}
        )
    return items


def history(config, turns=3):
    items = [{"role": "user", "content": TASK}]
    append_turn(items, "检索公开材料", [output(page("WEB-01")), output(page("WEB-04"))])
    append_turn(items, "补查规程", [output(page("WEB-04", "规程片段", 900))])
    for index in range(max(0, turns - 2)):
        append_turn(items, f"补充研究 {index}", [output(page("WEB-01", f"片段 {index}", 900))])
    return items


def request(config, agent, items, instruction="系统提示词"):
    return CallModelData(
        model_data=ModelInputData(input=items, instructions=instruction),
        agent=agent,
        context=None,
    )


def manager_agent():
    return Agent(name="manager", instructions="x", tools=[])


def run(compactor, invocation, items, agent=None):
    data = request(compactor.settings, agent or manager_agent(), items)
    data.context = invocation
    return asyncio.run(compactor(data))


@pytest.fixture(autouse=True)
def stored_records(monkeypatch):
    checked = []

    def require(run_id, refs):
        checked.extend(refs)

    monkeypatch.setattr(context, "_require_stored_records", require)
    return checked


@pytest.fixture(autouse=True)
def direct_steps(monkeypatch):
    """Run manager summary steps inline; durability has its own tests."""
    steps = []

    async def step(options, function, *args):
        steps.append((options["name"], args))
        return await function(*args)

    monkeypatch.setattr(context.DBOS, "run_step_async", step)
    return steps


def test_disabled_l2_leaves_model_input_untouched():
    config = settings(l2_enabled=False)
    compactor = ResearchCompactor(FakeClient([]), config, FakeMeter())
    items = history(config)
    data = request(config, manager_agent(), items)
    data.context = invocation(config)
    result = asyncio.run(compactor(data))
    assert result.input == items and result.instructions == "系统提示词"
    assert data.context.research_summary is None
    assert compactor.meter.calls == []


def test_below_threshold_skips_the_summary_model():
    config = settings(l2_trigger_tokens=10**6)
    client = FakeClient([])
    compactor = ResearchCompactor(client, config, FakeMeter())
    items = history(config)
    current = invocation(config)
    result = run(compactor, current, items)
    assert result.input == items
    assert client.chat.completions.requests == []
    assert current.compressed_until is None and current.research_summary is None
    assert current.estimated_input_tokens > 0


def test_trigger_compresses_whole_early_turns_and_keeps_the_task():
    config = settings()
    compactor = ResearchCompactor(FakeClient([SUMMARY_PAYLOAD]), config, FakeMeter())
    items = history(config)
    current = invocation(config)
    result = run(compactor, current, items)

    boundary = current.compressed_until
    assert boundary.items == 9 and boundary.covers(items)
    compressed = items[1 : boundary.items]
    assert sum(item["type"] == "function_call" for item in compressed) == sum(
        item["type"] == "function_call_output" for item in compressed
    )
    assert result.input[0] == items[0]
    assert "已压缩历史" in result.input[1]["content"]
    assert result.input[2:] == items[boundary.items :]
    assert len(result.input) == 2 + len(items) - boundary.items
    assert all(item not in result.input for item in compressed)
    body = json.loads(compactor.client.chat.completions.requests[0]["messages"][1]["content"])
    assert TASK not in body["new_history"]
    assert "补充研究 0" not in body["new_history"]
    assert body["previous_summary"] is None
    assert body["available_evidence_ids"] == ["WEB-01", "WEB-04"]
    assert [call["component"] for call in compactor.meter.calls] == ["research_summary"]
    assert compactor.meter.calls[0]["estimate"] > 0


def test_second_compaction_is_incremental_and_does_not_repeat_the_first():
    config = settings()
    compactor = ResearchCompactor(
        FakeClient([SUMMARY_PAYLOAD, {**SUMMARY_PAYLOAD, "pending_tasks": [{"task": "第二轮"}]}]),
        config,
        FakeMeter(),
    )
    items = history(config)
    current = invocation(config)
    run(compactor, current, items)
    first = current.compressed_until.items

    append_turn(items, "第三轮研究", [output(page("WEB-01", "第三轮", 900))])
    append_turn(items, "第四轮研究", [output(page("WEB-01", "第四轮", 900))])
    result = run(compactor, current, items)

    assert current.compressed_until.items > first
    second = json.loads(
        compactor.client.chat.completions.requests[1]["messages"][1]["content"]
    )
    assert second["previous_summary"]["findings"] == SUMMARY_PAYLOAD["findings"]
    assert "第三轮研究" in second["new_history"]
    assert "检索公开材料" not in second["new_history"]
    assert all(item not in result.input for item in items[1 : current.compressed_until.items])


def test_invented_reference_keeps_the_previous_summary_and_boundary():
    config = settings()
    invalid = {
        **SUMMARY_PAYLOAD,
        "findings": [{**SUMMARY_PAYLOAD["findings"][0], "evidence_ids": ["WEB-99"]}],
    }
    compactor = ResearchCompactor(FakeClient([invalid, SUMMARY_PAYLOAD]), config, FakeMeter())
    items = history(config)
    current = invocation(config)
    rejected = run(compactor, current, items)
    assert rejected.input == items
    assert current.compressed_until is None and current.research_summary is None

    accepted = run(compactor, current, items)
    assert current.compressed_until is not None
    assert "已压缩历史" in accepted.input[1]["content"]


def test_generation_failure_keeps_history_and_progress():
    config = settings()
    compactor = ResearchCompactor(FakeClient([RuntimeError("provider down")]), config, FakeMeter())
    items = history(config)
    current = invocation(config)
    result = run(compactor, current, items)
    assert result.input == items
    assert current.research_summary is None and current.compressed_until is None


def test_visibility_is_rebuilt_from_retained_messages_only():
    config = settings()
    compactor = ResearchCompactor(FakeClient([SUMMARY_PAYLOAD]), config, FakeMeter())
    items = [{"role": "user", "content": TASK}]
    append_turn(items, "全文预览", [output(page("WEB-01", "完整原文", 8))])
    append_turn(items, "分页阅读", [json.dumps({"id": "WEB-04", **page("WEB-04", "前半", 400)})])
    append_turn(items, "保留轮次", [json.dumps({"id": "WEB-04", **page("WEB-04", "后半", 400)})])

    current = invocation(config, refs=("WEB-01", "WEB-04"))
    current.inline_refs.add("WEB-01")
    current.show_page("WEB-04", page("WEB-04", "前半", 400))
    result = run(compactor, current, items)
    assert current.compressed_until.items == 7
    # The full text of WEB-01 left the input, so the Agent may page it again.
    assert "WEB-01" not in current.inline_refs
    assert "WEB-04" not in current.inline_refs
    assert current._shown_ranges["WEB-04"] == [(0, 2)]
    context_tool = ToolContext(
        context=current,
        tool_name="read_evidence",
        tool_call_id="fixture",
        tool_arguments="{}",
    )
    assert tools.can_read_evidence(context_tool, None)
    assert len(result.input) == 2 + 3


def test_each_invocation_and_role_owns_its_own_summary():
    config = settings()
    compactor = ResearchCompactor(FakeClient([SUMMARY_PAYLOAD]), config, FakeMeter())
    items = history(config)
    manager = invocation(config, "manager")
    run(compactor, manager, items)
    assert manager.research_summary is not None

    first = Invocation(manager.memory, "public_web", "call-a")
    second = Invocation(manager.memory, "public_web", "call-b")
    assert first.research_summary is None and first.compressed_until is None
    assert second.research_summary is None and second.compressed_until is None
    # Run-level access is shared; per-invocation summary state is not.
    assert first.memory is manager.memory


def test_manager_summary_is_a_durable_step_and_specialists_stay_in_memory(monkeypatch):
    config = settings()
    steps = []

    async def step(options, function, *args):
        steps.append((options["name"], args))
        return await function(*args)

    monkeypatch.setattr(context.DBOS, "run_step_async", step)
    client = FakeClient([SUMMARY_PAYLOAD, SUMMARY_PAYLOAD])
    compactor = ResearchCompactor(client, config, FakeMeter())

    manager = invocation(config, "manager")
    run(compactor, manager, history(config))
    assert [name for name, _ in steps] == ["por.research_summary"]
    assert json.loads(json.dumps(steps[0][1][-1]))["role"] == "manager"

    specialist = invocation(config, "public_web")
    run(compactor, specialist, history(config))
    assert len(steps) == 1 and specialist.research_summary is not None


def test_replayed_manager_summary_is_reused_without_a_model_call(monkeypatch):
    config = settings()
    recorded = {
        "summary": SUMMARY_PAYLOAD,
        "error": None,
        "estimated_input_tokens": 300,
        "actual_input_tokens": 310,
    }
    calls = []

    async def step(options, function, *args):
        calls.append(options["name"])
        return recorded

    monkeypatch.setattr(context.DBOS, "run_step_async", step)
    client = FakeClient([])
    meter = FakeMeter()
    compactor = ResearchCompactor(client, config, meter)
    items = history(config)
    restored = invocation(config)

    result = run(compactor, restored, items)
    assert calls == ["por.research_summary"]
    assert meter.calls == [] and client.chat.completions.requests == []
    assert restored.compressed_until.items == 9
    assert "已压缩历史" in result.input[1]["content"]
    assert json.loads(result.input[1]["content"].split("\n", 1)[1])["findings"]


def test_boundary_rejects_changed_history_instead_of_misreading_it():
    config = settings()
    compactor = ResearchCompactor(FakeClient([SUMMARY_PAYLOAD]), config, FakeMeter())
    items = history(config)
    current = invocation(config)
    run(compactor, current, items)
    boundary = current.compressed_until
    assert boundary is not None

    mutated = list(items)
    mutated[8] = {**mutated[8], "output": '{"tampered": true}'}
    assert boundary.covers(mutated) is False
    result = run(compactor, current, mutated)
    assert result.input == mutated


def test_estimates_cover_prompt_tools_and_calibrate_on_real_usage():
    config = settings()
    items = history(config)
    agent = manager_agent()
    small = estimate_input_tokens("短", items, agent.tools)
    larger = estimate_input_tokens("系统提示词" * 200, items, agent.tools)
    assert larger > small
    current = invocation(config)
    current.record_estimate(100, 200)
    assert current.estimate_ratio == 1.5
    current.record_estimate(100, 10**6)
    assert current.estimate_ratio < 4.0


def test_parallel_tool_groups_are_never_split_by_the_boundary():
    items = [{"role": "user", "content": TASK}]
    append_turn(items, "并行调用", [output(page("WEB-01")), output(page("WEB-04"))])
    append_turn(items, "后续轮次", [output(page("WEB-01", "片段", 900))])
    boundary = compactable_boundary(items, keep_turns=1)
    assert boundary == 6
    compressed = items[1:boundary]
    assert [item["type"] for item in compressed] == [
        "message",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
    ]
    assert compactable_boundary(items[:6], keep_turns=1) == 1


def test_tool_only_turns_are_compressible_but_parallel_groups_stay_whole():
    items = [{"role": "user", "content": TASK}]
    for index in range(3):
        items.append(
            {
                "type": "function_call",
                "name": "search_public_evidence",
                "arguments": "{}",
                "call_id": f"call-{index}",
                "id": f"fc-{index}",
            }
        )
        items.append(
            {
                "type": "function_call_output",
                "call_id": f"call-{index}",
                "output": output(page("WEB-01")),
            }
        )
    assert context.turn_boundaries(items) == [1, 3, 5, 7]
    assert compactable_boundary(items, keep_turns=1) == 5
    assert compactable_boundary(items, keep_turns=2) == 3
    parallel = [{"role": "user", "content": TASK}]
    append_turn(parallel, "", [output(page("WEB-01")), output(page("WEB-04"))])
    assert context.turn_boundaries(parallel[1:]) == [5]
    bare = [{"role": "user", "content": TASK}]
    for index in range(2):
        bare.append(
            {
                "type": "function_call",
                "name": "research_public_web",
                "arguments": "{}",
                "call_id": f"bare-{index}",
                "id": f"bfc-{index}",
            }
        )
    for index in range(2):
        bare.append(
            {
                "type": "function_call_output",
                "call_id": f"bare-{index}",
                "output": output(page("WEB-01")),
            }
        )
    assert context.turn_boundaries(bare) == [1, 5]
    assert compactable_boundary(bare, keep_turns=1) == 1


def test_cited_evidence_must_survive_the_summary():
    config = settings()
    items = [{"role": "user", "content": TASK}]
    append_turn(items, "关键事实见 [WEB-04]。", [output(page("WEB-01"))])
    append_turn(items, "补充检索", [output(page("WEB-01", "片段", 900))])
    kept = {
        **SUMMARY_PAYLOAD,
        "findings": [
            {**SUMMARY_PAYLOAD["findings"][0], "evidence_ids": ["WEB-01", "WEB-04"]}
        ],
    }
    compactor = ResearchCompactor(FakeClient([SUMMARY_PAYLOAD, kept]), config, FakeMeter())
    current = invocation(config)
    rejected = run(compactor, current, items)
    assert rejected.input == items and current.compressed_until is None
    body = json.loads(compactor.client.chat.completions.requests[0]["messages"][1]["content"])
    assert body["cited_evidence_ids"] == ["WEB-04"]

    assert run(compactor, current, items) is not rejected
    assert current.compressed_until is not None

def test_summary_schema_round_trips_and_reports_references():
    summary = ResearchSummary.model_validate(SUMMARY_PAYLOAD)
    evidence_ids, research_ids = summary.references()
    assert evidence_ids == {"WEB-01"} and research_ids == set()
    assert not summary.is_empty()
    assert fingerprint({"b": 1, "a": 2}) == fingerprint({"a": 2, "b": 1})
