"""Unified accounting for group F and the historical Mem0 groups.

Only real provider usage is summed. Token estimates require the frozen Qwen2.5
tokenizer from the experiment README; without it, character counts remain.
"""

import json
import sys
from pathlib import Path
from statistics import mean

import metrics
from replay import DOWNSTREAM, cases


def rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


def usage(value):
    return {
        "prompt_tokens": value["input_tokens"],
        "completion_tokens": value["output_tokens"],
        "total_tokens": value["total_tokens"],
    }


def estimate(text):
    return metrics.estimate(text) if metrics.TOKENIZER else None


def final_files(folder, user):
    profile = (folder / f"F_{user}_profile.md").read_text(encoding="utf8")
    progress = (folder / f"F_{user}_progress.md").read_text(encoding="utf8")
    return profile, progress


def file_group(folder):
    update_usage = []
    update_ms = []
    answer_usage = []
    answer_ms = []
    read_tokens = []
    users = sorted(cases())
    for user in users:
        for event in rows(folder / f"F_{user}.jsonl"):
            if event["op"] != "update":
                continue
            update_usage.append(usage(event["usage"]))
            update_ms.append(event["update"]["ms"])
        answers = json.loads(
            (folder / f"F_{user}.json").read_text(encoding="utf8")
        )
        for key in DOWNSTREAM:
            answer_usage.append(answers[key]["usage"])
            answer_ms.append(answers[key]["ms"])
        profile, progress = final_files(folder, user)
        memory = json.dumps([profile, progress], ensure_ascii=False)
        read_tokens.extend([estimate(memory)] * len(DOWNSTREAM))
    files = [final_files(folder, user) for user in users]
    chars = [len(profile) + len(progress) for profile, progress in files]
    tokens = [estimate(profile + progress) for profile, progress in files]
    updates = metrics.cost("qwen-flash", update_usage)
    answers = metrics.cost("qwen-plus", answer_usage)
    result = dict(
        group="F",
        updates=len(update_usage),
        update_llm=updates,
        answer=answers,
        read_tokens_each=mean(read_tokens) if read_tokens[0] is not None else None,
        read_tokens_total=sum(read_tokens) if read_tokens[0] is not None else None,
        cumulative_tokens=updates["total"] + answers["total"],
        yuan=round((updates["actual"] or updates["full"]) + (answers["actual"] or answers["full"]), 7),
        update_ms=metrics.quant(update_ms),
        answer_ms=metrics.quant(answer_ms),
        file_chars=[round(mean(chars)), min(chars), max(chars)],
        file_tokens=[round(mean(tokens)), min(tokens), max(tokens)]
        if tokens[0] is not None
        else None,
        users=users,
    )
    return result


def history_group(folder, group):
    update_usage = []
    read_tokens = []
    answer_usage = []
    for user in sorted(cases()):
        events = rows(folder / f"{group}_{user}.jsonl")
        for event in events:
            if event["op"] == "add":
                update_usage.extend(
                    item["usage"] for item in event.get("http", []) if item["kind"] == "llm"
                )
        answers = json.loads(
            (folder / f"{group}_{user}.json").read_text(encoding="utf8")
        )
        answer_usage.extend(answers[key]["usage"] for key in DOWNSTREAM)
        finals = {event["key"]: event["items"] for event in events if event["op"] == "final"}
        for key in DOWNSTREAM:
            texts = [text for _, text in finals[key]]
            read_tokens.append(estimate(json.dumps(texts, ensure_ascii=False)))
    model = "qwen-flash" if group in ("B", "C", "D") else "qwen-plus"
    updates = metrics.cost(model, update_usage)
    answers = metrics.cost("qwen-plus", answer_usage)
    return dict(
        group=group,
        updates=len(update_usage),
        update_llm=updates,
        answer=answers,
        read_tokens_each=mean(read_tokens) if read_tokens[0] is not None else None,
        read_tokens_total=sum(read_tokens) if read_tokens[0] is not None else None,
        cumulative_tokens=updates["total"] + answers["total"],
        yuan=round((updates["actual"] or updates["full"]) + (answers["actual"] or answers["full"]), 7),
    )


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    if len(sys.argv) > 2:
        from tokenizers import Tokenizer

        metrics.TOKENIZER = Tokenizer.from_file(sys.argv[2])
    summary = file_group(folder)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    (folder / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf8"
    )
    if len(sys.argv) > 3:
        history = Path(sys.argv[3])
        values = {g: history_group(history, g) for g in ("A0", "A1", "B", "C", "D", "E")}
        target = folder / "history.json"
        target.write_text(json.dumps(values, ensure_ascii=False, indent=1), encoding="utf8")
        for group, value in values.items():
            print(group, json.dumps(value, ensure_ascii=False))
