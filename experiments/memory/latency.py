"""Loopback HTTP and SSE with the real GrowAgent and a process-local memory adapter."""

import asyncio
import json
import os
import secrets
import socket
import time
from uuid import uuid4

import httpx
import uvicorn
from lab import ROOT, build, close, measure, ms
from replay import messages

from por.api import app

PROJECTS = ["海盐", "麦穗", "纸鸢", "灯塔"]
QUERY = "上轮告诉你的项目代号是什么？只答代号，不知道就说未知。"


class Writer:
    def __init__(self, group, mode, folder, ns):
        self.group, self.mode = group, mode
        self.path = folder / f"{ns}.jsonl"
        self.native = build(group, ns, folder)
        self.rows = {}
        self.queue = asyncio.Queue(maxsize=4)
        self.worker = asyncio.create_task(self.drain())
        self.peak = 0
        self.busy = 0
        self.failed = []

    async def drain(self):
        while True:
            job = await self.queue.get()
            try:
                if job is None:
                    return
                await self.write(*job)
            finally:
                self.queue.task_done()

    async def write(self, row, uid, batch):
        self.busy += 1
        self.peak = max(self.peak, self.busy + self.queue.qsize())
        row["started"] = time.perf_counter()
        try:
            row["added"] = await measure(
                self.path,
                self.native,
                uid,
                "add",
                batch,
                group=self.group,
                rid=row["rid"],
            )
        except Exception as error:
            self.failed.append(type(error).__name__)
        finally:
            self.busy -= 1
            row["written"] = time.perf_counter()

    async def search(self, uid, text, rid):
        return await measure(
            self.path, self.native, uid, "search", text, group=self.group, rid=rid
        )

    async def load(self, run, message=None):
        rid, uid = run.run_id, run.user_id
        refs = await self.search(uid, message, rid)
        self.rows[rid] = dict(
            rid=rid, refs=[i for i, _ in refs], recalled=time.perf_counter()
        )
        text = "\n".join(t for _, t in refs)
        return dict(profile=text, progress="", chars=len(text))

    async def update(self, run, message, answer, history, stats):
        rid, uid = run.run_id, run.user_id
        row = self.rows[rid]
        row["committed_by"] = time.perf_counter()  # called after Turn.save("completed")
        job = (row, uid, messages([(message, answer, None)], self.group))
        if self.mode == "wait":
            await self.write(*job)
        else:
            await self.queue.put(job)
            self.peak = max(self.peak, self.queue.qsize() + self.busy)
        row["queued"] = self.queue.qsize()
        stats["write"] = self.mode

    async def close(self):
        await self.queue.join()
        await self.queue.put(None)
        await self.worker
        close(self.native)


async def send(client, sid, message, stream, writer):
    start = time.perf_counter()
    body = dict(session_id=sid, message=message, request_id=str(uuid4()), stream=stream)
    times = {}
    if stream:
        preview = ""
        async with client.stream("POST", "/chat", json=body) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    payload = json.loads(line[6:])
                    assert event != "error"
                    if event == "reset":
                        preview = ""
                        times.clear()
                    if event == "delta":
                        times.setdefault("first", ms(start))
                        times["last"] = ms(start)
                        preview += payload["text"]
                    if event == "done":
                        times["done"] = ms(start)
                        result = payload
        assert preview == result["answer"]
    else:
        result = (await client.post("/chat", json=body)).raise_for_status().json()
    times["end"] = ms(start)
    assert result["status"] == "completed"
    row = writer.rows[result["run_id"]]
    row.update(
        start=start,
        stream=stream,
        answer=result["answer"],
        times=times,
        business=result["usage"]["receipts"],
    )
    return row


async def sequence(url, token, uid, project, index, writer):
    async with httpx.AsyncClient(
        base_url=url,
        headers={"Authorization": "Bearer " + token},
        timeout=120,
        trust_env=False,
    ) as client:

        async def new():
            return (
                (await client.post("/sessions")).raise_for_status().json()["session_id"]
            )

        a, b = await new(), await new()
        stream = index % 2 == 0
        initial = await send(
            client,
            a,
            f"我的课程项目代号是{project}。请用不超过20字解释什么是单元测试。",
            stream,
            writer,
        )
        same, fresh, immediate = await asyncio.gather(
            send(client, a, QUERY, not stream, writer),
            send(client, b, QUERY, stream, writer),
            writer.search(uid, QUERY, "immediate"),
        )
        last = await send(
            client,
            a,
            "我喜欢看流程图。请用一句话解释什么是集成测试。",
            not stream,
            writer,
        )
        pending = writer.queue.qsize() + writer.busy
        await writer.queue.join()
        assert not writer.failed, writer.failed
        settled = await writer.search(uid, QUERY, "settled")
        # Only the codename counts, even when the same add also stored the question.
        aliases = {
            "海盐": "Sea Salt",
            "麦穗": "Wheat",
            "纸鸢": "Kite",
            "灯塔": "Lighthouse",
        }
        original = {
            i
            for i, text in initial["added"]
            if project in text or aliases[project].lower() in text.lower()
        }
        assert original, "Check first-turn wording before interpreting visibility"
        rows = [initial, same, fresh, last]
        for row in rows:
            for key in ("committed_by", "recalled", "started", "written"):
                row["times"][key] = round(1000 * (row[key] - row["start"]), 2)

        def seen(ids):
            return bool(original.intersection(ids))

        return dict(
            rows=rows,
            project=project,
            pending=pending,
            peak=writer.peak,
            same=seen(same["refs"]),
            fresh=seen(fresh["refs"]),
            immediate=seen(i for i, _ in immediate),
            settled=seen(i for i, _ in settled),
        )


async def main():
    tag = secrets.token_hex(5)
    folder = ROOT / ("latency_" + tag)
    folder.mkdir(parents=True)
    print(folder, flush=True)
    profiles = {
        (g, m): f"mx_{tag}_{g.lower()}_{m}"
        for g in ("A1", "E")
        for m in ("wait", "queue")
    }
    tokens = {
        ns + str(i): uuid4().hex
        for ns in profiles.values()
        for i in range(len(PROJECTS))
    }
    os.environ.update(
        POR_API_TOKENS=json.dumps(tokens),
        POR_PROVIDER="dashscope",
        POR_MODEL="qwen-plus",
        POR_ROUTER_MODEL="qwen-flash",
        POR_ENABLE_MEMORY="true",
        POR_ENABLE_TAVILY="false",
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                raise RuntimeError("startup failed")
            await asyncio.sleep(0.05)
        # Swap only in this standalone process after the application's startup.
        original = app.state.memory
        for (g, m), ns in profiles.items():
            writer = Writer(g, m, folder, ns)
            app.state.memory = writer
            try:
                for i, project in enumerate(PROJECTS):
                    uid = ns + str(i)
                    result = await sequence(url, tokens[uid], uid, project, i, writer)
                    with (folder / "timings.jsonl").open("a", encoding="utf8") as f:
                        print(
                            json.dumps(
                                dict(group=g, mode=m, **result), ensure_ascii=False
                            ),
                            file=f,
                        )
                    print(
                        g,
                        m,
                        i,
                        result["same"],
                        result["fresh"],
                        result["peak"],
                        flush=True,
                    )
            finally:
                app.state.memory = original
                await writer.close()
    finally:
        server.should_exit = True
        await task
        sock.close()


if __name__ == "__main__":
    asyncio.run(main())
