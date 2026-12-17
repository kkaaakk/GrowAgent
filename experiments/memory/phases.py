"""Single-user, line-level diagnostic. Timing boundaries for the installed 2.2.1 only."""

import asyncio
import secrets
import sys
import time

from lab import ROOT, build, close, measure
from replay import cases, messages

ADD = {
    2603: "history",
    2608: "retrieve",
    2619: "prompt",
    2641: "llm",
    2657: "parse",
    2675: "embed_facts",
    2688: "cpu_hash",
    2727: "insert",
    2760: "log",
    2785: "entity",
    2888: "save",
    2890: "format",
    2901: "end",
}
SEARCH = {
    3335: "preprocess",
    3339: "embed",
    3342: "semantic",
    3348: "keyword",
    3353: "normalize",
    3363: "entity",
    3368: "candidates",
    3381: "rank",
    3391: "format",
    3431: "end",
}


async def profile(fn, markers, coro):
    times = {}

    def line(frame, event, arg):
        n = frame.f_lineno
        if event == "line" and n in markers:
            times.setdefault(markers[n], time.perf_counter())
        return line

    def enter(frame, event, arg):
        if frame.f_code is fn.__code__:
            return line

    previous = sys.gettrace()
    sys.settrace(enter)
    try:
        await coro
    finally:
        sys.settrace(previous)
    visits = list(times.items())
    print(
        {
            k: round((end - start) * 1000, 3)
            for (k, start), (_, end) in zip(visits, visits[1:])
        }
    )


async def main():
    ns = "mx_detail_" + secrets.token_hex(5)
    folder = ROOT / ns
    folder.mkdir(parents=True)
    native = build("C", ns, folder)
    try:
        path = folder / "trace.jsonl"
        for start in (0, 3):
            batch = messages(cases()["u1"][start : start + 3], "C")
            await profile(
                native._add_to_vector_store,
                ADD,
                measure(path, native, ns, "add", batch, group="C"),
            )
        await profile(
            native._search_vector_store,
            SEARCH,
            measure(path, native, ns, "search", "我的学习偏好是什么？", group="C"),
        )
    finally:
        close(native)


if __name__ == "__main__":
    asyncio.run(main())
