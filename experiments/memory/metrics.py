"""Read-only accounting. CNY per million, Beijing, non-thinking, 2026-12-16."""

import json
import math
import sys
from collections import Counter
from functools import lru_cache
from pathlib import Path
from statistics import mean

PRICES = {"qwen-plus": (0.8, 0.16, 2), "qwen-flash": (0.15, 0.03, 1.5)}
TOKENIZER = None


def lines(f):
    return [json.loads(s) for s in f.read_text(encoding="utf8").splitlines()]


def quant(values):
    a = sorted(values)
    return [round(a[math.ceil(len(a) * q) - 1]) for q in (0.5, 0.95)] if a else None


def cost(model, calls):
    price, cache, output = PRICES[model]
    assert all(u["prompt_tokens"] <= 128000 for u in calls)
    inp = sum(u["prompt_tokens"] for u in calls)
    out = sum(u["completion_tokens"] for u in calls)
    total = sum(u["total_tokens"] for u in calls)
    assert inp + out == total
    hits = [(u.get("prompt_tokens_details") or {}).get("cached_tokens") for u in calls]
    cached = sum(hits) if None not in hits else None
    full = (inp * price + out * output) / 1e6
    actual = full - (price - cache) * cached / 1e6 if cached is not None else None
    return dict(
        n=len(calls),
        inp=inp,
        out=out,
        total=total,
        cached=cached,
        hit_calls=sum(bool(x) for x in hits) if cached is not None else None,
        rate=round(cached / inp, 5) if inp and cached is not None else None,
        full=round(full, 7),
        actual=round(actual, 7) if actual is not None else None,
    )


@lru_cache(maxsize=8192)
def estimate(text):
    return len(TOKENIZER.encode(text, add_special_tokens=False).ids)


def summarize(rows):
    adds = [r for r in rows if r["op"] == "add"]
    others = [r for r in rows if r["op"] != "add"]
    assert not any("error" in r for r in rows)
    group = rows[0]["group"]
    for r in rows:
        assert sum(h["kind"] == "llm" for h in r["http"]) == int(
            r["op"] == "add" and group != "E"
        )
    llm = [h for r in rows for h in r["http"] if h["kind"] == "llm"]
    assert all(h.get("usage") for h in llm)
    c = cost(llm[0]["model"] if llm else "qwen-plus", [h["usage"] for h in llm])
    emb = [h for r in rows for h in r["http"] if h["kind"] == "embed"]
    known = [
        h["usage"]["total_tokens"]
        for h in emb
        if (h.get("usage") or {}).get("total_tokens") is not None
    ]
    e = dict(
        calls=len(emb),
        items=sum(len(h["chars"]) for h in emb),
        chars=sum(sum(h["chars"]) for h in emb),
        tokens_known=sum(known) if known else None,
        unknown=len(emb) - len(known),
        search_calls=sum(len(r["http"]) for r in others),
        failures=sum(h["status"] != 200 for h in emb),
    )
    result = dict(
        llm=c,
        embedding=e,
        adds=len(adds),
        new=sum(len(r["items"]) for r in adds),
        raw=sum(len(json.loads(h["output"])["memory"]) for h in llm),
        per_turn=round(c["total"] / sum(r["turn"] - r["first"] + 1 for r in adds), 2)
        if "first" in adds[0]
        else None,
        yuan_known=round(c["actual"] + sum(known) * 0.5 / 1e6, 7)
        if known and c["actual"] is not None
        else None,
        add_ms=quant(r["ms"] for r in adds),
        extract_ms=quant(
            t for r in adds for k, t in r["stages"] if k == "llm.generate_response"
        ),
        search_ms=quant(r["ms"] for r in others),
    )
    for op, records in [("add", adds), ("search", others)]:
        stages = Counter()
        for r in records:
            for k, t in r["stages"]:
                stages[k] += t
        stages["remaining"] = sum(r["ms"] for r in records) - sum(stages.values())
        result[op + "_mean_ms"] = {
            k: round(v / len(records), 2) for k, v in stages.items()
        }
    if TOKENIZER and llm:
        parts = {k: [h["parts"][k] for h in llm] for k in llm[0]["parts"]}
        result["parts"] = {
            k: [round(mean(map(len, v)), 2), round(mean(map(estimate, v)), 2)]
            for k, v in parts.items()
        }
        result["system_share"] = round(
            sum(map(estimate, parts["system"])) / c["inp"], 5
        )
    return result


def measure_replay(folder):
    for group in ("A0", "A1", "B", "C", "D", "E"):
        rows = []
        answers = []
        for u in range(1, 6):
            path = folder / f"{group}_u{u}.jsonl"
            user = lines(path)
            spans = [
                n
                for r in user
                if r["op"] == "add"
                for n in range(r["first"], r["turn"] + 1)
            ]
            assert (
                spans == list(range(1, 21))
                and sum(r["op"] != "add" for r in user) == 15
            )
            rows.extend(user)
            if path.with_suffix(".json").exists():
                data = json.loads(path.with_suffix(".json").read_text(encoding="utf8"))
                answers.extend(
                    data[k]["usage"]
                    for k in ("background", "career", "recent", "project", "unknown")
                )
        result = summarize(rows)
        if answers:
            assert len(answers) == 25
            result["answers"] = cost("qwen-plus", answers)
        print(group, json.dumps(result))
        if TOKENIZER:
            with (folder / f"{group}.parts.jsonl").open("w", encoding="utf8") as fp:
                for r in rows:
                    for h in r["http"]:
                        if h["kind"] == "llm":
                            print(
                                json.dumps(
                                    [
                                        r["uid"],
                                        r["turn"],
                                        {
                                            k: [len(v), estimate(v)]
                                            for k, v in h["parts"].items()
                                        },
                                    ]
                                ),
                                file=fp,
                            )


def latency(folder):
    data = lines(folder / "timings.jsonl")
    for g in ("A1", "E"):
        for m in ("wait", "queue"):
            runs = [r for r in data if r["group"] == g and r["mode"] == m]
            assert len(runs) == 4
            rows = [a for r in runs for a in r["rows"]]
            events = lines(next(folder.glob(f"*_{g.lower()}_{m}.jsonl")))
            assert len(events) == 40
            api = summarize(events)
            print(g, m, api["llm"], api["embedding"], api["yuan_known"])
            for stream in (False, True):
                clocks = [r["times"] for r in rows if r["stream"] == stream]
                print(
                    "SSE" if stream else "HTTP",
                    {k: quant(t[k] for t in clocks) for k in clocks[0]},
                    "write after end",
                    quant(t["written"] - t["end"] for t in clocks),
                )
            print(
                {
                    k: [r[k] for r in runs]
                    for k in (
                        "immediate",
                        "same",
                        "fresh",
                        "settled",
                        "pending",
                        "peak",
                    )
                },
                "waiting peak",
                max(r["queued"] for r in rows),
                "queue_ms",
                quant(r["times"]["started"] - r["times"]["committed_by"] for r in rows),
            )


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    if (folder / "timings.jsonl").exists():
        latency(folder)
    else:
        if len(sys.argv) > 2:
            from tokenizers import Tokenizer

            TOKENIZER = Tokenizer.from_file(sys.argv[2])
        measure_replay(folder)
