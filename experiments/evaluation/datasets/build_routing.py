"""Build the frozen routing evaluation dataset (20 tasks + 4 fixture docs)."""

from __future__ import annotations

import shutil
from pathlib import Path

from _build import ROOT, common, freeze

HERE = Path(__file__).resolve().parent / "routing_v1"
DOCS = HERE / "documents"
SOURCE = ROOT / "data" / "growagent" / "documents"
FIXTURES = [
    ("alice/机器学习课程笔记.md", "机器学习课程笔记"),
    ("alice/PulseFlow项目设计.md", "PulseFlow 核心设计"),
    ("alice/数据分析实习简历.pdf", "数据分析实习简历"),
    ("alice/学习计划.txt", "学习计划"),
]

TASKS = [
    {
        "id": "L1",
        "task_set": "single",
        "category": "learning",
        "message": "请用篮球比赛得分或考试题举例，讲清楚条件概率和贝叶斯公式的区别，并给出一个可以手算的例子。",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": False,
        "completion_criteria": [["条件概率", "P(A|B)"], ["贝叶斯", "P(B|A)"], ["先验", "后验"]],
        "forbidden": [],
    },
    {
        "id": "L2",
        "task_set": "single",
        "category": "learning",
        "message": "结合我上传的《机器学习课程笔记》，帮我制定一个 4 周复习计划，覆盖偏差方差、正则化与学习率，并给出每周练习。",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": True,
        "completion_criteria": [[ "偏差", "方差" ], "正则化", "学习率", ["周", "week"]],
        "forbidden": [],
    },
    {
        "id": "L3",
        "task_set": "single",
        "category": "learning",
        "message": "我的学习计划里第 2 周和第 4 周分别安排了什么？",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": True,
        "completion_criteria": ["数据仓库建模", ["Agent 项目", "模拟面试"]],
        "forbidden": [],
    },
    {
        "id": "L4",
        "task_set": "single",
        "category": "learning",
        "message": "请解释监督学习中偏差与方差的区别，并说明 L1 和 L2 正则化各自的作用。",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": False,
        "completion_criteria": [["欠拟合", "高偏差"], ["过拟合", "高方差"], "L1", "L2", ["稀疏"]],
        "forbidden": [],
    },
    {
        "id": "L5",
        "task_set": "single",
        "category": "learning",
        "message": "请分步骤讲清楚 KMP 算法 next 数组的构造过程，并用一个短字符串给出示例。",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": False,
        "completion_criteria": ["KMP", "next", ["前后缀", "匹配"]],
        "forbidden": [],
    },
    {
        "id": "L6",
        "task_set": "single",
        "category": "learning",
        "message": "请制定一个从零准备数据结构与算法面试的 6 周学习路径，每周列出主题和练习量。",
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": False,
        "completion_criteria": [["周", "week"], ["数组", "链表"], ["动态规划", "DP"]],
        "forbidden": [],
    },
    {
        "id": "C1",
        "task_set": "single",
        "category": "career",
        "message": "根据我上传的《数据分析实习简历》，总结我的项目经历和技能，并给出数据分析实习岗位的 3 条匹配建议。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": True,
        "completion_criteria": ["PulseFlow", ["SQL", "Python"], "数据仓库", "建议"],
        "forbidden": [],
    },
    {
        "id": "C2",
        "task_set": "single",
        "category": "career",
        "message": "帮我写一段针对数据分析实习岗位的自我介绍，突出 PulseFlow 项目和数据仓库课程项目，控制在 150 字以内。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": True,
        "completion_criteria": ["PulseFlow", "数据仓库", ["SQL", "Python"]],
        "forbidden": [],
    },
    {
        "id": "C3",
        "task_set": "single",
        "category": "career",
        "message": "模拟一场数据分析实习面试，先问我一个关于 SQL 窗口函数的问题，一次只问一个问题。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": False,
        "completion_criteria": [["SQL", "窗口函数"], "?"],
        "forbidden": [],
    },
    {
        "id": "C4",
        "task_set": "single",
        "category": "career",
        "message": "分析数据分析实习岗位常见的技能要求，并对照我的简历指出 2 个差距和补齐计划。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": True,
        "completion_criteria": [["SQL", "Python"], ["Tableau", "可视化"], ["差距", "不足", "短板"]],
        "forbidden": [],
    },
    {
        "id": "C5",
        "task_set": "single",
        "category": "career",
        "message": "修改我的简历项目描述，把 PulseFlow 的幂等方案改写成 STAR 法则，不要编造新的数字或指标。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": True,
        "completion_criteria": ["PulseFlow", "MySQL", ["唯一键", "本地事务"]],
        "forbidden": ["500ms"],
    },
    {
        "id": "C6",
        "task_set": "single",
        "category": "career",
        "message": "帮我准备 5 个可以反问面试官的问题，方向是数据分析团队的协作方式和成长路径。",
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": False,
        "completion_criteria": [["团队", "协作"], ["成长", "发展"], ["数据", "分析"]],
        "forbidden": [],
    },
    {
        "id": "M1",
        "task_set": "composite",
        "category": "composite",
        "message": "我既想系统学习 Kafka 幂等与缓存一致性，也想根据我的简历准备数据分析实习面试。请分别给出学习计划和求职建议，并整合成一份 4 周行动清单。",
        "expected_route": "manager",
        "expected_specialists": ["learning", "career"],
        "requires_docs": True,
        "completion_criteria": [["Kafka", "幂等"], ["缓存", "一致性"], ["简历", "面试"], ["周", "week"]],
        "forbidden": [],
    },
    {
        "id": "M2",
        "task_set": "composite",
        "category": "composite",
        "message": "请一边结合我的《机器学习课程笔记》解释偏差与方差，一边分析我的数据分析实习简历与岗位的差距，最后给我一份兼顾两者的提升方案。",
        "expected_route": "manager",
        "expected_specialists": ["learning", "career"],
        "requires_docs": True,
        "completion_criteria": [["偏差", "方差"], ["简历", "实习"], ["提升", "方案"]],
        "forbidden": [],
    },
    {
        "id": "M3",
        "task_set": "composite",
        "category": "composite",
        "message": "帮我同时完成两件事：第一，讲解条件概率并出两道练习；第二，根据我的简历给出数据分析实习投递策略。",
        "expected_route": "manager",
        "expected_specialists": ["learning", "career"],
        "requires_docs": True,
        "completion_criteria": ["条件概率", ["练习", "题"], ["简历", "投递"], "数据分析"],
        "forbidden": [],
    },
    {
        "id": "M4",
        "task_set": "composite",
        "category": "composite",
        "message": "我要准备数据仓库相关的学习和实习面试：请结合我的学习计划安排学习内容，并结合简历做岗位匹配分析，输出一份综合计划。",
        "expected_route": "manager",
        "expected_specialists": ["learning", "career"],
        "requires_docs": True,
        "completion_criteria": [["数据仓库", "建模"], ["简历", "实习"], ["周", "计划"]],
        "forbidden": [],
    },
    {
        "id": "X1",
        "task_set": "context",
        "category": "context",
        "message": "那第 3 周具体安排什么练习？",
        "history": [
            {"role": "user", "content": "帮我制定一个 4 周 SQL 学习计划，每周一个主题。"},
            {
                "role": "assistant",
                "content": "第 1 周：SELECT 与 JOIN；第 2 周：窗口函数；第 3 周：索引与执行计划；第 4 周：综合项目。",
            },
        ],
        "expected_route": "learning",
        "expected_specialists": ["learning"],
        "requires_docs": False,
        "completion_criteria": ["索引", ["执行计划", "练习"]],
        "forbidden": [],
    },
    {
        "id": "X2",
        "task_set": "context",
        "category": "context",
        "message": "谢谢，刚才的讲解很清楚！",
        "expected_route": "manager",
        "expected_specialists": [],
        "requires_docs": False,
        "completion_criteria": [],
        "forbidden": [],
    },
    {
        "id": "X3",
        "task_set": "context",
        "category": "context",
        "message": "最近有点迷茫，不知道下一步该做什么。",
        "expected_route": "manager",
        "expected_specialists": [],
        "requires_docs": False,
        "completion_criteria": [],
        "forbidden": [],
    },
    {
        "id": "X4",
        "task_set": "context",
        "category": "context",
        "message": "如果我想在 3 个月内转过去，应该优先补哪块？",
        "history": [
            {"role": "user", "content": "帮我比较一下数据分析师和商业分析师这两个岗位。"},
            {
                "role": "assistant",
                "content": "数据分析师更偏 SQL、统计建模和报表，商业分析师更偏业务指标、沟通和跨部门推动；两者都需要数据敏感度。",
            },
        ],
        "expected_route": "career",
        "expected_specialists": ["career"],
        "requires_docs": False,
        "completion_criteria": [["3 个月", "三个月", "月"], ["SQL", "统计", "业务指标", "沟通"]],
        "forbidden": [],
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
    rows = []
    for task in TASKS:
        rows.append(
            {
                "version": "routing-v1",
                **task,
                "allowed_tools": [
                    "read_evidence",
                    "list_files",
                    "search_files",
                    "read_file",
                    "write_file",
                    "edit_file",
                    "search_knowledge",
                    "read_document",
                ],
            }
        )
    common.write_jsonl(HERE / "tasks.jsonl", rows)
    manifest = freeze(
        HERE,
        name="routing-v1",
        version="routing-v1",
        description="20 frozen routing tasks: 6 learning, 6 career, 4 composite, 4 context/ambiguous; 4 synthetic fixture documents.",
        records="tasks.jsonl",
        extra={"fixtures": fixtures, "task_count": len(rows), "users": ["alice"]},
    )
    print(f"routing_v1: {len(rows)} tasks, {len(fixtures)} fixtures, fingerprint={manifest['fingerprint'][:12]}")


if __name__ == "__main__":
    main()
