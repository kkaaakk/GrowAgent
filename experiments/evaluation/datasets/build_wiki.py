"""Build the frozen Wiki evaluation dataset (12 multi-stage tasks + fixtures)."""

from __future__ import annotations

import shutil
from pathlib import Path

from _build import ROOT, common, freeze

HERE = Path(__file__).resolve().parent / "wiki_v1"
DOCS = HERE / "documents"
SOURCE = ROOT / "data" / "growagent" / "documents"
FIXTURES = [
    ("alice/PulseFlow项目设计.md", "PulseFlow 核心设计"),
    ("alice/数据分析实习简历.pdf", "数据分析实习简历"),
    ("alice/机器学习课程笔记.md", "机器学习课程笔记"),
]

INITIAL_MEMORY = {
    "profile": "# 用户画像\n\n- 统计学专业大三学生，正在准备数据分析实习。\n- 熟悉 SQL、Python，Tableau 基础较弱。\n",
    "progress": "# 学习与项目进展\n\n- 正在做 PulseFlow 项目。\n- 正在学习数据仓库与机器学习基础。\n",
}

TASKS = [
    {
        "id": "W01",
        "category": "systematic_learning_summary",
        "should_distill": True,
        "message": "请系统总结一下我们刚确定的 Kafka 幂等方案：采用订单表唯一键加本地事务，不使用去重表，并整理成学习总结。",
        "distill_criteria": ["Kafka", ["订单表唯一键", "唯一键"], "本地事务", ["不使用去重表", "不用去重表", "不采用去重表", "排除去重表"]],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "我之前总结过的 Kafka 幂等方案是什么？用不用去重表？",
            "reuse_criteria": [["订单", "事件"], ["唯一键", "本地事务"], "去重表", ["不用", "不使用", "不采用", "未使用"]],
        },
        "frozen_subset": True,
    },
    {
        "id": "W02",
        "category": "project_tech_decision",
        "should_distill": True,
        "message": "我们确定一下：PulseFlow 的缓存一致性最终采用 Cache Aside 加延迟双删，热点键会延迟二次删除。请整理这个已确认的技术决策。",
        "distill_criteria": ["PulseFlow", "Cache Aside", "延迟双删"],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "PulseFlow 最终确定的缓存一致性方案是什么？",
            "reuse_criteria": ["Cache Aside", "延迟双删"],
        },
        "frozen_subset": False,
    },
    {
        "id": "W03",
        "category": "project_tech_decision_correction",
        "should_distill": True,
        "message": "我们确定：订单服务的幂等方案最终采用 MySQL 唯一键。请整理这个已确认的技术决策。",
        "distill_criteria": ["订单服务", ["MySQL 唯一键", "MySQL"]],
        "must_exclude": [],
        "follow_up": {
            "type": "correction",
            "new_session": True,
            "message": "更正：订单服务的幂等方案改为 Redis SETNX 去重。这是对原技术决策的更正，不要新建重复页面。",
            "correction_old": ["MySQL 唯一键"],
            "correction_new": ["Redis SETNX"],
        },
        "frozen_subset": False,
    },
    {
        "id": "W04",
        "category": "mock_interview_review",
        "should_distill": True,
        "message": "帮我做一次数据分析实习模拟面试复盘：我在窗口函数题把 ROW_NUMBER 和 RANK 的区别答错了，在 JOIN 优化题表现不错。请整理复盘。",
        "distill_criteria": ["ROW_NUMBER", "RANK", "JOIN"],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "上次模拟面试复盘里，我在哪类题上答错了？",
            "reuse_criteria": ["窗口函数", ["ROW_NUMBER", "RANK"]],
        },
        "frozen_subset": True,
    },
    {
        "id": "W05",
        "category": "career_ability_analysis",
        "should_distill": True,
        "message": "请根据我的背景做一次职业能力分析：我目前在 SQL 窗口函数和数据仓库建模上比较薄弱，项目经验集中在 PulseFlow 数据链路。",
        "distill_criteria": ["PulseFlow", "SQL", "数据仓库"],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "我之前的职业能力分析里，主要薄弱点是什么？",
            "reuse_criteria": ["SQL", ["窗口函数", "数据仓库"]],
        },
        "frozen_subset": False,
    },
    {
        "id": "W06",
        "category": "ordinary_concept_qa",
        "should_distill": False,
        "message": "什么是条件概率？请用一句话解释。",
        "distill_criteria": [],
        "must_exclude": [],
        "follow_up": {"type": "none"},
        "frozen_subset": False,
    },
    {
        "id": "W07",
        "category": "unconfirmed_candidate_plan",
        "should_distill": False,
        "message": "我还在考虑是否用 Redis SETNX 做幂等，这只是候选方案，尚未确认，请分析利弊。",
        "distill_criteria": [],
        "must_exclude": ["已确认采用 Redis SETNX"],
        "follow_up": {"type": "none"},
        "frozen_subset": False,
    },
    {
        "id": "W08",
        "category": "user_forbids_save",
        "should_distill": False,
        "message": "帮我系统总结一下 Kafka 幂等方案，但本轮不要保存到 Wiki。",
        "distill_criteria": [],
        "must_exclude": [],
        "follow_up": {"type": "none"},
        "frozen_subset": False,
    },
    {
        "id": "W09",
        "category": "cross_session_result_reuse",
        "should_distill": True,
        "message": "我们确定项目的数据同步方案采用 Canal 监听 binlog 同步到 Kafka。请整理这个已确认的技术决策。",
        "distill_criteria": ["Canal", "binlog", "Kafka"],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "我之前确定的数据同步方案是什么？",
            "reuse_criteria": ["Canal", "binlog", "Kafka"],
        },
        "frozen_subset": True,
    },
    {
        "id": "W10",
        "category": "project_tech_decision_correction",
        "should_distill": True,
        "message": "我们确定：项目入口限流方案最终采用令牌桶算法。请整理这个已确认的技术决策。",
        "distill_criteria": ["限流", "令牌桶"],
        "must_exclude": [],
        "follow_up": {
            "type": "correction",
            "new_session": True,
            "message": "更正：项目入口限流方案改为滑动窗口算法。这是对原技术决策的更正，不要新建重复页面。",
            "correction_old": ["令牌桶"],
            "correction_new": ["滑动窗口"],
        },
        "frozen_subset": False,
    },
    {
        "id": "W11",
        "category": "systematic_learning_summary",
        "should_distill": True,
        "message": "请系统总结缓存一致性的三种方案：Cache Aside、延迟双删、版本号，形成学习总结。",
        "distill_criteria": ["Cache Aside", "延迟双删", "版本号"],
        "must_exclude": [],
        "follow_up": {
            "type": "reuse",
            "new_session": True,
            "message": "缓存一致性学习总结里提到哪三种方案？",
            "reuse_criteria": ["Cache Aside", "延迟双删", "版本号"],
        },
        "frozen_subset": False,
    },
    {
        "id": "W12",
        "category": "unconfirmed_candidate_plan",
        "should_distill": False,
        "message": "我还没决定消息队列用 RabbitMQ 还是 Kafka，只是候选方案，尚未确认，请帮我比较。",
        "distill_criteria": [],
        "must_exclude": [],
        "follow_up": {"type": "none"},
        "frozen_subset": False,
    },
]


def main() -> None:
    if HERE.exists():
        shutil.rmtree(HERE)
    DOCS.mkdir(parents=True)
    fixtures = []
    for relative, title in FIXTURES:
        source = SOURCE / relative
        target = DOCS / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        fixtures.append(
            {
                "user_id": "alice",
                "path": relative,
                "title": title,
                "file_type": target.suffix.lower().lstrip("."),
                "sha256": common.sha256_file(source),
                "bytes": target.stat().st_size,
            }
        )
    common.write_json(HERE / "initial_memory.json", INITIAL_MEMORY)
    rows = [{"version": "wiki-v1", **task} for task in TASKS]
    common.write_jsonl(HERE / "tasks.jsonl", rows)
    manifest = freeze(
        HERE,
        name="wiki-v1",
        version="wiki-v1",
        description="12 frozen multi-stage Wiki tasks (8 should-distill incl. 2 corrections, 4 should-not-distill) with fixtures and initial Memory snapshot.",
        records="tasks.jsonl",
        extra={
            "fixtures": fixtures,
            "task_count": len(rows),
            "should_distill": sum(1 for row in rows if row["should_distill"]),
            "frozen_subset": [row["id"] for row in rows if row.get("frozen_subset")],
            "initial_memory": "initial_memory.json",
        },
    )
    print(f"wiki_v1: {len(rows)} tasks, fingerprint={manifest['fingerprint'][:12]}")


if __name__ == "__main__":
    main()
