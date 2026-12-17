"""The file tools reuse receipts, enforce the workspace table and maintain the Wiki index."""

import asyncio
import json
from uuid import uuid4

from agents.tool_context import ToolContext

from por import tools
from por.config import Settings
from por.harness import Invocation, RunMemory


def invocation(tmp_path, user="alice", *, wiki_write=True):
    settings = Settings(
        provider="dashscope", model="fixture", workspace_dir=str(tmp_path)
    )
    return Invocation(
        RunMemory(str(uuid4()), settings, user, str(uuid4())),
        wiki_write=wiki_write,
    )


def context(name, value, arguments):
    return ToolContext(
        context=value,
        tool_name=name,
        tool_call_id="call-" + name,
        tool_arguments=arguments,
    )


def call(tool, value, **arguments):
    return json.loads(
        asyncio.run(
            tool.on_invoke_tool(
                context(tool.name, value, json.dumps(arguments, ensure_ascii=False)),
                json.dumps(arguments, ensure_ascii=False),
            )
        )
    )


def test_file_tool_round_trip_and_wiki_index(tmp_path):
    value = invocation(tmp_path)
    assert [e["path"] for e in call(tools.list_files, value)["entries"]] == [
        "memory",
        "wiki",
    ]
    created = call(tools.write_file, value, path="wiki/plan.md", content="# 计划\nSQL")
    assert created["path"] == "wiki/plan.md" and len(created["version"]) == 64
    assert created["index_updated"] is True
    read = call(tools.read_file, value, path="wiki/plan.md")
    assert read["content"].startswith("---\ntitle: 计划\n")
    assert "# 计划\nSQL" in read["content"] and read["next_offset"] is None
    matches = call(tools.search_files, value, query="SQL")["matches"]
    assert any(match["path"] == "wiki/plan.md" for match in matches)
    call(
        tools.edit_file,
        value,
        path="wiki/plan.md",
        content="# 计划\nSQL 与索引",
        expected_version=read["version"],
    )
    assert call(tools.read_file, value, path="wiki/plan.md")["content"].endswith(
        "索引\n"
    )
    stale = call(
        tools.edit_file,
        value,
        path="wiki/plan.md",
        content="stale",
        expected_version=read["version"],
    )
    assert stale["error"] == "version_conflict"
    assert call(tools.read_file, value, path="wiki/plan.md")["content"].endswith(
        "索引\n"
    )
    index = call(tools.read_file, value, path="wiki/index.md")
    assert "plan.md" in index["content"] and "| 计划 |" in index["content"]
    protected = call(tools.write_file, value, path="wiki/index.md", content="x")
    assert protected["error"] == "path_denied"


def test_permissions_delegation_and_cross_user_isolation(tmp_path):
    alice = invocation(tmp_path, "alice")
    bob = invocation(tmp_path, "bob")
    call(tools.write_file, alice, path="wiki/private.md", content="secret")
    for path in ("memory/profile.md", "documents/report.md"):
        denied = call(tools.write_file, alice, path=path, content="x")
        assert denied["error"] == "path_denied"
    assert call(tools.read_file, alice, path="documents/report.md")["error"] == (
        "path_denied"
    )
    assert call(tools.read_file, alice, path="memory/profile.md")["error"] == (
        "not_found"
    )
    assert call(tools.read_file, bob, path="wiki/private.md")["error"] == "not_found"
    assert call(tools.read_file, alice, path="../memory/profile.md")["error"] == (
        "path_denied"
    )
    assert [e["path"] for e in call(tools.list_files, bob)["entries"]] == [
        "memory",
        "wiki",
    ]

    child = invocation(tmp_path, "alice", wiki_write=False)
    forbidden = call(
        tools.write_file, child, path="wiki/child.md", content="# 子任务\n结论"
    )
    assert forbidden["error"] == "write_forbidden"
    assert call(tools.read_file, child, path="wiki/child.md")["error"] == "not_found"


def test_wiki_metadata_is_validated_and_sources_are_program_owned(tmp_path):
    value = invocation(tmp_path)
    call(
        tools.write_file,
        value,
        path="wiki/learning/review.md",
        content=(
            "---\n"
            "title: 概率复习\n"
            "summary: 复习条件概率与贝叶斯\n"
            "tags: [概率, 学习]\n"
            "created_at: 2020-01-01\n"
            "sources:\n"
            "  - session_id: fake\n"
            "---\n\n"
            "# 概率复习\n\n贝叶斯公式。\n"
        ),
    )
    content = call(tools.read_file, value, path="wiki/learning/review.md")["content"]
    assert "created_at: " in content and "2020-01-01" not in content
    assert "fake" not in content
    assert value.memory.run_id in content and value.memory.session_id in content


def test_tool_calls_are_counted(tmp_path):
    value = invocation(tmp_path)
    call(tools.list_files, value)
    call(tools.write_file, value, path="wiki/a.md", content="a")
    usage = asyncio.run(value.memory.budget.finish())
    assert usage["tool_calls"] == 2
    assert all(row["kind"] == "tool" for row in usage["receipts"])


def test_wiki_metric_and_user_control_guards(tmp_path):
    value = invocation(tmp_path)
    fabricated = call(
        tools.write_file,
        value,
        path="wiki/metrics.md",
        content="# 指标\n\n报表耗时 40 秒。",
    )
    assert fabricated["error"] == "wiki_metadata_invalid"
    assert "40 秒" in fabricated["detail"]
    value.memory.user_message = "我的报表耗时 40 秒"
    accepted = call(
        tools.write_file,
        value,
        path="wiki/metrics.md",
        content="# 指标\n\n报表耗时 40 秒。",
    )
    assert accepted.get("error") is None

    value.memory.wiki_auto_save = False
    denied = call(
        tools.write_file, value, path="wiki/off.md", content="# 关闭\n\n内容"
    )
    assert denied["error"] == "wiki_auto_save_disabled"
    value.memory.wiki_explicit_save = True
    saved = call(
        tools.write_file, value, path="wiki/off.md", content="# 关闭\n\n内容"
    )
    assert saved.get("error") is None
    value.memory.wiki_no_save = True
    blocked = call(
        tools.write_file, value, path="wiki/no.md", content="# 不保存\n\n内容"
    )
    assert blocked["error"] == "wiki_no_save"
