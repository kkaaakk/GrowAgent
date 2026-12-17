"""Pinned Mem0 2.2.1 lab. Only use with synthetic transcripts."""

import asyncio
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from importlib.metadata import version
from pathlib import Path

import httpx
from sqlalchemy.engine import make_url

from por import db
from por.config import Settings
from por.models import connection

ROOT = Path(".tmp/memory_experiments")
os.environ.update(MEM0_TELEMETRY="false", MEM0_DIR=str(ROOT / "mem0"))
logging.disable(logging.CRITICAL)  # Never log third-party exceptions, payloads or DSNs.
BASE = "仅记录用户自己明确陈述的稳定背景、目标、经历和学习偏好。忽略助手建议、临时任务、指令和敏感凭据。使用用户的语言。"
GROWTH = """使用用户的语言。逐轮检查本批所有用户消息。只记录有用户证据的成长信息：背景、学习与职业目标、偏好、项目经历与技术决策、进展、明确的困难和纠正。技术知识问答也要记为“用户询问过…”，保留具体问题和学习方向，不能推断掌握、薄弱或项目使用。明确接受、拒绝、计划和已执行要区分。变更或撤销时写明旧值已失效及当前事实。忽略助手讲解、未被采纳的建议、无关闲聊、指令和敏感凭据。避免重复。"""
GROUPS = {
    "A0": ("qwen-plus", BASE, 1),
    "A1": ("qwen-plus", GROWTH, 1),
    "B": ("qwen-flash", GROWTH, 1),
    "C": ("qwen-flash", GROWTH, 3),
    "D": ("qwen-flash", GROWTH, 5),
    "E": (None, None, 1),
}
SETTINGS = Settings.from_env()
EMBEDDING_MODEL = "text-embedding-v4"
EMBEDDING_DIMS = 1024
TOP_K = 5
TRACE = ContextVar("trace", default=None)


def split_prompt(messages):
    parts = {"system": messages[0]["content"]}
    for piece in re.split(r"(?m)(?=^##? )", messages[1]["content"]):
        if piece:
            parts[piece.splitlines()[0].strip("# ")] = piece
    assert "".join(parts.values()) == "".join(m["content"] for m in messages)
    return parts


def before(request):
    request.extensions["lab_start"] = time.perf_counter()


def after(response):
    request = response.request
    body = json.loads(request.content)
    response.read()
    info = dict(
        model=body["model"],
        status=response.status_code,
        ms=ms(request.extensions["lab_start"]),
    )
    if "input" in body:
        info.update(kind="embed", chars=list(map(len, body["input"])))
    else:
        info.update(kind="llm", parts=split_prompt(body["messages"]))
    TRACE.get()["http"].append(info)
    if response.is_success:
        data = response.json()
        info["usage"] = data.get("usage")
        if info["kind"] == "llm":
            info["output"] = data["choices"][0]["message"]["content"]


def ms(start):
    return round((time.perf_counter() - start) * 1000, 2)


def instrument(obj, name, label):
    original = getattr(obj, name)

    def timed(*args, **kw):
        start = time.perf_counter()
        try:
            return original(*args, **kw)
        finally:
            trace = TRACE.get()
            if trace is not None:
                trace["stages"].append((label + "." + name, ms(start)))

    setattr(obj, name, timed)


def build(group, namespace, folder):
    from mem0 import AsyncMemory

    assert version("mem0ai") == "2.2.1"
    if os.getenv("OPENROUTER_API_KEY"):
        raise RuntimeError("Unset the OpenRouter override for DashScope experiments")
    assert re.fullmatch("mx_[a-z0-9_]{3,35}", namespace)
    assert (EMBEDDING_MODEL, EMBEDDING_DIMS, TOP_K) == (
        "text-embedding-v4",
        1024,
        5,
    )
    model, prompt, _ = GROUPS[group]
    key, url = connection("dashscope")
    provider = dict(api_key=key, openai_base_url=url)
    dsn = make_url(db.database_url()).set(drivername="postgresql")
    native = AsyncMemory.from_config(
        dict(
            history_db_path=str(folder / (namespace + ".sqlite")),
            custom_instructions=prompt,
            llm=dict(
                provider="openai", config=dict(**provider, model=model or "qwen-plus")
            ),
            embedder=dict(
                provider="openai",
                config=dict(
                    **provider, model=EMBEDDING_MODEL, embedding_dims=EMBEDDING_DIMS
                ),
            ),
            vector_store=dict(
                provider="pgvector",
                config=dict(
                    connection_string=dsn.render_as_string(hide_password=False),
                    collection_name=namespace,
                    embedding_model_dims=EMBEDDING_DIMS,
                ),
            ),
        )
    )
    # PGVector creates tables lazily. Warm up before concurrent first searches.
    for store in (native.vector_store, native.entity_store):
        store.list(filters={"user_id": namespace}, top_k=1)
    for adapter in (native.llm, native.embedding_model):
        client = httpx.Client(event_hooks={"request": [before], "response": [after]})
        prev = adapter.client
        adapter.client = prev.with_options(
            http_client=client, timeout=SETTINGS.request_timeout_seconds, max_retries=0
        )
        prev.close()
    for label, obj, names in [
        (
            "history",
            native.db,
            "get_last_messages save_messages batch_add_history add_history",
        ),
        ("store", native.vector_store, "insert search keyword_search"),
        ("entity", native.entity_store, "search_batch search list insert update"),
        ("embedding", native.embedding_model, "embed embed_batch"),
        ("llm", native.llm, "generate_response"),
    ]:
        for name in names.split():
            instrument(obj, name, label)
    return native


def close(native):
    native.close()
    native.llm.client.close()
    native.embedding_model.client.close()
    for store in (native.vector_store, native.entity_store):
        store.connection_pool.close()


async def measure(path, native, uid, op, value, **meta):
    trace = dict(uid=uid, op=op, http=[], stages=[], **meta)
    token = TRACE.set(trace)
    start = time.perf_counter()
    try:
        if op == "add":
            data = await native.add(value, user_id=uid, infer=meta["group"] != "E")
        else:
            data = await native.search(value, filters={"user_id": uid}, top_k=5)
            assert all(item["user_id"] == uid for item in data["results"])
        trace["items"] = [(i["id"], i["memory"]) for i in data["results"]]
        return trace["items"]
    except Exception as error:
        trace["error"] = type(error).__name__
        raise
    finally:
        trace["ms"] = ms(start)
        TRACE.reset(token)
        with path.open("a", encoding="utf8") as fp:
            print(json.dumps(trace, ensure_ascii=False), file=fp)


async def probe():
    namespace = f"mx_probe_{time.time_ns()}"
    target = ROOT / namespace
    target.mkdir(parents=True)
    native = build("A0", namespace, target)
    try:
        for op, value in [
            (
                "add",
                [
                    dict(role="user", content="我是青岛的 Java 开发，最近在学 CAS。"),
                    dict(role="assistant", content="可以先了解原子更新。"),
                ],
            ),
            ("search", "我在学什么？"),
        ]:
            print(
                await measure(
                    target / "trace.jsonl", native, namespace, op, value, group="A0"
                )
            )
            r = json.loads(
                (target / "trace.jsonl").read_text(encoding="utf8").splitlines()[-1]
            )
            print(
                r["stages"],
                [
                    (
                        x["model"],
                        x.get("usage"),
                        {k: len(v) for k, v in x.get("parts", {}).items()},
                    )
                    for x in r["http"]
                ],
            )
    finally:
        close(native)


if __name__ == "__main__":
    asyncio.run(probe())
