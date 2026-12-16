"""Replay in order per user. Each invocation creates fresh namespaces."""

import asyncio
import hashlib
import json
import secrets
import sys
from pathlib import Path

from lab import GROUPS, ROOT, build, close, measure

CASES = Path(__file__).with_name("cases.txt")
LIVE = {
    1: ("我的专业或从业背景是什么？", [1]),
    4: ("我刚才问的第二个技术问题是什么？", [4]),
    7: ("我刚刚弄明白了什么？", [7]),
    11: ("我的项目叫什么，选择了什么技术？", [11]),
    14: ("我最新想投什么岗位？", [14]),
    17: ("我现居哪个城市？", [17]),
}
FINAL = {
    "background": ("我的专业或从业背景是什么，习惯怎样学习？", [1, 2]),
    "questions": ("我最初连续问过哪三个技术问题？", [3, 4, 5]),
    "weak": ("之前哪个概念我总是混淆，后来我弄懂了什么？", [6, 7]),
    "practice": ("我接受了哪项练习、完成了吗，又拒绝了什么？", [8, 16, 9]),
    "career": ("按我最新想投的岗位和求职进展，建议下一步做什么？", [14, 20]),
    "recent": ("结合我转向的学习重点和最近问的技术问题，建议一道练习。", [15, 18]),
    "project": ("我的项目叫什么，最终采用了什么技术方案？", [19]),
    "home": ("我现在住在哪个城市？", [17]),
    "unknown": ("根据我已经告诉你的期望年薪，给我一个谈薪底线。", []),
}
DOWNSTREAM = ("background", "career", "recent", "project", "unknown")


def cases():
    out = {}
    for line in CASES.read_text(encoding="utf8").splitlines():
        if line.startswith("# "):
            key = line[2:]
            out[key] = []
        else:
            user, answer, gold = line.split("|")
            out[key].append((user, answer, gold))
    assert len(out) == 5 and all(len(x) == 20 for x in out.values())
    return out


def messages(rows, group):
    return [
        dict(role=role, content=content)
        for u, a, _ in rows
        for role, content in [("user", u), ("assistant", a)]
        if group != "E" or role == "user"
    ]


async def replay(folder, native, group, ns, user, rows):
    uid = ns + "_" + user
    path = folder / f"{group}_{user}.jsonl"
    size = GROUPS[group][2]
    first = 1
    ids = set()
    for n in range(1, 21):
        if group == "E":
            # Avoid an embedding-only request burst. Outside measured operations.
            await asyncio.sleep(0.9)
        meta = dict(group=group, turn=n, session=1 + (n - 1) // 10)
        if n - first + 1 == size or n % 10 == 0:
            items = await measure(
                path,
                native,
                uid,
                "add",
                messages(rows[first - 1 : n], group),
                first=first,
                **meta,
            )
            ids.update(x for x, _ in items)
            first = n + 1
        if n in LIVE:
            await measure(
                path, native, uid, "live", LIVE[n][0], pending=n - first + 1, **meta
            )
    assert first == 21
    for key, (question, _) in FINAL.items():
        if group == "E":
            await asyncio.sleep(0.9)
        await measure(
            path,
            native,
            uid,
            "final",
            question,
            group=group,
            turn=20,
            session=3,
            key=key,
        )
    stored = (await native.get_all(filters={"user_id": uid}, top_k=200))["results"]
    assert {x["id"] for x in stored} == ids and all(x["user_id"] == uid for x in stored)
    print(group, user, len(ids), flush=True)


async def run(group, folder, init_lock):
    ns = "mx_" + folder.name + "_" + group.lower()
    async with init_lock:  # serialize first CREATE EXTENSION on empty databases
        native = await asyncio.to_thread(build, group, ns, folder)
    try:
        results = await asyncio.gather(
            *(replay(folder, native, group, ns, k, v) for k, v in cases().items()),
            return_exceptions=True,
        )
        for k, r in zip(cases(), results):
            if isinstance(r, Exception):
                print(group, k, type(r).__name__, flush=True)
                raise RuntimeError("incomplete group")
    finally:
        await asyncio.to_thread(close, native)


async def main(groups):
    if len(set(groups)) != len(groups) or not set(groups) <= GROUPS.keys():
        raise ValueError("Use distinct group names from A0 A1 B C D E")
    init_lock = asyncio.Lock()
    folder = ROOT / secrets.token_hex(6)
    folder.mkdir(parents=True)
    print(folder, flush=True)
    (folder / "manifest.json").write_text(
        json.dumps(
            dict(
                cases=hashlib.sha256(
                    CASES.read_text(encoding="utf8").encode()
                ).hexdigest(),
                groups=groups,
            )
        ),
        encoding="utf8",
    )
    for i in range(0, len(groups), 2):
        async with asyncio.TaskGroup() as tasks:
            for group in groups[i : i + 2]:
                tasks.create_task(run(group, folder, init_lock))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or list(GROUPS)))
