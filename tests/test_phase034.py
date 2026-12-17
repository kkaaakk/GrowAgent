"""Phase 03.4 integration tests: references, history metadata, Wiki, Memory and switches."""

import json
import os
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from por import citations, db, harness, models
from por.api import app
from por.config import Settings
from por.data_platform import evidence
from por.data_platform.documents import DocumentFields, KnowledgeDocuments

ALICE = {"Authorization": "Bearer alice-phase034-token-0001"}
BOB = {"Authorization": "Bearer bob-phase034-token-00002"}


class Provider:
    def __init__(self):
        self.requests = []
        self.responses = []

    def client(self, settings):
        return AsyncOpenAI(
            api_key="fixture",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.respond)),
        )

    async def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        value = self.responses.pop(0)
        if value is None:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        msg = dict(role="assistant", content=value)
        finish = "stop"
        if isinstance(value, list):
            finish = "tool_calls"
            msg.update(
                content=None,
                tool_calls=[
                    dict(
                        id="call_" + name,
                        type="function",
                        function=dict(name=name, arguments=json.dumps(args)),
                    )
                    for name, args in value
                ],
            )
        return httpx.Response(
            200,
            json=dict(
                id="fixture",
                model=body["model"],
                created=100,
                object="chat.completion",
                choices=[dict(index=0, finish_reason=finish, message=msg)],
                usage=dict(prompt_tokens=10, completion_tokens=2, total_tokens=12),
            ),
        )


@pytest.fixture(scope="module")
def database():
    if not os.environ.get("POR_TEST_DATABASE_URL"):
        pytest.skip("requires a PostgreSQL test server")
    url = make_url(os.environ["POR_TEST_DATABASE_URL"])
    name = "grow_test_" + uuid4().hex[:12]
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def service(monkeypatch, database, tmp_path):
    monkeypatch.setenv("POR_DATABASE_URL", database)
    monkeypatch.setenv(
        "POR_API_TOKENS",
        json.dumps(
            {"alice": ALICE["Authorization"][7:], "bob": BOB["Authorization"][7:]}
        ),
    )
    monkeypatch.setenv("POR_WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("POR_ENABLE_MEMORY", "false")
    monkeypatch.setenv("POR_ENABLE_TAVILY", "false")
    monkeypatch.setenv("POR_ENABLE_RAG", "true")
    provider = Provider()
    monkeypatch.setattr(models, "model_client", provider.client)
    with TestClient(app, headers=ALICE) as client:
        sid = client.post("/sessions").json()["session_id"]
        yield client, sid, provider
    db.engine().dispose()


def body(sid, message="hello", stream=False, **extra):
    return dict(
        session_id=sid, request_id=str(uuid4()), message=message, stream=stream, **extra
    )


def tool_names(request):
    return {t["function"]["name"] for t in request.get("tools", [])}


def test_citation_resolution_requires_real_evidence():
    known = ["KB-abcdef0123456789abcdef01", "KB-abcdef019999999999999999", "WEB-1234567890abcdef12345678"]
    result = citations.resolve(
        "结论 [KB-abcdef0123456789abcdef01] 与 [WEB-12345678] 以及编造 [KB-deadbeef]",
        known,
    )
    assert result["cited"] == ["KB-abcdef0123456789abcdef01", known[2]]
    # Ambiguous prefix of two KB records is invalid instead of picking one.
    ambiguous = citations.resolve("x [KB-abcdef01] y", known)
    assert ambiguous["cited"] == []
    assert ambiguous["invalid"] == ["kb-abcdef01"]


def test_session_title_rename_history_binding_and_failed_runs(service):
    c, sid, p = service
    long_message = "请结合我的资料分析数据分析实习岗位需要重点准备什么？"
    p.responses = ['{"route":"learning"}', "first answer", '{"route":"learning"}', "second answer"]
    first_turn = body(sid, long_message)
    first = c.post("/chat", json=first_turn).json()
    second = c.post("/chat", json=body(sid, "继续")).json()
    assert first["status"] == second["status"] == "completed"

    sessions = c.get("/sessions").json()
    mine = next(item for item in sessions if item["session_id"] == sid)
    assert mine["title"] == long_message[:24] + "…"

    renamed = c.patch(f"/sessions/{sid}", json={"title": "数据分析实习准备"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "数据分析实习准备"
    assert c.patch(f"/sessions/{sid}", json={"title": " "}).status_code == 422
    assert c.patch(f"/sessions/{sid}", json={"title": "x"}, headers=BOB).status_code == 404
    assert next(i for i in c.get("/sessions").json() if i["session_id"] == sid)["title"] == "数据分析实习准备"

    history = c.get(f"/sessions/{sid}/history").json()
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
    assert len({m["id"] for m in history}) == 4
    assert [m["run_id"] for m in history] == [
        first["run_id"],
        first["run_id"],
        second["run_id"],
        second["run_id"],
    ]
    detail = c.get("/runs/" + first["run_id"]).json()
    assert detail["status"] == "completed" and detail["wiki_updates"] == []
    assert c.get("/runs/" + first["run_id"], headers=BOB).status_code == 404

    # A failed run must not create or overwrite a committed historical binding.
    before = c.get(f"/sessions/{sid}/history").json()
    p.responses = ['{"route":"learning"}', None]
    assert c.post("/chat", json=body(sid, "will fail")).status_code == 502
    assert c.get(f"/sessions/{sid}/history").json() == before

    # Legacy messages without stored bindings still render with stable legacy ids.
    with db.engine().begin() as conn:
        conn.execute(
            text("DELETE FROM por_app.growth_messages WHERE session_id = :sid"),
            {"sid": sid},
        )
    legacy = c.get(f"/sessions/{sid}/history").json()
    assert len(legacy) == 4
    assert all(item["id"].startswith("legacy-") for item in legacy)
    assert all("run_id" not in item for item in legacy)


def test_memory_api_versioning_limits_and_isolation(service, monkeypatch):
    c, _sid, _p = service
    files = c.get("/memory/files").json()["items"]
    assert [item["name"] for item in files] == ["profile", "progress"]
    profile = files[0]
    assert profile["version"] is None and profile["content"] == ""

    created = c.put(
        "/memory/files/profile",
        json={"content": "# 用户画像\n\n- 统计学专业", "expected_version": None},
    )
    assert created.status_code == 200, created.text
    created_body = created.json()
    assert created_body["version"] and created_body["content"].startswith("# 用户画像")

    stale = c.put(
        "/memory/files/profile",
        json={"content": "覆盖", "expected_version": "0" * 64},
    )
    assert stale.status_code == 409
    missing_version = c.put("/memory/files/profile", json={"content": "覆盖"})
    assert missing_version.status_code == 409
    updated = c.put(
        "/memory/files/profile",
        json={"content": "# 用户画像\n\n- 更新", "expected_version": created_body["version"]},
    )
    assert updated.status_code == 200
    updated_body = updated.json()

    progress = c.put(
        "/memory/files/progress",
        json={"content": "# 学习与项目进展\n\n- 进行中", "expected_version": None},
    )
    assert progress.status_code == 200
    progress_version = progress.json()["version"]

    assert c.delete(f"/memory/files/profile?version={'0' * 64}").status_code == 409
    cleared = c.delete(f"/memory/files/profile?version={updated_body['version']}")
    assert cleared.status_code == 200 and cleared.json()["content"] == ""
    after = {item["name"]: item for item in c.get("/memory/files").json()["items"]}
    # Clearing one file never touches the other one.
    assert after["progress"]["content"].endswith("- 进行中")
    assert after["progress"]["version"] == progress_version

    too_long = c.put(
        "/memory/files/profile",
        json={"content": "x" * 6001, "expected_version": after["profile"]["version"]},
    )
    assert too_long.status_code == 422

    # Other users cannot read or write this user's memory.
    bob_files = c.get("/memory/files", headers=BOB).json()["items"]
    assert all(item["content"] == "" for item in bob_files)
    assert c.get("/memory/files", headers={"Authorization": "Bearer nope"}).status_code == 401
    monkeypatch.setenv("POR_ENABLE_MEMORY", "false")


def test_references_endpoint_separates_retrieved_and_cited(service):
    c, sid, p = service
    p.responses = ['{"route":"learning"}', "plain"]
    run = c.post("/chat", json=body(sid, "question")).json()
    run_id = run["run_id"]
    personal = evidence.record_result(
        "synthetic_internal",
        "课程笔记 · chunk-1",
        "条件概率的定义与例子",
        "个人资料 课程笔记 · 第 2 页",
        document_id="doc-123",
        chunk_id="chunk-1",
    )
    web = evidence.record_result(
        "public_web",
        "概率论参考网页",
        "网页正文摘录",
        "Tavily 网页检索",
        url="https://example.com/prob",
    )
    with db.engine().begin() as conn:
        evidence.save_records(conn, run_id, [personal, web])
        conn.execute(
            text(
                "UPDATE por_app.growth_runs SET citations = CAST(:value AS jsonb) "
                "WHERE run_id = :id"
            ),
            {
                "id": run_id,
                "value": json.dumps({"cited": [personal.id], "invalid": ["KB-badbad"]}),
            },
        )
    refs = c.get(f"/runs/{run_id}/references")
    assert refs.status_code == 200
    payload = refs.json()
    assert payload["supported"] is True
    assert payload["cited_count"] == 1 and payload["retrieved_count"] == 2
    assert payload["invalid_citations"] == ["KB-badbad"]
    by_id = {item["id"]: item for item in payload["items"]}
    assert by_id[personal.id]["kind"] == "personal"
    assert by_id[personal.id]["cited"] is True
    assert by_id[personal.id]["document_id"] == "doc-123"
    assert by_id[personal.id]["chunk_id"] == "chunk-1"
    assert by_id[web.id]["kind"] == "web" and by_id[web.id]["cited"] is False
    assert by_id[web.id]["url"] == "https://example.com/prob"
    assert c.get(f"/runs/{run_id}/references", headers=BOB).status_code == 404
    assert c.get("/runs/" + str(uuid4()) + "/references").status_code == 404


def test_retrieval_switches_apply_to_main_handoff_and_subagents(service, monkeypatch):
    c, sid, p = service
    # Default (old client, no options): personal tools registered when RAG enabled.
    p.responses = ['{"route":"learning"}', "ok"]
    assert c.post("/chat", json=body(sid, "plain")).json()["status"] == "completed"
    assert {"search_knowledge", "read_document"} <= tool_names(p.requests[-1])

    # Per-request switch off removes the tools from the main agent.
    p.responses = ['{"route":"learning"}', "ok"]
    off = body(sid, "plain", options={"retrieval": {"personal": False, "web": False}})
    assert c.post("/chat", json=off).json()["status"] == "completed"
    main_tools = tool_names(p.requests[-1])
    assert "search_knowledge" not in main_tools and "read_document" not in main_tools

    # Manager delegation: neither manager nor Agent.as_tool child receives them.
    p.responses = [
        '{"route":"manager"}',
        [("ask_learning", {"input": "teach"})],
        "child result",
        "manager final",
    ]
    delegated = body(sid, "mixed", options={"retrieval": {"personal": False}})
    result = c.post("/chat", json=delegated)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "completed"
    # router, manager, child learning, manager final
    assert len(p.requests) >= 4
    assert all(
        "search_knowledge" not in tool_names(req) for req in p.requests[-4:]
    )

    # Global capability cannot be overridden by the per-request switch.
    monkeypatch.setenv("POR_ENABLE_RAG", "false")
    p.responses = ['{"route":"learning"}', "ok"]
    on = body(sid, "plain", options={"retrieval": {"personal": True}})
    assert c.post("/chat", json=on).json()["status"] == "completed"
    assert "search_knowledge" not in tool_names(p.requests[-1])

    # Global web switch + per-request web option.
    monkeypatch.setenv("POR_ENABLE_TAVILY", "true")
    p.responses = ['{"route":"learning"}', "ok"]
    assert c.post("/chat", json=body(sid, "plain")).json()["status"] == "completed"
    assert "tavily_search" in tool_names(p.requests[-1])
    p.responses = ['{"route":"learning"}', "ok"]
    web_off = body(sid, "plain", options={"retrieval": {"web": False}})
    assert c.post("/chat", json=web_off).json()["status"] == "completed"
    assert "tavily_search" not in tool_names(p.requests[-1])


def test_attachments_validated_and_injected(service):
    c, sid, p = service
    settings = Settings.from_env()
    library = KnowledgeDocuments.from_env(settings)
    bob_doc = library.ingest(
        BytesIO("Bob 的私人笔记".encode()),
        "bob-note.txt",
        DocumentFields(title="Bob 笔记"),
        user_id="bob",
    )
    own_doc = library.ingest(
        BytesIO("Alice 的项目总结".encode()),
        "alice-note.txt",
        DocumentFields(title="Alice 项目总结"),
        user_id="alice",
    )
    # Other user's document is rejected before the Agent runs.
    p.responses = ['{"route":"learning"}', "ok"]
    rejected = c.post(
        "/chat",
        json=body(
            sid,
            "看附件",
            attachments=[bob_doc["document_id"]],
            options={"retrieval": {"personal": True}},
        ),
    )
    assert rejected.status_code == 422
    assert len(p.requests) == 0

    p.responses = ['{"route":"learning"}', "ok"]
    accepted = c.post(
        "/chat",
        json=body(
            sid,
            "看附件",
            attachments=[own_doc["document_id"]],
            options={"retrieval": {"personal": True}},
        ),
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["status"] == "completed"
    detail = c.get("/runs/" + result["run_id"]).json()
    assert detail["attachments"][0]["document_id"] == own_doc["document_id"]
    assert detail["attachments"][0]["title"] == "Alice 项目总结"
    # The Agent sees which attachment was provided this turn.
    assert "Alice 项目总结" in json.dumps(p.requests[1], ensure_ascii=False)
    # Missing attachment id fails validation.
    missing = c.post("/chat", json=body(sid, "看附件", attachments=["doc-missing"]))
    assert missing.status_code == 422


def test_wiki_changes_recorded_and_full_read_edit(service):
    c, sid, p = service
    content = (
        "---\ntitle: 长页面测试\nsummary: 摘要\ntags: [测试]\n---\n\n# 长页面测试\n\n"
        + "重要内容" * 3000
    )
    created = c.put("/wiki/pages/notes/long.md", json={"content": content})
    assert created.status_code == 200, created.text
    saved = created.json()
    assert saved["path"] == "notes/long.md"
    read = c.get("/wiki/pages/notes/long.md").json()
    assert read["next_offset"] is None
    assert len(read["content"]) > 12000
    assert read["size"] == len(read["content"].encode("utf8"))
    assert "重要内容" * 3000 in read["content"]
    assert read["metadata"]["title"] == "长页面测试"

    # Agent edit via tool records a Wiki change on the Run.
    target = "---\ntitle: Agent 更新页\nsummary: 摘要\ntags: [学习]\n---\n\n# Agent 更新页\n\n已沉淀结论"
    p.responses = [
        '{"route":"learning"}',
        [("write_file", {"path": "wiki/learning/agent-note.md", "content": target})],
        "已保存",
    ]
    result = c.post("/chat", json=body(sid, "把结论保存到 Wiki")).json()
    assert result["status"] == "completed"
    assert result["wiki_updates"][0]["path"] == "learning/agent-note.md"
    assert result["wiki_updates"][0]["action"] == "created"
    detail = c.get("/runs/" + result["run_id"]).json()
    assert detail["wiki_updates"][0]["title"] == "Agent 更新页"
    assert any(step["name"] == "write_file" for step in detail["trace"])

    # A Run that fails after a successful Wiki write still keeps the record.
    failing = "---\ntitle: 失败前写入\n---\n\n# 失败前写入\n\n仍应保留记录"
    p.responses = [
        '{"route":"learning"}',
        [("write_file", {"path": "wiki/learning/partial.md", "content": failing})],
        None,
    ]
    failed = c.post("/chat", json=body(sid, "写入后失败"))
    assert failed.status_code == 502
    failed_run = failed.json()["detail"]["run_id"]
    detail = c.get("/runs/" + failed_run).json()
    assert detail["status"] == "failed"
    assert detail["wiki_updates"][0]["path"] == "learning/partial.md"
    assert c.get("/wiki/pages/learning/partial.md").status_code == 200
    # The failed turn must not appear in visible history.
    history = c.get(f"/sessions/{sid}/history").json()
    assert all("partial" not in message["content"] for message in history)

    # Updating metadata + body preserves created_at/sources and full content.
    version = read["version"]
    new_content = content.replace("title: 长页面测试", "title: 新标题").replace(
        "重要内容" * 3000, "更新后的完整正文" + "保留" * 4000
    )
    updated = c.put(
        "/wiki/pages/notes/long.md",
        json={"content": new_content, "expected_version": version},
    )
    assert updated.status_code == 200
    latest = c.get("/wiki/pages/notes/long.md").json()
    assert latest["metadata"]["title"] == "新标题"
    assert latest["metadata"]["created_at"] == read["metadata"]["created_at"]
    assert "保留" * 4000 in latest["content"]
    assert c.put(
        "/wiki/pages/notes/long.md",
        json={"content": new_content, "expected_version": version},
    ).status_code == 409


def test_wiki_change_persistence_failure_is_backfilled_idempotently(service, monkeypatch):
    c, sid, p = service
    original = harness.write_wiki_changes
    attempts: list[list[str]] = []

    def flaky(run_id, entries):
        attempts.append([item["path"] for item in entries])
        if len(attempts) <= 2:
            raise RuntimeError("transient wiki change persistence failure")
        return original(run_id, entries)

    monkeypatch.setattr(harness, "write_wiki_changes", flaky)

    # 1) Completed Run: inline record write fails, Run-end flush backfills it.
    ok_content = "---\ntitle: 补写页面\n---\n\n# 补写页面\n\n完成时补写"
    p.responses = [
        '{"route":"learning"}',
        [("write_file", {"path": "wiki/learning/backfill-ok.md", "content": ok_content})],
        "已保存",
    ]
    result = c.post("/chat", json=body(sid, "保存补写页面")).json()
    assert result["status"] == "completed"
    done_updates = result["wiki_updates"]
    assert [item["path"] for item in done_updates] == ["learning/backfill-ok.md"]
    detail = c.get("/runs/" + result["run_id"]).json()
    assert detail["wiki_updates"][0]["path"] == "learning/backfill-ok.md"
    assert detail["wiki_updates"][0]["title"] == "补写页面"
    assert detail["wiki_updates"][0]["action"] == done_updates[0]["action"] == "created"

    # Re-executing the backfill statement is idempotent (no duplicate / error).
    with db.engine().begin() as conn:
        conn.execute(harness.wiki_change_statement(result["run_id"], done_updates))
        count = conn.scalar(
            text("SELECT count(*) FROM por_app.growth_wiki_changes WHERE run_id = :id"),
            {"id": result["run_id"]},
        )
        assert count == 1

    # 2) Failed Run after a Wiki write: inline persistence also fails, Run end
    # still flushes the pending record atomically with the failed status.
    fail_content = "---\ntitle: 失败前补写\n---\n\n# 失败前补写\n\n失败也保留"
    p.responses = [
        '{"route":"learning"}',
        [("write_file", {"path": "wiki/learning/backfill-failed.md", "content": fail_content})],
        None,
    ]
    failed = c.post("/chat", json=body(sid, "写入后失败补写"))
    assert failed.status_code == 502
    failed_run = failed.json()["detail"]["run_id"]
    failed_detail = c.get("/runs/" + failed_run).json()
    assert failed_detail["status"] == "failed"
    assert failed_detail["wiki_updates"][0]["path"] == "learning/backfill-failed.md"
    assert failed_detail["wiki_updates"][0]["title"] == "失败前补写"

    # Both inline persistence attempts failed; both rows exist via Run-end flush.
    assert attempts == [
        ["learning/backfill-ok.md"],
        ["learning/backfill-failed.md"],
    ]
    with db.engine().connect() as conn:
        rows = conn.execute(
            text(
                "SELECT run_id, path, action FROM por_app.growth_wiki_changes "
                "WHERE path LIKE 'learning/backfill-%' ORDER BY path"
            )
        ).all()
    assert [(row.path, row.action) for row in rows] == [
        ("learning/backfill-failed.md", "created"),
        ("learning/backfill-ok.md", "created"),
    ]


def test_wiki_changes_pending_after_commit_failure_are_backfilled_on_retry(service, monkeypatch):
    c, sid, _p = service
    from por.sessions import Turn

    async def scenario():
        store = app.state.store
        async with store.claim(
            "alice", sid, str(uuid4()), Settings.from_env()
        ) as turn:
            run = turn.memory
            monkeypatch.setattr(
                harness,
                "write_wiki_changes",
                lambda *_args: (_ for _ in ()).throw(RuntimeError("db unavailable")),
            )
            run.record_wiki_change("learning/rollback.md", "回滚补写", "created", "v1")
            assert [item["path"] for item in run.pending_wiki_changes()] == [
                "learning/rollback.md"
            ]

            class CommitFailOnce:
                def __init__(self, conn):
                    self._conn = conn
                    self.commit_calls = 0

                async def execute(self, *args, **kwargs):
                    return await self._conn.execute(*args, **kwargs)

                async def commit(self):
                    self.commit_calls += 1
                    if self.commit_calls == 1:
                        raise RuntimeError("commit failed")
                    return await self._conn.commit()

                async def rollback(self):
                    return await self._conn.rollback()

            wrapped = CommitFailOnce(turn.conn)
            failing = Turn(
                wrapped,
                run,
                turn.session,
                turn.summary,
                turn.boundary,
                turn.last_route,
                title=turn.title,
                route="learning",
                agent="learning",
                user_message="回滚补写测试",
            )
            with pytest.raises(RuntimeError, match="commit failed"):
                await failing.save("completed")
            assert failing.committed is False
            await wrapped.rollback()
            # The rolled-back transaction must leave the change pending.
            assert [item["path"] for item in run.pending_wiki_changes()] == [
                "learning/rollback.md"
            ]
            with db.engine().connect() as conn:
                assert (
                    conn.scalar(
                        text(
                            "SELECT count(*) FROM por_app.growth_wiki_changes "
                            "WHERE run_id = :id"
                        ),
                        {"id": run.run_id},
                    )
                    == 0
                )

            # Retrying save() backfills the still-pending record atomically with
            # the terminal Run status and then acknowledges persistence.
            result = await failing.save("completed")
            assert result["status"] == "completed"
            assert failing.committed is True
            assert run.pending_wiki_changes() == []
            with db.engine().begin() as conn:
                rows = conn.execute(
                    text(
                        "SELECT path, title, action FROM por_app.growth_wiki_changes "
                        "WHERE run_id = :id"
                    ),
                    {"id": run.run_id},
                ).mappings().all()
                status = conn.scalar(
                    text("SELECT status FROM por_app.growth_runs WHERE run_id = :id"),
                    {"id": run.run_id},
                )
            assert [(row["path"], row["title"], row["action"]) for row in rows] == [
                ("learning/rollback.md", "回滚补写", "created")
            ]
            assert status == "completed"
            # Avoid the claim context's finally overwriting the committed Run.
            turn.committed = True

    c.portal.call(scenario)
