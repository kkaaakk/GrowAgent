"""Label and score the final Markdown memory of group F.

The fact tags and conflict pairs are the same frozen rules used by score.py.
There is no retrieval ranking because both files are loaded in full.
"""

import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path
from statistics import mean

from replay import DOWNSTREAM
from score import CONFLICTS, GOLD, tags

HEADING = re.compile(r"^#{1,6}\s")


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


def lines(folder, user):
    result = []
    for suffix in ("profile", "progress"):
        text = (folder / f"F_{user}_{suffix}.md").read_text(encoding="utf8")
        result.extend(
            line.strip()
            for line in text.splitlines()
            if line.strip() and not HEADING.match(line.strip())
        )
    return result


def answers(folder, user):
    data = json.loads((folder / f"F_{user}.json").read_text(encoding="utf8"))
    return [data[key]["result"] for key in DOWNSTREAM]


def export(folder):
    target = folder / "audit_file.jsonl"
    with (
        target.open("x", encoding="utf8") as stream,
        (folder / "review_file.txt").open("w", encoding="utf8") as review,
    ):
        for user in sorted(
            path.stem.split("_", 1)[1] for path in folder.glob("F_u*.json")
        ):
            texts, output = lines(folder, user), answers(folder, user)
            print("F_" + user, file=review)
            for number, text in enumerate(texts, 1):
                print(number, text, file=review)
            for key, value in zip(DOWNSTREAM, output):
                print(key, value, file=review)
            payload = json.dumps([texts, output], ensure_ascii=False).encode()
            print(
                json.dumps(
                    dict(
                        key="F_" + user,
                        digest=hashlib.sha256(payload).hexdigest(),
                        turns=[20] * len(texts),
                        facts=" ".join("?" for _ in texts),
                        answers="?????",
                    ),
                    separators=(",", ":"),
                ),
                file=stream,
            )


def quality(rows):
    c = Counter()
    known = set()
    clean = set()
    by_question = {q: [] for q in DOWNSTREAM}
    for row in rows:
        labels = row["facts"].split()
        assert len(labels) == len(row["turns"]) and len(row["answers"]) == 5
        line_tags = []
        for value in labels:
            hit = tags(value)
            assert hit <= GOLD and all(i <= 20 for i in hit)
            line_tags.append(hit)
            error = value.endswith(("!", "*"))
            c["n"] += 1
            c["precise"] += bool(hit) and not error
            c["inference"] += error
            c["mastery"] += value.endswith("*")
            c["redundant"] += bool(hit) and hit <= known
            known.update(hit)
            if not error:
                c["effective"] += bool(hit - clean)
                clean.update(hit)
        c["clean_facts"] += len(clean)
        c["clean_questions"] += len(clean & {3, 4, 5, 18})
        c["covered"] += len(known)
        c["questions"] += len(known & {3, 4, 5, 18})
        for old, new in CONFLICTS.values():
            found = set().union(*line_tags)
            stale = any(old in value and new not in value for value in line_tags)
            if stale:
                c["old"] += 1
                c["both" if new in found else "old_only"] += 1
        for question, value in zip(DOWNSTREAM, row["answers"]):
            c[question] += value == "1"
            c["answer_errors"] += value in "me"
            c["linked"] += value == "m"
            by_question[question].append(value == "1")
    precision = c["precise"] / c["n"]
    coverage = c["covered"] / (len(GOLD) * len(rows))
    print(
        "P/R/F1/err/dup",
        *[
            round(value, 4)
            for value in (
                precision,
                coverage,
                2 * precision * coverage / (precision + coverage),
                c["inference"] / c["n"],
                c["redundant"] / c["n"],
            )
        ],
    )
    print(dict(c))
    print(
        "answers",
        {key: round(mean(value), 3) for key, value in by_question.items()},
    )


def report(path):
    data = read(path)
    users = sorted({row["key"] for row in data})
    assert len(users) == 5
    for user in users:
        print(user)
        quality([row for row in data if row["key"] == user])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "export":
        export(Path(sys.argv[2]))
    else:
        report(Path(sys.argv[1]))
