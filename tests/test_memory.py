"""File memory maintenance: one model call per turn, no silent truncation."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from por import models
from por.config import Settings
from por.harness import RunMemory
from por.memory import FileMemory, MemoryLimitError
from por.workspace import Workspace


class Model:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        value = self.replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(
            usage=dict(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            choices=[
                SimpleNamespace(
                    finish_reason="stop", message=SimpleNamespace(content=value)
                )
            ],
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


def setup(tmp_path, monkeypatch, *replies, **settings):
    options = dict(
        provider="dashscope",
        model="fixture",
        workspace_dir=str(tmp_path),
        memory_model="qwen-flash",
    )
    options.update(settings)
    value = Settings(**options)
    client = Model(*replies)
    monkeypatch.setattr(models, "model_client", lambda _settings: client)
    run = RunMemory("run", value, "alice", "session")
    return FileMemory(), value, run, client


def reply(profile, progress):
    return json.dumps(
        {"profile": profile, "progress": progress}, ensure_ascii=False
    )


def test_update_load_and_metering(tmp_path, monkeypatch):
    memory, settings, run, client = setup(
        tmp_path,
        monkeypatch,
        reply("# 用户画像\n统计学大三（2026-12-17）", "# 进展\n在学概率"),
    )
    stats = {}

    async def check():
        await memory.update(run, "我是统计学大三学生", "好的", [], stats)
        usage = await run.budget.finish()
        assert stats["update"]["status"] == "updated"
        assert stats["update"]["calls"] == 1
        assert usage["total_tokens"] == 120
        assert usage["receipts"][-1]["component"] == "memory"
        assert usage["receipts"][-1]["status"] == "returned"
        assert "统计学大三" in client.calls[0]["messages"][1]["content"]
        loaded = await memory.load(RunMemory("r2", settings, "alice", "other"))
        assert "统计学大三" in loaded["profile"]
        assert loaded["chars"] == len(loaded["profile"]) + len(loaded["progress"])
        other = await memory.load(RunMemory("r3", settings, "bob", "s"))
        assert other["profile"] == "" and other["progress"] == ""

    asyncio.run(check())


def test_duplicate_correction_and_deletion(tmp_path, monkeypatch):
    same = reply("# 用户画像\n青岛 Java 后端", "# 进展\n并发")
    memory, _, run, _ = setup(tmp_path, monkeypatch, same, same)
    stats = {}

    async def check():
        await memory.update(run, "我在青岛", "好", [], stats)
        first = stats["update"]
        await memory.update(run, "我在青岛", "好", [], stats)
        assert stats["update"]["status"] == "unchanged"
        assert stats["update"]["profile_chars"] == first["profile_chars"]
        space = Workspace.get(run.settings).user("alice")
        assert space.memory()["profile"]["text"].count("青岛") == 1

    asyncio.run(check())


def test_correction_replaces_the_old_fact(tmp_path, monkeypatch):
    memory, _, run, _ = setup(
        tmp_path,
        monkeypatch,
        reply("# 用户画像\n现居青岛", ""),
        reply("# 用户画像\n现居苏州", ""),
    )

    async def check():
        await memory.update(run, "我在青岛", "好", [], {})
        await memory.update(run, "我搬到苏州了", "好", [], {})
        text = Workspace.get(run.settings).user("alice").memory()["profile"]["text"]
        assert "苏州" in text and "青岛" not in text

    asyncio.run(check())


def test_refuses_silent_truncation(tmp_path, monkeypatch):
    long = "长" * 80
    memory, _, run, client = setup(
        tmp_path,
        monkeypatch,
        reply(long, ""),
        reply(long, ""),
        memory_profile_chars=40,
    )

    async def check():
        with pytest.raises(MemoryLimitError):
            await memory.update(run, "很多信息", "好", [], {})
        assert not Workspace.get(run.settings).user("alice").memory()["profile"]["text"]
        assert len(client.calls) == 2

    asyncio.run(check())


def test_compression_retry_keeps_the_update(tmp_path, monkeypatch):
    long = "长" * 80
    memory, _, run, client = setup(
        tmp_path,
        monkeypatch,
        reply(long, ""),
        reply("# 用户画像\n短", ""),
        memory_profile_chars=40,
    )

    async def check():
        await memory.update(run, "很多信息", "好", [], {})
        text = Workspace.get(run.settings).user("alice").memory()["profile"]["text"]
        assert text.strip() == "# 用户画像\n短"
        assert len(client.calls) == 2

    asyncio.run(check())


def test_model_failure_keeps_existing_files(tmp_path, monkeypatch):
    memory, _, run, _ = setup(
        tmp_path,
        monkeypatch,
        reply("# 用户画像\n旧事实", ""),
        RuntimeError("boom"),
    )

    async def check():
        await memory.update(run, "旧事实", "好", [], {})
        with pytest.raises(RuntimeError):
            await memory.update(run, "新事实", "好", [], {})
        text = Workspace.get(run.settings).user("alice").memory()["profile"]["text"]
        assert "旧事实" in text

    asyncio.run(check())


def test_explicit_deletion_scans_both_files(tmp_path, monkeypatch):
    setup_reply = reply(
        "# 用户画像\n住在青岛\n养了一只叫团子的猫",
        "# 进展\n计划投青岛的实习\n用团子晒太阳做练习",
    )
    memory, _, run, _ = setup(
        tmp_path,
        monkeypatch,
        setup_reply,
        json.dumps({"targets": ["团子", "青岛"]}, ensure_ascii=False),
    )
    stats = {}

    async def check():
        await memory.update(run, "我住在青岛，养了一只叫团子的猫", "好", [], {})
        await memory.update(
            run, "请从长期记忆中删除我的猫和居住城市", "好", [], stats
        )
        assert stats["update"]["status"] == "deleted"
        assert stats["update"]["deleted_lines"] == 4
        space = Workspace.get(run.settings).user("alice")
        current = space.memory()
        assert "团子" not in current["profile"]["text"] + current["progress"]["text"]
        assert "青岛" not in current["profile"]["text"] + current["progress"]["text"]

    asyncio.run(check())


def test_deletion_words_in_a_normal_question_are_not_a_delete_request(
    tmp_path, monkeypatch
):
    memory, _, run, client = setup(
        tmp_path, monkeypatch, reply("# 用户画像\n正常", "")
    )

    async def check():
        stats = {}
        await memory.update(run, "数据库删除操作怎么实现？", "好", [], stats)
        assert stats["update"]["status"] == "updated"
        assert len(client.calls) == 1

    asyncio.run(check())
