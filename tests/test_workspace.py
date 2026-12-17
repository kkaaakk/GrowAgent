"""Workspace isolation, path guards, versions and atomic replacement."""

import asyncio
import os

import pytest

from por.config import Settings
from por.workspace import (
    FileExists,
    PathDenied,
    VersionConflict,
    Workspace,
    user_dir,
)


def space(tmp_path, user="alice", **settings):
    options = dict(
        provider="dashscope",
        model="fixture",
        workspace_dir=str(tmp_path),
        file_max_bytes=settings.pop("file_max_bytes", 262144),
    )
    options.update(settings)
    return Workspace.get(Settings(**options)).user(user)


def test_user_mapping_is_stable_and_safe():
    assert user_dir("alice") == "alice"
    assert user_dir("a.b") != "a.b"
    assert user_dir("a.b") == user_dir("a.b")
    assert user_dir("..") != ".."


def test_create_read_search_and_isolation(tmp_path):
    alice = space(tmp_path)
    alice.create("wiki/notes/plan.md", "# 计划\n学习 SQL 并发\n")
    read = alice.read("wiki/notes/plan.md")
    assert read["content"].startswith("# 计划")
    assert read["next_offset"] is None and len(read["version"]) == 64
    assert alice.read("wiki/notes/plan.md", 2, 2)["content"] == "计划"
    assert [e["path"] for e in alice.list("wiki/notes")["entries"]] == [
        "wiki/notes/plan.md"
    ]
    assert alice.search("SQL")["matches"][0]["line"] == 2
    assert [e["path"] for e in alice.list(".")["entries"]] == ["memory", "wiki"]
    assert (alice.root / "documents").is_dir()
    with pytest.raises(PathDenied):
        alice.read("documents/report.pdf")

    bob = space(tmp_path, "bob")
    assert bob.list("wiki")["entries"] == []
    with pytest.raises(Exception):
        bob.read("wiki/notes/plan.md")


def test_permissions_absolute_and_traversal_paths(tmp_path):
    alice = space(tmp_path)
    for path in ("memory/profile.md", "documents/a.md"):
        with pytest.raises(PathDenied):
            alice.create(path, "x")
    for path in (
        "/etc/passwd",
        "C:/Windows/win.ini",
        "../memory/profile.md",
        "wiki/../../memory/profile.md",
        "wiki\\notes.md",
        "other/file.md",
    ):
        with pytest.raises(PathDenied):
            alice.read(path)
    with pytest.raises(PathDenied):
        alice.list("/")


def test_symlinks_cannot_escape_the_user_root(tmp_path):
    alice = space(tmp_path)
    alice.create("wiki/note.md", "hello")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf8")
    link = alice.root / "wiki" / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(PathDenied):
        alice.read("wiki/link/secret.md")
    with pytest.raises(PathDenied):
        alice.create("wiki/link/new.md", "x")
    assert not (outside / "new.md").exists()


def test_version_conflict_keeps_the_newer_content(tmp_path):
    alice = space(tmp_path)
    created = alice.create("wiki/note.md", "one")
    with pytest.raises(FileExists):
        alice.create("wiki/note.md", "duplicate")
    alice.edit("wiki/note.md", "two", created["version"])
    with pytest.raises(VersionConflict):
        alice.edit("wiki/note.md", "stale", created["version"])
    assert alice.read("wiki/note.md")["content"] == "two"
    assert not list((alice.root / "wiki").glob(".tmp-*"))


def test_memory_files_are_replaced_atomically(tmp_path):
    alice = space(tmp_path)
    first = alice.memory()
    assert first["profile"]["version"] is None
    versions = alice.replace_memory("# 用户画像\nA\n", "# 进展\nB\n", {
        "profile": None,
        "progress": None,
    })
    assert set(versions) == {"profile", "progress"}
    current = alice.memory()
    assert current["profile"]["text"].endswith("A\n")
    with pytest.raises(VersionConflict):
        alice.replace_memory("new", "new", {
            "profile": None,
            "progress": None,
        })
    assert alice.memory()["profile"]["text"].endswith("A\n")


def test_limits_and_concurrent_writes(tmp_path):
    alice = space(tmp_path, file_max_bytes=32)
    with pytest.raises(Exception):
        alice.create("wiki/big.md", "x" * 64)
    assert alice.list("wiki")["entries"] == []

    alice = space(tmp_path, "carol")
    first = alice.create("wiki/note.md", "zero")

    async def attempt(value):
        try:
            async with alice.writing():
                await asyncio.sleep(0)
                return alice.edit("wiki/note.md", value, first["version"])
        except VersionConflict:
            return None

    async def run():
        return await asyncio.gather(attempt("one"), attempt("two"))

    results = asyncio.run(run())
    assert sum(result is not None for result in results) == 1
    assert alice.read("wiki/note.md")["content"] in ("one", "two")
