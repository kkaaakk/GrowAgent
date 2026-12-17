"""Group F: qwen-flash maintains Markdown memory; answers load both files in full.

Fixed dataset, questions and answer model are shared with the historical A-E
replay. Raw events are written next to this script's result folder, never to
the production workspace.
"""

import asyncio
import hashlib
import json
import secrets
from pathlib import Path
from time import perf_counter

from evaluate import ANSWER, ask
from replay import DOWNSTREAM, FINAL, LIVE, cases

from por import models
from por.config import Settings
from por.harness import RunMemory
from por.memory import SYSTEM, FileMemory
from por.workspace import Workspace

HERE = Path(__file__).parent
RESULTS = HERE / "results"
CASES = HERE / "cases.txt"


def build_settings(folder):
    return Settings(
        provider="dashscope",
        model="qwen-plus",
        memory_model="qwen-flash",
        workspace_dir=str(folder / "workspaces"),
        recent_turns=4,
    )


def history(rows):
    return [
        dict(role=role, content=content)
        for user, answer, _ in rows
        for role, content in (("user", user), ("assistant", answer))
    ]


def snapshot(settings, uid):
    space = Workspace.get(settings).user(uid)
    value = space.memory()
    return value["profile"]["text"], value["progress"]["text"]


async def one(folder, uid, rows):
    config = build_settings(folder)
    memory = FileMemory()
    events = folder / f"F_{uid}.jsonl"
    answers = {}
    for turn, (user, assistant, _) in enumerate(rows, 1):
        run = RunMemory(
            f"f_{uid}_{turn}",
            config,
            uid,
            "s1" if turn <= 10 else "s2",
        )
        stats = {}
        await memory.update(run, user, assistant, history(rows[: turn - 1]), stats)
        usage = await run.budget.finish()
        profile, progress = snapshot(config, uid)
        row = dict(
            uid=uid,
            turn=turn,
            session=1 if turn <= 10 else 2,
            op="update",
            user=user,
            update=stats.get("update"),
            usage={
                key: usage.get(key)
                for key in ("input_tokens", "output_tokens", "total_tokens")
            },
            receipts=usage["receipts"],
            profile_chars=len(profile),
            progress_chars=len(progress),
        )
        with events.open("a", encoding="utf8") as stream:
            print(json.dumps(row, ensure_ascii=False), file=stream)
        if turn in LIVE:
            live = dict(
                uid=uid,
                turn=turn,
                session=row["session"],
                op="live",
                question=LIVE[turn][0],
                profile=profile,
                progress=progress,
            )
            with events.open("a", encoding="utf8") as stream:
                print(json.dumps(live, ensure_ascii=False), file=stream)
        print("F", uid, turn, stats.get("update", {}).get("status"), flush=True)

    profile, progress = snapshot(config, uid)
    async with models.model_client(config) as client:
        for key in DOWNSTREAM:
            question = FINAL[key][0]
            started = perf_counter()
            answer = await ask(
                client, ANSWER, dict(问题=question, 记忆=[profile, progress])
            )
            answer["ms"] = round((perf_counter() - started) * 1000)
            answers[key] = answer
    (folder / f"F_{uid}.json").write_text(
        json.dumps(answers, ensure_ascii=False, indent=1), encoding="utf8"
    )
    (folder / f"F_{uid}_profile.md").write_text(profile, encoding="utf8")
    (folder / f"F_{uid}_progress.md").write_text(progress, encoding="utf8")
    print("answers", uid, flush=True)


async def main():
    folder = RESULTS / ("file-" + secrets.token_hex(5))
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(
        json.dumps(
            dict(
                dataset=hashlib.sha256(CASES.read_text(encoding="utf8").encode()).hexdigest(),
                cases=list(cases()),
                users=sorted(cases()),
                turns=20,
                memory_model="qwen-flash",
                answer_model="qwen-plus",
                prompt_sha256=hashlib.sha256(SYSTEM.encode()).hexdigest(),
                workspace="workspaces",
            ),
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf8",
    )
    print(folder, flush=True)
    rows = cases()
    await asyncio.gather(*(one(folder, uid, rows[uid]) for uid in sorted(rows)))
    print(folder, flush=True)


if __name__ == "__main__":
    asyncio.run(main())
