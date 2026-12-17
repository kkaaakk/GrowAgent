"""The five file tools reuse tool receipts and enforce the workspace permission table."""

import asyncio
import json
from uuid import uuid4

from agents.tool_context import ToolContext

from por import tools
from por.config import Settings
from por.harness import Invocation, RunMemory


def invocation(tmp_path, user="alice"):
    settings = Settings(
        provider="dashscope", model="fixture", workspace_dir=str(tmp_path)
    )
    return Invocation(RunMemory(str(uuid4()), settings, user, str(uuid4())))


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


def test_file_tool_round_trip(tmp_path):
    value = invocation(tmp_path)
    assert [e["path"] for e in call(tools.list_files, value)["entries"]] == [
        "documents",
        "memory",
        "wiki",
    ]
    created = call(tools.write_file, value, path="wiki/plan.md", content="# 计划\nSQL")
    assert created["path"] == "wiki/plan.md" and len(created["version"]) == 64
    read = call(tools.read_file, value, path="wiki/plan.md")
    assert read["content"] == "# 计划\nSQL" and read["next_offset"] is None
    assert call(tools.search_files, value, query="SQL")["matches"][0]["line"] == 2
    call(
        tools.edit_file,
        value,
        path="wiki/plan.md",
        content="# 计划\nSQL 与索引",
        expected_version=read["version"],
    )
    assert call(tools.read_file, value, path="wiki/plan.md")["content"].endswith(
        "索引"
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
        "索引"
    )
    assert call(tools.read_file, value, path="wiki/plan.md", offset=5, limit=3)[
        "content"
    ] == "SQL"


def test_permissions_and_cross_user_isolation(tmp_path):
    alice = invocation(tmp_path, "alice")
    bob = invocation(tmp_path, "bob")
    call(tools.write_file, alice, path="wiki/private.md", content="secret")
    for path in ("memory/profile.md", "documents/report.md"):
        denied = call(tools.write_file, alice, path=path, content="x")
        assert denied["error"] == "path_denied"
    assert call(tools.read_file, bob, path="wiki/private.md")["error"] == "not_found"
    assert call(tools.read_file, alice, path="../memory/profile.md")["error"] == (
        "path_denied"
    )
    assert [e["path"] for e in call(tools.list_files, bob)["entries"]] == [
        "documents",
        "memory",
        "wiki",
    ]


def test_tool_calls_are_counted(tmp_path):
    value = invocation(tmp_path)
    call(tools.list_files, value)
    call(tools.write_file, value, path="wiki/a.md", content="a")
    usage = asyncio.run(value.memory.budget.finish())
    assert usage["tool_calls"] == 2
    assert all(row["kind"] == "tool" for row in usage["receipts"])
