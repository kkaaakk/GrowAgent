"""Offline consistency checks. Pass the replay folder to verify labels and exact input."""

import hashlib
import json
import sys
from pathlib import Path

from evaluate import read
from lab import BASE, GROUPS
from replay import CASES, DOWNSTREAM, cases, messages
from score import report

HERE = Path(__file__).parent
SHA = "6a3b01976224228b85442f6a447ba668c347ba5b724988e2c615da1fa94e7c01"


def check(folder, audit):
    from mem0.configs.prompts import ADDITIVE_EXTRACTION_PROMPT
    from mem0.memory.utils import parse_messages

    for a in read(audit):
        stem = folder / a["key"]
        group, user = a["key"].split("_")
        source = cases()[user]
        events = read(stem.with_suffix(".jsonl"))
        indexes = {}
        texts = []
        turns = []
        next_turn = 1
        for event in events:
            n = event["turn"]
            assert "error" not in event and event["uid"].endswith(
                "_" + group.lower() + "_" + user
            )
            if event["op"] == "add":
                assert next_turn == event["first"] and n == min(
                    next_turn + GROUPS[group][2] - 1, 10 if n <= 10 else 20
                )
                batch = messages(source[next_turn - 1 : n], group)
                next_turn = n + 1
                if group == "E":
                    assert [t for _, t in event["items"]] == [
                        m["content"] for m in batch
                    ]
                else:
                    (llm,) = [h for h in event["http"] if h["kind"] == "llm"]
                    parts = llm["parts"]
                    assert parts["system"] == ADDITIVE_EXTRACTION_PROMPT
                    assert (
                        parts["New Messages"].split("\n", 1)[1].strip()
                        == parse_messages(batch).strip()
                    )
                    assert (
                        parts["Custom Instructions"].split("\n", 1)[1].strip()
                        == GROUPS[group][1]
                    )
                for mid, text in event["items"]:
                    assert mid not in indexes
                    texts.append(text)
                    turns.append(n)
                    indexes[mid] = len(texts)
            else:
                q = event.get("key", str(n))
                assert [indexes[mid] for mid, _ in event["items"]] == a["ranks"][q]
        assert next_turn == 21 and turns == a["turns"]
        answers = json.loads(stem.with_suffix(".json").read_text(encoding="utf8"))
        payload = json.dumps(
            [texts, [answers[k]["result"] for k in DOWNSTREAM]], ensure_ascii=False
        ).encode()
        assert hashlib.sha256(payload).hexdigest() == a["digest"]


if __name__ == "__main__":
    assert hashlib.sha256(CASES.read_text(encoding="utf8").encode()).hexdigest() == SHA
    assert BASE in Path("experiments/memory/lab.py").read_text(encoding="utf8")
    audit = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE / "audit.jsonl"
    report(audit)
    if len(sys.argv) > 1:
        check(Path(sys.argv[1]), audit)
    print("OK")
