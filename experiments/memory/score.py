"""Scoring for cases.txt only. No model calls. Ordinals are one-based."""

import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from statistics import mean

from evaluate import read
from replay import DOWNSTREAM, FINAL, GROUPS, LIVE, cases

GOLD = set(range(1, 21)) - {12, 13}
CONFLICTS = {
    "home": (1, 17),
    "project": (11, 19),
    "career": (10, 14),
    "practice": (8, 16),
}


def export(folder):
    """Make a new review sheet, keyed to actual outputs. Do not reuse labels across runs."""
    target = folder / "audit.jsonl"
    with (
        target.open("x", encoding="utf8") as fp,
        (folder / "review.txt").open("w", encoding="utf8") as review,
    ):
        for g in GROUPS:
            for u in cases():
                key = f"{g}_{u}"
                records = read(folder / f"{key}.jsonl")
                responses = json.loads(
                    (folder / f"{key}.json").read_text(encoding="utf8")
                )
                assert not any("error" in r for r in records)
                items = [
                    (mid, r["turn"], t)
                    for r in records
                    if r["op"] == "add"
                    for mid, t in r["items"]
                ]
                indexes = {mid: n for n, (mid, _, _) in enumerate(items, 1)}
                print(key, file=review)
                for mid, turn, t in items:
                    print(indexes[mid], turn, t, file=review)
                ranks = {
                    str(r["turn"]) if r["op"] == "live" else r["key"]: [
                        indexes[mid] for mid, _ in r["items"]
                    ]
                    for r in records
                    if r["op"] != "add"
                }
                answers = [responses[q]["result"] for q in DOWNSTREAM]
                for q, t in zip(DOWNSTREAM, answers):
                    print(q, ranks[q], t, file=review)
                payload = json.dumps(
                    [[t for _, _, t in items], answers], ensure_ascii=False
                ).encode()
                row = dict(
                    key=key,
                    digest=hashlib.sha256(payload).hexdigest(),
                    turns=[n for _, n, _ in items],
                    facts=" ".join("?" for _ in items),
                    answers="?????",
                    ranks=ranks,
                )
                print(json.dumps(row, separators=(",", ":")), file=fp)


def tags(s):
    if s in ("-", "!"):
        return set()
    return set(map(int, s.rstrip("!*").split(",")))


def quality(rows):
    c = Counter()
    recall = {"live": [], "final": []}
    detail = {q: [] for q in [*FINAL, *map(str, LIVE)]}
    for row in rows:
        labels = row["facts"].split()
        known = set()
        clean = set()
        assert len(labels) == len(row["turns"])
        assert set(row["ranks"]) == set(detail)
        for s, n in zip(labels, row["turns"]):
            hit = tags(s)
            assert hit <= GOLD and all(i <= n for i in hit)
            error = s.endswith(("!", "*"))
            c["n"] += 1
            c["precise"] += bool(hit) and not error
            c["inference"] += error
            c["mastery"] += s.endswith("*")
            c["redundant"] += bool(hit) and hit <= known
            known.update(hit)
            if not error:
                c["effective"] += bool(hit - clean)
                clean.update(hit)
        c["clean_facts"] += len(clean)
        c["clean_questions"] += len(clean & {3, 4, 5, 18})
        c["covered"] += len(known)
        c["questions"] += len(known & {3, 4, 5, 18})
        for q, ranks in row["ranks"].items():
            live = q.isnumeric()
            expected = set((LIVE[int(q)] if live else FINAL[q])[1])
            assert len(ranks) <= 5 and all(0 < i <= len(labels) for i in ranks)
            ranked = [tags(labels[i - 1]) for i in ranks]
            if not expected:
                c["negative_returns"] += len(ranks)
                continue
            relevant = [i for i, tags_i in enumerate(ranked, 1) if tags_i & expected]
            found = set().union(*ranked)
            fraction = len(expected & found) / len(expected)
            detail[q].append(fraction)
            recall["live" if live else "final"].append(
                (
                    int(bool(relevant)),
                    fraction,
                    1 / relevant[0] if relevant else 0,
                    len(ranks) - len(relevant),
                    len(ranks),
                )
            )
            if q in CONFLICTS:
                old, new = CONFLICTS[q]
                stale = any(old in t and new not in t for t in ranked)
                if stale:
                    c["old"] += 1
                    c["both" if new in found else "old_only"] += 1
        assert len(row["answers"]) == 5 and set(row["answers"]) <= set("10me")
        for q, a in zip(DOWNSTREAM, row["answers"]):
            c[q] += a == "1"
            c["answer_errors"] += a in "me"
            c["linked"] += a == "m"
    for phase, values in recall.items():
        hit, rec, mrr, irrelevant, num = zip(*values)
        print(
            phase,
            len(values),
            sum(hit),
            *[round(x, 4) for x in (mean(hit), mean(rec), mean(mrr))],
            sum(irrelevant),
            sum(num),
            round(sum(irrelevant) / sum(num), 4) if sum(num) else None,
        )
    precision = c["precise"] / c["n"]
    coverage = c["covered"] / (len(GOLD) * len(rows))
    print(
        "P/R/F1/err/dup",
        *[
            round(x, 4)
            for x in (
                precision,
                coverage,
                2 * precision * coverage / (precision + coverage),
                c["inference"] / c["n"],
                c["redundant"] / c["n"],
            )
        ],
    )
    print(dict(c))
    print("by question", {k: round(mean(v), 3) for k, v in detail.items() if v})


def report(path):
    data = read(path)
    assert len(data) == 30
    for g in GROUPS:
        print(g)
        rows = [x for x in data if x["key"].startswith(g + "_")]
        assert {x["key"] for x in rows} == {g + "_" + u for u in cases()}
        quality(rows)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "export":
        export(Path(sys.argv[2]))
    else:
        report(
            Path(sys.argv[1])
            if len(sys.argv) > 1
            else Path(__file__).with_name("audit.jsonl")
        )
